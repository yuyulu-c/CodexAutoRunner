#!/usr/bin/env python3
"""
樱花粉白高质感动画控件库 (纯 Tkinter Canvas，静止 0% CPU)

包含：
  - SakuraAnimatedButton: 圆角胶囊/正圆按钮，支持按功能定制的专属按压动画：
      * power    (开始/停止): 弹性缩放 + 同心樱花涟漪 + 运行光环
      * spin     (刷新):     360° 顺滑旋转圆环 + 轻涟漪
      * bloom    (圆形菜单): 樱花旋转绽放 + 弹性回弹
      * slide_up (入队):     上滑入队箭头动画 + 轻弹跳
      * drop     (预设):     轻柔下弹动效
  - SakuraSegmentedPill: 丝滑滑块胶囊三段选择器（续旧 / 首新 / 每新），带 ease-out-back 弹性滑动
  - SakuraCountOrb: 圆形交互次数球（左键循环、滚轮微调、右键归 1、双击自定义）
  - SakuraRadialMenu: 真正的透明悬浮圆形花瓣选择菜单（自检 / 预览 / 设置 / 目录 / 托盘），径向绽放与收起动画
"""

from __future__ import annotations

import math
import tkinter as tk
from typing import Callable, Optional

FONT_FAMILY = "Microsoft YaHei UI"

PALETTE = {
    "bg": "#FFF5F8",
    "card": "#FFFFFF",
    "card_border": "#F5CEDD",
    "card_shadow": "#F3D7E3",
    "tint": "#FFEAF2",
    "tint_deep": "#FCDCE9",
    "input_bg": "#FFF9FB",
    "fg": "#4D2237",
    "title": "#631A3E",
    "muted": "#A07287",
    "accent": "#EC4899",
    "accent_hover": "#DB2777",
    "accent_press": "#BE185D",
    "accent_glow": "#FBCFE8",
    "danger": "#F43F5E",
    "danger_hover": "#E11D48",
    "danger_press": "#BE123C",
    "danger_glow": "#FECDD3",
    "soft_btn": "#FCE8F1",
    "soft_hover": "#FAD3E5",
    "soft_press": "#F5B8D4",
    "soft_fg": "#831843",
    "disabled_bg": "#F9EDF2",
    "disabled_fg": "#CCA7B7",
    "success": "#059669",
    "success_bg": "#DCFCE7",
    "warn": "#D97706",
    "warn_bg": "#FEF3C7",
    "error": "#DC2626",
    "white": "#FFFFFF",
}


def _hex_to_rgb(hx: str) -> tuple[int, int, int]:
    h = hx.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_hex(rgb: tuple[float, float, float]) -> str:
    r = max(0, min(255, int(round(rgb[0]))))
    g = max(0, min(255, int(round(rgb[1]))))
    b = max(0, min(255, int(round(rgb[2]))))
    return f"#{r:02x}{g:02x}{b:02x}"


def lerp_color(c1: str, c2: str, t: float) -> str:
    t = max(0.0, min(1.0, t))
    r1, g1, b1 = _hex_to_rgb(c1)
    r2, g2, b2 = _hex_to_rgb(c2)
    return _rgb_to_hex((r1 + (r2 - r1) * t, g1 + (g2 - g1) * t, b1 + (b2 - b1) * t))


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def ease_in_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


def ease_out_back(t: float, overshoot: float = 1.35) -> float:
    t = max(0.0, min(1.0, t))
    c3 = overshoot + 1.0
    return 1.0 + c3 * ((t - 1.0) ** 3) + overshoot * ((t - 1.0) ** 2)


