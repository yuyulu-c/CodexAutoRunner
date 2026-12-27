#!/usr/bin/env python3
"""
纯 Win32 API 系统托盘图标模块 (零第三方依赖，64位安全，0% 后台 CPU)

特性：
- 使用 Shell_NotifyIconW 加载自定义 .ico 图标驻留 Windows 系统托盘
- 支持左键单击/双击恢复主窗口、右键原生菜单、气泡提示、动态 Tooltip 更新
- 支持 Explorer 重启后自动恢复托盘图标 (TaskbarCreated)
- 退出时自动调用 NIM_DELETE 清理图标，绝不残留幽灵托盘图标
"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Optional

user32 = ctypes.windll.user32
shell32 = ctypes.windll.shell32
kernel32 = ctypes.windll.kernel32

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 20

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010

NIIF_INFO = 0x00000001
NIIF_NOSOUND = 0x00000010

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040
IDI_APPLICATION = 32512

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

CMD_SHOW = 1001
CMD_TOGGLE_RUN = 1002
CMD_REFRESH_NOW = 1003
CMD_EXIT = 1004


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]


# 显式声明 64 位安全的 Win32 参数与返回值类型
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT

user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT

user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM

user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND

user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL

user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None

user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL

user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL

user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT

user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE

user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
user32.LoadIconW.restype = wintypes.HICON

user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL

user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU

user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL

user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
user32.SetMenuDefaultItem.restype = wintypes.BOOL

user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, wintypes.LPVOID,
]
user32.TrackPopupMenu.restype = wintypes.BOOL

user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL

user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL

user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


class SystemTrayIcon:
    """运行在独立消息循环线程中的 Windows 原生系统托盘图标。"""

    def __init__(
        self,
        icon_path: Optional[Path],
        tooltip: str,
        on_show: Callable[[], None],
        on_toggle_run: Callable[[], None],
        on_refresh_now: Callable[[], None],
        on_exit: Callable[[], None],
        is_running_getter: Callable[[], bool],
    ) -> None:
        self._icon_path = icon_path
        self._tooltip = tooltip[:120]
        self._on_show = on_show
        self._on_toggle_run = on_toggle_run
        self._on_refresh_now = on_refresh_now
        self._on_exit = on_exit
        self._is_running_getter = is_running_getter

        self._hwnd: int = 0
        self._hicon: int = 0
        self._owns_icon = False
        self._wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc_ref = WNDPROC(self._wnd_proc)
        self._ready_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._class_name = f"CodexAutoRunnerTray_{time.time_ns()}"
        self._lock = threading.Lock()
        self._added = False

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        self._ready_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="WinTrayThread", daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=3.0)
        return self._added

    def _load_icon(self) -> int:
        if self._icon_path and self._icon_path.is_file():
            h = user32.LoadImageW(
                None,
                str(self._icon_path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
            if h:
                self._owns_icon = True
                return int(h)
        self._owns_icon = False
        return int(user32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR)))

    def _build_nid(self, flags: int, tip: Optional[str] = None, info_title: str = "", info_text: str = "") -> NOTIFYICONDATAW:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = (self._tooltip if tip is None else tip)[:120]
        if flags & NIF_INFO:
            nid.szInfoTitle = info_title[:60]
            nid.szInfo = info_text[:240]
            nid.dwInfoFlags = NIIF_INFO | NIIF_NOSOUND
            nid.uTimeoutOrVersion = 4000
        return nid

    def _add_icon(self) -> bool:
        with self._lock:
            if not self._hwnd:
                return False
            nid = self._build_nid(NIF_MESSAGE | NIF_ICON | NIF_TIP)
            ok = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
            self._added = ok
            return ok

    def _remove_icon(self) -> None:
        with self._lock:
            if self._hwnd and self._added:
                nid = self._build_nid(0)
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                self._added = False

    def update_tooltip(self, text: str) -> None:
        short = (text or "")[:120]
        if short == self._tooltip:
            return
        self._tooltip = short
        with self._lock:
            if self._hwnd and self._added:
                nid = self._build_nid(NIF_TIP, tip=short)
                shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def show_balloon(self, title: str, message: str) -> None:
        with self._lock:
            if self._hwnd and self._added:
                nid = self._build_nid(NIF_INFO, info_title=title, info_text=message)
                shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _show_context_menu(self) -> None:
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            running = False
            try:
                running = bool(self._is_running_getter())
            except Exception:
                pass

            user32.AppendMenuW(hmenu, MF_STRING, CMD_SHOW, "显示主界面")
            user32.SetMenuDefaultItem(hmenu, CMD_SHOW, 0)
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, CMD_TOGGLE_RUN, "停止任务" if running else "开始智能运行")
            user32.AppendMenuW(hmenu, MF_STRING, CMD_REFRESH_NOW, "刷新账号并立即检测")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, CMD_EXIT, "完全退出程序")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self._hwnd)
            cmd = user32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)

            if cmd == CMD_SHOW:
                self._on_show()
            elif cmd == CMD_TOGGLE_RUN:
                self._on_toggle_run()
            elif cmd == CMD_REFRESH_NOW:
                self._on_refresh_now()
            elif cmd == CMD_EXIT:
                self._on_exit()
        finally:
            user32.DestroyMenu(hmenu)

    def _wnd_proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_TRAYICON:
            ev = lparam & 0xFFFF
            if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._on_show()
                return 0
            if ev == WM_RBUTTONUP:
                self._show_context_menu()
                return 0
        elif msg == self._wm_taskbar_created and self._wm_taskbar_created != 0:
            self._add_icon()
            return 0
        elif msg == WM_CLOSE:
            self._remove_icon()
            user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            self._remove_icon()
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    def _run_loop(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        user32.RegisterClassW(ctypes.byref(wc))

        self._hwnd = int(
            user32.CreateWindowExW(
                0, self._class_name, "CodexAutoRunnerTray", 0,
                0, 0, 0, 0, None, None, hinst, None,
            )
        )
        if not self._hwnd:
            self._ready_event.set()
            return

        self._hicon = self._load_icon()
        self._add_icon()
        self._ready_event.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        self._remove_icon()
        if self._owns_icon and self._hicon:
            user32.DestroyIcon(self._hicon)
            self._hicon = 0
        self._hwnd = 0

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            self._remove_icon()
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
