#!/usr/bin/env python3
"""
Codex 智能切号与自动续跑核心引擎 (Windows)

核心工作流：
1. 【空闲即发，工作中绝不打扰（零弹窗、零 CPU 轮询）】
   - 通过只读读取 Codex 本地 `state_*.sqlite` 与 `rollout-*.jsonl` 尾段（<1ms），精准判断 Codex 当前是否在工作中（`task_started` vs `task_complete`/`turn_aborted`）。
   - Codex 正在工作中时：仅按设定秒数（默认 45 秒）静默检查本地文件，不调 RelayShift、不截屏、不抢焦点。
   - 一旦检测到 Codex 空闲且有可用余额（`5h > 0%` 且 `Weekly > 0%`）：立刻唤起/切号并发送指令。
2. 【队列发送：单次提交，按目标会话回执扣次数】
   - 仅在目标会话新回合中核实指令正文后确认发送，输入框清空或出现停止按钮不算回执。
   - 未核实则暂停并保留队列，不自动补发。
3. 【余额耗尽后大幅降频深度休眠 + 随时一键刷新】
   - 所有账号余额耗尽时，自动计算所有账号中最早的 `resetAt + 缓冲秒数`（无重置时间则按正常 5 小时窗口推算）。
   - 休眠期间大幅降低扫描频率（默认每隔 `2` 小时才轻扫一次 RelayShift，设 `0` 则直睡到 `resetAt` 中途不扫），全程阻塞休眠 ~0% CPU。
   - 支持界面随时点击「刷新并立即检测」毫秒级唤醒深度休眠，立即重新拉取 RelayShift 账号列表（自动识别你新注册/新添加的账号）与最新余额。
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

# 声明每监视器 DPI 感知，确保多屏与高分屏缩放下截屏和点击坐标一致
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import cv2
import numpy as np
import psutil
import pyautogui
import pyperclip
import uiautomation as auto
from PIL import Image, ImageDraw, ImageGrab

from filelock import FileLock

from codex_account_manager import NativeAccountManager, redact_secrets
from codex_multi_instance import CodexInstanceHandle, CodexMultiInstanceManager, InstanceWindowError, desktop_windows
from github_updater import DEFAULT_GITHUB_REPO
from relayshift_bridge import (
    DEFAULT_RELAYSHIFT_DIR,
    CodexAccountInfo,
    CodexWorkStatus,
    LocalCodexProject,
    LocalCodexThread,
    NETWORK_WARNINGS,
    OcrLine,
    RelayShiftClient,
    SidebarProject,
    conversation_locked,
    conversation_locked_via_ocr,
    detect_sidebar_right_x,
    find_bottom_toolbar_anchor_via_ocr,
    find_earliest_recovery,
    get_codex_work_status,
    header_box,
    load_codex_local_projects,
    normalize_ocr_text,
    project_key,
    project_ocr_similarity,
    matches_unique_title,
    title_key,
    read_header,
    rollout_confirms_prompt,
    run_windows_ocr,
    ocr_check_card_for_network_issue,
    ocr_check_card_for_quota_banner,
    parse_codex_sidebar_and_header,
    pick_best_usable_account,
    sort_accounts_by_priority,
    verify_new_chat_project_via_ocr,
)

# ============================================================================
# 默认配置
# ============================================================================

DEFAULT_FIRST_PROMPT = "先阅读 AGENTS.md 和 HANDOFF.md，继续未完成的工作"
DEFAULT_SECOND_PROMPT = "继续完成剩余部分, 不用向我确认"
DEFAULT_PROMPT_QUEUE: list[str] = []
DEFAULT_WORK_POLL_SEC = 45
DEFAULT_EXHAUSTED_RECHECK_HOURS = 2.5
DEFAULT_RESET_BUFFER_SEC = 45
DEFAULT_MAX_QUOTA_WAIT_SEC = 300
DEFAULT_MIN_SEND_COOLDOWN_SEC = 180   # 两次发送间强制防刷屏最小冷却（秒，默认 3 分钟）
DEFAULT_TARGET_PROJECT = ""
RETRY_INTERVAL_SEC = 20

EXCLUDED_PROCESS_NAMES = {
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "windowsterminal.exe",
    "conhost.exe",
    "code.exe",
    "antigravity.exe",
    "cursor.exe",
    "windsurf.exe",
    "pycharm64.exe",
    "python.exe",
    "pythonw.exe",
    "explorer.exe",
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
}

QUOTA_BANNER_KEYWORDS = (
    "out of usage",
    "request more usage",
    "usage resets",
    "reached your usage limit",
    "你的使用额度已用完",
    "使用额度已用完",
    "申请更多使用额度",
    "额度已用完",
    "用量已用完",
    "已达上限",
)

SEND_BUTTON_KEYWORDS = (
    "send",
    "submit",
    "queue",
    "follow-up",
    "follow up",
    "发送",
    "提交",
    "排队",
)

TOOLBAR_ANCHOR_KEYWORDS = (
    "mic",
    "voice",
    "dictate",
    "语音",
    "麦克风",
    "gpt",
    "astra",
    "o3",
    "o4",
    "codex",
    "approve",
    "批准",
    "帮我批准",
    "attach",
    "add",
    "添加",
)

FORBIDDEN_BUTTON_KEYWORDS = (
    "stop",
    "cancel",
    "interrupt",
    "abort",
    "pause",
    "停止",
    "取消",
    "中断",
    "暂停",
    "mic",
    "voice",
    "dictate",
    "record",
    "语音",
    "麦克风",
    "attach",
    "add",
    "upload",
    "image",
    "file",
    "附件",
    "添加",
    "approve",
    "批准",
    "request",
    "new chat",
    "新聊天",
    "model",
    "gpt",
    "astra",
    "settings",
    "设置",
)

STOP_BUTTON_KEYWORDS = (
    "stop",
    "停止",
    "interrupt",
    "中断",
    "cancel response",
)

PLACEHOLDER_TEXTS = {
    "ask anything",
    "ask codex",
    "message codex",
    "follow up",
    "ask for follow-up changes",
    "向 codex 提问",
    "输入消息",
    "继续提问",
    "随心输入",
    "和codex一起工作",
    "和 codex 一起工作",
}

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
SW_SHOW = 5
SW_RESTORE = 9
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_SHOWWINDOW = 0x0040

pyautogui.FAILSAFE = False
pyautogui.PAUSE = 0.05


class TaskStoppedError(Exception):
    """用户手动点击停止时抛出，用于立即中断深度休眠或重试。"""


def format_delay_brief(seconds: int) -> str:
    """将延时秒数格式化为简短中文标签（如 30秒 / 15分钟 / 1小时30分）。"""
    sec = max(1, int(seconds))
    if sec < 60:
        return f"{sec}秒"
    if sec < 3600:
        m, s = divmod(sec, 60)
        return f"{m}分钟" if s == 0 else f"{m}分{s}秒"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if m == 0 and s == 0:
        return f"{h}小时"
    if s == 0:
        return f"{h}小时{m}分"
    return f"{h}小时{m}分{s}秒"


def clamp_quota_pct(raw: Any) -> int:
    """将任务额度阈值规范化为 0~99 整数（0 表示不限，即常规 >0% 可用即可）。"""
    try:
        val = int(float(raw or 0))
    except (TypeError, ValueError):
        return 0
    return max(0, min(99, val))


def format_quota_cond_brief(min_hourly_pct: int, min_weekly_pct: int) -> str:
    """将任务额度条件格式化为简短标签（如 '5h>30%' / '周>20%' / '5h>30%·周>20%'）。"""
    mh = clamp_quota_pct(min_hourly_pct)
    mw = clamp_quota_pct(min_weekly_pct)
    parts: list[str] = []
    if mh > 0:
        parts.append(f"5h>{mh}%")
    if mw > 0:
        parts.append(f"周>{mw}%")
    return "·".join(parts)


def normalize_repeat_count(value: Any) -> int:
    """Remaining confirmed sends, including the next one. Zero is explicitly unlimited."""
    text = str(value).strip()
    return int(text) if re.fullmatch(r"[0-9]{1,5}", text) else 1


@dataclass
class QueueItem:
    """单条待发送队列项：支持普通指令项 (kind='prompt') 与空白等待延时项 (kind='wait')。"""
    text: str = ""
    project: str = ""
    thread: str = ""
    new_chat: bool = False
    kind: str = "prompt"      # "prompt" | "wait"
    delay_sec: int = 0        # kind == "wait" 时的延时秒数
    min_hourly_pct: int = 0   # 执行条件：5h 额度需严格高于此值 (0~99, 0=不限)
    min_weekly_pct: int = 0   # 执行条件：周额度需严格高于此值 (0~99, 0=不限)
    target_account_id: str = ""      # 指定执行账号 ID（留空=自动按优先级）
    target_account_email: str = ""   # 指定执行账号邮箱（用于界面展示与兼容匹配）
    repeat_count: int = 1

    @property
    def is_wait(self) -> bool:
        return self.kind == "wait"

    @property
    def has_quota_condition(self) -> bool:
        return (not self.is_wait) and (clamp_quota_pct(self.min_hourly_pct) > 0 or clamp_quota_pct(self.min_weekly_pct) > 0)

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "wait":
            return {
                "kind": "wait",
                "delay_sec": max(1, int(self.delay_sec)),
                "text": "",
                "project": "",
                "thread": "",
                "new_chat": False,
                "min_hourly_pct": 0,
                "min_weekly_pct": 0,
                "target_account_id": "",
                "target_account_email": "",
            }
        return {
            "kind": "prompt",
            "text": self.text,
            "project": self.project,
            "thread": self.thread,
            "new_chat": bool(self.new_chat),
            "delay_sec": 0,
            "min_hourly_pct": clamp_quota_pct(self.min_hourly_pct),
            "min_weekly_pct": clamp_quota_pct(self.min_weekly_pct),
            "target_account_id": self.target_account_id.strip(),
            "target_account_email": self.target_account_email.strip(),
            "repeat_count": normalize_repeat_count(self.repeat_count),
        }


def normalize_queue_item(
    raw: Any,
    default_project: str = "",
    default_thread: str = "",
    default_new_chat: bool = False,
) -> Optional[QueueItem]:
    if isinstance(raw, QueueItem):
        if raw.kind == "wait":
            return QueueItem(kind="wait", delay_sec=max(1, int(raw.delay_sec or 300)))
        tx = raw.text.strip()
        if not tx:
            return None
        return QueueItem(
            text=tx,
            project=(raw.project or default_project).strip(),
            thread=(raw.thread if raw.project else (raw.thread or default_thread)).strip(),
            new_chat=bool(raw.new_chat),
            kind="prompt",
            delay_sec=0,
            min_hourly_pct=clamp_quota_pct(raw.min_hourly_pct),
            min_weekly_pct=clamp_quota_pct(raw.min_weekly_pct),
            target_account_id=(raw.target_account_id or "").strip(),
            target_account_email=(raw.target_account_email or "").strip(),
            repeat_count=normalize_repeat_count(raw.repeat_count),
        )
    if isinstance(raw, dict):
        kind = str(raw.get("kind", "prompt")).strip().lower()
        try:
            delay_val = int(float(raw.get("delay_sec", 0) or 0))
        except (TypeError, ValueError):
            delay_val = 0
        tx = str(raw.get("text", "")).strip()
        if kind == "wait" or (delay_val > 0 and not tx):
            return QueueItem(kind="wait", delay_sec=max(1, delay_val if delay_val > 0 else 300))
        if not tx:
            return None
        proj = str(raw.get("project", "")).strip() or default_project.strip()
        has_explicit_thread = "thread" in raw
        th = str(raw.get("thread", "")).strip() if has_explicit_thread or proj != default_project.strip() else default_thread.strip()
        nc = bool(raw.get("new_chat", default_new_chat))
        mh = clamp_quota_pct(raw.get("min_hourly_pct", 0))
        mw = clamp_quota_pct(raw.get("min_weekly_pct", 0))
        taid = str(raw.get("target_account_id", "") or "").strip()
        temail = str(raw.get("target_account_email", "") or "").strip()
        return QueueItem(
            text=tx,
            project=proj,
            thread=th,
            new_chat=nc,
            kind="prompt",
            delay_sec=0,
            min_hourly_pct=mh,
            min_weekly_pct=mw,
            target_account_id=taid,
            target_account_email=temail,
            repeat_count=normalize_repeat_count(raw.get("repeat_count", 1)),
        )
    tx = str(raw or "").strip()
    if not tx:
        return None
    return QueueItem(
        text=tx,
        project=default_project.strip(),
        thread=default_thread.strip(),
        new_chat=bool(default_new_chat),
        kind="prompt",
        delay_sec=0,
        min_hourly_pct=0,
        min_weekly_pct=0,
        target_account_id="",
        target_account_email="",
    )


@dataclass
class RunConfig:
    # 账号池与多开并行设置（默认 native 内置切号+多开，无需外部 Cockpit Tools；也兼容 cockpit 模式）
    account_backend: str = "native"   # "native" | "cockpit"
    use_relayshift: bool = True       # 启用智能多账号自动调度（兼容旧字段名）
    relayshift_dir: str = DEFAULT_RELAYSHIFT_DIR
    multi_account_parallel: bool = True
    max_parallel_instances: int = 3
    github_repo: str = DEFAULT_GITHUB_REPO
    auto_check_update: bool = True
    work_poll_sec: int = DEFAULT_WORK_POLL_SEC                     # 工作中本地文件轻检间隔（秒，不调 CLI）
    exhausted_recheck_hours: float = DEFAULT_EXHAUSTED_RECHECK_HOURS  # 全部无余额时的低频重扫间隔（小时，0=直睡到重置）
    reset_buffer_sec: int = DEFAULT_RESET_BUFFER_SEC               # 重置时间额外缓冲秒数

    # 默认项目与会话（用于新建队列项或兼容纯文本旧队列）
    target_project: str = DEFAULT_TARGET_PROJECT
    target_thread_keyword: str = ""
    chat_mode: str = "continue"  # continue | new_once | new_always

    # 待发送指令队列：支持每条独立绑定 {text, project, thread, new_chat}，也向后兼容纯字符串列表
    prompt_queue: list[Any] = field(default_factory=lambda: list(DEFAULT_PROMPT_QUEUE))

    # 兼容旧版配置字段（仅作迁移与向后兼容）
    first_prompt_pending: bool = False
    keep_existing_first: bool = False
    first_prompt: str = DEFAULT_FIRST_PROMPT
    second_prompt: str = DEFAULT_SECOND_PROMPT
    max_cycles: int = 0

    # 定位、防刷屏冷却与发送策略
    send_key: str = "auto"         # auto(安全单次Enter) | click | enter | ctrl+enter
    wait_quota_banner: bool = True
    max_quota_wait_sec: int = DEFAULT_MAX_QUOTA_WAIT_SEC
    min_send_cooldown_sec: int = DEFAULT_MIN_SEND_COOLDOWN_SEC
    codex_exe: str = ""
    window_keyword: str = ""

    # 失效订阅账号自动清理与账号优先级顺序（排在前面的优先使用）
    auto_hide_expired_accounts: bool = True
    hidden_account_ids: list[str] = field(default_factory=list)
    account_priority_order: list[str] = field(default_factory=list)


@dataclass
class SendOutcome:
    """
    单次发送尝试的精确结果（绝不短时间循环连发）：
      - confirmed: 本地 rollout 明确确认新回合已启动（出队 + 正常等待完成）
      - uncertain: 提交后未获目标回执，保留任务并暂停。
      - already_working: 发送前检测到 Codex 已在工作中（不出队，静默等待）
      - quota_blocked: 检测到额度耗尽横幅（不出队，转入 RelayShift 重刷/深度休眠）
      - network_stalled: 检测到「正在重新连接」等网络卡死提示（不出队，指数退避冷却）
      - locate_failed: 未精准定位到输入框，拒绝盲点兜底坐标（不出队，指数退避冷却）
      - not_submitted: 按键后文本仍滞留在输入框内，Codex 无响应或卡死（不出队，指数退避冷却）
    """
    status: str
    detail: str = ""


@dataclass
class VisualLocateResult:
    composer_rect: tuple[int, int, int, int]
    input_point: tuple[int, int]
    send_edge_point: tuple[int, int]
    send_circle_point: Optional[tuple[int, int]]
    send_circle_size: Optional[tuple[int, int]]
    upper_card_rect: Optional[tuple[int, int, int, int]]
    quota_banner_visual: bool = False
    quota_banner_ocr_text: Optional[str] = None
    network_issue_ocr_text: Optional[str] = None
    stop_button_visual: bool = False


@dataclass
class CodexUIState:
    window_rect: tuple[int, int, int, int]
    scanned_nodes: int
    quota_banner_text: Optional[str]
    input_control: Optional[auto.Control]
    input_rect: Optional[tuple[int, int, int, int]]
    send_button: Optional[auto.Control]
    send_button_name: Optional[str]
    send_button_enabled: Optional[bool]
    send_button_rect: Optional[tuple[int, int, int, int]]
    send_button_source: Optional[str]
    toolbar_anchor_y: Optional[int]
    stop_button_rect: Optional[tuple[int, int, int, int]]
    stop_button_detected: bool
    visual: Optional[VisualLocateResult] = None
    ocr_input_point: Optional[tuple[int, int]] = None
    conversation_locked: bool = False
    network_warning: bool = False
    multiple_editors: bool = False


@dataclass
class InspectReport:
    ok: bool
    summary: str
    proc_name: str = ""
    window_title: str = ""
    exe_path: str = ""
    launch_targets: list[tuple[str, str]] = field(default_factory=list)
    quota_banner: Optional[str] = None
    input_point: Optional[tuple[int, int, str]] = None
    input_preview: Optional[str] = None
    send_point: Optional[tuple[int, int, str]] = None
    stop_detected: bool = False
    debug_image_path: Optional[str] = None
    header_title: str = ""
    projects: list[SidebarProject] = field(default_factory=list)
    accounts: list[CodexAccountInfo] = field(default_factory=list)
    work_status: Optional[CodexWorkStatus] = None


class KeepAwake:
    """在等待期间防止 Windows 自动睡眠或息屏（不能绕过手动 Win+L 锁屏）。"""

    def __enter__(self) -> "KeepAwake":
        self.ping()
        return self

    def ping(self) -> None:
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
            )
        except Exception:
            pass

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        except Exception:
            pass


def is_workstation_locked() -> bool:
    try:
        user32 = ctypes.windll.user32
        hdesk = user32.OpenInputDesktop(0, False, 0x0100)
        if not hdesk:
            return True
        user32.CloseDesktop(hdesk)
        return False
    except Exception:
        return False


def _clean_text(s: Optional[str]) -> str:
    if not s:
        return ""
    cleaned = s.replace("\u200b", "").replace("\ufeff", "").replace("\r\n", "\n").strip()
    if cleaned.lower() in PLACEHOLDER_TEXTS:
        return ""
    return cleaned


def _looks_like_chat_transcript(text: str, expected_max_len: int = 1200) -> bool:
    """防止误点到聊天记录区后 Ctrl+A 把整页聊天记录当成输入框未清空草稿。"""
    if not text:
        return False
    if len(text) > max(2200, expected_max_len * 3):
        return True
    transcript_signals = 0
    for marker in ("已编辑 ", "个文件", "用时 ", "查看变更", "再显示 ", "unexpected status "):
        if marker in text:
            transcript_signals += 1
    return transcript_signals >= 2


def get_process_info(pid: int) -> tuple[str, str]:
    try:
        p = psutil.Process(pid)
        name = p.name()
        try:
            exe = p.exe()
        except Exception:
            exe = ""
        return name, exe
    except Exception:
        return "", ""


def get_rect_tuple(ctrl: auto.Control) -> tuple[int, int, int, int]:
    try:
        r = ctrl.BoundingRectangle
        return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        return (0, 0, 0, 0)


def find_codex_window(
    keyword: Optional[str] = None,
    allowed_pids: Optional[set[int]] = None,
    excluded_pids: Optional[set[int]] = None,
) -> tuple[auto.Control, str, str]:
    candidates: list[tuple[int, auto.Control, str, str]] = []
    kw = (keyword or "").strip()

    children = []
    native = {}
    if allowed_pids:
        native = desktop_windows(allowed_pids)
        if len(native) > 1:
            raise InstanceWindowError("同一实例存在多个可见 Codex 窗口，无法唯一确认目标")
        if native:
            hwnd = next(iter(native))
            try:
                direct = auto.ControlFromHandle(hwnd)
                if direct and direct.ProcessId == native[hwnd]:
                    children = [direct]
            except Exception:
                pass
    if not children:
        children = auto.GetRootControl().GetChildren()
    for child in children:
        try:
            if child.ControlTypeName != "WindowControl" and not (
                    allowed_pids and child.ControlTypeName == "PaneControl" and child.NativeWindowHandle in native):
                continue
            pid = int(getattr(child, "ProcessId", 0) or 0)
            if native and child.NativeWindowHandle not in native:
                continue
            if allowed_pids is not None and pid not in allowed_pids:
                continue
            if child.NativeWindowHandle and not ctypes.windll.user32.IsWindowVisible(child.NativeWindowHandle):
                continue
            if excluded_pids is not None and pid in excluded_pids:
                continue
            left, top, right, bottom = get_rect_tuple(child)
            width, height = right - left, bottom - top
            is_iconic = bool(ctypes.windll.user32.IsIconic(child.NativeWindowHandle)) if child.NativeWindowHandle else False
            if not is_iconic and (width < 400 or height < 300):
                continue

            proc_name, exe_path = get_process_info(pid)
            proc_l = proc_name.lower()
            exe_l = exe_path.lower()
            title = (child.Name or "").strip()
            title_l = title.lower()
            if re.match(r"^dot(?:$|\s*[-|:·])", title_l) or title_l.endswith((" - dot", " | dot")):
                continue
        except Exception:
            continue

        if kw:
            kw_l = kw.lower()
            if kw_l in proc_l or kw_l in exe_l or kw_l in title_l:
                score = 120 if kw_l in exe_l else (100 if kw_l in proc_l else 80)
                if proc_l in EXCLUDED_PROCESS_NAMES:
                    score -= 70
                candidates.append((score, child, proc_name, exe_path))
            continue

        if proc_l in EXCLUDED_PROCESS_NAMES:
            continue

        if "openai.codex" in exe_l:
            candidates.append((130, child, proc_name, exe_path))
        elif proc_l == "codex.exe" or "codex" in proc_l or "codex" in exe_l:
            candidates.append((115, child, proc_name, exe_path))
        elif proc_l == "chatgpt.exe" or ("openai" in exe_l and "windowsapps" in exe_l):
            candidates.append((100, child, proc_name, exe_path))
        elif title_l in ("codex", "chatgpt") or title_l.startswith("codex ") or "codex" in title_l:
            candidates.append((75, child, proc_name, exe_path))

    if not candidates:
        raise RuntimeError("未找到运行中的 Codex/ChatGPT 桌面端窗口。")

    candidates.sort(key=lambda x: (x[0], _window_area(x[1])), reverse=True)
    _, best_win, best_proc, best_exe = candidates[0]
    return best_win, best_proc, best_exe


def _window_area(win) -> int:
    try:
        l, t, r, b = _window_rect(win)
        return max(0, r-l) * max(0, b-t)
    except Exception:
        return 0


def discover_codex_launch_targets(
    explicit_exe: Optional[str] = None,
    cached_exe: Optional[str] = None,
) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []

    def add(kind: str, val: str) -> None:
        if val and (kind, val) not in targets:
            targets.append((kind, val))

    if explicit_exe and os.path.exists(explicit_exe) and "windowsapps" not in explicit_exe.lower():
        add("exe", explicit_exe)

    try:
        ps = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-Command",
                "Get-StartApps | Where-Object { $_.AppID -like 'OpenAI.Codex_*!App' } | Select-Object -ExpandProperty AppID",
            ],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if ps.returncode == 0:
            for line in ps.stdout.splitlines():
                if re.fullmatch(r"OpenAI\.Codex_[a-z0-9]+!App", line.strip(), re.I):
                    add("appid", line.strip())
                    return targets
    except Exception:
        pass

    if cached_exe and os.path.exists(cached_exe) and "windowsapps" not in cached_exe.lower():
        add("exe", cached_exe)

    local_app = os.environ.get("LOCALAPPDATA", "")
    app_data = os.environ.get("APPDATA", "")
    prog_data = os.environ.get("ProgramData", "")
    prog_files = os.environ.get("ProgramFiles", "")

    for p in (
        os.path.join(local_app, "Microsoft", "WindowsApps", "chatgpt-desktop.exe"),
        os.path.join(local_app, "Programs", "Codex", "Codex.exe"),
        os.path.join(local_app, "Programs", "OpenAI Codex", "Codex.exe"),
        os.path.join(local_app, "Codex", "Codex.exe"),
        os.path.join(prog_files, "Codex", "Codex.exe"),
        os.path.join(prog_files, "OpenAI Codex", "Codex.exe"),
    ):
        if os.path.isabs(p) and os.path.isfile(p):
            add("exe", p)

    for base in (
        os.path.join(app_data, "Microsoft", "Windows", "Start Menu", "Programs"),
        os.path.join(prog_data, "Microsoft", "Windows", "Start Menu", "Programs"),
    ):
        if os.path.isabs(base) and os.path.isdir(base):
            for lnk in Path(base).rglob("*.lnk"):
                if lnk.stem.casefold() in ("codex", "openai codex"):
                    add("shortcut", str(lnk))

    return targets


class _WIN_RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITOR_INFO(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("monitor", _WIN_RECT), ("work", _WIN_RECT), ("flags", ctypes.c_uint32)]


@contextmanager
def _physical_desktop():
    # Tk has already fixed the process DPI at startup. Scope per-monitor
    # awareness to the UI driver so UIA, GDI and cursor coordinates agree.
    setter = getattr(ctypes.windll.user32, "SetThreadDpiAwarenessContext", None)
    previous = None
    if setter:
        setter.restype = ctypes.c_void_p
        previous = setter(ctypes.c_void_p(-4)) or setter(ctypes.c_void_p(-3))
        if not previous:
            raise InstanceWindowError("无法统一窗口和截屏的 DPI 坐标，已取消操作")
    try:
        yield
    finally:
        if previous:
            setter(ctypes.c_void_p(previous))


def _window_rect(win):
    """Use the visible physical frame, excluding invisible resize borders."""
    hwnd = getattr(win, "NativeWindowHandle", 0)
    if isinstance(hwnd, int) and hwnd:
        rect = _WIN_RECT()
        try:
            result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                ctypes.c_void_p(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect))
            if result == 0 and rect.right > rect.left and rect.bottom > rect.top:
                return rect.left, rect.top, rect.right, rect.bottom
        except (AttributeError, OSError):
            pass
    return get_rect_tuple(win)


def _region_controls(win, area):
    """Walk the bound HWND, pruning offscreen lists and unrelated document branches."""
    left, top, right, bottom = area
    deadline = time.monotonic() + 2.5
    stack = [(win, 0)]
    for _ in range(3500):
        if not stack or time.monotonic() >= deadline:
            break
        node, depth = stack.pop()
        try:
            if depth:
                rect = get_rect_tuple(node)
                l, t, r, b = rect
                if l < r and t < b:
                    if r <= left or l >= right or b <= top or t >= bottom or node.IsOffscreen:
                        continue
                    if left <= l and top <= t and r <= right and b <= bottom:
                        yield node, rect
            if depth < 48:
                stack.extend((child, depth+1) for child in reversed(node.GetChildren()))
        except Exception:
            continue  # A recycled Electron row must not invalidate its siblings.


def _centered_window(wr, wa, dpi=96):
    width, height = wa.right - wa.left, wa.bottom - wa.top
    if width <= 40 or height <= 40 or wr.right <= wr.left or wr.bottom <= wr.top:
        return None
    w = min(width - 16, max(wr.right - wr.left, int(1060 * dpi / 96)))
    h = min(height - 16, max(wr.bottom - wr.top, int(680 * dpi / 96)))
    x, y = wa.left + (width - w)//2, wa.top + (height - h)//2
    if (w == wr.right - wr.left and h == wr.bottom - wr.top
            and abs(x - wr.left) <= 4 and abs(y - wr.top) <= 4):
        return None
    return x, y, w, h


def _ensure_window_inside_work_area(hwnd: int) -> None:
    """Centre only the bound, restored document on its own monitor before measuring it."""
    if not hwnd:
        return
    user32 = ctypes.windll.user32
    if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
        return
    wa = _WIN_RECT()
    wr = _WIN_RECT()
    try:
        info = _MONITOR_INFO()
        info.size = ctypes.sizeof(info)
        user32.MonitorFromWindow.restype = ctypes.c_void_p
        monitor = user32.MonitorFromWindow(hwnd, 2)
        if monitor and user32.GetMonitorInfoW(ctypes.c_void_p(monitor), ctypes.byref(info)):
            wa = info.work
        elif not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0):
            return
        if not user32.GetWindowRect(hwnd, ctypes.byref(wr)):
            return
        dpi = getattr(user32, "GetDpiForWindow", lambda _: 96)(hwnd) or 96
        target = _centered_window(wr, wa, dpi)
        if not target:
            return
        user32.SetWindowPos(hwnd, 0, *target, 0x0004 | SWP_SHOWWINDOW)
        time.sleep(0.25)
    except Exception:
        pass


def focus_window(win: auto.Control) -> bool:
    hwnd = win.NativeWindowHandle
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    if hwnd and user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.45)
    elif hwnd:
        user32.ShowWindow(hwnd, SW_SHOW)

    if hwnd:
        _ensure_window_inside_work_area(hwnd)

    try:
        win.SetActive()
    except Exception:
        pass

    if hwnd and user32.GetForegroundWindow() != hwnd:
        try:
            fg_hwnd = user32.GetForegroundWindow()
            cur_tid = kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            target_tid = user32.GetWindowThreadProcessId(hwnd, None)

            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, fg_tid, True)
            if target_tid and target_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, target_tid, True)

            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)

            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            if target_tid and target_tid != cur_tid:
                user32.AttachThreadInput(cur_tid, target_tid, False)
        except Exception:
            pass

    if hwnd and user32.GetForegroundWindow() != hwnd:
        try:
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            user32.SetForegroundWindow(hwnd)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
        except Exception:
            try:
                user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
            except Exception:
                pass

    try:
        win.SetFocus()
    except Exception:
        pass
    time.sleep(0.5)
    return bool(hwnd and user32.GetForegroundWindow() == hwnd)


def locate_composer_visually_from_rgb(
    rgb: np.ndarray,
    origin_x: int = 0,
    origin_y: int = 0,
) -> Optional[VisualLocateResult]:
    h, w, _ = rgb.shape
    if w < 300 or h < 250:
        return None

    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    bg_region = gray[int(h * 0.35):int(h * 0.62), int(w * 0.22):int(w * 0.96)]
    bg_gray = int(np.median(bg_region))

    x0, y0 = int(w * 0.03), int(h * 0.48)
    roi = gray[y0:, x0:]
    # 阈值降到 7，确保低对比度的空单行输入框也能稳定检出
    mask = (np.abs(roi.astype(int) - bg_gray) > 7).astype(np.uint8) * 255
    kw = max(15, int(w * 0.015))
    closed = cv2.morphologyEx(
        mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (kw, 1))
    )
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    cards: list[tuple[int, int, int, int]] = []
    min_card_h = max(24, int(h * 0.032))
    max_card_h = int(h * 0.48)
    for cnt in contours:
        bx, by, bw, bh = cv2.boundingRect(cnt)
        if bw < w * 0.32 or not (min_card_h <= bh <= max_card_h):
            continue
        l, t, r, b = x0 + bx, y0 + by, x0 + bx + bw, y0 + by + bh
        if r < w * 0.45:
            continue
        cards.append((l, t, r, b))

    bottom_cards = [c for c in cards if c[3] > h * 0.78]
    if not bottom_cards:
        return None

    bottom_cards.sort(key=lambda c: c[3], reverse=True)
    cl, ct, cr, cb = bottom_cards[0]
    cw, ch = cr - cl, cb - ct

    upper_card = None
    quota_banner_visual = False
    gap_limit = max(30, int(h * 0.05))
    align_tol = max(30, int(cw * 0.06))
    for c in cards:
        if c == (cl, ct, cr, cb):
            continue
        ul, ut, ur, ub = c
        if abs(ul - cl) < align_tol and abs(ur - cr) < align_tol and 0 <= (ct - ub) <= gap_limit:
            upper_card = (origin_x + ul, origin_y + ut, origin_x + ur, origin_y + ub)
            uc_right = gray[ut:ub, ul + int((ur - ul) * 0.65):ur]
            if bg_gray < 160 and uc_right.size > 0 and float(np.mean(uc_right > 220)) > 0.08:
                quota_banner_visual = True
            break

    # In light mode the shadows of two adjacent cards can form one contour.
    # The dark action pill locates a candidate banner; only OCR can confirm it.
    if bg_gray >= 180 and ch > cw * 0.22:
        mid = ct + ch // 2
        right = gray[ct:mid, cl + int(cw * 0.68):cr]
        pills, _ = cv2.findContours((right < 90).astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for pill in pills:
            _, py, pw, ph = cv2.boundingRect(pill)
            if (0.07 * cw <= pw <= 0.23 * cw and 0.03 * cw <= ph <= 0.085 * cw
                    and cv2.contourArea(pill) > 0.5 * pw * ph and py + ph < mid - ct):
                upper_card = (origin_x + cl, origin_y + ct, origin_x + cr, origin_y + mid)
                ct, ch = mid, cb - mid
                break

    toolbar_reserve = max(36, min(140, int(cw * 0.075)))
    # 从底部工具栏上方反推文字输入行：兼容普通单行/多行输入框，也避开「新聊天」输入框顶部的“此计算机 | 项目名”抬头条
    ix = int(cl + cw * 0.45)
    if ch > toolbar_reserve + max(72, int(cw * 0.09)):
        # 较高的输入框（含多行草稿，或“新聊天”带顶部“此计算机”条的输入框）-> 落点放在底部工具栏正上方文字区中段
        iy = int(max(ct + 14, cb - toolbar_reserve - max(24, int(cw * 0.028))))
    else:
        text_area_h = max(14, ch - toolbar_reserve)
        iy = int(ct + max(12, min(text_area_h * 0.50, text_area_h - 6)))

    margin = max(15, min(80, int(cw * 0.029)))
    edge_sx, edge_sy = cr - margin, cb - margin

    sub_h = min(ch, max(40, int(cw * 0.10)))
    sub_w = min(cw, max(44, int(cw * 0.12)))
    sub = rgb[cb - sub_h:cb, cr - sub_w:cr]
    interior_y1 = max(ct + 4, cb - sub_h)
    interior_y2 = max(interior_y1 + 4, cb - 6)
    comp_bg = np.median(rgb[interior_y1:interior_y2, cl + cw // 3:cl + cw // 2], axis=(0, 1))
    diff = np.linalg.norm(sub.astype(float) - comp_bg, axis=2)
    bmask = (diff > 18).astype(np.uint8) * 255
    ek = max(3, int(cw * 0.005) | 1)
    bmask = cv2.morphologyEx(
        bmask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ek, ek))
    )
    bcnts, _ = cv2.findContours(bmask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    min_d = max(14, int(cw * 0.022))
    max_d = max(68, int(cw * 0.095))
    edge_min_pad = max(8, int(cw * 0.012))
    best_circle_pt: Optional[tuple[int, int]] = None
    best_circle_sz: Optional[tuple[int, int]] = None
    best_score = -1.0

    for cnt in bcnts:
        bx, by, bw, bh = cv2.boundingRect(cnt)
        if not (min_d <= bw <= max_d and min_d <= bh <= max_d):
            continue
        aspect = bw / float(bh)
        if not (0.75 <= aspect <= 1.33):
            continue
        area = cv2.contourArea(cnt)
        fill = area / float(bw * bh)
        if fill < 0.45:
            continue
        abs_cx = cr - sub_w + bx + bw / 2.0
        abs_cy = cb - sub_h + by + bh / 2.0
        if (cr - abs_cx) < edge_min_pad or (cb - abs_cy) < edge_min_pad:
            continue
        dist = ((abs_cx - edge_sx) ** 2 + (abs_cy - edge_sy) ** 2) ** 0.5
        if dist > max(45.0, cw * 0.08):
            continue
        score = 100.0 - dist + fill * 20.0
        if score > best_score:
            best_score = score
            best_circle_pt = (origin_x + int(round(abs_cx)), origin_y + int(round(abs_cy)))
            best_circle_sz = (int(bw), int(bh))

    stop_button_visual = False
    if best_circle_pt is not None and best_circle_sz is not None:
        # 检测「工作中白底深色方块 ■ 停止按钮」：外环高亮白 (>195) 且中心实心深色方块占比高
        scx = best_circle_pt[0] - origin_x
        scy = best_circle_pt[1] - origin_y
        sr = max(6, min(best_circle_sz[0], best_circle_sz[1]) // 2)
        py1, py2 = max(0, scy - sr), min(h, scy + sr)
        px1, px2 = max(0, scx - sr), min(w, scx + sr)
        patch = gray[py1:py2, px1:px2]
        if patch.size >= 36:
            ph, pw = patch.shape
            cy1, cy2 = max(0, int(ph * 0.34)), min(ph, int(ph * 0.66))
            cx1, cx2 = max(0, int(pw * 0.34)), min(pw, int(pw * 0.66))
            center_box = patch[cy1:cy2, cx1:cx2]
            if center_box.size >= 9:
                outer_bright_ratio = float(np.mean(patch > 195))
                center_dark_ratio = float(np.mean(center_box < 95))
                if outer_bright_ratio > 0.35 and center_dark_ratio > 0.65:
                    stop_button_visual = True

    return VisualLocateResult(
        composer_rect=(origin_x + cl, origin_y + ct, origin_x + cr, origin_y + cb),
        input_point=(origin_x + ix, origin_y + iy),
        send_edge_point=(origin_x + edge_sx, origin_y + edge_sy),
        send_circle_point=best_circle_pt,
        send_circle_size=best_circle_sz,
        upper_card_rect=upper_card,
        quota_banner_visual=quota_banner_visual,
        stop_button_visual=stop_button_visual,
    )


def locate_composer_visually(
    win_rect: tuple[int, int, int, int],
    check_upper_card_ocr: bool = False,
    check_network_ocr: bool = False,
) -> tuple[Optional[VisualLocateResult], Optional[Image.Image]]:
    wl, wt, wr, wb = win_rect
    if wr - wl < 300 or wb - wt < 250:
        return None, None
    shot = None
    try:
        shot = ImageGrab.grab(bbox=(wl, wt, wr, wb), all_screens=True)
        rgb = np.array(shot.convert("RGB"))
        res = locate_composer_visually_from_rgb(rgb, origin_x=wl, origin_y=wt)
        # 对新版 Codex（“升级”按钮已改为深蓝灰色）的上方卡片补做轻量 OCR，精准确认是否为额度用完横幅
        if check_upper_card_ocr and res is not None and res.upper_card_rect is not None and not res.quota_banner_visual:
            ocr_txt = ocr_check_card_for_quota_banner(shot, res.upper_card_rect, origin_x=wl, origin_y=wt)
            if ocr_txt:
                res.quota_banner_visual = True
                res.quota_banner_ocr_text = ocr_txt
        if check_network_ocr and res is not None and not res.quota_banner_visual:
            net_txt = ocr_check_card_for_network_issue(shot, res.upper_card_rect, origin_x=wl, origin_y=wt)
            if net_txt:
                res.network_issue_ocr_text = net_txt
        return res, shot
    except Exception:
        # Losing a composer contour must not discard a readable sidebar.
        return None, shot


def _scan_codex_ui_once(win: auto.Control) -> CodexUIState:
    win_rect = _window_rect(win)
    wl, wt, wr, wb = win_rect
    ww = max(1, wr - wl)
    wh = max(1, wb - wt)

    quota_banner_text: Optional[str] = None
    edit_candidates: list[tuple[float, auto.Control, tuple[int, int, int, int]]] = []
    editors = []
    named_send_candidates: list[tuple[int, auto.Control, str, bool, tuple[int, int, int, int]]] = []
    all_bottom_buttons: list[tuple[auto.Control, str, bool, tuple[int, int, int, int]]] = []
    toolbar_anchor_ys: list[int] = []
    stop_detected = False
    locked_elsewhere = False
    network_warning = False
    stop_rect: Optional[tuple[int, int, int, int]] = None

    scanned = 0
    max_nodes = 2500
    deadline = time.monotonic() + 2.5
    stack: list[tuple[auto.Control, int]] = [(win, 0)]
    max_depth = 48

    while stack and scanned < max_nodes and time.monotonic() < deadline:
        ctrl, depth = stack.pop()
        scanned += 1

        rect = get_rect_tuple(ctrl)
        l, t, r, b = rect
        w, h = r - l, b - t
        has_box = w > 0 and h > 0
        cx = (l + r) / 2.0
        cy = (t + b) / 2.0

        if has_box and depth >= 3 and (r < wl + ww * 0.19 or b < wt + wh * 0.42 or l >= wr or t >= wb):
            continue
        # Electron exposes the scrolling transcript as a tall sibling of
        # the fixed editor. Its text and action buttons are not UI warnings.
        if depth >= 3 and has_box and l > wl + ww * 0.12 and h > wh * 1.1:
            continue
        try:
            ctype = ctrl.ControlTypeName
            if has_box and depth and ctrl.IsOffscreen:
                continue
            name = (ctrl.Name or "").strip() if ctype in (
                "ButtonControl", "TextControl", "StatusBarControl", "AlertControl") else ""
        except Exception:
            continue  # Electron may replace a node while enumerating the frame.
        name_l = name.casefold()
        in_main_x = has_box and wl + ww * 0.20 < cx < wr and cy < wb
        in_lower_half = cy > wt + wh * 0.55

        if name and in_main_x and cy > wt + wh * 0.8 and conversation_locked(name):
            locked_elsewhere = True
        if name and in_main_x and cy > wt + wh * 0.68 and name_l.startswith(NETWORK_WARNINGS):
            network_warning = True

        if name and in_main_x and in_lower_half and quota_banner_text is None:
            for kw in QUOTA_BANNER_KEYWORDS:
                if kw in name_l:
                    quota_banner_text = name
                    break

        if has_box and w >= 140 and h >= 16:
            if cx > wl + ww * 0.25 and cy > wt + wh * 0.55 and b <= wb + 10:
                try:
                    is_edit = ctype == "EditControl" and ctrl.IsEnabled and ctrl.IsKeyboardFocusable
                except Exception:
                    continue
                is_editable_doc = False
                if not is_edit and ctype in ("DocumentControl", "GroupControl", "PaneControl"):
                    if h < wh * 0.42 and getattr(ctrl, "IsKeyboardFocusable", False):
                        try:
                            if ctrl.GetValuePattern() is not None:
                                is_editable_doc = True
                        except Exception:
                            pass
                if is_edit or is_editable_doc:
                    score = (10000.0 if is_edit else 0.0) + b * 2.0 + w * 0.5
                    (editors if is_edit else edit_candidates).append((score, ctrl, rect))

        if ctype == "ButtonControl" and has_box and cx > wl + ww * 0.22 and cy > wt + wh * 0.72:
            is_enabled = bool(getattr(ctrl, "IsEnabled", True))
            all_bottom_buttons.append((ctrl, name, is_enabled, rect))

            if any(kw in name_l for kw in TOOLBAR_ANCHOR_KEYWORDS):
                toolbar_anchor_ys.append(int(cy))

            if cx > wl + ww * 0.50:
                if any(kw in name_l for kw in STOP_BUTTON_KEYWORDS):
                    stop_detected = True
                    stop_rect = rect
                elif not any(kw in name_l for kw in FORBIDDEN_BUTTON_KEYWORDS):
                    if any(kw in name_l for kw in SEND_BUTTON_KEYWORDS):
                        priority = 100 + (20 if "queue" in name_l or "排队" in name_l else 0) + (10 if is_enabled else 0)
                        named_send_candidates.append((priority, ctrl, name, is_enabled, rect))

        if depth < max_depth:
            try:
                children = ctrl.GetChildren()
            except Exception:
                children = []
            for ch in children:
                stack.append((ch, depth + 1))

    best_input = None
    best_input_rect = None
    multiple_editors = False
    edit_candidates = editors or edit_candidates
    if edit_candidates:
        edit_candidates.sort(key=lambda x: x[0], reverse=True)
        _, best_input, best_input_rect = edit_candidates[0]
        # An inline question can have its own text box. Ignore only nested
        # representations of the same field, never choose by vertical rank.
        multiple_editors = any(not _point_hits_rect(((l+r)//2, (t+b)//2), best_input_rect, pad=0)
                               for _, _, (l,t,r,b) in editors[1:])

    toolbar_anchor_y = int(np.median(toolbar_anchor_ys)) if toolbar_anchor_ys else None

    best_send = None
    best_send_name = None
    best_send_enabled = None
    best_send_rect = None
    best_send_source = None

    if named_send_candidates:
        named_send_candidates.sort(key=lambda x: x[0], reverse=True)
        _, best_send, best_send_name, best_send_enabled, best_send_rect = named_send_candidates[0]
        best_send_source = "uia-named"
    elif toolbar_anchor_y is not None:
        row_candidates = []
        for ctrl, name, is_enabled, rect in all_bottom_buttons:
            l, t, r, b = rect
            bw, bh = r - l, b - t
            cx, cy = (l + r) / 2.0, (t + b) / 2.0
            name_l = name.lower()
            if abs(cy - toolbar_anchor_y) > 22 or cx <= wl + ww * 0.55:
                continue
            if any(kw in name_l for kw in STOP_BUTTON_KEYWORDS) or any(kw in name_l for kw in FORBIDDEN_BUTTON_KEYWORDS):
                continue
            if 14 <= bw <= 80 and 14 <= bh <= 80:
                row_candidates.append((cx, ctrl, name or "<unlabeled-rightmost>", is_enabled, rect))
        if row_candidates:
            row_candidates.sort(key=lambda x: x[0], reverse=True)
            _, best_send, best_send_name, best_send_enabled, best_send_rect = row_candidates[0]
            best_send_source = "uia-toolbar-relative"

    return CodexUIState(
        window_rect=win_rect,
        scanned_nodes=scanned,
        quota_banner_text=quota_banner_text,
        input_control=best_input,
        input_rect=best_input_rect,
        send_button=best_send,
        send_button_name=best_send_name,
        send_button_enabled=best_send_enabled,
        send_button_rect=best_send_rect,
        send_button_source=best_send_source,
        toolbar_anchor_y=toolbar_anchor_y,
        stop_button_rect=stop_rect,
        stop_button_detected=stop_detected,
        conversation_locked=locked_elsewhere,
        network_warning=network_warning,
        multiple_editors=multiple_editors,
    )


def scan_codex_ui(
    win: auto.Control,
    retry_for_electron: bool = False,
    with_visual: bool = True,
    check_quota_ocr: bool = False,
    check_network_ocr: bool = False,
) -> CodexUIState:
    state = _scan_codex_ui_once(win)
    if retry_for_electron and state.input_control is None and state.scanned_nodes < 80:
        time.sleep(0.6)
        state = _scan_codex_ui_once(win)
    if with_visual:
        visual, shot = locate_composer_visually(
            state.window_rect,
            check_upper_card_ocr=check_quota_ocr and not state.quota_banner_text,
        )
        state.visual = visual
        if visual and state.input_rect:
            l, t, r, b = state.input_rect
            if not _point_hits_rect(((l+r)//2, (t+b)//2), visual.composer_rect, pad=0):
                state.input_control = state.input_rect = None
        if check_network_ocr and shot is not None and not state.conversation_locked and not state.network_warning:
            # An exposed editor plus its toolbar is positive evidence of a usable
            # composer. Still inspect a separate warning card or an incomplete UIA tree.
            editor = state.input_control is not None and state.toolbar_anchor_y is not None
            wl, wt, _, _ = state.window_rect
            if visual and (visual.upper_card_rect or not editor):
                visual.network_issue_ocr_text = ocr_check_card_for_network_issue(
                    shot, visual.upper_card_rect, origin_x=wl, origin_y=wt)
            if not editor or (visual and visual.upper_card_rect):
                state.conversation_locked = conversation_locked_via_ocr(shot)
        if visual is None and shot is not None and state.input_control is None and state.toolbar_anchor_y is None:
            wl, wt, _, _ = state.window_rect
            state.ocr_input_point = find_bottom_toolbar_anchor_via_ocr(shot, origin_x=wl, origin_y=wt)
    return state


def _point_hits_rect(pt: tuple[int, int], rect: Optional[tuple[int, int, int, int]], pad: int = 8) -> bool:
    if rect is None:
        return False
    x, y = pt
    l, t, r, b = rect
    return (l - pad) <= x <= (r + pad) and (t - pad) <= y <= (b + pad)


def resolve_input_click_point(
    state: CodexUIState,
    single_line_bias: bool = False,
    allow_fallback: bool = False,
) -> Optional[tuple[int, int, str]]:
    if state.multiple_editors is True:
        return None
    if state.input_rect:
        l, t, r, b = state.input_rect
        return int(l + (r - l) * 0.45), int(t + (b - t) * 0.55), "uia-edit"

    if state.visual is not None:
        vx, vy = state.visual.input_point
        return vx, vy, "visual-composer-edge"

    if state.ocr_input_point is not None:
        ox, oy = state.ocr_input_point
        return ox, oy, "ocr-toolbar-anchor"

    wl, wt, wr, wb = state.window_rect
    ww, wh = wr - wl, wb - wt
    if state.toolbar_anchor_y is not None:
        return int(wl + ww * 0.58), int(state.toolbar_anchor_y - 36), "uia-toolbar-relative"

    if not allow_fallback:
        return None

    # 仅自检预览允许估算兜底坐标；真实发送绝不盲点兜底坐标！
    offset_from_bottom = max(46, int(wh * (0.068 if single_line_bias else 0.082)))
    return int(wl + ww * 0.58), int(wb - offset_from_bottom), "window-edge-fallback"


def resolve_send_button_point(
    state: CodexUIState,
    require_safe_from_stop: bool = True,
) -> Optional[tuple[int, int, str]]:
    candidates: list[tuple[int, int, str]] = []

    if state.send_button and state.send_button_enabled is not False and state.send_button_rect:
        l, t, r, b = state.send_button_rect
        candidates.append(((l + r) // 2, (t + b) // 2, state.send_button_source or "uia-button"))

    if state.visual is not None:
        if state.visual.send_circle_point is not None:
            sx, sy = state.visual.send_circle_point
            candidates.append((sx, sy, "visual-circle"))
        ex, ey = state.visual.send_edge_point
        candidates.append((ex, ey, "visual-composer-edge"))

    if state.input_rect and state.toolbar_anchor_y is not None:
        _, _, ir, _ = state.input_rect
        candidates.append((ir - 16, state.toolbar_anchor_y, "uia-edit-edge+toolbar"))

    for x, y, src in candidates:
        if require_safe_from_stop and _point_hits_rect((x, y), state.stop_button_rect, pad=10):
            continue
        return x, y, src
    return None


def build_composer_retry_points(
    state: CodexUIState,
    initial_pt: tuple[int, int],
    ocr_pt: Optional[tuple[int, int]] = None,
) -> list[tuple[int, int, str]]:
    """
    当首次点击输入框后检测到焦点误落聊天记录区时，生成一组位于输入框内部的安全备选坐标
    （依次涵盖 OCR 锚点、OCR 锚点上移、输入框中上部与左上部、以及 UIA 编辑框），
    自动过滤掉与首次失败点几乎重合或靠近停止/发送按钮的坐标。
    """
    wl, wt, wr, wb = state.window_rect
    ww = max(1, wr - wl)
    wh = max(1, wb - wt)
    ix, iy = initial_pt

    raw: list[tuple[int, int, str]] = []
    if ocr_pt is not None:
        ox, oy = ocr_pt
        raw.append((ox, oy, "ocr-anchor"))
        raw.append((max(wl + int(ww * 0.28), ox - max(40, int(ww * 0.08))), max(wt + int(wh * 0.68), oy - 20), "ocr-anchor-up"))

    if state.visual is not None:
        cl, ct, cr, cb = state.visual.composer_rect
        cw = max(1, cr - cl)
        ch = max(1, cb - ct)
        raw.append((int(cl + cw * 0.28), int(ct + max(14, min(28, ch * 0.26))), "composer-upper-left"))
        raw.append((int(cl + cw * 0.45), max(ct + 14, iy - 16), "composer-up-16"))
        if ch >= 72:
            raw.append((int(cl + cw * 0.38), max(ct + 14, iy - 34), "composer-up-34"))

    if state.input_rect is not None:
        il, it, ir, ib = state.input_rect
        raw.append((int(il + (ir - il) * 0.30), int(it + (ib - it) * 0.40), "uia-edit-upper-left"))

    filtered: list[tuple[int, int, str]] = []
    seen: list[tuple[int, int]] = [(ix, iy)]
    for x, y, tag in raw:
        x = max(wl + int(ww * 0.22), min(wr - 24, int(x)))
        y = max(wt + int(wh * 0.55), min(wb - 18, int(y)))
        if _point_hits_rect((x, y), state.stop_button_rect, pad=14):
            continue
        if _point_hits_rect((x, y), state.send_button_rect, pad=14):
            continue
        if any(abs(x - sx) <= 4 and abs(y - sy) <= 4 for sx, sy in seen):
            continue
        seen.append((x, y))
        filtered.append((x, y, tag))
    return filtered


def compute_locate_retry_plan(locate_fail_streak: int, is_any_working: bool) -> tuple[bool, int]:
    """An unavailable composer is not authorization to restart a user's desktop."""
    return False, 45 if is_any_working else min(60, 15 * max(1, locate_fail_streak))


