#!/usr/bin/env python3
"""
内置 Codex 多开实例管理模块

利用官方 OpenAI.Codex (app.asar) 原生支持的 `CODEX_HOME` + `CODEX_ELECTRON_USER_DATA_PATH`
+ `--user-data-dir` 隔离机制，实现多账号独立窗口同时在不同项目上工作：
  - 所有独立实例数据固定放在纯 ASCII 路径 `%USERPROFILE%\\.codex_auto_runner\\instances\\<slug>`，
    彻底规避中文路径导致 Electron / app-server-control.sock 异常；
  - 自动从默认 `~/.codex/.codex-global-state.json` 同步项目清单到新实例侧边栏（绝不混用登录态）；
  - 通过每个实例独立的 `--user-data-dir` 命令行参数精确反查 PID 与窗口句柄，多窗口下绝不发错号；
  - 针对商店版 OpenAI.Codex 双入口 (App + Skydive) 显式指定 `AppId='App'`，根治 Ambiguous 报错。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import psutil
from filelock import FileLock

from codex_account_manager import NativeAccountManager, _atomic_write_json
from relayshift_bridge import get_codex_work_status

INSTANCES_ROOT = Path.home() / ".codex_auto_runner" / "instances"
RUNTIME_REGISTRY_PATH = INSTANCES_ROOT / "runtime_instances.json"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class InstanceWindowError(RuntimeError):
    """The intended desktop window is not safely available; this is not a network error."""


def desktop_windows(pids: set[int], *, hidden: bool = False) -> dict[int, int]:
    """Top-level Electron document windows only. Exclude tray helpers, Dot and owned dialogs."""
    if not pids:
        return {}
    windows = {}
    user32 = ctypes.windll.user32

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in pids or bool(user32.IsWindowVisible(hwnd)) == hidden or user32.GetWindow(hwnd, 4):
            return True
        cls = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls, len(cls))
        rect = wintypes.RECT()
        if not cls.value.startswith("Chrome_WidgetWin") or not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        if not user32.IsIconic(hwnd) and (rect.right-rect.left < 400 or rect.bottom-rect.top < 300):
            return True
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title, len(title))
        name = title.value.strip().casefold()
        if not name or re.match(r"^dot(?:$|\s*[-|:·])", name) or name.endswith((" - dot", " | dot")):
            return True
        if hidden and name not in ("codex", "chatgpt"):
            return True
        windows[int(hwnd)] = pid.value
        return True

    if not user32.EnumWindows(visit, 0):
        raise InstanceWindowError("无法读取桌面窗口列表，取消本次启动")
    return windows

PROJECT_SEED_KEYS = (
    "local-projects",
    "project-order",
    "electron-saved-workspace-roots",
    "pinned-project-ids",
    "project-appearances",
)


@dataclass
class CodexInstanceHandle:
    account_id: str
    email: str
    codex_home: Path
    electron_user_data: Path
    is_default: bool = False
    pid: Optional[int] = None


def _norm_path(p: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\/")


def _safe_ascii_slug(account_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", str(account_id or ""))
    if not cleaned:
        raise ValueError("缺少有效账号 ID")
    # Preserve existing native directories but avoid collisions for long custom IDs.
    if cleaned == account_id and (len(cleaned) <= 28 or re.fullmatch("codex_[a-f0-9]{24}", cleaned)):
        return cleaned[:28]
    return cleaned[:12] + "_" + hashlib.sha256(account_id.encode()).hexdigest()[:15]


def merge_project_state(dst: dict, src: dict) -> bool:
    def key(item):
        if isinstance(item, dict):
            return item.get("id") or item.get("project_id") or item.get("projectId")
        return _norm_path(item) if isinstance(item, str) else None

    changed = False
    for field in PROJECT_SEED_KEYS:
        incoming = src.get(field)
        if not isinstance(incoming, (dict, list)):
            continue
        current = dst.setdefault(field, type(incoming)())
        if isinstance(incoming, dict) and isinstance(current, dict):
            for pid, value in incoming.items():
                if pid not in current:
                    current[pid] = value
                    changed = True
        elif isinstance(incoming, list) and isinstance(current, list):
            known = {key(v) for v in current}
            for value in incoming:
                ident = key(value)
                if ident and ident not in known:
                    current.append(value)
                    known.add(ident)
                    changed = True
    return changed


def _default_electron_user_data() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(appdata) / "Codex"


def list_all_codex_homes(default_codex_home: Optional[Path] = None) -> list[Path]:
    """返回所有活跃/已创建的 Codex 数据目录（默认 ~/.codex + 所有多开隔离实例目录）。"""
    homes: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        if p.is_dir():
            k = _norm_path(p)
            if k not in seen:
                seen.add(k)
                homes.append(p)

    _add(default_codex_home or (Path.home() / ".codex"))
    if INSTANCES_ROOT.is_dir():
        for p in sorted(INSTANCES_ROOT.glob("*/codex_home")):
            _add(p)
    cockpit_inst = Path.home() / ".cockpit_tools" / "instances" / "codex"
    if cockpit_inst.is_dir():
        for p in sorted(cockpit_inst.glob("*")):
            if p.is_dir():
                _add(p)
    return homes


def _find_store_codex_package() -> tuple[str, str]:
    """返回商店版 OpenAI.Codex 的 (PackageFamilyName, InstallLocation)。"""
    ps = (
        "$p = Get-AppxPackage -Name 'OpenAI.Codex' | Where-Object { $_.InstallLocation } "
        "| Sort-Object Version -Descending | Select-Object -First 1; "
        "if ($p) { Write-Output ($p.PackageFamilyName + '|' + $p.InstallLocation) }"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (r.stdout or "").strip()
        if "|" in out:
            fam, loc = out.split("|", 1)
            return fam.strip(), loc.strip()
    except Exception:
        pass
    return "", ""


class CodexMultiInstanceManager:
    """管理默认 Codex 实例与按账号隔离的多开 Codex 实例。"""

    def __init__(self, default_codex_home: Optional[Path] = None, max_parallel_instances: int = 3) -> None:
        self.default_codex_home = default_codex_home or (Path.home() / ".codex")
        self.instances_root = INSTANCES_ROOT
        self.max_parallel_instances = max(1, int(max_parallel_instances))

    def get_default_instance(self, account_id: str = "", email: str = "") -> CodexInstanceHandle:
        return CodexInstanceHandle(
            account_id=account_id,
            email=email,
            codex_home=self.default_codex_home,
            electron_user_data=_default_electron_user_data(),
            is_default=True,
        )

    def get_isolated_instance(self, account_id: str, email: str = "") -> CodexInstanceHandle:
        slug = _safe_ascii_slug(account_id)
        base = self.instances_root / slug
        return CodexInstanceHandle(
            account_id=account_id,
            email=email,
            codex_home=base / "codex_home",
            electron_user_data=base / "electron_data",
            is_default=False,
        )

    def seed_instance_codex_home(
        self,
        handle: CodexInstanceHandle,
        account_mgr: NativeAccountManager,
    ) -> None:
        """
        为隔离实例初始化 CODEX_HOME：
          1) 写入该账号专属 auth.json；
          2) 确保 config.toml 存在（默认不带敏感信息）；
          3) 仅从默认 ~/.codex/.codex-global-state.json 合并项目清单，让新窗口侧边栏直接可见本地项目。
        """
        handle.codex_home.mkdir(parents=True, exist_ok=True)
        handle.electron_user_data.mkdir(parents=True, exist_ok=True)

        if handle.account_id:
            account_mgr.write_auth_json(handle.account_id, target_codex_home=handle.codex_home)

        cfg_dst = handle.codex_home / "config.toml"
        if not cfg_dst.is_file():
            # Never copy custom providers, credentials, MCP env or trust grants.
            cfg_dst.write_text('service_tier = "default"\nmodel_provider = "openai"\n', encoding="utf-8")

        # 合并项目侧边栏清单（绝不复制登录态 client-session-checkpoint）
        self._sync_projects(handle)

    def _sync_projects(self, handle: CodexInstanceHandle) -> None:
        src_gs = self.default_codex_home / ".codex-global-state.json"
        dst_gs = handle.codex_home / src_gs.name
        if not src_gs.is_file():
            return
        src = json.loads(src_gs.read_text("utf-8-sig"))
        before = dst_gs.read_bytes() if dst_gs.exists() else None
        dst = json.loads(before) if before is not None else {}
        if not isinstance(src, dict) or not isinstance(dst, dict):
            raise ValueError("项目清单格式错误，拒绝覆盖")
        if merge_project_state(dst, src):
            if (dst_gs.read_bytes() if dst_gs.exists() else None) != before:
                raise RuntimeError("实例项目清单正在变化，请稍后重试")
            _atomic_write_json(dst_gs, dst)

        # 温和复制 AGENTS.md（若不存在）
        src_agents = self.default_codex_home / "AGENTS.md"
        dst_agents = handle.codex_home / "AGENTS.md"
        if src_agents.is_file() and not dst_agents.exists():
            try:
                shutil.copy2(src_agents, dst_agents)
            except Exception:
                pass

    def _pid_profiles(self, *, guard_default: bool = False, for_window: bool = False) -> dict[int, str]:
        """Attribute only exact --user-data-dir values and their unmarked descendants."""
        default = _norm_path(_default_electron_user_data())
        nodes = {}
        child_processes = set()
        unclear = False
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                info = proc.info
                name = (info.get("name") or "").lower()
                if name not in ("chatgpt.exe", "codex.exe"):
                    continue
                if "cmdline" not in info:
                    info = proc.as_dict(attrs=["pid", "ppid", "cmdline", "create_time", "exe"])
                args = info.get("cmdline") or []
                if not args:
                    if name == "chatgpt.exe":
                        unclear = True
                    continue
                profile = None
                for i, arg in enumerate(args):
                    flag, sep, value = arg.strip('"').partition("=")
                    if flag.casefold() == "--user-data-dir":
                        if not sep:
                            value = args[i+1] if i+1 < len(args) else ""
                        profile = _norm_path(value.strip('"')) if value else ""
                        break
                is_child = any(a.startswith("--type=") for a in args)
                if is_child:
                    child_processes.add(int(info["pid"]))
                # The packaged CLI and the Electron window can share a product name.
                exe = (info.get("exe") or "").casefold()
                if name == "chatgpt.exe" and "windowsapps\\" in exe and "openai.codex_" not in exe:
                    continue
                gui = name == "chatgpt.exe" or (name == "codex.exe" and (
                    (not exe and len(args) == 1) or Path(exe).parent.name == "app"))
                nodes[int(info["pid"])] = (int(info.get("ppid") or 0), profile,
                                            info.get("create_time") or 0, gui and not is_child)
            except (psutil.Error, ValueError, TypeError):
                continue

        profiles = {}
        for pid in nodes:
            cur = pid
            visited = set()
            while cur not in visited:
                visited.add(cur)
                parent, marker, born, main = nodes[cur]
                if cur in child_processes and (parent not in nodes or (born and nodes[parent][2] > born)):
                    break
                if marker is not None:
                    if marker:
                        profiles[pid] = marker
                    break
                if parent not in nodes or (born and nodes[parent][2] > born):
                    if main:
                        profiles[pid] = default
                    break
                cur = parent
        if guard_default:
            # Cockpit and the Store alias can start separate GUI roots without --user-data-dir.
            roots = [pid for pid, profile in profiles.items()
                     if profile == default and nodes[pid][3] and
                     (profiles.get(nodes[pid][0]) != default or nodes[nodes[pid][0]][2] > nodes[pid][2])]
            if len(roots) > 1:
                # Only reuse a unique visible window. A switch/close must never select by visibility.
                windows = desktop_windows(set(roots)) if for_window and not unclear else {}
                if len(windows) != 1:
                    raise InstanceWindowError("发现多个默认 Codex 主进程，无法唯一绑定。请保留一个可见的目标窗口。")
                owner = next(iter(windows.values()))
                profiles = {pid: profile for pid, profile in profiles.items() if profile != default or pid == owner}
            if unclear:
                raise InstanceWindowError("无法核实已有 Codex 进程归属，禁止重复启动或切号")
        return profiles

    def find_running_instance_pids(self, handle: CodexInstanceHandle, *, for_window: bool = False) -> set[int]:
        target = _norm_path(handle.electron_user_data)
        profiles = self._pid_profiles(guard_default=handle.is_default, for_window=for_window)
        return {pid for pid, profile in profiles.items() if profile == target}

    def get_all_isolated_pids(self) -> set[int]:
        default = _norm_path(_default_electron_user_data())
        return {pid for pid, profile in self._pid_profiles().items() if profile != default}

    def background_store_root(self, allowed: set[int]) -> Optional[int]:
        """Only the Store App with its standard profile can be reactivated via !App.

        Cockpit's chatgpt-desktop profile has the same main executable but another
        single-instance lock. Activating !App there would open a second GUI.
        """
        for proc in psutil.process_iter(["pid", "name", "ppid"]):
            info = proc.info
            if info.get("ppid") not in allowed or (info.get("name") or "").lower() != "chatgpt.exe":
                continue
            try:
                args = proc.cmdline()
                if "--type=crashpad-handler" not in args:
                    continue
                profile = next((a.partition("=")[2].strip('"') for a in args if a.startswith("--user-data-dir=")), "")
                base = Path(_norm_path(_default_electron_user_data()))
                folder = Path(_norm_path(profile))
                if folder != base and not (folder.parent.parent == base and folder.name == "codex"):
                    continue
                root = psutil.Process(info["ppid"])
                exe = root.exe().casefold()
                if ("windowsapps\\openai.codex_" in exe and exe.endswith("\\app\\chatgpt.exe")
                        and root.create_time() <= proc.create_time() and time.time() - root.create_time() >= 12):
                    return root.pid
            except (psutil.Error, OSError):
                continue
        return None

    def running_profiles(self) -> set[str]:
        root = _norm_path(self.instances_root)
        return {p for p in self._pid_profiles().values()
                if _norm_path(Path(p).parent.parent) == root and Path(p).name == "electron_data"}

    @staticmethod
    def profile_running(handle: CodexInstanceHandle, profiles: set[str]) -> bool:
        return _norm_path(handle.electron_user_data) in profiles

    def has_capacity(self, handle: CodexInstanceHandle, profiles: set[str]) -> bool:
        return (handle.is_default or self.profile_running(handle, profiles)
                or len(profiles) < self.max_parallel_instances)

    def get_active_instance_account_ids(self) -> set[str]:
        """返回当前已有独立多开窗口正在运行的账号 ID 集合。"""
        active: set[str] = set()
        profiles = self.running_profiles()
        reg = self._load_runtime_registry()
        for aid, meta in reg.items():
            if not isinstance(meta, dict) or meta.get("is_default"):
                continue
            h = self.get_isolated_instance(aid, str(meta.get("email") or ""))
            if _norm_path(h.electron_user_data) in profiles:
                active.add(aid)
        return active

    def _load_runtime_registry(self) -> dict[str, Any]:
        if not (self.instances_root / "runtime_instances.json").is_file():
            return {}
        try:
            obj = json.loads((self.instances_root / "runtime_instances.json").read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _save_runtime_entry(self, handle: CodexInstanceHandle) -> None:
        self.instances_root.mkdir(parents=True, exist_ok=True)
        reg = self._load_runtime_registry()
        reg[handle.account_id] = {
            "account_id": handle.account_id,
            "email": handle.email,
            "codex_home": str(handle.codex_home),
            "electron_user_data": str(handle.electron_user_data),
            "is_default": handle.is_default,
            "pid": handle.pid,
            "updated_at": int(time.time()),
        }
        _atomic_write_json(self.instances_root / "runtime_instances.json", reg)

    def _launch_via_desktop_package(
        self,
        handle: CodexInstanceHandle,
        log_cb: Optional[Callable[[str, str], None]] = None,
    ) -> bool:
        """兜底方式：通过 Invoke-CommandInDesktopPackage 显式指定 AppId='App' 在 MSIX 包上下文内启动隔离实例。"""
        family, install_loc = _find_store_codex_package()
        if not family or not install_loc:
            return False
        chatgpt_exe = Path(install_loc) / "app" / "ChatGPT.exe"
        if not chatgpt_exe.is_file():
            return False

        def literal(value):
            return "'" + str(value).replace("'", "''") + "'"

        script = (
            f"$env:CODEX_HOME={literal(handle.codex_home)}; "
            f"$env:CODEX_ELECTRON_USER_DATA_PATH={literal(handle.electron_user_data)}; "
            f"Start-Process -FilePath {literal(chatgpt_exe)} -ArgumentList "
            + literal(subprocess.list2cmdline([f"--user-data-dir={handle.electron_user_data}"]))
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        if log_cb:
            log_cb("INFO", "通过桌面包上下文 (AppId=App) 启动隔离 Codex 实例...")
        ps = (
            "$ErrorActionPreference='Stop'; "
            f"Invoke-CommandInDesktopPackage -PackageFamilyName {literal(family)} -AppId 'App' "
            f"-PreventBreakaway -Command 'powershell.exe' -Args '-NoProfile -WindowStyle Hidden -EncodedCommand {encoded}'"
        )
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=CREATE_NO_WINDOW,
            )
            return r.returncode == 0
        except Exception:
            return False

    def bind_default_for_switch(self, account_mgr: NativeAccountManager, account_id: str,
                                expected_bound: Optional[str]) -> bool:
        # A manual isolate launch may have started since the scheduler's last scan.
        with FileLock(self.instances_root / ".launch.lock", timeout=60):
            self.find_running_instance_pids(self.get_default_instance())
            current = account_mgr.get_bound_account_id()
            if current == account_id:
                return False
            if current != expected_bound:
                raise RuntimeError("默认账号绑定已变化，取消切换，请刷新")
            if self.find_running_instance_pids(self.get_isolated_instance(account_id)):
                raise RuntimeError("目标账号已有多开窗口，请先关闭其空闲多开，再切入默认实例")
            check = get_codex_work_status(codex_dir=self.default_codex_home, scope="any")
            if check.is_working:
                raise RuntimeError(f"默认实例：{check.describe()}，取消切号")
            account_mgr.write_auth_json(account_id, target_codex_home=self.default_codex_home)
            return True

    def launch_instance(
        self,
        handle: CodexInstanceHandle,
        account_mgr: NativeAccountManager,
        explicit_exe: str = "",
        cached_exe: str = "",
        wait_timeout: float = 18.0,
        log_cb: Optional[Callable[[str, str], None]] = None,
    ) -> CodexInstanceHandle:
        """
        启动（或复用已运行的）指定账号 Codex 实例，返回已确认 PID 的 CodexInstanceHandle。
        """
        with FileLock(self.instances_root / ".launch.lock", timeout=60):
            return self._launch_locked(handle, account_mgr, explicit_exe, cached_exe, wait_timeout, log_cb)

    def _launch_locked(self, handle, account_mgr, explicit_exe, cached_exe, wait_timeout, log_cb):
        if not handle.is_default and account_mgr.get_bound_account_id() == handle.account_id:
            raise RuntimeError("该账号已绑定默认实例，不重复启动或复用隔离窗口")
        existing = self.find_running_instance_pids(handle)
        if existing:
            if not handle.is_default:
                if account_mgr.get_bound_account_id(handle.codex_home) != handle.account_id:
                    raise RuntimeError("隔离实例账号已变化，拒绝复用")
                self._sync_projects(handle)
            handle.pid = sorted(existing)[0]
            self._save_runtime_entry(handle)
            return handle

        if handle.is_default:
            if handle.account_id:
                account_mgr.write_auth_json(handle.account_id, target_codex_home=self.default_codex_home)
            alias = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "chatgpt-desktop.exe"
            exe_to_run = (
                explicit_exe
                if (explicit_exe and os.path.isfile(explicit_exe) and "windowsapps" not in explicit_exe.lower())
                else (str(alias) if alias.is_file() else cached_exe)
            )
            if exe_to_run and os.path.isfile(exe_to_run):
                subprocess.Popen([exe_to_run], creationflags=CREATE_NO_WINDOW)
            else:
                family, _ = _find_store_codex_package()
                if family:
                    subprocess.Popen(
                        ["explorer.exe", f"shell:AppsFolder\\{family}!App"],
                        creationflags=CREATE_NO_WINDOW,
                    )
        else:
            if not self.has_capacity(handle, self.running_profiles()):
                raise RuntimeError("已达到隔离多开实例上限")
            self.find_running_instance_pids(self.get_default_instance())  # Refuse ambiguous, unmarked GUI roots.
            self.seed_instance_codex_home(handle, account_mgr)
            env = dict(os.environ)
            env["CODEX_HOME"] = str(handle.codex_home)
            env["CODEX_ELECTRON_USER_DATA_PATH"] = str(handle.electron_user_data)

            alias = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "chatgpt-desktop.exe"
            exe_to_run = (
                explicit_exe
                if (explicit_exe and os.path.isfile(explicit_exe) and "windowsapps" not in explicit_exe.lower())
                else (str(alias) if alias.is_file() else "")
            )

            launched = False
            if exe_to_run:
                if log_cb:
                    log_cb("INFO", f"正在启动隔离 Codex 实例 [{handle.email or handle.account_id}]...")
                try:
                    subprocess.Popen(
                        [exe_to_run, f"--user-data-dir={handle.electron_user_data}"],
                        env=env,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    launched = True
                except Exception:
                    launched = False

            # A slow or unclassified alias launch is not proof of failure. Never fire a second entry point.
            if not launched:
                self._launch_via_desktop_package(handle, log_cb=log_cb)

        deadline = time.monotonic() + max(6.0, float(wait_timeout))
        while time.monotonic() < deadline:
            pids = self.find_running_instance_pids(handle)
            if pids:
                handle.pid = sorted(pids)[0]
                self._save_runtime_entry(handle)
                return handle
            time.sleep(0.5)

        raise RuntimeError(f"启动 Codex 隔离实例超时（{handle.email or handle.account_id}），请确认官方 Codex 桌面端已正确安装。")

    def close_instance(self, handle: CodexInstanceHandle) -> int:
        """仅关闭该指定实例对应的 Codex 进程树，绝不波及其他账号正在运行的实例。"""
        if get_codex_work_status(codex_dir=handle.codex_home, scope="any").is_working:
            raise RuntimeError("实例有活跃任务或工作态未知，已取消关闭")
        pids = self.find_running_instance_pids(handle)
        if not pids:
            return 0
        procs: list[psutil.Process] = []
        for pid in pids:
            try:
                p = psutil.Process(pid)
                if p.name().lower() not in ("chatgpt.exe", "codex.exe"):
                    continue
                procs.append(p)
            except Exception:
                pass
        # Capture psutil creation identities before terminating any parent.
        still_bound = self.find_running_instance_pids(handle)
        procs = [p for p in procs if p.pid in still_bound]
        if get_codex_work_status(codex_dir=handle.codex_home, scope="any").is_working:
            raise RuntimeError("关闭前发现任务，取消关闭")
        for p in procs:
            try:
                p.terminate()
            except psutil.Error:
                pass
        if procs:
            _, alive = psutil.wait_procs(procs, timeout=6.0)
            for p in alive:
                try:
                    p.kill()
                except Exception:
                    pass
        return len(procs)
