"""
actions/skydive_agent.py — Real-Time Desktop Collaborator & Computer-Use Agent (Skydive Mode).

Brings OpenAI Skydive-level desktop capabilities natively to FRIDAY on Windows/macOS/Linux:
  1. Continuous live screen streaming (`watch_screen` / `stop_watch`) into Gemini Live
  2. Visual Guidance / Tutor Mode (`guide`) — draws glowing arrows, circles & boxes on screen
  3. Zero-API Cross-App Execution (`act`) — multi-step fast batching with hybrid Vision + UIA
  4. Animated Agent Cursor & Click Ripples (`core/screen_overlay.py`)
  5. Human-in-the-Loop Safety & Instant Overrides:
       - Physical mouse takeover detection (moving mouse > 35px halts agent)
       - Global double-Escape (Esc x2 within 650ms) kill switch
       - Floating always-on-top STOP pill & voice interrupt support
       - High-stakes action gate via `core/confirm.py` before delete/send/pay/submit
"""
from __future__ import annotations

import ctypes
import io
import json
import math
import platform
import re
import threading
import time
from typing import Any, Optional

from core import confirm as confirm_gate
from core.screen_overlay import get_overlay

_OS = platform.system()

try:
    import pyautogui
    pyautogui.FAILSAFE = True
    pyautogui.PAUSE = 0.03
    _PYAUTOGUI = True
except ImportError:
    _PYAUTOGUI = False

try:
    import mss
    import PIL.Image
    _VISION_OK = True
except ImportError:
    _VISION_OK = False

try:
    import pyperclip
    _PYPERCLIP = True
except ImportError:
    _PYPERCLIP = False

# ── Active run & abort state ─────────────────────────────────────────────────
_run_lock = threading.Lock()
_abort_event = threading.Event()
_abort_reason = ""
_active_run = False

_RISKY_WORDS = (
    "delete", "remove permanently", "empty recycle", "format",
    "send email", "send message", "submit payment", "pay now",
    "buy now", "place order", "purchase", "confirm order",
    "unsubscribe", "deactivate", "wipe", "uninstall",
)


def abort_skydive(reason: str = "Stopped by user.") -> None:
    """Thread-safe kill switch called by Esc x2, Stop pill, mouse takeover, or voice interrupt."""
    global _abort_reason
    _abort_reason = reason or "Stopped by user."
    _abort_event.set()
    try:
        get_overlay().clear()
    except Exception:
        pass


def is_skydive_active() -> bool:
    return _active_run and not _abort_event.is_set()


# ── Double-Escape global kill switch (Windows) ───────────────────────────────
class _DoubleEscWatcher:
    """Polls VK_ESCAPE (0x1B) while a Skydive task runs; double tap stops immediately."""

    def __init__(self, stop_event: threading.Event):
        self._stop = stop_event
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if _OS != "Windows":
            return
        self._thread = threading.Thread(target=self._loop, name="skydive-esc-watch", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        VK_ESCAPE = 0x1B
        was_down = False
        last_tap = 0.0
        user32 = ctypes.windll.user32
        while not self._stop.is_set() and not _abort_event.is_set():
            try:
                down = bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)
                if down and not was_down:
                    now = time.monotonic()
                    if (now - last_tap) <= 0.65:
                        abort_skydive("Halted by double-Escape (Esc×2).")
                        return
                    last_tap = now
                was_down = down
            except Exception:
                return
            time.sleep(0.03)


# ── Physical screen capture & DPI-safe normalized mapping ────────────────────
def _screen_size_phys() -> tuple[int, int]:
    if _PYAUTOGUI:
        sz = pyautogui.size()
        return int(sz.width), int(sz.height)
    if _VISION_OK:
        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            return int(mon["width"]), int(mon["height"])
    return 1920, 1080