def filter_candidate_accounts_for_item(
    item: QueueItem,
    accounts: list[CodexAccountInfo],
    bound_id: Optional[str],
    use_multi_account: bool = True,
) -> list[CodexAccountInfo]:
    """根据队列条目是否指定账号，返回该条目的候选账号池。"""
    taid = (item.target_account_id or "").strip()
    temail = (item.target_account_email or "").strip().lower()
    if taid or temail:
        exact = [a for a in accounts if taid and a.account_id == taid]
        if exact:
            return exact
        if temail and not re.fullmatch(r"codex_[0-9a-f]{24}", taid):
            by_em = [a for a in accounts if (a.email or "").strip().lower() == temail]
            if len(by_em) == 1:
                return by_em
        return []
    if use_multi_account:
        return list(accounts)
    return [a for a in accounts if a.account_id == bound_id]


def select_dispatchable_queue_candidate(
    queue_items: list[QueueItem],
    accounts: list[CodexAccountInfo],
    bound_id: Optional[str],
    priority_order: list[str],
    project_work_checker: Callable[[str, str], CodexWorkStatus],
    default_project: str = "",
    use_multi_account: bool = True,
    multi_account_parallel: bool = True,
    cooldown_remaining: Optional[Callable[[str, CodexWorkStatus], float]] = None,
    account_allowed: Optional[Callable[[CodexAccountInfo], bool]] = None,
    hidden_ids: Optional[set[str]] = None,
    check_quota: bool = True,
    instance_route: Optional[Callable[[QueueItem, CodexAccountInfo], tuple[str, str]]] = None,
) -> dict[str, Any]:
    """
    扫描队首至首个空白延时屏障（wait）前的任务，支持不同项目多账号并行调度：
      - 严格不越过空白延时项；
      - 严格保证同一项目内部 FIFO（若前一条同项目任务被阻塞，绝不跳到后一条同项目任务）；
      - 若队首项目正在工作或额度不足，但后续存在不同空闲项目且其指定/可用账号达标，则立即放行该条并行执行！
      - 若全部候选均不可执行，汇总最短的达标重置时间。
    """
    seen_projects: set[str] = set()
    working_blocked: list[tuple[int, QueueItem, CodexWorkStatus]] = []
    quota_blocked: list[tuple[int, QueueItem, list[CodexAccountInfo], int, int]] = []
    cooldowns: list[float] = []
    blockers: list[str] = []
    hidden_ids = hidden_ids or set()

    for idx, item in enumerate(queue_items):
        if item.is_wait:
            break
        proj = (item.project or default_project).strip()
        proj_key = project_key(proj) or "__default__"
        if proj_key in seen_projects:
            continue
        seen_projects.add(proj_key)

        th = "" if item.new_chat else item.thread
        pw = project_work_checker(proj, th)
        if pw.is_working:
            working_blocked.append((idx, item, pw))
            if not multi_account_parallel:
                break
            continue
        remaining = cooldown_remaining(proj_key, pw) if cooldown_remaining else 0
        if remaining > 0:
            cooldowns.append(remaining)
            if not multi_account_parallel:
                break
            continue
        if not check_quota and not (item.has_quota_condition or item.target_account_id or item.target_account_email):
            return {"ready": True, "index": idx, "item": item, "account": None, "pool": []}

        req_h = clamp_quota_pct(item.min_hourly_pct)
        req_w = clamp_quota_pct(item.min_weekly_pct)
        pool = filter_candidate_accounts_for_item(
            item,
            accounts,
            bound_id=bound_id,
            use_multi_account=use_multi_account,
        )
        pinned = item.target_account_id or item.target_account_email
        if item.target_account_id in hidden_ids:
            pool = []
        pool = [a for a in pool if a.account_id not in hidden_ids]
        if pinned and (not pool or all(a.is_subscription_invalid or a.quota_status == "error" for a in pool)):
            reason = "已隐藏或失效，请恢复显示或重新登录" if item.target_account_id in hidden_ids else (
                "不存在或身份不唯一，请重新指定" if not pool else "失效或查询失败，请检查登录与网络")
            blockers.append(f"指定账号 {item.target_account_email or pinned} {reason}")
            if not multi_account_parallel:
                break
            continue
        eligible = [a for a in pool if a.meets_quota_threshold(req_h, req_w)]
        available = [a for a in eligible if not account_allowed or account_allowed(a)]
        routes = {}
        if instance_route:
            routes = {a.account_id: instance_route(item, a) for a in available}
            available = [a for a in available if routes[a.account_id][0]]
        if eligible and not available:
            reason = next((reason for _, reason in routes.values() if reason),
                          "隔离实例已达上限或默认实例忙，请等待或关闭空闲多开")
            blockers.append(f"项目「{proj}」{reason}")
            if not multi_account_parallel:
                break
            continue
        chosen = pick_best_usable_account(
            available,
            prefer_bound=True,
            min_hourly_pct=req_h,
            min_weekly_pct=req_w,
            priority_order=priority_order,
        )
        if chosen is not None:
            return {
                "ready": True,
                "index": idx,
                "item": item,
                "account": chosen,
                "instance_mode": routes[chosen.account_id][0] if instance_route else None,
                "pool": pool,
            }
        quota_blocked.append((idx, item, pool, req_h, req_w))
        if not multi_account_parallel:
            break

    # 计算所有额度受阻候选中的最短恢复时间
    best_rec_acc: Optional[CodexAccountInfo] = None
    best_rec_ts: Optional[int] = None
    now_ts = time.time()
    for _idx, _item, pool, req_h, req_w in quota_blocked:
        r_acc, r_ts = find_earliest_recovery(
            pool,
            now_ts=now_ts,
            min_hourly_pct=req_h,
            min_weekly_pct=req_w,
        )
        if r_ts is not None and (best_rec_ts is None or r_ts < best_rec_ts):
            best_rec_ts = r_ts
            best_rec_acc = r_acc

    return {
        "ready": False,
        "working_blocked": working_blocked,
        "quota_blocked": quota_blocked,
        "earliest_rec_acc": best_rec_acc,
        "cooldown_sec": min(cooldowns, default=None),
        "blockers": blockers,
        "earliest_rec_ts": best_rec_ts,
    }


