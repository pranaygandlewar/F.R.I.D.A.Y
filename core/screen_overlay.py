"""
Skydive Visual Screen Overlay for FRIDAY.

Provides a transparent, always-on-top, click-through PyQt6 desktop overlay
for real-time Skydive capabilities:
  - Animated glowing FRIDAY agent cursor & click ripple pulses
  - On-screen directional arrows (point_at), halo circles, highlight boxes
  - Floating tutorial/annotation labels
  - Active task banner + clickable floating STOP pill (also Esc x2 kill switch)

All public methods are strictly thread-safe: calls from worker threads emit
Qt signals delivered on the GUI thread. Physical screen pixel coordinates are
automatically scaled by the primary screen's devicePixelRatio so overlays
align accurately under Windows 125% / 150% / 200% DPI scaling.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from PyQt6.QtCore import Qt, QPointF, QRectF, QTimer, pyqtSignal, QObject
from PyQt6.QtGui import (
    QBrush, QColor, QFont, QGuiApplication, QPainter, QPen, QPolygonF,
    QRadialGradient,
)
from PyQt6.QtWidgets import QApplication, QPushButton, QWidget


@dataclass
class _Annotation:
    kind: str               # "arrow" | "circle" | "box" | "note"
    x: float
    y: float
    w: float = 0.0
    h: float = 0.0
    radius: float = 30.0
    label: str = ""
    color: str = "cyan"     # "cyan" | "amber" | "red" | "green"
    expires_at: float = 0.0


@dataclass
class _Ripple:
    x: float
    y: float
    color: str = "cyan"
    started_at: float = field(default_factory=time.monotonic)
    duration: float = 0.55


_PALETTE = {
    "cyan":  QColor(0, 225, 255),
    "amber": QColor(255, 195, 40),
    "red":   QColor(255, 75, 95),
    "green": QColor(50, 235, 150),
}


class _OverlayCanvas(QWidget):
    """Full-screen transparent click-through painting surface."""

    def __init__(self, on_stop: Optional[Callable[[], None]] = None):
        super().__init__(None)
        self._on_stop = on_stop
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._dpr = 1.0
        self._origin_x = 0.0
        self._origin_y = 0.0
        self._sync_geometry()

        # Agent cursor state (logical Qt coords)
        self._cursor_visible = False
        self._cursor_x = 400.0
        self._cursor_y = 300.0
        self._cursor_tx = 400.0
        self._cursor_ty = 300.0
        self._cursor_label = "FRIDAY"

        # Active banner & annotations
        self._banner = ""
        self._annotations: list[_Annotation] = []
        self._ripples: list[_Ripple] = []
        self._phase = 0.0

        self._timer = QTimer(self)
        self._timer.setInterval(25)  # 40 Hz smooth cursor & ripple
        self._timer.timeout.connect(self._tick)

        # Separate non-click-through floating stop pill shown only during runs
        self._stop_pill = _StopPillWidget(self._handle_stop_click)

    def _sync_geometry(self) -> None:
        scr = QGuiApplication.primaryScreen()
        if scr:
            geo = scr.geometry()
            self._dpr = max(1.0, float(scr.devicePixelRatio() or 1.0))
            self._origin_x = float(geo.x())
            self._origin_y = float(geo.y())
            self.setGeometry(geo)
        else:
            self._dpr = 1.0
            self.setGeometry(0, 0, 1920, 1080)

    def _to_logical(self, phys_x: float, phys_y: float) -> tuple[float, float]:
        """Convert physical desktop pixels (mss/pyautogui) into widget-local logical coords."""
        self._sync_geometry()
        lx = (float(phys_x) / self._dpr) - self._origin_x
        ly = (float(phys_y) / self._dpr) - self._origin_y
        return lx, ly

    def _to_logical_size(self, phys_w: float, phys_h: float) -> tuple[float, float]:
        return float(phys_w) / self._dpr, float(phys_h) / self._dpr

    def _handle_stop_click(self) -> None:
        if self._on_stop:
            try:
                self._on_stop()
            except Exception:
                pass
        self.clear_all()

    def _ensure_active(self) -> None:
        self._sync_geometry()
        if not self.isVisible():
            self.show()
        if not self._timer.isActive():
            self._timer.start()

    # ── Commands (executed on Qt thread) ─────────────────────────────────
    def set_stop_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._on_stop = cb

    def cmd_cursor(self, px: float, py: float, label: str = "FRIDAY") -> None:
        lx, ly = self._to_logical(px, py)
        if not self._cursor_visible:
            self._cursor_x, self._cursor_y = lx, ly
        self._cursor_tx, self._cursor_ty = lx, ly
        self._cursor_label = label or "FRIDAY"
        self._cursor_visible = True
        self._ensure_active()

    def cmd_pulse(self, px: float, py: float, color: str = "cyan") -> None:
        lx, ly = self._to_logical(px, py)
        self._cursor_tx, self._cursor_ty = lx, ly
        self._cursor_x, self._cursor_y = lx, ly
        self._ripples.append(_Ripple(x=lx, y=ly, color=color))
        self._ensure_active()

    def cmd_point(self, px: float, py: float, label: str = "",
                  color: str = "cyan", duration: float = 9.0) -> None:
        lx, ly = self._to_logical(px, py)
        self._annotations.append(_Annotation(
            kind="arrow", x=lx, y=ly, label=label,
            color=color, expires_at=time.monotonic() + max(1.0, duration),
        ))
        self._ensure_active()

    def cmd_circle(self, px: float, py: float, radius: float = 34.0,
                   label: str = "", color: str = "cyan", duration: float = 10.0) -> None:
        lx, ly = self._to_logical(px, py)
        lr = max(14.0, float(radius) / self._dpr)
        self._annotations.append(_Annotation(
            kind="circle", x=lx, y=ly, radius=lr, label=label,
            color=color, expires_at=time.monotonic() + max(1.0, duration),
        ))
        self._ensure_active()

    def cmd_box(self, px: float, py: float, pw: float, ph: float,
                label: str = "", color: str = "cyan", duration: float = 10.0) -> None:
        lx, ly = self._to_logical(px, py)
        lw, lh = self._to_logical_size(pw, ph)
        self._annotations.append(_Annotation(
            kind="box", x=lx, y=ly, w=max(20.0, lw), h=max(20.0, lh),
            label=label, color=color, expires_at=time.monotonic() + max(1.0, duration),
        ))
        self._ensure_active()

    def cmd_note(self, px: float, py: float, text: str,
                 color: str = "cyan", duration: float = 10.0) -> None:
        lx, ly = self._to_logical(px, py)
        self._annotations.append(_Annotation(
            kind="note", x=lx, y=ly, label=text,
            color=color, expires_at=time.monotonic() + max(1.0, duration),
        ))
        self._ensure_active()

    def cmd_banner(self, text: str) -> None:
        self._banner = str(text or "").strip()
        if self._banner:
            self._ensure_active()
            self._stop_pill.show_near_top(self.geometry())
        else:
            self._stop_pill.hide()
            if not self._annotations and not self._cursor_visible and not self._ripples:
                self._timer.stop()
                self.hide()
        self.update()

    def clear_all(self) -> None:
        self._cursor_visible = False
        self._banner = ""
        self._annotations.clear()
        self._ripples.clear()
        self._stop_pill.hide()
        self._timer.stop()
        self.hide()

    # ── Tick & Paint ──────────────────────────────────────────────────────
    def _tick(self) -> None:
        now = time.monotonic()
        self._phase += 0.16

        # Smooth cursor glide
        if self._cursor_visible:
            self._cursor_x += (self._cursor_tx - self._cursor_x) * 0.42
            self._cursor_y += (self._cursor_ty - self._cursor_y) * 0.42

        # Prune expired annotations & ripples
        self._annotations = [a for a in self._annotations if a.expires_at > now]
        self._ripples = [r for r in self._ripples if (now - r.started_at) < r.duration]

        if (not self._cursor_visible and not self._banner
                and not self._annotations and not self._ripples):
            self._timer.stop()
            self._stop_pill.hide()
            self.hide()
            return

        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        now = time.monotonic()

        # 1. Active Skydive HUD Banner at top center
        if self._banner:
            W = self.width()
            bw = min(560, max(280, len(self._banner) * 8 + 70))
            bx = (W - bw) / 2.0
            by = 12.0
            p.setBrush(QBrush(QColor(4, 14, 28, 225)))
            p.setPen(QPen(QColor(0, 220, 255, 220), 1.4))
            p.drawRoundedRect(QRectF(bx, by, bw, 32), 16, 16)
            # Pulsing dot
            pulse = 0.55 + 0.45 * math.sin(self._phase * 1.5)
            p.setBrush(QBrush(QColor(0, 240, 255, int(180 + 75 * pulse))))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(bx + 18, by + 16), 4.5, 4.5)
            p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            p.setPen(QPen(QColor(220, 248, 255), 1))
            p.drawText(QRectF(bx + 30, by, bw - 42, 32),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                       self._banner[:68])

        # 2. Annotations (arrows, circles, boxes, notes)
        for ann in self._annotations:
            col = _PALETTE.get(ann.color, _PALETTE["cyan"])
            pulse = 0.65 + 0.35 * math.sin(self._phase * 1.4)
            rem = max(0.0, ann.expires_at - now)
            fade = min(1.0, rem / 0.8) if rem < 0.8 else 1.0

            if ann.kind == "circle":
                r = ann.radius + 3.0 * pulse
                grad = QRadialGradient(QPointF(ann.x, ann.y), r + 14)
                grad.setColorAt(0.0, QColor(col.red(), col.green(), col.blue(), 0))
                grad.setColorAt(0.65, QColor(col.red(), col.green(), col.blue(), int(70 * fade)))
                grad.setColorAt(1.0, QColor(col.red(), col.green(), col.blue(), 0))
                p.setBrush(QBrush(grad))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawEllipse(QPointF(ann.x, ann.y), r + 14, r + 14)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), int(235 * fade)), 2.5))
                p.drawEllipse(QPointF(ann.x, ann.y), r, r)
                if ann.label:
                    self._draw_badge(p, ann.x, ann.y - r - 28, ann.label, col, fade)

            elif ann.kind == "box":
                rect = QRectF(ann.x, ann.y, ann.w, ann.h)
                p.setBrush(QBrush(QColor(col.red(), col.green(), col.blue(), int(26 * fade))))
                p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), int(220 * fade)), 2.2))
                p.drawRoundedRect(rect, 6, 6)
                if ann.label:
                    self._draw_badge(p, ann.x + ann.w / 2.0, max(44.0, ann.y - 28), ann.label, col, fade)

            elif ann.kind == "arrow":
                # Bouncing pointer pointing down-right at (ann.x, ann.y)
                off = 7.0 * math.sin(self._phase * 1.8)
                tip_x, tip_y = ann.x, ann.y
                tail_x, tail_y = ann.x - 42 - off, ann.y - 42 - off
                # Target ring
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), int(210 * fade)), 2.0))
                p.drawEllipse(QPointF(tip_x, tip_y), 12 + 4 * pulse, 12 + 4 * pulse)
                # Arrow shaft
                p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), int(245 * fade)), 3.0))
                p.drawLine(QPointF(tail_x, tail_y), QPointF(tip_x - 4, tip_y - 4))
                # Arrowhead
                poly = QPolygonF([
                    QPointF(tip_x, tip_y),
                    QPointF(tip_x - 14, tip_y - 4),
                    QPointF(tip_x - 4, tip_y - 14),
                ])
                p.setBrush(QBrush(QColor(col.red(), col.green(), col.blue(), int(250 * fade))))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawPolygon(poly)
                if ann.label:
                    self._draw_badge(p, tail_x, tail_y - 26, ann.label, col, fade)

            elif ann.kind == "note":
                if ann.label:
                    self._draw_badge(p, ann.x, ann.y, ann.label, col, fade)

        # 3. Click ripples
        for rip in self._ripples:
            t = min(1.0, (now - rip.started_at) / rip.duration)
            col = _PALETTE.get(rip.color, _PALETTE["cyan"])
            rad = 8.0 + t * 38.0
            a = int((1.0 - t) * 230)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), a), 2.5 * (1.0 - 0.5 * t)))
            p.drawEllipse(QPointF(rip.x, rip.y), rad, rad)

        # 4. Agent cursor
        if self._cursor_visible:
            cx, cy = self._cursor_x, self._cursor_y
            glow = QRadialGradient(QPointF(cx, cy), 20.0)
            glow.setColorAt(0.0, QColor(0, 230, 255, 130))
            glow.setColorAt(1.0, QColor(0, 180, 255, 0))
            p.setBrush(QBrush(glow))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(cx, cy), 20.0, 20.0)

            arrow = QPolygonF([
                QPointF(cx, cy),
                QPointF(cx + 5, cy + 19),
                QPointF(cx + 10, cy + 13),
                QPointF(cx + 18, cy + 12),
            ])
            p.setBrush(QBrush(QColor(0, 235, 255, 245)))
            p.setPen(QPen(QColor(255, 255, 255, 240), 1.4))
            p.drawPolygon(arrow)

            if self._cursor_label:
                self._draw_badge(p, cx + 22, cy + 20, self._cursor_label, _PALETTE["cyan"], 1.0, align_center=False)

        p.end()

    def _draw_badge(self, p: QPainter, x: float, y: float, text: str,
                    col: QColor, fade: float, align_center: bool = True) -> None:
        txt = str(text or "")[:54]
        w = max(72.0, len(txt) * 7.2 + 20.0)
        h = 22.0
        bx = x - (w / 2.0 if align_center else 0.0)
        bx = max(8.0, min(self.width() - w - 8.0, bx))
        by = max(8.0, min(self.height() - h - 8.0, y))
        p.setBrush(QBrush(QColor(4, 14, 28, int(230 * fade))))
        p.setPen(QPen(QColor(col.red(), col.green(), col.blue(), int(225 * fade)), 1.2))
        p.drawRoundedRect(QRectF(bx, by, w, h), 6, 6)
        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(QPen(QColor(230, 250, 255, int(245 * fade)), 1))
        p.drawText(QRectF(bx + 6, by, w - 12, h),
                   Qt.AlignmentFlag.AlignCenter, txt)


class _StopPillWidget(QWidget):
    """Small clickable floating button to stop an active Skydive desktop task."""

    def __init__(self, on_click: Callable[[], None]):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        btn = QPushButton("■ STOP  (Esc×2)", self)
        btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setStyleSheet("""
            QPushButton {
                color: #ffe8ec;
                background: rgba(165, 22, 46, 232);
                border: 1.5px solid #ff5c7a;
                border-radius: 14px;
                padding: 5px 12px;
            }
            QPushButton:hover {
                background: rgba(210, 32, 62, 245);
                border-color: #ffffff;
            }
        """)
        btn.clicked.connect(on_click)
        btn.adjustSize()
        self.resize(btn.size())

    def show_near_top(self, screen_geo) -> None:
        x = screen_geo.x() + screen_geo.width() - self.width() - 18
        y = screen_geo.y() + 14
        self.move(x, y)
        if not self.isVisible():
            self.show()


class _OverlayBridge(QObject):
    """Thread-safe signal bridge into the GUI-thread _OverlayCanvas."""

    _sig = pyqtSignal(str, tuple, dict)

    def __init__(self):
        super().__init__()
        self._canvas: Optional[_OverlayCanvas] = None
        self._on_stop: Optional[Callable[[], None]] = None
        self._sig.connect(self._dispatch)

    def bind(self) -> None:
        if QApplication.instance() is None:
            return
        if self._canvas is None:
            self._canvas = _OverlayCanvas(on_stop=self._on_stop)

    def set_stop_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._on_stop = cb
        if self._canvas is not None:
            self._canvas.set_stop_callback(cb)

    def _dispatch(self, op: str, args: tuple, kwargs: dict) -> None:
        if self._canvas is None:
            self.bind()
        if self._canvas is None:
            return
        fn = getattr(self._canvas, op, None)
        if fn:
            fn(*args, **kwargs)

    def _emit(self, op: str, *args, **kwargs) -> None:
        if QApplication.instance() is None:
            return
        self._sig.emit(op, args, kwargs)

    def cursor_to(self, x: float, y: float, label: str = "FRIDAY") -> None:
        self._emit("cmd_cursor", x, y, label=label)

    def click_pulse(self, x: float, y: float, color: str = "cyan") -> None:
        self._emit("cmd_pulse", x, y, color=color)

    def point_at(self, x: float, y: float, label: str = "",
                 color: str = "cyan", duration: float = 9.0) -> None:
        self._emit("cmd_point", x, y, label=label, color=color, duration=duration)

    def circle(self, x: float, y: float, radius: float = 34.0,
               label: str = "", color: str = "cyan", duration: float = 10.0) -> None:
        self._emit("cmd_circle", x, y, radius=radius, label=label, color=color, duration=duration)

    def highlight_box(self, x: float, y: float, w: float, h: float,
                      label: str = "", color: str = "cyan", duration: float = 10.0) -> None:
        self._emit("cmd_box", x, y, w, h, label=label, color=color, duration=duration)

    def annotate(self, x: float, y: float, text: str,
                 color: str = "cyan", duration: float = 10.0) -> None:
        self._emit("cmd_note", x, y, text, color=color, duration=duration)

    def set_banner(self, text: str) -> None:
        self._emit("cmd_banner", text)

    def clear(self) -> None:
        self._emit("clear_all")


_BRIDGE: Optional[_OverlayBridge] = None


def get_overlay() -> _OverlayBridge:
    global _BRIDGE
    if _BRIDGE is None:
        _BRIDGE = _OverlayBridge()
    return _BRIDGE
