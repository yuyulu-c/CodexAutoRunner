#!/usr/bin/env python3
"""
GitHub Releases 自动检查与热更新模块

支持：
  - 检查指定 GitHub 仓库最新 Release（默认 yuyulu-c/CodexAutoRunner，可在设置修改）；
  - 语义化版本比对（v2.0.1 > v2.0.0）；
  - 流式下载更新包（安装向导 Setup*.exe 或标准压缩包 *Win64*.zip）并实时汇报进度；
  - 静默拉起安装向导或通过外部更新脚本热替换文件并自动重启（严格保留 config.json / accounts_store.json / run.log）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

APP_VERSION = "2.0.10"
DEFAULT_GITHUB_REPO = "yuyulu-c/CodexAutoRunner"
PRESERVE_USER_FILES = {"config.json", "accounts_store.json", "run.log", "codex_inspect_debug.png",
                       "auth.json", "runtime_instances.json", "config.toml", "_autostart_once"}
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class UpdateCheckResult:
    repo: str
    current_version: str
    latest_version: str = ""
    has_update: bool = False
    html_url: str = ""
    release_notes: str = ""
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    error: str = ""
    digest: str = ""


ASSET_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com",
               "github-releases.githubusercontent.com"}
MAX_DOWNLOAD = 512 * 1024 * 1024


def validate_url(url: str, hosts=ASSET_HOSTS) -> str:
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.hostname not in hosts
            or parts.netloc.lower() not in (parts.hostname, parts.hostname + ":443")
            or "\\" in url or any(c.isspace() or ord(c) < 32 for c in url)):
        raise ValueError("更新链接不属于允许的 GitHub HTTPS 域名")
    return url


class _TrustedRedirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl, self.hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(req, timeout, hosts=ASSET_HOSTS):
    validate_url(req.full_url, hosts)
    response = urllib.request.build_opener(_TrustedRedirects(hosts)).open(req, timeout=timeout)
    try:
        validate_url(response.geturl(), hosts)
        return response
    except Exception:
        response.close()
        raise


def _valid_part(part: str) -> bool:
    return bool(part and part[-1] not in ". " and not re.search(r'[<>:"/\\|?*\x00-\x1f]', part)
                and not re.fullmatch(r"(?:aux|con|prn|nul|com[0-9]|lpt[0-9])", part.split(".")[0].strip(), re.I))


def normalize_github_repo(repo: str) -> str:
    """将用户输入标准化为 `owner/repo` 格式（兼容完整 https://github.com/owner/repo 链接）。"""
    text = (repo or "").strip()
    if not text:
        return ""
    text = re.sub(r"^https?://(www\.)?github\.com/", "", text, flags=re.IGNORECASE)
    text = text.strip("/").removesuffix(".git")
    parts = [p for p in text.split("/") if p]
    if len(parts) == 2 and all(re.fullmatch(r"[\w.-]+", part, re.ASCII) and part not in (".", "..") for part in parts):
        return f"{parts[0]}/{parts[1]}"
    return ""


def parse_semver(version: str) -> tuple[int, int, int]:
    """解析语义化版本号，如 'v2.1.3' / '2.0.0-beta.1' -> (2, 1, 3)。"""
    cleaned = (version or "").strip().lstrip("vV")
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", cleaned)
    if not m:
        return (0, 0, 0)
    return (int(m.group(1) or 0), int(m.group(2) or 0), int(m.group(3) or 0))


def _registered_install_dirs():
    if os.name != "nt":
        return
    import winreg
    key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\CodexAutoRunner_is1"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as entry:
                    location = winreg.QueryValueEx(entry, "InstallLocation")[0]
                    if isinstance(location, str) and Path(location).is_absolute():
                        yield Path(location)
            except OSError:
                continue


def is_installed_copy(app_dir: Path) -> bool:
    # A portable copy may coexist with an installation or contain copied unins files.
    try:
        return (any(app_dir.samefile(path) for path in _registered_install_dirs() if path.is_dir())
                and any(p.with_suffix(".dat").is_file() for p in app_dir.glob("unins???.exe") if p.is_file()))
    except OSError:
        return False


def select_best_release_asset(
    assets: list[dict],
    is_frozen: bool = True,
    app_dir: Optional[Path] = None,
) -> tuple[str, str, int]:
    """
    从 GitHub Release assets 中选择最合适的安装包：
      - 安装目录与卸载记录匹配才允许选 EXE；其他情况只使用 ZIP 原地更新。
    """
    if not assets:
        return "", "", 0
    installed = is_frozen and is_installed_copy(app_dir or Path(sys.executable).parent)

    def _score(item: dict) -> int:
        name = str(item.get("name") or "").lower()
        url = str(item.get("browser_download_url") or "")
        if not _valid_part(name) or not url:
            return -1
        if installed and name.endswith(".exe"):
            if "setup" in name or "install" in name:
                return 100
            if re.fullmatch(r"codexautorunner-v\d+\.\d+\.\d+\.exe", name):
                return 98
        if name.endswith(".zip"):
            return 95 if "win64" in name else 80
        return -1

    ranked = sorted(assets, key=_score, reverse=True)
    top = ranked[0]
    if _score(top) < 0:
        return "", "", 0
    return (
        str(top.get("name") or ""),
        str(top.get("browser_download_url") or ""),
        int(top.get("size") or 0),
    )