def continuation_thread(projects: list[LocalCodexProject], name: str, keyword: str) -> Optional[LocalCodexThread]:
    matches = [p for p in projects if project_key(p.name) == project_key(name)]
    if len(matches) != 1 or not matches[0].threads:
        return None
    threads = matches[0].threads
    if keyword:
        key = project_key(keyword)
        exact = [t for t in threads if project_key(t.title) == key]
        threads = exact or [t for t in threads if key and key in project_key(t.title)]
        if len(threads) != 1:
            return None
    return threads[0]


def _similar_project_row(projects, target, names, title, titles, controls, top):
    """Only navigate to an exact, globally unique child of one isolated OCR near-match."""
    if not title or not matches_unique_title(title, title, titles):
        return None
    known = {project_key(n) for n in names}
    if any(project_key(p.name) == project_key(target) for p in projects):
        return None
    if any(project_key(ln.clean_text) == project_key(target) for ln in controls):
        return None
    rows = [(p, t) for p in projects for t in p.threads if project_key(t.title) == project_key(title)]
    if len(rows) != 1:
        return None
    row, child = rows[0]
    if project_key(row.name) in known or not row.center[1] < child.center[1]:
        return None
    if any(project_key(ln.clean_text) in known and row.rect[1] <= top + ln.cy < child.center[1]
           for ln in controls):
        return None
    score = project_ocr_similarity(row.name, target, names)
    if not score or any(other is not row and project_ocr_similarity(other.name, target, names)
                        for other in projects):
        return None
    return row, score


def decide_instance_mode(
    chosen_acc: CodexAccountInfo,
    bound_id: Optional[str],
    default_is_working: bool,
    has_running_isolated: bool,
    multi_account_parallel: bool,
    account_backend: str = "native",
) -> str:
    """
    决定目标账号的执行方式：
      - "default": 直接在默认 Codex 实例 (~/.codex) 执行；
      - "isolated": 启动/复用该账号专属的独立隔离多开 Codex 窗口（绝不打断默认实例工作！）；
      - "switch_default": 默认实例完全空闲时，直接切换默认账号（保留 ~/.codex 完整旧会话）。
    """
    if chosen_acc.account_id == bound_id:
        return "default"
    if account_backend == "native" and multi_account_parallel and (default_is_working or has_running_isolated):
        return "isolated"
    return "switch_default"


def route_for_history(preferred: str, *, same_account: bool, default_busy: bool,
                      default_history: bool, isolated_history: bool, capacity: bool,
                      default_reason: str = "", isolated_running: bool = False) -> tuple[str, str]:
    """Never treat a list of project roots as evidence that the instance has a conversation."""
    if same_account:
        if default_history:
            return "default", ""
        return "", "默认账号没有匹配主会话，不为同一账号另开窗口，请重新指定或改为新建"
    if preferred == "isolated" and isolated_history and capacity:
        return "isolated", ""
    if isolated_running and not isolated_history and default_history:
        return "", "目标账号的多开没有所需历史，请先关闭其空闲多开窗口再切入默认实例"
    if default_history and not default_busy:
        return "switch_default", ""
    if isolated_history:
        if capacity:
            return "isolated", ""
        return "", "所需多开实例已达上限，请等待或关闭空闲窗口"
    if default_history:
        detail = f"：{default_reason}" if default_reason else ""
        return "", f"等待默认实例空闲后再切号{detail}"
    return "", "可用实例没有唯一匹配的主会话，请检查项目、置顶及归档状态，或明确改为新建"


def read_input_text_via_uia(input_ctrl: Optional[auto.Control]) -> Optional[str]:
    if input_ctrl is None:
        return None
    supported = False
    try:
        vp = input_ctrl.GetValuePattern()
        if vp is not None:
            supported = True
            val = _clean_text(vp.Value)
            if val:
                return val
    except Exception:
        pass
    try:
        tp = input_ctrl.GetTextPattern()
        if tp is not None:
            doc_range = tp.DocumentRange
            if doc_range is not None:
                supported = True
                val = _clean_text(doc_range.GetText(-1))
                if val:
                    return val
    except Exception:
        pass
    return "" if supported else None


def read_input_text_via_clipboard(guard: Callable[[], bool]) -> str:
    sentinel = f"__CODEX_EMPTY_PROBE_{time.time_ns()}__"
    saved_clip: Optional[str] = None
    try:
        saved_clip = pyperclip.paste()
    except Exception:
        pass

    try:
        pyperclip.copy(sentinel)
        time.sleep(0.08)
        if not guard():
            raise RuntimeError("读取草稿前窗口或队列发生变化")
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.10)
        if not guard():
            raise RuntimeError("读取草稿时失去焦点")
        pyautogui.hotkey("ctrl", "c")
        time.sleep(0.15)

        copied = pyperclip.paste()
        if copied == sentinel:
            # 输入框为空时绝不按 Right / Tab / End，防止误触接受 Codex 的灰色联想提示词！
            return ""
        # 仅在确实选中了已有文字时按 Left 取消选区（绝不按 Right 避免触发行尾补全）
        if guard():
            pyautogui.press("left")
        time.sleep(0.05)
        return _clean_text(copied)
    finally:
        if saved_clip is not None:
            try:
                pyperclip.copy(saved_clip)
            except Exception:
                pass


def paste_text_into_focused_input(text: str, guard: Callable[[], bool]) -> None:
    saved_clip: Optional[str] = None
    try:
        saved_clip = pyperclip.paste()
    except Exception:
        pass

    try:
        pyperclip.copy(text)
        time.sleep(0.15)
        if not guard():
            raise RuntimeError("粘贴前焦点或队列发生变化，已取消")
        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.35)
    finally:
        if saved_clip is not None:
            try:
                pyperclip.copy(saved_clip)
            except Exception:
                pass