def _capture_desktop_jpeg(max_w: int = 1280, max_h: int = 800) -> tuple[bytes, int, int]:
    """Capture primary desktop and return (jpeg_bytes, phys_w, phys_h)."""
    if not _VISION_OK:
        raise RuntimeError("mss and Pillow are required for Skydive desktop vision.")
    with mss.mss() as sct:
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        shot = sct.grab(mon)
        phys_w, phys_h = int(mon["width"]), int(mon["height"])
        img = PIL.Image.frombytes("RGB", shot.size, shot.rgb)
    img.thumbnail((max_w, max_h), PIL.Image.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82, optimize=False)
    return buf.getvalue(), phys_w, phys_h


def _norm_to_phys(nx: float, ny: float, phys_w: int, phys_h: int) -> tuple[int, int]:
    x = max(0, min(phys_w - 1, int(round((float(nx) / 1000.0) * phys_w))))
    y = max(0, min(phys_h - 1, int(round((float(ny) / 1000.0) * phys_h))))
    return x, y


# ── Lightweight Windows UIA context (non-blocking best-effort) ───────────────
def _active_window_context(phys_w: int, phys_h: int) -> str:
    """Collect active window title + top clickable UIA element hints quickly."""
    if _OS != "Windows":
        return ""
    lines: list[str] = []

    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        ln = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
        title = ""
        if ln > 0:
            buf = ctypes.create_unicode_buffer(ln + 1)
            ctypes.windll.user32.GetWindowTextW(hwnd, buf, ln + 1)
            title = buf.value.strip()
        lines.append(f"Foreground Window: {title or 'Desktop'}")
    except Exception:
        return ""

    def _probe():
        try:
            from pywinauto import Desktop
            win = Desktop(backend="uia").window(handle=hwnd)
            count = 0
            for ctrl in win.descendants():
                if count >= 28:
                    break
                try:
                    ctype = ctrl.friendly_class_name()
                    if ctype not in ("Button", "Edit", "MenuItem", "TabItem",
                                     "CheckBox", "RadioButton", "ComboBox", "Hyperlink",
                                     "ListItem", "TreeItem"):
                        continue
                    name = (ctrl.window_text() or "").strip()
                    if not name:
                        continue
                    rect = ctrl.rectangle()
                    if rect.width() <= 2 or rect.height() <= 2:
                        continue
                    cx = int(((rect.left + rect.right) / 2.0) * 1000.0 / phys_w)
                    cy = int(((rect.top + rect.bottom) / 2.0) * 1000.0 / phys_h)
                    if 0 <= cx <= 1000 and 0 <= cy <= 1000:
                        lines.append(f"  - [{ctype}] \"{name[:36]}\" @ ({cx},{cy})")
                        count += 1
                except Exception:
                    continue
        except Exception:
            pass

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(timeout=0.55)
    return "\n".join(list(lines))


# ── Vision Planning Call ─────────────────────────────────────────────────────
def _extract_json(raw: str) -> dict | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2:
            text = "\n".join(lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:]).strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return None