def check_github_update(
    repo: str = DEFAULT_GITHUB_REPO,
    current_version: str = APP_VERSION,
    is_frozen: Optional[bool] = None,
    timeout: int = 12,
) -> UpdateCheckResult:
    """查询 GitHub Releases 最新版本信息。"""
    norm_repo = normalize_github_repo(repo)
    if not norm_repo:
        return UpdateCheckResult(
            repo=repo,
            current_version=current_version,
            error="GitHub 仓库格式无效，请填写如 yuyulu-c/CodexAutoRunner",
        )

    frozen = bool(getattr(sys, "frozen", False)) if is_frozen is None else bool(is_frozen)
    api_url = f"https://api.github.com/repos/{norm_repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"CodexAutoRunner/{current_version}",
        },
    )
    try:
        with _open(req, timeout, {"api.github.com"}) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                raise ValueError("发布信息格式错误")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return UpdateCheckResult(
                repo=norm_repo,
                current_version=current_version,
                html_url=f"https://github.com/{norm_repo}/releases",
                error="找不到公开正式版，请检查仓库地址、可见性及 Release（HTTP 404）。",
            )
        if exc.code == 403:
            return UpdateCheckResult(
                repo=norm_repo,
                current_version=current_version,
                html_url=f"https://github.com/{norm_repo}/releases",
                error="GitHub API 请求频率受限（HTTP 403），请稍后再试。",
            )
        return UpdateCheckResult(
            repo=norm_repo,
            current_version=current_version,
            error=f"检查更新失败 (HTTP {exc.code})。",
        )
    except Exception as exc:
        return UpdateCheckResult(
            repo=norm_repo,
            current_version=current_version,
            error=f"连接 GitHub 失败：{exc}",
        )

    tag = str(data.get("tag_name") or data.get("name") or "").strip()
    html_url = f"https://github.com/{norm_repo}/releases"
    notes = str(data.get("body") or "").strip()
    assets = [a for a in data["assets"] if isinstance(a, dict)] if isinstance(data.get("assets"), list) else []
    try:
        asset_name, asset_url, asset_size = select_best_release_asset(assets, is_frozen=frozen)
        if asset_url:
            validate_url(asset_url)
        digest = next((str(a.get("digest") or "") for a in assets if a.get("browser_download_url") == asset_url), "")
    except (ValueError, TypeError):
        return UpdateCheckResult(norm_repo, current_version, error="更新包信息或下载域名不合法")

    has_update = parse_semver(tag) > parse_semver(current_version)
    return UpdateCheckResult(
        repo=norm_repo,
        current_version=current_version,
        latest_version=tag,
        has_update=has_update,
        html_url=html_url,
        release_notes=notes,
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        digest=digest,
    )