def save_inspect_debug_image(
    shot: Image.Image,
    state: CodexUIState,
    out_path: Path,
    projects: Optional[list[SidebarProject]] = None,
    highlight_project: str = "",
) -> None:
    wl, wt, _, _ = state.window_rect
    img = shot.convert("RGB").copy()
    draw = ImageDraw.Draw(img)

    if projects:
        for p in projects:
            if p.name == "__scrolled_partial__":
                continue
            pl, pt, pr, pb = p.rect
            is_target = bool(highlight_project and project_key(p.name) == project_key(highlight_project))
            color = (192, 132, 252) if is_target else (96, 165, 250)
            draw.rectangle([pl - wl - 4, pt - wt - 3, pr - wl + 4, pb - wt + 3], outline=color, width=3 if is_target else 1)

    if state.visual:
        cl, ct, cr, cb = state.visual.composer_rect
        draw.rectangle([cl - wl, ct - wt, cr - wl, cb - wt], outline=(0, 230, 100), width=3)
        if state.visual.upper_card_rect:
            ul, ut, ur, ub = state.visual.upper_card_rect
            draw.rectangle([ul - wl, ut - wt, ur - wl, ub - wt], outline=(255, 190, 0), width=3)

    pt = resolve_input_click_point(state, single_line_bias=False, allow_fallback=True)
    if pt is not None:
        ix, iy, _ = pt
        rx, ry = ix - wl, iy - wt
        draw.ellipse([rx - 8, ry - 8, rx + 8, ry + 8], outline=(0, 220, 255), width=3)
        draw.line([rx - 14, ry, rx + 14, ry], fill=(0, 220, 255), width=2)
        draw.line([rx, ry - 14, rx, ry + 14], fill=(0, 220, 255), width=2)

    btn = resolve_send_button_point(state, require_safe_from_stop=False)
    if btn:
        bx, by, _ = btn
        brx, bry = bx - wl, by - wt
        draw.ellipse([brx - 11, bry - 11, brx + 11, bry + 11], outline=(255, 60, 60), width=3)
        draw.line([brx - 16, bry, brx + 16, bry], fill=(255, 60, 60), width=2)
        draw.line([brx, bry - 16, brx, bry + 16], fill=(255, 60, 60), width=2)

    img.save(out_path)