def _plan_steps(task: str, jpeg_bytes: bytes, phys_w: int, phys_h: int,
                uia_hint: str, history: list[str], speed: str) -> dict:
    from google.genai import types as gtypes
    from core import gemini

    max_batch = 4 if speed == "fast" else 2
    hist_txt = "\n".join(f"  {i+1}. {h}" for i, h in enumerate(history[-8:])) or "  (none yet)"

    prompt = f"""You are FRIDAY Skydive, a real-time desktop computer-use agent.
Screen resolution: {phys_w}x{phys_h}.
ALL coordinates MUST be normalized integers 0..1000 relative to the full screenshot (0,0 = top-left, 1000,1000 = bottom-right).

Task: {task}
History of steps already taken:
{hist_txt}

{uia_hint}

Respond with strict JSON ONLY (no markdown):
{{
  "done": false,
  "status": "brief status or final summary for the user",
  "steps": [
    {{
      "op": "click | double_click | right_click | move | drag | type | smart_type | hotkey | press | scroll | wait",
      "x": 500,
      "y": 500,
      "x2": 600,
      "y2": 600,
      "text": "...",
      "keys": "ctrl+s",
      "key": "enter",
      "direction": "down",
      "amount": 3,
      "seconds": 0.5,
      "label": "what element is being operated",
      "high_stakes": false
    }}
  ]
}}

Rules:
- Return up to {max_batch} consecutive safe steps if confident (e.g. click an input then smart_type then press enter), otherwise 1 step so you can verify visually.
- If the task is ALREADY complete on screen, set "done": true and "steps": [].
- Mark "high_stakes": true if clicking/pressing triggers permanent deletion, sending an email/message, payment/checkout, or system power change.
- For typing into an input field, prefer click first then smart_type.
"""
    resp = gemini.call(
        [gtypes.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"), prompt],
        tier=gemini.FAST,
        timeout_ms=25_000,
    )
    if resp is None:
        return {"done": False, "status": "Gemini vision unreachable.", "steps": []}
    parsed = _extract_json(resp.text or "")
    if not parsed:
        return {"done": False, "status": "Could not parse vision plan.", "steps": []}
    return parsed


def _locate_for_guide(target_desc: str, jpeg_bytes: bytes, phys_w: int, phys_h: int,
                      uia_hint: str) -> dict:
    from google.genai import types as gtypes
    from core import gemini

    prompt = f"""You are FRIDAY Skydive in Visual Guide / Tutor mode.
Screen resolution: {phys_w}x{phys_h}.
Locate the UI element or region matching the user's question: "{target_desc}"
{uia_hint}

Return strict JSON ONLY (no markdown) with normalized 0..1000 coordinates:
{{
  "found": true,
  "x": 500,
  "y": 500,
  "box": [460, 480, 540, 520],
  "label": "Short caption (max 36 chars)",
  "explanation": "Concise 1-2 sentence explanation telling the user where it is and what it does."
}}
If not visible on screen right now, set "found": false and explain briefly in "explanation"."""

    resp = gemini.call(
        [gtypes.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"), prompt],
        tier=gemini.FAST,
        timeout_ms=20_000,
    )
    if resp is None:
        return {"found": False, "explanation": "Vision model is currently unavailable."}
    return _extract_json(resp.text or "") or {"found": False, "explanation": "Could not locate element."}


# ── Safe Step Executor with Takeover Detection & Confirmation Gate ───────────
def _is_high_stakes_step(step: dict) -> bool:
    if step.get("high_stakes"):
        return True
    op = str(step.get("op", "")).lower()
    txt = f"{step.get('label', '')} {step.get('text', '')} {step.get('keys', '')}".lower()
    if op == "hotkey" and any(k in txt for k in ("shift+del", "alt+f4")):
        return True
    return any(w in txt for w in _RISKY_WORDS)


def _execute_step(step: dict, phys_w: int, phys_h: int,
                  last_synth_pos: Optional[tuple[int, int]]) -> tuple[str, Optional[tuple[int, int]], bool]:
    """Execute one step. Returns (log_line, new_synth_pos, halted_for_confirm_or_user)."""
    if not _PYAUTOGUI:
        return "pyautogui not installed.", last_synth_pos, True

    # Check physical mouse takeover before moving
    if last_synth_pos is not None:
        cur = pyautogui.position()
        dist = math.hypot(cur.x - last_synth_pos[0], cur.y - last_synth_pos[1])
        if dist > 35.0:
            abort_skydive("Stopped — you moved the mouse and took control.")
            return "User took manual mouse control.", last_synth_pos, True

    if _abort_event.is_set():
        return _abort_reason or "Aborted.", last_synth_pos, True

    op = str(step.get("op", "")).lower().strip()
    label = str(step.get("label", "") or op).strip()
    overlay = get_overlay()

    # High-stakes confirmation gate
    if _is_high_stakes_step(step):
        if "x" in step and "y" in step:
            px, py = _norm_to_phys(step["x"], step["y"], phys_w, phys_h)
            overlay.circle(px, py, radius=38, label=f"CONFIRM: {label}", color="red", duration=25.0)
        overlay.set_banner(f"SKYDIVE PAUSED — Awaiting confirmation: {label}")
        title = "Confirm High-Stakes Screen Action"
        detail = f"FRIDAY Skydive is about to perform: {label} ({op}). Proceed?"

        def _do_deferred() -> str:
            return f"Confirmed: {label}. Ask FRIDAY to proceed with the next step if needed."

        msg = confirm_gate.request("skydive_high_stakes", title, detail, _do_deferred)
        return msg, last_synth_pos, True

    overlay.set_banner(f"SKYDIVE · {label[:46]}  [Esc×2 to stop]")

    if op in ("click", "double_click", "right_click", "move"):
        px, py = _norm_to_phys(step.get("x", 500), step.get("y", 500), phys_w, phys_h)
        overlay.cursor_to(px, py, label=label[:24])
        pyautogui.moveTo(px, py, duration=0.16)
        new_pos = (px, py)
        if op == "move":
            return f"Moved cursor to {label} ({px},{py})", new_pos, False
        btn = "right" if op == "right_click" else "left"
        clicks = 2 if op == "double_click" else 1
        overlay.click_pulse(px, py, color="amber" if btn == "right" else "cyan")
        pyautogui.click(px, py, button=btn, clicks=clicks)
        return f"{op} '{label}' @ ({px},{py})", new_pos, False

    if op == "drag":
        x1, y1 = _norm_to_phys(step.get("x", 500), step.get("y", 500), phys_w, phys_h)
        x2, y2 = _norm_to_phys(step.get("x2", 500), step.get("y2", 500), phys_w, phys_h)
        overlay.cursor_to(x1, y1, label="DRAG")
        pyautogui.moveTo(x1, y1, duration=0.15)
        overlay.click_pulse(x1, y1, color="cyan")
        overlay.cursor_to(x2, y2, label=label[:22])
        pyautogui.dragTo(x2, y2, duration=0.35, button="left")
        overlay.click_pulse(x2, y2, color="cyan")
        return f"Dragged ({x1},{y1}) → ({x2},{y2})", (x2, y2), False

    if op in ("type", "smart_type"):
        text = str(step.get("text", ""))
        if op == "smart_type" and _PYPERCLIP:
            paste_key = "command" if _OS == "Darwin" else "ctrl"
            pyautogui.hotkey(paste_key, "a")
            time.sleep(0.05)
            pyperclip.copy(text)
            time.sleep(0.05)
            pyautogui.hotkey(paste_key, "v")
        else:
            pyautogui.typewrite(text, interval=0.015)
        return f"Typed '{text[:36]}'", last_synth_pos, False

    if op == "hotkey":
        raw = step.get("keys", "")
        keys = [k.strip().lower() for k in raw.split("+")] if isinstance(raw, str) else list(raw)
        if keys:
            pyautogui.hotkey(*keys)
        return f"Hotkey {'+'.join(keys)}", last_synth_pos, False

    if op == "press":
        key = str(step.get("key", "enter")).strip().lower()
        pyautogui.press(key)
        return f"Pressed {key}", last_synth_pos, False

    if op == "scroll":
        direction = str(step.get("direction", "down")).lower()
        amount = int(step.get("amount", 4))
        clicks = amount * 120 if direction in ("up", "right") else -amount * 120
        if direction in ("up", "down"):
            pyautogui.scroll(clicks)
        else:
            pyautogui.hscroll(amount if direction == "right" else -amount)
        return f"Scrolled {direction} ×{amount}", last_synth_pos, False

    if op == "wait":
        secs = min(5.0, max(0.1, float(step.get("seconds", 0.6))))
        time.sleep(secs)
        return f"Waited {secs:.1f}s", last_synth_pos, False

    return f"Skipped unknown op '{op}'", last_synth_pos, False


# ── Main Tool Handler ────────────────────────────────────────────────────────
def skydive(parameters: dict = None, player=None, speak=None,
            response=None, session_memory=None) -> str:
    global _active_run, _abort_reason

    params = parameters or {}
    action = str(params.get("action", "act")).lower().strip()
    task = str(params.get("task") or params.get("description") or "").strip()
    speed = str(params.get("speed", "fast")).lower().strip()
    max_steps = min(20, max(1, int(params.get("max_steps", 10))))

    overlay = get_overlay()
    overlay.set_stop_callback(lambda: abort_skydive("Stopped via floating STOP button."))

    if player:
        player.write_log(f"[Skydive] {action}: {task[:60]}" if task else f"[Skydive] {action}")

    # ── Stop / Clear ──────────────────────────────────────────────────────
    if action in ("stop", "abort", "cancel"):
        abort_skydive("Stopped by command.")
        if player and hasattr(player, "stop_screen_stream"):
            player.stop_screen_stream()
        return "Skydive agent stopped and screen overlay cleared."

    if action == "clear_overlay":
        overlay.clear()
        return "Screen annotations and cursor overlay cleared."

    # ── Continuous Live Screen Stream ─────────────────────────────────────
    if action in ("watch_screen", "stream_on", "start_watch"):
        if player and hasattr(player, "start_screen_stream"):
            res = player.start_screen_stream()
            overlay.set_banner("SKYDIVE · Live Desktop Vision Active")
            return res or "Continuous live desktop video streaming started."
        return "Live desktop streaming is not connected in this session."

    if action in ("stop_watch", "stream_off"):
        if player and hasattr(player, "stop_screen_stream"):
            res = player.stop_screen_stream()
            overlay.set_banner("")
            return res or "Continuous live desktop streaming stopped."
        return "Live desktop streaming is not active."

    # ── Visual Annotation / Point / Highlight / Guide ─────────────────────
    if action in ("guide", "point", "highlight", "annotate"):
        if not task:
            return "Please describe what you want me to point out or highlight on screen."
        jpeg_bytes, phys_w, phys_h = _capture_desktop_jpeg()
        uia_hint = _active_window_context(phys_w, phys_h)
        loc = _locate_for_guide(task, jpeg_bytes, phys_w, phys_h, uia_hint)
        if not loc.get("found"):
            return str(loc.get("explanation") or f"Could not find '{task}' on screen.")
        px, py = _norm_to_phys(loc.get("x", 500), loc.get("y", 500), phys_w, phys_h)
        lbl = str(loc.get("label") or task)[:38]
        box = loc.get("box")
        if action == "highlight" and isinstance(box, (list, tuple)) and len(box) == 4:
            x1, y1 = _norm_to_phys(box[0], box[1], phys_w, phys_h)
            x2, y2 = _norm_to_phys(box[2], box[3], phys_w, phys_h)
            overlay.highlight_box(x1, y1, max(30, x2 - x1), max(24, y2 - y1), label=lbl, color="cyan", duration=12.0)
        elif action == "annotate":
            overlay.annotate(px, py, lbl, color="cyan", duration=12.0)
        else:
            overlay.point_at(px, py, label=lbl, color="cyan", duration=12.0)
            if isinstance(box, (list, tuple)) and len(box) == 4:
                x1, y1 = _norm_to_phys(box[0], box[1], phys_w, phys_h)
                x2, y2 = _norm_to_phys(box[2], box[3], phys_w, phys_h)
                overlay.highlight_box(x1, y1, max(30, x2 - x1), max(24, y2 - y1), label="", color="cyan", duration=12.0)
        return f"Highlighted '{lbl}' on screen. {loc.get('explanation', '')}".strip()

    # ── Autonomous Desktop Action Loop ("act") ────────────────────────────
    if not task:
        return "Tell me what desktop task to perform."
    if not _PYAUTOGUI or not _VISION_OK:
        return "Skydive desktop control requires pyautogui, mss, and Pillow."

    if not _run_lock.acquire(blocking=False):
        return "Skydive is already running a desktop task. Say 'stop' or press Esc twice first."

    _abort_event.clear()
    _abort_reason = ""
    _active_run = True
    esc_stop = threading.Event()
    esc_watcher = _DoubleEscWatcher(esc_stop)
    esc_watcher.start()

    history: list[str] = []
    last_synth_pos: Optional[tuple[int, int]] = None
    final_status = "Completed desktop task."

    try:
        overlay.set_banner(f"SKYDIVE · {task[:48]}  [Esc×2 to stop]")

        for turn in range(max_steps):
            if _abort_event.is_set():
                final_status = _abort_reason or "Stopped by user."
                break

            jpeg_bytes, phys_w, phys_h = _capture_desktop_jpeg()
            uia_hint = _active_window_context(phys_w, phys_h)
            plan = _plan_steps(task, jpeg_bytes, phys_w, phys_h, uia_hint, history, speed)

            if plan.get("done"):
                final_status = str(plan.get("status") or "Task completed on screen.")
                break

            steps = plan.get("steps") or []
            if not steps:
                final_status = str(plan.get("status") or "Could not determine next screen action.")
                break

            halted = False
            for step in steps:
                msg, last_synth_pos, should_halt = _execute_step(
                    step, phys_w, phys_h, last_synth_pos
                )
                history.append(msg)
                if player:
                    player.write_log(f"[Skydive] {msg[:70]}")
                if should_halt:
                    final_status = msg
                    halted = True
                    break
                time.sleep(0.08 if speed == "fast" else 0.25)

            if halted:
                break

            time.sleep(0.22 if speed == "fast" else 0.45)
        else:
            final_status = f"Reached step limit ({max_steps} passes). Last status: {history[-1] if history else 'none'}"

    except Exception as exc:
        final_status = f"Skydive error: {exc}"
    finally:
        _active_run = False
        esc_stop.set()
        overlay.clear()
        _run_lock.release()

    return final_status


TOOL = {
    "name": "skydive",
    "description": (
        "Real-time desktop computer-use agent and visual screen collaborator (OpenAI Skydive equivalent). "
        "Capabilities: "
        "(1) action='act': Autonomously operate ANY native desktop application (Excel, Word, PowerPoint, Chrome, VS Code, Windows Settings, File Explorer, etc.) via live vision + UIA clicking, typing, scrolling, and hotkeys at high speed, with animated agent cursor, double-Escape kill switch, physical mouse takeover detection, and high-stakes confirmation gates. "
        "(2) action='guide' / 'point' / 'highlight' / 'annotate': Interactive visual tutor — locates buttons/menus/settings on screen and draws glowing arrows, circles, highlight boxes, and labels WITHOUT clicking them (e.g. 'Where do I turn on X?'). "
        "(3) action='clear_overlay': Remove screen annotations/highlights. "
        "(4) action='watch_screen' / 'stop_watch': Start or stop continuous live desktop video streaming so FRIDAY sees the screen continuously in real time. "
        "(5) action='stop': Immediately halt any running Skydive desktop automation."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "act | guide | point | highlight | annotate | clear_overlay | watch_screen | stop_watch | stop",
                "enum": ["act", "guide", "point", "highlight", "annotate", "clear_overlay", "watch_screen", "stop_watch", "stop"],
            },
            "task": {
                "type": "STRING",
                "description": "What to execute on screen (for 'act') or what UI element/feature to locate and explain visually (for 'guide'/'point'/'highlight'/'annotate').",
            },
            "speed": {
                "type": "STRING",
                "description": "'fast' (multi-step batching, default) or 'normal' (step-by-step verification).",
                "enum": ["fast", "normal"],
            },
            "max_steps": {
                "type": "INTEGER",
                "description": "Maximum vision-action loops for 'act' (default 10, max 20).",
            },
        },
        "required": ["action"],
    },
    "handler": skydive,
}