def download_update_asset(
    asset_url: str,
    dest_path: Path,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    timeout: int = 120,
    expected_size: int = 0,
    digest: str = "",
) -> Path:
    """流式下载更新文件并回调 (downloaded_bytes, total_bytes)。"""
    validate_url(asset_url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        asset_url,
        headers={
            "User-Agent": f"CodexAutoRunner/{APP_VERSION}",
            "Accept": "application/octet-stream",
        },
    )
    tmp_path = None
    try:
        with _open(req, timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            if max(total, expected_size) > MAX_DOWNLOAD:
                raise ValueError("更新包超出大小限制")
            done = 0
            sha = hashlib.sha256()
            with tempfile.NamedTemporaryFile(dir=dest_path.parent, delete=False) as fh:
                tmp_path = Path(fh.name)
                while chunk := resp.read(65536):
                    done += len(chunk)
                    if done > MAX_DOWNLOAD:
                        raise ValueError("更新包超出大小限制")
                    fh.write(chunk)
                    sha.update(chunk)
                    if progress_cb:
                        progress_cb(done, total or expected_size)
        if not done or any(n and n != done for n in (total, expected_size)):
            raise ValueError("更新包下载不完整")
        if digest and digest.lower() != "sha256:" + sha.hexdigest():
            raise ValueError("更新包校验失败")
        os.replace(tmp_path, dest_path)
        return dest_path
    finally:
        if tmp_path:
            tmp_path.unlink(missing_ok=True)


def extract_update_zip(archive: Path, stage: Path) -> Path:
    root = stage.resolve()
    with zipfile.ZipFile(archive) as zf:
        members = zf.infolist()
        if not members or len(members) > 20000 or sum(m.file_size for m in members) > 2**31:
            raise ValueError("无效或过大的更新包")
        targets = {}
        for m in members:
            name = m.orig_filename.replace("\\", "/").removesuffix("/")
            parts = name.split("/")
            kind = stat.S_IFMT(m.external_attr >> 16)
            if (not all(_valid_part(p) for p in parts) or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or m.external_attr & 0x400):
                raise ValueError("更新包含不安全的路径或链接")
            target = root.joinpath(*parts).resolve()
            if not target.is_relative_to(root) or target == root or target in targets:
                raise ValueError("更新文件路径越界或重复")
            targets[target] = m
        for target, m in targets.items():
            if m.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(m) as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
    entries = list(root.iterdir())
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else root


def _ps_string(text) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _write_update_script(stage, src_root, app_dir, current_pid, relaunch_exe, relaunch_args):
    preserve = ", ".join(_ps_string(n) for n in sorted(PRESERVE_USER_FILES))
    args = subprocess.list2cmdline(relaunch_args or [])
    ps_body = f"""$ErrorActionPreference = 'Stop'
$pidToWait = {int(current_pid)}
if (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue) {{
    Wait-Process -Id $pidToWait -Timeout 60 -ErrorAction SilentlyContinue
    if (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue) {{ throw 'Client still running' }}
}}
$src = {_ps_string(src_root)}
$dst = {_ps_string(app_dir)}
$preserve = @({preserve})
function Sync-Directory($source, $destination) {{
    foreach ($item in Get-ChildItem -LiteralPath $source -Force) {{
        if ($preserve -contains $item.Name) {{ continue }}
        $target = [IO.Path]::Combine($destination, $item.Name)
        if (Test-Path -LiteralPath $target) {{
            $attr = [IO.File]::GetAttributes($target)
            if ($attr -band [IO.FileAttributes]::ReparsePoint) {{ throw 'Unsafe destination' }}
        }}
        if ($item.PSIsContainer) {{
            [void][IO.Directory]::CreateDirectory($target)
            Sync-Directory $item.FullName $target
        }} else {{
            [IO.File]::Copy($item.FullName, $target, $true)
        }}
    }}
}}
Sync-Directory $src $dst
# Start-Process on PS 5.1 treats brackets in WorkingDirectory as wildcards.
$info = New-Object System.Diagnostics.ProcessStartInfo
$info.UseShellExecute = $false
$info.CreateNoWindow = $true
$info.WorkingDirectory = $dst
$info.FileName = {_ps_string(relaunch_exe)}
$info.Arguments = {_ps_string(args)}
[void][System.Diagnostics.Process]::Start($info)
"""
    script = stage / "_apply_update.ps1"
    script.write_text(ps_body, encoding="utf-8-sig")
    return script


def apply_downloaded_update(
    downloaded_file: Path,
    app_dir: Path,
    current_pid: int,
    relaunch_exe: Path,
    relaunch_args: Optional[list[str]] = None,
) -> str:
    """
    执行更新包安装/热替换：
      - `.exe` 安装向导：以 `/SILENT /CLOSEAPPLICATIONS /RESTARTAPPLICATIONS` 启动安装程序；
      - `.zip` 压缩包：解压到临时目录并拉起独立 PowerShell 脚本，等待主进程退出后覆盖更新文件
        （严格保留 config.json / accounts_store.json / run.log），再自动重新启动客户端。
    返回用户提示文本。
    """
    suffix = downloaded_file.suffix.lower()
    if suffix == ".exe":
        if not is_installed_copy(app_dir):
            raise ValueError("当前目录没有匹配的安装记录，请使用 ZIP 原地更新")
        subprocess.Popen(
            [
                str(downloaded_file),
                "/SILENT",
                "/DIR=" + str(app_dir.resolve()),
                "/NORESTART",
                "/CLOSEAPPLICATIONS",
                "/NORESTARTAPPLICATIONS",
            ],
            creationflags=CREATE_NO_WINDOW,
        )
        return "已启动新版安装向导，当前客户端将退出并自动完成更新重启。"

    if suffix != ".zip":
        raise RuntimeError(f"不支持的更新包格式: {downloaded_file.name}")

    stage_dir = Path(tempfile.mkdtemp(prefix="CodexAutoRunner_upd_"))
    try:
        src_root = extract_update_zip(downloaded_file, stage_dir / "payload")
        if (src_root / "CodexAutoRunner.exe").is_file():
            relaunch_exe, relaunch_args = app_dir / "CodexAutoRunner.exe", []
        elif not (src_root / "codex_client.pyw").is_file() or not relaunch_args:
            raise ValueError("压缩包缺少适用的客户端入口")
        ps_script = _write_update_script(stage_dir, src_root, app_dir.resolve(), current_pid, relaunch_exe, relaunch_args)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    subprocess.Popen(
        [
            "powershell",
            "-NoProfile",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ps_script),
        ],
        creationflags=CREATE_NO_WINDOW,
    )
    return "更新包已解压，客户端将自动退出、覆盖更新并重新启动（个人配置与账号数据已保留）。"