class CodexAutomationRunner:
    """
    支持：
      - 本地零开销工作态检测（空闲且有余额才发送，工作中静默等待不打扰）
      - 两段话状态机（第一段话仅发一次，之后每次只发第二段话）
      - 余额耗尽时自动按最早 resetAt 低频深度休眠（如数小时扫一次）
      - 随时通过 request_refresh() 毫秒级唤醒休眠并拉取新注册账号
    """

    def __init__(
        self,
        log_cb: Optional[Callable[[str, str], None]] = None,
        status_cb: Optional[Callable[[dict[str, Any]], None]] = None,
        log_file: Optional[Path] = None,
    ) -> None:
        self._log_cb = log_cb
        self._status_cb = status_cb
        self._log_file = log_file

        self._cond = threading.Condition()
        self._stopped = False
        self._refresh_requested = False
        self._queue_changed = False
        self._queue_lock = threading.Lock()
        self._prompt_queue: list[QueueItem] = []
        self._receipt_revision = 0
        self._account_priority_order: list[str] = []
        self._hidden_ids: Optional[set[str]] = None
        self._selected_title = ""
        self._thread_id = ""
        self._selected_home: Optional[Path] = None
        self._header_readings = {}
        self._target_issue = ""
        self._dispatch_guard: Callable[[], bool] = lambda: False
        self._last_default_launch = float("-inf")
        self._reactivated_root = None

    def set_hidden_accounts(self, ids: set[str]) -> None:
        with self._queue_lock:
            self._hidden_ids = set(ids)
        self.request_refresh()

    def set_account_priority_order(self, order: list[str]) -> None:
        """线程安全地更新账号优先级顺序（索引 0 优先级最高，允许运行期拖拽实时生效）。"""
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in order or []:
            aid = str(raw or "").strip()
            if aid and aid not in seen:
                seen.add(aid)
                cleaned.append(aid)
        changed = False
        with self._queue_lock:
            if cleaned != self._account_priority_order:
                self._account_priority_order = cleaned
                changed = True
        if changed:
            with self._cond:
                self._queue_changed = True
                self._cond.notify_all()

    def get_account_priority_order(self) -> list[str]:
        with self._queue_lock:
            return list(self._account_priority_order)

    def set_prompt_queue(
        self,
        items: list[Any],
        default_project: str = "",
        default_thread: str = "",
        default_chat_mode: str = "continue",
        expected_revision: Optional[int] = None,
    ) -> bool:
        """线程安全地更新待发送队列（支持普通指令与空白延时项，允许运行期动态修改）。"""
        cleaned: list[QueueItem] = []
        for idx, raw in enumerate(items):
            def_nc = (default_chat_mode == "new_always") or (default_chat_mode == "new_once" and idx == 0)
            # 若旧版纯文本在 new_once 后的第 2+ 条，清空旧 thread 让其自动接续新会话
            def_th = "" if (default_chat_mode in ("new_once", "new_always") and isinstance(raw, str)) else default_thread
            qitem = normalize_queue_item(
                raw,
                default_project=default_project,
                default_thread=def_th,
                default_new_chat=def_nc,
            )
            if qitem is not None:
                cleaned.append(qitem)
        with self._queue_lock:
            if expected_revision is not None and expected_revision != self._receipt_revision:
                return False
            head_changed = self._prompt_queue != cleaned
            self._prompt_queue = cleaned
        if head_changed:
            with self._cond:
                self._queue_changed = True
                self._cond.notify_all()

        return True

    def queue_with_revision(self) -> tuple[int, list[dict[str, Any]]]:
        with self._queue_lock:
            return self._receipt_revision, [item.to_dict() for item in self._prompt_queue]

    def get_prompt_queue(self) -> list[dict[str, Any]]:
        return self.queue_with_revision()[1]

    def _snapshot_queue_items(self) -> list[QueueItem]:
        with self._queue_lock:
            return [replace(h) for h in self._prompt_queue]

    def _peek_head_item(self) -> Optional[QueueItem]:
        with self._queue_lock:
            return replace(self._prompt_queue[0]) if self._prompt_queue else None

    def _pop_item_matching(self, expected_item: QueueItem, preferred_index: int = 0,
                           continue_after_first: bool = False) -> tuple[Optional[QueueItem], list[dict[str, Any]]]:
        """Only a confirmed send may consume a repeat; the task keeps its FIFO slot."""
        with self._queue_lock:
            queue = self._prompt_queue
            i = preferred_index
            if not (0 <= i < len(queue) and queue[i] == expected_item):
                i = next((j for j, cur in enumerate(queue) if cur == expected_item), -1)
            sent = None
            if i >= 0 and not expected_item.is_wait:
                sent = queue[i]
                if sent.repeat_count == 1:
                    queue.pop(i)
                else:
                    queue[i] = replace(sent, repeat_count=max(0, sent.repeat_count - 1),
                                       new_chat=sent.new_chat and not continue_after_first)
                if sent.repeat_count or continue_after_first:
                    self._receipt_revision += 1
            return sent, [item.to_dict() for item in queue]

    def _pop_head_if_wait(self, expected_delay_sec: int) -> tuple[Optional[QueueItem], list[dict[str, Any]], bool]:
        """仅当当前队首仍是同一空白延时项时弹出，防止运行期改队列误删普通指令。"""
        with self._queue_lock:
            if not self._prompt_queue:
                return None, [], False
            h = self._prompt_queue[0]
            if not h.is_wait or int(h.delay_sec) != int(expected_delay_sec):
                return None, [item.to_dict() for item in self._prompt_queue], False
            popped = self._prompt_queue.pop(0)
            self._receipt_revision += 1
            return popped, [item.to_dict() for item in self._prompt_queue], True

    def stop(self) -> None:
        """毫秒级停止后台任务。"""
        with self._cond:
            self._stopped = True
            self._cond.notify_all()

    def request_refresh(self) -> None:
        """毫秒级唤醒深度休眠并触发全量刷新 RelayShift 账号（例如刚注册完新号）。"""
        with self._cond:
            self._refresh_requested = True
            self._cond.notify_all()

    def _is_stopped(self) -> bool:
        with self._cond:
            return self._stopped

    def _consume_refresh_flag(self) -> bool:
        with self._cond:
            flag = self._refresh_requested
            self._refresh_requested = False
            return flag

    def log(self, msg: str, level: str = "INFO") -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = redact_secrets(f"[{ts}] {msg}")
        if self._log_file is not None:
            try:
                self._log_file.parent.mkdir(parents=True, exist_ok=True)
                with self._log_file.open("a", encoding="utf-8") as f:
                    f.write(f"[{level}] {line}\n")
            except Exception:
                pass
        if self._log_cb is not None:
            self._log_cb(level, line)
        else:
            print(line, flush=True)

    def emit_status(self, **kwargs: Any) -> None:
        if self._status_cb is not None:
            self._status_cb(kwargs)

    def _sleep(self, seconds: float, break_on_refresh: bool = False, break_on_queue_change: bool = False) -> bool:
        """
        零轮询阻塞休眠（~0% CPU）。
        返回 True 表示被手动刷新或队列变更提前唤醒；False 表示正常睡满；停止时抛 TaskStoppedError。
        """
        if seconds <= 0:
            if self._is_stopped():
                raise TaskStoppedError()
            return False

        deadline = time.monotonic() + seconds
        with self._cond:
            while True:
                if self._stopped:
                    raise TaskStoppedError()
                if break_on_refresh and self._refresh_requested:
                    self._refresh_requested = False
                    return True
                if break_on_queue_change and self._queue_changed:
                    self._queue_changed = False
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self._cond.wait(timeout=rem)

    def _wait_until(
        self,
        target: datetime,
        keeper: KeepAwake,
        phase: str,
        detail: str = "",
        break_on_refresh: bool = True,
        break_on_queue_change: bool = False,
    ) -> bool:
        """
        超低 CPU 深度休眠直到 target 时刻（每次最长睡 60 秒以维持防休眠），
        返回 True 表示被用户点击「刷新」或修改队首提前唤醒。
        """
        self.emit_status(phase=phase, next_target=target, detail=detail, locked=is_workstation_locked())
        while True:
            if self._is_stopped():
                raise TaskStoppedError()
            if break_on_refresh and self._consume_refresh_flag():
                self.emit_status(phase="收到手动刷新请求，正在检测账号...", next_target=None)
                return True
            if break_on_queue_change:
                with self._cond:
                    if self._queue_changed:
                        self._queue_changed = False
                        self.emit_status(phase="队列已更新，重新评估执行条件...", next_target=None)
                        return True

            remaining = (target - datetime.now()).total_seconds()
            if remaining <= 0:
                self.emit_status(phase=phase, next_target=None, detail=detail)
                return False

            keeper.ping()
            locked = is_workstation_locked()
            self.emit_status(phase=phase, next_target=target, detail=detail, locked=locked)

            chunk = min(60.0, max(0.5, remaining))
            if self._sleep(chunk, break_on_refresh=break_on_refresh, break_on_queue_change=break_on_queue_change):
                self.emit_status(phase="已唤醒，正在重新检测...", next_target=None)
                return True

    def _wait_queue_delay(self, delay_sec: int, keeper: KeepAwake) -> str:
        """
        超低 CPU 阻塞等待队列中的空白延时项。
        返回:
          - "done": 正常等待满时长
          - "changed": 队首延时项在等待期间被动态修改/移除
        """
        sec = max(1, int(delay_sec))
        label = format_delay_brief(sec)
        target = datetime.now() + timedelta(seconds=sec)
        phase = f"队列延时等待（{label}）"
        detail = "空白延时等待"
        self.emit_status(phase=phase, next_target=target, detail=detail, locked=is_workstation_locked())
        deadline = time.monotonic() + sec

        while True:
            with self._cond:
                if self._stopped:
                    raise TaskStoppedError()
                if self._queue_changed:
                    self._queue_changed = False
                    self.emit_status(phase="队列已更新", next_target=None)
                    return "changed"
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self.emit_status(phase=phase, next_target=None, detail=detail)
                    return "done"

            keeper.ping()
            self.emit_status(phase=phase, next_target=target, detail=detail, locked=is_workstation_locked())
            chunk = min(60.0, max(0.2, rem))
            with self._cond:
                if self._stopped:
                    raise TaskStoppedError()
                if self._queue_changed:
                    self._queue_changed = False
                    self.emit_status(phase="队列已更新", next_target=None)
                    return "changed"
                self._cond.wait(timeout=chunk)

    def _wait_for_unlock(self, max_wait_sec: int, keeper: KeepAwake, step_label: str) -> bool:
        if not is_workstation_locked():
            return True
        self.log(f"[{step_label}] 桌面处于锁屏状态，最多等待 {max_wait_sec}s 待解锁...", "WARN")
        self.emit_status(phase="等待桌面解锁", locked=True, next_target=None)
        deadline = time.monotonic() + max_wait_sec
        while is_workstation_locked() and time.monotonic() < deadline:
            keeper.ping()
            self._sleep(min(10.0, max(1.0, deadline - time.monotonic())))
        if is_workstation_locked():
            self.log(f"[{step_label}] 桌面仍处于锁屏状态，跳过本次桌面操作。", "ERROR")
            return False
        self.emit_status(locked=False)
        return True

    def _launch_codex_app(self, explicit_exe: str, cached_exe: str, mgr: CodexMultiInstanceManager) -> bool:
        targets = discover_codex_launch_targets(explicit_exe=explicit_exe, cached_exe=cached_exe)
        if not targets:
            self.log("未自动找到 Codex 启动路径，可在界面手动指定。", "WARN")
            return False
        # Discovery can take seconds. Recheck after it, under the same lock as manual launches.
        with FileLock(mgr.instances_root / ".launch.lock", timeout=60):
            check = get_codex_work_status(codex_dir=mgr.default_codex_home, scope="any")
            if self._is_stopped() or mgr.find_running_instance_pids(mgr.get_default_instance()):
                return False
            if check.is_working:
                raise RuntimeError(f"默认实例：{check.describe()}，未找到唯一窗口，不重复启动。")
            launched = self._start_default_target(targets)
            if launched:
                self._last_default_launch = time.monotonic()
            return launched

    def _start_default_target(self, targets: list[tuple[str, str]]) -> bool:
        for kind, target in targets:
            try:
                if kind == "exe":
                    self.log(f"正在自动打开 Codex: {target}", "INFO")
                    subprocess.Popen([target], close_fds=True)
                    return True
                if kind == "shortcut":
                    self.log(f"正在通过快捷方式打开 Codex: {target}", "INFO")
                    os.startfile(target)  # type: ignore[attr-defined]
                    return True
                if kind == "appid":
                    self.log(f"正在唤起 Codex (AppsFolder): {target}", "INFO")
                    subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{target}"], close_fds=True)
                    return True
            except Exception as exc:
                self.log(f"启动 {target} 失败 ({exc})，尝试下一个候选...", "WARN")
        return False

    def switch_default_account(self, account_mgr, multi_mgr, account_id: str, backend: str, relay_dir: str) -> bool:
        """Manual switches share the dispatch lock with the queue, including other runner copies."""
        with FileLock(Path.home() / ".codex_auto_runner" / "dispatch.lock", timeout=0), _physical_desktop(), auto.UIAutomationInitializerInThread():
            if backend not in ("native", "cockpit") or not account_id:
                raise RuntimeError("账号来源不明确，请刷新")
            relay = RelayShiftClient(relay_dir) if backend == "cockpit" else None

            def bound():
                return relay.get_codex_status().get("boundAccountId") if relay else account_mgr.get_bound_account_id()

            previous = bound()
            if previous == account_id:
                return False
            handle = multi_mgr.get_default_instance()
            before = multi_mgr.find_running_instance_pids(handle)
            if before and not previous:
                raise RuntimeError("无法验证正在运行的默认账号，已取消切换")
            work = get_codex_work_status(codex_dir=handle.codex_home, scope="any")
            if work.is_working or work.uncertain:
                raise RuntimeError("默认实例有活跃任务或工作态未知，请等待结束")
            restart = True
            if relay:
                if multi_mgr.find_running_instance_pids(multi_mgr.get_isolated_instance(account_id)):
                    raise RuntimeError("该账号已有独立实例，请先关闭其空闲窗口")
                if bound() != previous:
                    raise RuntimeError("默认账号绑定已变化，请重新选择")
                work = get_codex_work_status(codex_dir=handle.codex_home, scope="any")
                if work.is_working or work.uncertain:
                    raise RuntimeError("切号前检测到工作态变化")
                result = relay.switch_codex_account(account_id, launch=False)
                self._sleep(3)
                after = multi_mgr.find_running_instance_pids(handle)
                restart = result.get("need_manual_restart_codex") or not after or bool(before & after)
            elif not multi_mgr.bind_default_for_switch(account_mgr, account_id, previous):
                return False
            if bound() != account_id:
                raise RuntimeError("未能确认目标账号，未重启窗口")
            if restart:
                self._restart_codex_desktop("", "", multi_mgr=multi_mgr)
            self._ensure_codex_open("", "", "", instance_handle=handle, multi_mgr=multi_mgr, account_mgr=account_mgr)
            if bound() != account_id:
                raise RuntimeError("重启后账号绑定不一致，请检查默认窗口")
            return True

    def _restart_codex_desktop(
        self,
        explicit_exe: str,
        cached_exe: str,
        multi_mgr: Optional[CodexMultiInstanceManager] = None,
    ) -> None:
        """
        关闭默认 Codex 进程（绝不误杀其他账号的独立多开实例！），并以明确 `!App` / `chatgpt-desktop.exe`
        入口重新启动，确保彻底规避 Store 双入口 (App+Skydive) 启动失败问题。
        """
        mgr = multi_mgr or CodexMultiInstanceManager()
        handle = mgr.get_default_instance()
        mgr.close_instance(handle)
        if mgr.find_running_instance_pids(handle):
            raise RuntimeError("默认实例仍在运行，无法安全重启")
        self._launch_codex_app(explicit_exe, cached_exe, mgr)

    @staticmethod
    def _nav_label(text):
        label = re.sub(r"\s+", "", text or "").casefold()
        label = re.sub(r"^(?:切换模式[,，]当前模式[:：]|switchmode[,，]currentmode[:：])", "", label)
        label = re.sub(r"^(?:切换到|切换至|switchto|[○●◎✓])(?=codex$)", "", label)
        return re.sub(r"^(chatgpt|codex)[v∨⌄▾▼﹀]$", r"\1", label)

    def _navigation_items(self, win, wr, *, menu=False):
        """Only product controls in the top left, never a message mentioning Codex."""
        left, top, right, bottom = wr
        width = min(420, int((right-left)*0.40))
        height = min(460 if menu else 156, int((bottom-top)*0.55))
        labels = {"codex", "chatgpt", "显示侧边栏", "展开侧边栏", "打开侧边栏", "showsidebar", "opensidebar", "expandsidebar"}
        items = []
        deadline = time.monotonic() + 1.2
        try:
            for idx, (ctrl, _) in enumerate(auto.WalkControl(win, maxDepth=40, includeTop=False)):
                if idx >= 450 or time.monotonic() >= deadline or self._is_stopped():
                    break
                kind = ctrl.ControlTypeName
                if kind not in ("ButtonControl", "TabItemControl", "MenuItemControl", "ListItemControl", "TextControl"):
                    continue
                label = self._nav_label(ctrl.Name)
                if label not in labels or ctrl.IsOffscreen:
                    continue
                if kind == "TabItemControl" and label == "codex":
                    try:
                        if ctrl.GetSelectionItemPattern().IsSelected is True:
                            kind = "SelectedTab"
                    except Exception:
                        pass
                x1, y1, x2, y2 = get_rect_tuple(ctrl)
                if (left <= x1 < x2 <= left+width and top <= y1 < y2 <= top+height
                        and 7 <= y2-y1 <= 90 and x1-left < 145):
                    items.append((label, kind, (x1+x2)//2, (y1+y2)//2))
                    if not menu and kind == "ButtonControl" and label in ("codex", "chatgpt"):
                        break
        except Exception:
            pass
        if (not menu and items) or (menu and any(i[0] == "codex" for i in items)):
            return items
        if not self._foreground(win) or self._is_stopped() or _window_rect(win) != wr:
            return []
        try:
            shot = ImageGrab.grab(bbox=(left, top, left+width, top+height), all_screens=True)
            for ln in run_windows_ocr(shot):
                label = self._nav_label(ln.clean_text)
                if label in ("chatgpt", "codex") and ln.x1 < 125 and ln.cy >= 30:
                    items.append((label, "ocr", left+ln.cx, top+ln.cy))
        except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError):
            pass
        return items

    def _restore_project_navigation(self, win) -> bool:
        wr = _window_rect(win)
        if wr[2]-wr[0] < 400 or wr[3]-wr[1] < 300 or not self._foreground(win):
            return False

        def click(item):
            if self._is_stopped():
                raise TaskStoppedError()
            if not self._foreground(win) or _window_rect(win) != wr:
                raise InstanceWindowError("恢复导航时窗口焦点或位置变化，已取消点击")
            pyautogui.click(item[2], item[3])
            self._sleep(0.45)

        items = self._navigation_items(win, wr)
        show = next((i for i in items if i[0] not in ("codex", "chatgpt") and i[1] == "ButtonControl"), None)
        if show:
            click(show)
            self.log("已展开目标窗口的侧栏，重新检查工作区。", "INFO")
            items = self._navigation_items(win, wr)
        if any(i[1] == "SelectedTab" for i in items):
            return bool(show)
        chat = next((i for i in items if i[0] == "chatgpt" and i[1] != "MenuItemControl"), None)
        tab = next((i for i in items if i[0] == "codex" and i[1] == "TabItemControl"), None)
        if not chat and not tab:
            return bool(show)
        if tab:
            # Do not toggle an already open Codex selector.
            if not chat and any(i[0] == "codex" and i[1] == "ButtonControl" for i in items):
                return bool(show)
            click(tab)
        else:
            self.log("检测到左上角为 ChatGPT，正在切换至 Codex 工作区。", "INFO")
            # A menu already left open by the previous attempt should not be toggled shut.
            opened = any(i[0] == "codex" and i[1] == "MenuItemControl" for i in items)
            if not opened:
                click(chat)
            for _ in range(3):
                menu = self._navigation_items(win, wr, menu=True)
                choices = [i for i in menu if i[0] == "codex" and i[3] > chat[3]+12
                           and (i[1] == "MenuItemControl" or not any(
                               j[0] == "codex" and abs(j[3]-i[3]) < 12 for j in items))]
                if choices and max(i[3] for i in choices)-min(i[3] for i in choices) < 14:
                    click(choices[0])
                    break
                self._sleep(0.3)
            else:
                raise InstanceWindowError("已展开 ChatGPT 菜单，但没有唯一可见的 Codex 选项")
        for _ in range(3):
            fresh = self._navigation_items(win, wr)
            if (any(i[0] == "codex" for i in fresh) and
                    not any(i[0] == "chatgpt" and i[1] != "TabItemControl" for i in fresh)):
                self.log("已确认 Codex 工作区，重新读取项目列表。", "INFO")
                return True
            self._sleep(0.4)
        raise InstanceWindowError("切换工作区后未确认 Codex 标识，禁止在 ChatGPT 页面发送")

    def _recover_background_window(self, mgr, handle, allowed: set[int]) -> bool:
        if desktop_windows(allowed):
            return False
        hidden = desktop_windows(allowed, hidden=True)
        if len(hidden) == 1:
            hwnd, owner = next(iter(hidden.items()))
            if owner in mgr.find_running_instance_pids(handle) and desktop_windows(allowed, hidden=True) == hidden:
                ctypes.windll.user32.ShowWindowAsync(hwnd, SW_RESTORE)
                self.log("正在恢复该实例已有的隐藏窗口。", "INFO")
                return True
        if hidden or not handle.is_default or time.monotonic() - self._last_default_launch < 60:
            return False
        # Only request activation of the identical registered App profile, never a different alias.
        root = mgr.background_store_root(allowed)
        if not root or root == self._reactivated_root:
            return False
        targets = [t for t in discover_codex_launch_targets() if t[0] == "appid"]
        if not targets:
            return False
        with FileLock(mgr.instances_root / ".launch.lock", timeout=60):
            current = mgr.find_running_instance_pids(handle)
            if (self._is_stopped() or root not in current or mgr.background_store_root(current) != root
                    or get_codex_work_status(codex_dir=handle.codex_home, scope="any").is_working
                    or desktop_windows(current) or desktop_windows(current, hidden=True)):
                return False
            self._reactivated_root = root
            if self._start_default_target(targets[:1]):
                self._last_default_launch = time.monotonic()
                return True
        return False

    def _sidebar_page(self, win, wr, shot, names, titles, *, project="", title="", pinned=False):
        """Prefer the bound window's visible controls. OCR may fill missing rows only."""
        width = detect_sidebar_right_x(shot) or int(shot.width * 0.22)
        controls = self._sidebar_controls(win, wr, width, names, titles)
        options = dict(known_project_names=names, known_thread_titles=titles,
                       sidebar_only=True, pinned_only=pinned)
        if controls:
            info = {}
            _, rows = parse_codex_sidebar_and_header(
                shot, wr[0], wr[1], **options, accessible_lines=controls, diagnostics=info)
            key = "__pinned__" if pinned else project_key(project)
            exact = [p for p in rows if project_key(p.name) == key]
            complete = any(not title or any(project_key(t.title) == project_key(title)
                                             for t in p.threads) for p in exact)
            if (info.get("chatgpt") or len(exact) > 1 or complete
                    or (not project and (rows or info.get("recent_y")))
                    or (info.get("recent_y") and not rows)):
                info["source"] = "UIA"
                return rows, info, controls
        info = {}
        _, rows = parse_codex_sidebar_and_header(
            shot, wr[0], wr[1], **options, control_hints=controls, diagnostics=info)
        info["source"] = "UIA + OCR" if controls else "OCR"
        return rows, info, controls

    def _sidebar_ready(self, win, home) -> bool:
        wr = _window_rect(win)
        _, shot = locate_composer_visually(wr)
        if shot is None or not self._foreground(win):
            return False
        local = load_codex_local_projects(home)
        names = [p.name for p in local]
        if not names:
            return False
        projects, info, _ = self._sidebar_page(
            win, wr, shot, names, [t.title for p in local for t in p.threads])
        if info.get("chatgpt"):
            return False
        keys = {project_key(name) for name in names}
        ready = any(project_key(p.name) in keys for p in projects)
        # A readable Codex frame authorizes navigation, never sending.
        ready = ready or bool(info.get("divider") and (info.get("recent_y") or header_box(shot)))
        return ready and self._foreground(win) and _window_rect(win) == wr

    def _ensure_codex_open(
        self,
        window_keyword: str,
        explicit_exe: str,
        cached_exe: str,
        wait_timeout: int = 45,
        instance_handle: Optional[CodexInstanceHandle] = None,
        multi_mgr: Optional[CodexMultiInstanceManager] = None,
        account_mgr: Optional[NativeAccountManager] = None,
    ) -> tuple[auto.Control, str, str]:
        mgr = multi_mgr or CodexMultiInstanceManager()
        handle = instance_handle or mgr.get_default_instance()
        if not handle.is_default:
            if account_mgr is None:
                raise RuntimeError("隔离窗口缺少账号绑定")
            try:
                mgr.launch_instance(handle, account_mgr=account_mgr, explicit_exe=explicit_exe,
                                    cached_exe=cached_exe, wait_timeout=min(25, wait_timeout),
                                    log_cb=lambda level, msg: self.log(msg, level))
            except (OSError, RuntimeError) as exc:
                raise InstanceWindowError(f"隔离实例未就绪：{exc}") from exc
        # Once a PID exists, a transient focus/UIA failure is NOT a cold start.
        launch_allowed = handle.is_default and time.monotonic() - self._last_default_launch >= 60
        empty_scans = 0
        absent_window = 0
        render_scans = 0
        reason = "未发现目标进程"
        deadline = time.monotonic() + wait_timeout
        checked_hwnd = None
        while time.monotonic() < deadline:
            if self._is_stopped():
                raise TaskStoppedError()
            allowed = mgr.find_running_instance_pids(handle, for_window=True)
            if allowed:
                launch_allowed = False
                empty_scans = 0
            else:
                empty_scans += 1
                absent_window = 0
                reason = "未发现目标进程"
            try:
                if allowed:
                    reason = "进程已存在，但没有可绑定的主窗口"
                    absent_window += 1
                    win, proc, exe = find_codex_window(keyword=window_keyword, allowed_pids=allowed)
                    absent_window = 0
                    reason = "已找到窗口，但未能切换到前台"
                    if focus_window(win):
                        reason = "窗口已在前台，输入区和项目侧栏尚未就绪"
                        # ChatGPT has a composer too. Check the product before accepting that signal.
                        if checked_hwnd != win.NativeWindowHandle or render_scans in (1, 4, 9):
                            checked_hwnd = win.NativeWindowHandle
                            if self._restore_project_navigation(win):
                                self._sleep(0.6)
                                render_scans = 0
                                continue
                        render_scans += 1
                        try:
                            state = scan_codex_ui(win, retry_for_electron=False, with_visual=True)
                        except (TaskStoppedError, InstanceWindowError):
                            raise
                        except Exception as exc:
                            # A stale accessibility node must not starve the independent frame check.
                            reason = f"输入区扫描失败（{type(exc).__name__}）"
                        else:
                            if (state.conversation_locked is True or state.input_control is not None
                                    or state.visual or state.ocr_input_point):
                                return win, proc, exe or cached_exe
                        if render_scans >= 2 and self._sidebar_ready(win, handle.codex_home):
                            return win, proc, exe or cached_exe
                        left, top, right, bottom = _window_rect(win)
                        dpi = ctypes.windll.user32.GetDpiForWindow(win.NativeWindowHandle) if isinstance(win.NativeWindowHandle, int) else 0
                        reason += f"（画面 {right-left}×{bottom-top}，DPI {dpi}，已检查 {render_scans} 次）"
            except (TaskStoppedError, InstanceWindowError):
                raise
            except Exception as exc:
                reason += f"（{type(exc).__name__}）"
            if absent_window in (3, 9) and not window_keyword and not self._is_stopped():
                self._recover_background_window(mgr, handle, allowed)
            if launch_allowed and empty_scans >= 2:
                launch_allowed = False
                try:
                    self._launch_codex_app(explicit_exe, cached_exe, mgr)
                except (RuntimeError, OSError) as exc:
                    raise InstanceWindowError(str(exc)) from exc
            self._sleep(1.5)
        raise InstanceWindowError(f"指定 Codex 窗口未就绪：{reason}。未强制关闭或重复启动")

    def _sidebar_controls(self, win, wr, width, names, titles):
        """Collect visible folder and thread buttons, including nested Electron lists."""
        sections = {"置顶", "项目", "最近", "pinned", "project", "projects", "recent", "recents"}
        known = {project_key(n) for n in [*names, *titles]}
        valid = known | sections
        left, top, _, bottom = wr
        rows = {}
        # Real desktop builds place folders at depth 27 and titles at 32.
        for ctrl, (x1, y1, x2, y2) in _region_controls(win, (left, top, left+width, bottom)):
            if self._is_stopped():
                break
            try:
                kind = ctrl.ControlTypeName
                if kind not in ("ButtonControl", "TextControl", "ListItemControl",
                                "TreeItemControl", "HyperlinkControl") or not 8 <= y2-y1 <= 100:
                    continue
                raw = (ctrl.Name or "").strip()
                key = project_key(raw)
                if self._nav_label(raw) == "chatgpt" and y2-top <= 156 and x1-left < 125:
                    raw, key = "ChatGPT", "chatgpt"
                elif not key or key not in valid:
                    continue
                if not any(k == key and abs(cy-(y1+y2)//2) <= 10 for k, cy in rows):
                    item = False
                    if key in sections and key in known:
                        parent = ctrl
                        for _ in range(7):
                            if not parent or parent == win:
                                break
                            if parent.ControlTypeName in ("ListItemControl", "TreeItemControl"):
                                item = True
                                break
                            parent = parent.GetParentControl()
                    rows[key, (y1+y2)//2] = OcrLine(x1-left, y1-top, x2-left, y2-top, raw, raw,
                                                    from_control=True, list_item=item)
            except Exception:
                continue
        return sorted(rows.values(), key=lambda ln: ln.cy)

    def _locate_project_in_sidebar(
        self,
        win: auto.Control,
        target_project: str,
        max_scroll_pages: int = 72,
        codex_home: Optional[Path] = None,
        pinned_title: str = "",
        wanted_title: str = "",
        continuation_title: str = "",
    ) -> tuple[Optional[SidebarProject], Optional[LocalCodexProject], str, list[SidebarProject]]:
        """
        在 Codex 左侧边栏定位目标项目，按可见行和实际滚动情况双向查找。
        返回 (matched_proj, target_local, header_title, visible_projects)。
        """
        proj_kw = target_project.strip()
        local_projects = load_codex_local_projects(codex_home)
        known_names = [lp.name for lp in local_projects]

        matches = [lp for lp in local_projects if project_key(lp.name) == project_key(proj_kw)]
        if len(matches) != 1:
            return None, None, "", []
        target_local = matches[0]

        if not focus_window(win):
            return None, target_local, "", []
        wr = _window_rect(win)
        titles = [t.title for p in local_projects for t in p.threads]
        known_keys = {project_key(n) for n in known_names}
        desired = pinned_title or wanted_title
        folder = "__pinned__" if pinned_title else project_key(proj_kw)

        def target_rows(rows, title):
            return [row for row in rows if project_key(row.name) == folder and
                    (not title or any(matches_unique_title(t.title, title, titles) for t in row.threads))]

        projects = []
        restored = False
        anchor_seen = False
        empty_scans = 0
        scans = 0
        recent_frames = ambiguous_frames = control_frames = 0
        # Windows wheel delta is 120 per detent. Keep adjacent pages overlapping.
        step = 120 if wr[3] - wr[1] < 900 else 240
        x = wr[0] + min(150, int((wr[2] - wr[0]) * 0.10))
        y = wr[1] + int((wr[3] - wr[1]) * 0.66)
        for direction in (1, -1):
            previous = None
            unchanged = 0
            for page in range(max_scroll_pages + 1):
                if self._is_stopped():
                    raise TaskStoppedError()
                if not self._foreground(win) or _window_rect(win) != wr:
                    return None, target_local, "", []
                _, shot = locate_composer_visually(wr)
                if shot is None:
                    return None, target_local, "", []
                scans += 1
                projects, info, controls = self._sidebar_page(
                    win, wr, shot, known_names, titles, project=proj_kw,
                    title=desired or continuation_title, pinned=bool(pinned_title))
                if info.get("chatgpt"):
                    if not restored and self._restore_project_navigation(win):
                        restored = True
                        self._sleep(0.6)
                        continue
                    raise InstanceWindowError("左上角仍为 ChatGPT，尚未进入 Codex 项目侧栏")
                has_known = info.get("known") or any(project_key(p.name) in known_keys for p in projects)
                control_frames += int(bool(controls))
                recent_frames += int(bool(info.get("recent_y")))
                ambiguous_frames += int(len(target_rows(projects, desired)) > 1)
                if not self._foreground(win) or _window_rect(win) != wr or self._is_stopped():
                    return None, target_local, "", []
                if continuation_title and not pinned_title and info.get("divider"):
                    match = _similar_project_row(projects, proj_kw, known_names, continuation_title,
                                                 titles, controls, wr[1])
                    if match:
                        row, score = match
                        self.log(f"项目名相似度 {score:.0%}，无近似项目且会话行唯一匹配，继续核验顶部标题。", "INFO")
                        return row, target_local, "", projects
                if has_known or info.get("section") or info.get("recent_y"):
                    anchor_seen = True
                    empty_scans = 0
                else:
                    empty_scans += 1
                    if not restored and not anchor_seen:
                        restored = self._restore_project_navigation(win)
                        if restored:
                            self._sleep(0.8)
                            continue
                    if empty_scans >= 2 and not info.get("divider"):
                        self.log(f"侧栏识别失败：{info.get('lines', 0)} 行，未见已知项目、分隔线或项目区。"
                                 "请检查 Dot、侧栏折叠或窗口遮挡，停止盲翻。", "WARN")
                        return None, target_local, "", []
                    if empty_scans >= 5 and not anchor_seen:
                        self.log("已发现分隔线，但连续 5 帧未识别到任何项目或项目区，停止盲翻。", "WARN")
                        return None, target_local, "", []
                    if not info.get("divider"):
                        self._sleep(0.5)
                        continue
                hits = target_rows(projects, pinned_title)
                if len(hits) == 1:
                    p = hits[0]
                    if wanted_title and any(matches_unique_title(t.title, wanted_title, titles) for t in p.threads):
                        return p, target_local, "", projects
                    if wanted_title and any(project_key(row.name) in known_keys and row.center[1] > p.center[1]
                                            for row in projects):
                        # The following folder is already visible. Scrolling cannot
                        # reveal a missing row between two visible folders.
                        return None, target_local, "", projects
                    # Reveal the rows below a project clipped by the bottom edge.
                    if not wanted_title and (pinned_title or p.threads or p.center[1] < wr[1] + (wr[3]-wr[1])*0.72 or direction < 0 and unchanged):
                        return p, target_local, "", projects
                    if direction > 0:
                        break
                if pinned_title and info.get("full_pinned"):
                    return None, target_local, "", projects
                if direction > 0 and info.get("pinned_visible"):
                    break  # Already at the pinned section; never scroll above it.
                # A blank OCR result is not proof that scrolling has reached the edge.
                strip = shot.crop((0, int(shot.height * 0.25), info.get("width", int(shot.width*0.18)), int(shot.height * 0.88)))
                signature = np.asarray(strip.convert("L").resize((70, 120)), dtype=np.int16)
                unchanged = unchanged + 1 if previous is not None and np.abs(signature-previous).mean() < 0.7 else 0
                if unchanged >= 2 or page == max_scroll_pages:
                    if pinned_title and direction > 0 and not info.get("pinned_visible"):
                        return None, target_local, "", projects
                    break
                previous = signature
                if not self._foreground(win) or _window_rect(win) != wr or self._is_stopped():
                    return None, target_local, "", []
                wheel_y = y
                if info.get("recent_y"):
                    wheel_y = min(y, wr[1] + max(int(shot.height * 0.22), int(info["recent_y"] * 0.8)))
                wheel_x = min(x, wr[0] + int(info.get("width", shot.width * 0.22) * 0.72))
                pyautogui.moveTo(wheel_x, wheel_y)
                small_step = wanted_title or info.get("light") or info.get("recent_y")
                pyautogui.scroll(direction * (120 if small_step else step))
                self._sleep(0.4)
        if not anchor_seen:
            self.log(f"侧栏扫描 {scans} 帧，未识别到任何已知项目或项目区，请检查 Dot、侧栏及窗口遮挡。", "WARN")
        else:
            self.log(f"已识别侧栏，扫描 {scans} 帧仍未找到目标行（侧栏宽 {info.get('width', 0)}，"
                     f"最近区 {recent_frames} 帧，目标重复 {ambiguous_frames} 帧，可用控件 {control_frames} 帧），"
                     "请检查折叠、置顶或会话是否仍存在。", "WARN")
        return None, target_local, "", projects

    @staticmethod
    def _new_chat_bound(win, wr, shot, project):
        left, top, right, bottom = wr
        width, height = right-left, bottom-top
        region = (left + int(width*.24), top + int(height*.34),
                  left + int(width*.94), top + int(height*.88))
        headings = set()
        for ctrl, _ in _region_controls(win, region):
            try:
                if ctrl.ControlTypeName not in ("TextControl", "GroupControl"):
                    continue
                label = (ctrl.Name or "").strip()
                hit = re.fullmatch(r"(?:我们应该在\s*(.+?)\s*中做些什么|what should we (?:do|work on) in (.+?))[?？]?",
                                   label, re.I)
                # A sentence in the chat transcript is not a page heading.
                if hit and ctrl.GetPropertyValue(auto.PropertyId.AriaRoleProperty) == "heading":
                    headings.add(project_key(hit[1] or hit[2]))
            except Exception:
                continue
        if headings:
            return headings == {project_key(project)}
        return verify_new_chat_project_via_ocr(shot, project)[0]

    @staticmethod
    def _project_compose_control(win, wr, project, width):
        left, top, _, bottom = wr
        y = project.center[1]
        radius = max(40, project.rect[3] - project.rect[1])
        region = (left, max(top, y-radius), left+width, min(bottom, y+radius))
        hits = []
        for ctrl, (l, t, r, b) in _region_controls(win, region):
            if not t <= y < b or l < left + width*.5:
                continue
            try:
                if ctrl.ControlTypeName != "ButtonControl":
                    continue
                label = (ctrl.Name or "").strip()
                match = re.fullmatch(r"(?:在\s*(.+?)\s*中(?:开始新聊天|新建聊天)|(?:start )?new chat in (.+))",
                                     label, re.I)
                if not match:
                    continue
                name = match[1] or match[2]
                enabled = ctrl.IsEnabled
            except Exception:
                continue
            if not enabled or project_key(name) != project_key(project.name) or hits:
                raise InstanceWindowError("项目行的新聊天控件不可用或归属不唯一")
            hits.append(((l+r)//2, (t+b)//2))
        return hits[0] if hits else None

    def _create_new_chat_in_project(
        self,
        win: auto.Control,
        target_project: str,
        max_scroll_pages: int = 72,
        codex_home: Optional[Path] = None,
    ) -> bool:
        """
        在指定项目中创建完全新的空白对话：
        1. 若当前已经处于目标项目的全新空白对话页（「我们应该在 <项目名> 中做些什么」），直接复用。
        2. 优先使用项目行中带项目名的按钮，无控件时才通过悬停差分定位。
        3. 不允许回退到未绑定项目的通用新聊天按钮。
        """
        proj_kw = target_project.strip()
        self._selected_title = ""
        self._thread_id = ""
        local = load_codex_local_projects(codex_home)
        if not proj_kw or sum(project_key(p.name) == project_key(proj_kw) for p in local) != 1 or not focus_window(win):
            return False
        wr = _window_rect(win)
        w, h = wr[2] - wr[0], wr[3] - wr[1]

        _, shot0 = locate_composer_visually(wr)
        if shot0 is not None and self._new_chat_bound(win, wr, shot0, proj_kw):
            self.log(f"当前已处于目标项目 {proj_kw!r} 的全新空白对话界面，直接准备输入。", "SUCCESS")
            return True

        # 指定了目标项目 -> 定位项目行，悬停并用前后像素差分精确定位该行右侧的「📝 新建项目聊天」按钮！
        matched_proj, _, _, visible_projs = self._locate_project_in_sidebar(
            win=win,
            target_project=proj_kw,
            max_scroll_pages=max_scroll_pages, codex_home=codex_home,
        )

        def hover_diff_click_compose(proj: SidebarProject) -> tuple[int, int]:
            # 先将鼠标移到主内容区中立空白处，获取未悬停基准图
            neutral_x = wr[0] + int(w * 0.55)
            neutral_y = wr[1] + int(h * 0.25)
            pyautogui.moveTo(neutral_x, neutral_y)
            self._sleep(0.25)
            before_shot = ImageGrab.grab(bbox=wr, all_screens=True)
            before_arr = np.array(before_shot.convert("RGB"))
            sidebar_right_x = detect_sidebar_right_x(before_shot)

            # 悬停到目标项目行，触发右侧「...」与「📝 新建对话」图标显现
            pyautogui.moveTo(proj.center[0], proj.center[1])
            self._sleep(0.45)
            after_shot = ImageGrab.grab(bbox=wr, all_screens=True)
            after_arr = np.array(after_shot.convert("RGB"))
            button = self._project_compose_control(win, wr, proj, sidebar_right_x or int(w*.178))
            if button:
                if not self._dispatch_guard() or _window_rect(win) != wr:
                    raise InstanceWindowError("新建对话前窗口已变化")
                pyautogui.click(*button)
                self._sleep(1.0)
                return button

            rel_y = proj.center[1] - wr[1]
            y1 = max(0, rel_y - 16)
            y2 = min(h, rel_y + 16)
            # 严格限定在侧边栏内部（滚动条与右侧悬浮卡片左侧），彻底排除悬浮提示卡干扰
            if sidebar_right_x is not None:
                x_end = max(int(w * 0.12), sidebar_right_x - 24)
            else:
                x_end = min(w, int(w * 0.178))
            x_start = max(int(w * 0.08), min(proj.rect[2] - wr[0] + 4, x_end - 120))

            icon_rel_x: Optional[int] = None
            if y2 > y1 + 4 and x_end > x_start + 20:
                diff = np.abs(
                    after_arr[y1:y2, x_start:x_end].astype(int) - before_arr[y1:y2, x_start:x_end].astype(int)
                ).mean(axis=2)
                # 仅提取图标线条（明显高于底色 hover 高亮变化）
                col_peak = diff.max(axis=0)
                base_hover = float(np.median(col_peak))
                thresh = max(18.0, base_hover + 14.0)
                bright = np.where(col_peak > thresh)[0]
                if len(bright) > 0:
                    splits = np.where(np.diff(bright) > 6)[0]
                    segs = np.split(bright, splits + 1)
                    valid_segs = []
                    outer_top1, outer_top2 = max(0, rel_y - 48), max(0, rel_y - 19)
                    outer_bot1, outer_bot2 = min(h, rel_y + 19), min(h, rel_y + 48)
                    for s in segs:
                        sw = int(s[-1] - s[0] + 1)
                        if not (8 <= sw <= 44):
                            continue
                        if float(col_peak[s].max()) < 35.0:
                            continue
                        cx_abs_rel = x_start + int(round((s[0] + s[-1]) / 2.0))
                        # 纵向约束校验：真实行内图标只出现在该行高度内，不会像悬浮气泡卡片一样上下溢出
                        outer_changed = 0
                        if outer_top2 > outer_top1:
                            td = np.abs(
                                after_arr[outer_top1:outer_top2, cx_abs_rel].astype(int)
                                - before_arr[outer_top1:outer_top2, cx_abs_rel].astype(int)
                            ).mean(axis=1)
                            outer_changed += int((td > 14.0).sum())
                        if outer_bot2 > outer_bot1:
                            bd = np.abs(
                                after_arr[outer_bot1:outer_bot2, cx_abs_rel].astype(int)
                                - before_arr[outer_bot1:outer_bot2, cx_abs_rel].astype(int)
                            ).mean(axis=1)
                            outer_changed += int((bd > 14.0).sum())
                        if outer_changed <= 6:
                            valid_segs.append(s)
                    if valid_segs:
                        # 最右侧的新出现行内图标就是「在该项目中新建聊天」的 📝 图标
                        last_seg = valid_segs[-1]
                        icon_rel_x = x_start + int(round((last_seg[0] + last_seg[-1]) / 2.0))

            if icon_rel_x is None:
                raise InstanceWindowError("未找到项目的新聊天控件或可核实的悬停图标")

            click_x = wr[0] + icon_rel_x
            click_y = proj.center[1]
            self.log(f"悬停项目 {proj.name!r}，点击该行右侧「新建聊天」图标 @ ({click_x}, {click_y})", "INFO")
            if not self._dispatch_guard() or _window_rect(win) != wr:
                raise RuntimeError("新建对话前窗口已变化")
            pyautogui.click(click_x, click_y)
            self._sleep(1.0)
            return click_x, click_y

        if matched_proj is not None:
            hover_diff_click_compose(matched_proj)
            for attempt in range(2):
                if not self._dispatch_guard():
                    return False
                _, verify_shot = locate_composer_visually(wr)
                if verify_shot is not None and self._new_chat_bound(win, wr, verify_shot, proj_kw):
                    self.log(f"已确认在项目 {matched_proj.name!r} 中创建全新空白对话！", "SUCCESS")
                    return True
                if attempt == 0:
                    self.log("新对话页未就绪，重新读取项目标题，不重复新建。", "INFO")
                    self._sleep(0.6)
        self.log(f"无法确认项目 {proj_kw!r} 的新对话，禁止发送。", "WARN")
        return False

    def _target_failed(self, reason: str) -> bool:
        self._target_issue = reason
        self._header_readings.clear()
        return False

    def _select_project_in_codex(
        self,
        win: auto.Control,
        target_project: str,
        thread_keyword: str = "",
        max_scroll_pages: int = 72,
        codex_home: Optional[Path] = None,
        expected_id: str = "",
    ) -> bool:
        self._selected_title = self._thread_id = ""
        all_projects = load_codex_local_projects(codex_home)
        thread = continuation_thread(all_projects, target_project, thread_keyword)
        if thread is None:
            return self._target_failed("项目或主会话未唯一匹配，请检查归档、侧边对话或关键词")
        if expected_id and thread.thread_id != expected_id:
            return self._target_failed("目标会话 ID 已变化，取消本轮定位")
        title = thread.title
        titles = [t.title for p in all_projects for t in p.threads]
        if not matches_unique_title(title, title, titles):
            return self._target_failed("会话标题不唯一，无法核实项目归属")
        pinned = title if thread.is_pinned else ""
        proj, local, _, _ = self._locate_project_in_sidebar(
            win, target_project, max_scroll_pages, codex_home, pinned_title=pinned,
            continuation_title=title)
        if not proj and pinned:
            proj, local, _, _ = self._locate_project_in_sidebar(
                win, target_project, max_scroll_pages, codex_home, continuation_title=title)
        if proj is None or local is None:
            return self._target_failed("侧栏未定位到目标项目或置顶会话")
        if not proj.threads:
            if not self._dispatch_guard():
                return self._target_failed("展开项目前窗口或任务归属变化")
            pyautogui.click(*proj.center)
            self._sleep(1.0)
            proj, _, _, _ = self._locate_project_in_sidebar(
                win, target_project, max_scroll_pages, codex_home, continuation_title=title)
            if not proj:
                return self._target_failed("展开项目后未找到项目行")
        hits = [t for t in proj.threads if matches_unique_title(t.title, title, titles)]
        if not hits and proj.name != "__pinned__":
            proj, _, _, _ = self._locate_project_in_sidebar(
                win, target_project, min(max_scroll_pages, 6), codex_home, wanted_title=title, continuation_title=title)
            if not proj:
                return self._target_failed("侧栏项目已定位，但未找到目标会话行")
            hits = [t for t in proj.threads if matches_unique_title(t.title, title, titles)]
        if len(hits) != 1:
            return self._target_failed("目标会话行未唯一匹配")
        if not self._dispatch_guard():
            return self._target_failed("点击会话前窗口或任务归属变化")
        pyautogui.click(*hits[0].center)
        self._sleep(0.8)
        self._selected_title = title
        self._thread_id = thread.thread_id
        self._selected_home = codex_home
        return self._verify_destination(win, target_project)

    @staticmethod
    def _foreground(win: auto.Control) -> bool:
        hwnd = win.NativeWindowHandle
        return bool(hwnd and ctypes.windll.user32.GetForegroundWindow() == hwnd)

    @staticmethod
    def _document_thread_id(ctrl) -> str:
        # Only the application document on the title's parent chain is
        # eligible. Never extract IDs from chat text, links or query strings.
        for prop in (auto.PropertyId.ValueValueProperty, auto.PropertyId.LegacyIAccessibleValueProperty):
            try:
                value = ctrl.GetPropertyValue(prop)
            except Exception:
                continue
            if not isinstance(value, str):
                continue
            match = re.fullmatch(
                r"(?:app://-/(?:index\.html#/|#/)?(?:local|threads)/|codex://threads/)"
                r"([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})/?", value, re.I)
            if match:
                return match[1].casefold()
        return ""

    @staticmethod
    def _header_control(win, wr, box, thread_id="") -> Optional[str]:
        """Hit-test the visible title. None indicates a contradictory active document."""
        left, top, right, bottom = box
        height = bottom - top
        y = wr[1] + (top + bottom) // 2
        middle = (right - left) // 2
        for dx in dict.fromkeys((min(height // 3, middle), middle)):
            x = wr[0] + left + dx
            try:
                ctrl = auto.ControlFromPoint(x, y)
                label = button = document = ""
                for _ in range(24):
                    if ctrl is None:
                        break
                    if ctrl.NativeWindowHandle and ctrl.NativeWindowHandle == win.NativeWindowHandle:
                        if document and thread_id and document != thread_id.casefold():
                            return None  # Mismatched ID must never fall through to OCR.
                        if button or label:
                            return button or label
                        break
                    kind = ctrl.ControlTypeName
                    if kind == "DocumentControl" and not ctrl.IsOffscreen:
                        document = CodexAutomationRunner._document_thread_id(ctrl) or document
                    elif not button and kind in ("TextControl", "ButtonControl"):
                        if ctrl.IsOffscreen:
                            break
                        x1, y1, x2, y2 = get_rect_tuple(ctrl)
                        # Mixed scripts may be separate short children of one
                        # named button. Skip fragments, not their parent.
                        if (x1 <= x < x2 and y1 <= y < y2 and wr[0] <= x1 and x2 <= wr[2]
                                and y2 - y1 <= height * 1.6
                                and abs(x1 - (wr[0] + left)) <= height * 0.65
                                and abs((y1 + y2) // 2 - y) <= height * 0.35
                                and wr[0] + right - height * 0.2 <= x2 <= wr[0] + right + height * 1.6):
                            if kind == "TextControl":
                                label = (ctrl.Name or "").strip()
                            else:
                                button = label or (ctrl.Name or "").strip()
                    ctrl = ctrl.GetParentControl()
            except Exception:
                continue  # Some Electron builds expose no title control.
        return ""

    def _verify_destination(self, win: auto.Control, project: str) -> bool:
        if not project or not self._foreground(win):
            return self._target_failed("目标窗口不在前台或缺少项目")
        wr = _window_rect(win)
        _, shot = locate_composer_visually(wr)
        if shot is None:
            return self._target_failed("未能获取目标窗口画面")
        if self._selected_title:
            dpi = getattr(ctypes.windll.user32, "GetDpiForWindow", lambda _: 0)(win.NativeWindowHandle)
            box = header_box(shot, dpi)
            if not box:
                return self._target_failed("未定位到侧栏分界或主区左上角标题，无法核实会话")
            control = self._header_control(win, wr, box, self._thread_id)
            if control is None:
                return self._target_failed("当前窗口的文档会话 ID 与目标不一致")
            projects = load_codex_local_projects(self._selected_home)
            thread = continuation_thread(projects, project, self._selected_title)
            if not thread or thread.thread_id != self._thread_id or thread.title != self._selected_title:
                return self._target_failed("本地项目与会话 ID 未匹配")
            titles = [t.title for p in projects for t in p.threads]
            if not matches_unique_title(self._selected_title, self._selected_title, titles):
                return self._target_failed("本地会话标题不唯一")
            try:
                header = control or read_header(shot, box, known_titles=titles, cache=self._header_readings)
            except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError):
                return self._target_failed("顶部标题 OCR 读取失败")
            if not header:
                return self._target_failed("顶部标题不可读或多尺寸识别结果冲突，无法确认会话")
            if (not matches_unique_title(header, self._selected_title, titles)
                    or (control and project_key(control) != project_key(self._selected_title))):
                source = "标题控件" if control else "标题局部 OCR"
                return self._target_failed(
                    f"{source}与目标会话不符（识别 {len(title_key(header))} 字，"
                    f"目标 {len(title_key(self._selected_title))} 字）")
            # The user may switch chats in the same HWND while Windows OCR runs.
            x1, y1, x2, y2 = box
            area = (x1, y1, min(shot.width, x2 + (y2-y1) // 4), y2)
            try:
                current = ImageGrab.grab(bbox=(wr[0]+x1, wr[1]+y1, wr[0]+area[2], wr[1]+y2),
                                         all_screens=True)
            except OSError:
                return self._target_failed("无法复核标题区域")
            if not np.array_equal(np.asarray(current), np.asarray(shot.crop(area))):
                return self._target_failed("识别期间顶部会话标题画面已变化")
        else:
            projects = load_codex_local_projects(self._selected_home)
            if sum(project_key(p.name) == project_key(project) for p in projects) != 1:
                return self._target_failed("新对话项目不存在或不唯一")
            if not self._new_chat_bound(win, wr, shot, project):
                return self._target_failed("新对话页未显示正确的项目名")
        if not self._foreground(win) or _window_rect(win) != wr:
            return self._target_failed("确认标题时窗口焦点或位置发生变化")
        self._target_issue = ""
        return True

    def _prepare_destination(self, win, project: str, keyword: str, home: Path, new_chat: bool,
                             binding_issue: Callable[[], str], expected_id: str = "") -> str:
        """Recover navigation only. Never put paste, submit or launch inside this retry."""
        self._selected_title = self._thread_id = self._target_issue = ""
        self._header_readings.clear()
        self._selected_home = home
        for attempt in range(2):
            if attempt:
                self._sleep(0.5, break_on_queue_change=True)
            issue = binding_issue()
            if issue:
                return issue
            self._target_issue = ""
            ready = False
            if (attempt or not self._foreground(win)) and not focus_window(win):
                self._target_issue = "无法激活已绑定窗口"
            elif not self._foreground(win):
                self._target_issue = "定位前目标窗口不在前台"
            elif new_chat:
                if not self._dispatch_guard():
                    return binding_issue() or "新对话窗口不在前台"
                if not attempt:
                    ready = self._create_new_chat_in_project(win, project, codex_home=home)
                else:
                    ready = self._verify_destination(win, project)
            else:
                if attempt and self._thread_id:
                    # A slow render doesn't need a second click. Keep the original thread ID.
                    expected_id = expected_id or self._thread_id
                    ready = self._verify_destination(win, project)
                if not ready and self._dispatch_guard():
                    ready = self._select_project_in_codex(
                        win, project, keyword, codex_home=home, expected_id=expected_id,
                        max_scroll_pages=4 if attempt else 72)
            issue = binding_issue()
            if issue:
                return issue
            if ready and self._foreground(win):
                if attempt:
                    self.log("已在本轮重新确认目标窗口、项目和会话，继续发送。", "SUCCESS")
                return ""
            reason = self._target_issue or ("新对话项目未确认" if new_chat else "目标会话未确认")
            if not attempt:
                action = "复核新对话项目" if new_chat else "复核标题，必要时重新读取侧栏"
                self.log(f"{reason}，立即恢复焦点并{action}。", "INFO")
        return reason

    def _focus_input_box(
        self,
        win: auto.Control,
        state: CodexUIState,
        single_line_bias: bool = False,
    ) -> Optional[tuple[int, int, str]]:
        pt = resolve_input_click_point(state, single_line_bias=single_line_bias, allow_fallback=False)
        if pt is None:
            return None
        if not self._foreground(win) or _window_rect(win) != state.window_rect:
            return None
        x, y, src = pt
        pyautogui.click(x, y)
        self._sleep(0.25)
        return x, y, src

    def _wait_rollout_started(
        self,
        pre_work: CodexWorkStatus,
        send_ts: float,
        target_project: str,
        thread_keyword: str,
        expected_text: str,
        timeout_sec: float = 12.0,
        codex_home: Optional[Path] = None,
    ) -> bool:
        """
        仅认可目标会话新回合内与本次指令相同的用户消息。
        """
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            cur = get_codex_work_status(
                target_project=target_project,
                thread_keyword=thread_keyword,
                codex_dir=codex_home,
                scope="project",
            )
            if (cur.uncertain or project_key(cur.project_name) != project_key(target_project)
                    or (self._thread_id and cur.thread_id != self._thread_id)):
                self._sleep(1.0)
                continue
            if rollout_confirms_prompt(cur, pre_work, send_ts, expected_text):
                return True
            self._sleep(1.0)
        return False

    def _submit_once_and_confirm(
        self,
        win: auto.Control,
        send_key: str,
        step_label: str,
        before_text: str,
        pre_work: CodexWorkStatus,
        cfg: RunConfig,
        codex_home: Optional[Path] = None,
    ) -> SendOutcome:
        """
        严格单次提交（绝不连发 Enter + 点击圆钮 + Ctrl+Enter！彻底杜绝误点停止按钮 ■ 或卡死刷屏）：
          - auto / enter: 仅按 1 次 Enter
          - ctrl+enter: 仅按 1 次 Ctrl+Enter
          - click: 仅点击 1 次安全发送按钮
        提交后最多等待 12 秒核对目标会话的新回合与消息正文。
        """
        if not self._verify_destination(win, cfg.target_project):
            return SendOutcome("target_mismatch", self._target_issue or "提交前会话未确认")
        if get_codex_work_status(cfg.target_project, "", scope="project").is_working:
            return SendOutcome("already_working", "提交前项目已开始工作")
        if not self._dispatch_guard():
            return SendOutcome("target_mismatch", "提交前窗口、账号或队列变化")
        t0 = time.time()
        self._submission_pending = True
        if send_key == "ctrl+enter":
            self.log(f"[{step_label}] 单次按 Ctrl+Enter 发送...", "INFO")
            pyautogui.hotkey("ctrl", "enter")
        elif send_key == "click":
            latest0 = scan_codex_ui(win, retry_for_electron=False, with_visual=True)
            if latest0.stop_button_detected or (latest0.visual and latest0.visual.stop_button_visual):
                self._submission_pending = False
                self.log(f"[{step_label}] 检测到停止按钮 ■（Codex 正在工作中），取消点击。", "WARN")
                return SendOutcome("already_working", "检测到停止按钮")
            if not self._dispatch_guard():
                self._submission_pending = False
                return SendOutcome("target_mismatch", "发送窗口已变化")
            btn = resolve_send_button_point(latest0, require_safe_from_stop=True)
            if btn:
                self.log(f"[{step_label}] 单次点击发送按钮 ({btn[2]}) @ ({btn[0]}, {btn[1]})...", "INFO")
                pyautogui.click(btn[0], btn[1])
            else:
                self.log(f"[{step_label}] 未定位到安全发送按钮，改按 1 次 Enter...", "WARN")
                pyautogui.press("enter")
        else:
            self.log(f"[{step_label}] 单次按 Enter 发送...", "INFO")
            pyautogui.press("enter")

        # 1) 优先等待本地 rollout 写入新回合（最多 12 秒，给慢网速充足响应时间）
        if self._wait_rollout_started(
            pre_work=pre_work,
            send_ts=t0,
            expected_text=before_text,
            target_project=cfg.target_project,
            thread_keyword=cfg.target_thread_keyword,
            timeout_sec=12.0,
            codex_home=codex_home,
        ):
            return SendOutcome("confirmed", "已在目标会话新回合中核实本次用户消息")

        return SendOutcome("uncertain", "已提交一次，但未核实目标会话回执。已暂停并保留队列，请先查看会话，避免重复发送")

    def _send_instruction_once(
        self,
        win: auto.Control,
        prompt_text: str,
        keep_existing_if_present: bool,
        cfg: RunConfig,
        keeper: KeepAwake,
        step_label: str,
        single_line_bias: bool,
        codex_home: Optional[Path] = None,
    ) -> SendOutcome:
        """
        严格单次尝试发送（彻底移除 20 秒内反复粘贴重试循环！）：
        发送前依次校验：本地工作态 -> 额度横幅 -> 网络重连提示 -> 视觉停止按钮 -> 精准输入框定位。
        任何一项不满足立刻干净中止并返回状态，绝不盲点、绝不短时间刷屏！
        """
        if self._is_stopped():
            raise TaskStoppedError()
        keeper.ping()

        # 1) 发送前再核实一次目标项目自身的工作态（跨全部实例防同项目并发写冲突）
        pre_work = get_codex_work_status(cfg.target_project, cfg.target_thread_keyword, scope="project")
        if pre_work.is_working:
            self.log(f"[{step_label}] {pre_work.describe()}，取消本次发送。", "INFO")
            return SendOutcome("already_working", pre_work.describe())

        # 2) 置顶并扫描 UI（同时检查额度横幅与网络重连提示）
        pre_work = get_codex_work_status(cfg.target_project, cfg.target_thread_keyword, codex_dir=codex_home, scope="project")
        for attempt in range(2):
            if attempt:
                self.log(f"[{step_label}] 输入区尚未就绪，重新扫描已确认的会话窗口。", "INFO")
                self._sleep(0.5)
            if not self._dispatch_guard() or not focus_window(win):
                return SendOutcome("target_mismatch", "输入前窗口、账号或队列变化")
            if not self._verify_destination(win, cfg.target_project):
                return SendOutcome("target_mismatch", self._target_issue or "输入前会话未确认")
            state = scan_codex_ui(
                win,
                retry_for_electron=False,
                with_visual=True,
                check_quota_ocr=cfg.wait_quota_banner,
                check_network_ocr=True,
            )

            if state.conversation_locked:
                return SendOutcome("target_mismatch", "会话已在另一个应用中打开，请先在另一窗口关闭该会话")

            if cfg.wait_quota_banner:
                banner_active = state.quota_banner_text is not None or bool(
                    state.visual and state.visual.quota_banner_visual
                )
                if banner_active:
                    ocr_note = (
                        state.visual.quota_banner_ocr_text
                        if (state.visual and state.visual.quota_banner_ocr_text)
                        else (state.quota_banner_text or "额度受限横幅")
                    )
                    self.log(f"[{step_label}] 检测到「额度已用完」横幅 ({ocr_note})，中止发送并转回账号检测。", "WARN")
                    return SendOutcome("quota_blocked", str(ocr_note))

            if state.network_warning is True or (state.visual and state.visual.network_issue_ocr_text):
                net_note = state.visual.network_issue_ocr_text
                self.log(f"[{step_label}] 检测到 Codex 网络断连/重连提示 ({net_note})，禁止强发，进入防卡死退避！", "WARN")
                return SendOutcome("network_stalled", net_note)

            if state.stop_button_detected or (state.visual and state.visual.stop_button_visual):
                self.log(f"[{step_label}] 界面检测到白色停止按钮 ■（Codex 正在输出/工作中），取消本次发送。", "INFO")
                return SendOutcome("already_working", "视觉检测到停止按钮")
            if state.multiple_editors is True:
                return SendOutcome("target_mismatch", "窗口内有多个独立输入框，请先处理其他编辑区或待答问题")

            # 3) 精准定位输入框（严禁盲点 window-edge-fallback！）
            if not self._dispatch_guard():
                return SendOutcome("target_mismatch", "点击前目标窗口已变化")
            focused = self._focus_input_box(win, state, single_line_bias=single_line_bias)
            if focused is not None:
                break
        if focused is None:
            self.log(
                f"[{step_label}] 未精准定位到 Codex 输入框（拒绝使用盲点兜底坐标），中止本轮发送并进入退避。",
                "WARN",
            )
            return SendOutcome("locate_failed", "未能精准定位输入框")

        ix, iy, isrc = focused
        self.log(f"[{step_label}] 已精准点击输入框 ({isrc}) @ ({ix}, {iy})", "INFO")

        uia_existing = read_input_text_via_uia(state.input_control)
        existing_text = uia_existing if uia_existing else read_input_text_via_clipboard(self._dispatch_guard)

        # 关键防护：如果读出的是整页聊天记录，依次尝试多点位（OCR 锚点 / 输入框上移 / 左上文字区）重定位；
        # 若全部候选点仍疑似聊天记录才安全中止，绝不往聊天区乱粘贴！
        if _looks_like_chat_transcript(existing_text, expected_max_len=len(prompt_text)):
            self.log(f"[{step_label}] 检测到焦点误落在聊天记录区 ({len(existing_text)} 字)，开始多点位重定位输入框...", "WARN")
            _, shot_retry = locate_composer_visually(state.window_rect)
            ocr_pt = None
            if shot_retry is not None:
                wl, wt, _, _ = state.window_rect
                ocr_pt = find_bottom_toolbar_anchor_via_ocr(shot_retry, origin_x=wl, origin_y=wt)
            retry_pts = build_composer_retry_points(state, initial_pt=(ix, iy), ocr_pt=ocr_pt)
            re_ok = False
            for rx, ry, rtag in retry_pts:
                if not self._dispatch_guard():
                    return SendOutcome("target_mismatch", "重定位时失去焦点")
                self._sleep(0.12)
                pyautogui.click(rx, ry)
                self._sleep(0.25)
                probe_text = read_input_text_via_clipboard(self._dispatch_guard)
                if not _looks_like_chat_transcript(probe_text, expected_max_len=len(prompt_text)):
                    existing_text = probe_text
                    re_ok = True
                    self.log(f"[{step_label}] 已通过多点位重定位恢复输入框焦点 ({rtag}) @ ({rx}, {ry})", "INFO")
                    break
            if not re_ok:
                self.log(
                    f"[{step_label}] 尝试 {len(retry_pts)} 个备选定位点后仍无法确认焦点位于输入框内，安全中止发送！",
                    "WARN",
                )
                return SendOutcome("locate_failed", "焦点疑似不在输入框内")

        if not self._verify_destination(win, cfg.target_project):
            return SendOutcome("target_mismatch", self._target_issue or "粘贴前会话未确认")
        if not self._dispatch_guard():
            return SendOutcome("target_mismatch", "粘贴前窗口、账号或队列变化")
        if existing_text and existing_text != prompt_text:
            return SendOutcome("target_mismatch", "输入框已有其他草稿，未覆盖")
        if not existing_text:
            self.log(f"[{step_label}] 粘贴指令 ({len(prompt_text)} 字)", "INFO")
            paste_text_into_focused_input(prompt_text, self._dispatch_guard)
        if not self._dispatch_guard() or read_input_text_via_clipboard(self._dispatch_guard) != _clean_text(prompt_text):
            return SendOutcome("target_mismatch", "输入内容与队列不符，未提交")
        prompt_to_send = prompt_text

        outcome = self._submit_once_and_confirm(
            win=win,
            send_key=cfg.send_key,
            step_label=step_label,
            before_text=prompt_to_send,
            pre_work=pre_work,
            cfg=cfg,
            codex_home=codex_home,
        )
        if outcome.status == "confirmed":
            self.log(f"[{step_label}] 确认发送成功（{outcome.detail}）！", "SUCCESS")
        elif outcome.status == "uncertain":
            self.log(f"[{step_label}] {outcome.detail}。", "WARN")
        else:
            self.log(f"[{step_label}] 本次未确认发送（{outcome.detail}），绝不短时间连发，将转入安全退避冷却。", "WARN")
        return outcome

    def fetch_relayshift_accounts(
        self,
        relayshift_dir: str = DEFAULT_RELAYSHIFT_DIR,
        refresh_quota: bool = True,
        hidden_account_ids: Optional[set[str]] = None,
        auto_hide_expired: bool = True,
        priority_order: Optional[list[str]] = None,
        account_backend: str = "native",
    ) -> tuple[list[CodexAccountInfo], list[CodexAccountInfo]]:
        """
        返回 (valid_accounts, newly_expired_accounts)。
        默认使用内置原生账号池 (account_backend='native')，无需外部 Cockpit Tools；
        当显式选择 account_backend='cockpit' 时通过 Cockpit Tools CLI 读取。
        """
        if account_backend == "native":
            mgr = NativeAccountManager()
            accounts, _ = mgr.list_accounts(
                refresh_quota=refresh_quota,
                hidden_account_ids=hidden_account_ids,
                priority_order=priority_order,
                auto_bootstrap=True,
            )
        else:
            relay = RelayShiftClient(relayshift_dir)
            if not relay.is_available():
                raise FileNotFoundError(f"未找到切号工具 CLI: {relay.cli_path}")
            if not relay.ensure_daemon_connected(auto_launch_gui=True):
                raise RuntimeError("未能连接到切号工具后台服务，请确认 Cockpit Tools 已启动。")
            accounts, _ = relay.list_codex_accounts(
                refresh_quota=refresh_quota,
                hidden_account_ids=hidden_account_ids,
                priority_order=priority_order,
            )
        if not auto_hide_expired:
            return accounts, []
        valid = [a for a in accounts if not a.is_subscription_invalid]
        expired = [a for a in accounts if a.is_subscription_invalid]
        return valid, expired

    def inspect(
        self,
        window_keyword: str = "",
        explicit_exe: str = "",
        relayshift_dir: str = DEFAULT_RELAYSHIFT_DIR,
        highlight_project: str = "",
        thread_keyword: str = "",
        debug_image_path: Optional[Path] = None,
        hidden_account_ids: Optional[set[str]] = None,
        auto_hide_expired: bool = True,
    ) -> InspectReport:
        """执行全面自检：RelayShift 余额、本地工作态、Codex 窗口、边框按钮与侧边栏项目，不发送任何消息。"""
        with _physical_desktop(), auto.UIAutomationInitializerInThread():
            self.log("=== 开始自检与项目扫描（不会发送任何消息） ===", "INFO")

            work_st = get_codex_work_status(target_project=highlight_project, thread_keyword=thread_keyword)
            self.log(
                f"Codex 全部实例：{work_st.describe()}",
                "INFO",
            )

            accounts: list[CodexAccountInfo] = []
            try:
                accounts, expired_accs = self.fetch_relayshift_accounts(
                    relayshift_dir=relayshift_dir,
                    refresh_quota=True,
                    hidden_account_ids=hidden_account_ids,
                    auto_hide_expired=auto_hide_expired,
                )
                for ex in expired_accs:
                    self.log(
                        f"账号 {ex.email} ({ex.error_reason or '订阅失效'}) 已从客户端记录自动移除（不动 RelayShift）。",
                        "WARN",
                    )
                self.log(f"RelayShift 连接正常，当前有效 Codex 账号 {len(accounts)} 个：", "SUCCESS")
                for a in accounts:
                    tag = "[当前]" if a.is_bound else "      "
                    self.log(
                        f"  {tag} {a.email} | 5h={a.hourly_pct}% | Weekly={a.weekly_pct}% | {a.format_status_text()} | 下次恢复={a.format_next_reset()}",
                        "INFO",
                    )
            except Exception as exc:
                self.log(f"RelayShift 读取失败 ({exc})", "WARN")

            if is_workstation_locked():
                self.log("当前桌面处于锁屏状态。", "WARN")
            try:
                win, proc_name, exe_path = self._ensure_codex_open(
                    window_keyword=window_keyword,
                    explicit_exe=explicit_exe,
                    cached_exe="",
                    wait_timeout=25,
                )
            except Exception as exc:
                self.log(f"自检失败: {exc}", "ERROR")
                return InspectReport(ok=False, summary=str(exc), accounts=accounts, work_status=work_st)

            self.log(f"已锁定 Codex 窗口: 进程={proc_name}, 标题={win.Name!r}", "SUCCESS")
            is_fg = focus_window(win)
            wr = _window_rect(win)
            self.log(f"窗口置顶状态: {'已置顶至最前' if is_fg else '尝试置顶中'} | 区域={wr}", "INFO")

            state = scan_codex_ui(win, retry_for_electron=False, with_visual=False)
            visual, shot = locate_composer_visually(state.window_rect, check_upper_card_ocr=True)
            state.visual = visual
            if visual is None and shot is not None and state.input_control is None and state.toolbar_anchor_y is None:
                state.ocr_input_point = find_bottom_toolbar_anchor_via_ocr(shot, origin_x=wr[0], origin_y=wr[1])

            if visual and visual.quota_banner_visual:
                self.log("额度受限横幅 (视觉): [已检测到]", "WARN")
            elif state.quota_banner_text:
                self.log(f"额度受限横幅 (UIA): [已检测到] {state.quota_banner_text!r}", "WARN")
            else:
                self.log("额度受限横幅: [未检测到]", "INFO")

            if visual:
                self.log(
                    f"视觉边框定位: [成功] 输入框={visual.composer_rect} | 发送圆心={visual.send_circle_point}",
                    "SUCCESS",
                )

            header_title = ""
            projects: list[SidebarProject] = []
            local_projects = load_codex_local_projects()
            known_names = [lp.name for lp in local_projects]
            if local_projects:
                self.log(f"已从 Codex 本地数据库读取全部 {len(local_projects)} 个项目。", "SUCCESS")
            if shot is not None:
                try:
                    titles = [t.title for p in local_projects for t in p.threads]
                    projects, info, _ = self._sidebar_page(win, wr, shot, known_names, titles,
                                                           project=highlight_project)
                    box = header_box(shot)
                    control = self._header_control(win, wr, box) if box else ""
                    header_title = control or read_header(shot, box, known_titles=titles)
                    source = "UIA" if control else "OCR"
                    self.log(f"侧栏读取：{info['source']}，标题读取：{source}。", "INFO")
                except Exception as exc:
                    self.log(f"侧边栏或标题读取失败：{type(exc).__name__}", "WARN")

            pt_in = resolve_input_click_point(state, single_line_bias=False, allow_fallback=True)
            ix, iy, isrc = pt_in if pt_in is not None else (0, 0, "none")
            btn = resolve_send_button_point(state, require_safe_from_stop=True)

            saved_path: Optional[str] = None
            if debug_image_path is not None and shot is not None:
                save_inspect_debug_image(shot, state, debug_image_path, projects=projects, highlight_project=highlight_project)
                saved_path = str(debug_image_path)
                self.log(f"已生成定位预览图: {saved_path}", "SUCCESS")

            self.log("=== 自检完成 ===", "SUCCESS")
            return InspectReport(
                ok=True,
                summary=f"{work_st.label} | 输入框({isrc}) | 账号 {len(accounts)} 个",
                proc_name=proc_name,
                window_title=win.Name or "",
                exe_path=exe_path,
                launch_targets=discover_codex_launch_targets(explicit_exe=explicit_exe, cached_exe=exe_path),
                quota_banner=state.quota_banner_text or ("视觉检测到额度受限横幅" if (visual and visual.quota_banner_visual) else None),
                input_point=(ix, iy, isrc),
                send_point=btn,
                stop_detected=state.stop_button_detected,
                debug_image_path=saved_path,
                header_title=header_title,
                projects=projects,
                accounts=accounts,
                work_status=work_st,
            )

    def run(self, cfg: RunConfig, *, head_once: bool = False) -> int:
        """
        主智能调度循环（v2.0：内置账号池 + 独立多开真并行 + 单任务指定账号 + 防卡死退避）：
          1. 队空自动完成退出；队首若为空白延时项则等上一项目完成后静默计时。
          2. 跨所有 Codex 实例联合扫描工作态：同项目严格阻塞防冲突，不同项目允许同账号或跨账号多开真并行！
          3. 每条任务支持指定具体账号或「自动(按优先级)」，并支持单任务 5h/周额阻塞条件。
          4. 默认使用内置原生账号池 + 原生多开（无需 Cockpit Tools），也兼容 Cockpit Tools 模式。
          5. 唤起对应账号的专属 Codex 窗口 -> 严格单次发送 -> rollout 确认后精准出队。
        """
        # Only one UI driver may manipulate the user's foreground and clipboard.
        with FileLock(Path.home() / ".codex_auto_runner" / "dispatch.lock", timeout=0), \
                _physical_desktop(), auto.UIAutomationInitializerInThread(), KeepAwake() as keeper:
            chat_mode = cfg.chat_mode if cfg.chat_mode in ("continue", "new_once", "new_always") else "continue"
            self.set_account_priority_order(cfg.account_priority_order)
            self.set_prompt_queue(
                cfg.prompt_queue,
                default_project=cfg.target_project,
                default_thread=cfg.target_thread_keyword,
                default_chat_mode=chat_mode,
            )
            original_head = self._peek_head_item()
            if original_head is None:
                self.log("待发送指令队列为空，任务已直接结束。", "WARN")
                self.emit_status(phase="队列为空（未发送）", next_target=None, completed_cycles=0, prompt_queue=[])
                return 0

            if head_once and original_head.is_wait:
                raise RuntimeError("仅执行队首不允许跳过延时屏障")
            backend = (cfg.account_backend or "native").strip().lower()
            account_mgr = NativeAccountManager()
            multi_mgr = CodexMultiInstanceManager(max_parallel_instances=cfg.max_parallel_instances)
            relay: Optional[RelayShiftClient] = None

            if backend == "cockpit":
                relay = RelayShiftClient(cfg.relayshift_dir)
                if cfg.use_relayshift:
                    if not relay.is_available():
                        raise RuntimeError(f"未找到切号工具 CLI: {relay.cli_path}")
                    self.log("正在连接 Cockpit Tools 后台服务...", "INFO")
                    if not relay.ensure_daemon_connected(auto_launch_gui=True):
                        raise RuntimeError("未能连接 Cockpit Tools，请先打开切号工具。")
            else:
                account_mgr.auto_bootstrap_local_accounts()

            cached_exe = cfg.codex_exe.strip()
            if self._hidden_ids is None:
                self._hidden_ids = set(cfg.hidden_account_ids or [])
            min_cd = max(30, int(cfg.min_send_cooldown_sec))

            completed_cycles = 0
            logged_working_once = False
            last_send_monotonic: float = 0.0
            last_send_by_project: dict[str, float] = {}
            error_until: dict[str, float] = {}
            retry_until: dict[str, float] = {}
            error_streak: dict[str, int] = {}

            def cooldown(key, work):
                now = time.monotonic()
                retry = retry_until.get(key, 0) - now
                if key not in last_send_by_project:
                    return max(0, retry)
                stamp = last_send_by_project[key]
                if work.last_event == "task_complete":
                    error_streak.pop(key, None)
                elif now - stamp < 45 and work.last_event in ("error", "turn_failed", "turn_aborted") and key not in error_until:
                    error_streak[key] = min(3, error_streak.get(key, 0) + 1)
                    error_until[key] = stamp + min(900, min_cd * (2 ** error_streak[key]))
                return max(retry, max(stamp + min_cd, error_until.get(key, 0)) - now)
            consecutive_failures = 0
            locate_fail_streak = 0

            while True:
                if self._is_stopped():
                    raise TaskStoppedError()

                with self._cond:
                    self._queue_changed = False
                q_items = self._snapshot_queue_items()
                if head_once and (not q_items or q_items[0] != original_head):
                    self.log("队首任务已变化，已停止单条执行。", "WARN")
                    return 0
                if not q_items:
                    self.log(f"待发送指令队列已全部发送完成（共完成 {completed_cycles} 次），任务自动停止！", "SUCCESS")
                    self.emit_status(
                        phase="队列已全部发送完成",
                        next_target=None,
                        completed_cycles=completed_cycles,
                        prompt_queue=[],
                    )
                    return 0

                if cfg.max_cycles > 0 and completed_cycles >= cfg.max_cycles:
                    self.log(f"已达到最大轮数上限 {cfg.max_cycles}，任务自动结束。", "SUCCESS")
                    self.emit_status(phase="已完成", next_target=None, completed_cycles=completed_cycles)
                    return 0

                manual_refresh = self._consume_refresh_flag()
                if manual_refresh:
                    locate_fail_streak = 0
                    self.log("响应手动刷新：立即重新扫描全部账号与工作状态...", "INFO")

                head_item = q_items[0]

                # ------------------------------------------------------------
                # 第 1 步：队首为空白延时项（严格屏障：等上一项目空闲后静默计时）
                # ------------------------------------------------------------
                if head_item.is_wait:
                    proj_work = get_codex_work_status(scope="any")
                    self.emit_status(is_working=proj_work.is_working, work_uncertain=proj_work.uncertain,
                                     completed_cycles=completed_cycles)

                    if proj_work.is_working:
                        if not logged_working_once:
                            self.log(
                                f"{proj_work.describe()}，等待所有实例空闲后进入空白延时，每 {cfg.work_poll_sec} 秒检查...",
                                "INFO",
                            )
                            logged_working_once = True
                        poll_sec = max(15, int(cfg.work_poll_sec))
                        self._wait_until(
                            datetime.now() + timedelta(seconds=poll_sec),
                            keeper,
                            phase="等待所有实例空闲后开始延时",
                            detail=f"每 {poll_sec}s 查本地状态",
                            break_on_refresh=True,
                            break_on_queue_change=True,
                        )
                        continue

                    logged_working_once = False
                    wait_sec = max(1, int(head_item.delay_sec))
                    label = format_delay_brief(wait_sec)
                    wake_dt = datetime.now() + timedelta(seconds=wait_sec)
                    self.log(
                        f"进入队列空白延时（{label}），将于 {wake_dt.strftime('%m-%d %H:%M:%S')} 自动继续下一条...",
                        "INFO",
                    )
                    wait_res = self._wait_queue_delay(wait_sec, keeper)
                    if wait_res == "changed":
                        self.log("队列首部延时项已修改或移除，立即按最新队列继续执行。", "INFO")
                        continue
                    if get_codex_work_status(scope="any").is_working:
                        continue
                    _, remaining, popped_ok = self._pop_head_if_wait(wait_sec)
                    if not popped_ok:
                        continue
                    self.emit_status(
                        prompt_queue=remaining,
                        next_target=None,
                        completed_cycles=completed_cycles,
                    )
                    self.log(f"空白延时等待完成（{label}），已出队（剩余 {len(remaining)} 条）。", "SUCCESS")
                    if not remaining:
                        self.log(f"队列中全部内容已执行完毕（共发送 {completed_cycles} 次），任务自动停止！", "SUCCESS")
                        self.emit_status(
                            phase="队列已全部发送完成",
                            next_target=None,
                            completed_cycles=completed_cycles,
                            prompt_queue=[],
                        )
                        return 0
                    continue

                # ------------------------------------------------------------
                # 第 2 步：查询账号余额 + 扫描首个可执行条目（支持不同项目多账号真并行！）
                # ------------------------------------------------------------
                any_work = get_codex_work_status("", "", scope="any")
                self.emit_status(is_working=any_work.is_working, work_uncertain=any_work.uncertain,
                                 completed_cycles=completed_cycles)

                prio_order = self.get_account_priority_order()
                hidden_ids = set(self._hidden_ids)
                if backend == "native":
                    prio_order = account_mgr.map_legacy_ids(prio_order, q_items)
                    hidden_ids.update(account_mgr.map_legacy_ids(list(hidden_ids), q_items))
                accounts: list[CodexAccountInfo] = []
                bound_id: Optional[str] = None

                need_quota_check = bool(
                    cfg.use_relayshift
                    or any(
                        (not it.is_wait) and (it.has_quota_condition or it.target_account_id or it.target_account_email)
                        for it in q_items
                    )
                )

                if need_quota_check:
                    try:
                        if backend == "native":
                            accounts, bound_id = account_mgr.list_accounts(
                                refresh_quota=True,
                                hidden_account_ids=hidden_ids,
                                priority_order=prio_order,
                                auto_bootstrap=True,
                            )
                        else:
                            assert relay is not None
                            accounts, bound_id = relay.list_codex_accounts(
                                refresh_quota=True, hidden_account_ids=hidden_ids,
                                priority_order=prio_order,
                            )
                    except Exception as exc:
                        self.log(f"读取账号余额失败: {exc}，90 秒后重试...", "ERROR")
                        self._wait_until(
                            datetime.now() + timedelta(seconds=90),
                            keeper,
                            phase="账号余额查询重连等待",
                            break_on_refresh=True,
                            break_on_queue_change=True,
                        )
                        continue

                    if cfg.auto_hide_expired_accounts:
                        newly_expired = [a for a in accounts if a.is_subscription_invalid]
                        if newly_expired:
                            for ex in newly_expired:
                                hidden_ids.add(ex.account_id)
                                self.log(
                                    f"检测到账号 {ex.email} {ex.error_reason or '订阅已失效'}，已自动从本客户端列表隐藏。",
                                    "WARN",
                                )
                            accounts = [a for a in accounts if not a.is_subscription_invalid]
                            self._hidden_ids.update(a.account_id for a in newly_expired)
                            self.emit_status(hidden_account_ids=sorted(hidden_ids))

                    accounts = sort_accounts_by_priority(accounts, priority_order=prio_order)
                    self.emit_status(accounts=accounts, completed_cycles=completed_cycles)

                default_work = get_codex_work_status(codex_dir=account_mgr.default_codex_home, scope="any")
                profiles = multi_mgr.running_profiles() if backend == "native" else set()
                unverified_default = bool(accounts and not bound_id and (
                    default_work.is_working or multi_mgr.find_running_instance_pids(multi_mgr.get_default_instance())))

                history_cache = {}

                def history_id(home, project, keyword):
                    if home not in history_cache:
                        history_cache[home] = load_codex_local_projects(home)
                    projects = history_cache[home]
                    thread = continuation_thread(projects, project, keyword)
                    if thread and matches_unique_title(thread.title, thread.title,
                                                       [t.title for p in projects for t in p.threads]):
                        return thread.thread_id
                    return ""

                def instance_route(item, acc):
                    if acc.is_bound and acc.account_id != bound_id:
                        return "", "账号绑定信息不一致，等待刷新后重检"
                    if unverified_default:
                        return "", "无法核实正在运行的默认实例账号，请刷新绑定，暂停切号和自动多开"
                    iso = (multi_mgr.get_isolated_instance(acc.account_id)
                           if backend == "native" and cfg.multi_account_parallel and acc.account_id != bound_id else None)
                    isolated_running = bool(iso and multi_mgr.profile_running(iso, profiles))
                    preferred = decide_instance_mode(
                        acc, bound_id, default_work.is_working, isolated_running,
                        cfg.multi_account_parallel, backend)
                    project = item.project or cfg.target_project
                    main_id = iso_id = ""
                    if not item.new_chat:
                        main_id = history_id(account_mgr.default_codex_home, project, item.thread)
                        if iso:
                            iso_id = history_id(iso.codex_home, project, item.thread)
                            # The thread dropdown comes from the default DB. A namesake is not the selected thread.
                            if item.thread and main_id and iso_id != main_id:
                                iso_id = ""
                    return route_for_history(
                        preferred, same_account=acc.account_id == bound_id, default_busy=default_work.is_working,
                        default_reason=default_work.describe(), isolated_running=isolated_running,
                        default_history=item.new_chat or bool(main_id),
                        isolated_history=bool(iso and (item.new_chat or iso_id)),
                        capacity=bool(iso and multi_mgr.has_capacity(iso, profiles)))

                plan = select_dispatchable_queue_candidate(
                    queue_items=q_items[:1] if head_once else q_items, accounts=accounts, bound_id=bound_id,
                    priority_order=prio_order,
                    project_work_checker=lambda p, t: get_codex_work_status(p, t, scope="project"),
                    default_project=cfg.target_project, use_multi_account=cfg.use_relayshift,
                    multi_account_parallel=cfg.multi_account_parallel,
                    cooldown_remaining=cooldown, instance_route=instance_route,
                    hidden_ids=hidden_ids, check_quota=cfg.use_relayshift,
                )

                if not plan["ready"]:
                    working_blocked = plan.get("working_blocked") or []
                    quota_blocked = plan.get("quota_blocked") or []
                    blockers = plan.get("blockers")
                    rem = plan.get("cooldown_sec")
                    if blockers or rem is not None:
                        reason = blockers[0] if blockers else "项目防刷屏冷却中"
                        sec = min(rem if rem is not None else 60, max(1, cfg.work_poll_sec))
                        if plan.get("earliest_rec_ts"):
                            sec = min(sec, max(1, plan["earliest_rec_ts"] - time.time()))
                        self.log(f"{reason}，{sec:.0f} 秒后重检。", "WARN" if blockers else "INFO")
                        self._wait_until(datetime.now() + timedelta(seconds=sec), keeper,
                                         phase=reason, break_on_queue_change=True)
                        continue
                    if working_blocked:
                        _widx, _witem, pw = working_blocked[0]
                        wp_key = (_witem.project or cfg.target_project).strip().lower() or "__default__"
                        proj_last_send = last_send_by_project.get(wp_key, last_send_monotonic)
                        if proj_last_send > 0 and (time.monotonic() - proj_last_send) >= 45.0:
                            consecutive_failures = 0
                        if not logged_working_once:
                            self.log(
                                f"{pw.describe()}，暂停派发项目「{_witem.project or cfg.target_project}」，"
                                f"每 {cfg.work_poll_sec} 秒静默检查...",
                                "INFO",
                            )
                            logged_working_once = True
                        poll_sec = max(15, int(cfg.work_poll_sec))
                        self._wait_until(
                            datetime.now() + timedelta(seconds=poll_sec),
                            keeper,
                            phase="项目状态待核实" if pw.uncertain else "等待项目工作完成",
                            detail=f"每 {poll_sec}s 查本地状态",
                            break_on_refresh=True,
                            break_on_queue_change=True,
                        )
                        continue

                    logged_working_once = False
                    rec_acc = plan.get("earliest_rec_acc")
                    rec_ts = plan.get("earliest_rec_ts")
                    now_ts = time.time()
                    buf = max(10, int(cfg.reset_buffer_sec))

                    if rec_acc is not None and rec_ts is not None and rec_ts > now_ts:
                        reset_dt = datetime.fromtimestamp(rec_ts + buf)
                        rec_label = f"{rec_acc.email} ({datetime.fromtimestamp(rec_ts).strftime('%m-%d %H:%M:%S')})"
                    elif rec_ts is not None and abs(now_ts - rec_ts) < 300:
                        reset_dt = datetime.now() + timedelta(seconds=60)
                        rec_label = f"{rec_acc.email if rec_acc else '账号'} (等待服务端刷新)"
                    else:
                        reset_dt = datetime.now() + timedelta(seconds=90)
                        rec_label = "重置时间未知，90 秒后重检"

                    recheck_h = max(0.0, float(cfg.exhausted_recheck_hours))
                    if recheck_h > 0:
                        recheck_dt = datetime.now() + timedelta(hours=recheck_h)
                        wake_dt = recheck_dt if (recheck_dt < reset_dt - timedelta(minutes=2)) else reset_dt
                    else:
                        wake_dt = reset_dt

                    first_qb = quota_blocked[0] if quota_blocked else None
                    if first_qb is not None:
                        _qidx, q_item, q_pool, q_mh, q_mw = first_qb
                        cond_lbl = format_quota_cond_brief(q_mh, q_mw)
                        pin_note = f"指定账号 {q_item.target_account_email or q_item.target_account_id}" if q_item.target_account_id or q_item.target_account_email else f"当前 {len(q_pool)} 个账号"
                        top_acc = pick_best_usable_account(q_pool, prefer_bound=True)
                        top_note = (
                            f"{top_acc.email} 5h={top_acc.hourly_pct}%, 周={top_acc.weekly_pct}%"
                            if top_acc is not None
                            else "无可用余额账号"
                        )
                        if cond_lbl:
                            self.log(
                                f"任务额度条件阻塞（要求 {cond_lbl}）：{pin_note}均未达标（最高: {top_note}）。"
                                f"预计最早达标重置: {rec_label}，静默阻塞等待至 {wake_dt.strftime('%m-%d %H:%M:%S')}（可点「刷新」重检或双击条目修改条件）。",
                                "WARN",
                            )
                            wake_reason = f"额度条件阻塞（需 {cond_lbl}，等待 {rec_label}）"
                        else:
                            self.log(
                                f"{pin_note}余额不足。预计最早重置: {rec_label}。"
                                f"进入超低占用深度休眠至 {wake_dt.strftime('%m-%d %H:%M:%S')}（可随时点「刷新」重检）。",
                                "WARN",
                            )
                            wake_reason = f"等待额度重置（{rec_label}）"
                    else:
                        self.log(
                            f"暂无可用账号（请在上方点「+ 账号」登录或导入账号）。等待至 {wake_dt.strftime('%m-%d %H:%M:%S')} 重检。",
                            "WARN",
                        )
                        wake_reason = "等待添加或恢复可用账号"

                    woke_early = self._wait_until(
                        wake_dt,
                        keeper,
                        phase=wake_reason,
                        detail="零占用深度休眠",
                        break_on_refresh=True,
                        break_on_queue_change=True,
                    )
                    locate_fail_streak = 0
                    if woke_early:
                        self.log("已提前唤醒，立即重新检测账号余额与队列执行条件...", "INFO")
                    continue

                logged_working_once = False
                dispatch_idx: int = int(plan["index"])
                dispatch_item: QueueItem = plan["item"]
                best_usable: Optional[CodexAccountInfo] = plan["account"]

                item_project = dispatch_item.project or cfg.target_project
                item_thread = "" if dispatch_item.new_chat else dispatch_item.thread
                proj_key = project_key(item_project) or "__default__"
                if not item_project:
                    raise RuntimeError("任务缺少目标项目，已停止，请编辑队列明确指定项目")
                if last_send_monotonic:
                    rem_pace = 8.0 - (time.monotonic() - last_send_monotonic)
                    if rem_pace > 0:
                        self._sleep(rem_pace)
                if self._snapshot_queue_items() != q_items:
                    continue

                # ------------------------------------------------------------
                # 第 2.5 步：决定执行实例（默认实例 / 独立多开实例 / 空闲切换默认账号）
                # ------------------------------------------------------------
                default_work = get_codex_work_status("", "", codex_dir=account_mgr.default_codex_home, scope="any")
                target_handle: Optional[CodexInstanceHandle] = None
                instance_mode = "default"

                if best_usable is not None:
                    instance_mode = plan["instance_mode"]
                    if backend == "native" and account_mgr.get_bound_account_id() != bound_id:
                        self.log("默认实例绑定已变化，取消本轮启动，重新匹配账号。", "WARN")
                        self._sleep(1.0)
                        continue

                    if instance_mode == "isolated":
                        target_handle = multi_mgr.get_isolated_instance(best_usable.account_id, best_usable.email)
                        self.log(
                            f"为 {best_usable.email} 启动或复用独立多开窗口执行「{item_project}」。",
                            "SUCCESS",
                        )
                    elif instance_mode == "switch_default":
                        if default_work.is_working:
                            self.log(
                                f"默认实例：{default_work.describe()}。等待确认空闲后再切号。",
                                "INFO",
                            )
                            poll_sec = max(15, int(cfg.work_poll_sec))
                            self._wait_until(
                                datetime.now() + timedelta(seconds=poll_sec),
                                keeper,
                                phase="等待默认实例空闲后再切号",
                                detail=f"每 {poll_sec}s 查本地状态",
                                break_on_refresh=True,
                                break_on_queue_change=True,
                            )
                            continue

                        if not self._wait_for_unlock(cfg.max_quota_wait_sec, keeper, step_label="准备切号"):
                            self._wait_until(datetime.now() + timedelta(minutes=5), keeper, phase="等待桌面解锁")
                            continue

                        prio_rank = (prio_order.index(best_usable.account_id) + 1) if best_usable.account_id in prio_order else None
                        prio_tag = f"优先 #{prio_rank} " if prio_rank is not None else ""
                        pin_tag = "指定" if dispatch_item.target_account_id else f"按优先级选中{prio_tag}"
                        if backend == "native":
                            try:
                                if not multi_mgr.bind_default_for_switch(account_mgr, best_usable.account_id, bound_id):
                                    continue
                            except RuntimeError as exc:
                                self.log(f"切号前复核：{exc}，15 秒后重检。", "WARN")
                                self._sleep(15, break_on_refresh=True, break_on_queue_change=True)
                                continue
                        else:
                            pre_pids = multi_mgr.find_running_instance_pids(multi_mgr.get_default_instance())
                            final_check = get_codex_work_status(codex_dir=account_mgr.default_codex_home, scope="any")
                            if final_check.is_working:
                                self.log(f"切号前复核：{final_check.describe()}，已取消本次切换。", "WARN")
                                continue
                        self.log(
                            f"{pin_tag}达标账号 {best_usable.email} (5h={best_usable.hourly_pct}%, Weekly={best_usable.weekly_pct}%)，正在切换默认账号并重启默认 Codex...",
                            "INFO",
                        )
                        self.emit_status(phase=f"正在切号至 {best_usable.email}...", next_target=None)
                        if backend == "native":
                            self._restart_codex_desktop(cfg.codex_exe, cached_exe, multi_mgr=multi_mgr)
                            self._sleep(5.5)
                        else:
                            assert relay is not None
                            try:
                                sw_res = relay.switch_codex_account(best_usable.account_id, launch=False)
                            except Exception as exc:
                                self.log(f"Cockpit Tools 切号失败: {exc}，120 秒后重试...", "ERROR")
                                self._wait_until(datetime.now() + timedelta(seconds=120), keeper, phase="切号失败等待重试")
                                continue
                            self._sleep(3.0)
                            post_pids = multi_mgr.find_running_instance_pids(multi_mgr.get_default_instance())
                            if sw_res.get("need_manual_restart_codex") or not post_pids or bool(post_pids & pre_pids):
                                self._restart_codex_desktop(cfg.codex_exe, cached_exe, multi_mgr=multi_mgr)
                                self._sleep(5.5)
                            else:
                                self._sleep(4.5)
                        locate_fail_streak = 0
                        target_handle = multi_mgr.get_default_instance(best_usable.account_id, best_usable.email)
                    else:
                        target_handle = multi_mgr.get_default_instance(best_usable.account_id, best_usable.email)
                        if default_work.is_working:
                            self.log(
                                f"同账号跨项目并行：{default_work.describe()}，"
                                f"目标项目「{item_project}」空闲且无需切号，直接并行执行！",
                                "INFO",
                            )
                else:
                    target_handle = multi_mgr.get_default_instance("", "")

                if not self._wait_for_unlock(cfg.max_quota_wait_sec, keeper, step_label="准备发送"):
                    self._wait_until(datetime.now() + timedelta(minutes=5), keeper, phase="等待桌面解锁")
                    continue

                # ------------------------------------------------------------
                # 第 3 步：唤起对应实例窗口 -> 选项目/新建对话 -> 严格单次发送
                # ------------------------------------------------------------
                create_fresh_chat = bool(dispatch_item.new_chat)

                prompt_to_use = dispatch_item.text
                q_len = len(self.get_prompt_queue())
                mode_tag = "新建对话·" if create_fresh_chat else ""
                proj_tag = f"[{item_project}] " if item_project else ""
                iso_tag = "⚡多开·" if (target_handle is not None and not target_handle.is_default) else ""
                stage_name = f"{proj_tag}{iso_tag}{mode_tag}第{completed_cycles + 1}次发送(余{q_len}条)"
                acc_note = f" | {best_usable.email}" if best_usable else ""
                self.emit_status(phase=f"正在执行: {stage_name}{acc_note}", next_target=None)
                self.log(f"开始执行 {stage_name}{acc_note}...", "SUCCESS")

                outcome = SendOutcome("not_submitted", "未执行")
                self._submission_pending = False
                try:
                    win, _, exe_path = self._ensure_codex_open(
                        window_keyword=cfg.window_keyword,
                        explicit_exe=cfg.codex_exe,
                        cached_exe=cached_exe,
                        instance_handle=target_handle,
                        multi_mgr=multi_mgr,
                        account_mgr=account_mgr,
                    )
                    if exe_path and not cached_exe:
                        cached_exe = exe_path

                    home = target_handle.codex_home

                    def roots_for(base):
                        matches = [p for p in load_codex_local_projects(base) if project_key(p.name) == proj_key]
                        return {os.path.normcase(os.path.normpath(p)) for p in matches[0].roots} if len(matches) == 1 else set()

                    def binding_issue():
                        if self._is_stopped():
                            raise TaskStoppedError()
                        if self._snapshot_queue_items() != q_items:
                            return "队列已变更，需要重新调度"
                        if best_usable:
                            if best_usable.account_id in self._hidden_ids:
                                return "指定账号已隐藏"
                            if backend == "native" and account_mgr.get_bound_account_id(home) != best_usable.account_id:
                                return "实例绑定账号与调度账号不一致"
                            if backend == "cockpit" and relay.get_codex_status().get("boundAccountId") != best_usable.account_id:
                                return "Cockpit 返回的绑定账号与调度账号不一致"
                        pids = multi_mgr.find_running_instance_pids(target_handle, for_window=True)
                        if int(win.ProcessId) not in pids:
                            return "窗口进程不属于目标实例"
                        if not target_handle.is_default:
                            roots = roots_for(home)
                            if not roots or roots != roots_for(account_mgr.default_codex_home):
                                return "隔离实例与默认实例的项目目录不一致或不唯一"
                        if self._is_stopped() or self._snapshot_queue_items() != q_items:
                            return "任务已停止或队列已变更"
                        return ""

                    self._dispatch_guard = lambda: not binding_issue() and self._foreground(win)
                    expected_id = "" if create_fresh_chat else history_id(home, item_project, item_thread)
                    issue = self._prepare_destination(
                        win, item_project, item_thread, home, create_fresh_chat, binding_issue, expected_id)
                    if issue:
                        outcome = SendOutcome("target_mismatch", issue)
                    else:
                        effective_cfg = replace(
                            cfg,
                            target_project=item_project,
                            target_thread_keyword="" if create_fresh_chat else item_thread,
                        )
                        outcome = self._send_instruction_once(
                            win=win,
                            prompt_text=prompt_to_use,
                            keep_existing_if_present=(completed_cycles == 0 and cfg.keep_existing_first and not create_fresh_chat),
                            cfg=effective_cfg,
                            keeper=keeper,
                            step_label=stage_name,
                            single_line_bias=(completed_cycles > 0 and not create_fresh_chat),
                            codex_home=(target_handle.codex_home if target_handle is not None else None),
                        )
                except TaskStoppedError:
                    raise
                except InstanceWindowError as exc:
                    if self._submission_pending:
                        raise RuntimeError("提交阶段窗口归属变化，请核对会话，队列已保留") from exc
                    outcome = SendOutcome("window_wait", str(exc))
                except Exception as exc:
                    self.log(f"[{stage_name}] 执行异常: {exc}", "ERROR")
                    outcome = (SendOutcome("uncertain", "提交阶段出现异常，请核对会话，队列已保留")
                               if self._submission_pending else SendOutcome("not_submitted", str(exc)))

                # ------------------------------------------------------------
                # 第 4 步：精准出队或短/指数退避
                # ------------------------------------------------------------
                if outcome.status in ("target_mismatch", "window_wait"):
                    if self._snapshot_queue_items() != q_items:
                        self.log(f"[{stage_name}] 队列已更新，取消此次输入并重新调度。", "INFO")
                        continue
                    delay = 15 if outcome.status == "window_wait" else 12
                    self.log(f"[{stage_name}] {outcome.detail}，禁止发送，保留队列，{delay} 秒后重新定位。", "WARN")
                    retry_until[proj_key] = time.monotonic() + delay
                    if not cfg.multi_account_parallel:
                        self._wait_until(datetime.now() + timedelta(seconds=delay), keeper,
                                         phase="等待窗口就绪" if outcome.status == "window_wait" else "目标未确认，禁止发送",
                                         break_on_queue_change=True)
                    continue
                if outcome.status == "uncertain":
                    raise RuntimeError(outcome.detail)
                if outcome.status == "confirmed":
                    sent, remaining = self._pop_item_matching(
                        dispatch_item, preferred_index=dispatch_idx, continue_after_first=chat_mode == "new_once")
                    if sent is None:
                        raise RuntimeError("发送已确认，但队列条目已变化；未扣次数，请核对后再运行")
                    completed_cycles += 1
                    now_mono = time.monotonic()
                    last_send_monotonic = now_mono
                    last_send_by_project[proj_key] = now_mono
                    error_until.pop(proj_key, None)
                    locate_fail_streak = 0
                    consecutive_failures = 0

                    status_updates: dict[str, Any] = {
                        "completed_cycles": completed_cycles,
                        "prompt_queue": remaining,
                        "is_working": (outcome.status == "confirmed"),
                    }
                    if chat_mode == "new_once" and create_fresh_chat:
                        chat_mode = "continue"
                        status_updates["chat_mode"] = "continue"

                    repeat_note = "无限循环，保留原位" if sent.repeat_count == 0 else (
                        f"还需发送 {sent.repeat_count - 1} 次" if sent.repeat_count > 1 else "已出队")
                    self.log(
                        f"已发送 [{item_project}]，{repeat_note}（队列 {len(remaining)} 条）。",
                        "SUCCESS",
                    )
                    self.emit_status(**status_updates)
                    if head_once:
                        self.emit_status(phase="队首已确认一次", next_target=None)
                        return 0

                    if not remaining:
                        self.log(f"队列中全部 {completed_cycles} 条指令均已发送完毕，任务自动停止！", "SUCCESS")
                        self.emit_status(
                            phase="队列已全部发送完成",
                            next_target=None,
                            completed_cycles=completed_cycles,
                            prompt_queue=[],
                        )
                        return 0

                    self._sleep(6.0, break_on_refresh=True, break_on_queue_change=True)

                elif outcome.status == "already_working":
                    locate_fail_streak = 0
                    self._sleep(max(15, int(cfg.work_poll_sec)), break_on_refresh=True, break_on_queue_change=True)

                elif outcome.status == "quota_blocked":
                    locate_fail_streak = 0
                    wait_sec = max(60, min(min_cd, 120))
                    self.log(f"界面显示额度已用完，{wait_sec}s 后重新刷新所有账号余额...", "WARN")
                    self._wait_until(
                        datetime.now() + timedelta(seconds=wait_sec),
                        keeper,
                        phase="界面额度受限，等待重刷账号",
                        break_on_refresh=True,
                        break_on_queue_change=True,
                    )

                elif outcome.status == "locate_failed":
                    locate_fail_streak += 1
                    inst_home = target_handle.codex_home if target_handle is not None else None
                    work_check = get_codex_work_status(item_project, item_thread, codex_dir=inst_home, scope="any")
                    _, retry_sec = compute_locate_retry_plan(locate_fail_streak, work_check.is_working)
                    self.log(
                        f"输入框定位失败（第 {locate_fail_streak} 次，{outcome.detail}），"
                        f"保留任务和已有窗口，{retry_sec} 秒后重试。",
                        "WARN",
                    )
                    self._wait_until(
                        datetime.now() + timedelta(seconds=retry_sec),
                        keeper,
                        phase=f"输入框定位重试（第{locate_fail_streak}次）",
                        detail=outcome.detail or "等待重新定位输入框",
                        break_on_refresh=True,
                        break_on_queue_change=True,
                    )

                else:
                    locate_fail_streak = 0
                    consecutive_failures += 1
                    backoff_sec = min(900, max(min_cd, 180) * (2 ** min(consecutive_failures - 1, 3)))
                    backoff_target = datetime.now() + timedelta(seconds=backoff_sec)
                    self.log(
                        f"防卡死保护（连续第 {consecutive_failures} 次未发送，队首保留未出队）："
                        f"将静默退避冷却 {backoff_sec // 60} 分 {backoff_sec % 60} 秒至 {backoff_target.strftime('%H:%M:%S')} 再试"
                        f"（网络恢复后可随时点「刷新」立即重试）。",
                        "WARN",
                    )
                    self._wait_until(
                        backoff_target,
                        keeper,
                        phase=f"防卡死退避冷却（第{consecutive_failures}次未发送）",
                        detail=outcome.detail or "避免网络卡死反复发送",
                        break_on_refresh=True,
                        break_on_queue_change=True,
                    )