def draw_rounded_rect(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float,
    **kwargs,
) -> int:
    r = max(2.0, min(radius, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    pts = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=20, **kwargs)


class SakuraAnimatedButton(tk.Canvas):
    """
    丝滑圆角胶囊 / 正圆动画按钮。
    悬停柔光上浮，点击触发与按钮语义对应的专属动画，静止时零定时器 0% CPU。
    """

    def __init__(
        self,
        parent: tk.Widget,
        text: str,
        icon: str = "",
        command: Optional[Callable[[], None]] = None,
        right_command: Optional[Callable[[], None]] = None,
        kind: str = "soft",          # primary | danger | soft | ghost
        shape: str = "pill",         # pill | circle
        anim_style: str = "power",   # power | spin | bloom | slide_up | drop
        width: int = 92,
        height: int = 36,
        font_size: int = 9,
        canvas_bg: str = PALETTE["card"],
        dpi_scale: float = 1.0,
    ) -> None:
        self._dpi = dpi_scale
        self._pad = max(4, int(round(5 * dpi_scale)))
        self._bw = width
        self._bh = height
        super().__init__(
            parent,
            width=width + self._pad * 2,
            height=height + self._pad * 2,
            bg=canvas_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._canvas_bg = canvas_bg
        self._text = text
        self._icon = icon
        self._command = command
        self._right_command = right_command
        self._kind = kind
        self._shape = shape
        self._anim_style = anim_style
        self._font_size = font_size
        self._enabled = True
        self._active_glow = False

        # 动画状态变量
        self._hover_t = 0.0
        self._hover_target = 0.0
        self._hover_job: Optional[str] = None

        self._press_anim_t = 1.0      # 0..1 专属触发动画进度
        self._press_job: Optional[str] = None
        self._is_down = False
        self._ripple_right = False

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        if right_command is not None:
            self.bind("<Button-3>", self._on_right_click)

        self._redraw()

    def _colors(self) -> tuple[str, str, str, str, str]:
        if not self._enabled:
            return PALETTE["disabled_bg"], PALETTE["disabled_bg"], PALETTE["disabled_bg"], PALETTE["disabled_fg"], PALETTE["card_border"]
        if self._kind == "primary":
            return PALETTE["accent"], PALETTE["accent_hover"], PALETTE["accent_press"], PALETTE["white"], PALETTE["accent_glow"]
        if self._kind == "danger":
            return PALETTE["danger"], PALETTE["danger_hover"], PALETTE["danger_press"], PALETTE["white"], PALETTE["danger_glow"]
        if self._kind == "ghost":
            return PALETTE["card"], PALETTE["tint"], PALETTE["tint_deep"], PALETTE["soft_fg"], PALETTE["card_border"]
        return PALETTE["soft_btn"], PALETTE["soft_hover"], PALETTE["soft_press"], PALETTE["soft_fg"], PALETTE["accent_glow"]

    def set_state(
        self,
        *,
        text: Optional[str] = None,
        icon: Optional[str] = None,
        kind: Optional[str] = None,
        enabled: Optional[bool] = None,
        active_glow: Optional[bool] = None,
    ) -> None:
        if text is not None:
            self._text = text
        if icon is not None:
            self._icon = icon
        if kind is not None:
            self._kind = kind
        if enabled is not None:
            self._enabled = enabled
            self.configure(cursor="hand2" if enabled else "arrow")
        if active_glow is not None:
            self._active_glow = active_glow
        self._redraw()

    def trigger_feedback(self, is_right: bool = False) -> None:
        self._ripple_right = is_right
        self._press_anim_t = 0.0
        self._step_press_anim()

    def _on_enter(self, _e: tk.Event) -> None:
        if not self._enabled:
            return
        self._hover_target = 1.0
        self._step_hover()

    def _on_leave(self, _e: tk.Event) -> None:
        self._is_down = False
        self._hover_target = 0.0
        self._step_hover()

    def _on_press(self, _e: tk.Event) -> None:
        if not self._enabled:
            return
        self._is_down = True
        self._redraw()

    def _on_release(self, event: tk.Event) -> None:
        if not self._enabled:
            return
        was_down = self._is_down
        self._is_down = False
        inside = 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height()
        if was_down and inside:
            self.trigger_feedback(is_right=False)
            if self._command is not None:
                self._command()
        else:
            self._redraw()

    def _on_right_click(self, _e: tk.Event) -> None:
        if not self._enabled or self._right_command is None:
            return
        self.trigger_feedback(is_right=True)
        self._right_command()

    def _step_hover(self) -> None:
        if self._hover_job is not None:
            try:
                self.after_cancel(self._hover_job)
            except Exception:
                pass
            self._hover_job = None
        diff = self._hover_target - self._hover_t
        if abs(diff) < 0.03:
            self._hover_t = self._hover_target
            self._redraw()
            return
        self._hover_t += diff * 0.28
        self._redraw()
        self._hover_job = self.after(16, self._step_hover)

    def _step_press_anim(self) -> None:
        if self._press_job is not None:
            try:
                self.after_cancel(self._press_job)
            except Exception:
                pass
            self._press_job = None
        step = 0.055 if self._anim_style in ("spin", "bloom") else 0.075
        self._press_anim_t = min(1.0, self._press_anim_t + step)
        self._redraw()
        if self._press_anim_t < 1.0:
            self._press_job = self.after(16, self._step_press_anim)

    def _redraw(self) -> None:
        self.delete("all")
        p = self._pad
        w, h = self._bw, self._bh
        cx = p + w / 2.0
        cy = p + h / 2.0

        base_bg, hov_bg, prs_bg, fg, glow = self._colors()
        ht = ease_out_cubic(self._hover_t)
        pt = self._press_anim_t

        # 1) 弹性缩放与悬停微上浮
        scale = 1.0
        lift_y = -1.2 * ht * self._dpi
        if self._is_down:
            scale = 0.93
            lift_y = 0.8 * self._dpi
        elif pt < 1.0:
            # 弹性回弹曲线 (0.93 -> 1.035 -> 1.0)
            scale = 0.94 + 0.06 * ease_out_back(pt, overshoot=1.6)

        bg = prs_bg if self._is_down else lerp_color(base_bg, hov_bg, ht)
        hw = (w / 2.0) * scale
        hh = (h / 2.0) * scale
        x1, y1 = cx - hw, cy - hh + lift_y
        x2, y2 = cx + hw, cy + hh + lift_y
        rad = hh if self._shape == "circle" else min(hh, 18.0 * self._dpi)

        # 2) 外层柔光环（运行态或悬停或按压扩散涟漪）
        if self._enabled and (ht > 0.08 or self._active_glow):
            glow_pad = (2.2 + 1.8 * ht) * self._dpi
            glow_col = lerp_color(self._canvas_bg, glow, max(0.55 if self._active_glow else 0.0, ht * 0.85))
            if self._shape == "circle":
                r_g = min(hw, hh) + glow_pad
                self.create_oval(cx - r_g, cy + lift_y - r_g, cx + r_g, cy + lift_y + r_g, fill=glow_col, outline="")
            else:
                draw_rounded_rect(self, x1 - glow_pad, y1 - glow_pad, x2 + glow_pad, y2 + glow_pad, rad + glow_pad, fill=glow_col, outline="")

        # 扩散涟漪（power / bloom / spin）
        if pt < 1.0 and self._anim_style in ("power", "spin", "bloom"):
            ep = ease_out_cubic(pt)
            rip_pad = (1.5 + 4.5 * ep) * self._dpi
            rip_col = lerp_color(glow, self._canvas_bg, ep)
            if self._shape == "circle":
                rr = min(hw, hh) + rip_pad
                self.create_oval(cx - rr, cy + lift_y - rr, cx + rr, cy + lift_y + rr, outline=rip_col, width=max(1.5, 2.2 * (1.0 - ep) * self._dpi))
            else:
                draw_rounded_rect(self, x1 - rip_pad, y1 - rip_pad, x2 + rip_pad, y2 + rip_pad, rad + rip_pad, fill="", outline=rip_col, width=max(1.5, 2.2 * (1.0 - ep) * self._dpi))

        # 3) 底部柔和阴影
        if self._enabled and not self._is_down:
            sh_off = 1.6 * self._dpi
            sh_col = lerp_color(self._canvas_bg, PALETTE["card_shadow"], 0.75)
            if self._shape == "circle":
                r0 = min(hw, hh)
                self.create_oval(cx - r0, cy + lift_y + sh_off - r0, cx + r0, cy + lift_y + sh_off + r0, fill=sh_col, outline="")
            else:
                draw_rounded_rect(self, x1, y1 + sh_off, x2, y2 + sh_off, rad, fill=sh_col, outline="")

        # 4) 主体形状
        outline_col = PALETTE["card_border"] if self._kind in ("soft", "ghost") else ""
        if self._shape == "circle":
            r0 = min(hw, hh)
            self.create_oval(cx - r0, cy + lift_y - r0, cx + r0, cy + lift_y + r0, fill=bg, outline=outline_col, width=1)
        else:
            draw_rounded_rect(self, x1, y1, x2, y2, rad, fill=bg, outline=outline_col, width=1 if outline_col else 0)

        # 5) 专属内容动效
        ty = cy + lift_y
        if self._anim_style == "spin" and pt < 1.0:
            # 刷新专属：360° 顺滑旋转圆弧 + 文字
            ang = -360.0 * ease_in_out_cubic(pt)
            icx = x1 + 18.0 * self._dpi if self._text else cx
            ir = 6.2 * self._dpi
            self.create_arc(
                icx - ir, ty - ir, icx + ir, ty + ir,
                start=ang, extent=250, style="arc",
                outline=fg, width=max(1.8, 2.0 * self._dpi),
            )
            if self._text:
                self.create_text(
                    cx + 7.5 * self._dpi, ty, text=self._text, fill=fg,
                    font=(FONT_FAMILY, self._font_size, "bold" if self._kind in ("primary", "danger") else "normal"),
                )
            return

        if self._anim_style == "bloom":
            # 圆形菜单枢纽：旋转五瓣樱花图标 + 短文字
            rot = (72.0 * ease_out_back(pt) if pt < 1.0 else 0.0) + 18.0 * ht
            icx = x1 + 19.0 * self._dpi if self._text else cx
            pr = 4.0 * self._dpi
            dist = 4.2 * self._dpi
            for i in range(5):
                a = math.radians(rot + i * 72.0)
                px = icx + math.cos(a) * dist
                py = ty + math.sin(a) * dist
                self.create_oval(px - pr * 0.68, py - pr * 0.68, px + pr * 0.68, py + pr * 0.68, fill=fg, outline="")
            self.create_oval(icx - 2.0 * self._dpi, ty - 2.0 * self._dpi, icx + 2.0 * self._dpi, ty + 2.0 * self._dpi, fill=bg, outline="")
            if self._text:
                self.create_text(
                    cx + 8.5 * self._dpi, ty, text=self._text, fill=fg,
                    font=(FONT_FAMILY, self._font_size, "bold"),
                )
            return

        if self._anim_style == "slide_up" and pt < 1.0:
            # 入队专属：上滑箭标飞入动效（右键插队首时双倍跃升）
            ep = ease_out_cubic(pt)
            dy = -6.0 * self._dpi * math.sin(ep * math.pi)
            lbl = f"⇈ {self._text}" if self._ripple_right else (f"{self._icon} {self._text}".strip() if self._icon else self._text)
            self.create_text(
                cx, ty + dy, text=lbl, fill=fg,
                font=(FONT_FAMILY, self._font_size, "bold" if self._kind in ("primary", "danger") else "normal"),
            )
            return

        if self._anim_style == "drop" and pt < 1.0:
            ep = ease_out_cubic(pt)
            dy = 3.2 * self._dpi * math.sin(ep * math.pi)
            lbl = f"{self._icon} {self._text}".strip() if self._icon else self._text
            self.create_text(cx, ty + dy, text=lbl, fill=fg, font=(FONT_FAMILY, self._font_size, "bold"))
            return

        # 静态/默认图标+文字渲染
        if self._anim_style == "spin":
            icx = x1 + 18.0 * self._dpi if self._text else cx
            ir = 6.2 * self._dpi
            tilt = -28.0 * ht
            self.create_arc(
                icx - ir, ty - ir, icx + ir, ty + ir,
                start=40 + tilt, extent=265, style="arc",
                outline=fg, width=max(1.8, 2.0 * self._dpi),
            )
            if self._text:
                self.create_text(
                    cx + 7.5 * self._dpi, ty, text=self._text, fill=fg,
                    font=(FONT_FAMILY, self._font_size, "bold" if self._kind in ("primary", "danger") else "normal"),
                )
        else:
            lbl = f"{self._icon} {self._text}".strip() if self._icon else self._text
            self.create_text(
                cx, ty, text=lbl, fill=fg,
                font=(FONT_FAMILY, self._font_size, "bold" if self._kind in ("primary", "danger") else "normal"),
            )


class SakuraSegmentedPill(tk.Canvas):
    """
    丝滑粉白滑块胶囊选择器（如：续旧 | 首新 | 每新），切换时玫粉滑块弹性滑移。
    """

    def __init__(
        self,
        parent: tk.Widget,
        options: list[tuple[str, str]],
        initial_key: str = "",
        on_change: Optional[Callable[[str], None]] = None,
        width: int = 196,
        height: int = 32,
        font_size: int = 9,
        canvas_bg: str = PALETTE["card"],
        dpi_scale: float = 1.0,
    ) -> None:
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=canvas_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._dpi = dpi_scale
        self._pw = width
        self._ph = height
        self._font_size = font_size
        self._pill_items = options
        self._on_change = on_change
        self._keys = [k for k, _ in options]
        self._selected_idx = self._keys.index(initial_key) if initial_key in self._keys else 0
        self._anim_pos = float(self._selected_idx)
        self._anim_start = float(self._selected_idx)
        self._anim_target = float(self._selected_idx)
        self._anim_t = 1.0
        self._anim_job: Optional[str] = None
        self._hover_idx: Optional[int] = None

        self.bind("<Button-1>", self._on_click)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", self._on_leave)
        self._redraw()

    def get(self) -> str:
        return self._keys[self._selected_idx]

    def set(self, key: str, animate: bool = True, notify: bool = False) -> None:
        if key not in self._keys:
            return
        idx = self._keys.index(key)
        if idx == self._selected_idx and self._anim_t >= 1.0:
            return
        self._selected_idx = idx
        if animate:
            self._anim_start = self._anim_pos
            self._anim_target = float(idx)
            self._anim_t = 0.0
            self._step_anim()
        else:
            self._anim_pos = float(idx)
            self._anim_target = float(idx)
            self._anim_t = 1.0
            self._redraw()
        if notify and self._on_change is not None:
            self._on_change(key)

    def _idx_from_x(self, x: float) -> int:
        n = len(self._pill_items)
        seg_w = self._pw / max(1, n)
        return max(0, min(n - 1, int(x // seg_w)))

    def _on_click(self, event: tk.Event) -> None:
        idx = self._idx_from_x(event.x)
        if idx != self._selected_idx:
            self.set(self._keys[idx], animate=True, notify=True)
        elif self._on_change is not None:
            self._on_change(self._keys[idx])

    def _on_motion(self, event: tk.Event) -> None:
        idx = self._idx_from_x(event.x)
        if idx != self._hover_idx:
            self._hover_idx = idx
            self._redraw()

    def _on_leave(self, _e: tk.Event) -> None:
        if self._hover_idx is not None:
            self._hover_idx = None
            self._redraw()

    def _step_anim(self) -> None:
        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None
        self._anim_t = min(1.0, self._anim_t + 0.085)
        eased = ease_out_back(self._anim_t, overshoot=1.05)
        self._anim_pos = self._anim_start + (self._anim_target - self._anim_start) * eased
        self._redraw()
        if self._anim_t < 1.0:
            self._anim_job = self.after(16, self._step_anim)

    def _redraw(self) -> None:
        self.delete("all")
        w, h = self._pw, self._ph
        n = max(1, len(self._pill_items))
        pad = max(2, int(round(3 * self._dpi)))

        # 外胶囊底轨
        draw_rounded_rect(self, 1, 1, w - 1, h - 1, h / 2.0, fill=PALETTE["tint"], outline=PALETTE["card_border"], width=1)

        seg_w = (w - pad * 2) / n

        # 悬停淡粉高亮
        if self._hover_idx is not None and self._hover_idx != self._selected_idx:
            hx1 = pad + self._hover_idx * seg_w + 1
            hx2 = hx1 + seg_w - 2
            draw_rounded_rect(self, hx1, pad, hx2, h - pad, (h - pad * 2) / 2.0, fill=PALETTE["tint_deep"], outline="")

        # 滑动玫粉选中胶囊
        tx1 = pad + self._anim_pos * seg_w
        tx1 = max(pad, min(w - pad - seg_w, tx1))
        tx2 = tx1 + seg_w
        draw_rounded_rect(self, tx1, pad, tx2, h - pad, (h - pad * 2) / 2.0, fill=PALETTE["accent"], outline="")

        # 标签文字
        for i, (_k, lbl) in enumerate(self._pill_items):
            cx = pad + (i + 0.5) * seg_w
            is_sel = abs(self._anim_pos - i) < 0.48
            color = PALETTE["white"] if is_sel else PALETTE["soft_fg"]
            weight = "bold" if is_sel else "normal"
            self.create_text(cx, h / 2.0, text=lbl, fill=color, font=(FONT_FAMILY, self._font_size, weight))


class SakuraCountOrb(tk.Canvas):
    """
    圆形交互次数球（×1）：
      - 左键单击：1 -> 2 -> 3 -> 5 -> 1 循环切换（带轻弹动画）
      - 滚轮滚动：1..50 精准增减
      - 右键单击：一键归 ×1
      - 双击：弹窗自定义次数
    """

    CYCLE = (1, 2, 3, 5)

    def __init__(
        self,
        parent: tk.Widget,
        initial: int = 1,
        on_change: Optional[Callable[[int], None]] = None,
        on_double_click: Optional[Callable[[], None]] = None,
        size: int = 34,
        canvas_bg: str = PALETTE["card"],
        dpi_scale: float = 1.0,
    ) -> None:
        self._dpi = dpi_scale
        self._size = size
        self._pad = max(3, int(round(3 * dpi_scale)))
        super().__init__(
            parent,
            width=size + self._pad * 2,
            height=size + self._pad * 2,
            bg=canvas_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._value = max(1, min(50, int(initial)))
        self._on_change = on_change
        self._on_double_click = on_double_click
        self._hover = False
        self._pop_t = 1.0
        self._pop_job: Optional[str] = None

        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<Button-1>", self._on_click)
        self.bind("<Double-Button-1>", self._on_dbl)
        self.bind("<Button-3>", self._on_right)
        self.bind("<MouseWheel>", self._on_wheel)
        self._redraw()

    def get(self) -> int:
        return self._value

    def set(self, val: int, animate: bool = True) -> None:
        val = max(1, min(50, int(val)))
        self._value = val
        if animate:
            self._pop_t = 0.0
            self._step_pop()
        else:
            self._redraw()
        if self._on_change is not None:
            self._on_change(val)

    def _set_hover(self, hov: bool) -> None:
        self._hover = hov
        self._redraw()

    def _on_click(self, _e: tk.Event) -> None:
        for c in self.CYCLE:
            if c > self._value:
                self.set(c)
                return
        self.set(1)

    def _on_dbl(self, _e: tk.Event) -> None:
        if self._on_double_click is not None:
            self._on_double_click()

    def _on_right(self, _e: tk.Event) -> None:
        self.set(1)

    def _on_wheel(self, event: tk.Event) -> None:
        delta = 1 if event.delta > 0 else -1
        self.set(self._value + delta)

    def _step_pop(self) -> None:
        if self._pop_job is not None:
            try:
                self.after_cancel(self._pop_job)
            except Exception:
                pass
            self._pop_job = None
        self._pop_t = min(1.0, self._pop_t + 0.10)
        self._redraw()
        if self._pop_t < 1.0:
            self._pop_job = self.after(16, self._step_pop)

    def _redraw(self) -> None:
        self.delete("all")
        cx = self._pad + self._size / 2.0
        cy = self._pad + self._size / 2.0
        sc = 1.0 + 0.14 * math.sin(ease_out_cubic(self._pop_t) * math.pi) if self._pop_t < 1.0 else 1.0
        r = (self._size / 2.0) * sc
        bg = PALETTE["soft_hover"] if self._hover else (PALETTE["tint"] if self._value > 1 else PALETTE["input_bg"])
        fg = PALETTE["accent"] if self._value > 1 else PALETTE["soft_fg"]
        outline = PALETTE["accent"] if self._value > 1 else PALETTE["card_border"]
        self.create_oval(cx - r, cy - r, cx + r, cy + r, fill=bg, outline=outline, width=1.4 if self._value > 1 else 1)
        self.create_text(cx, cy, text=f"×{self._value}", fill=fg, font=(FONT_FAMILY, 8, "bold"))


class SakuraRadialMenu:
    """
    樱花粉白扇形轮盘菜单（连续环形扇区，无透明点击死角）：
      - 5 个连续环形扇区环绕中心圆盘，每块外沿带独立柔和强调弧边。
      - 悬停某扇区时该扇区平滑向外弹起放大并切换樱花玫粉高亮，松手立刻触发对应功能。
      - 采用 local grab_set + ButtonPress/ButtonRelease 极坐标命中判定，彻底根除 FocusOut 吞点击问题。
    """

    TRANSPARENT_KEY = "#010203"
    SECTOR_ACCENTS = (
        "#EC4899",  # 樱花玫粉
        "#F472B6",  # 柔花粉
        "#A855F7",  # 丁香淡紫
        "#FB7185",  # 珊瑚粉红
        "#10B981",  # 薄荷青绿
    )

    def __init__(
        self,
        parent: tk.Tk,
        items: list[tuple[str, str, Callable[[], None]]],  # [(icon, label_2to4_chars, callback), ...]
        dpi_scale: float = 1.0,
        center_label: str = "Codex",
    ) -> None:
        self._parent = parent
        self._items = items
        self._dpi = dpi_scale
        self._center_label = center_label
        self._top: Optional[tk.Toplevel] = None
        self._canvas: Optional[tk.Canvas] = None
        self._open_t = 0.0
        self._anim_job: Optional[str] = None
        self._hover_idx: Optional[int] = None
        self._hover_center = False
        self._pressed_idx: Optional[int] = None
        self._sector_pop: list[float] = [0.0] * len(items)

        self._inner_r = 34.0 * dpi_scale
        self._outer_r = 104.0 * dpi_scale
        self._pop_extra = 14.0 * dpi_scale
        self._canvas_size = int(round((self._outer_r + self._pop_extra + 14.0 * dpi_scale) * 2))

    @property
    def is_open(self) -> bool:
        return self._top is not None and self._top.winfo_exists()

    def toggle(self, anchor_widget: tk.Widget) -> None:
        if self.is_open:
            self.close()
            return
        self.open_at(anchor_widget)

    def open_at(self, anchor_widget: tk.Widget) -> None:
        ax = anchor_widget.winfo_rootx() + anchor_widget.winfo_width() // 2
        ay = anchor_widget.winfo_rooty() + anchor_widget.winfo_height() // 2
        self.open_at_point(ax, ay)

    def open_at_point(self, ax: int, ay: int) -> None:
        if self.is_open:
            self.close()

        sz = self._canvas_size
        sw = self._parent.winfo_screenwidth()
        sh = self._parent.winfo_screenheight()
        wx = max(8, min(sw - sz - 8, ax - sz // 2))
        wy = max(8, min(sh - sz - 8, ay - sz // 2))

        top = tk.Toplevel(self._parent)
        top.withdraw()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        try:
            top.attributes("-transparentcolor", self.TRANSPARENT_KEY)
        except Exception:
            pass
        top.configure(bg=self.TRANSPARENT_KEY)
        top.geometry(f"{sz}x{sz}+{wx}+{wy}")

        cv = tk.Canvas(
            top,
            width=sz,
            height=sz,
            bg=self.TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        cv.pack(fill="both", expand=True)

        self._top = top
        self._canvas = cv
        self._open_t = 0.0
        self._hover_idx = None
        self._hover_center = False
        self._pressed_idx = None
        self._sector_pop = [0.0] * len(self._items)

        cv.bind("<Motion>", self._on_motion)
        cv.bind("<ButtonPress-1>", self._on_press)
        cv.bind("<ButtonRelease-1>", self._on_release)
        cv.bind("<Button-3>", lambda _e: self.close())
        top.bind("<Escape>", lambda _e: self.close())
        top.bind("<Deactivate>", lambda _e: self.close() if self._pressed_idx is None else None)

        self._redraw()
        top.update_idletasks()
        top.deiconify()
        top.lift()
        try:
            top.focus_force()
            top.grab_set()
        except Exception:
            pass

        self._step_anim()

    def close(self, immediate: bool = True) -> None:
        _ = immediate
        if self._anim_job is not None and self._top is not None:
            try:
                self._top.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None
        if self._top is not None:
            try:
                self._top.grab_release()
            except Exception:
                pass
            try:
                self._top.destroy()
            except Exception:
                pass
        self._top = None
        self._canvas = None
        self._hover_idx = None
        self._pressed_idx = None

    def _hit_test(self, x: float, y: float) -> tuple[Optional[int], bool, bool]:
        """返回 (sector_idx_or_None, is_center, is_outside)。"""
        cx = self._canvas_size / 2.0
        cy = self._canvas_size / 2.0
        dx = x - cx
        dy = y - cy
        dist = math.hypot(dx, dy)
        if dist <= self._inner_r:
            return None, True, False
        if dist > self._outer_r + self._pop_extra + 6.0 * self._dpi:
            return None, False, True

        n = max(1, len(self._items))
        step = 360.0 / n
        # 顶边正中为第 0 扇区中心 (-90°)，顺时针编号
        ang = (math.degrees(math.atan2(dy, dx)) + 90.0 + step / 2.0) % 360.0
        idx = int(ang // step) % n
        max_r = self._outer_r + self._pop_extra * self._sector_pop[idx] + 4.0 * self._dpi
        if dist <= max_r:
            return idx, False, False
        return None, False, True

    def _on_motion(self, event: tk.Event) -> None:
        idx, is_center, _ = self._hit_test(event.x, event.y)
        if idx != self._hover_idx or is_center != self._hover_center:
            self._hover_idx = idx
            self._hover_center = is_center
            self._ensure_anim_running()

    def _on_press(self, event: tk.Event) -> None:
        idx, is_center, is_out = self._hit_test(event.x, event.y)
        if is_out or is_center:
            self.close()
            return
        self._pressed_idx = idx
        self._hover_idx = idx
        self._redraw()

    def _on_release(self, event: tk.Event) -> None:
        idx, is_center, _ = self._hit_test(event.x, event.y)
        pressed = self._pressed_idx
        self._pressed_idx = None
        if idx is not None and (pressed is None or idx == pressed):
            cb = self._items[idx][2]
            self.close()
            self._parent.after(15, cb)
            return
        if is_center or idx is None:
            self.close()

    def _ensure_anim_running(self) -> None:
        if self._anim_job is None and self._top is not None and self._top.winfo_exists():
            self._step_anim()

    def _step_anim(self) -> None:
        if self._top is None or not self._top.winfo_exists():
            return
        if self._anim_job is not None:
            try:
                self._top.after_cancel(self._anim_job)
            except Exception:
                pass
            self._anim_job = None

        need_more = False
        if self._open_t < 1.0:
            self._open_t = min(1.0, self._open_t + 0.13)
            need_more = True

        for i in range(len(self._items)):
            target = 1.0 if i == self._hover_idx else 0.0
            diff = target - self._sector_pop[i]
            if abs(diff) > 0.02:
                self._sector_pop[i] += diff * 0.34
                need_more = True
            else:
                self._sector_pop[i] = target

        self._redraw()
        if need_more:
            self._anim_job = self._top.after(16, self._step_anim)

    @staticmethod
    def _annular_sector_pts(
        cx: float,
        cy: float,
        r_in: float,
        r_out: float,
        deg_start: float,
        deg_end: float,
        steps: int = 24,
    ) -> list[float]:
        pts: list[float] = []
        for s in range(steps + 1):
            a = math.radians(deg_start + (deg_end - deg_start) * (s / steps))
            pts.extend((cx + math.cos(a) * r_out, cy + math.sin(a) * r_out))
        for s in range(steps, -1, -1):
            a = math.radians(deg_start + (deg_end - deg_start) * (s / steps))
            pts.extend((cx + math.cos(a) * r_in, cy + math.sin(a) * r_in))
        return pts

    def _redraw(self) -> None:
        if self._canvas is None:
            return
        cv = self._canvas
        cv.delete("all")
        t = self._open_t
        if t <= 0.02:
            return

        cx = self._canvas_size / 2.0
        cy = self._canvas_size / 2.0
        sc = 0.25 + 0.75 * ease_out_back(t, overshoot=1.05)

        n = max(1, len(self._items))
        step = 360.0 / n
        gap_deg = 1.6

        # 柔和外圈底盘描边
        bg_r = (self._outer_r + 3.0 * self._dpi) * sc
        cv.create_oval(cx - bg_r, cy - bg_r, cx + bg_r, cy + bg_r, fill=PALETTE["tint"], outline=PALETTE["card_border"], width=1.4)

        # 先画未悬停扇区，最后画悬停扇区使其叠在最上层向外弹出
        draw_order = [i for i in range(n) if i != self._hover_idx]
        if self._hover_idx is not None:
            draw_order.append(self._hover_idx)

        for i in draw_order:
            icon, label, _cb = self._items[i]
            pop = ease_out_cubic(self._sector_pop[i])
            is_hov = (i == self._hover_idx)
            is_prs = (i == self._pressed_idx)
            accent = self.SECTOR_ACCENTS[i % len(self.SECTOR_ACCENTS)]

            deg_mid = -90.0 + i * step
            a0 = deg_mid - step / 2.0 + gap_deg / 2.0
            a1 = deg_mid + step / 2.0 - gap_deg / 2.0

            press_shift = -4.0 * self._dpi if is_prs else 0.0
            r_in = (self._inner_r + 2.5 * self._dpi) * sc
            r_out = (self._outer_r + self._pop_extra * pop + press_shift) * sc

            if is_prs:
                fill_col = PALETTE["accent_press"]
                out_col = PALETTE["white"]
                txt_col = PALETTE["white"]
            elif pop > 0.05:
                fill_col = lerp_color(PALETTE["card"], accent, 0.86 * pop)
                out_col = lerp_color(PALETTE["card_border"], PALETTE["accent_glow"], pop)
                txt_col = PALETTE["white"] if pop > 0.45 else PALETTE["title"]
            else:
                fill_col = PALETTE["card"]
                out_col = PALETTE["card_border"]
                txt_col = PALETTE["title"]

            pts = self._annular_sector_pts(cx, cy, r_in, r_out, a0, a1)
            cv.create_polygon(pts, fill=fill_col, outline=out_col, width=max(1.5, (2.2 if is_hov else 1.2) * self._dpi))

            # 外缘彩色强调弧条（类似参考轮盘的外沿色条）
            arc_w = (4.2 if is_hov else 3.2) * self._dpi * sc
            arc_pts = self._annular_sector_pts(cx, cy, max(r_in, r_out - arc_w), r_out, a0 + 1.0, a1 - 1.0, steps=18)
            arc_col = PALETTE["white"] if is_prs else (lerp_color(accent, PALETTE["white"], 0.25) if is_hov else accent)
            cv.create_polygon(arc_pts, fill=arc_col, outline="")

            if t > 0.40:
                mid_rad = math.radians(deg_mid)
                lbl_r = (r_in + r_out) * 0.51
                lx = cx + math.cos(mid_rad) * lbl_r
                ly = cy + math.sin(mid_rad) * lbl_r
                cv.create_text(lx, ly - 8.5 * self._dpi, text=icon, fill=txt_col, font=(FONT_FAMILY, 10))
                cv.create_text(lx, ly + 8.5 * self._dpi, text=label, fill=txt_col, font=(FONT_FAMILY, 9, "bold"))

        # 中心圆盘（悬停变「✕」提示点击关闭）
        cr = self._inner_r * sc
        c_fill = PALETTE["tint_deep"] if self._hover_center else PALETTE["card"]
        c_border = PALETTE["accent"] if self._hover_center else PALETTE["card_border"]
        c_txt_col = PALETTE["accent_press"] if self._hover_center else PALETTE["title"]
        cv.create_oval(cx - cr, cy - cr, cx + cr, cy + cr, fill=c_fill, outline=c_border, width=max(1.5, 1.8 * self._dpi))
        if t > 0.35:
            cv.create_text(
                cx, cy,
                text="✕" if self._hover_center else self._center_label,
                fill=c_txt_col,
                font=(FONT_FAMILY, 9 if not self._hover_center else 11, "bold"),
            )
