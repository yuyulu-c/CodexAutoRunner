#!/usr/bin/env python3
"""
Codex 智能切号续跑客户端 (极简樱花粉白 · 手势与圆形花瓣菜单版)

交互方式（所有详细说明仅输出到下方运行日志）：
  - 顶部主控区仅保留 3 个动画按钮：「开始/停止」（合并切换）、「刷新」（旋转动效）、「更多」（弹出五瓣圆形菜单：自检/预览/设置/目录/托盘）。
  - 账号表：双击切换默认账号，右键刷新/管理。
  - 队列区：项目/会话下拉（右键刷新本地项目）+ 弹性滑块模式选择（续旧/首新/每新）；
            双击队列项弹窗编辑，拖拽上下排序，Delete 删除，右键更多操作；
            预设下拉菜单一键套用/存删预设，圆形次数球左键循环/滚轮调数，入队左键加队尾、右键插队首。
  - 日志区：双击或右键可清空/复制/打开目录。
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Optional

# SYSTEM_DPI_AWARE (1)：高分屏原生清晰，切屏/串流平滑缩放
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("CodexAutoRunner.Client.1")
except Exception:
    pass

from PIL import Image, ImageTk

IS_FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
if (not IS_FROZEN) and str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from codex_account_manager import NativeAccountManager, _atomic_write_json, redact_secrets
from codex_core import (
    CodexAutomationRunner,
    InspectReport,
    QueueItem,
    RunConfig,
    TaskStoppedError,
    clamp_quota_pct,
    format_delay_brief,
    format_quota_cond_brief,
    normalize_queue_item,
    normalize_repeat_count,
)
from codex_multi_instance import CodexMultiInstanceManager
from github_updater import (
    APP_VERSION,
    DEFAULT_GITHUB_REPO,
    UpdateCheckResult,
    apply_downloaded_update,
    check_github_update,
    download_update_asset,
    validate_url,
)
from relayshift_bridge import (
    DEFAULT_RELAYSHIFT_DIR,
    CodexAccountInfo,
    LocalCodexProject,
    get_codex_work_status,
    load_codex_local_projects,
    sort_accounts_by_priority,
)
from sakura_widgets import (
    FONT_FAMILY,
    PALETTE,
    SakuraAnimatedButton,
    SakuraCountOrb,
    SakuraRadialMenu,
    SakuraSegmentedPill,
)
from win_tray import SystemTrayIcon

CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "run.log"
DEBUG_IMG_PATH = APP_DIR / "codex_inspect_debug.png"
ICON_PATH = (APP_DIR / "app_icon.ico") if (APP_DIR / "app_icon.ico").is_file() else (RESOURCE_DIR / "app_icon.ico")
AUTOSTART_ONCE_PATH = APP_DIR / "_autostart_once"

CHAT_MODE_PILLS: list[tuple[str, str]] = [
    ("continue", "续旧"),
    ("new_once", "首新"),
    ("new_always", "每新"),
]

CHAT_MODE_LOG_DESC = {
    "continue": "续旧：在目标项目已有会话中继续发送",
    "new_once": "首新：队首第 1 条在目标项目新建完全新对话，后续在该新对话中续跑",
    "new_always": "每新：队列中每一条都在目标项目新建独立空白对话",
}

DEFAULT_PROMPT_PRESETS: list[dict[str, str]] = [
    {"name": "继续完成剩余部分", "text": "继续完成剩余部分, 不用向我确认"},
    {"name": "继续之前未完成的工作", "text": "继续之前未完成的工作"},
    {"name": "继续开发(读文档)", "text": "先阅读 AGENTS.md 和 HANDOFF.md，继续未完成的工作"},
    {"name": "修复Bug并继续任务", "text": "排查并修复当前发现的问题与报错，完成后继续剩余开发任务，无需等我确认"},
    {"name": "自测回归并完善", "text": "对当前功能执行全面编译、回归测试与边界检查，修复发现的问题后继续完善剩余部分"},
]

DELAY_PRESET_CHOICES: list[tuple[str, int]] = [
    ("5分钟", 300),
    ("15分钟", 900),
    ("30分钟", 1800),
    ("1小时", 3600),
    ("2小时", 7200),
]


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def apply_pink_titlebar(win: tk.Tk | tk.Toplevel) -> None:
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        dark_off = ctypes.c_int(0)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(dark_off), ctypes.sizeof(dark_off)
            )
        caption_bgr = ctypes.c_int(0x00F8F5FF)  # #FFF5F8
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 35, ctypes.byref(caption_bgr), ctypes.sizeof(caption_bgr)
        )
        text_bgr = ctypes.c_int(0x003E1A63)  # #631A3E
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 36, ctypes.byref(text_bgr), ctypes.sizeof(text_bgr)
        )
    except Exception:
        pass


def get_system_dpi() -> int:
    try:
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
        if 72 <= dpi <= 384:
            return dpi
    except Exception:
        pass
    return 96


def get_work_area() -> tuple[int, int, int, int]:
    rect = _RECT()
    try:
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            if rect.right > rect.left and rect.bottom > rect.top:
                return rect.left, rect.top, rect.right, rect.bottom
    except Exception:
        pass
    return 0, 0, 1920, 1040


def apply_window_icon(win: tk.Tk | tk.Toplevel) -> Optional[ImageTk.PhotoImage]:
    if not ICON_PATH.is_file():
        return None
    try:
        win.iconbitmap(default=str(ICON_PATH))
    except Exception:
        try:
            win.iconbitmap(str(ICON_PATH))
        except Exception:
            pass
    try:
        im = Image.open(ICON_PATH).resize((64, 64), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(im)
        win.iconphoto(True, photo)
        return photo
    except Exception:
        return None


class CodexClientApp:
    def __init__(self, root: tk.Tk, auto_start: bool = False) -> None:
        self.root = root
        self.root.withdraw()
        self.root.title("Codex 自动续跑")
        self.root.configure(bg=PALETTE["bg"])

        self.dpi = get_system_dpi()
        self.dpi_scale = max(1.0, min(2.5, self.dpi / 96.0))
        try:
            self.root.tk.call("tk", "scaling", self.dpi / 72.0)
        except Exception:
            pass

        self._icon_photo = apply_window_icon(self.root)

        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.active_runner: Optional[CodexAutomationRunner] = None
        self._receipt_revision = 0
        self.worker_thread: Optional[threading.Thread] = None
        self.is_running = False
        self.is_busy_op = False
        self._updating = False
        self._in_tray = False
        self._tray_balloon_shown = False
        self._was_zoomed_before_tray = False
        self.preview_photo: Optional[ImageTk.PhotoImage] = None

        self._next_target: Optional[datetime] = None
        self._completed_cycles = 0
        self._is_codex_working: Optional[bool] = None
        self._work_badge_check = 0.0
        self._local_projects: list[LocalCodexProject] = []
        self._detected_projects: list[str] = []
        self._hidden_account_ids: set[str] = set()
        self._account_priority_order: list[str] = []
        self._last_accounts: list[CodexAccountInfo] = []
        self._visible_account_ids: list[str] = []
        self._row_account_map: dict[str, tuple[str, str]] = {}
        self._acc_press_id: Optional[str] = None
        self._prompt_queue: list[dict[str, Any]] = []
        self._prompt_presets: list[dict[str, str]] = [dict(p) for p in DEFAULT_PROMPT_PRESETS]
        self._editor_seed_text: str = "继续完成剩余部分, 不用向我确认"
        self._chat_mode: str = "continue"

        # 账号与队列拖拽排序状态
        self._acc_drag_idx: Optional[int] = None
        self._acc_drag_start_y: int = 0
        self._acc_drag_moved: bool = False
        self._drag_idx: Optional[int] = None
        self._drag_start_y: int = 0
        self._drag_moved: bool = False

        self._setup_styles()
        self._init_vars()
        self._load_config()
        self._build_ui()
        self._refresh_queue_tree()
        self._reload_local_projects(silent=True)
        self._fit_and_center_window()
        apply_pink_titlebar(self.root)
        self.root.deiconify()

        self.radial_menu = SakuraRadialMenu(
            self.root,
            items=[
                ("🔍", "自检", self._start_inspect),
                ("🖼", "预览", self._open_preview_window),
                ("⬆", "更新", self._open_update_dialog),
                ("⚙", "设置", self._open_settings_dialog),
                ("📂", "目录", self._open_app_dir),
                ("📌", "托盘", lambda: self._hide_to_tray(show_tip=True)),
            ],
            dpi_scale=self.dpi_scale,
        )

        self.account_mgr = NativeAccountManager()
        self.multi_mgr = CodexMultiInstanceManager()
        self._oauth_busy = False
        self._update_dialog: Optional[tk.Toplevel] = None

        self.tray = SystemTrayIcon(
            icon_path=ICON_PATH,
            tooltip="Codex 自动续跑 | 待机",
            on_show=lambda: self.events.put(("tray_show", None)),
            on_toggle_run=lambda: self.events.put(("tray_toggle_run", None)),
            on_refresh_now=lambda: self.events.put(("tray_refresh_now", None)),
            on_exit=lambda: self.events.put(("tray_exit", None)),
            is_running_getter=lambda: self.is_running,
        )
        self.tray_ready = self.tray.start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(250, self._poll_events)

        work_st = get_codex_work_status(self.var_target_project.get().strip(), self.var_thread_kw.get().strip())
        self._set_work_badge(work_st.is_working, work_st.uncertain)
        self._append_log(
            "INFO",
            f"[{datetime.now().strftime('%H:%M:%S')}] 就绪（DPI={int(self.dpi_scale*100)}%，项目 {len(self._local_projects)} 个，Codex 全局{work_st.label}，{CHAT_MODE_LOG_DESC.get(self._chat_mode, '')}）。",
        )
        self._append_log(
            "INFO",
            f"[{datetime.now().strftime('%H:%M:%S')}] 操作指引：双击账号=切换默认账号｜拖拽/右键账号=调优先级/管理｜双击队列=编辑/设额度条件｜拖拽队列=排序｜Del=删除｜空框点入队/右键队列/预设=插延时｜右键入队=插队首｜滚轮次数球=调次数｜「更多」打开圆形菜单。",
        )

        should_autostart = auto_start
        if AUTOSTART_ONCE_PATH.is_file():
            should_autostart = True
            try:
                AUTOSTART_ONCE_PATH.unlink()
            except Exception:
                pass

        if should_autostart:
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 正在自动恢复运行智能监测任务...")
            self.root.after(600, self._start_task)
        else:
            self._refresh_accounts_async(refresh_online=False)

        self.root.after(350, self._show_startup_update)

    def _s(self, px: int) -> int:
        return max(1, int(round(px * self.dpi_scale)))

    def _fit_and_center_window(self) -> None:
        self.root.update_idletasks()
        wl, wt, wr, wb = get_work_area()
        work_w = max(800, wr - wl)
        work_h = max(600, wb - wt)

        req_w = self.root.winfo_reqwidth()
        req_h = self.root.winfo_reqheight()

        target_w = min(int(work_w * 0.86), max(self._s(880), req_w + self._s(20)))
        target_h = min(int(work_h * 0.86), max(self._s(740), req_h + self._s(140)))

        min_w = min(target_w, self._s(760))
        min_h = min(target_h, self._s(580))
        self.root.minsize(min_w, min_h)

        x = wl + max(12, (work_w - target_w) // 2)
        y = wt + max(12, (work_h - target_h) // 2)
        self.root.geometry(f"{target_w}x{target_h}+{x}+{y}")

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure(
            "Sakura.TCombobox",
            fieldbackground=PALETTE["input_bg"],
            background=PALETTE["soft_btn"],
            foreground=PALETTE["fg"],
            arrowcolor=PALETTE["title"],
            bordercolor=PALETTE["card_border"],
            lightcolor=PALETTE["card_border"],
            darkcolor=PALETTE["card_border"],
            padding=4,
        )
        style.map(
            "Sakura.TCombobox",
            fieldbackground=[("readonly", PALETTE["input_bg"]), ("!readonly", PALETTE["input_bg"])],
            foreground=[("readonly", PALETTE["fg"]), ("!readonly", PALETTE["fg"])],
            selectbackground=[("readonly", PALETTE["tint"])],
            selectforeground=[("readonly", PALETTE["title"])],
        )

        style.configure(
            "Sakura.Treeview",
            background=PALETTE["card"],
            foreground=PALETTE["fg"],
            fieldbackground=PALETTE["card"],
            bordercolor=PALETTE["card_border"],
            borderwidth=0,
            rowheight=self._s(30),
            font=(FONT_FAMILY, 9),
        )
        style.configure(
            "Sakura.Treeview.Heading",
            background=PALETTE["tint"],
            foreground=PALETTE["title"],
            relief="flat",
            borderwidth=0,
            font=(FONT_FAMILY, 9, "bold"),
        )
        style.map("Sakura.Treeview.Heading", background=[("active", PALETTE["tint_deep"])])
        style.map(
            "Sakura.Treeview",
            background=[("selected", PALETTE["tint"])],
            foreground=[("selected", PALETTE["title"])],
        )

    def _init_vars(self) -> None:
        d = RunConfig()
        self.var_account_backend = tk.StringVar(value=d.account_backend)
        self.var_use_relayshift = tk.BooleanVar(value=d.use_relayshift)
        self.var_multi_parallel = tk.BooleanVar(value=d.multi_account_parallel)
        self.var_max_instances = tk.StringVar(value=str(d.max_parallel_instances))
        self.var_github_repo = tk.StringVar(value=d.github_repo)
        self.var_auto_check_update = tk.BooleanVar(value=d.auto_check_update)
        self.var_relayshift_dir = tk.StringVar(value=d.relayshift_dir)
        self.var_work_poll_sec = tk.StringVar(value=str(d.work_poll_sec))
        self.var_exhausted_recheck_h = tk.StringVar(value=str(d.exhausted_recheck_hours))
        self.var_reset_buffer = tk.StringVar(value=str(d.reset_buffer_sec))
        self.var_auto_hide_expired = tk.BooleanVar(value=d.auto_hide_expired_accounts)

        self.var_target_project = tk.StringVar(value=d.target_project)
        self.var_thread_kw = tk.StringVar(value=d.target_thread_keyword)
        self.var_target_account = tk.StringVar(value="自动(优先)")
        self._chat_mode = d.chat_mode

        self.var_min_cooldown = tk.StringVar(value=str(d.min_send_cooldown_sec))
        self.var_send_key = tk.StringVar(value=d.send_key)
        self.var_wait_quota = tk.BooleanVar(value=d.wait_quota_banner)
        self.var_window_kw = tk.StringVar(value=d.window_keyword)
        self.var_close_to_tray = tk.BooleanVar(value=True)
        self._prompt_queue = [
            QueueItem(text=t, project=d.target_project, thread=d.target_thread_keyword, new_chat=False).to_dict()
            for t in d.prompt_queue
        ]
        self._editor_seed_text = d.second_prompt

    def _load_config(self) -> None:
        if not CONFIG_PATH.is_file():
            return
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        except Exception:
            return
        self.var_account_backend.set(str(data.get("account_backend", "native") or "native"))
        self.var_use_relayshift.set(bool(data.get("use_relayshift", True)))
        self.var_multi_parallel.set(bool(data.get("multi_account_parallel", True)))
        self.var_max_instances.set(str(data.get("max_parallel_instances", 3)))
        self.var_github_repo.set(str(data.get("github_repo", DEFAULT_GITHUB_REPO) or DEFAULT_GITHUB_REPO).strip())
        self.var_auto_check_update.set(bool(data.get("auto_check_update", True)))
        saved_dir = str(data.get("relayshift_dir", self.var_relayshift_dir.get())).strip()
        if not saved_dir or (not Path(saved_dir).exists() and Path(DEFAULT_RELAYSHIFT_DIR).exists()):
            saved_dir = DEFAULT_RELAYSHIFT_DIR
        self.var_relayshift_dir.set(saved_dir)
        self.var_work_poll_sec.set(str(data.get("work_poll_sec", "45")))
        self.var_exhausted_recheck_h.set(str(data.get("exhausted_recheck_hours", "2.5")))
        self.var_reset_buffer.set(str(data.get("reset_buffer_sec", "45")))
        self.var_auto_hide_expired.set(bool(data.get("auto_hide_expired_accounts", True)))

        self.var_target_project.set(str(data.get("target_project", self.var_target_project.get())))
        self.var_thread_kw.set(str(data.get("target_thread_keyword", "")))
        saved_mode = str(data.get("chat_mode", "continue"))
        self._chat_mode = saved_mode if saved_mode in ("continue", "new_once", "new_always") else "continue"

        self.var_min_cooldown.set(str(data.get("min_send_cooldown_sec", "180")))
        self.var_send_key.set(str(data.get("send_key", "auto")))
        self.var_wait_quota.set(bool(data.get("wait_quota_banner", True)))
        self.var_window_kw.set(str(data.get("window_keyword", "")))
        self.var_close_to_tray.set(bool(data.get("close_to_tray", True)))

        hidden = data.get("hidden_account_ids")
        if isinstance(hidden, list):
            self._hidden_account_ids = {str(x) for x in hidden if x}

        raw_prio = data.get("account_priority_order")
        if isinstance(raw_prio, list):
            seen_p: set[str] = set()
            self._account_priority_order = []
            for x in raw_prio:
                aid = str(x or "").strip()
                if aid and aid not in seen_p:
                    seen_p.add(aid)
                    self._account_priority_order.append(aid)

        raw_q = data.get("prompt_queue")
        def_proj = self.var_target_project.get().strip()
        def_th = self.var_thread_kw.get().strip()
        if isinstance(raw_q, list):
            parsed_q: list[dict[str, Any]] = []
            for idx, item in enumerate(raw_q):
                def_nc = (self._chat_mode == "new_always") or (self._chat_mode == "new_once" and idx == 0)
                qi = normalize_queue_item(item, default_project=def_proj, default_thread=def_th, default_new_chat=def_nc)
                if qi is not None:
                    parsed_q.append(qi.to_dict())
            self._prompt_queue = parsed_q
        else:
            migrated: list[dict[str, Any]] = []
            fp = str(data.get("first_prompt", "")).strip()
            sp = str(data.get("second_prompt", "")).strip()
            if bool(data.get("first_prompt_pending", False)) and fp:
                migrated.append(QueueItem(text=fp, project=def_proj, thread=def_th, new_chat=False).to_dict())
            if sp:
                migrated.append(QueueItem(text=sp, project=def_proj, thread=def_th, new_chat=False).to_dict())
            elif fp and not migrated:
                migrated.append(QueueItem(text=fp, project=def_proj, thread=def_th, new_chat=False).to_dict())
            self._prompt_queue = migrated

        editor_seed = str(data.get("editor_draft", "") or data.get("second_prompt", "")).strip()
        if editor_seed:
            self._editor_seed_text = editor_seed

        raw_presets = data.get("prompt_presets")
        if isinstance(raw_presets, list):
            parsed: list[dict[str, str]] = []
            for item in raw_presets:
                if isinstance(item, dict):
                    nm = str(item.get("name", "")).strip()
                    tx = str(item.get("text", "")).strip()
                    if nm and tx:
                        parsed.append({"name": nm, "text": tx})
            if parsed:
                self._prompt_presets = parsed

    def _collect_config(self, require_nonempty_queue: bool = False) -> RunConfig:
        def _safe_int(var: tk.StringVar, default: int, minimum: int) -> int:
            try:
                return max(minimum, int(float(var.get().strip())))
            except (ValueError, TypeError):
                return default

        def _safe_float(var: tk.StringVar, default: float, minimum: float) -> float:
            try:
                return max(minimum, float(var.get().strip()))
            except (ValueError, TypeError):
                return default

        work_poll = _safe_int(self.var_work_poll_sec, 45, 15)
        recheck_h = _safe_float(self.var_exhausted_recheck_h, 2.5, 0.0)
        reset_buf = _safe_int(self.var_reset_buffer, 45, 10)
        min_cd = _safe_int(self.var_min_cooldown, 180, 30)

        cleaned_q: list[dict[str, Any]] = []
        for raw in self._prompt_queue:
            qi = normalize_queue_item(
                raw,
                default_project=self.var_target_project.get().strip(),
                default_thread=self.var_thread_kw.get().strip(),
            )
            if qi is not None:
                cleaned_q.append(qi.to_dict())
        if require_nonempty_queue and not cleaned_q:
            raise ValueError("待发送队列为空，请先输入内容或插入延时项。")

        first_prompt_txt = next(
            (x.get("text", "") for x in cleaned_q if x.get("kind") != "wait" and x.get("text")),
            "",
        )
        last_prompt_txt = next(
            (x.get("text", "") for x in reversed(cleaned_q) if x.get("kind") != "wait" and x.get("text")),
            "继续完成剩余部分, 不用向我确认",
        )

        return RunConfig(
            account_backend=self.var_account_backend.get().strip() or "native",
            use_relayshift=self.var_use_relayshift.get(),
            multi_account_parallel=self.var_multi_parallel.get(),
            max_parallel_instances=_safe_int(self.var_max_instances, 3, 1),
            github_repo=self.var_github_repo.get().strip() or DEFAULT_GITHUB_REPO,
            auto_check_update=self.var_auto_check_update.get(),
            relayshift_dir=self.var_relayshift_dir.get().strip(),
            work_poll_sec=work_poll,
            exhausted_recheck_hours=recheck_h,
            reset_buffer_sec=reset_buf,
            target_project=self.var_target_project.get().strip(),
            target_thread_keyword=self.var_thread_kw.get().strip(),
            chat_mode=self._current_chat_mode(),
            prompt_queue=cleaned_q,
            first_prompt_pending=False,
            keep_existing_first=False,
            first_prompt=first_prompt_txt,
            second_prompt=self._get_editor_text() or last_prompt_txt,
            max_cycles=0,
            send_key=self.var_send_key.get().strip() or "auto",
            wait_quota_banner=self.var_wait_quota.get(),
            min_send_cooldown_sec=min_cd,
            window_keyword=self.var_window_kw.get().strip(),
            auto_hide_expired_accounts=self.var_auto_hide_expired.get(),
            hidden_account_ids=sorted(self._hidden_account_ids),
            account_priority_order=list(self._account_priority_order),
        )

    def _get_editor_text(self) -> str:
        if not hasattr(self, "txt_queue_editor"):
            return self._editor_seed_text
        return self.txt_queue_editor.get("1.0", "end").strip()

    def _save_config(self, cfg: Optional[RunConfig] = None) -> bool:
        try:
            if cfg is None:
                cfg = self._collect_config(require_nonempty_queue=False)
            payload = asdict(cfg)
            payload["close_to_tray"] = self.var_close_to_tray.get()
            payload["hidden_account_ids"] = sorted(self._hidden_account_ids)
            payload["account_priority_order"] = list(self._account_priority_order)
            payload["prompt_queue"] = list(cfg.prompt_queue)
            payload["prompt_presets"] = [
                {"name": p["name"], "text": p["text"]}
                for p in self._prompt_presets
                if p.get("name") and p.get("text")
            ]
            payload["editor_draft"] = self._get_editor_text()
            if CONFIG_PATH.is_file():
                previous = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                if not isinstance(previous, dict):
                    return False
                payload = {**previous, **payload}
            _atomic_write_json(CONFIG_PATH, payload)
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 极简粉白卡片与徽章构建
    # ------------------------------------------------------------------
    def _make_card(self, parent: tk.Widget, fill: str = "x", expand: bool = False, pady_bottom: int = 10) -> tk.Frame:
        shadow = tk.Frame(parent, bg=PALETTE["card_shadow"], padx=0, pady=0)
        shadow.pack(fill=fill, expand=expand, pady=(0, pady_bottom))
        border = tk.Frame(shadow, bg=PALETTE["card_border"], padx=1, pady=1)
        border.pack(fill="both", expand=True, pady=(0, 2))
        inner = tk.Frame(border, bg=PALETTE["card"], padx=14, pady=10)
        inner.pack(fill="both", expand=True)
        return inner

    def _make_pill_tag(self, parent: tk.Widget, text: str, bg: str = PALETTE["tint"], fg: str = PALETTE["title"]) -> tk.Label:
        return tk.Label(
            parent,
            text=text,
            bg=bg,
            fg=fg,
            font=(FONT_FAMILY, 8, "bold"),
            padx=9,
            pady=2,
        )

    def _make_menu(self) -> tk.Menu:
        return tk.Menu(
            self.root,
            tearoff=0,
            bg=PALETTE["card"],
            fg=PALETTE["fg"],
            activebackground=PALETTE["tint"],
            activeforeground=PALETTE["title"],
            bd=1,
            relief="solid",
            font=(FONT_FAMILY, 9),
        )

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=PALETTE["bg"], padx=16, pady=12)
        container.pack(fill="both", expand=True)

        # --------------------------------------------------------------
        # 顶栏卡片：品牌徽标 + 状态胶囊 + 3枚动画主控按钮 + 倒计时
        # --------------------------------------------------------------
        hdr_card = self._make_card(container, pady_bottom=10)
        hdr_row = tk.Frame(hdr_card, bg=PALETTE["card"])
        hdr_row.pack(fill="x")
        hdr_card.bind("<Button-3>", lambda e: self.radial_menu.open_at_point(e.x_root, e.y_root))
        hdr_row.bind("<Button-3>", lambda e: self.radial_menu.open_at_point(e.x_root, e.y_root))

        # 左侧：极简标题与状态胶囊
        left_box = tk.Frame(hdr_row, bg=PALETTE["card"])
        left_box.pack(side="left", fill="y")

        brand_row = tk.Frame(left_box, bg=PALETTE["card"])
        brand_row.pack(anchor="w")
        tk.Label(
            brand_row,
            text="✿ Codex",
            bg=PALETTE["card"],
            fg=PALETTE["title"],
            font=(FONT_FAMILY, 13, "bold"),
        ).pack(side="left")

        self.lbl_work_badge = self._make_pill_tag(brand_row, "检测中")
        self.lbl_work_badge.pack(side="left", padx=(8, 0))

        self.lbl_phase_pill = self._make_pill_tag(brand_row, "待机", bg=PALETTE["input_bg"], fg=PALETTE["muted"])
        self.lbl_phase_pill.pack(side="left", padx=(6, 0))

        # 中间主控按钮组：仅 3 个带专属动画的胶囊/正圆控件
        ctrl_row = tk.Frame(left_box, bg=PALETTE["card"])
        ctrl_row.pack(anchor="w", pady=(6, 0))

        self.btn_toggle_run = SakuraAnimatedButton(
            ctrl_row,
            text="开始",
            icon="▶",
            command=self._on_toggle_run,
            kind="primary",
            shape="pill",
            anim_style="power",
            width=self._s(96),
            height=self._s(34),
            font_size=10,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.btn_toggle_run.pack(side="left", padx=(0, 4))

        self.btn_refresh = SakuraAnimatedButton(
            ctrl_row,
            text="刷新",
            command=self._on_refresh_now_click,
            kind="soft",
            shape="pill",
            anim_style="spin",
            width=self._s(82),
            height=self._s(34),
            font_size=9,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.btn_refresh.pack(side="left", padx=(0, 4))

        self.btn_radial = SakuraAnimatedButton(
            ctrl_row,
            text="更多",
            command=self._toggle_radial_menu,
            right_command=self._open_settings_dialog,
            kind="soft",
            shape="pill",
            anim_style="bloom",
            width=self._s(84),
            height=self._s(34),
            font_size=9,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.btn_radial.pack(side="left")

        # 右侧：极简倒计时 + 计数胶囊
        right_box = tk.Frame(hdr_row, bg=PALETTE["card"])
        right_box.pack(side="right", fill="y")

        self.lbl_countdown = tk.Label(
            right_box,
            text="--:--:--",
            bg=PALETTE["card"],
            fg=PALETTE["accent"],
            font=("Consolas", 20, "bold"),
        )
        self.lbl_countdown.pack(anchor="e")

        self.lbl_counter_pill = self._make_pill_tag(
            right_box,
            f"余 {len(self._prompt_queue)} · 已 0",
            bg=PALETTE["tint"],
            fg=PALETTE["soft_fg"],
        )
        self.lbl_counter_pill.pack(anchor="e", pady=(2, 0))

        # --------------------------------------------------------------
        # 卡片 1：账号表（双击切号，右键刷新/管理）
        # --------------------------------------------------------------
        c1 = self._make_card(container, pady_bottom=10)

        acc_top = tk.Frame(c1, bg=PALETTE["card"])
        acc_top.pack(fill="x", pady=(0, 6))
        self.lbl_acc_tag = self._make_pill_tag(acc_top, "账号")
        self.lbl_acc_tag.pack(side="left")

        self.btn_add_account = SakuraAnimatedButton(
            acc_top,
            text="账号",
            icon="＋",
            command=self._start_oauth_login,
            right_command=self._open_import_account_menu,
            kind="soft",
            shape="pill",
            anim_style="drop",
            width=self._s(64),
            height=self._s(24),
            font_size=8,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.btn_add_account.pack(side="right")

        tree_wrap = tk.Frame(c1, bg=PALETTE["card_border"], padx=1, pady=1)
        tree_wrap.pack(fill="x")
        cols = ("prio", "email", "bound", "hourly", "weekly", "status", "reset")
        self.tree_accounts = ttk.Treeview(
            tree_wrap, columns=cols, show="headings", height=3, style="Sakura.Treeview", selectmode="browse"
        )
        headers = [
            ("prio", "优先", self._s(52), "center"),
            ("email", "邮箱", self._s(210), "w"),
            ("bound", "当前", self._s(54), "center"),
            ("hourly", "5h", self._s(62), "center"),
            ("weekly", "周额", self._s(62), "center"),
            ("status", "状态", self._s(94), "center"),
            ("reset", "重置", self._s(132), "center"),
        ]
        for cid, text, width, anchor in headers:
            self.tree_accounts.heading(cid, text=text)
            self.tree_accounts.column(cid, width=width, anchor=anchor, stretch=(cid == "email"))
        self.tree_accounts.pack(fill="x")
        self.tree_accounts.tag_configure("usable", foreground=PALETTE["success"])
        self.tree_accounts.tag_configure("exhausted", foreground=PALETTE["warn"])
        self.tree_accounts.tag_configure("invalid", foreground=PALETTE["error"])
        self.tree_accounts.bind("<Double-1>", self._on_account_double_click)
        self.tree_accounts.bind("<Button-3>", self._on_account_right_click)
        self.tree_accounts.bind("<ButtonPress-1>", self._on_account_drag_start)
        self.tree_accounts.bind("<B1-Motion>", self._on_account_drag_motion)
        self.tree_accounts.bind("<ButtonRelease-1>", self._on_account_drag_end)

        # --------------------------------------------------------------
        # 卡片 2：项目/模式滑块 + 待发送队列（双击编辑/拖拽排序/右键）+ 精简输入条
        # --------------------------------------------------------------
        c2 = self._make_card(container, pady_bottom=10)

        q_top = tk.Frame(c2, bg=PALETTE["card"])
        q_top.pack(fill="x", pady=(0, 8))

        self.lbl_queue_tag = self._make_pill_tag(q_top, "队列 0")
        self.lbl_queue_tag.pack(side="left", padx=(0, 8))

        self.cmb_project = ttk.Combobox(
            q_top,
            textvariable=self.var_target_project,
            values=self._detected_projects,
            width=15,
            style="Sakura.TCombobox",
        )
        self.cmb_project.pack(side="left", padx=(0, 6))
        self.cmb_project.bind("<<ComboboxSelected>>", self._on_project_selected)
        self.cmb_project.bind("<Button-3>", self._on_project_right_click)

        self.cmb_thread = ttk.Combobox(
            q_top,
            textvariable=self.var_thread_kw,
            values=(),
            width=16,
            style="Sakura.TCombobox",
        )
        self.cmb_thread.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.cmb_thread.bind("<Button-3>", self._on_thread_right_click)

        self.cmb_account = ttk.Combobox(
            q_top,
            textvariable=self.var_target_account,
            values=("自动(优先)",),
            state="readonly",
            width=13,
            style="Sakura.TCombobox",
        )
        self.cmb_account.pack(side="left", padx=(0, 8))

        self.mode_pill = SakuraSegmentedPill(
            q_top,
            options=CHAT_MODE_PILLS,
            initial_key=self._chat_mode,
            on_change=self._on_chat_mode_changed,
            width=self._s(186),
            height=self._s(30),
            font_size=9,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.mode_pill.pack(side="right")

        # 队列列表（支持双击编辑、鼠标拖拽排序、Delete 删除、右键全套操作）
        q_tree_outer = tk.Frame(c2, bg=PALETTE["card_border"], padx=1, pady=1)
        q_tree_outer.pack(fill="x", pady=(0, 8))
        q_tree_body = tk.Frame(q_tree_outer, bg=PALETTE["card"])
        q_tree_body.pack(fill="x")

        q_scroll = tk.Scrollbar(q_tree_body)
        q_scroll.pack(side="right", fill="y")

        self.tree_queue = ttk.Treeview(
            q_tree_body,
            columns=("idx", "project", "account", "mode", "content"),
            show="headings",
            height=4,
            style="Sakura.Treeview",
            yscrollcommand=q_scroll.set,
            selectmode="browse",
        )
        for cid, text, width, anchor in [
            ("idx", "#", self._s(48), "center"),
            ("project", "项目", self._s(108), "center"),
            ("account", "账号", self._s(92), "center"),
            ("mode", "模式", self._s(60), "center"),
            ("content", "内容", self._s(350), "w"),
        ]:
            self.tree_queue.heading(cid, text=text)
            self.tree_queue.column(cid, width=width, anchor=anchor, stretch=(cid == "content"))
        self.tree_queue.pack(side="left", fill="x", expand=True)
        q_scroll.config(command=self.tree_queue.yview)
        self.tree_queue.tag_configure("head", foreground=PALETTE["accent"])
        self.tree_queue.tag_configure("normal", foreground=PALETTE["fg"])
        self.tree_queue.tag_configure("wait", foreground="#8B5A8E", background="#FDF4FA")
        self.tree_queue.tag_configure("wait_head", foreground=PALETTE["accent"], background="#FDECF5")

        self.tree_queue.bind("<<TreeviewSelect>>", self._on_queue_select)
        self.tree_queue.bind("<Double-1>", self._on_queue_double_click)
        self.tree_queue.bind("<Button-3>", self._on_queue_right_click)
        self.tree_queue.bind("<ButtonPress-1>", self._on_queue_drag_start)
        self.tree_queue.bind("<B1-Motion>", self._on_queue_drag_motion)
        self.tree_queue.bind("<ButtonRelease-1>", self._on_queue_drag_end)
        self.tree_queue.bind("<Delete>", lambda _e: self._queue_delete_selected())
        self.tree_queue.bind("<BackSpace>", lambda _e: self._queue_delete_selected())

        # 精简单行输入栏：[预设▾] [输入框] [×1] [入队]
        composer = tk.Frame(c2, bg=PALETTE["card"])
        composer.pack(fill="x")

        self.btn_preset = SakuraAnimatedButton(
            composer,
            text="预设",
            icon="▾",
            command=self._open_preset_menu,
            right_command=self._save_current_as_preset,
            kind="soft",
            shape="pill",
            anim_style="drop",
            width=self._s(68),
            height=self._s(34),
            font_size=9,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.btn_preset.pack(side="left", padx=(0, 6))

        ed_wrap = tk.Frame(composer, bg=PALETTE["card_border"], padx=1, pady=1)
        ed_wrap.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.txt_queue_editor = tk.Text(
            ed_wrap,
            height=2,
            bg=PALETTE["input_bg"],
            fg=PALETTE["fg"],
            insertbackground=PALETTE["accent"],
            selectbackground=PALETTE["tint_deep"],
            selectforeground=PALETTE["title"],
            relief="flat",
            font=(FONT_FAMILY, 9),
            wrap="word",
            padx=8,
            pady=4,
        )
        self.txt_queue_editor.insert("1.0", self._editor_seed_text)
        self.txt_queue_editor.pack(fill="both", expand=True)
        self.txt_queue_editor.bind("<Control-Return>", self._on_editor_ctrl_enter)

        self.orb_count = SakuraCountOrb(
            composer,
            initial=1,
            on_change=self._on_count_orb_changed,
            on_double_click=self._prompt_exact_count,
            size=self._s(34),
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.orb_count.pack(side="left", padx=(0, 4))

        self.btn_enqueue = SakuraAnimatedButton(
            composer,
            text="入队",
            icon="＋",
            command=lambda: self._queue_add(to_head=False),
            right_command=lambda: self._queue_add(to_head=True),
            kind="primary",
            shape="pill",
            anim_style="slide_up",
            width=self._s(78),
            height=self._s(34),
            font_size=9,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        self.btn_enqueue.pack(side="left")

        # --------------------------------------------------------------
        # 卡片 3：运行日志（唯一详述区域；双击或右键清空/复制/目录）
        # --------------------------------------------------------------
        c3 = self._make_card(container, fill="both", expand=True, pady_bottom=0)

        log_top = tk.Frame(c3, bg=PALETTE["card"])
        log_top.pack(fill="x", pady=(0, 6))
        self._make_pill_tag(log_top, "日志").pack(side="left")

        log_wrap = tk.Frame(c3, bg=PALETTE["card_border"], padx=1, pady=1)
        log_wrap.pack(fill="both", expand=True)
        log_body = tk.Frame(log_wrap, bg=PALETTE["input_bg"])
        log_body.pack(fill="both", expand=True)

        scrollbar = tk.Scrollbar(log_body)
        scrollbar.pack(side="right", fill="y")

        self.txt_log = tk.Text(
            log_body,
            bg=PALETTE["input_bg"],
            fg=PALETTE["fg"],
            relief="flat",
            state="disabled",
            font=("Consolas", 9),
            yscrollcommand=scrollbar.set,
            wrap="word",
            padx=10,
            pady=6,
        )
        self.txt_log.pack(side="left", fill="both", expand=True)
        scrollbar.config(command=self.txt_log.yview)
        self.txt_log.bind("<Button-3>", self._on_log_right_click)
        self.txt_log.bind("<Double-1>", self._on_log_double_click)

        self.txt_log.tag_configure("INFO", foreground="#5B3548")
        self.txt_log.tag_configure("SUCCESS", foreground=PALETTE["success"])
        self.txt_log.tag_configure("WARN", foreground=PALETTE["warn"])
        self.txt_log.tag_configure("ERROR", foreground=PALETTE["error"])

    # ------------------------------------------------------------------
    # 主控按钮、圆形菜单与设置弹窗
    # ------------------------------------------------------------------
    def _on_toggle_run(self) -> None:
        if self.is_running:
            self._stop_task()
        else:
            self._start_task()

    def _toggle_radial_menu(self) -> None:
        self.radial_menu.toggle(self.btn_radial)

    def _add_delay_submenu(self, parent_menu: tk.Menu, insert_at: Optional[int] = None) -> None:
        sub = self._make_menu()
        for lbl, sec in DELAY_PRESET_CHOICES:
            sub.add_command(
                label=f"⏱ {lbl}",
                command=lambda s=sec, pos=insert_at: self._queue_insert_delay(s, insert_at=pos),
            )
        sub.add_separator()
        sub.add_command(
            label="✎ 自定义",
            command=lambda pos=insert_at: self._open_delay_dialog(insert_at=pos),
        )
        parent_menu.add_cascade(label="⏱ 插延时", menu=sub)

    def _open_preset_menu(self) -> None:
        menu = self._make_menu()
        if self._prompt_presets:
            for p in self._prompt_presets:
                nm, tx = p["name"], p["text"]
                menu.add_command(
                    label=f"✿  {nm}",
                    command=lambda t=tx, n=nm: self._apply_preset_text(n, t),
                )
        else:
            menu.add_command(label="（空）", state="disabled")

        menu.add_separator()
        self._add_delay_submenu(menu, insert_at=None)
        menu.add_separator()
        menu.add_command(label="💾 存预设", command=self._save_current_as_preset)

        if self._prompt_presets:
            del_sub = self._make_menu()
            for p in self._prompt_presets:
                nm = p["name"]
                del_sub.add_command(label=f"✕ {nm}", command=lambda n=nm: self._delete_preset_by_name(n))
            menu.add_cascade(label="✕ 删预设", menu=del_sub)

        menu.add_command(label="↺ 默认预设", command=self._reset_default_presets)

        rx = self.btn_preset.winfo_rootx()
        ry = self.btn_preset.winfo_rooty() + self.btn_preset.winfo_height()
        try:
            menu.tk_popup(rx, ry)
        finally:
            menu.grab_release()

    def _apply_preset_text(self, name: str, text: str) -> None:
        self.txt_queue_editor.delete("1.0", "end")
        self.txt_queue_editor.insert("1.0", text)
        self.txt_queue_editor.focus_set()
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已套用预设「{name}」（可修改后点「入队」或右键「入队」插队首）。")

    def _save_current_as_preset(self) -> None:
        text = self._get_editor_text()
        if not text:
            self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 编辑框为空，请先输入文字后再保存为预设。")
            return
        default_name = text.replace("\n", " ").strip()[:14]
        name = self._ask_value("存预设", "预设名称（同名将覆盖）：", default_name)
        if not name or not name.strip():
            return
        name = name.strip()
        updated = False
        for p in self._prompt_presets:
            if p["name"] == name:
                p["text"] = text
                updated = True
                break
        if not updated:
            self._prompt_presets.append({"name": name, "text": text})
        self._save_config()
        self._append_log("SUCCESS", f"[{datetime.now().strftime('%H:%M:%S')}] 已{'更新' if updated else '保存'}预设「{name}」。")

    def _delete_preset_by_name(self, name: str) -> None:
        self._prompt_presets = [p for p in self._prompt_presets if p["name"] != name]
        self._save_config()
        self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 已删除预设「{name}」。")

    def _reset_default_presets(self) -> None:
        existing = {p["name"] for p in self._prompt_presets}
        added = 0
        for dp in DEFAULT_PROMPT_PRESETS:
            if dp["name"] not in existing:
                self._prompt_presets.append(dict(dp))
                added += 1
        if added == 0:
            self._prompt_presets = [dict(dp) for dp in DEFAULT_PROMPT_PRESETS]
        self._save_config()
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已恢复默认常用预设（共 {len(self._prompt_presets)} 个）。")

    def _create_dialog(self, title: str, modal: bool = True) -> tk.Toplevel:
        """创建初始隐藏态弹窗，彻底避免 Windows 先在左上角 (0, 0) 闪窗再跳回居中。"""
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title(title)
        dlg.configure(bg=PALETTE["bg"])
        if modal:
            dlg.transient(self.root)
        apply_window_icon(dlg)
        return dlg

    def _present_dialog(
        self,
        dlg: tk.Toplevel,
        modal: bool = True,
        focus_widget: Optional[tk.Widget] = None,
    ) -> None:
        """在隐藏态下完成布局测量、居中定位与粉白标题栏着色后再一次性显示。"""
        dlg.update_idletasks()
        dw = max(160, dlg.winfo_reqwidth())
        dh = max(90, dlg.winfo_reqheight())
        wl, wt, wr, wb = get_work_area()
        try:
            rx = self.root.winfo_rootx()
            ry = self.root.winfo_rooty()
            rw = self.root.winfo_width()
            rh = self.root.winfo_height()
            if rw > 100 and rh > 100:
                px = rx + (rw - dw) // 2
                py = ry + (rh - dh) // 2
            else:
                px = wl + (wr - wl - dw) // 2
                py = wt + (wb - wt - dh) // 2
        except Exception:
            px = wl + (wr - wl - dw) // 2
            py = wt + (wb - wt - dh) // 2
        px = max(wl + 12, min(wr - dw - 12, px))
        py = max(wt + 12, min(wb - dh - 12, py))
        dlg.geometry(f"{dw}x{dh}+{px}+{py}")
        dlg.update_idletasks()
        apply_pink_titlebar(dlg)
        dlg.deiconify()
        dlg.lift()
        if modal:
            try:
                dlg.grab_set()
            except Exception:
                pass
        if focus_widget is not None:
            try:
                focus_widget.focus_set()
            except Exception:
                pass
        else:
            try:
                dlg.focus_force()
            except Exception:
                pass

    def _ask_value(self, title: str, label: str, initial: str, numeric=False) -> Optional[str]:
        dlg = self._create_dialog(title)
        tk.Label(dlg, text=label, bg=PALETTE["bg"]).pack(padx=18, pady=10)
        entry = tk.Entry(dlg, width=34)
        entry.pack(padx=18)
        entry.insert(0, initial)
        entry.select_range(0, "end")
        result = None

        def submit(_evt=None):
            nonlocal result
            value = entry.get().strip()
            if numeric and not (value.isdecimal() and len(value) <= 2 and 1 <= int(value) <= 50):
                entry.bell()
                return
            result = value
            dlg.destroy()

        tk.Button(dlg, text="确定", command=submit, width=10).pack(pady=12)
        dlg.bind("<Return>", submit)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self._present_dialog(dlg, focus_widget=entry)
        self.root.wait_window(dlg)
        return result

    def _open_settings_dialog(self) -> None:
        dlg = self._create_dialog("设置", modal=True)

        wrap = tk.Frame(dlg, bg=PALETTE["bg"], padx=16, pady=14)
        wrap.pack(fill="both", expand=True)

        card = self._make_card(wrap, pady_bottom=10)

        def _entry(parent: tk.Widget, var: tk.StringVar, width: int = 8) -> tk.Entry:
            return tk.Entry(
                parent, textvariable=var, width=width,
                bg=PALETTE["input_bg"], fg=PALETTE["fg"], insertbackground=PALETTE["accent"],
                relief="flat", highlightthickness=1, highlightbackground=PALETTE["card_border"],
                highlightcolor=PALETTE["accent"], font=(FONT_FAMILY, 9),
            )

        def _chk(parent: tk.Widget, text: str, var: tk.BooleanVar) -> tk.Checkbutton:
            return tk.Checkbutton(
                parent, text=text, variable=var,
                bg=PALETTE["card"], fg=PALETTE["fg"],
                activebackground=PALETTE["card"], activeforeground=PALETTE["title"],
                selectcolor=PALETTE["tint"], highlightthickness=0, font=(FONT_FAMILY, 9),
            )

        def _lbl(parent: tk.Widget, text: str) -> tk.Label:
            return tk.Label(parent, text=text, bg=PALETTE["card"], fg=PALETTE["title"], font=(FONT_FAMILY, 9, "bold"))

        # 行 1：发送键与开关
        r1 = tk.Frame(card, bg=PALETTE["card"])
        r1.pack(fill="x", pady=(0, 8))
        _lbl(r1, "发送键").pack(side="left")
        ttk.Combobox(
            r1, textvariable=self.var_send_key, values=("auto", "enter", "ctrl+enter", "click"),
            state="readonly", width=9, style="Sakura.TCombobox",
        ).pack(side="left", padx=(6, 10))
        _chk(r1, "智能切号", self.var_use_relayshift).pack(side="left", padx=(0, 8))
        _chk(r1, "多号并行", self.var_multi_parallel).pack(side="left", padx=(0, 8))
        _lbl(r1, "多开上限").pack(side="left")
        _entry(r1, self.var_max_instances, 3).pack(side="left", padx=(4, 8))
        _chk(r1, "检横幅", self.var_wait_quota).pack(side="left", padx=(0, 8))
        _chk(r1, "删失效", self.var_auto_hide_expired).pack(side="left", padx=(0, 8))
        _chk(r1, "关收托盘", self.var_close_to_tray).pack(side="left")

        # 行 2：账号源与（可选）Cockpit 目录
        r2 = tk.Frame(card, bg=PALETTE["card"])
        r2.pack(fill="x", pady=(0, 8))
        _lbl(r2, "账号源").pack(side="left")
        ttk.Combobox(
            r2, textvariable=self.var_account_backend, values=("native", "cockpit"),
            state="readonly", width=8, style="Sakura.TCombobox",
        ).pack(side="left", padx=(6, 10))
        _lbl(r2, "Cockpit目录").pack(side="left")
        _entry(r2, self.var_relayshift_dir, 26).pack(side="left", fill="x", expand=True, padx=(6, 6))
        SakuraAnimatedButton(
            r2, text="浏览", command=lambda: self._browse_relayshift_dir(dlg),
            kind="soft", anim_style="drop", width=self._s(54), height=self._s(26),
            font_size=8, canvas_bg=PALETTE["card"], dpi_scale=self.dpi_scale,
        ).pack(side="left")

        # 行 3：GitHub 自动更新仓库
        r3 = tk.Frame(card, bg=PALETTE["card"])
        r3.pack(fill="x")
        _lbl(r3, "GitHub").pack(side="left")
        _entry(r3, self.var_github_repo, 28).pack(side="left", fill="x", expand=True, padx=(6, 8))
        _chk(r3, "启动时弹出更新", self.var_auto_check_update).pack(side="left", padx=(0, 6))
        SakuraAnimatedButton(
            r3, text="查更新", command=lambda: (dlg.destroy(), self._open_update_dialog()),
            kind="soft", anim_style="spin", width=self._s(62), height=self._s(26),
            font_size=8, canvas_bg=PALETTE["card"], dpi_scale=self.dpi_scale,
        ).pack(side="left")
        tk.Label(r3, text=f"v{APP_VERSION}", bg=PALETTE["card"], fg=PALETTE["muted"], font=("Consolas", 8)).pack(side="left", padx=(6, 0))

        # 底部操作行
        foot = tk.Frame(wrap, bg=PALETTE["bg"])
        foot.pack(fill="x")

        hidden_cnt = len(self._hidden_account_ids)
        btn_restore = SakuraAnimatedButton(
            foot,
            text=f"恢复({hidden_cnt})",
            command=lambda: (self._restore_hidden_accounts(), dlg.destroy()),
            kind="soft",
            anim_style="spin",
            width=self._s(82),
            height=self._s(32),
            font_size=9,
            canvas_bg=PALETTE["bg"],
            dpi_scale=self.dpi_scale,
        )
        btn_restore.set_state(enabled=hidden_cnt > 0)
        btn_restore.pack(side="left")

        def _save_and_close() -> None:
            try:
                cfg = self._collect_config(require_nonempty_queue=False)
            except ValueError as exc:
                messagebox.showwarning("参数有误", str(exc), parent=dlg)
                return
            self._save_config(cfg)
            self._append_log(
                "SUCCESS",
                f"[{datetime.now().strftime('%H:%M:%S')}] 已保存设置（发送键 {cfg.send_key} / {'智能切号' if cfg.use_relayshift else '单号模式'} / 切号目录 {cfg.relayshift_dir}）。",
            )
            dlg.destroy()

        SakuraAnimatedButton(
            foot, text="保存", command=_save_and_close, kind="primary", anim_style="power",
            width=self._s(78), height=self._s(32), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        ).pack(side="right")
        SakuraAnimatedButton(
            foot, text="取消", command=dlg.destroy, kind="ghost", anim_style="drop",
            width=self._s(68), height=self._s(32), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        ).pack(side="right", padx=(0, 6))

        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self._present_dialog(dlg, modal=True)

    # ------------------------------------------------------------------
    # GitHub 自动检查与一键更新弹窗
    # ------------------------------------------------------------------
    def _show_startup_update(self) -> None:
        if self.var_auto_check_update.get():
            self._open_update_dialog(startup=True)

    def _confirm_update(self, parent) -> bool:
        if self._updating or self.is_busy_op:
            return False
        if self.is_running:
            if not messagebox.askyesno("更新", "监测运行中，确定停止监测后更新并退出吗？", parent=parent):
                return False
            self._stop_task()
        self._updating = True
        return True

    def _open_update_dialog(self, *, startup: bool = False) -> None:
        if self._updating:
            return
        if self._update_dialog is not None and self._update_dialog.winfo_exists():
            self._update_dialog.deiconify()
            self._update_dialog.lift()
            return
        dlg = self._create_dialog("检查更新", modal=not startup)
        self._update_dialog = dlg
        wrap = tk.Frame(dlg, bg=PALETTE["bg"], padx=16, pady=14)
        wrap.pack(fill="both", expand=True)

        card = self._make_card(wrap, pady_bottom=10)
        top = tk.Frame(card, bg=PALETTE["card"])
        top.pack(fill="x", pady=(0, 8))
        self._make_pill_tag(top, f"当前 v{APP_VERSION}").pack(side="left")
        lbl_repo = tk.Label(
            top,
            text=self.var_github_repo.get().strip() or DEFAULT_GITHUB_REPO,
            bg=PALETTE["card"],
            fg=PALETTE["muted"],
            font=("Consolas", 9),
        )
        lbl_repo.pack(side="right")

        lbl_status = tk.Label(
            card,
            text="正在连接 GitHub 检查最新版本...",
            wraplength=self._s(400),
            bg=PALETTE["card"],
            fg=PALETTE["title"],
            font=(FONT_FAMILY, 9, "bold"),
            anchor="w",
        )
        lbl_status.pack(fill="x", pady=(0, 6))

        notes_box = tk.Text(
            card,
            width=54,
            height=7,
            bg=PALETTE["input_bg"],
            fg=PALETTE["fg"],
            relief="flat",
            font=(FONT_FAMILY, 9),
            wrap="word",
            padx=8,
            pady=6,
            state="disabled",
        )
        notes_box.pack(fill="both", expand=True, pady=(0, 8))

        pbar = ttk.Progressbar(card, mode="determinate", maximum=100)
        pbar.pack(fill="x")

        foot = tk.Frame(wrap, bg=PALETTE["bg"])
        foot.pack(fill="x")

        state_box: dict[str, Optional[UpdateCheckResult]] = {"res": None}

        def _set_notes(text: str) -> None:
            notes_box.configure(state="normal")
            notes_box.delete("1.0", "end")
            notes_box.insert("1.0", text)
            notes_box.configure(state="disabled")

        def _open_release_page() -> None:
            r = state_box["res"]
            url = (r.html_url if (r and r.html_url) else f"https://github.com/{self.var_github_repo.get().strip() or DEFAULT_GITHUB_REPO}/releases")
            webbrowser.open(validate_url(url, {"github.com"}))

        def _start_download() -> None:
            r = state_box["res"]
            if not r or not r.asset_url:
                _open_release_page()
                return
            if not self._confirm_update(dlg):
                return
            btn_dl.set_state(enabled=False, text="下载中...")
            lbl_status.configure(text=f"正在下载 {r.asset_name} ...")
            updates = queue.Queue()
            cancelled = threading.Event()

            def _cancel(evt):
                if evt.widget == dlg:
                    cancelled.set()
                    self._updating = False

            dlg.bind("<Destroy>", _cancel, add="+")

            def _dl_worker() -> None:
                try:
                    suffix = Path(r.asset_name).suffix.lower()
                    if suffix not in (".exe", ".zip"):
                        raise ValueError("不支持的更新格式")
                    dest = Path(tempfile.mkdtemp(prefix="CodexAutoRunner_dl_")) / ("update" + suffix)

                    def _prog(done, total):
                        if cancelled.is_set():
                            raise RuntimeError("下载已取消")
                        updates.put(("progress", (done, total)))

                    path = download_update_asset(r.asset_url, dest, progress_cb=_prog,
                                                 expected_size=r.asset_size, digest=r.digest)
                    updates.put(("ready", path))
                except Exception as exc:
                    updates.put(("failed", str(exc)))

            def _poll_download():
                if cancelled.is_set():
                    return
                try:
                    while not updates.empty():
                        kind, value = updates.get_nowait()
                        if kind == "progress":
                            done, total = value
                            pbar.configure(value=int(done * 100 / total) if total else 0)
                            lbl_status.configure(text=f"已下载 {done/1048576:.1f} MB")
                        elif kind == "failed":
                            raise RuntimeError(value)
                        elif self.is_running or (self.worker_thread and self.worker_thread.is_alive()):
                            updates.put(("ready", value))
                            lbl_status.configure(text="等待监测线程停止...")
                            break
                        else:
                            if not self._save_config():
                                raise RuntimeError("无法保存当前配置，已取消更新，请检查配置文件或目录权限")
                            apply_downloaded_update(value, APP_DIR, os.getpid(), Path(sys.executable),
                                                    [] if IS_FROZEN else [str(Path(__file__).resolve())])
                            self._quit_completely()
                            return
                except Exception as exc:
                    self._updating = False
                    lbl_status.configure(text=f"更新失败：{redact_secrets(str(exc))}")
                    btn_dl.set_state(enabled=True, text="重试更新")
                    return
                dlg.after(100, _poll_download)

            threading.Thread(target=_dl_worker, daemon=True).start()
            dlg.after(100, _poll_download)

        btn_open = SakuraAnimatedButton(
            foot, text="打开发布页", command=_open_release_page, kind="soft", anim_style="drop",
            width=self._s(92), height=self._s(30), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        )
        btn_open.pack(side="left")

        btn_dl = SakuraAnimatedButton(
            foot, text="立即更新", command=_start_download, kind="primary", anim_style="power",
            width=self._s(86), height=self._s(30), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        )
        btn_dl.set_state(enabled=False)
        btn_dl.pack(side="right")

        SakuraAnimatedButton(
            foot, text="关闭", command=dlg.destroy, kind="ghost", anim_style="drop",
            width=self._s(64), height=self._s(30), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        ).pack(side="right", padx=(0, 6))

        def _render(res: UpdateCheckResult) -> None:
            state_box["res"] = res
            if res.error:
                lbl_status.configure(text=redact_secrets(res.error), fg=PALETTE["warn"])
                _set_notes(f"仓库地址：https://github.com/{res.repo or self.var_github_repo.get().strip()}\n\n你可以点击左下角打开 GitHub 发布页，或在「设置」中修改仓库地址。")
                btn_dl.set_state(enabled=False)
            elif res.has_update:
                lbl_status.configure(text=f"发现新版本 {res.latest_version}（当前 v{res.current_version}）", fg=PALETTE["success"])
                note_body = res.release_notes or "（该版本未填写更新说明）"
                if res.asset_name:
                    note_body = f"更新包：{res.asset_name} ({res.asset_size / 1048576:.1f} MB)\n\n" + note_body
                _set_notes(note_body)
                if not res.asset_url:
                    _set_notes("没有适合当前目录的更新包。便携版需要 Win64 ZIP，未启动安装器。\n\n" + note_body)
                btn_dl.set_state(enabled=True, text="立即更新" if res.asset_url else "前往下载")
            else:
                lbl_status.configure(text=f"当前已是最新版本（v{res.current_version}，线上 {res.latest_version or '无'}）", fg=PALETTE["success"])
                _set_notes(res.release_notes or "无需更新。")
                btn_dl.set_state(enabled=False)

        repo = self.var_github_repo.get().strip() or DEFAULT_GITHUB_REPO
        results = queue.Queue()

        def _chk() -> None:
            try:
                result = check_github_update(repo=repo, current_version=APP_VERSION, is_frozen=IS_FROZEN)
            except Exception:
                result = UpdateCheckResult(repo, APP_VERSION, error="无法读取 GitHub 发布信息，请稍后重试。")
            results.put(result)

        def _poll_check():
            if results.empty():
                dlg.after(150, _poll_check)
            else:
                _render(results.get_nowait())

        threading.Thread(target=_chk, daemon=True).start()
        dlg.after(150, _poll_check)

        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self._present_dialog(dlg, modal=not startup)

    # ------------------------------------------------------------------
    # 队列与模式手势逻辑（双击编辑、拖拽排序、右键菜单、滚轮次数球）
    # ------------------------------------------------------------------
    def _current_chat_mode(self) -> str:
        if hasattr(self, "mode_pill"):
            return self.mode_pill.get()
        return self._chat_mode

    def _on_chat_mode_changed(self, mode_key: str) -> None:
        self._chat_mode = mode_key
        self._save_config()
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 新入队模式 → {CHAT_MODE_LOG_DESC.get(mode_key, mode_key)}（不影响已在队列中的条目，双击条目可单独修改）。")

    def _on_count_orb_changed(self, val: int) -> None:
        if val > 1:
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 入队次数已设为 ×{val}（左键循环 / 滚轮微调 / 右键归 1）。")

    def _prompt_exact_count(self) -> None:
        val = self._ask_value("入队次数", "请输入单次入队次数 (1~50)：", str(self.orb_count.get()), numeric=True)
        if val is not None:
            self.orb_count.set(int(val))

    def _on_editor_ctrl_enter(self, _event: tk.Event) -> str:
        self.btn_enqueue.trigger_feedback(is_right=False)
        self._queue_add(to_head=False)
        return "break"

    def _refresh_queue_tree(self, select_idx: Optional[int] = None) -> None:
        if not hasattr(self, "tree_queue"):
            return
        for item in self.tree_queue.get_children():
            self.tree_queue.delete(item)
        for idx, entry in enumerate(self._prompt_queue):
            idx_lbl = f"#{idx + 1} ▶" if idx == 0 else f"#{idx + 1}"
            if entry.get("kind") == "wait":
                delay_sec = max(1, int(entry.get("delay_sec", 300) or 300))
                self.tree_queue.insert(
                    "",
                    "end",
                    iid=f"q_{idx}",
                    values=(idx_lbl, "——", "——", "⏱ 延时", f"空白等待 · {format_delay_brief(delay_sec)}"),
                    tags=("wait_head" if idx == 0 else "wait",),
                )
                continue
            proj = str(entry.get("project", "")).strip() or "默认"
            taid = str(entry.get("target_account_id", "") or "").strip()
            temail = str(entry.get("target_account_email", "") or "").strip()
            if taid or temail:
                acc_lbl = (temail.split("@")[0] if "@" in temail else (temail or taid))[:12]
            else:
                acc_lbl = "自动"
            is_new = bool(entry.get("new_chat", False))
            act_lbl = "✦ 新建" if is_new else "续旧"
            text = str(entry.get("text", ""))
            preview = text.replace("\r\n", " / ").replace("\n", " / ")
            cond_lbl = format_quota_cond_brief(
                entry.get("min_hourly_pct", 0),
                entry.get("min_weekly_pct", 0),
            )
            if cond_lbl:
                preview = f"[{cond_lbl}] {preview}"
            repeats = normalize_repeat_count(entry.get("repeat_count", 1))
            if repeats != 1:
                preview = ("[无限循环] " if repeats == 0 else f"[循环余 {repeats} 次] ") + preview
            self.tree_queue.insert(
                "",
                "end",
                iid=f"q_{idx}",
                values=(idx_lbl, proj, acc_lbl, act_lbl, preview),
                tags=("head" if idx == 0 else "normal",),
            )
        cnt = len(self._prompt_queue)
        if cnt == 0:
            self.lbl_queue_tag.configure(text="队列 空", bg=PALETTE["warn_bg"], fg=PALETTE["warn"])
        else:
            self.lbl_queue_tag.configure(text=f"队列 {cnt}", bg=PALETTE["tint"], fg=PALETTE["title"])
        if select_idx is not None and 0 <= select_idx < cnt:
            iid = f"q_{select_idx}"
            self.tree_queue.selection_set(iid)
            self.tree_queue.see(iid)
        self._refresh_meta_summary()

    def _refresh_meta_summary(self) -> None:
        if not hasattr(self, "lbl_counter_pill"):
            return
        q_cnt = len(self._prompt_queue)
        self.lbl_counter_pill.configure(text=f"余 {q_cnt} · 已 {self._completed_cycles}")

    def _sync_queue_change(self, select_idx: Optional[int] = None) -> None:
        if self.active_runner is not None:
            accepted = self.active_runner.set_prompt_queue(
                self._prompt_queue,
                default_project=self.var_target_project.get().strip(),
                default_thread=self.var_thread_kw.get().strip(),
                expected_revision=self._receipt_revision,
            )
            if not accepted:
                self._receipt_revision, self._prompt_queue = self.active_runner.queue_with_revision()
                self._append_log("WARN", "刚收到发送回执，已保留最新次数。请重新操作队列。")
        self._refresh_queue_tree(select_idx=select_idx)
        self._save_config()

    def _get_selected_queue_index(self) -> Optional[int]:
        sel = self.tree_queue.selection()
        if not sel:
            return None
        try:
            idx = int(str(sel[0]).split("_", 1)[1])
            if 0 <= idx < len(self._prompt_queue):
                return idx
        except Exception:
            pass
        return None

    def _on_queue_select(self, _event: tk.Event) -> None:
        if self._drag_moved:
            return
        idx = self._get_selected_queue_index()
        if idx is None:
            return
        entry = self._prompt_queue[idx]
        if entry.get("kind") == "wait":
            return
        self.txt_queue_editor.delete("1.0", "end")
        self.txt_queue_editor.insert("1.0", str(entry.get("text", "")))

    def _on_queue_drag_start(self, event: tk.Event) -> None:
        row_id = self.tree_queue.identify_row(event.y)
        self._drag_moved = False
        self._drag_start_y = event.y
        if row_id and row_id.startswith("q_"):
            try:
                self._drag_idx = int(row_id.split("_", 1)[1])
            except Exception:
                self._drag_idx = None
        else:
            self._drag_idx = None

    def _on_queue_drag_motion(self, event: tk.Event) -> None:
        if self._drag_idx is None:
            return
        if not self._drag_moved and abs(event.y - self._drag_start_y) < self._s(8):
            return
        row_id = self.tree_queue.identify_row(event.y)
        if not row_id or not row_id.startswith("q_"):
            return
        try:
            target_idx = int(row_id.split("_", 1)[1])
        except Exception:
            return
        if target_idx != self._drag_idx and 0 <= target_idx < len(self._prompt_queue):
            item = self._prompt_queue.pop(self._drag_idx)
            self._prompt_queue.insert(target_idx, item)
            self._drag_idx = target_idx
            self._drag_moved = True
            self._refresh_queue_tree(select_idx=target_idx)

    def _on_queue_drag_end(self, _event: tk.Event) -> None:
        if self._drag_moved and self._drag_idx is not None:
            idx = self._drag_idx
            self._drag_idx = None
            self._drag_moved = False
            self._sync_queue_change(select_idx=idx)
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已拖拽调整队列顺序至第 #{idx + 1} 位。")
        else:
            self._drag_idx = None
            self._drag_moved = False

    def _on_queue_double_click(self, event: tk.Event) -> None:
        row_id = self.tree_queue.identify_row(event.y)
        if not row_id:
            self.txt_queue_editor.focus_set()
            return
        self.tree_queue.selection_set(row_id)
        self._open_queue_item_editor()

    def _set_queue_repeat(self, entry: dict, count: int) -> None:
        idx = next((i for i, item in enumerate(self._prompt_queue) if item is entry), None)
        if idx is None or entry.get("kind") == "wait":
            return
        entry["repeat_count"] = normalize_repeat_count(count)
        self._sync_queue_change(select_idx=idx)

    def _on_queue_right_click(self, event: tk.Event) -> None:
        row_id = self.tree_queue.identify_row(event.y)
        menu = self._make_menu()
        if row_id:
            self.tree_queue.selection_set(row_id)
            sel_idx = self._get_selected_queue_index()
            is_wait = sel_idx is not None and self._prompt_queue[sel_idx].get("kind") == "wait"
            menu.add_command(label="✎ 编辑", command=self._open_queue_item_editor)
            if not is_wait:
                if sel_idx == 0 and not (self.is_running or self.is_busy_op or self._updating):
                    menu.add_command(label="仅执行队首一次", command=lambda entry=self._prompt_queue[0].copy():
                                     self._start_task(single_entry=entry))
                menu.add_command(label="⇄ 切新旧", command=self._queue_toggle_new_chat)
                if sel_idx is not None:
                    repeat_menu = self._make_menu()
                    for count in (1, 2, 3, 5, 10, 0):
                        label = "无限循环" if count == 0 else ("仅一次" if count == 1 else f"{count} 次")
                        repeat_menu.add_command(label=label, command=lambda n=count, entry=self._prompt_queue[sel_idx]: self._set_queue_repeat(entry, n))
                    repeat_menu.add_command(label="自定义次数...", command=self._open_queue_item_editor)
                    menu.add_cascade(label="循环次数", menu=repeat_menu)
                acc_sub = self._make_menu()
                acc_sub.add_command(
                    label="★ 自动(优先)",
                    command=lambda i=sel_idx: self._queue_assign_account(i, "", ""),
                )
                if self._last_accounts:
                    acc_sub.add_separator()
                    for a in self._last_accounts:
                        if a.account_id in self._hidden_account_ids or a.is_subscription_invalid:
                            continue
                        em = a.email or a.account_id
                        acc_sub.add_command(
                            label=f"👤 {em}",
                            command=lambda i=sel_idx, aid=a.account_id, e=em: self._queue_assign_account(i, aid, e),
                        )
                menu.add_cascade(label="👤 指定账号", menu=acc_sub)
            menu.add_command(label="📋 复制", command=self._queue_duplicate_selected)
            menu.add_command(label="⤒ 置顶", command=self._queue_move_to_top)
            menu.add_separator()
            self._add_delay_submenu(menu, insert_at=(sel_idx + 1) if sel_idx is not None else None)
            menu.add_separator()
            menu.add_command(label="↑ 上移", command=lambda: self._queue_move_selected(-1))
            menu.add_command(label="↓ 下移", command=lambda: self._queue_move_selected(1))
            menu.add_separator()
            menu.add_command(label="✕ 删除", command=self._queue_delete_selected)
        else:
            self._add_delay_submenu(menu, insert_at=None)
            if self._get_editor_text():
                menu.add_command(label="＋ 入队", command=lambda: self._queue_add(to_head=False))
        if self._prompt_queue:
            menu.add_separator()
            menu.add_command(label="🗑 清空", command=self._queue_clear)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _queue_insert_delay(
        self,
        delay_sec: int,
        insert_at: Optional[int] = None,
        edit_idx: Optional[int] = None,
    ) -> None:
        sec = max(1, int(delay_sec))
        item = QueueItem(kind="wait", delay_sec=sec).to_dict()
        lbl = format_delay_brief(sec)
        if edit_idx is not None and 0 <= edit_idx < len(self._prompt_queue):
            self._prompt_queue[edit_idx] = item
            self._sync_queue_change(select_idx=edit_idx)
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已修改第 #{edit_idx + 1} 条空白延时 → {lbl}。")
            return
        if insert_at is None or insert_at >= len(self._prompt_queue):
            self._prompt_queue.append(item)
            sel_idx = len(self._prompt_queue) - 1
            pos_txt = "队尾"
        elif insert_at <= 0:
            self._prompt_queue.insert(0, item)
            sel_idx = 0
            pos_txt = "队首"
        else:
            self._prompt_queue.insert(insert_at, item)
            sel_idx = insert_at
            pos_txt = f"第 #{insert_at + 1} 位"
        self._sync_queue_change(select_idx=sel_idx)
        self._append_log(
            "INFO",
            f"[{datetime.now().strftime('%H:%M:%S')}] 已在{pos_txt}插入空白延时「{lbl}」（共 {len(self._prompt_queue)} 条，可拖拽调整位置）。",
        )

    def _open_delay_dialog(
        self,
        insert_at: Optional[int] = None,
        edit_idx: Optional[int] = None,
    ) -> None:
        is_edit = edit_idx is not None and 0 <= edit_idx < len(self._prompt_queue)
        original = self._prompt_queue[edit_idx] if is_edit else None
        init_val = "15"
        init_unit = "m"
        if is_edit:
            cur_sec = max(1, int(self._prompt_queue[edit_idx].get("delay_sec", 900) or 900))
            if cur_sec % 3600 == 0:
                init_val, init_unit = str(cur_sec // 3600), "h"
            elif cur_sec % 60 == 0:
                init_val, init_unit = str(cur_sec // 60), "m"
            else:
                init_val, init_unit = str(cur_sec), "s"

        dlg = self._create_dialog(f"改延时 #{edit_idx + 1}" if is_edit else "插延时", modal=True)

        wrap = tk.Frame(dlg, bg=PALETTE["bg"], padx=16, pady=14)
        wrap.pack(fill="both", expand=True)

        card = self._make_card(wrap, pady_bottom=10)

        r1 = tk.Frame(card, bg=PALETTE["card"])
        r1.pack(fill="x", pady=(0, 10))
        tk.Label(r1, text="时长", bg=PALETTE["card"], fg=PALETTE["title"], font=(FONT_FAMILY, 9, "bold")).pack(side="left")

        val_var = tk.StringVar(value=init_val)
        ent_val = tk.Entry(
            r1,
            textvariable=val_var,
            width=9,
            justify="center",
            bg=PALETTE["input_bg"],
            fg=PALETTE["fg"],
            insertbackground=PALETTE["accent"],
            selectbackground=PALETTE["tint_deep"],
            selectforeground=PALETTE["title"],
            relief="flat",
            highlightthickness=1,
            highlightbackground=PALETTE["card_border"],
            highlightcolor=PALETTE["accent"],
            font=("Consolas", 11, "bold"),
        )
        ent_val.pack(side="left", padx=(8, 10), ipady=2)

        unit_pill = SakuraSegmentedPill(
            r1,
            options=[("s", "秒"), ("m", "分"), ("h", "时")],
            initial_key=init_unit,
            width=self._s(132),
            height=self._s(30),
            font_size=9,
            canvas_bg=PALETTE["card"],
            dpi_scale=self.dpi_scale,
        )
        unit_pill.pack(side="left")

        r2 = tk.Frame(card, bg=PALETTE["card"])
        r2.pack(fill="x")

        def _pick_quick(num_str: str, unit_key: str) -> None:
            val_var.set(num_str)
            unit_pill.set(unit_key, animate=True, notify=False)
            ent_val.focus_set()
            ent_val.selection_range(0, "end")

        for q_lbl, q_num, q_unit in [
            ("5分", "5", "m"),
            ("15分", "15", "m"),
            ("30分", "30", "m"),
            ("1时", "1", "h"),
            ("2时", "2", "h"),
        ]:
            SakuraAnimatedButton(
                r2,
                text=q_lbl,
                command=lambda n=q_num, u=q_unit: _pick_quick(n, u),
                kind="soft",
                shape="pill",
                anim_style="drop",
                width=self._s(50),
                height=self._s(26),
                font_size=8,
                canvas_bg=PALETTE["card"],
                dpi_scale=self.dpi_scale,
            ).pack(side="left", padx=(0, 4))

        foot = tk.Frame(wrap, bg=PALETTE["bg"])
        foot.pack(fill="x")

        def _confirm(_e=None) -> None:
            try:
                num = float(val_var.get().strip())
            except ValueError:
                messagebox.showwarning("时长有误", "请输入大于 0 的数字。", parent=dlg)
                ent_val.focus_set()
                return
            if not 0 < num <= 99999:
                messagebox.showwarning("时长有误", "延时时长必须大于 0，且不超过 99999。", parent=dlg)
                ent_val.focus_set()
                return
            mult = {"s": 1, "m": 60, "h": 3600}.get(unit_pill.get(), 60)
            total_sec = max(1, int(round(num * mult)))
            if is_edit and (edit_idx >= len(self._prompt_queue) or self._prompt_queue[edit_idx] is not original):
                messagebox.showwarning("队列已变化", "请重新选择延时项。", parent=dlg)
                dlg.destroy()
                return
            dlg.destroy()
            self._queue_insert_delay(total_sec, insert_at=insert_at, edit_idx=edit_idx if is_edit else None)

        SakuraAnimatedButton(
            foot, text="确定", command=_confirm, kind="primary", anim_style="power",
            width=self._s(76), height=self._s(32), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        ).pack(side="right")
        SakuraAnimatedButton(
            foot, text="取消", command=dlg.destroy, kind="ghost", anim_style="drop",
            width=self._s(66), height=self._s(32), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        ).pack(side="right", padx=(0, 6))

        dlg.bind("<Return>", _confirm)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self._present_dialog(dlg, modal=True, focus_widget=ent_val)
        ent_val.selection_range(0, "end")

    def _resolve_selected_account_pair(self, choice_text: str) -> tuple[str, str]:
        txt = (choice_text or "").strip()
        if not txt or txt.startswith("自动"):
            return "", ""
        matches = [a for a in self._last_accounts if txt in (a.email, a.account_id)]
        if len(matches) == 1:
            a = matches[0]
            return a.account_id, (a.email or a.account_id)
        return "", txt

    def _queue_assign_account(self, idx: Optional[int], account_id: str, email: str) -> None:
        if idx is None or not (0 <= idx < len(self._prompt_queue)):
            return
        if self._prompt_queue[idx].get("kind") == "wait":
            return
        self._prompt_queue[idx]["target_account_id"] = account_id
        self._prompt_queue[idx]["target_account_email"] = email
        self._sync_queue_change(select_idx=idx)
        lbl = email or "自动(按优先级)"
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已将第 #{idx + 1} 条执行账号设为「{lbl}」。")

    def _make_new_queue_items(self, text: str, count: int) -> list[dict[str, Any]]:
        proj = self.var_target_project.get().strip()
        th = self.var_thread_kw.get().strip()
        taid, temail = self._resolve_selected_account_pair(self.var_target_account.get())
        mode = self._current_chat_mode()
        items: list[dict[str, Any]] = []
        for i in range(count):
            is_new = (mode == "new_always") or (mode == "new_once" and i == 0)
            item_th = "" if (is_new or mode == "new_once") else th
            items.append(
                QueueItem(
                    text=text,
                    project=proj,
                    thread=item_th,
                    new_chat=is_new,
                    target_account_id=taid,
                    target_account_email=temail,
                ).to_dict()
            )
        return items

    def _queue_add(self, to_head: bool = False) -> None:
        text = self._get_editor_text()
        if not text:
            self._open_delay_dialog(insert_at=0 if to_head else None)
            return
        cnt = self.orb_count.get()
        items = self._make_new_queue_items(text, cnt)
        if to_head:
            self._prompt_queue = items + self._prompt_queue
            sel_idx = 0
            pos_label = "队首"
        else:
            self._prompt_queue.extend(items)
            sel_idx = len(self._prompt_queue) - 1
            pos_label = "队尾"
        self._sync_queue_change(select_idx=sel_idx)
        proj = items[0]["project"] or "默认"
        th = items[0]["thread"]
        th_note = f" / {th[:18]}" if th else (" / 新对话" if items[0]["new_chat"] else " / 最新会话")
        self._append_log(
            "INFO",
            f"[{datetime.now().strftime('%H:%M:%S')}] 已向{pos_label}加入 {cnt} 条 [{proj}{th_note}]（剩余 {len(self._prompt_queue)} 条）。",
        )

    def _queue_toggle_new_chat(self) -> None:
        idx = self._get_selected_queue_index()
        if idx is None:
            return
        cur = bool(self._prompt_queue[idx].get("new_chat", False))
        self._prompt_queue[idx]["new_chat"] = not cur
        if not cur:
            self._prompt_queue[idx]["thread"] = ""
        self._sync_queue_change(select_idx=idx)
        lbl = "✦ 新建对话" if not cur else "续旧会话"
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 第 #{idx + 1} 条已切换为「{lbl}」。")

    def _queue_duplicate_selected(self) -> None:
        idx = self._get_selected_queue_index()
        if idx is None:
            return
        self._prompt_queue.insert(idx + 1, dict(self._prompt_queue[idx]))
        self._sync_queue_change(select_idx=idx + 1)

    def _queue_move_to_top(self) -> None:
        idx = self._get_selected_queue_index()
        if idx is None or idx == 0:
            return
        item = self._prompt_queue.pop(idx)
        self._prompt_queue.insert(0, item)
        self._sync_queue_change(select_idx=0)
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已将原第 #{idx + 1} 条置顶到队首。")

    def _queue_move_selected(self, delta: int) -> None:
        idx = self._get_selected_queue_index()
        if idx is None:
            return
        new_idx = idx + delta
        if not (0 <= new_idx < len(self._prompt_queue)):
            return
        self._prompt_queue[idx], self._prompt_queue[new_idx] = self._prompt_queue[new_idx], self._prompt_queue[idx]
        self._sync_queue_change(select_idx=new_idx)

    def _queue_delete_selected(self) -> None:
        idx = self._get_selected_queue_index()
        if idx is None:
            return
        self._prompt_queue.pop(idx)
        next_sel = min(idx, len(self._prompt_queue) - 1) if self._prompt_queue else None
        self._sync_queue_change(select_idx=next_sel)
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已删除队列第 #{idx + 1} 条（剩余 {len(self._prompt_queue)} 条）。")

    def _queue_clear(self) -> None:
        if not self._prompt_queue:
            return
        self._prompt_queue.clear()
        self._sync_queue_change(select_idx=None)
        self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 已清空待发送队列。")

    def _open_queue_item_editor(self) -> None:
        idx = self._get_selected_queue_index()
        if idx is None:
            return
        entry = self._prompt_queue[idx]
        if entry.get("kind") == "wait":
            self._open_delay_dialog(edit_idx=idx)
            return

        dlg = self._create_dialog(f"编辑 #{idx + 1}", modal=True)

        wrap = tk.Frame(dlg, bg=PALETTE["bg"], padx=14, pady=12)
        wrap.pack(fill="both", expand=True)

        # 顶行：序号 + 本条专属项目 + 本条专属会话 + 续旧/新建滑块
        top_bar = tk.Frame(wrap, bg=PALETTE["bg"])
        top_bar.pack(fill="x", pady=(0, 8))
        self._make_pill_tag(top_bar, f"#{idx + 1}").pack(side="left", padx=(0, 8))

        item_proj_var = tk.StringVar(value=str(entry.get("project", "") or self.var_target_project.get().strip()))
        item_th_var = tk.StringVar(value=str(entry.get("thread", "")))

        cmb_proj_m = ttk.Combobox(
            top_bar, textvariable=item_proj_var, values=self._detected_projects,
            width=14, style="Sakura.TCombobox",
        )
        cmb_proj_m.pack(side="left", padx=(0, 6))

        def _threads_for_proj(pname: str) -> list[str]:
            ths = [""]
            for p in self._local_projects:
                if p.name == pname:
                    ths.extend(t.title for t in p.threads)
                    break
            return ths

        cmb_th_m = ttk.Combobox(
            top_bar, textvariable=item_th_var, values=_threads_for_proj(item_proj_var.get().strip()),
            width=18, style="Sakura.TCombobox",
        )
        cmb_th_m.pack(side="left", fill="x", expand=True, padx=(0, 6))

        acc_choices = ["自动(优先)"] + [
            (a.email or a.account_id)
            for a in self._last_accounts
            if a.account_id not in self._hidden_account_ids and not a.is_subscription_invalid
        ]
        init_acc = str(entry.get("target_account_email") or "").strip()
        if not init_acc and entry.get("target_account_id"):
            for a in self._last_accounts:
                if a.account_id == entry.get("target_account_id"):
                    init_acc = a.email or a.account_id
                    break
        init_acc = init_acc or entry.get("target_account_id") or "自动(优先)"
        if init_acc not in acc_choices:
            acc_choices.append(init_acc)
        item_acc_var = tk.StringVar(value=init_acc)
        ttk.Combobox(
            top_bar, textvariable=item_acc_var, values=acc_choices,
            state="readonly", width=14, style="Sakura.TCombobox",
        ).pack(side="left", padx=(0, 6))

        def _on_modal_proj_change(_e=None) -> None:
            ths = _threads_for_proj(item_proj_var.get().strip())
            cmb_th_m.configure(values=ths)
            item_th_var.set("")

        cmb_proj_m.bind("<<ComboboxSelected>>", _on_modal_proj_change)

        item_mode_pill = SakuraSegmentedPill(
            top_bar,
            options=[("old", "续旧"), ("new", "新建")],
            initial_key="new" if bool(entry.get("new_chat", False)) else "old",
            width=self._s(112),
            height=self._s(28),
            font_size=8,
            canvas_bg=PALETTE["bg"],
            dpi_scale=self.dpi_scale,
        )
        item_mode_pill.pack(side="right")

        loop_bar = tk.Frame(wrap, bg=PALETTE["bg"])
        loop_bar.pack(fill="x", pady=(0, 8))
        repeats = normalize_repeat_count(entry.get("repeat_count", 1))
        infinite = tk.BooleanVar(value=repeats == 0)
        repeat_var = tk.StringVar(value=str(repeats or 1))
        tk.Label(loop_bar, text="剩余发送次数", bg=PALETTE["bg"], fg=PALETTE["title"]).pack(side="left")
        repeat_box = ttk.Spinbox(loop_bar, from_=1, to=99999, width=6, textvariable=repeat_var,
                                 state="disabled" if infinite.get() else "normal")
        repeat_box.pack(side="left", padx=(6, 12))
        tk.Checkbutton(loop_bar, text="无限循环", variable=infinite, bg=PALETTE["bg"], fg=PALETTE["title"],
                       command=lambda: repeat_box.configure(state="disabled" if infinite.get() else "normal")).pack(side="left")

        txt_wrap = tk.Frame(wrap, bg=PALETTE["card_border"], padx=1, pady=1)
        txt_wrap.pack(fill="both", expand=True, pady=(0, 8))
        txt_box = tk.Text(
            txt_wrap, width=64, height=7,
            bg=PALETTE["input_bg"], fg=PALETTE["fg"], insertbackground=PALETTE["accent"],
            selectbackground=PALETTE["tint_deep"], selectforeground=PALETTE["title"],
            relief="flat", font=(FONT_FAMILY, 10), wrap="word", padx=8, pady=6,
        )
        txt_box.insert("1.0", str(entry.get("text", "")))
        txt_box.pack(fill="both", expand=True)
        txt_box.focus_set()

        # 执行条件行：额度高于设定值才执行，否则阻塞（0 = 不限）
        cond_border = tk.Frame(wrap, bg=PALETTE["card_border"], padx=1, pady=1)
        cond_border.pack(fill="x", pady=(0, 10))
        cond_bar = tk.Frame(cond_border, bg=PALETTE["card"], padx=10, pady=6)
        cond_bar.pack(fill="x")

        self._make_pill_tag(cond_bar, "条件").pack(side="left", padx=(0, 8))

        min_h_var = tk.StringVar(value=str(clamp_quota_pct(entry.get("min_hourly_pct", 0))))
        min_w_var = tk.StringVar(value=str(clamp_quota_pct(entry.get("min_weekly_pct", 0))))

        def _pct_entry(parent: tk.Widget, var: tk.StringVar) -> tk.Entry:
            return tk.Entry(
                parent,
                textvariable=var,
                width=4,
                justify="center",
                bg=PALETTE["input_bg"],
                fg=PALETTE["fg"],
                insertbackground=PALETTE["accent"],
                selectbackground=PALETTE["tint_deep"],
                selectforeground=PALETTE["title"],
                relief="flat",
                highlightthickness=1,
                highlightbackground=PALETTE["card_border"],
                highlightcolor=PALETTE["accent"],
                font=("Consolas", 10, "bold"),
            )

        tk.Label(cond_bar, text="5h >", bg=PALETTE["card"], fg=PALETTE["title"], font=(FONT_FAMILY, 9, "bold")).pack(side="left")
        ent_mh = _pct_entry(cond_bar, min_h_var)
        ent_mh.pack(side="left", padx=(4, 2))
        tk.Label(cond_bar, text="%", bg=PALETTE["card"], fg=PALETTE["muted"], font=(FONT_FAMILY, 9)).pack(side="left", padx=(0, 10))

        tk.Label(cond_bar, text="周额 >", bg=PALETTE["card"], fg=PALETTE["title"], font=(FONT_FAMILY, 9, "bold")).pack(side="left")
        ent_mw = _pct_entry(cond_bar, min_w_var)
        ent_mw.pack(side="left", padx=(4, 2))
        tk.Label(cond_bar, text="%", bg=PALETTE["card"], fg=PALETTE["muted"], font=(FONT_FAMILY, 9)).pack(side="left", padx=(0, 10))

        quick_box = tk.Frame(cond_bar, bg=PALETTE["card"])
        quick_box.pack(side="right")

        for q_lbl, q_action in [
            ("不限", lambda: (min_h_var.set("0"), min_w_var.set("0"))),
            ("5h>30", lambda: min_h_var.set("30")),
            ("5h>50", lambda: min_h_var.set("50")),
            ("5h>80", lambda: min_h_var.set("80")),
            ("周>20", lambda: min_w_var.set("20")),
        ]:
            SakuraAnimatedButton(
                quick_box,
                text=q_lbl,
                command=q_action,
                kind="soft",
                shape="pill",
                anim_style="drop",
                width=self._s(48),
                height=self._s(24),
                font_size=8,
                canvas_bg=PALETTE["card"],
                dpi_scale=self.dpi_scale,
            ).pack(side="left", padx=(3, 0))

        btn_bar = tk.Frame(wrap, bg=PALETTE["bg"])
        btn_bar.pack(fill="x")

        preset_names = [p["name"] for p in self._prompt_presets]
        if preset_names:
            mp_var = tk.StringVar(value="套用预设")
            cmb_mp = ttk.Combobox(
                btn_bar, textvariable=mp_var, values=preset_names,
                state="readonly", width=18, style="Sakura.TCombobox",
            )
            cmb_mp.pack(side="left")

            def _apply_mp(_e=None) -> None:
                chosen = mp_var.get().strip()
                for p in self._prompt_presets:
                    if p["name"] == chosen:
                        txt_box.delete("1.0", "end")
                        txt_box.insert("1.0", p["text"])
                        break

            cmb_mp.bind("<<ComboboxSelected>>", _apply_mp)

        def _parse_pct(raw_s: str, label: str) -> Optional[int]:
            s = raw_s.strip()
            if not s:
                return 0
            try:
                v = int(float(s))
            except ValueError:
                messagebox.showwarning("条件有误", f"{label} 阈值必须是 0~99 的整数。", parent=dlg)
                return None
            if not (0 <= v <= 99):
                messagebox.showwarning("条件有误", f"{label} 阈值范围需在 0~99 之间（0 表示不限）。", parent=dlg)
                return None
            return v

        def _save_modal() -> None:
            new_text = txt_box.get("1.0", "end").strip()
            if not new_text:
                messagebox.showwarning("内容为空", "指令内容不能为空。", parent=dlg)
                return
            mh = _parse_pct(min_h_var.get(), "5h 额度")
            if mh is None:
                ent_mh.focus_set()
                return
            mw = _parse_pct(min_w_var.get(), "周额度")
            if mw is None:
                ent_mw.focus_set()
                return
            count = repeat_var.get().strip()
            if not infinite.get() and not (count.isdecimal() and len(count) <= 5 and 1 <= int(count) <= 99999):
                messagebox.showwarning("次数有误", "请输入 1 到 99999 的整数，或选择无限循环。", parent=dlg)
                repeat_box.focus_set()
                return
            if idx >= len(self._prompt_queue) or self._prompt_queue[idx] is not entry:
                messagebox.showwarning("队列已变化", "请重新选择条目再编辑。", parent=dlg)
                dlg.destroy()
                return
            if idx < len(self._prompt_queue):
                is_new = item_mode_pill.get() == "new"
                new_proj = item_proj_var.get().strip()
                new_th = "" if is_new else item_th_var.get().strip()
                if item_acc_var.get() == init_acc:
                    new_taid, new_temail = entry.get("target_account_id", ""), entry.get("target_account_email", "")
                else:
                    new_taid, new_temail = self._resolve_selected_account_pair(item_acc_var.get())
                self._prompt_queue[idx] = QueueItem(
                    text=new_text,
                    project=new_proj,
                    thread=new_th,
                    new_chat=is_new,
                    min_hourly_pct=mh,
                    min_weekly_pct=mw,
                    target_account_id=new_taid,
                    target_account_email=new_temail,
                    repeat_count=0 if infinite.get() else int(count),
                ).to_dict()
                self.txt_queue_editor.delete("1.0", "end")
                self.txt_queue_editor.insert("1.0", new_text)
                self._sync_queue_change(select_idx=idx)
                cond_txt = format_quota_cond_brief(mh, mw)
                cond_note = f" · 条件 {cond_txt}（低于该值将阻塞等待）" if cond_txt else ""
                self._append_log(
                    "INFO",
                    f"[{datetime.now().strftime('%H:%M:%S')}] 已更新第 #{idx + 1} 条 [{new_proj or '默认'} · {'新建' if is_new else (new_th[:16] or '最新会话')}{cond_note}]。",
                )
            dlg.destroy()

        SakuraAnimatedButton(
            btn_bar, text="保存", command=_save_modal, kind="primary", anim_style="power",
            width=self._s(78), height=self._s(32), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        ).pack(side="right")
        SakuraAnimatedButton(
            btn_bar, text="取消", command=dlg.destroy, kind="ghost", anim_style="drop",
            width=self._s(68), height=self._s(32), font_size=9, canvas_bg=PALETTE["bg"], dpi_scale=self.dpi_scale,
        ).pack(side="right", padx=(0, 6))

        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self._present_dialog(dlg, modal=True, focus_widget=txt_box)

    # ------------------------------------------------------------------
    # 账号、项目与日志的直观手势（双击 / 右键）
    # ------------------------------------------------------------------
    def _set_work_badge(self, is_working: bool, uncertain: bool = False) -> None:
        self._is_codex_working = is_working
        self._work_badge_check = time.monotonic() + 15 if is_working else 0.0
        if uncertain:
            self.lbl_work_badge.configure(text="待核实", bg=PALETTE["warn_bg"], fg=PALETTE["warn"])
        elif is_working:
            self.lbl_work_badge.configure(text="有任务", bg=PALETTE["tint"], fg=PALETTE["accent_press"])
        else:
            self.lbl_work_badge.configure(text="空闲", bg=PALETTE["success_bg"], fg=PALETTE["success"])

    def _recheck_work_badge(self) -> None:
        # A quota sleep or an empty queue can leave a completed task's badge on screen for hours.
        self._work_badge_check = 0.0

        def worker():
            try:
                status = get_codex_work_status(scope="any")
                result = status.is_working, status.uncertain
            except Exception:
                result = True, True
            self.events.put(("work_badge", result))

        threading.Thread(target=worker, daemon=True).start()

    def _set_phase_pill(self, short_text: str, bg: str = PALETTE["input_bg"], fg: str = PALETTE["muted"]) -> None:
        self.lbl_phase_pill.configure(text=short_text, bg=bg, fg=fg)

    def _on_account_double_click(self, event: tk.Event) -> str:
        row = self.tree_accounts.identify_row(event.y)
        info = self._row_account_map.get(row)
        self._acc_drag_idx = None
        if (info and not self._acc_drag_moved and self.tree_accounts.identify_region(event.x, event.y) == "cell"
                and info[0] == self._acc_press_id):
            self.tree_accounts.selection_set(row)
            self._switch_default_account_async(*info)
        self._acc_press_id = None
        return "break"

    def _get_selected_account_index(self) -> Optional[int]:
        sel = self.tree_accounts.selection()
        if not sel:
            return None
        row_id = str(sel[0])
        if row_id.startswith("acc_"):
            try:
                idx = int(row_id.split("_", 1)[1])
                if 0 <= idx < len(self._visible_account_ids):
                    return idx
            except Exception:
                pass
        return None

    def _apply_visible_account_order(self, new_visible_ids: list[str], select_aid: Optional[str] = None, log_change: bool = False) -> None:
        vis_set = set(new_visible_ids)
        tail_others = [aid for aid in self._account_priority_order if aid not in vis_set]
        self._account_priority_order = list(new_visible_ids) + tail_others
        self._update_accounts_table(self._last_accounts, select_aid=select_aid)
        if self.active_runner is not None:
            self.active_runner.set_account_priority_order(self._account_priority_order)
        self._save_config()
        if log_change and new_visible_ids:
            email_by_id = {a.account_id: (a.email or a.account_id) for a in self._last_accounts}
            summary = " > ".join(f"#{i + 1} {email_by_id.get(aid, aid)}" for i, aid in enumerate(new_visible_ids))
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已更新账号优先级：{summary}（额度满足时优先使用排在前面的账号）。")

    def _on_account_drag_start(self, event: tk.Event) -> None:
        row_id = self.tree_accounts.identify_row(event.y)
        self._acc_press_id = self._row_account_map.get(row_id, (None, ""))[0]
        self._acc_drag_moved = False
        self._acc_drag_start_y = event.y
        if row_id and row_id.startswith("acc_"):
            try:
                self._acc_drag_idx = int(row_id.split("_", 1)[1])
            except Exception:
                self._acc_drag_idx = None
        else:
            self._acc_drag_idx = None

    def _on_account_drag_motion(self, event: tk.Event) -> None:
        if self._acc_drag_idx is None or len(self._visible_account_ids) < 2:
            return
        if not self._acc_drag_moved and abs(event.y - self._acc_drag_start_y) < self._s(8):
            return
        row_id = self.tree_accounts.identify_row(event.y)
        if not row_id or not row_id.startswith("acc_"):
            return
        try:
            target_idx = int(row_id.split("_", 1)[1])
        except Exception:
            return
        if target_idx != self._acc_drag_idx and 0 <= target_idx < len(self._visible_account_ids):
            order = list(self._visible_account_ids)
            moved_aid = order.pop(self._acc_drag_idx)
            order.insert(target_idx, moved_aid)
            self._acc_drag_idx = target_idx
            self._acc_drag_moved = True
            vis_set = set(order)
            self._account_priority_order = order + [a for a in self._account_priority_order if a not in vis_set]
            self._update_accounts_table(self._last_accounts, select_aid=moved_aid)

    def _on_account_drag_end(self, _event: tk.Event) -> None:
        if self._acc_drag_moved and self._acc_drag_idx is not None:
            idx = self._acc_drag_idx
            self._acc_drag_idx = None
            self._acc_drag_moved = False
            sel_aid = self._visible_account_ids[idx] if 0 <= idx < len(self._visible_account_ids) else None
            self._apply_visible_account_order(list(self._visible_account_ids), select_aid=sel_aid, log_change=True)
        else:
            self._acc_drag_idx = None
            self._acc_drag_moved = False

    def _account_move_to_top(self) -> None:
        idx = self._get_selected_account_index()
        if idx is None or idx == 0:
            return
        order = list(self._visible_account_ids)
        aid = order.pop(idx)
        order.insert(0, aid)
        self._apply_visible_account_order(order, select_aid=aid, log_change=True)

    def _account_move_priority(self, delta: int) -> None:
        idx = self._get_selected_account_index()
        if idx is None:
            return
        new_idx = idx + delta
        if not (0 <= new_idx < len(self._visible_account_ids)):
            return
        order = list(self._visible_account_ids)
        aid = order[idx]
        order[idx], order[new_idx] = order[new_idx], order[idx]
        self._apply_visible_account_order(order, select_aid=aid, log_change=True)

    def _on_account_right_click(self, event: tk.Event) -> None:
        row_id = self.tree_accounts.identify_row(event.y)
        menu = self._make_menu()
        if row_id:
            self.tree_accounts.selection_set(row_id)
            info = self._row_account_map.get(row_id)
            aid = info[0] if info else ""
            em = info[1] if info else ""
            active_iso = self.multi_mgr.get_active_instance_account_ids()
            if aid and self.var_account_backend.get() == "native" and not (self.is_running or self.is_busy_op or self._updating):
                if aid in active_iso:
                    menu.add_command(label="⏹ 关多开", command=lambda a=aid, e=em: self._close_isolated_instance_async(a, e))
                elif aid != self.account_mgr.get_bound_account_id():
                    menu.add_command(label="⚡ 多开窗", command=lambda a=aid, e=em: self._launch_isolated_instance_async(a, e))
            if aid and not (self.is_running or self.is_busy_op or self._updating):
                menu.add_command(label="🔄 设默认", command=lambda a=aid, e=em: self._switch_default_account_async(a, e))
                menu.add_separator()
            if len(self._visible_account_ids) > 1:
                menu.add_command(label="⤒ 设最高", command=self._account_move_to_top)
                menu.add_command(label="↑ 升优先", command=lambda: self._account_move_priority(-1))
                menu.add_command(label="↓ 降优先", command=lambda: self._account_move_priority(1))
                menu.add_separator()
        menu.add_command(label="＋ 登录号", command=self._start_oauth_login)
        menu.add_command(label="📥 导入号", command=self._import_local_accounts)
        menu.add_command(label="↻ 刷新", command=self._on_refresh_now_click)
        if row_id:
            menu.add_command(label="✕ 移除", command=self._hide_selected_account)
        if self._hidden_account_ids:
            menu.add_command(label=f"↺ 恢复({len(self._hidden_account_ids)})", command=self._restore_hidden_accounts)
        menu.add_separator()
        menu.add_command(label="⚙ 设置", command=self._open_settings_dialog)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _open_import_account_menu(self) -> None:
        menu = self._make_menu()
        menu.add_command(label="🌐 浏览器登录", command=self._start_oauth_login)
        menu.add_command(label="📥 导入本机号", command=self._import_local_accounts)
        menu.add_command(label="📄 选auth.json", command=self._import_auth_file_dialog)
        rx = self.btn_add_account.winfo_rootx()
        ry = self.btn_add_account.winfo_rooty() + self.btn_add_account.winfo_height()
        try:
            menu.tk_popup(rx, ry)
        finally:
            menu.grab_release()

    def _start_oauth_login(self) -> None:
        if self._oauth_busy:
            self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] OAuth 登录窗口已在等待中，请先在浏览器完成登录。")
            return
        self._oauth_busy = True
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 正在打开浏览器进行官方 Codex OAuth 登录...")

        def _worker() -> None:
            try:
                info = self.account_mgr.login_via_oauth(
                    timeout_sec=180,
                    log_cb=lambda lvl, msg: self.events.put(("log", (lvl, f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"))),
                )
                self.events.put(("oauth_done", (True, info)))
            except Exception as exc:
                self.events.put(("oauth_done", (False, str(exc))))

        threading.Thread(target=_worker, daemon=True).start()

    def _import_local_accounts(self) -> None:
        cnt = self.account_mgr.auto_bootstrap_local_accounts()
        self._append_log("SUCCESS" if cnt > 0 else "WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 本机扫描导入完成：共导入/更新 {cnt} 个 Codex 账号，正在刷新余额...")
        self._refresh_accounts_async(refresh_online=True)

    def _import_auth_file_dialog(self) -> None:
        fp = filedialog.askopenfilename(
            title="选择 Codex auth.json 文件",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
            parent=self.root,
        )
        if not fp:
            return
        info = self.account_mgr.import_auth_file(Path(fp))
        if info is None:
            messagebox.showwarning("导入失败", "未在该文件中找到有效的 Codex 登录 tokens。", parent=self.root)
            return
        self._append_log("SUCCESS", f"[{datetime.now().strftime('%H:%M:%S')}] 已导入账号 {info.email}，正在刷新余额...")
        self._refresh_accounts_async(refresh_online=True)

    def _launch_isolated_instance_async(self, account_id: str, email: str) -> None:
        self.multi_mgr.max_parallel_instances = self._collect_config().max_parallel_instances
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 正在为 {email} 启动独立多开 Codex 窗口...")

        def _worker() -> None:
            try:
                h = self.multi_mgr.get_isolated_instance(account_id, email)
                h = self.multi_mgr.launch_instance(
                    h,
                    account_mgr=self.account_mgr,
                    log_cb=lambda lvl, msg: self.events.put(("log", (lvl, f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"))),
                )
                self.events.put(("log", ("SUCCESS", f"[{datetime.now().strftime('%H:%M:%S')}] 独立多开窗口已启动：{email} (PID={h.pid})。")))
                projects = load_codex_local_projects(h.codex_home)
                count = sum(len(p.threads) for p in projects)
                note = f"多开本地索引：{len(projects)} 个项目，{count} 条主会话。" if projects else "多开本地索引暂未就绪。"
                if not count:
                    note += "多开同步项目清单，不复制其他实例的对话。"
                self.events.put(("log", ("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] {note}")))
                self.events.put(("refresh_table_only", None))
            except Exception as exc:
                self.events.put(("log", ("ERROR", f"[{datetime.now().strftime('%H:%M:%S')}] 启动多开窗口失败 ({email}): {exc}")))

        threading.Thread(target=_worker, daemon=True).start()

    def _close_isolated_instance_async(self, account_id: str, email: str) -> None:
        def _worker() -> None:
            h = self.multi_mgr.get_isolated_instance(account_id, email)
            try:
                n = self.multi_mgr.close_instance(h)
            except Exception as exc:
                self.events.put(("log", ("WARN", str(exc))))
                return
            self.events.put(("log", ("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已关闭 {email} 的独立多开实例（结束 {n} 个进程）。")))
            self.events.put(("refresh_table_only", None))

        threading.Thread(target=_worker, daemon=True).start()

    def _switch_default_account_async(self, account_id: str, email: str) -> None:
        if self.is_running or self.is_busy_op or self._updating or (self.worker_thread and self.worker_thread.is_alive()):
            self._append_log("WARN", "正在监测或处理其他操作，未切号。请先停止监测或等待操作结束。")
            return
        account = next((a for a in self._last_accounts if a.account_id == account_id), None)
        if not account or account_id in self._hidden_account_ids or account.is_subscription_invalid:
            self._append_log("WARN", "目标账号已隐藏、失效或列表已变化，请刷新。")
            return
        backend = self.var_account_backend.get()
        relay_dir = self.var_relayshift_dir.get()
        self.is_busy_op = True
        self._set_running_ui(False)
        self._append_log("INFO", f"正在核验默认实例，准备切换至 {email}。")

        def _worker() -> None:
            try:
                runner = CodexAutomationRunner(log_file=LOG_PATH, log_cb=lambda lvl, msg: self.events.put(("log", (lvl, msg))))
                changed = runner.switch_default_account(self.account_mgr, self.multi_mgr, account_id, backend, relay_dir)
                note = f"已切换默认账号至 {email}。" if changed else "已是默认账号，未重复启动。"
                self.events.put(("log", ("SUCCESS", note)))
            except Exception as exc:
                self.events.put(("log", ("WARN", "切号未完成：" + redact_secrets(str(exc)))))
            finally:
                self.events.put(("account_switch_done", None))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_project_selected(self, _e: tk.Event) -> None:
        self.var_thread_kw.set("")
        self._sync_thread_dropdown()
        self._save_config()
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已切换目标项目 → {self.var_target_project.get().strip()}。")

    def _on_project_right_click(self, event: tk.Event) -> None:
        menu = self._make_menu()
        menu.add_command(label="↻ 刷项目", command=lambda: self._reload_local_projects(silent=False))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _on_thread_right_click(self, event: tk.Event) -> None:
        menu = self._make_menu()
        menu.add_command(label="✕ 用最新", command=lambda: (self.var_thread_kw.set(""), self._save_config(), self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已清除指定会话，默认使用最新会话。")))
        menu.add_command(label="↻ 刷会话", command=lambda: self._reload_local_projects(silent=False))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _on_log_double_click(self, _event: tk.Event) -> None:
        self._clear_log()

    def _on_log_right_click(self, event: tk.Event) -> None:
        menu = self._make_menu()
        menu.add_command(label="🗑 清空", command=self._clear_log)
        menu.add_command(label="📋 复制", command=self._copy_log)
        menu.add_separator()
        menu.add_command(label="📂 目录", command=self._open_app_dir)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _copy_log(self) -> None:
        try:
            txt = self.txt_log.get("1.0", "end").strip()
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已复制运行日志到剪贴板。")
        except Exception:
            pass

    def _hide_selected_account(self) -> None:
        sel = self.tree_accounts.selection()
        if not sel:
            return
        row_id = sel[0]
        info = self._row_account_map.get(row_id)
        if not info:
            return
        aid, email = info
        self._hidden_account_ids.add(aid)
        if self.active_runner:
            self.active_runner.set_hidden_accounts(self._hidden_account_ids)
        self._update_accounts_table(self._last_accounts)
        self._save_config()
        self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 已从本客户端移除账号 {email}（不动切号工具数据，右键账号区可恢复）。")

    def _restore_hidden_accounts(self) -> None:
        if not self._hidden_account_ids:
            return
        cnt = len(self._hidden_account_ids)
        self._hidden_account_ids.clear()
        if self.active_runner:
            self.active_runner.set_hidden_accounts(self._hidden_account_ids)
        self._save_config()
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已恢复 {cnt} 条隐藏账号记录，正在重新检测余额...")
        self._on_refresh_now_click()

    def _browse_relayshift_dir(self, parent: Optional[tk.Toplevel] = None) -> None:
        d = filedialog.askdirectory(
            title="选择 Cockpit Tools Multi-Relay 安装目录（含 cockpit-cli-bundled.exe）",
            parent=parent or self.root,
        )
        if d:
            self.var_relayshift_dir.set(d)

    def _reload_local_projects(self, silent: bool = False) -> None:
        projects = load_codex_local_projects()
        self._local_projects = projects
        if projects:
            names = [p.name for p in projects]
            self._detected_projects = names
            self.cmb_project.configure(values=names)
            if not self.var_target_project.get().strip():
                self.var_target_project.set(names[0])
            self._sync_thread_dropdown()
            if not silent:
                count = sum(len(p.threads) for p in projects)
                self._append_log("SUCCESS", f"[{datetime.now().strftime('%H:%M:%S')}] 默认实例：{len(projects)} 个项目，{count} 条主会话。")
        elif not silent:
            self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 未找到本地 state_*.sqlite。")

    def _sync_thread_dropdown(self) -> None:
        selected_name = self.var_target_project.get().strip()
        threads: list[str] = [""]
        for p in self._local_projects:
            if p.name == selected_name:
                threads.extend(t.title for t in p.threads)
                break
        self.cmb_thread.configure(values=threads)

    def _open_app_dir(self) -> None:
        try:
            os.startfile(str(APP_DIR))  # type: ignore[attr-defined]
        except Exception as exc:
            self._append_log("ERROR", f"[{datetime.now().strftime('%H:%M:%S')}] 打开目录失败: {exc}")

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def _append_log(self, level: str, line: str) -> None:
        tag = level if level in ("INFO", "SUCCESS", "WARN", "ERROR") else "INFO"
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", redact_secrets(line) + "\n", tag)
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _update_accounts_table(
        self,
        accounts: list[CodexAccountInfo],
        select_aid: Optional[str] = None,
    ) -> None:
        self._last_accounts = list(accounts)
        if self.var_account_backend.get() == "native":
            self._account_priority_order = self.account_mgr.map_legacy_ids(self._account_priority_order, self._prompt_queue)
            self._hidden_account_ids.update(self.account_mgr.map_legacy_ids(list(self._hidden_account_ids), self._prompt_queue))
        visible = [a for a in accounts if a.account_id not in self._hidden_account_ids]
        ordered = sort_accounts_by_priority(visible, priority_order=self._account_priority_order)

        # 将新发现的有效账号自动追加至优先级列表，确保界面顺序与优先级列表严格 1:1 对应
        prio_extended = False
        for acc in ordered:
            if not acc.is_subscription_invalid and acc.account_id not in self._account_priority_order:
                self._account_priority_order.append(acc.account_id)
                prio_extended = True
        if prio_extended:
            if self.active_runner is not None:
                self.active_runner.set_account_priority_order(self._account_priority_order)
            self._save_config()

        for item in self.tree_accounts.get_children():
            self.tree_accounts.delete(item)
        self._row_account_map.clear()
        self._visible_account_ids = []

        active_iso_ids = self.multi_mgr.get_active_instance_account_ids() if hasattr(self, "multi_mgr") else set()
        selected_iid: Optional[str] = None
        for idx, acc in enumerate(ordered):
            h_txt = f"{acc.hourly_pct}%" if acc.hourly_pct is not None else "--"
            w_txt = f"{acc.weekly_pct}%" if acc.weekly_pct is not None else "--"
            tag = "invalid" if acc.is_subscription_invalid else ("usable" if acc.has_usable_quota else "exhausted")
            prio_lbl = f"#{idx + 1} ★" if idx == 0 else f"#{idx + 1}"
            inst_lbl = "✔ 默认" if acc.is_bound else ("⚡ 多开" if acc.account_id in active_iso_ids else "")
            iid = f"acc_{idx}"
            self.tree_accounts.insert(
                "",
                "end",
                iid=iid,
                values=(
                    prio_lbl,
                    acc.email or acc.account_id,
                    inst_lbl,
                    h_txt,
                    w_txt,
                    acc.format_status_text(),
                    acc.format_next_reset(),
                ),
                tags=(tag,),
            )
            self._visible_account_ids.append(acc.account_id)
            self._row_account_map[iid] = (acc.account_id, acc.email or acc.account_id)
            if select_aid and acc.account_id == select_aid:
                selected_iid = iid

        if selected_iid is not None:
            self.tree_accounts.selection_set(selected_iid)
            self.tree_accounts.see(selected_iid)
        self.lbl_acc_tag.configure(text=f"账号 {len(ordered)}")
        if hasattr(self, "cmb_account"):
            acc_vals = ["自动(优先)"] + [a.email or a.account_id for a in ordered if not a.is_subscription_invalid]
            self.cmb_account.configure(values=acc_vals)
            if self.var_target_account.get() not in acc_vals:
                self.var_target_account.set("自动(优先)")

    # ------------------------------------------------------------------
    # 运行、刷新、自检、预览与托盘逻辑
    # ------------------------------------------------------------------
    def _on_refresh_now_click(self) -> None:
        self._reload_local_projects(silent=True)
        if self.is_running and self.active_runner is not None:
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已触发立即唤醒，正在全量扫描账号与余额...")
            self.active_runner.request_refresh()
        else:
            work_st = get_codex_work_status(self.var_target_project.get().strip(), self.var_thread_kw.get().strip())
            self._set_work_badge(work_st.is_working, work_st.uncertain)
            self._refresh_accounts_async(refresh_online=True)

    def _refresh_accounts_async(self, refresh_online: bool = True) -> None:
        self.btn_refresh.set_state(enabled=False)
        backend = self.var_account_backend.get().strip() or "native"
        relay_dir = self.var_relayshift_dir.get().strip()
        hidden_copy = set(self._hidden_account_ids)
        prio_copy = list(self._account_priority_order)
        auto_hide = self.var_auto_hide_expired.get()
        runner = CodexAutomationRunner(log_file=LOG_PATH)

        def worker() -> None:
            try:
                valid, expired = runner.fetch_relayshift_accounts(
                    relayshift_dir=relay_dir,
                    refresh_quota=refresh_online,
                    hidden_account_ids=hidden_copy,
                    auto_hide_expired=auto_hide,
                    priority_order=prio_copy,
                    account_backend=backend,
                )
                self.events.put(("accounts_refreshed", (True, (valid, expired), refresh_online)))
            except Exception as exc:
                self.events.put(("accounts_refreshed", (False, str(exc), refresh_online)))

        threading.Thread(target=worker, daemon=True).start()

    def _set_running_ui(self, running: bool) -> None:
        self.is_running = running
        if running:
            self.btn_toggle_run.set_state(text="停止", icon="■", kind="danger", enabled=True, active_glow=True)
        else:
            self.btn_toggle_run.set_state(text="开始", icon="▶", kind="primary", enabled=not self.is_busy_op, active_glow=False)

    def _start_task(self, *, single_entry: Optional[dict] = None) -> None:
        if self.is_running or self.is_busy_op or self._updating:
            return
        if single_entry is not None and (not self._prompt_queue or self._prompt_queue[0] != single_entry):
            self._append_log("WARN", "队首已变化，取消单条执行。")
            return
        if not self._prompt_queue:
            draft = self._get_editor_text()
            if draft:
                cnt = self.orb_count.get()
                if messagebox.askyesno(
                    "队列为空",
                    f"是否将输入框内容加入队列（×{cnt}）并开始运行？", parent=self.root,
                ):
                    self._prompt_queue.extend(self._make_new_queue_items(draft, cnt))
                    self._sync_queue_change(select_idx=0)
                else:
                    return
            else:
                self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 待发送队列为空，可输入内容入队，或空框点「入队」插入延时。")
                return
        try:
            cfg = self._collect_config(require_nonempty_queue=True)
        except ValueError as exc:
            messagebox.showwarning("配置有误", str(exc), parent=self.root)
            return

        self._save_config(cfg)
        self._next_target = None
        self._set_running_ui(True)
        self._set_phase_pill("运行中", bg=PALETTE["tint"], fg=PALETTE["accent"])
        self._refresh_meta_summary()

        runner = CodexAutomationRunner(
            log_cb=lambda lvl, msg: self.events.put(("log", (lvl, msg))),
            status_cb=lambda data: self.events.put(("status", data)),
            log_file=LOG_PATH,
        )
        self.active_runner = runner
        self._receipt_revision = 0

        def worker() -> None:
            try:
                rc = runner.run(cfg, head_once=single_entry is not None)
                self.events.put(("done", ("finished", rc)))
            except TaskStoppedError:
                runner.log("任务已由用户手动停止。", "WARN")
                self.events.put(("done", ("stopped", 0)))
            except Exception as exc:
                runner.log(f"运行发生错误: {exc}", "ERROR")
                self.events.put(("done", ("error", str(exc))))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _stop_task(self) -> None:
        if not self.is_running or self.active_runner is None:
            return
        self.active_runner.stop()
        self.btn_toggle_run.set_state(enabled=False)
        self._set_phase_pill("停止中", bg=PALETTE["warn_bg"], fg=PALETTE["warn"])

    def _start_inspect(self) -> None:
        if self.is_running or self.is_busy_op or self._updating:
            self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 运行中请先停止任务再执行自检定位。")
            return
        self.is_busy_op = True
        self.btn_toggle_run.set_state(enabled=False)
        self._set_phase_pill("自检中", bg=PALETTE["tint"], fg=PALETTE["accent"])

        self._was_zoomed_before_inspect = self.root.state() == "zoomed"
        try:
            self.root.iconify()
        except Exception:
            pass

        window_kw = self.var_window_kw.get().strip()
        relay_dir = self.var_relayshift_dir.get().strip()
        target_proj = self.var_target_project.get().strip()
        thread_kw = self.var_thread_kw.get().strip()
        hidden_copy = set(self._hidden_account_ids)
        auto_hide = self.var_auto_hide_expired.get()

        runner = CodexAutomationRunner(
            log_cb=lambda lvl, msg: self.events.put(("log", (lvl, msg))),
            log_file=LOG_PATH,
        )

        def worker() -> None:
            try:
                time.sleep(0.3)
                report = runner.inspect(
                    window_keyword=window_kw,
                    relayshift_dir=relay_dir,
                    highlight_project=target_proj,
                    thread_keyword=thread_kw,
                    debug_image_path=DEBUG_IMG_PATH,
                    hidden_account_ids=hidden_copy,
                    auto_hide_expired=auto_hide,
                )
                self.events.put(("inspect_done", report))
            except Exception as exc:
                self.events.put(("inspect_done", InspectReport(ok=False, summary=str(exc))))

        threading.Thread(target=worker, daemon=True).start()

    def _open_preview_window(self) -> None:
        if not DEBUG_IMG_PATH.is_file():
            self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 尚未生成定位预览图，请先从圆形菜单选择「自检」。")
            return

        top = self._create_dialog("定位预览", modal=False)

        img = Image.open(DEBUG_IMG_PATH)
        max_w = min(1160, int(self.root.winfo_screenwidth() * 0.85))
        max_h = min(760, int(self.root.winfo_screenheight() * 0.82))
        ratio = min(max_w / img.width, max_h / img.height, 1.0)
        resized = img.resize((int(img.width * ratio), int(img.height * ratio)), Image.Resampling.LANCZOS)

        photo = ImageTk.PhotoImage(resized)
        self.preview_photo = photo

        lbl = tk.Label(top, image=photo, bg=PALETTE["bg"])
        lbl.pack(padx=10, pady=10)
        lbl.image = photo  # type: ignore[attr-defined]
        top.bind("<Escape>", lambda _e: top.destroy())
        self._present_dialog(top, modal=False)
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已打开定位图（紫框=目标项目｜绿框=输入框｜黄框=额度横幅｜青十字=输入点｜红十字=发送钮）。")

    def _update_countdown_display(self) -> None:
        if self._next_target is None:
            if not self.is_running:
                self.lbl_countdown.configure(text="--:--:--")
            return
        rem = int(max(0, (self._next_target - datetime.now()).total_seconds()))
        mins, secs = divmod(rem, 60)
        hours, mins = divmod(mins, 60)
        self.lbl_countdown.configure(text=f"{hours:02d}:{mins:02d}:{secs:02d}")

    def _short_phase_label(self, phase: str, locked: bool) -> tuple[str, str, str]:
        if locked:
            return "已锁屏", PALETTE["warn_bg"], PALETTE["warn"]
        if "待核实" in phase or "无法确认空闲" in phase:
            return "待核实", PALETTE["warn_bg"], PALETTE["warn"]
        if "等待默认实例" in phase:
            return "等待切号", PALETTE["warn_bg"], PALETTE["warn"]
        if "条件阻塞" in phase or "额度条件" in phase:
            return "额度阻塞", PALETTE["warn_bg"], PALETTE["warn"]
        if "延时" in phase:
            return "延时中", PALETTE["tint"], PALETTE["accent"]
        if "冷却" in phase or "退避" in phase:
            return "冷却中", PALETTE["warn_bg"], PALETTE["warn"]
        if "休眠" in phase or "等待额度" in phase or "低频重扫" in phase or "直睡" in phase or "等待服务端" in phase:
            return "休眠中", PALETTE["tint"], PALETTE["soft_fg"]
        if "工作" in phase:
            return "静默监测", PALETTE["tint"], PALETTE["accent"]
        if "切号" in phase:
            return "切号中", PALETTE["tint"], PALETTE["accent"]
        if "执行" in phase:
            return "发送中", PALETTE["tint"], PALETTE["accent"]
        if "完成" in phase:
            return "已完成", PALETTE["success_bg"], PALETTE["success"]
        return "运行中", PALETTE["tint"], PALETTE["accent"]

    def _poll_events(self) -> None:
        active_burst = False
        try:
            while True:
                kind, payload = self.events.get_nowait()
                active_burst = True
                if kind == "log":
                    lvl, msg = payload
                    self._append_log(lvl, msg)
                elif kind == "work_badge":
                    if self._is_codex_working and not self._work_badge_check:
                        self._set_work_badge(*payload)
                elif kind == "accounts_refreshed":
                    ok, data, was_online = payload
                    self.btn_refresh.set_state(enabled=True)
                    if ok:
                        valid_accs, expired_accs = data
                        if expired_accs:
                            for ex in expired_accs:
                                self._hidden_account_ids.add(ex.account_id)
                                if self.active_runner:
                                    self.active_runner.set_hidden_accounts(self._hidden_account_ids)
                                self._append_log(
                                    "WARN",
                                    f"[{datetime.now().strftime('%H:%M:%S')}] 账号 {ex.email} ({ex.error_reason or '订阅失效'}) 已自动从本客户端移除（不动切号工具）。",
                                )
                            self._save_config()
                        self._update_accounts_table(valid_accs)
                        tag = "在线刷新" if was_online else "缓存读取"
                        self._append_log(
                            "SUCCESS" if was_online else "INFO",
                            f"[{datetime.now().strftime('%H:%M:%S')}] Cockpit Tools {tag}完成：有效账号 {len(valid_accs)} 个。",
                        )
                    else:
                        self._append_log("WARN", f"[{datetime.now().strftime('%H:%M:%S')}] 切号工具读取失败: {data}")
                elif kind == "status":
                    if "hidden_account_ids" in payload and payload["hidden_account_ids"] is not None:
                        self._hidden_account_ids.update(str(x) for x in payload["hidden_account_ids"])
                        self._save_config()
                    if "accounts" in payload and payload["accounts"] is not None:
                        self._update_accounts_table(payload["accounts"])
                    if "completed_cycles" in payload:
                        self._completed_cycles = int(payload["completed_cycles"])
                    if "is_working" in payload and payload["is_working"] is not None:
                        self._set_work_badge(bool(payload["is_working"]), bool(payload.get("work_uncertain")))
                    if "prompt_queue" in payload and payload["prompt_queue"] is not None:
                        updated_q: list[dict[str, Any]] = []
                        current = payload["prompt_queue"]
                        if self.active_runner:
                            self._receipt_revision, current = self.active_runner.queue_with_revision()
                        for raw in current:
                            qi = normalize_queue_item(
                                raw,
                                default_project=self.var_target_project.get().strip(),
                                default_thread=self.var_thread_kw.get().strip(),
                            )
                            if qi is not None:
                                updated_q.append(qi.to_dict())
                        if self._prompt_queue != updated_q:
                            self._prompt_queue = updated_q
                            self._refresh_queue_tree()
                        self._save_config()
                    if "chat_mode" in payload:
                        new_mode = str(payload["chat_mode"])
                        self._chat_mode = new_mode
                        self.mode_pill.set(new_mode, animate=True, notify=False)
                        if new_mode == "continue":
                            self.var_thread_kw.set("")
                        self._refresh_queue_tree()
                        self._save_config()
                    if "next_target" in payload:
                        self._next_target = payload["next_target"]

                    phase = payload.get("phase")
                    locked = payload.get("locked", False)
                    if phase:
                        sp_txt, sp_bg, sp_fg = self._short_phase_label(str(phase), bool(locked))
                        self._set_phase_pill(sp_txt, bg=sp_bg, fg=sp_fg)
                        if "正在执行" in str(phase) or "正在切号" in str(phase):
                            try:
                                if not self._in_tray and self.root.state() != "iconic":
                                    self.root.iconify()
                            except Exception:
                                pass

                    self._refresh_meta_summary()
                    q_cnt = len(self._prompt_queue)
                    if self._next_target is not None:
                        next_str = self._next_target.strftime("%m-%d %H:%M:%S")
                        self._update_tray_tooltip(f"运行中 | 下次 {next_str} | 已发 {self._completed_cycles} / 余 {q_cnt}")
                    elif phase:
                        self._update_tray_tooltip(f"{phase} | 已发 {self._completed_cycles} / 余 {q_cnt}")
                elif kind == "tray_show":
                    self._show_from_tray()
                elif kind == "tray_toggle_run":
                    self._on_toggle_run()
                elif kind == "tray_refresh_now":
                    self._on_refresh_now_click()
                elif kind == "tray_exit":
                    self._quit_completely()
                elif kind == "oauth_done":
                    self._oauth_busy = False
                    ok, res_obj = payload
                    if ok:
                        info: CodexAccountInfo = res_obj
                        self._append_log("SUCCESS", f"[{datetime.now().strftime('%H:%M:%S')}] 官方登录成功：{info.email} (5h={info.hourly_pct}%, 周={info.weekly_pct}%)！")
                        self._refresh_accounts_async(refresh_online=False)
                    else:
                        self._append_log("ERROR", f"[{datetime.now().strftime('%H:%M:%S')}] OAuth 登录失败：{res_obj}")
                elif kind == "account_switch_done":
                    self.is_busy_op = False
                    self._set_running_ui(False)
                    self._refresh_accounts_async(refresh_online=False)
                elif kind == "refresh_table_only":
                    self._update_accounts_table(self._last_accounts)
                elif kind == "refresh_accounts_trigger":
                    self._refresh_accounts_async(refresh_online=bool(payload))
                elif kind == "inspect_done":
                    report: InspectReport = payload
                    self.is_busy_op = False
                    self._set_running_ui(False)
                    try:
                        self._in_tray = False
                        self.root.deiconify()
                        if getattr(self, "_was_zoomed_before_inspect", False):
                            self.root.state("zoomed")
                        self.root.lift()
                        self.root.focus_force()
                    except Exception:
                        pass
                    if report.work_status is not None:
                        self._set_work_badge(report.work_status.is_working, report.work_status.uncertain)
                    if report.accounts:
                        self._update_accounts_table(report.accounts)
                    if report.projects:
                        merged = list(self._detected_projects)
                        for p in report.projects:
                            if p.name and p.name != "__scrolled_partial__" and p.name not in merged:
                                merged.append(p.name)
                        if merged:
                            self._detected_projects = merged
                            self.cmb_project.configure(values=merged)
                            self._sync_thread_dropdown()
                    if report.ok:
                        self._set_phase_pill("自检通过", bg=PALETTE["success_bg"], fg=PALETTE["success"])
                        if report.debug_image_path and Path(report.debug_image_path).is_file():
                            self._open_preview_window()
                    else:
                        self._set_phase_pill("自检失败", bg="#FEE2E2", fg=PALETTE["error"])
                elif kind == "done":
                    status, _info = payload
                    self.active_runner = None
                    self._next_target = None
                    self._set_running_ui(False)
                    self.lbl_countdown.configure(text="--:--:--")
                    if status == "stopped":
                        self._set_phase_pill("已停止", bg=PALETTE["warn_bg"], fg=PALETTE["warn"])
                        self._update_tray_tooltip("待机（已停止）")
                    elif status == "error":
                        self._set_phase_pill("异常", bg="#FEE2E2", fg=PALETTE["error"])
                        self._update_tray_tooltip("运行异常")
                    else:
                        if not self._prompt_queue:
                            self._set_phase_pill("已完成", bg=PALETTE["success_bg"], fg=PALETTE["success"])
                            self._update_tray_tooltip(f"全部完成（共 {self._completed_cycles} 次）")
                        else:
                            self._set_phase_pill("待机", bg=PALETTE["input_bg"], fg=PALETTE["muted"])
                            self._update_tray_tooltip("已结束")
                    self._refresh_meta_summary()
        except queue.Empty:
            pass

        is_hidden = self._in_tray
        if not is_hidden:
            try:
                is_hidden = self.root.state() == "iconic"
            except Exception:
                pass

        if self._work_badge_check and time.monotonic() >= self._work_badge_check:
            self._recheck_work_badge()
        if not is_hidden:
            self._update_countdown_display()

        if active_burst or self.is_busy_op:
            next_ms = 200
        elif self._in_tray:
            next_ms = 350
        elif is_hidden:
            next_ms = 1500
        elif self.is_running and self._next_target is not None:
            next_ms = 1000
        else:
            next_ms = 500
        self.root.after(next_ms, self._poll_events)

    def _update_tray_tooltip(self, detail: str) -> None:
        if getattr(self, "tray_ready", False):
            self.tray.update_tooltip(f"Codex 自动续跑 | {detail}")

    def _hide_to_tray(self, show_tip: bool = True) -> None:
        if self.radial_menu.is_open:
            self.radial_menu.close(immediate=True)
        if not getattr(self, "tray_ready", False):
            self.root.iconify()
            return
        try:
            self._was_zoomed_before_tray = self.root.state() == "zoomed"
        except Exception:
            self._was_zoomed_before_tray = False
        self._in_tray = True
        self._save_config()
        self.root.withdraw()
        self._append_log("INFO", f"[{datetime.now().strftime('%H:%M:%S')}] 已收起到系统托盘后台运行（单击托盘恢复，右键可退出）。")
        if show_tip and not self._tray_balloon_shown:
            self._tray_balloon_shown = True
            status_hint = "任务继续在后台运行" if self.is_running else "已收起到托盘（左键恢复，右键退出）"
            self.tray.show_balloon("Codex 自动续跑", status_hint)

    def _show_from_tray(self) -> None:
        self._in_tray = False
        try:
            self.root.deiconify()
            if self._was_zoomed_before_tray:
                self.root.state("zoomed")
            self.root.lift()
            self.root.focus_force()
            self._update_countdown_display()
        except Exception:
            pass

    def _quit_completely(self) -> None:
        if self.radial_menu.is_open:
            self.radial_menu.close(immediate=True)
        if self.is_running and self.active_runner is not None:
            if self._in_tray:
                self._show_from_tray()
            if not messagebox.askyesno("退出", "监测运行中，确定停止并退出吗？", parent=self.root):
                return
            self.active_runner.stop()
        self._save_config()
        try:
            self.tray.stop()
        except Exception:
            pass
        self.root.destroy()

    def _on_close(self) -> None:
        if self.var_close_to_tray.get() and getattr(self, "tray_ready", False):
            self._hide_to_tray(show_tip=True)
            return
        self._quit_completely()


def main() -> None:
    auto_start = "--autostart" in sys.argv[1:]
    root = tk.Tk()
    CodexClientApp(root, auto_start=auto_start)
    root.mainloop()


if __name__ == "__main__":
    main()
