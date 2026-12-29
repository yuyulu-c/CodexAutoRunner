#!/usr/bin/env python3
"""
RelayShift (Cockpit Tools CLI) 桥接模块 + Windows 内置 OCR 侧边栏项目解析模块

完全基于 RelayShift 官方 CLI (`cockpit-cli-bundled.exe --json`) 与 Windows 内置 OCR，
无后台轮询开销，仅在按需检查/切换时运行一次。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Optional

import numpy as np
from PIL import Image, ImageOps

DEFAULT_RELAYSHIFT_DIR = str(Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Programs" / "Cockpit Tools Multi-Relay")
DEFAULT_CLI_NAME = "cockpit-cli-bundled.exe"
DEFAULT_GUI_NAME = "cockpit-tools.exe"
WIN_OCR_SCRIPT = Path(__file__).resolve().parent / "win_ocr.ps1"

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SW_SHOWMINNOACTIVE = 7


@dataclass
class CodexAccountInfo:
    account_id: str
    email: str
    name: str
    plan: str
    tags: list[str] = field(default_factory=list)
    is_bound: bool = False
    hourly_pct: Optional[int] = None
    hourly_reset_at: Optional[int] = None
    weekly_pct: Optional[int] = None
    weekly_reset_at: Optional[int] = None
    reset_credits: int = 0
    quota_status: str = "unknown"
    updated_at: Optional[int] = None
    is_subscription_invalid: bool = False
    error_reason: str = ""

    @property
    def effective_pct(self) -> int:
        """实际可用余额百分比：同时受 5h 和 Weekly 约束，取两者较小值。"""
        h = self.hourly_pct if self.hourly_pct is not None else 0
        if self.weekly_pct is None:
            return max(0, h)
        return max(0, min(h, self.weekly_pct))

    @property
    def has_usable_quota(self) -> bool:
        if self.is_subscription_invalid:
            return False
        if self.quota_status not in ("available", "ok", ""):
            return False
        return self.effective_pct > 0

    def meets_quota_threshold(self, min_hourly_pct: int = 0, min_weekly_pct: int = 0) -> bool:
        """是否满足任务执行额度条件：必须可用，且 5h 严格高于 min_hourly_pct、周额严格高于 min_weekly_pct。"""
        if not self.has_usable_quota:
            return False
        mh = max(0, min(99, int(min_hourly_pct or 0)))
        mw = max(0, min(99, int(min_weekly_pct or 0)))
        if mh > 0:
            if self.hourly_pct is None or self.hourly_pct <= mh:
                return False
        if mw > 0:
            if self.weekly_pct is None or self.weekly_pct <= mw:
                return False
        return True

    def next_recovery_ts_for(
        self,
        min_hourly_pct: int = 0,
        min_weekly_pct: int = 0,
        now_ts: Optional[float] = None,
    ) -> Optional[int]:
        """计算该账号下一次满足 (5h > min_hourly_pct 且 周额 > min_weekly_pct) 的最早重置时间戳。"""
        now = time.time() if now_ts is None else now_ts
        if self.is_subscription_invalid or self.quota_status not in ("available", "ok", ""):
            return None
        if self.meets_quota_threshold(min_hourly_pct, min_weekly_pct):
            return int(now)

        mh = max(0, min(99, int(min_hourly_pct or 0)))
        mw = max(0, min(99, int(min_weekly_pct or 0)))
        h = self.hourly_pct if self.hourly_pct is not None else 0
        w = self.weekly_pct

        if self.hourly_pct is None or (mw and w is None):
            return None
        required = []
        if h <= mh:
            required.append(self.hourly_reset_at)
        if w is not None and w <= mw:
            required.append(self.weekly_reset_at)
        if not required or any(not ts or not now < ts < 253402214400 for ts in required):
            return None
        return int(max(required))

    def next_recovery_ts(self, now_ts: Optional[float] = None) -> Optional[int]:
        """计算该账号下一次恢复可用余额的 Unix 时间戳。"""
        return self.next_recovery_ts_for(0, 0, now_ts=now_ts)

    def format_status_text(self) -> str:
        if self.is_subscription_invalid:
            return self.error_reason or "订阅失效"
        if self.quota_status not in ("available", "ok", ""):
            return f"状态:{self.quota_status}"
        if self.has_usable_quota:
            return "有余额可用"
        if self.weekly_pct is not None and self.weekly_pct <= 0:
            return "周额度耗尽"
        return "5h额度耗尽"

    def format_next_reset(self) -> str:
        ts = self.next_recovery_ts()
        if not ts:
            return "--"
        if self.has_usable_quota:
            return "立即可用"
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


class RelayShiftClient:
    """封装 RelayShift 官方 CLI (`cockpit-cli-bundled.exe`) 调用。"""

    def __init__(self, relayshift_dir: str = DEFAULT_RELAYSHIFT_DIR) -> None:
        self.base_dir = Path(relayshift_dir or DEFAULT_RELAYSHIFT_DIR)

    @property
    def cli_path(self) -> Path:
        if self.base_dir.is_file():
            return self.base_dir
        return self.base_dir / DEFAULT_CLI_NAME

    @property
    def gui_path(self) -> Path:
        parent = self.base_dir.parent if self.base_dir.is_file() else self.base_dir
        return parent / DEFAULT_GUI_NAME

    def is_available(self) -> bool:
        return self.cli_path.is_file()

    def _run_json(self, args: list[str], timeout: int = 30) -> Any:
        if not self.cli_path.is_file():
            raise FileNotFoundError(f"未找到 RelayShift CLI: {self.cli_path}")

        cmd = [str(self.cli_path), *args, "--json"]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        stdout = (proc.stdout or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"RelayShift CLI 失败 (code={proc.returncode})")
        if not stdout:
            return {}
        return json.loads(stdout)

    def check_doctor(self) -> dict[str, Any]:
        return self._run_json(["doctor"], timeout=15)

    def ensure_daemon_connected(self, auto_launch_gui: bool = True, wait_sec: int = 12) -> bool:
        try:
            doc = self.check_doctor()
            if doc.get("connected"):
                return True
        except Exception:
            pass

        if not auto_launch_gui or not self.gui_path.is_file():
            return False

        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = SW_SHOWMINNOACTIVE
            subprocess.Popen(
                [str(self.gui_path)],
                cwd=str(self.gui_path.parent),
                startupinfo=si,
                close_fds=True,
            )
        except Exception:
            return False

        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            time.sleep(1.5)
            try:
                if self.check_doctor().get("connected"):
                    return True
            except Exception:
                pass
        return False

    def get_codex_status(self) -> dict[str, Any]:
        return self._run_json(["account", "codex-status"], timeout=15)

    def get_account_quota(self, account_id: str, refresh: bool = False) -> dict[str, Any]:
        args = ["account", "quota", "codex", account_id]
        if refresh:
            args.append("--refresh")
        return self._run_json(args, timeout=30)

    def list_codex_accounts(
        self,
        refresh_quota: bool = False,
        only_refresh_ids: Optional[set[str]] = None,
        hidden_account_ids: Optional[set[str]] = None,
        priority_order: Optional[list[str]] = None,
    ) -> tuple[list[CodexAccountInfo], Optional[str]]:
        """
        返回 (accounts, bound_account_id)。
        - hidden_account_ids: 客户端本地已隐藏/移除的失效账号 ID 集合（跳过查询与显示，绝不改动 RelayShift）。
        - 当在线 --refresh 失败且判定为订阅失效/不可用时，标记 acc.is_subscription_invalid=True。
        """
        status = self.get_codex_status()
        bound_id = status.get("boundAccountId")
        raw_list = self._run_json(["account", "list", "codex"], timeout=15)
        hidden = hidden_account_ids or set()

        INVALID_QUOTA_STATUSES = {
            "forbidden",
            "unauthorized",
            "expired",
            "invalid",
            "unavailable",
            "banned",
            "deactivated",
            "payment_required",
        }
        EXPIRED_PLAN_NAMES = {"free", "none", "expired", "inactive"}

        accounts: list[CodexAccountInfo] = []

        for item in raw_list:
            aid = str(item.get("id", ""))
            if aid in hidden:
                continue

            plan_str = str(item.get("plan", ""))
            acc = CodexAccountInfo(
                account_id=aid,
                email=str(item.get("email", "")),
                name=str(item.get("name", "")),
                plan=plan_str,
                tags=list(item.get("tags") or []),
                is_bound=(aid == bound_id),
            )
            if plan_str.strip().lower() in EXPIRED_PLAN_NAMES:
                acc.is_subscription_invalid = True
                acc.error_reason = f"订阅已降级({plan_str})"

            do_refresh = refresh_quota and (only_refresh_ids is None or aid in only_refresh_ids)
            q_res: Optional[dict[str, Any]] = None
            refresh_err = ""
            try:
                q_res = self.get_account_quota(aid, refresh=do_refresh)
            except Exception:
                acc.quota_status = "error"
                # 刷新失败时尝试读一次本地缓存状态，用于辅助区分「单号订阅失效」还是「整体断网」
                cached_status = ""
                if do_refresh:
                    try:
                        q_res = self.get_account_quota(aid, refresh=False)
                        cached_status = str((q_res.get("quota") or {}).get("status", ""))
                    except Exception:
                        pass

            if q_res is not None:
                q_obj = q_res.get("quota") or {}
                q_st = str(q_obj.get("status", "unknown"))
                if acc.quota_status != "error":
                    acc.quota_status = q_st
                acc.updated_at = q_obj.get("updatedAt")
                data = q_obj.get("data") or {}
                hourly = data.get("hourly") or {}
                weekly = data.get("weekly") or {}
                if "remainingPercent" in hourly and hourly["remainingPercent"] is not None:
                    acc.hourly_pct = int(hourly["remainingPercent"])
                if "resetAt" in hourly and hourly["resetAt"] is not None:
                    acc.hourly_reset_at = int(hourly["resetAt"])
                if "remainingPercent" in weekly and weekly["remainingPercent"] is not None:
                    acc.weekly_pct = int(weekly["remainingPercent"])
                if "resetAt" in weekly and weekly["resetAt"] is not None:
                    acc.weekly_reset_at = int(weekly["resetAt"])
                if "resetCreditsAvailable" in data and data["resetCreditsAvailable"] is not None:
                    acc.reset_credits = int(data["resetCreditsAvailable"])

                if q_st.lower() in INVALID_QUOTA_STATUSES:
                    acc.is_subscription_invalid = True
                    acc.error_reason = f"订阅失效({q_st})"

            accounts.append(acc)
        accounts = sort_accounts_by_priority(accounts, priority_order=priority_order)
        return accounts, bound_id

    def switch_codex_account(self, account_id: str, launch: bool = False) -> dict[str, Any]:
        """
        切换 Codex 账号（默认不带 `--launch`，避免触发 Cockpit v1.5.11 对 Store 版 Codex 双入口
        App+Skydive 报 `Ambiguous registered Codex GUI applications` 的已知缺陷）。
        - 若 Cockpit 已配置 `codex_restart_specified_app_on_switch` + `chatgpt-desktop.exe`，不带 `--launch` 也会由 Cockpit 自动平滑重启 Codex；
        - 若仍遇到 Store 启动报错或 `client_launch_failed` 警告，核对 `boundAccountId` 已切成功后标记 `need_manual_restart_codex=True`，交由客户端直接拉起 `!App`。
        """
        args = ["account", "switch", "codex", account_id]
        if launch:
            args.append("--launch")

        try:
            res = self._run_json(args, timeout=45)
        except Exception as exc:
            err_s = str(exc)
            # 若凭据其实已经写入成功、仅在 Store 启动阶段因 Skydive 歧义报错，核验 boundAccountId 后视为凭据切号成功
            if "Ambiguous registered Codex GUI applications" in err_s or "CODEX_MANAGED_STORE_LAUNCH_UNSAFE" in err_s:
                try:
                    st = self.get_codex_status()
                    if st.get("boundAccountId") == account_id:
                        return {
                            "accountId": account_id,
                            "effect": "client_credentials_applied",
                            "warnings": ["client_launch_failed"],
                            "need_manual_restart_codex": True,
                            "launch_fallback_reason": err_s,
                        }
                except Exception:
                    pass
                if launch:
                    res = self._run_json(["account", "switch", "codex", account_id], timeout=45)
                    if not isinstance(res, dict):
                        res = {"effect": "client_credentials_applied"}
                    res["need_manual_restart_codex"] = True
                    res["launch_fallback_reason"] = err_s
                    return res
            raise

        if not isinstance(res, dict):
            res = {"effect": "client_credentials_applied"}
        warnings = res.get("warnings") or []
        launch_failed = any("launch_failed" in str(w).lower() for w in warnings)
        res.setdefault("need_manual_restart_codex", bool(launch_failed))
        return res


def sort_accounts_by_priority(
    accounts: list[CodexAccountInfo],
    priority_order: Optional[list[str]] = None,
) -> list[CodexAccountInfo]:
    """按账号优先级顺序排列（无效订阅始终沉底；未列入优先级的账号排在已排序账号之后）。"""
    rank = {str(aid): i for i, aid in enumerate(priority_order or []) if aid}
    has_rank = bool(rank)
    return sorted(
        accounts,
        key=lambda a: (
            1 if a.is_subscription_invalid else 0,
            rank.get(a.account_id, 10**9),
            0 if (not has_rank and a.is_bound) else 1,
            -a.effective_pct,
            -(a.hourly_pct or 0),
            -(a.weekly_pct or 0),
            a.email,
        ),
    )


def pick_best_usable_account(
    accounts: list[CodexAccountInfo],
    prefer_bound: bool = True,
    min_hourly_pct: int = 0,
    min_weekly_pct: int = 0,
    priority_order: Optional[list[str]] = None,
) -> Optional[CodexAccountInfo]:
    """
    选择最优的可用账号（必须可用，且满足 5h > min_hourly_pct 且 周额 > min_weekly_pct）：
      - 若配置了 priority_order（与界面账号表从上到下顺序一致），在所有满足额度条件的账号中严格优先选用优先级最高的账号；
      - 否则按 prefer_bound 与可用余额择优。
    """
    usable = [a for a in accounts if a.meets_quota_threshold(min_hourly_pct, min_weekly_pct)]
    if not usable:
        return None
    rank = {str(aid): i for i, aid in enumerate(priority_order or []) if aid}
    if rank:
        usable.sort(
            key=lambda a: (
                rank.get(a.account_id, 10**9),
                0 if a.is_bound else 1,
                -a.effective_pct,
                -(a.hourly_pct or 0),
                -(a.weekly_pct or 0),
                a.email,
            )
        )
        return usable[0]
    if prefer_bound:
        for a in usable:
            if a.is_bound:
                return a
    usable.sort(
        key=lambda a: (
            a.effective_pct,
            a.hourly_pct or 0,
            a.weekly_pct or 0,
        ),
        reverse=True,
    )
    return usable[0]


def find_earliest_recovery(
    accounts: list[CodexAccountInfo],
    now_ts: Optional[float] = None,
    min_hourly_pct: int = 0,
    min_weekly_pct: int = 0,
) -> tuple[Optional[CodexAccountInfo], Optional[int]]:
    """在所有账号中找出最早恢复满足 (5h > min_hourly_pct 且 周额 > min_weekly_pct) 的账号及其 resetAt 时间戳。"""
    now = time.time() if now_ts is None else now_ts
    best_acc: Optional[CodexAccountInfo] = None
    best_ts: Optional[int] = None
    for acc in accounts:
        ts = acc.next_recovery_ts_for(min_hourly_pct, min_weekly_pct, now_ts=now)
        if ts is None:
            continue
        if best_ts is None or ts < best_ts:
            best_ts = ts
            best_acc = acc
    return best_acc, best_ts


# ============================================================================
# Windows 内置 OCR 与 Codex 左侧边栏项目/会话解析
# ============================================================================

@dataclass
class OcrLine:
    x1: int
    y1: int
    x2: int
    y2: int
    raw_text: str
    clean_text: str
    from_control: bool = False
    list_item: bool = False

    @property
    def cx(self) -> int:
        return (self.x1 + self.x2) // 2

    @property
    def cy(self) -> int:
        return (self.y1 + self.y2) // 2


@dataclass
class SidebarThread:
    title: str
    rect: tuple[int, int, int, int]    # 屏幕绝对坐标
    center: tuple[int, int]            # 屏幕绝对坐标


@dataclass
class SidebarProject:
    name: str
    rect: tuple[int, int, int, int]    # 屏幕绝对坐标
    center: tuple[int, int]            # 屏幕绝对坐标
    threads: list[SidebarThread] = field(default_factory=list)


_CJK_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")
_CJK_ASCII_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])\s+(?=[\u4e00-\u9fff])")
_ICON_PREFIX_RE = re.compile(r"^[巴口□○●◎Oo0回曰日☐☑📁📂]+\s*")


def normalize_ocr_text(text: str, strip_icon_prefix: bool = False) -> str:
    s = (text or "").strip()
    s = _CJK_SPACE_RE.sub("", s)
    s = _CJK_ASCII_SPACE_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    if strip_icon_prefix:
        s = _ICON_PREFIX_RE.sub("", s).strip()
    return s


def project_key(name: str) -> str:
    # OCR may insert spaces between adjacent CJK and ASCII characters.
    return normalize_ocr_text(name).casefold()


def project_ocr_similarity(visible: str, target: str, names: list[str]) -> float:
    """Rank an OCR label for navigation only. Never alias database or queue keys."""
    def compact(s):
        return "".join(project_key(s).split())

    def score(a, b):
        return SequenceMatcher(None, a, b, autojunk=False).ratio()

    want, seen = compact(target), compact(visible)
    if (min(len(want), len(seen)) < 5 or max(len(want), len(seen)) > 180
            or abs(len(want) - len(seen)) > 2 or visible.startswith("__")
            or re.findall(r"\d+", want) != re.findall(r"\d+", seen)):
        return 0.0
    match = score(want, seen)
    if match < 0.80:
        return 0.0
    keys = [compact(n) for n in names if n]
    if keys.count(want) != 1:
        return 0.0
    for other in keys:
        if other == want:
            continue
        if (other == seen or score(want, other) >= 0.75 or score(seen, other) >= min(0.75, match - 0.12)
                or (min(len(want), len(other)) >= 4 and (want.startswith(other) or other.startswith(want)))):
            return 0.0
    return match


def title_key(title: str) -> str:
    return re.sub(r"[\W_]+", "", title.casefold())


def matches_unique_title(visible: str, target: str, titles: list[str]) -> bool:
    """Accept clipping only if the visible prefix identifies exactly one DB row."""
    key = title_key(visible)
    desired = title_key(target)
    if not key or not desired:
        return False
    if desired.startswith(key):
        if key != desired and len(key) < 12:
            return False
        return sum(title_key(t).startswith(key) for t in titles) == 1
    # Long headers sometimes lose a few glyphs in OCR. Require BOTH ends,
    # an unambiguous prefix and deletion-only differences (no substitutions).
    if not (len(key) >= 32 and 0 < len(desired) - len(key) <= 6
            and desired.startswith(key[:12]) and desired.endswith(key[-12:])):
        return False
    if sum(title_key(t).startswith(key[:12]) for t in titles) != 1:
        return False
    remaining = iter(desired)
    return all(c in remaining for c in key)


def match_keyword(text: str, keyword: str) -> bool:
    """忽略大小写、空格和常见标点进行模糊包含匹配。"""
    if not keyword:
        return False
    a = re.sub(r"[\s\-_.:：,，。·《》<>()（）\[\]【】\"']+", "", normalize_ocr_text(text)).lower()
    b = re.sub(r"[\s\-_.:：,，。·《》<>()（）\[\]【】\"']+", "", normalize_ocr_text(keyword)).lower()
    if not b:
        return False
    return b in a


def run_windows_ocr(image: Image.Image, lang_tag: str = "zh-Hans-CN") -> list[OcrLine]:
    """调用 Windows 内置 OCR (win_ocr.ps1) 识别图片文字与精确坐标。"""
    if not WIN_OCR_SCRIPT.is_file():
        raise FileNotFoundError(f"未找到 OCR 脚本: {WIN_OCR_SCRIPT}")

    tmp_path = WIN_OCR_SCRIPT.parent / f"_ocr_tmp_{os.getpid()}_{time.time_ns()}.png"
    try:
        image.save(tmp_path)
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(WIN_OCR_SCRIPT),
                "-ImagePath",
                str(tmp_path),
                "-LangTag",
                lang_tag,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Windows OCR 失败 (code={proc.returncode})")

        out = (proc.stdout or "").strip()
        if not out:
            return []
        raw_items = json.loads(out)
        if isinstance(raw_items, dict):
            raw_items = [raw_items]

        lines: list[OcrLine] = []
        for it in raw_items:
            raw_txt = str(it.get("text", ""))
            lines.append(
                OcrLine(
                    x1=int(it["x1"]),
                    y1=int(it["y1"]),
                    x2=int(it["x2"]),
                    y2=int(it["y2"]),
                    raw_text=raw_txt,
                    clean_text=normalize_ocr_text(raw_txt),
                )
            )
        lines.sort(key=lambda ln: (ln.y1, ln.x1))
        return lines
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass


@dataclass
class LocalCodexThread:
    thread_id: str
    title: str
    updated_at_ms: int = 0
    is_pinned: bool = False


@dataclass
class LocalCodexProject:
    project_id: str
    name: str
    position: int
    updated_at_ms: int = 0
    roots: list[str] = field(default_factory=list)
    threads: list[LocalCodexThread] = field(default_factory=list)


@dataclass
class CodexWorkStatus:
    # is_working is a safety interlock: an unreadable state must block switching too.
    is_working: bool
    thread_id: str = ""
    project_name: str = ""
    thread_title: str = ""
    rollout_path: str = ""
    last_event: str = ""          # task_started | task_complete | turn_aborted | turn_failed | error | ""
    last_event_ts: str = ""       # ISO UTC timestamp string
    last_user_msg_ts: str = ""    # 最近一条 user_message 的时间戳（用于精准确认消息已入队）
    file_size: int = 0
    file_mtime: float = 0.0

    @property
    def uncertain(self) -> bool:
        return self.is_working and self.last_event in ("state_unavailable", "rollout_uncertain")

    @property
    def label(self) -> str:
        if self.uncertain:
            return "待核实"
        return "工作中" if self.is_working else "空闲"

    def describe(self) -> str:
        if not self.is_working:
            return "空闲"
        if self.last_event == "state_unavailable":
            return "本地状态读取失败，暂时无法确认空闲"
        if self.last_event == "rollout_uncertain":
            return "会话事件记录不完整，暂时无法确认空闲"
        where = f"项目「{self.project_name}」" if self.project_name else "未关联项目的会话"
        when = _event_time(self.last_event_ts)
        at = datetime.fromtimestamp(when).strftime("%H:%M:%S ") if when else ""
        action = "收到新指令" if self.last_event == "user_message" else "开始任务"
        return f"{where}（{at}{action}，尚无结束记录）"


def _event_time(value: str) -> float:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0.0


def _matches_rollout_input(text: str, expected: str) -> bool:
    """Compare the submitted text with its plain or Markdown hard-break form."""
    actual = text.replace("\r\n", "\n").strip()
    plain = expected.replace("\r\n", "\n").strip()
    if actual == plain:
        return True
    # The desktop editor can serialize a pasted line break as backslash + LF.
    # Encode the expected text; never remove literal backslashes from either side.
    return "\n" in plain and actual == plain.replace("\n", "\\\n")


def rollout_confirms_prompt(current: CodexWorkStatus, previous: CodexWorkStatus,
                            sent_at: float, expected: str) -> bool:
    """Require a new turn and its user input, not just a stop icon or task_started."""
    if not current.rollout_path or not expected.strip() or current.file_mtime < sent_at - 1:
        return False
    same = current.thread_id == previous.thread_id
    offset = previous.file_size if same else 0
    started = matched = False
    turn_id = None
    try:
        with Path(current.rollout_path).open("rb") as stream:
            # Bound reads even if a large pre-existing transcript was reindexed.
            start = max(offset, current.file_size - 8 * 1024 * 1024)
            stream.seek(start)
            if start > offset:
                stream.readline()
            for line in stream:
                if b'"event_msg"' not in line and b'"response_item"' not in line:
                    continue
                record = json.loads(line)
                if _event_time(str(record.get("timestamp", ""))) < sent_at - 1:
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind, typ = record.get("type"), payload.get("type")
                if kind == "event_msg" and typ == "task_started":
                    if payload.get("thread_id") and payload["thread_id"] != current.thread_id:
                        return False
                    started, matched = True, False
                    turn_id = payload.get("turn_id")
                    continue
                if not started:
                    continue
                if kind == "event_msg" and typ in ("task_complete", "turn_aborted", "turn_failed"):
                    started = False
                    continue
                if kind == "event_msg" and typ == "user_message":
                    text = payload.get("message")
                elif kind == "event_msg" and typ == "item_completed":
                    item = payload.get("item")
                    if not isinstance(item, dict) or item.get("type") != "UserMessage":
                        continue
                    # This representation is usable by itself only with both IDs.
                    if not (turn_id and current.thread_id and payload.get("turn_id") and payload.get("thread_id")):
                        continue
                    parts = item.get("content")
                    if not isinstance(parts, list) or not parts or not all(
                            isinstance(part, dict) and part.get("type") == "text" for part in parts):
                        continue
                    text = "".join(part["text"] for part in parts)
                elif kind == "response_item" and typ == "message" and payload.get("role") == "user":
                    text = "".join(part["text"] for part in payload.get("content", [])
                                   if isinstance(part, dict) and part.get("type") == "input_text")
                else:
                    continue
                if not isinstance(text, str):
                    return False
                if text.startswith("<environment_context>") and text.rstrip().endswith("</environment_context>"):
                    continue
                if (payload.get("thread_id") and payload["thread_id"] != current.thread_id
                        or payload.get("turn_id") and payload["turn_id"] != turn_id):
                    return False
                if not _matches_rollout_input(text, expected):
                    return False
                matched = True
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
        return False
    return matched


def _strip_win_extended_prefix(path_str: str) -> str:
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _normalize_win_path(path_str: str) -> str:
    s = _strip_win_extended_prefix((path_str or "").strip()).replace("/", "\\").rstrip("\\").lower()
    return s


def _resolve_project_from_cwd(
    cwd: str,
    root_entries: list[tuple[str, str, str]],
) -> tuple[str, str]:
    """
    当 threads.project_id 为 NULL 时（新版 Codex 常见），根据 threads.cwd 反查所属项目。
    root_entries 按路径长度降序排列: [(norm_root_path, project_id, project_name), ...]
    """
    norm_cwd = _normalize_win_path(cwd)
    if not norm_cwd:
        return "", ""
    for norm_root, pid, pname in root_entries:
        if not norm_root:
            continue
        if norm_cwd == norm_root or norm_cwd.startswith(norm_root + "\\"):
            return pid, pname
    return "", ""


@dataclass
class _RolloutTail:
    size: int
    mtime: float
    event: str = ""
    event_ts: str = ""
    user_ts: str = ""
    activity_time: float = 0.0


# These records can be written just by opening a window or changing its settings.
_PASSIVE_EVENTS = {"session_meta", "thread_settings_applied", "compaction", "compacted",
                   "thread_name_updated", "thread_rolled_back"}
_LIFECYCLE = {"task_started", "task_complete", "turn_aborted", "turn_failed", "error"}


def _inspect_rollout_tail(
    rollout_file: Path,
    window_sizes: tuple[int, ...] = (256 * 1024, 2 * 1024 * 1024, 8 * 1024 * 1024),
) -> _RolloutTail:
    """Only a complete, purely administrative trace is safe to ignore without a turn boundary."""
    with rollout_file.open("rb") as f:
        st = os.fstat(f.fileno())
        size = st.st_size
        for tail_bytes in window_sizes:
            tail = _RolloutTail(size, st.st_mtime)
            offset = max(0, size - tail_bytes)
            f.seek(offset)
            lines = f.read(size - offset).split(b"\n")
            if offset:
                lines = lines[1:]
            pending_user = False
            for line in reversed(lines):
                if not line.strip():
                    continue
                if tail.activity_time and b'"event_msg"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                    if not isinstance(obj, dict) or not isinstance(obj.get("type"), str):
                        raise ValueError
                except (ValueError, RecursionError):
                    tail.event = "rollout_uncertain"
                    return tail
                kind = obj["type"]
                payload = obj.get("payload")
                event = payload.get("type") if kind == "event_msg" and isinstance(payload, dict) else kind
                if not isinstance(event, str):
                    event = "unknown"
                if event in _PASSIVE_EVENTS:
                    if not tail.event:
                        tail.event = event
                    continue
                # A later settings change must not refresh an abandoned turn's timeout.
                ts = str(obj.get("timestamp") or "")
                if not tail.activity_time:
                    tail.activity_time = _event_time(ts) or tail.mtime
                if kind != "event_msg":
                    continue
                if event == "user_message" and not pending_user:
                    tail.user_ts = ts
                    pending_user = True
                if event in _LIFECYCLE:
                    if pending_user and event != "task_started":
                        tail.event, tail.event_ts = "user_message", tail.user_ts
                    else:
                        tail.event, tail.event_ts = event, ts
                    return tail
            if pending_user:
                tail.event, tail.event_ts = "user_message", tail.user_ts
                return tail
            if offset == 0:
                if tail.event and not tail.activity_time:
                    return tail
                break
    # A partial write, an unknown format or a turn larger than the scan window is not idle proof.
    return _RolloutTail(size, st.st_mtime, event="rollout_uncertain")


def _read_rollout_identity(rollout_file: Path) -> tuple[str, str, str]:
    """Read only metadata for a rollout that has not yet appeared in SQLite."""
    try:
        with rollout_file.open("rb") as f:
            obj = json.loads(f.readline(8 * 1024 * 1024))
        if isinstance(obj, dict) and obj.get("type") == "session_meta":
            payload = obj.get("payload")
            if isinstance(payload, dict):
                return (str(payload.get("cwd") or ""), str(payload.get("thread_source") or ""),
                        str(payload.get("id") or payload.get("session_id") or ""))
    except (OSError, ValueError, RecursionError):
        pass
    return "", "", ""


def _discover_all_codex_homes() -> list[Path]:
    """发现默认 ~/.codex 及所有多开隔离实例的 CODEX_HOME 目录。"""
    homes: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        if p.is_dir():
            k = os.path.normcase(os.path.normpath(str(p)))
            if k not in seen:
                seen.add(k)
                homes.append(p)

    _add(Path.home() / ".codex")
    auto_inst = Path.home() / ".codex_auto_runner" / "instances"
    if auto_inst.is_dir():
        for p in sorted(auto_inst.glob("*/codex_home")):
            _add(p)
    cockpit_inst = Path.home() / ".cockpit_tools" / "instances" / "codex"
    if cockpit_inst.is_dir():
        for p in sorted(cockpit_inst.glob("*")):
            if p.is_dir():
                _add(p)
    return homes


def _get_codex_work_status_single(
    target_project: str = "",
    thread_keyword: str = "",
    codex_dir: Optional[Path] = None,
    stale_working_sec: float = 1800.0,
    scope: str = "any",
    target_roots: Optional[set[str]] = None,
) -> CodexWorkStatus:
    """
    从 Codex 本地 state_*.sqlite 与 rollout-*.jsonl 零开销判断 Codex 当前是否在工作中。
    参数 scope:
      - "project": 仅检测 target_project（若留空则退回 "any"）下是否有会话在工作（用于同账号不同项目并行执行 + 同项目阻塞）；
      - "any":     检测当前账号下任意项目/会话是否在工作（用于跨账号切号前保护与顶部全局工作态徽标）。
    """
    db_path = find_codex_state_db(codex_dir)
    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2.0) if db_path else None
        proj_name_by_id: dict[str, str] = {}
        for pid, pname in (con.execute("SELECT id, name FROM projects") if con else []):
            if pid and pname:
                proj_name_by_id[str(pid)] = str(pname).strip()

        root_entries: list[tuple[str, str, str]] = []
        try:
            for pid, rpath in (con.execute("SELECT project_id, path FROM project_roots") if con else []):
                pid_s = str(pid or "")
                nr = _normalize_win_path(str(rpath or ""))
                if nr and pid_s in proj_name_by_id:
                    root_entries.append((nr, pid_s, proj_name_by_id[pid_s]))
            root_entries.sort(key=lambda x: len(x[0]), reverse=True)
        except Exception:
            pass

        cols = {row[1] for row in con.execute("PRAGMA table_info(threads)")} if con else set()
        source = "t.thread_source" if "thread_source" in cols else "NULL"
        rows = con.execute(
            "SELECT t.id, t.project_id, p.name, t.cwd, t.name, t.title, t.rollout_path, t.updated_at_ms, "
            f"t.archived, {source} "
            "FROM threads t "
            "LEFT JOIN projects p ON t.project_id = p.id "
            "ORDER BY t.updated_at_ms DESC"
        ).fetchall() if con else []
    except (sqlite3.Error, OSError):
        # An unreadable live DB is not evidence of idleness.
        return CodexWorkStatus(is_working=True, last_event="state_unavailable", project_name=target_project)
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

    now = time.time()
    proj_kw = target_project.strip()
    th_kw = thread_keyword.strip()
    eff_scope = "project" if scope == "project" and proj_kw else "any"
    aliases = {project_key(proj_kw)}
    roots = set(target_roots or ())
    roots.update(r for r, _, name in root_entries if project_key(name) in aliases)
    aliases.update(project_key(name) for r, _, name in root_entries if r in roots)

    def project_for(name: str, cwd: str) -> str:
        norm = _normalize_win_path(cwd)
        if proj_kw and any(norm == r or norm.startswith(r + "\\") for r in roots):
            return proj_kw
        return name or _resolve_project_from_cwd(cwd, root_entries)[1]

    # Reserve even filtered paths/IDs: directory discovery must not re-add internal or archived threads.
    indexed_paths = {_normalize_win_path(row[6]) for row in rows if row[6]}
    indexed_ids = {str(row[0]) for row in rows}
    resolved_rows: list[tuple[str, str, str, str, int]] = []
    for tid, _pid, pname, cwd, tname, ttitle, rpath, upd_ms, archived, source in rows:
        disp = (tname or ttitle or "").strip()
        if archived or source == "guardian_review" or (not source and disp.casefold() == "guardian review"):
            continue
        resolved_pname = project_for(str(pname or "").strip(), str(cwd or ""))
        resolved_rows.append((str(tid), resolved_pname, disp, str(rpath or ""), int(upd_ms or 0)))

    preferred: list[tuple[str, str, str, str, int]] = []
    same_proj_other_threads: list[tuple[str, str, str, str, int]] = []
    recent_others: list[tuple[str, str, str, str, int]] = []
    for r in resolved_rows:
        _tid, resolved_pname, disp, _rpath, upd_ms = r
        is_proj_match = bool(proj_kw and project_key(resolved_pname) in aliases)
        is_th_match = bool(th_kw and disp and match_keyword(disp, th_kw))
        if (proj_kw and is_proj_match and (not th_kw or is_th_match)) or (not proj_kw and th_kw and is_th_match):
            preferred.append(r)
        elif proj_kw and is_proj_match:
            same_proj_other_threads.append(r)
        elif eff_scope == "any" or not resolved_pname:
            recent_others.append(r)

    check_order: list[tuple[str, str, str, str, int]] = []
    seen_ids: set[str] = set()
    seen_paths: set[str] = set()
    base_candidates = preferred + same_proj_other_threads + recent_others

    for r in base_candidates:
        if r[0] not in seen_ids:
            seen_ids.add(r[0])
            check_order.append(r)

    # 补充扫描今天/昨天 sessions 目录下刚写入的最新 rollout（防止新建会话尚未写入 SQLite 时漏检）
    base_dir = codex_dir or (Path.home() / ".codex")
    sessions_root = base_dir / "sessions"
    if sessions_root.is_dir():
        try:
            recent_rollouts: list[tuple[float, Path]] = []
            today_dt = datetime.now()
            for day_off in (0, 1):
                d = today_dt - timedelta(days=day_off)
                day_dir = sessions_root / f"{d.year:04d}" / f"{d.month:02d}" / f"{d.day:02d}"
                if day_dir.is_dir():
                    for rp in day_dir.glob("rollout-*.jsonl"):
                        try:
                            mt = rp.stat().st_mtime
                            if (now - mt) < stale_working_sec:
                                recent_rollouts.append((mt, rp))
                        except Exception:
                            pass
            recent_rollouts.sort(key=lambda x: x[0], reverse=True)
            for _mt, rp in recent_rollouts:
                if _normalize_win_path(str(rp)) in indexed_paths:
                    continue
                cwd, source, session_id = _read_rollout_identity(rp)
                if source == "guardian_review" or session_id in indexed_ids:
                    continue
                rp_pname = project_for("", cwd)
                if eff_scope == "project" and rp_pname and project_key(rp_pname) not in aliases:
                    continue
                check_order.append((session_id or rp.stem, rp_pname, rp.stem, str(rp), int(_mt * 1000)))
        except Exception:
            pass

    first_status: Optional[CodexWorkStatus] = None
    for tid, resolved_pname, disp, rpath, upd_ms in check_order:
        clean_p = _strip_win_extended_prefix(rpath)
        if not clean_p:
            continue
        norm_p = _normalize_win_path(clean_p)
        if norm_p in seen_paths:
            continue
        seen_paths.add(norm_p)
        rp = Path(clean_p)
        try:
            if first_status is not None and now - max(rp.stat().st_mtime, upd_ms / 1000) >= stale_working_sec:
                continue
            tail = _inspect_rollout_tail(rp)
        except FileNotFoundError:
            continue
        except OSError:
            return CodexWorkStatus(True, last_event="state_unavailable")

        age = max(0.0, now - (tail.activity_time or tail.mtime))
        working = tail.event in ("task_started", "user_message", "rollout_uncertain") and age < stale_working_sec

        st = CodexWorkStatus(
            is_working=working,
            thread_id=tid,
            project_name=resolved_pname,
            thread_title=disp,
            rollout_path=str(rp),
            last_event=tail.event,
            last_event_ts=tail.event_ts,
            last_user_msg_ts=tail.user_ts,
            file_size=tail.size,
            file_mtime=tail.mtime,
        )
        if working:
            return st
        if first_status is None:
            first_status = st

    return first_status or CodexWorkStatus(is_working=False)


def get_codex_work_status(
    target_project: str = "",
    thread_keyword: str = "",
    codex_dir: Optional[Path] = None,
    stale_working_sec: float = 1800.0,
    scope: str = "any",
    codex_homes: Optional[list[Path]] = None,
) -> CodexWorkStatus:
    """
    从 Codex 本地 state_*.sqlite 与 rollout-*.jsonl 零开销判断 Codex 当前是否在工作中。
    默认跨所有实例（~/.codex + 全部多开隔离 CODEX_HOME）联合检测：
      - scope="project": 只要任意账号/实例正在执行 target_project 即返回工作中（严格防同项目并发写冲突）；
      - scope="any":     检测指定范围（默认全部实例）下是否有任意项目在工作；
      - 传入 codex_dir 或 codex_homes=[single_home] 时，仅检测该指定实例的工作态。
    """
    if codex_dir is not None:
        homes = [codex_dir]
    elif codex_homes is not None:
        homes = [Path(h) for h in codex_homes if h]
    else:
        homes = _discover_all_codex_homes()

    roots: set[str] = set()
    if scope == "project" and target_project and len(homes) > 1:
        for home in homes:
            for proj in load_codex_local_projects(home):
                if project_key(proj.name) == project_key(target_project):
                    roots.update(_normalize_win_path(p) for p in proj.roots if p)

    best_idle: Optional[CodexWorkStatus] = None
    for home in homes:
        st = _get_codex_work_status_single(
            target_project=target_project,
            thread_keyword=thread_keyword,
            codex_dir=home,
            stale_working_sec=stale_working_sec,
            scope=scope,
            target_roots=roots,
        )
        if st.is_working:
            return st
        if best_idle is None or (st.file_mtime > best_idle.file_mtime):
            best_idle = st
    return best_idle or CodexWorkStatus(is_working=False)


def conversation_locked(text: str) -> bool:
    normalized = re.sub(r"\s+", "", text.casefold())
    return any(term in normalized for term in (
        "已在另一个应用中打开", "已在其他应用中打开", "请先在那边关闭会话",
        "openinanotherapp", "openedinanotherapp", "openinanotherwindow",
    ))


def conversation_locked_via_ocr(shot: Image.Image) -> bool:
    w, h = shot.size
    region = shot.crop((int(w * 0.22), int(h * 0.83), w, h))
    return conversation_locked(" ".join(line.clean_text for line in run_windows_ocr(region)))


def find_bottom_toolbar_anchor_via_ocr(
    window_shot: Image.Image,
    origin_x: int,
    origin_y: int,
) -> Optional[tuple[int, int]]:
    """
    当视觉边框定位失效（例如显示器待机分辨率变化或单行低对比度输入框）时，
    用 Windows OCR 扫描窗口底部 22% 寻找工具栏锚点文字（「帮我批准」/「GPT」/「Astra」），
    精确推算正上方文字输入行坐标，绝不误点到聊天记录区。
    """
    w, h = window_shot.size
    crop_x = int(w * 0.22)
    crop_y = int(h * 0.78)
    crop = window_shot.crop((crop_x, crop_y, int(w * 0.96), h))
    try:
        lines = run_windows_ocr(crop)
    except Exception:
        return None

    anchor_ys: list[int] = []
    for ln in lines:
        t = ln.clean_text.lower()
        if any(k in t for k in ("帮我批准", "批准", "approve", "gpt", "astra", "codex", "o3", "o4")):
            anchor_ys.append(crop_y + ln.cy)
    if not anchor_ys:
        return None

    toolbar_y = int(sorted(anchor_ys)[len(anchor_ys) // 2])
    input_x = origin_x + int(w * 0.56)
    input_y = origin_y + max(crop_y + 6, toolbar_y - max(30, int(h * 0.036)))
    return input_x, input_y


def ocr_check_card_for_quota_banner(
    window_shot: Image.Image,
    card_rect_abs: tuple[int, int, int, int],
    origin_x: int,
    origin_y: int,
) -> Optional[str]:
    """
    对输入框正上方卡片区域做快速 OCR，精准识别新版 Codex（含深色“升级”按钮）的额度用完横幅。
    """
    w, h = window_shot.size
    l = max(0, card_rect_abs[0] - origin_x)
    t = max(0, card_rect_abs[1] - origin_y)
    r = min(w, card_rect_abs[2] - origin_x)
    b = min(h, card_rect_abs[3] - origin_y)
    if r - l < 80 or b - t < 24:
        return None
    try:
        card = window_shot.crop((l + 3, t + 4, r - 3, b))
        if card.width < 800:
            card = card.resize((card.width * 2, card.height * 2), Image.Resampling.LANCZOS)
        lines = run_windows_ocr(card)
    except Exception:
        return None
    joined = " ".join(ln.clean_text for ln in lines if ln.clean_text)
    low = joined.lower()
    compact = re.sub(r"\s+", "", low)
    if (re.search(r"[已己]用完", compact) and "重置" in compact
            and ("新聊天" in compact or "添加额度" in compact)):
        return "使用额度已用完"
    for kw in (
        "使用额度已用完",
        "额度已用完",
        "用量已用完",
        "out of usage",
        "usage resets",
        "request more usage",
        "reached your usage limit",
    ):
        if kw in low or kw in compact:
            return kw
    return None


NETWORK_WARNINGS = (
    "正在重新连接", "reconnecting", "连接已断开", "connection lost",
    "network error", "请检查网络", "无法连接", "stream disconnected",
)


def ocr_check_card_for_network_issue(
    window_shot: Image.Image,
    card_rect_abs: Optional[tuple[int, int, int, int]],
    origin_x: int,
    origin_y: int,
) -> Optional[str]:
    """检测输入框正上方区域是否存在网络断连/正在重新连接提示，避免在网络卡死时继续发消息。"""
    w, h = window_shot.size
    if card_rect_abs is not None:
        l = max(0, card_rect_abs[0] - origin_x)
        t = max(0, card_rect_abs[1] - origin_y)
        r = min(w, card_rect_abs[2] - origin_x)
        b = min(h, card_rect_abs[3] - origin_y)
    else:
        l, t, r, b = int(w * 0.22), int(h * 0.68), int(w * 0.94), int(h * 0.86)
    if r - l < 80 or b - t < 20:
        return None
    try:
        lines = run_windows_ocr(window_shot.crop((l, t, r, b)))
    except Exception:
        return None
    joined = " ".join(ln.clean_text for ln in lines if ln.clean_text)
    low = joined.lower()
    for kw in NETWORK_WARNINGS:
        if kw in low:
            return joined[:80]
    return None


def find_new_chat_button_via_ocr(
    window_shot: Image.Image,
    origin_x: int,
    origin_y: int,
) -> Optional[tuple[int, int]]:
    """在左侧边栏顶部区域定位「新聊天 / New chat」按钮的屏幕绝对坐标。"""
    w, h = window_shot.size
    crop = window_shot.crop((0, 0, int(w * 0.22), int(h * 0.28)))
    try:
        lines = run_windows_ocr(crop)
    except Exception:
        return None
    for ln in lines:
        t = ln.clean_text.lower()
        if "新聊天" in t or "new chat" in t:
            return origin_x + ln.cx, origin_y + ln.cy
    return None


def verify_new_chat_project_via_ocr(
    window_shot: Image.Image,
    target_project: str,
) -> tuple[bool, str]:
    """
    校验当前是否处于「全新聊天」界面且已绑定到 target_project（检测中央标题「我们应该在 <项目名> 中做些什么」或输入框顶部「此计算机 <项目名>」）。
    返回 (is_matched_new_chat, recognized_text_preview)。
    """
    w, h = window_shot.size
    crop = window_shot.crop((int(w * 0.24), int(h * 0.34), int(w * 0.94), int(h * 0.88)))
    try:
        lines = run_windows_ocr(crop)
    except Exception:
        return False, ""
    joined = " ".join(ln.clean_text for ln in lines if ln.clean_text)
    title = re.sub(r"\s+", "", joined).casefold()
    name = re.sub(r"\s+", "", target_project).casefold()
    if not name:
        return any(k in title for k in ("做些什么", "whatshouldwe", "随心输入", "askanything")), joined[:70]
    # A project name in chat history, or a prefix of another name, is not proof.
    escaped = re.escape(name)
    heading = rf"(?:我们应该在{escaped}中做些什么|whatshouldwe(?:do|workon)in{escaped}(?:[?？]|$))"
    label = any(re.fullmatch(rf"(?:此计算机|thiscomputer){escaped}", re.sub(r"\s+", "", ln.clean_text).casefold()) for ln in lines)
    return bool(re.search(heading, title) or (label and ("随心输入" in title or "askanything" in title))), joined[:70]


def find_codex_state_db(codex_dir: Optional[Path] = None) -> Optional[Path]:
    """查找 %USERPROFILE%\\.codex 下最新版本的 state_*.sqlite（如 state_5.sqlite）。"""
    base = codex_dir or (Path.home() / ".codex")
    if not base.is_dir():
        return None
    candidates: list[tuple[int, float, Path]] = []
    for p in base.glob("state_*.sqlite"):
        m = re.match(r"state_(\d+)\.sqlite$", p.name, re.IGNORECASE)
        ver = int(m.group(1)) if m else 0
        try:
            mtime = p.stat().st_mtime
        except Exception:
            mtime = 0.0
        candidates.append((ver, mtime, p))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return candidates[0][2]


def load_codex_local_projects(codex_dir: Optional[Path] = None) -> list[LocalCodexProject]:
    """
    严格以只读模式 (?mode=ro) 从 Codex 本地 SQLite 数据库读取所有项目及其未归档会话，
    完全按照 Codex 左侧边栏显示顺序 (position ASC) 排序，不触碰/锁定正在运行的 Codex。
    """
    db_path = find_codex_state_db(codex_dir)
    if db_path is None:
        return []

    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2.0)
        proj_rows = con.execute(
            "SELECT id, name, position, updated_at_ms FROM projects ORDER BY position ASC, updated_at_ms DESC"
        ).fetchall()

        roots_by_pid: dict[str, list[str]] = {}
        root_entries: list[tuple[str, str, str]] = []
        proj_name_by_id = {str(pid): (pname or "").strip() for pid, pname, _, _ in proj_rows if pid and pname}
        try:
            for pid, rpath in con.execute(
                "SELECT project_id, path FROM project_roots ORDER BY position ASC"
            ).fetchall():
                if pid and rpath:
                    pid_s = str(pid)
                    roots_by_pid.setdefault(pid_s, []).append(str(rpath))
                    nr = _normalize_win_path(str(rpath))
                    if nr and pid_s in proj_name_by_id:
                        root_entries.append((nr, pid_s, proj_name_by_id[pid_s]))
            root_entries.sort(key=lambda x: len(x[0]), reverse=True)
        except Exception:
            pass

        threads_by_pid: dict[str, list[LocalCodexThread]] = {}
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(threads)")}
            visible = ""
            if "attached_thread_parent_id" in cols:
                visible += " AND attached_thread_parent_id IS NULL"
            if "thread_source" in cols:
                visible += " AND COALESCE(thread_source,'') NOT IN ('subagent','guardian_review')"
            for tid, tname, ttitle, pid, cwd, upd, pinned in con.execute(
                "SELECT id, name, title, project_id, cwd, updated_at_ms, is_pinned "
                "FROM threads WHERE archived = 0 "
                "  AND LOWER(COALESCE(name, title, '')) != 'guardian review' "
                + visible + " ORDER BY updated_at_ms DESC"
            ).fetchall():
                disp = (tname or ttitle or "").strip()
                if not disp or disp.lower() == "guardian review":
                    continue
                resolved_pid = str(pid) if pid else ""
                if not resolved_pid and cwd:
                    resolved_pid, _ = _resolve_project_from_cwd(str(cwd), root_entries)
                if not resolved_pid:
                    continue
                threads_by_pid.setdefault(resolved_pid, []).append(
                    LocalCodexThread(
                        thread_id=str(tid),
                        title=disp,
                        updated_at_ms=int(upd or 0),
                        is_pinned=bool(pinned),
                    )
                )
        except Exception:
            return []

        projects: list[LocalCodexProject] = []
        for pid, pname, pos, upd in proj_rows:
            pid_s = str(pid)
            name_s = (pname or "").strip()
            if not name_s:
                continue
            projects.append(
                LocalCodexProject(
                    project_id=pid_s,
                    name=name_s,
                    position=int(pos if pos is not None else len(projects)),
                    updated_at_ms=int(upd or 0),
                    roots=roots_by_pid.get(pid_s, []),
                    threads=threads_by_pid.get(pid_s, []),
                )
            )
        return projects
    except Exception:
        return []
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def detect_sidebar_right_x(window_shot: Image.Image) -> Optional[int]:
    """Require a sustained difference between sidebar and main background, not a text edge."""
    w, h = window_shot.size
    if w < 420 or h < 250:
        return None
    pixels = np.asarray(window_shot.convert("L"))[int(h * 0.15):int(h * 0.80):3]
    # A full-height separator survives scrolling. A large code block can dominate
    # the main pane's median colour, but its edge doesn't span the window.
    low, high = max(140, int(w * 0.06)), min(int(w * 0.45), 700)
    edges = np.diff(pixels[:, low-1:high+1].astype(np.int16), axis=1)
    continuous = np.maximum((edges >= 3).mean(axis=0), (edges <= -3).mean(axis=0))
    strong = np.flatnonzero(continuous >= 0.90)
    if strong.size and strong[-1] - strong[0] <= 3:
        return low + int(strong[-1])
    medians = np.median(pixels, axis=0)
    background = np.median(medians[int(w * 0.50):int(w * 0.85)])
    differs = np.abs(medians - background) > 2.5
    for x in range(high, low, -1):
        if differs[x] and not differs[x+2:x+18].any() and differs[x-70:x-10].mean() >= 0.7:
            return x + 1
    return None


def _is_dropdown(ink: np.ndarray, bar: int) -> bool:
    """Recognize the detached, shallow chevron by shape, not the OCR character."""
    rows = np.flatnonzero(ink.any(axis=1))
    width = ink.shape[1]
    tiny = bar <= 32
    if not (0.11 * bar <= width <= 0.30 * bar and (2 if tiny else 3) <= len(rows) <= 0.18 * bar
            and abs((rows[0] + rows[-1]) / 2 - ink.shape[0] / 2) <= 0.12 * bar):
        return False
    ys = ink.argmax(axis=0)
    return bool(ink.any(axis=0).all() and abs(int(ys[0]) - int(ys[-1])) <= 2
                and ys[width // 2] >= max(ys[0], ys[-1]) + (1 if tiny else 2))


def _menu_height(shot: Image.Image, divider: int, dpi: int = 0) -> int:
    # A compact Codex window can have a 26 px menu even at 96 DPI.
    strip = shot.crop((divider + 20, 0, shot.width, min(shot.height, 130)))
    steps = np.abs(np.diff(np.asarray(strip.convert("L"), dtype=np.int16), axis=0))
    edges = np.flatnonzero((steps >= 2).mean(axis=1) >= 0.65) + 1
    expected = round(35 * dpi / 96) if dpi else 0
    # Electron zoom can disagree with display DPI even on large windows.
    # A full-width separator may span two pixels after display scaling.
    if len(edges) >= 2:
        for y, next_y in zip(edges, edges[1:]):
            if 22 <= y <= 90 and next_y <= y + 2:
                return int(y)
    return next((int(y) for y in edges if y >= 22 and
                 (not expected or abs(y - expected) <= expected * 0.32)), expected)


def header_box(shot: Image.Image, dpi: int = 0) -> Optional[tuple[int, int, int, int]]:
    """Locate the left-aligned title between the menu bar and the chat body."""
    divider = detect_sidebar_right_x(shot)
    if not divider:
        return None
    # Electron's menu height scales with DPI, not with the window's height.
    bar = _menu_height(shot, divider, dpi)
    if not 22 <= bar <= 130:
        return None
    top, bottom = round(1.21 * bar), round(2.11 * bar)
    band = np.asarray(shot.crop((divider + 2, top, shot.width, bottom)).convert("L"), dtype=np.int16)
    ink = np.abs(band - np.median(band, axis=1, keepdims=True)) > 60
    cols = np.flatnonzero(ink.any(axis=0))
    if not cols.size or not 0.10 * bar <= cols[0] + 2 <= 1.30 * bar:
        return None
    # A missing or faint dropdown must not join the far-right action buttons.
    toolbar = np.flatnonzero((np.diff(cols) > 2 * bar) & (cols[1:] > band.shape[1] * 0.65))
    if toolbar.size:
        cols = cols[:toolbar[0]+1]
    # A chevron may read as a letter, a CJK stroke, or its own OCR line.
    # Cut before recognition and only at a separated, centred icon.
    groups = np.split(cols, np.flatnonzero(np.diff(cols) >= max(5, bar * 0.14)) + 1)
    end = cols[-1] + 1
    for i in range(1, len(groups)):
        group = groups[i]
        if i + 1 < len(groups) and groups[i+1][0] - group[-1] < 0.65 * bar:
            continue
        if _is_dropdown(ink[:, group[0]:group[-1]+1], bar):
            end = groups[i-1][-1] + 1
            break
    x = divider + 2
    return x + int(cols[0]), top, x + int(end), bottom


def _text_glyphs(image: Image.Image, *, trim_sides=False, natural=False) -> Optional[Image.Image]:
    """Normalize dark and light rows to dark text on white."""
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    bg = np.median(gray)
    contrast = np.abs(gray - bg) * (255 / max(bg, 255 - bg))
    rows = np.flatnonzero((contrast > 50).any(axis=1))
    if len(rows) < 7:
        return None
    if natural:
        glyphs = image.crop((0, rows[0], image.width, rows[-1]+1)).convert("RGB")
        return ImageOps.invert(glyphs) if bg < 128 else glyphs
    if trim_sides:
        cols = np.flatnonzero((contrast > 50).any(axis=0))
        contrast = contrast[:, cols[0]:cols[-1]+1]
    return Image.fromarray(np.clip(255 - contrast[rows[0]:rows[-1]+1], 0, 255).astype(np.uint8))


def _scale_glyphs(tile: Image.Image, height: int) -> Image.Image:
    scale = min(height / tile.height, 2400 / tile.width)
    return tile.resize((max(1, round(tile.width * scale)), max(1, round(tile.height * scale))),
                       Image.Resampling.LANCZOS)


def _resolve_header(readings, known_titles):
    """Resolve without knowing which title the caller hopes to see."""
    votes = Counter(title_key(s) for s in readings if title_key(s))
    if not votes:
        return ""
    known = {title_key(s) for s in known_titles or ()}
    exact = known.intersection(votes)
    if len(exact) > 1:
        return ""  # Two real conversations, never pick the more convenient one.
    if exact:
        key = exact.pop()
        if len(votes) > 1 and votes[key] < 2:
            return ""
    else:
        top = votes.most_common(2)
        if len(top) > 1 and top[0][1] == top[1][1]:
            return ""
        key = top[0][0]
    return next(s for s in readings if title_key(s) == key)


def read_header(window_shot: Image.Image, box=None, *, known_titles=None, cache=None) -> str:
    box = box or header_box(window_shot)
    if not box:
        return ""
    crop = window_shot.crop(box)
    # Reuse readings, not authorization. Navigation, DB identity and fresh
    # pixels must still be verified before paste and before submit.
    key = (box, crop.mode, crop.tobytes())
    if cache is not None and key in cache:
        return _resolve_header(cache[key], known_titles)
    # Large glyphs can merge Latin letters into a CJK glyph. Render each
    # size from the original pixels and read the batch in one call.
    tiles = {}
    for natural, sizes in ((False, (40, 16, 18, 20, 22, 24, 26, 28, 32)), (True, (18, 22, 28, 36))):
        glyphs = _text_glyphs(crop, natural=natural)
        if glyphs is None:
            continue
        for height in sizes:
            tile = _scale_glyphs(glyphs, height)
            tiles[natural, tile.size] = tile
        if natural and glyphs.height <= 16 and np.median(np.asarray(crop.convert("L"))) < 128:
            # For small antialiased CJK strokes, reversing the polarity can
            # erase a stroke. Keep original dark pixels in the same batch.
            dark = ImageOps.invert(glyphs)
            for height in (32, 36, 38, 40):
                for ratio in (1.15, 1.25, 1.35):
                    size = (round(height * dark.width / dark.height * ratio), height)
                    if 0 < size[0] <= 2400:
                        tiles["dark", size] = dark.resize(size, Image.Resampling.LANCZOS)
    readings = _read_ocr_tiles([(0, tile) for tile in tiles.values()], single_line=True).get(0, [])
    result = _resolve_header(readings, known_titles)
    known = {title_key(t) for t in known_titles or ()}
    # Only retry an unresolved row. A conflicting real title is a veto.
    if known and title_key(result) not in known and len(known.intersection(map(title_key, readings))) < 2:
        glyphs = _text_glyphs(crop)
        if glyphs is not None:
            # A separate batch changes character spacing without altering text.
            alternatives = []
            for height in (16, 18, 20, 22, 24, 26, 28, 32, 36, 40):
                for ratio in (0.9, 1.1, 1.2):
                    width = round(height * glyphs.width / glyphs.height * ratio)
                    if 0 < width <= 2400:
                        tile = glyphs.resize((width, height), Image.Resampling.BICUBIC)
                        alternatives.append((0, tile))
            readings.extend(_read_ocr_tiles(alternatives, single_line=True).get(0, []))
            result = _resolve_header(readings, known_titles)
    if cache is not None:
        cache.clear()
        if result and title_key(result) in known:
            cache[key] = readings
    return result


def _sidebar_bands(shot, width, bar, start):
    """Find ink rows even when the full-panel OCR drops a short label entirely."""
    panel = np.asarray(shot.crop((0, 0, width - round(0.6 * bar), shot.height)).convert("L"), dtype=np.int16)
    contrast = np.abs(panel - np.median(panel))
    ink = contrast > 40
    ys = np.flatnonzero(ink[:, round(1.04 * bar):].any(axis=1))
    if not ys.size:
        return
    for group in np.split(ys, np.flatnonzero(np.diff(ys) > round(0.10 * bar)) + 1):
        y1, y2 = int(group[0]), int(group[-1]) + 1
        if y1 <= start or not 0.23 * bar <= y2 - y1 <= 0.63 * bar:
            continue
        xs = np.flatnonzero(ink[y1:y2].any(axis=0))
        band = OcrLine(int(xs[0]), y1, int(xs[-1]) + 1, y2, "", "")
        if (0.25 * bar <= band.x1 <= 0.7 * bar and 0.6 * bar <= band.x2 - band.x1 <= 2.4 * bar
                and contrast[y1:y2].max() < 145):
            # WinRT often discards an isolated two-character heading. Give it
            # more context by repeating the same pixels, never a guessed label.
            glyphs = shot.crop((band.x1, y1, band.x2, y2))
            tile = glyphs.resize((round(20 * glyphs.width / glyphs.height), 20), Image.Resampling.BICUBIC)
            repeated = Image.new("RGB", (3 * tile.width + 8, 20), "white")
            for j in range(3):
                repeated.paste(tile, (j * (tile.width + 4), 0))
            yield band, repeated
            continue
        if xs[0] > 1.6 * bar or (xs[0] < bar and ink[y1:y2, bar:round(1.06 * bar)].any()):
            continue  # Not a folder icon separated from its label, nor an indented row.
        yield band, None


def _read_ocr_tiles(tiles, *, single_line=False):
    # Keep the source row index across scales and OCR omissions. A missing
    # recognition must never move the next title into a different project.
    results = {}
    off = 0
    while off < len(tiles):
        # Pack the smaller variants together to limit WinRT process launches.
        pitch = 120 if any(t.height > 24 for _, t in tiles[off:off+60]) else 60
        batch = tiles[off:off + 3600 // pitch]
        off += len(batch)
        canvas = Image.new("RGB", (max(tile.width for _, tile in batch)+80, pitch*len(batch)), "white")
        for j, (_, tile) in enumerate(batch):
            canvas.paste(tile, (40, pitch*j + pitch//2 - tile.height//2))
        readings = {}
        for ln in run_windows_ocr(canvas):
            if ln.clean_text and abs(ln.cy % pitch - pitch//2) <= pitch//4:
                readings.setdefault(ln.cy // pitch, []).append(ln)
        for j, (idx, tile) in enumerate(batch):
            pieces = sorted(readings.get(j, []), key=lambda l: l.x1)
            tolerance = min(15, round(0.38 * tile.height))
            if single_line and any(abs(l.cy - pieces[0].cy) > tile.height * 0.4 for l in pieces):
                continue
            if pieces and pieces[0].x1 <= 40 + tolerance and pieces[-1].x2 >= tile.width + 40 - tolerance:
                text = " ".join(l.clean_text for l in pieces)
                if not single_line:
                    text = normalize_ocr_text(text)
                results.setdefault(idx, []).append(text)
    return results


def _compact_sidebar_lines(shot, width, bar, names, titles, light=False):
    """Read the panel for structure and the text column for exact DB matches."""
    height = shot.height
    scale = min(3 if bar <= 34 else max(1, 78 / bar), 3600 / height)
    if not light and bar <= 34:
        scale = min(1.6, 3600 / height)
    panel = shot.crop((0, 0, width, height)).resize((round(width * scale), round(height * scale)),
                                                   Image.Resampling.LANCZOS)
    lines = [OcrLine(round(l.x1/scale), round(l.y1/scale), round(l.x2/scale), round(l.y2/scale),
                     l.raw_text, l.clean_text) for l in run_windows_ocr(panel) if l.x2 <= panel.width]
    sections = {"项目", "projects", "project", "置顶", "pinned", "最近", "recent", "recents"}
    start = 4 * bar
    end = _recent_boundary(shot, lines, width, bar) or height
    headings = []
    tiles, alternatives = [], []
    for band, label in _sidebar_bands(shot, width, bar, start):
        same = [ln for ln in lines if abs(ln.cy - band.cy) < 0.34 * bar and ln.x1 <= 1.9 * bar]
        if label is not None and not any(ln.clean_text.casefold() in sections for ln in same):
            headings.append(band)
            alternatives.append((-len(headings), label))
        elif not same and band.cy < end:
            lines.append(band)
    lines.sort(key=lambda ln: (ln.cy, ln.x1))

    row_indices = []
    for idx, line in enumerate(lines):
        if not start < line.cy < end or line.clean_text.casefold() in sections or line.x1 > 1.9 * bar:
            continue
        row_indices.append(idx)
        radius = round(0.38 * bar)
        crop = shot.crop((bar, line.cy-radius, width-round(0.6*bar), line.cy+radius))
        glyphs = _text_glyphs(crop, trim_sides=True)
        if glyphs is not None:
            tiles.append((idx, _scale_glyphs(glyphs, 40)))
            if not light:
                alternatives.append((idx, _scale_glyphs(glyphs, 20)))
                # Small Latin letters in CJK labels can turn into punctuation
                # after upscaling. Keep the native strokes as an independent read.
                if glyphs.height < 20:
                    alternatives.append((idx, glyphs))
                    width_px = round(22 * 1.22 * glyphs.width / glyphs.height)
                    if width_px <= 2400:
                        alternatives.append((idx, glyphs.resize((width_px, 22), Image.Resampling.LANCZOS)))
        if light:
            # On white backgrounds enlarging antialiased strokes can merge
            # distinct glyphs. Also read the original colours at text sizes.
            gray = np.asarray(crop.convert("L"), dtype=np.int16)
            ys, xs = np.nonzero(np.abs(gray - np.median(gray)) > 50)
            if not ys.size or ys.max() - ys.min() < 5:
                continue
            glyphs = crop.crop((xs.min(), ys.min(), xs.max()+1, ys.max()+1))
            for size in (24, 16):
                w = round(size * glyphs.width / glyphs.height)
                if 1 <= w <= 2400:
                    alternatives.append((idx, glyphs.resize((w, size), Image.Resampling.BICUBIC)))
            # A compressed digit can look like a narrow letter. Widen short
            # labels for a separate reading; never substitute one for the other.
            width_scale = 25 if glyphs.width <= 5 * glyphs.height else 20
            w = max(1, round(width_scale * glyphs.width / glyphs.height))
            if w <= 2400:
                alternatives.append((idx, glyphs.resize((w, 20), Image.Resampling.BICUBIC)))

    known = {}
    for name in names:
        known.setdefault("".join(project_key(name).split()), set()).add(name)
    title_keys = {project_key(t) for t in titles}
    prefixes = {}
    for title in titles:
        key = title_key(title)
        if len(key) >= 12:
            prefixes.setdefault(key[:12], []).append((key, project_key(title)))
    readings = _read_ocr_tiles(tiles + alternatives)
    for idx in row_indices:
        variants = readings.get(idx, [])
        line = lines[idx]
        original = normalize_ocr_text(line.raw_text, strip_icon_prefix=line.x1 < bar)
        matches = set()
        exact_titles = {}
        for candidate in (line.clean_text, original, *variants):
            key = project_key(candidate)
            matches.update(known.get("".join(key.split()), ()))
            if key in title_keys:
                exact_titles[key] = candidate
            else:
                # Don't let a misread ellipsis from a resized tile replace
                # the visible, uniquely identifying prefix from the panel.
                visible = title_key(candidate)
                for full, original_key in prefixes.get(visible[:12], ()):
                    if full.startswith(visible):
                        exact_titles.setdefault(original_key, candidate)
        # Resolve only whitespace introduced by OCR, never l -> 1 or a prefix.
        if len(matches) > 1 or len(exact_titles) > 1 or (matches and exact_titles):
            line.raw_text = line.clean_text = ""  # Require a visible UIA control.
        elif matches:
            line.raw_text = line.clean_text = next(iter(matches))
        elif exact_titles:
            line.raw_text = line.clean_text = next(iter(exact_titles.values()))
        elif variants and line.clean_text:
            line.raw_text = line.clean_text = variants[0]
    for i, band in enumerate(headings, 1):
        labels = {s for s in ("置顶", "项目", "最近") if s * 3 in readings.get(-i, [])}
        if len(labels) == 1:
            band.raw_text = band.clean_text = labels.pop()
            lines = [ln for ln in lines if abs(ln.cy - band.cy) >= 0.34 * bar]
            lines.append(band)
    lines.sort(key=lambda ln: (ln.cy, ln.x1))
    return lines


def _recent_boundary(shot, lines, width, bar):
    labels = [ln.y1 for ln in lines if not ln.list_item and ln.clean_text.casefold() in ("最近", "recent", "recents")
              and (not bar or ln.x1 < 0.8 * bar)]
    if labels:
        return min(labels)
    if not bar or width < 3 * bar:
        return None
    # Windows OCR often drops the faint two-character heading in light mode.
    # A muted, short heading followed by a run of unindented rows is only
    # an exclusion boundary: never use this heuristic to authorize a click.
    if any(l.clean_text.casefold() in ("置顶", "pinned") for l in lines):
        return None
    start = max([5 * bar] + [l.y2 for l in lines if l.clean_text.casefold() in ("项目", "projects", "project")])
    left = sorted((ln for ln in lines if 0.25 * bar <= ln.x1 <= 0.7 * bar and ln.cy > start),
                  key=lambda ln: ln.cy)
    for a, b, c in zip(left, left[1:], left[2:]):
        if any(a.cy < l.cy < min(a.cy + 5 * bar, shot.height - 1.5 * bar)
               and 0.8 * bar < l.x1 < 1.8 * bar for l in lines):
            continue
        if not (0.66 * bar < b.cy - a.cy < 1.08 * bar and 0.66 * bar < c.cy - b.cy < 1.08 * bar):
            continue
        y = a.cy - bar
        band = shot.crop((0, y - bar//3, width - bar//2, y + bar//3)).convert("L")
        gray = np.asarray(band, dtype=np.int16)
        diff = np.abs(gray - np.median(gray))
        cols = np.flatnonzero((diff > 40).any(axis=0))
        if (cols.size and 0.25 * bar <= cols[0] <= 0.7 * bar and
                0.6 * bar <= cols[-1] - cols[0] <= 2.4 * bar and diff.max() < 145):
            return y
    return None


def parse_codex_sidebar_and_header(
    window_shot: Image.Image,
    origin_x: int,
    origin_y: int,
    known_project_names: Optional[list[str]] = None,
    sidebar_only: bool = False,
    pinned_only: bool = False,
    diagnostics: Optional[dict] = None,
    accessible_lines: Optional[list[OcrLine]] = None,
    known_thread_titles: Optional[list[str]] = None,
    control_hints: Optional[list[OcrLine]] = None,
) -> tuple[str, list[SidebarProject]]:
    """
    对 Codex 窗口截图裁剪左侧边栏 + 顶部标题栏执行一次 OCR，返回：
      - header_title: 当前打开对话的顶部标题
      - projects: 左侧「项目」区域解析出的项目列表及其下属会话列表（均带屏幕绝对坐标）
    支持侧边栏已向下翻页（「项目」标题滚出顶部）以及利用本地数据库项目名辅助精确归类。
    """
    w, h = window_shot.size
    divider = detect_sidebar_right_x(window_shot)
    sidebar_w = divider or int(w * 0.22)
    header_title = "" if sidebar_only else read_header(window_shot, known_titles=known_thread_titles)

    # 2) 左侧边栏 OCR
    bar = _menu_height(window_shot, divider) if divider else 0
    light = bool(bar and np.median(np.asarray(window_shot.crop((0, 0, sidebar_w, h)).convert("L"))[::8, ::8]) > 180)
    if accessible_lines is not None:
        sb_lines = accessible_lines
    elif sidebar_w > 3 * bar and 22 <= bar <= 90:
        sb_lines = _compact_sidebar_lines(window_shot, sidebar_w, bar,
                                          known_project_names or [], known_thread_titles or [], light)
    else:
        # Leave OCR a small right margin, but never consume text from the chat pane.
        sidebar_crop = window_shot.crop((0, 0, sidebar_w + (20 if divider else 0), h))
        sb_lines = [ln for ln in run_windows_ocr(sidebar_crop) if ln.x2 <= sidebar_w]
    if control_hints:
        # Only fill gaps. Never let OCR overwrite a named control on this row.
        tolerance = max(6, round(bar * 0.34)) if bar else 10
        sb_lines = [ln for ln in sb_lines if not any(
            abs(ln.cy - ctrl.cy) <= tolerance for ctrl in control_hints)]
        sb_lines.extend(control_hints)
        sb_lines.sort(key=lambda ln: (ln.cy, ln.x1))
    # 找到 "项目" / "Projects" 分区标题的 Y 坐标，以及底部账号区的 Y 上界
    projects_header_y: Optional[int] = None
    top_nav_max_y: Optional[int] = None
    pinned_y = None
    recent_y = _recent_boundary(window_shot, sb_lines, sidebar_w, bar)
    bottom_limit_y = min(int(h * 0.89), recent_y or h)
    if recent_y is not None:
        sb_lines = [ln for ln in sb_lines if ln.cy < recent_y]

    for ln in sb_lines:
        if ln.list_item:
            continue  # A project or chat can itself be named Project, Recent or Pinned.
        txt_l = ln.clean_text.lower()
        if txt_l in ("项目", "projects", "project"):
            projects_header_y = ln.y2
        elif txt_l in ("新聊天", "new chat", "置顶", "pinned", "更多", "more", "dot"):
            top_nav_max_y = max(top_nav_max_y or 0, ln.y2)
            if txt_l in ("置顶", "pinned"):
                pinned_y = ln.y2
        elif any(k in txt_l for k in ("邀请团队成员", "invite team", "升级套餐", "upgrade")):
            bottom_limit_y = min(bottom_limit_y, ln.y1 - int(h * 0.045))

    known_keys = {project_key(n) for n in known_project_names or []}
    full_pinned = pinned_y is not None and projects_header_y is not None and pinned_y < projects_header_y
    if diagnostics is not None:
        diagnostics.update(lines=len(sb_lines), width=sidebar_w, divider=divider, recent_y=recent_y, light=light,
                           pinned_visible=pinned_y is not None, full_pinned=full_pinned,
                           chatgpt=any(30 <= ln.cy <= 156 and ln.x1 < 125 and
                                       re.fullmatch(r"chatgpt[v∨⌄▾▼﹀]?", re.sub(r"\s+", "", ln.clean_text.casefold()))
                                       for ln in sb_lines),
                           section=projects_header_y is not None or pinned_y is not None,
                           known=any(project_key(ln.clean_text) in known_keys for ln in sb_lines))
    if pinned_only:
        if pinned_y is None:
            return header_title, []
        entries = []
        for ln in sb_lines:
            if not (pinned_y < ln.cy < (projects_header_y or bottom_limit_y)) or not ln.clean_text:
                continue
            if not ln.list_item and ln.clean_text.casefold() in ("项目", "projects", "project"):
                break
            if project_key(ln.clean_text) in known_keys:
                continue  # A pinned folder is not a conversation.
            entries.append(SidebarThread(ln.clean_text, (origin_x+ln.x1, origin_y+ln.y1, origin_x+ln.x2, origin_y+ln.y2),
                                         (origin_x+ln.cx, origin_y+ln.cy)))
        return header_title, [SidebarProject("__pinned__", (0,0,0,0), (0,0), entries)]

    # A pinned section can contain whole projects, not only individual chats.
    # Keep its rows separate so the first regular title cannot attach to a pin.
    pinned_projects = []
    if full_pinned and known_keys:
        pinned_rows = [l for l in sb_lines if pinned_y < l.cy < projects_header_y and
                       (l.list_item or l.clean_text.casefold() not in ("项目", "projects", "project"))]
        pinned_projects = _group_sidebar_rows(pinned_rows, known_project_names, sidebar_w, h,
                                              origin_x, origin_y, accessible_lines is not None, True, bar)
        pinned_projects = [p for p in pinned_projects if project_key(p.name) in known_keys]

    if projects_header_y is not None:
        start_y = projects_header_y
    elif top_nav_max_y is not None:
        # 仍在顶部导航区但未识别到「项目」字样，从顶部导航下方开始
        start_y = top_nav_max_y
    else:
        # 侧边栏已经向下滚动，「新聊天/置顶/项目」都已滚出视口 -> 从 Codex 顶栏下方开始全量扫描
        start_y = int(h * 0.105)

    if bar and not projects_header_y:
        # The fixed Dot button may OCR as a folder icon plus a notification count.
        start_y = max(start_y, 4 * bar)
    raw_rows = [
        ln for ln in sb_lines
        if start_y < ln.cy < bottom_limit_y and ln.clean_text
    ]
    regular = _group_sidebar_rows(raw_rows, known_project_names, sidebar_w, h,
                                  origin_x, origin_y, accessible_lines is not None,
                                  projects_header_y is not None, bar)
    return header_title, pinned_projects + regular


def _group_sidebar_rows(raw_rows, known_project_names, sidebar_w, h, origin_x, origin_y,
                        accessible, has_heading, bar):
    known_keys = {project_key(name) for name in known_project_names or []}
    raw_rows.sort(key=lambda ln: (ln.y1, ln.x1))

    merged_rows: list[OcrLine] = []
    row_merge_tol = max(5, round(bar * 0.33)) if bar else max(10, int(h * 0.012))
    for ln in raw_rows:
        if merged_rows and abs(ln.cy - merged_rows[-1].cy) <= row_merge_tol:
            prev = merged_rows[-1]
            combined_raw = f"{prev.raw_text} {ln.raw_text}".strip()
            merged_rows[-1] = OcrLine(
                x1=min(prev.x1, ln.x1),
                y1=min(prev.y1, ln.y1),
                x2=max(prev.x2, ln.x2),
                y2=max(prev.y2, ln.y2),
                raw_text=combined_raw,
                clean_text=normalize_ocr_text(combined_raw),
            )
        else:
            merged_rows.append(ln)

    if not merged_rows:
        return []

    gaps = [merged_rows[i].cy - merged_rows[i - 1].cy for i in range(1, len(merged_rows))]
    valid_gaps = [g for g in gaps if g > 12]
    normal_step = float(sorted(valid_gaps)[len(valid_gaps) // 2]) if valid_gaps else float(h * 0.036)
    xs = [r.x1 for r in merged_rows]
    min_x = min(xs)
    max_x = max(xs)
    has_indent_contrast = (max_x - min_x) >= max(14, int(sidebar_w * 0.04))

    known_norm_set: set[str] = set()
    if known_project_names:
        for kn in known_project_names:
            kn_norm = re.sub(r"[\s\-_.:：,，。·《》<>()（）\[\]【】\"']+", "", normalize_ocr_text(kn)).lower()
            if kn_norm:
                known_norm_set.add(kn_norm)

    def _is_known_project(raw_txt: str) -> bool:
        if not known_norm_set:
            return False
        cand = normalize_ocr_text(raw_txt, strip_icon_prefix=True)
        c_norm = re.sub(r"[\s\-_.:：,，。·《》<>()（）\[\]【】\"']+", "", cand).lower()
        return bool(c_norm and c_norm in known_norm_set)

    projects: list[SidebarProject] = []
    for idx, row in enumerate(merged_rows):
        gap_from_prev = (row.cy - merged_rows[idx - 1].cy) if idx > 0 else 9999
        has_icon_prefix = bool(_ICON_PREFIX_RE.match(row.raw_text.strip()))
        is_left_aligned = has_indent_contrast and (row.x1 <= min_x + max(10, int(sidebar_w * 0.03)))
        has_section_gap = idx > 0 and gap_from_prev >= normal_step * 1.14
        matches_known_db = _is_known_project(row.raw_text)

        # 若侧边栏已向下滚动，第一条可见行可能是上一个项目的子会话而非项目名；有本地项目库时优先以项目库和缩进判断
        if (accessible or row.from_control) and known_keys:
            # UIA rows were filtered to exact project and conversation names.
            # Button bounds often have identical indentation for both.
            is_project = project_key(row.clean_text) in known_keys
        elif idx == 0 and not has_heading and known_norm_set and not (matches_known_db or has_icon_prefix or is_left_aligned):
            is_project = False
        else:
            is_project = matches_known_db or (idx == 0) or has_icon_prefix or is_left_aligned or has_section_gap

        abs_rect = (origin_x + row.x1, origin_y + row.y1, origin_x + row.x2, origin_y + row.y2)
        click_x = origin_x + min(max(row.cx, int(sidebar_w * 0.30)), int(sidebar_w * 0.65))
        click_y = origin_y + row.cy

        if is_project:
            proj_name = normalize_ocr_text(row.raw_text)
            if project_key(proj_name) not in known_keys:
                proj_name = normalize_ocr_text(row.raw_text, strip_icon_prefix=True)
            if not proj_name:
                proj_name = row.clean_text
            projects.append(
                SidebarProject(
                    name=proj_name,
                    rect=abs_rect,
                    center=(click_x, click_y),
                    threads=[],
                )
            )
        else:
            if not projects:
                # 滚到中间时顶部露出的一条无头子会话，归入匿名占位项目防止误判成项目名
                projects.append(
                    SidebarProject(
                        name="__scrolled_partial__",
                        rect=abs_rect,
                        center=(click_x, click_y),
                        threads=[
                            SidebarThread(
                                title=row.clean_text,
                                rect=abs_rect,
                                center=(click_x, click_y),
                            )
                        ],
                    )
                )
            else:
                projects[-1].threads.append(
                    SidebarThread(
                        title=row.clean_text,
                        rect=abs_rect,
                        center=(click_x, click_y),
                    )
                )

    return projects
