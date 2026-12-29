#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 桌面自动点击与键盘输入工具 v2（零新增第三方依赖）。

模式：
  --daemon       脱离终端启动后台常驻进程（无黑窗），随后立即返回
  --background   后台常驻（由 --daemon 自动调用；隐藏控制台）
  --panel        打开前台调试与控制面板
  --stop         向后台发送完全退出命令，彻底关闭后台进程
  --status       查询后台状态
  （不带上述参数）前台直接执行一次命令行任务

控制权原则（默认）：
  · 不注册任何全局热键，不抢占用户快捷键
  · 用户一有鼠标/键盘操作，脚本立即让出控制权并暂停（需手动继续）
  · 仅用前台面板按钮或 --stop 控制；--enable-hotkeys 可显式开启热键

可选全局热键（仅 --enable-hotkeys 时生效）：
  F6   开始 / 暂停        F7   停止当前动作
  F8   拾取当前坐标       F9   紧急终止动作
  F11  打开前台调试面板   F12  完全退出后台进程

控制通道：仅绑定 127.0.0.1 的本地 TCP（默认端口 47821），不写状态文件、不联网。

安全设计：
  - 启动前默认倒计时；鼠标移至左上角 (0,0) 自动停止
  - 默认最长运行 30 分钟；--stop / 面板按钮 / F12（仅 --enable-hotkeys 时）可完全关闭进程
  - 仅发送鼠标与键盘事件，不读写、不删除、不移动任何文件
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import random
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import deque
from ctypes import wintypes
from datetime import datetime

if os.name != "nt":
    sys.exit("仅支持 Windows 平台")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040

WM_HOTKEY = 0x0312
PM_REMOVE = 0x0001
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SW_HIDE = 0
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

DEFAULT_PORT = 47821
SRCCOPY = 0x00CC0020
BI_RGB = 0
DIB_RGB_COLORS = 0
MAX_IPC_CLIENTS = 32
MAX_TASK_QUEUE = 64
MAX_TASK_HISTORY = 200

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD), ("pt", POINT),
    ]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
user32.SetCursorPos.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = (ctypes.POINTER(POINT),)
user32.GetCursorPos.restype = wintypes.BOOL
user32.VkKeyScanW.argtypes = (wintypes.WCHAR,)
user32.VkKeyScanW.restype = ctypes.c_short
user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.PeekMessageW.argtypes = (ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT)
user32.PeekMessageW.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = (ctypes.c_int,)
user32.GetSystemMetrics.restype = ctypes.c_int
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.ShowWindow.restype = wintypes.BOOL
kernel32.GetConsoleWindow.restype = wintypes.HWND
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HWND
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.GetTickCount.restype = wintypes.DWORD
user32.GetLastInputInfo.argtypes = (ctypes.POINTER(LASTINPUTINFO),)
user32.GetLastInputInfo.restype = wintypes.BOOL


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 1)]


user32.GetDC.argtypes = (wintypes.HWND,)
user32.GetDC.restype = wintypes.HANDLE
user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HANDLE)
user32.ReleaseDC.restype = ctypes.c_int
gdi32.CreateCompatibleDC.argtypes = (wintypes.HANDLE,)
gdi32.CreateCompatibleDC.restype = wintypes.HANDLE
gdi32.CreateCompatibleBitmap.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_int)
gdi32.CreateCompatibleBitmap.restype = wintypes.HANDLE
gdi32.SelectObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
gdi32.SelectObject.restype = wintypes.HANDLE
gdi32.DeleteObject.argtypes = (wintypes.HANDLE,)
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = (wintypes.HANDLE,)
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.SetStretchBltMode.argtypes = (wintypes.HANDLE, ctypes.c_int)
gdi32.SetStretchBltMode.restype = ctypes.c_int
gdi32.StretchBlt.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
)
gdi32.StretchBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = (
    wintypes.HANDLE, wintypes.HANDLE, wintypes.UINT, wintypes.UINT,
    ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
)
gdi32.GetDIBits.restype = ctypes.c_int

_SYNTHETIC_UNTIL = 0


def mark_synthetic() -> None:
    """标记脚本自身输入的 60ms 余波窗口，避免误判为用户操作。"""
    global _SYNTHETIC_UNTIL
    _SYNTHETIC_UNTIL = (kernel32.GetTickCount() + 60) & 0xFFFFFFFF


def move_cursor(x: int, y: int) -> None:
    mark_synthetic()
    user32.SetCursorPos(x, y)

VK = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
    "caps": 0x14, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "insert": 0x2D, "delete": 0x2E, "win": 0x5B, "super": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73,
    "f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77,
    "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "numpad0": 0x60, "numpad1": 0x61, "numpad2": 0x62, "numpad3": 0x63,
    "numpad4": 0x64, "numpad5": 0x65, "numpad6": 0x66, "numpad7": 0x67,
    "numpad8": 0x68, "numpad9": 0x69, "add": 0x6B, "subtract": 0x6D,
    "multiply": 0x6A, "divide": 0x6F,
}
MOD_VK = {"ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B, "super": 0x5B}


def enable_dpi_awareness() -> None:
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        user32.SetProcessDPIAware()


def hide_console() -> None:
    try:
        hwnd = kernel32.GetConsoleWindow()
        if hwnd:
            user32.ShowWindow(hwnd, SW_HIDE)
    except Exception:
        pass


def pythonw_path() -> str:
    exe = sys.executable
    if exe.lower().endswith("pythonw.exe"):
        return exe
    candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return candidate if os.path.isfile(candidate) else exe


def get_cursor() -> tuple[int, int]:
    p = POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def virtual_bounds() -> tuple[int, int, int, int]:
    return (
        user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
        user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


SCREENSHOT_SEM = threading.BoundedSemaphore(1)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def default_shot_path() -> str:
    return os.path.join(tempfile.gettempdir(), f"da_shot_{os.getpid()}_{int(time.time() * 1000)}.png")


def capture_png(out_path: str | None, scale: float = 1.0, region=None) -> dict:
    """使用 Win32 GDI 截取屏幕并编码为 PNG（纯标准库），同一时刻仅允许 1 张截图。"""
    t0 = time.perf_counter()
    if not SCREENSHOT_SEM.acquire(timeout=15.0):
        raise TimeoutError("截图繁忙，获取截图锁超时")
    try:
        enable_dpi_awareness()
        if region is not None:
            if not isinstance(region, (list, tuple)) or len(region) != 4:
                raise ValueError("region 必须是 [x, y, width, height] 四个数字")
            sx, sy, sw, sh = (int(v) for v in region)
        else:
            sx, sy, sw, sh = virtual_bounds()
        scale = float(scale)
        if not (0.05 <= scale <= 1.0):
            raise ValueError("scale 必须在 0.05 到 1.0 之间")
        if sw <= 0 or sh <= 0:
            raise ValueError(f"无效截图区域: {(sx, sy, sw, sh)}")
        w = max(1, int(round(sw * scale)))
        h = max(1, int(round(sh * scale)))

        hdc_screen = user32.GetDC(None)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen) if hdc_screen else None
        hbm = gdi32.CreateCompatibleBitmap(hdc_screen, w, h) if hdc_screen else None
        if not hdc_screen or not hdc_mem or not hbm:
            if hbm:
                gdi32.DeleteObject(hbm)
            if hdc_mem:
                gdi32.DeleteDC(hdc_mem)
            if hdc_screen:
                user32.ReleaseDC(None, hdc_screen)
            raise OSError(f"GDI 截图初始化失败，Win32 错误码 {ctypes.get_last_error()}")
        old_obj = gdi32.SelectObject(hdc_mem, hbm)
        try:
            # HALFTONE=4 缩放质量更好；原尺寸用 COLORONCOLOR=3 更快
            gdi32.SetStretchBltMode(hdc_mem, 4 if scale != 1.0 else 3)
            if not gdi32.StretchBlt(hdc_mem, 0, 0, w, h, hdc_screen, sx, sy, sw, sh, SRCCOPY):
                raise OSError(f"StretchBlt 失败，Win32 错误码 {ctypes.get_last_error()}")
            bi = BITMAPINFO()
            bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bi.bmiHeader.biWidth = w
            bi.bmiHeader.biHeight = -h  # 负高度：自上而下，无需上下翻转
            bi.bmiHeader.biPlanes = 1
            bi.bmiHeader.biBitCount = 32
            bi.bmiHeader.biCompression = BI_RGB
            buf = (ctypes.c_ubyte * (w * h * 4))()
            got = gdi32.GetDIBits(hdc_mem, hbm, 0, h, buf, ctypes.byref(bi), DIB_RGB_COLORS)
            if got != h:
                raise OSError(f"GetDIBits 失败（返回 {got}/{h} 行）")
            bgra = bytes(buf)
            stride4 = w * 4
            stride3 = w * 3 + 1
            raw = bytearray(stride3 * h)  # 每行首字节为 PNG 滤波类型 0
            for y in range(h):
                row = bgra[y * stride4:(y + 1) * stride4]
                dst = y * stride3 + 1
                # GDI 内存字节序为 B,G,R,A：R=row[2]、G=row[1]、B=row[0]
                raw[dst:dst + 3 * w:3] = row[2::4]      # R
                raw[dst + 1:dst + 3 * w + 1:3] = row[1::4]  # G
                raw[dst + 2:dst + 3 * w + 2:3] = row[0::4]  # B
            ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
            png = (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr)
                   + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + _png_chunk(b"IEND", b""))
            out_path = os.path.abspath(out_path or default_shot_path())
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(out_path, "wb") as f:
                f.write(png)
            return {
                "path": out_path, "width": w, "height": h, "bytes": len(png),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbm)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)
    finally:
        SCREENSHOT_SEM.release()


def _send(inp: INPUT) -> None:
    mark_synthetic()
    if user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)) != 1:
        raise OSError(f"SendInput 失败，Win32 错误码 {ctypes.get_last_error()}")


def _mouse_flags(button: str, down: bool) -> int:
    table = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }
    if button not in table:
        raise ValueError(f"不支持的鼠标键: {button}")
    return table[button][0 if down else 1]


def mouse_click(button: str = "left") -> None:
    _send(INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=_mouse_flags(button, True))))
    time.sleep(0.015)
    _send(INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=_mouse_flags(button, False))))


def _vk_down(vk: int) -> None:
    _send(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk)))


def _vk_up(vk: int) -> None:
    _send(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=KEYEVENTF_KEYUP)))


def _unicode_char(ch: str) -> None:
    code = ord(ch)
    # U+FFFF 以上的增补字符（如 emoji）拆成 UTF-16 代理对，避免 16 位 wScan 截断
    if code > 0xFFFF:
        codes = (0xD800 + ((code - 0x10000) >> 10), 0xDC00 + ((code - 0x10000) & 0x3FF))
    else:
        codes = (code,)
    for c in codes:
        _send(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=c, dwFlags=KEYEVENTF_UNICODE)))
        _send(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=0, wScan=c, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)))


def type_text(text: str, interval: float = 0.02, should_abort=None) -> int:
    count = 0
    for ch in text:
        if should_abort is not None and should_abort():
            return count
        if ch == "\n":
            key_combo("enter")
        elif ch == "\t":
            key_combo("tab")
        else:
            # 统一使用 KEYEVENTF_UNICODE 注入：直接产生 WM_CHAR，
            # 绕过中文输入法（如微软拼音）的虚拟键合成，避免字母停留在候选阶段。
            _unicode_char(ch)
        count += 1
        if interval > 0:
            time.sleep(interval)
    return count


def key_combo(combo: str) -> None:
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    if not parts:
        return
    mods: list[int] = []
    for name in parts[:-1]:
        if name not in MOD_VK:
            raise ValueError(f"不支持的修饰键: {name}")
        mods.append(MOD_VK[name])
    main = parts[-1]
    if main in VK:
        vk = VK[main]
    elif len(main) == 1:
        scan = user32.VkKeyScanW(main)
        if scan == -1:
            _unicode_char(main)
            return
        vk = scan & 0xFF
        if (scan >> 8) & 1 and VK["shift"] not in mods:
            mods.append(VK["shift"])
    else:
        raise ValueError(f"不支持的键名: {main}")
    for m in mods:
        _vk_down(m)
    _vk_down(vk)
    _vk_up(vk)
    for m in reversed(mods):
        _vk_up(m)


# ---------------------------------------------------------------------------
# 控制器：共享状态、日志与配置
# ---------------------------------------------------------------------------
class Controller:
    def __init__(self, countdown: float = 3.0, max_seconds: float = 1800.0, repeat: int = 1) -> None:
        self.running = True
        self.paused = False
        self.stopped = False
        self.quit = False
        self.stop_reason = "运行中"
        self.picked: tuple[int, int] | None = None
        self.started = time.time()
        self.countdown = countdown
        self.max_seconds = max_seconds
        self.repeat = repeat
        self.config: dict = {
            "x": None, "y": None, "button": "left", "clicks": 0,
            "interval": 0.2, "double": False, "jitter": 0,
            "type": "", "type_interval": 0.02, "keys": "",
        }
        self.sequence: list[dict] | None = None
        self.stats = {"clicks": 0, "chars": 0, "keys": 0, "rounds": 0}
        self.logs: deque[str] = deque(maxlen=200)
        self.lock = threading.Lock()
        self.panel_pid: int | None = None
        self.hotkeys_ok = False
        self.hotkey_failures: list[str] = []
        self.yield_to_user = True
        self.idle_threshold = 0.4
        self.user_takeover = False
        self.test_stop_seq = 0
        # 按需命令（AI CLI）相关状态
        self.no_loop = False
        self.worker_thread: threading.Thread | None = None
        self.input_lock = threading.RLock()
        self.input_q: queue.Queue = queue.Queue(maxsize=MAX_TASK_QUEUE)
        self.tasks: dict[str, dict] = {}
        self.task_events: dict[str, threading.Event] = {}
        self.task_counter = 0
        self.executor_started = False

    def user_is_active(self) -> bool:
        """检测是否存在用户真实输入（排除脚本自身合成输入）。"""
        if not self.yield_to_user:
            return False
        li = LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(li)):
            return False
        now = kernel32.GetTickCount()
        if ((now - _SYNTHETIC_UNTIL) & 0xFFFFFFFF) >= 0x80000000:
            return False  # 仍在脚本自身输入余波窗口内
        elapsed = (now - li.dwTime) & 0xFFFFFFFF
        return elapsed < self.idle_threshold * 1000

    def log(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        with self.lock:
            self.logs.append(line)
        try:
            print(line, flush=True)
        except Exception:
            pass  # pythonw 下 sys.stdout 可能为 None

    def recent_logs(self, n: int = 60) -> list[str]:
        with self.lock:
            return list(self.logs)[-n:]

    def snapshot(self) -> dict:
        with self.lock:
            state = "已停止" if self.stopped else ("已暂停" if self.paused else "运行中")
            return {
                "state": state, "stopped": self.stopped, "paused": self.paused,
                "quit": self.quit, "stop_reason": self.stop_reason,
                "stats": dict(self.stats), "config": dict(self.config),
                "elapsed": round(time.time() - self.started, 1),
                "cursor": get_cursor(), "picked": self.picked,
                "hotkeys": self.hotkeys_ok, "hotkey_failures": list(self.hotkey_failures),
                "yield_to_user": self.yield_to_user, "user_takeover": self.user_takeover,
                "pid": os.getpid(),
                "logs": list(self.logs)[-60:],
            }


def check_user_control(ctrl: Controller) -> bool:
    if ctrl.user_is_active():
        ctrl.paused = True
        ctrl.user_takeover = True
        ctrl.stop_reason = "用户已接管，自动让出控制权并暂停"
        ctrl.log("检测到用户操作 -> 已让出控制权并暂停（需手动继续，不会自动抢回）")
        return True
    return False


def wait_ready(ctrl: Controller, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if ctrl.stopped or ctrl.quit:
            return False
        time.sleep(0.1)
    return True


def resolve_point(action: dict, ctrl: Controller) -> tuple[int, int]:
    x = action.get("x", ctrl.config.get("x"))
    y = action.get("y", ctrl.config.get("y"))
    if x is None or y is None:
        return get_cursor()
    return int(x), int(y)


def action_should_abort(ctrl: Controller) -> bool:
    """动作执行中的统一中止条件：手动停止/退出、暂停，或用户真实键鼠接管。"""
    if ctrl.stopped or ctrl.quit or ctrl.paused:
        return True
    return check_user_control(ctrl)


def execute_action(action: dict, ctrl: Controller) -> None:
    kind = str(action.get("action", "")).lower()
    if ctrl.stopped or ctrl.quit or ctrl.paused:
        return
    if kind == "sleep":
        end = time.time() + float(action.get("seconds", 0.1))
        while time.time() < end and not (ctrl.stopped or ctrl.quit or ctrl.paused):
            time.sleep(0.02)
        return
    if kind == "move":
        if check_user_control(ctrl):
            return
        x, y = resolve_point(action, ctrl)
        move_cursor(x, y)
        ctrl.log(f"移动 -> ({x}, {y})")
        return
    if kind == "click":
        x, y = resolve_point(action, ctrl)
        jitter = int(action.get("jitter", ctrl.config.get("jitter", 0)))
        clicks = int(action.get("clicks", ctrl.config.get("clicks", 0)))
        interval = float(action.get("interval", ctrl.config.get("interval", 0.2)))
        double = bool(action.get("double", ctrl.config.get("double", False)))
        button = str(action.get("button", ctrl.config.get("button", "left"))).lower()
        infinite = clicks <= 0
        i = 0
        while (infinite or i < clicks) and not action_should_abort(ctrl):
            tx = x + (random.randint(-jitter, jitter) if jitter else 0)
            ty = y + (random.randint(-jitter, jitter) if jitter else 0)
            move_cursor(tx, ty)
            mouse_click(button)
            with ctrl.lock:
                ctrl.stats["clicks"] += 1
                n = ctrl.stats["clicks"]
            if double:
                time.sleep(0.04)
                if not (ctrl.stopped or ctrl.quit or ctrl.paused):
                    mouse_click(button)
                    with ctrl.lock:
                        ctrl.stats["clicks"] += 1
            ctrl.log(f"点击 #{n} {button} @ ({tx}, {ty})" + (" [双击]" if double else ""))
            i += 1
            if infinite or i < clicks:
                end = time.time() + interval
                while time.time() < end and not (ctrl.stopped or ctrl.quit or ctrl.paused):
                    time.sleep(min(0.02, max(0.0, end - time.time())))
        return
    if kind == "type":
        text = str(action.get("text", ctrl.config.get("type", "")))
        interval = float(action.get("interval", ctrl.config.get("type_interval", 0.02)))
        n = type_text(text, interval, should_abort=lambda: action_should_abort(ctrl))
        with ctrl.lock:
            ctrl.stats["chars"] += n
        ctrl.log(f"输入 {n} 字符: {text[:40]!r}")
        return
    if kind == "key":
        seq = str(action.get("keys", ctrl.config.get("keys", "")))
        for combo in [p.strip() for p in seq.split(",") if p.strip()]:
            if action_should_abort(ctrl):
                return
            key_combo(combo)
            with ctrl.lock:
                ctrl.stats["keys"] += 1
            ctrl.log(f"按键: {combo}")
        return
    raise ValueError(f"未知动作类型: {kind}")


def build_actions_from_config(config: dict) -> list[dict]:
    actions: list[dict] = []
    if config.get("clicks") is not None:
        actions.append({"action": "click"})
    if config.get("type"):
        actions.append({"action": "type"})
    if config.get("keys"):
        actions.append({"action": "key"})
    return actions or [{"action": "click"}]


def worker_loop(ctrl: Controller) -> None:
    try:
        while not (ctrl.stopped or ctrl.quit):
            if time.time() - ctrl.started >= ctrl.max_seconds:
                ctrl.stop_reason = "达到最大运行时长"
                break
            if ctrl.paused:
                time.sleep(0.05)
                continue
            if check_user_control(ctrl):
                continue
            if get_cursor() == (0, 0):
                ctrl.stop_reason = "触发左上角防误触"
                break
            actions = ctrl.sequence if ctrl.sequence is not None else build_actions_from_config(ctrl.config)
            with ctrl.lock:
                ctrl.stats["rounds"] += 1
                rounds = ctrl.stats["rounds"]
            for action in actions:
                if ctrl.stopped or ctrl.quit or ctrl.paused:
                    break
                try:
                    with ctrl.input_lock:
                        execute_action(action, ctrl)
                except Exception as exc:
                    ctrl.log(f"动作执行异常: {exc}")
            if ctrl.paused and not (ctrl.stopped or ctrl.quit):
                continue
            if ctrl.repeat > 0 and rounds >= ctrl.repeat:
                break
            if check_user_control(ctrl):
                continue
            time.sleep(0.02)
    except KeyboardInterrupt:
        ctrl.stop_reason = "Ctrl+C 中断"
    if ctrl.stop_reason == "运行中":
        ctrl.stop_reason = "正常结束"
    ctrl.stopped = True
    ctrl.log(f"动作循环结束：{ctrl.stop_reason} | {ctrl.stats}")


# ---------------------------------------------------------------------------
# 全局热键（含打开面板与完全退出）
# ---------------------------------------------------------------------------
HOTKEYS = [
    (100, 0x75, "F6 开始/暂停"),
    (101, 0x76, "F7 停止动作"),
    (102, 0x77, "F8 拾取坐标"),
    (103, 0x78, "F9 紧急终止"),
    (104, 0x7A, "F11 打开调试面板"),
    (105, 0x7B, "F12 完全退出后台"),
]


def is_process_alive(pid: int | None) -> bool:
    if not pid:
        return False
    h = kernel32.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
    if not h:
        return False
    kernel32.CloseHandle(h)
    return True


def open_panel(port: int, ctrl: Controller) -> None:
    if is_process_alive(ctrl.panel_pid):
        ctrl.log("调试面板已在运行")
        return
    cmd = [pythonw_path(), os.path.abspath(__file__), "--panel", "--port", str(port)]
    p = subprocess.Popen(cmd, creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, close_fds=True)
    ctrl.panel_pid = p.pid
    ctrl.log(f"已启动前台调试面板 (PID {p.pid})")


def hotkey_thread(ctrl: Controller, port: int, stop_evt: threading.Event, alt: bool = False) -> None:
    mods = (MOD_CONTROL | MOD_ALT) if alt else 0
    prefix = "Ctrl+Alt+" if alt else ""
    registered = []
    failed = []
    for hid, vk, label in HOTKEYS:
        if user32.RegisterHotKey(None, hid, mods, vk):
            registered.append(hid)
        else:
            failed.append(prefix + label.split(" ")[0])
    ctrl.hotkeys_ok = not failed
    ctrl.hotkey_failures = failed
    if failed:
        ctrl.log("热键注册失败（被其他程序占用）: " + ", ".join(failed) + "；可用面板按钮或 --stop 完全退出")
    else:
        ctrl.log(f"全局热键已启用: {prefix}F6/F7/F8/F9/F11/F12")
    while not stop_evt.is_set():
        msg = MSG()
        while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
            if msg.message != WM_HOTKEY:
                continue
            hid = msg.wParam
            if hid == 100:
                ctrl.paused = not ctrl.paused
                if not ctrl.paused:
                    ctrl.user_takeover = False
                if not ctrl.paused and ctrl.stopped and not ctrl.quit:
                    ctrl.stopped = False
                    threading.Thread(target=worker_loop, args=(ctrl,), daemon=True).start()
                ctrl.log("F6 -> " + ("已暂停" if ctrl.paused else "继续运行"))
            elif hid == 101:
                ctrl.stopped = True
                ctrl.stop_reason = "热键 F7 停止"
                ctrl.log("F7 -> 停止动作")
            elif hid == 102:
                ctrl.picked = get_cursor()
                ctrl.config["x"], ctrl.config["y"] = ctrl.picked
                ctrl.log(f"F8 -> 拾取坐标 {ctrl.picked}")
            elif hid == 103:
                ctrl.stopped = True
                ctrl.stop_reason = "热键 F9 紧急终止"
                ctrl.log("F9 -> 紧急终止")
            elif hid == 104:
                open_panel(port, ctrl)
            elif hid == 105:
                ctrl.stopped = True
                ctrl.quit = True
                ctrl.stop_reason = "热键 F12 完全退出"
                ctrl.log("F12 -> 完全退出后台进程")
    for hid in registered:
        user32.UnregisterHotKey(None, hid)


# ---------------------------------------------------------------------------
# 本地回环控制通道（仅 127.0.0.1）
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 按需任务执行器：多任务可并发提交，鼠标键盘动作严格串行执行
# ---------------------------------------------------------------------------
def _interruptible_sleep(seconds: float, abort_fn) -> bool:
    end = time.time() + max(0.0, seconds)
    while time.time() < end:
        if abort_fn():
            return False
        time.sleep(min(0.02, max(0.0, end - time.time())))
    return not abort_fn()


def task_abort_fn(ctrl: Controller, task: dict):
    """按需任务中止条件：完全退出、任务取消、stop 命令、或用户正在操作键鼠（不锁死 paused 状态）。"""

    def _abort() -> bool:
        return bool(ctrl.quit or task.get("cancel") or ctrl.user_is_active())

    return _abort


def run_on_demand_action(action: dict, ctrl: Controller, abort_fn) -> dict:
    if not isinstance(action, dict):
        raise ValueError("动作必须是 JSON 对象")
    kind = str(action.get("action", "")).lower()
    if kind == "sleep":
        done = _interruptible_sleep(float(action.get("seconds", 0.1)), abort_fn)
        return {"slept": True, "completed": done}
    if kind == "move":
        if action.get("x") is None or action.get("y") is None:
            raise ValueError("move 动作必须提供 x 和 y")
        x, y = int(action["x"]), int(action["y"])
        if abort_fn():
            return {"moved": None, "aborted": True}
        with ctrl.input_lock:
            if not abort_fn():
                move_cursor(x, y)
        return {"moved": [x, y]}
    if kind == "click":
        x, y = resolve_point(action, ctrl)
        button = str(action.get("button", "left")).lower()
        _mouse_flags(button, True)  # 提前校验按钮名
        clicks = int(action.get("clicks", 1))
        if clicks < 1:
            raise ValueError("按需 click 的 clicks 必须 >= 1（不支持 0 无限点击）")
        if clicks > 1000:
            raise ValueError("单次按需任务 clicks 上限为 1000")
        interval = max(0.02, float(action.get("interval", 0.1)))
        double = bool(action.get("double", False))
        jitter = max(0, int(action.get("jitter", 0)))
        done_clicks = 0
        for i in range(clicks):
            if abort_fn():
                break
            tx = x + (random.randint(-jitter, jitter) if jitter else 0)
            ty = y + (random.randint(-jitter, jitter) if jitter else 0)
            with ctrl.input_lock:
                if abort_fn():
                    break
                move_cursor(tx, ty)
                mouse_click(button)
                with ctrl.lock:
                    ctrl.stats["clicks"] += 1
                if double and not abort_fn():
                    time.sleep(0.04)
                    mouse_click(button)
                    with ctrl.lock:
                        ctrl.stats["clicks"] += 1
            done_clicks += 1
            if i < clicks - 1 and not _interruptible_sleep(interval, abort_fn):
                break
        return {"clicked": done_clicks, "button": button, "point": [x, y], "cursor": list(get_cursor())}
    if kind == "type":
        text = str(action.get("text", ""))
        interval = max(0.0, float(action.get("interval", ctrl.config.get("type_interval", 0.02))))
        with ctrl.input_lock:
            n = type_text(text, interval, should_abort=abort_fn)
            with ctrl.lock:
                ctrl.stats["chars"] += n
        return {"typed": n, "length": len(text), "aborted": n < len(text)}
    if kind == "key":
        raw = action.get("keys", action.get("key", ""))
        if isinstance(raw, str):
            combos = [c.strip() for c in raw.split(",") if c.strip()]
        elif isinstance(raw, list):
            combos = [str(c).strip() for c in raw if str(c).strip()]
        else:
            combos = []
        if not combos:
            raise ValueError("key 动作缺少有效的 keys")
        pressed = 0
        with ctrl.input_lock:
            for combo in combos:
                if abort_fn():
                    break
                key_combo(combo)
                with ctrl.lock:
                    ctrl.stats["keys"] += 1
                pressed += 1
        return {"keys": pressed, "total": len(combos)}
    if kind == "screenshot":
        info = capture_png(action.get("out"), float(action.get("scale", 1.0)), action.get("region"))
        return {"screenshot": info}
    raise ValueError(f"未知按需动作类型: {kind}")


def _task_public(task: dict) -> dict:
    return {k: v for k, v in task.items() if not k.startswith("_")}


def _prune_tasks(ctrl: Controller) -> None:
    with ctrl.lock:
        while len(ctrl.tasks) > MAX_TASK_HISTORY:
            oldest_id = next(iter(ctrl.tasks))
            old = ctrl.tasks[oldest_id]
            if old["status"] in ("queued", "running"):
                break
            ctrl.tasks.pop(oldest_id, None)
            ctrl.task_events.pop(oldest_id, None)


def ensure_executor(ctrl: Controller) -> None:
    with ctrl.lock:
        if ctrl.executor_started:
            return
        ctrl.executor_started = True
    threading.Thread(target=executor_loop, args=(ctrl,), daemon=True, name="input-executor").start()


def executor_loop(ctrl: Controller) -> None:
    while not ctrl.quit:
        try:
            task = ctrl.input_q.get()
        except Exception:
            continue
        ev = ctrl.task_events.get(task["id"])
        try:
            if task["status"] != "queued" or task.get("cancel") or ctrl.quit:
                task["status"] = "aborted"
                task["error"] = "任务在排队期间被取消"
                task["finished_at"] = time.time()
                continue
            task["status"] = "running"
            task["started_at"] = time.time()
            abort_fn = task_abort_fn(ctrl, task)
            results = []
            for step in task["steps"]:
                if abort_fn():
                    break
                try:
                    results.append(run_on_demand_action(step, ctrl, abort_fn))
                except Exception as exc:
                    # 让权中止导致的后续动作跳过不算失败；真正异常则标记失败
                    if abort_fn():
                        break
                    raise exc
            if abort_fn():
                task["status"] = "aborted"
                task["error"] = (
                    "用户键鼠操作，已让权中止" if ctrl.user_is_active()
                    else "任务被取消或后台收到停止/退出指令"
                )
            else:
                task["status"] = "done"
            task["result"] = results
        except Exception as exc:
            task["status"] = "failed"
            task["error"] = str(exc)
        finally:
            task["finished_at"] = time.time()
            started = task.get("started_at") or task["created_at"]
            task["elapsed_ms"] = round((task["finished_at"] - started) * 1000, 1)
            if task["status"] == "aborted" and not task.get("error"):
                task["error"] = "已中止"
            _prune_tasks(ctrl)
            ctrl.log(f"按需任务 {task['id']} ({task['label']}) -> {task['status']} | {task['elapsed_ms']}ms"
                     + (f" | {task.get('error')}" if task.get("error") else ""))
            if ev is not None:
                ev.set()


def submit_task(ctrl: Controller, label: str, steps: list, run_async: bool, wait_timeout: float = 120.0) -> dict:
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": "steps 必须是非空动作数组"}
    if len(steps) > 1000:
        return {"ok": False, "error": "单任务步数上限为 1000"}
    # 先快速静态校验基础参数类型，避免明显坏参数进队列后才发现
    try:
        for s in steps:
            if not isinstance(s, dict) or not s.get("action"):
                raise ValueError("每个动作需为带 action 字段的 JSON 对象")
            k = str(s["action"]).lower()
            if k not in ("move", "click", "type", "key", "sleep", "screenshot"):
                raise ValueError(f"不支持的动作类型: {s.get('action')}")
            if k == "click":
                btn = str(s.get("button", "left")).lower()
                _mouse_flags(btn, True)
                c = int(s.get("clicks", 1))
                if not (1 <= c <= 1000):
                    raise ValueError("按需 click 的 clicks 必须在 1..1000 之间")
            if k == "move" and (s.get("x") is None or s.get("y") is None):
                raise ValueError("move 动作必须提供 x 和 y")
            if k == "key" and not (s.get("keys") or s.get("key")):
                raise ValueError("key 动作缺少 keys")
    except Exception as exc:
        return {"ok": False, "error": f"参数校验失败: {exc}"}

    ensure_executor(ctrl)
    with ctrl.lock:
        ctrl.task_counter += 1
        tid = f"t{ctrl.task_counter}"
        task = {
            "id": tid, "label": label, "status": "queued",
            "steps": steps, "result": None, "error": None,
            "created_at": time.time(), "started_at": None, "finished_at": None, "elapsed_ms": None,
        }
        ev = threading.Event()
        ctrl.tasks[tid] = task
        ctrl.task_events[tid] = ev
    try:
        ctrl.input_q.put_nowait(task)
    except queue.Full:
        with ctrl.lock:
            ctrl.tasks.pop(tid, None)
            ctrl.task_events.pop(tid, None)
        return {"ok": False, "error": f"任务队列已满（{MAX_TASK_QUEUE}），请稍后或先 task-cancel all"}

    if run_async:
        return {"ok": True, "task_id": tid, "status": "queued", "async": True}

    ev.wait(timeout=max(1.0, float(wait_timeout)))
    with ctrl.lock:
        st = task["status"]
        snap = _task_public(task)
    if st == "done":
        return {"ok": True, "task_id": tid, "status": "done", "data": snap}
    if st in ("aborted", "failed"):
        return {"ok": False, "task_id": tid, "status": st, "error": task.get("error") or st, "data": snap}
    return {"ok": False, "task_id": tid, "status": st, "error": "等待超时，任务仍在后台执行/排队（可用 task-status 查询或 task-cancel 取消）", "data": snap}


def cancel_tasks(ctrl: Controller, task_id: str) -> dict:
    with ctrl.lock:
        targets = list(ctrl.tasks.values()) if task_id == "all" else [ctrl.tasks[task_id]] if task_id in ctrl.tasks else []
        if not targets and task_id != "all":
            return {"ok": False, "error": f"未找到任务: {task_id}"}
        changed = []
        for t in targets:
            if t["status"] in ("queued", "running"):
                t["cancel"] = True
                changed.append(t["id"])
        return {"ok": True, "cancelled": changed, "note": "运行中的任务会在当前字符/动作步结束后立即中止"}


def handle_request(ctrl: Controller, port: int, req: dict) -> dict:
    cmd = str(req.get("cmd", "")).lower()
    if cmd == "status":
        return {"ok": True, "data": ctrl.snapshot()}
    if cmd == "config":
        allowed = set(ctrl.config)
        for k, v in req.get("data", {}).items():
            if k in allowed:
                ctrl.config[k] = v
        ctrl.log(f"参数已更新: {ctrl.config}")
        return {"ok": True, "data": ctrl.snapshot()}
    if cmd == "start":
        ctrl.paused = False
        ctrl.user_takeover = False
        need_thread = ctrl.worker_thread is None or not ctrl.worker_thread.is_alive()
        if not ctrl.quit and (ctrl.stopped or ctrl.no_loop or need_thread):
            ctrl.stopped = False
            ctrl.no_loop = False
            ctrl.started = time.time()
            ctrl.stats = {"clicks": 0, "chars": 0, "keys": 0, "rounds": 0}
            t = threading.Thread(target=worker_loop, args=(ctrl,), daemon=True)
            ctrl.worker_thread = t
            t.start()
        ctrl.log("面板 -> 开始/继续")
        return {"ok": True, "data": ctrl.snapshot()}
    if cmd == "pause":
        ctrl.paused = True
        ctrl.log("面板 -> 暂停")
        return {"ok": True, "data": ctrl.snapshot()}
    if cmd == "stop":
        ctrl.stopped = True
        ctrl.test_stop_seq += 1
        with ctrl.lock:
            for t in ctrl.tasks.values():
                if t["status"] in ("queued", "running"):
                    t["cancel"] = True
        ctrl.stop_reason = "面板/命令停止动作"
        ctrl.log("面板 -> 停止动作（含正在执行的按需任务）")
        return {"ok": True, "data": ctrl.snapshot()}
    if cmd == "quit":
        ctrl.stopped = True
        ctrl.quit = True
        ctrl.stop_reason = "面板/命令完全退出"
        ctrl.log("面板 -> 完全退出后台进程")
        return {"ok": True, "data": ctrl.snapshot()}
    if cmd == "pick":
        pos = get_cursor()
        ctrl.picked = pos
        ctrl.config["x"], ctrl.config["y"] = pos
        ctrl.log(f"面板 -> 拾取坐标 {pos}")
        return {"ok": True, "data": {"cursor": pos}}
    if cmd == "test_click":
        d = req.get("data") if isinstance(req.get("data"), dict) else {}
        x_raw = req.get("x", d.get("x"))
        y_raw = req.get("y", d.get("y"))
        x = int(x_raw if x_raw is not None else get_cursor()[0])
        y = int(y_raw if y_raw is not None else get_cursor()[1])
        btn = str(req.get("button", d.get("button", ctrl.config.get("button", "left"))))
        with ctrl.input_lock:
            move_cursor(x, y)
            mouse_click(btn)
        ctrl.log(f"面板调试 -> 单次点击 {btn} @ ({x}, {y})")
        return {"ok": True}
    if cmd == "test_type":
        d = req.get("data") if isinstance(req.get("data"), dict) else {}
        text = str(req.get("text", d.get("text", "")))
        interval = float(req.get("interval", d.get("interval", 0.02)))

        def _run_test_type() -> None:
            seq0 = ctrl.test_stop_seq
            with ctrl.input_lock:
                n = type_text(
                    text, interval,
                    should_abort=lambda: (
                        ctrl.quit or ctrl.test_stop_seq != seq0 or check_user_control(ctrl)
                    ),
                )
            ctrl.log(f"面板调试 -> 输入 {n} 字符: {text[:40]!r}")

        # 异步执行，避免长文本阻塞控制通道导致面板轮询超时或无法点击停止/退出
        threading.Thread(target=_run_test_type, daemon=True).start()
        return {"ok": True, "async": True}
    if cmd == "test_key":
        d = req.get("data") if isinstance(req.get("data"), dict) else {}
        keys = str(req.get("keys", d.get("keys", "")))
        with ctrl.input_lock:
            key_combo(keys)
        ctrl.log(f"面板调试 -> 按键: {keys}")
        return {"ok": True}
    if cmd == "panel":
        open_panel(port, ctrl)
        return {"ok": True}
    # ---- 按需 AI / CLI 命令（与循环暂停状态解耦，串行执行） ----
    if cmd == "pos":
        x, y = get_cursor()
        return {"ok": True, "data": {"x": x, "y": y, "cursor": [x, y], "bounds": list(virtual_bounds())}}
    if cmd == "screenshot":
        try:
            info = capture_png(req.get("out"), float(req.get("scale", 1.0)), req.get("region"))
            return {"ok": True, "data": info}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    if cmd == "move":
        steps = [{"action": "move", "x": req.get("x"), "y": req.get("y")}]
        return submit_task(ctrl, "move", steps, bool(req.get("async")), float(req.get("wait_timeout", 120.0)))
    if cmd == "click":
        step = {
            "action": "click", "button": req.get("button", "left"),
            "clicks": req.get("clicks", 1), "interval": req.get("interval", 0.1),
            "double": bool(req.get("double", False)), "jitter": req.get("jitter", 0),
        }
        if req.get("x") is not None:
            step["x"] = req["x"]
        if req.get("y") is not None:
            step["y"] = req["y"]
        return submit_task(ctrl, "click", [step], bool(req.get("async")), float(req.get("wait_timeout", 120.0)))
    if cmd == "type":
        step = {"action": "type", "text": str(req.get("text", "")), "interval": float(req.get("interval", 0.02))}
        return submit_task(ctrl, "type", [step], bool(req.get("async")), float(req.get("wait_timeout", 120.0)))
    if cmd == "key":
        step = {"action": "key", "keys": req.get("keys", "")}
        return submit_task(ctrl, "key", [step], bool(req.get("async")), float(req.get("wait_timeout", 120.0)))
    if cmd == "sleep":
        step = {"action": "sleep", "seconds": float(req.get("seconds", 0.1))}
        return submit_task(ctrl, "sleep", [step], bool(req.get("async")), float(req.get("wait_timeout", 120.0)))
    if cmd == "do":
        steps = req.get("steps")
        return submit_task(ctrl, "do", steps, bool(req.get("async")), float(req.get("wait_timeout", 120.0)))
    if cmd == "task_status":
        tid = req.get("task_id")
        with ctrl.lock:
            if tid:
                t = ctrl.tasks.get(str(tid))
                if not t:
                    return {"ok": False, "error": f"未找到任务: {tid}"}
                return {"ok": True, "data": _task_public(t)}
            recent = [_task_public(t) for t in list(ctrl.tasks.values())[-20:]]
        return {"ok": True, "data": {"tasks": recent}}
    if cmd == "task_cancel":
        return cancel_tasks(ctrl, str(req.get("task_id", "all")))
    return {"ok": False, "error": f"未知命令: {cmd}"}


def _serve_conn(conn: socket.socket, ctrl: Controller, port: int) -> None:
    try:
        with conn:
            conn.settimeout(5)
            data = b""
            req = None
            while len(data) <= 8 * 1024 * 1024:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
                try:
                    req = json.loads(data.decode("utf-8"))
                    break
                except (UnicodeDecodeError, ValueError):
                    continue
            try:
                if not isinstance(req, dict):
                    raise ValueError("请求为空或不是合法的 JSON 对象")
                resp = handle_request(ctrl, port, req)
            except Exception as exc:
                resp = {"ok": False, "error": str(exc)}
            conn.sendall(json.dumps(resp, ensure_ascii=False).encode("utf-8"))
    except Exception:
        pass


def ipc_server(ctrl: Controller, port: int, stop_evt: threading.Event) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("127.0.0.1", port))
    except OSError as exc:
        ctrl.log(f"控制端口 {port} 绑定失败: {exc}")
        ctrl.quit = True
        return
    srv.listen(64)
    srv.settimeout(0.3)
    ctrl.log(f"后台已就绪 | PID={os.getpid()} | 控制端口=127.0.0.1:{port} | 面板/--stop 控制 | 用户操作即让出控制权")
    slots = threading.BoundedSemaphore(MAX_IPC_CLIENTS)
    try:
        while not stop_evt.is_set() and not ctrl.quit:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not slots.acquire(blocking=False):
                try:
                    conn.sendall(json.dumps({"ok": False, "error": "并发连接数已满，请稍后重试"}).encode("utf-8"))
                    conn.close()
                except Exception:
                    pass
                continue

            def _run(c=conn):
                try:
                    _serve_conn(c, ctrl, port)
                finally:
                    slots.release()

            threading.Thread(target=_run, daemon=True).start()
    finally:
        srv.close()


def ipc_client(port: int, payload: dict, timeout: float = 2.0) -> dict:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as conn:
        conn.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        data = b""
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8"))


# ---------------------------------------------------------------------------
# 前台调试面板（tkinter，标准库）
# ---------------------------------------------------------------------------
HOWTO_TEXT = """【控制权原则（默认）】
· 不注册任何全局热键，不抢您的快捷键、不抢窗口焦点。
· 用户一有鼠标或键盘操作，脚本立即让出控制权并暂停，绝不自动抢回；
  需要继续时请手动点「开始 / 继续循环」。
· 仅在需要时才用 --enable-hotkeys 开启热键；--no-yield 可关闭让权检测。

【后台与关闭】
· 启动后台：python desktop_autoclick.py --daemon
  会以独立无黑窗进程常驻，关闭当前终端也不受影响。
· 完全关闭：python desktop_autoclick.py --stop / 面板「完全退出后台」按钮
  （若用 --enable-hotkeys 开启热键，也可按 F12）。
  以上方式均会注销已注册的热键、结束监听线程并终止后台进程。
· 查询状态：python desktop_autoclick.py --status
· 指定端口：所有命令可加 --port 47822（默认 47821，仅监听 127.0.0.1）。
· 热键默认关闭；若显式 --daemon --enable-hotkeys --alt-hotkeys，则使用
  Ctrl+Alt+F6/F7/F8/F9/F11/F12；--stop 始终可完全退出。

【可选全局热键（仅 --enable-hotkeys 时）】
F6 开始/暂停 · F7 停止动作 · F8 拾取当前鼠标坐标
F9 紧急终止 · F11 打开本面板 · F12 完全退出后台

【前台调试做法】
1. 在「调试控制」页填坐标/间隔/文本/组合键，点「应用参数」即时生效。
2. 用「单次测试点击 / 测试输入 / 测试按键」逐项验证，不启动循环。
3. 点「拾取坐标」把当前光标位置写入 X/Y，再点「开始循环」。
4. 日志区实时显示每一步动作；「做法说明」页常驻本说明。
5. 关闭本窗口不会停止后台；要彻底退出请点「完全退出后台」。

【动作序列 JSON】
--sequence actions.json 支持以下动作：
  {"action":"move","x":800,"y":600}
  {"action":"click","button":"left","clicks":2,"interval":0.1,"double":true,"jitter":2}
  {"action":"type","text":"你好，桌面自动化","interval":0.03}
  {"action":"key","keys":"ctrl+a,enter"}
  {"action":"sleep","seconds":0.5}
省略 x/y 表示使用当前光标；clicks=0 表示无限点击。

【按需子命令（适合 AI / 脚本调用）】
· python desktop_autoclick.py pos --json
· python desktop_autoclick.py click --x 500 --y 300 --json
· python desktop_autoclick.py type "你好😀" --json
· python desktop_autoclick.py key "ctrl+a,enter" --json
· python desktop_autoclick.py screenshot --out shot.png --scale 0.5 --json
· python desktop_autoclick.py do --steps "[{\"action\":\"click\",\"x\":10,\"y\":20},{\"action\":\"sleep\",\"seconds\":0.5}]" --json
· 后台未运行时自动以 --no-loop 纯待命模式拉起（绝不自动连点）；也可 --daemon --no-loop 手动常驻。
· 多任务并发提交会进入同一队列串行操作鼠标键盘，绝不交错；加 --async 立即返回 task_id，
  用 task-status [id] 查询、task-cancel <id|all> 取消。用户一操作键鼠即中止当前按需任务。

【实现原理与安全边界】
· 鼠标与键盘：Win32 SendInput；中文经 KEYEVENTF_UNICODE 注入，不依赖剪贴板。
· 全局热键：RegisterHotKey + 线程消息循环；退出时逐一 UnregisterHotKey。
· 前后台通信：127.0.0.1 回环 TCP + JSON，不写状态文件、不联网、不存凭据。
· 安全：启动倒计时、光标移至 (0,0) 自动停止、最长 30 分钟；仅发送输入事件，
  不读写/删除/移动任何文件。首次试运行请在空白区域进行。
"""


def panel_main(port: int) -> int:
    import tkinter as tk
    from tkinter import messagebox, scrolledtext, ttk

    root = tk.Tk()
    root.title("桌面自动化 · 前台调试面板")
    root.geometry("880x620")
    root.minsize(760, 540)

    top = ttk.Frame(root, padding=(12, 10, 12, 6))
    top.pack(fill="x")
    status_var = tk.StringVar(value="正在连接后台...")
    ttk.Label(top, textvariable=status_var, font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
    detail_var = tk.StringVar(value="")
    ttk.Label(top, textvariable=detail_var, font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(4, 0))

    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=12, pady=(0, 8))

    tab = ttk.Frame(nb, padding=10)
    nb.add(tab, text="调试控制")

    left = ttk.LabelFrame(tab, text="运行控制", padding=10)
    left.pack(side="left", fill="y", padx=(0, 10))

    def send(cmd: str, data: dict | None = None, notify: bool = False):
        try:
            payload = {"cmd": cmd}
            if data is not None:
                payload["data"] = data
            return ipc_client(port, payload)
        except Exception as exc:
            if notify:
                messagebox.showerror("连接失败", f"无法连接后台 127.0.0.1:{port}\n{exc}")
            return None

    ttk.Button(left, text="开始 / 继续循环", width=20, command=lambda: send("start")).pack(pady=4)
    ttk.Button(left, text="暂停", width=20, command=lambda: send("pause")).pack(pady=4)
    ttk.Button(left, text="停止动作", width=20, command=lambda: send("stop")).pack(pady=4)
    ttk.Button(left, text="交还控制权（暂停）", width=20, command=lambda: send("pause")).pack(pady=4)
    ttk.Separator(left).pack(fill="x", pady=8)
    ttk.Button(left, text="拾取当前光标坐标", width=20, command=lambda: send("pick")).pack(pady=4)
    ttk.Button(left, text="单次测试点击", width=20, command=lambda: do_test_click()).pack(pady=4)
    ttk.Button(left, text="单次测试输入", width=20, command=lambda: do_test_type()).pack(pady=4)
    ttk.Button(left, text="单次测试按键", width=20, command=lambda: send("test_key", {"keys": e_keys.get()})).pack(pady=4)
    ttk.Separator(left).pack(fill="x", pady=8)
    ttk.Button(left, text="完全退出后台进程", width=20, command=lambda: do_quit()).pack(pady=4)

    right = ttk.LabelFrame(tab, text="实时参数（点「应用参数」生效）", padding=10)
    right.pack(side="left", fill="both", expand=True)

    row1 = ttk.Frame(right); row1.pack(fill="x", pady=3)
    ttk.Label(row1, text="X 坐标：").pack(side="left")
    e_x = ttk.Entry(row1, width=10); e_x.pack(side="left", padx=(0, 12))
    ttk.Label(row1, text="Y 坐标：").pack(side="left")
    e_y = ttk.Entry(row1, width=10); e_y.pack(side="left", padx=(0, 12))
    ttk.Label(row1, text="留空=跟随当前光标").pack(side="left")

    row2 = ttk.Frame(right); row2.pack(fill="x", pady=3)
    ttk.Label(row2, text="点击次数：").pack(side="left")
    e_clicks = ttk.Entry(row2, width=8); e_clicks.insert(0, "0"); e_clicks.pack(side="left", padx=(0, 12))
    ttk.Label(row2, text="间隔(秒)：").pack(side="left")
    e_interval = ttk.Entry(row2, width=8); e_interval.insert(0, "0.2"); e_interval.pack(side="left", padx=(0, 12))
    ttk.Label(row2, text="抖动(px)：").pack(side="left")
    e_jitter = ttk.Entry(row2, width=8); e_jitter.insert(0, "0"); e_jitter.pack(side="left", padx=(0, 12))
    v_double = tk.BooleanVar(value=False)
    ttk.Checkbutton(row2, text="双击", variable=v_double).pack(side="left")

    row3 = ttk.Frame(right); row3.pack(fill="x", pady=3)
    ttk.Label(row3, text="鼠标键：").pack(side="left")
    c_btn = ttk.Combobox(row3, values=["left", "right", "middle"], width=8, state="readonly")
    c_btn.current(0); c_btn.pack(side="left", padx=(0, 12))
    ttk.Label(row3, text="输入文本：").pack(side="left")
    e_type = ttk.Entry(row3, width=28); e_type.pack(side="left", fill="x", expand=True)

    row4 = ttk.Frame(right); row4.pack(fill="x", pady=3)
    ttk.Label(row4, text="组合键序列：").pack(side="left")
    e_keys = ttk.Entry(row4, width=48); e_keys.pack(side="left", fill="x", expand=True)
    ttk.Label(row4, text="如 ctrl+a,enter").pack(side="left", padx=(8, 0))

    row5 = ttk.Frame(right); row5.pack(fill="x", pady=6)
    ttk.Button(row5, text="应用参数", command=lambda: apply_config(True)).pack(side="left", padx=(0, 8))
    ttk.Button(row5, text="从后台读取参数", command=lambda: apply_config(False)).pack(side="left")

    logbox = scrolledtext.ScrolledText(tab, height=12, state="disabled", font=("Consolas", 9))
    logbox.pack(fill="both", expand=True, pady=(10, 0))

    tab2 = ttk.Frame(nb, padding=12)
    nb.add(tab2, text="做法说明")
    helpbox = scrolledtext.ScrolledText(tab2, wrap="word", font=("Microsoft YaHei UI", 10))
    helpbox.insert("1.0", HOWTO_TEXT)
    helpbox.configure(state="disabled")
    helpbox.pack(fill="both", expand=True)

    def parse_opt(entry: ttk.Entry, cast, default):
        s = entry.get().strip()
        if not s:
            return default
        try:
            return cast(s)
        except ValueError:
            return default

    def apply_config(push: bool):
        if push:
            cfg = {
                "x": parse_opt(e_x, int, None),
                "y": parse_opt(e_y, int, None),
                "clicks": parse_opt(e_clicks, int, 0),
                "interval": parse_opt(e_interval, float, 0.2),
                "jitter": parse_opt(e_jitter, int, 0),
                "double": v_double.get(),
                "button": c_btn.get(),
                "type": e_type.get(),
                "keys": e_keys.get(),
            }
            send("config", cfg, notify=True)
        else:
            resp = send("status", notify=True)
            if resp and resp.get("ok"):
                fill_fields(resp["data"]["config"])

    def fill_fields(cfg: dict):
        for entry, key in ((e_x, "x"), (e_y, "y"), (e_clicks, "clicks"),
                           (e_interval, "interval"), (e_jitter, "jitter"),
                           (e_type, "type"), (e_keys, "keys")):
            entry.delete(0, "end")
            if cfg.get(key) is not None:
                entry.insert(0, str(cfg[key]))
        v_double.set(bool(cfg.get("double")))
        if cfg.get("button") in ("left", "right", "middle"):
            c_btn.set(cfg["button"])

    def do_test_click():
        x = parse_opt(e_x, int, None)
        y = parse_opt(e_y, int, None)
        send("test_click", {"x": x, "y": y, "button": c_btn.get()}, notify=True)

    def do_test_type():
        send("test_type", {"text": e_type.get()}, notify=True)

    def do_quit():
        if not messagebox.askyesno("确认完全退出", "将注销全部热键并终止后台进程，确定继续？"):
            return
        resp = send("quit", notify=True)
        if resp and resp.get("ok"):
            status_var.set("后台已收到完全退出命令，进程即将终止")
            root.after(600, root.destroy)

    filled = {"once": False}
    last_lines: list[str] = []

    def poll():
        try:
            resp = ipc_client(port, {"cmd": "status"}, timeout=0.6)
            if not resp.get("ok"):
                raise RuntimeError(resp.get("error", "未知错误"))
            d = resp["data"]
            st = d["stats"]
            hk = "已启用" if d["hotkeys"] else ("未启用（不抢快捷键）" if not d.get("hotkey_failures")
                                              else "冲突: " + ", ".join(d["hotkey_failures"][:3]))
            ctrl_state = "用户已接管" if d.get("user_takeover") and d["state"] == "已暂停" else "用户优先"
            status_var.set(f"后台 PID {d['pid']} · 状态：{d['state']} · 控制权：{ctrl_state} · 热键：{hk}")
            detail_var.set(
                f"点击 {st['clicks']} | 字符 {st['chars']} | 按键 {st['keys']} | 轮次 {st['rounds']} | "
                f"耗时 {d['elapsed']}s | 光标 {d['cursor']} | 停止原因：{d['stop_reason']}"
            )
            if not filled["once"]:
                fill_fields(d["config"])
                filled["once"] = True
            lines = d["logs"]
            if lines != last_lines:
                last_lines[:] = lines
                logbox.configure(state="normal")
                logbox.delete("1.0", "end")
                logbox.insert("1.0", "\n".join(lines))
                logbox.see("end")
                logbox.configure(state="disabled")
        except Exception as exc:
            status_var.set(f"后台未连接（127.0.0.1:{port}）：{exc}")
        root.after(400, poll)

    poll()
    root.mainloop()
    return 0


# ---------------------------------------------------------------------------
# 启动分支
# ---------------------------------------------------------------------------
def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Windows 桌面连点器 + 键盘输入 v2（后台常驻 + 前台调试面板 + 按需 AI 子命令）")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--daemon", action="store_true", help="脱离终端启动后台常驻进程并立即返回")
    mode.add_argument("--background", action="store_true", help="后台常驻模式（内部使用）")
    mode.add_argument("--panel", action="store_true", help="打开前台调试与控制面板")
    mode.add_argument("--stop", action="store_true", help="完全关闭后台进程")
    mode.add_argument("--status", action="store_true", help="查询后台状态")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"本地控制端口（默认 {DEFAULT_PORT}）")
    p.add_argument("--x", type=int, default=None, help="点击 X 坐标（默认跟随当前光标）")
    p.add_argument("--y", type=int, default=None, help="点击 Y 坐标")
    p.add_argument("--button", choices=["left", "right", "middle"], default="left")
    p.add_argument("--clicks", type=int, default=0, help="点击次数，0 为无限（默认 0）")
    p.add_argument("--interval", type=float, default=0.2, help="点击间隔秒数")
    p.add_argument("--double", action="store_true", help="双击")
    p.add_argument("--jitter", type=int, default=0, help="坐标随机抖动半径")
    p.add_argument("--type", type=str, default="", help="输入文本，支持中文")
    p.add_argument("--type-interval", type=float, default=0.02)
    p.add_argument("--keys", type=str, default="", help="组合键序列，逗号分隔")
    p.add_argument("--sequence", type=str, default=None, help="动作序列 JSON 文件")
    p.add_argument("--repeat", type=int, default=1, help="动作序列重复次数，0 为无限")
    p.add_argument("--countdown", type=float, default=3.0, help="启动倒计时秒数")
    p.add_argument("--max-seconds", type=float, default=1800.0, help="最长运行秒数")
    p.add_argument("--no-loop", action="store_true", help="后台常驻但不自动运行连点循环（纯待命，供按需子命令使用）")
    p.add_argument("--json", action="store_true", help="子命令输出 JSON（ensure_ascii，兼容 GBK 控制台）")
    p.add_argument("--no-autostart", action="store_true", help="按需子命令不自动拉起后台（默认自动以 --no-loop 拉起）")
    p.add_argument("--no-hotkeys", action="store_true", help="不注册全局热键（默认即不注册）")
    p.add_argument("--enable-hotkeys", action="store_true", help="显式开启全局热键（默认关闭，避免抢占快捷键）")
    p.add_argument("--alt-hotkeys", action="store_true", help="开启热键时使用 Ctrl+Alt+F6/F7/F8/F9/F11/F12")
    p.add_argument("--no-yield", action="store_true", help="关闭「用户操作即让出控制权」（默认开启）")
    p.add_argument("--list-keys", action="store_true", help="打印支持的键名并退出")

    # 公共子命令选项使用 default=SUPPRESS，避免子解析器默认值覆盖主解析器已解析的 --port/--json 等
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--port", type=int, default=argparse.SUPPRESS, help="本地控制端口")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")
    common.add_argument("--no-autostart", action="store_true", default=argparse.SUPPRESS, help="不自动拉起后台")
    common.add_argument("--async", dest="run_async", action="store_true", default=argparse.SUPPRESS,
                        help="提交后立即返回 task_id，不等待执行完")
    common.add_argument("--wait-timeout", type=float, default=argparse.SUPPRESS, help="同步等待超时秒数（默认 120）")
    common.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS,
                        help="只打印将要发送的 JSON 请求，不实际连接或执行")

    sub = p.add_subparsers(dest="subcmd", metavar="<子命令>")

    sub.add_parser("pos", parents=[common], help="查询当前光标坐标与屏幕边界")

    sp = sub.add_parser("move", parents=[common], help="移动鼠标到指定坐标")
    sp.add_argument("--x", type=int, required=True)
    sp.add_argument("--y", type=int, required=True)

    sp = sub.add_parser("click", parents=[common], help="单次点击（默认单击 1 次）")
    sp.add_argument("--x", type=int, default=None)
    sp.add_argument("--y", type=int, default=None)
    sp.add_argument("--button", choices=["left", "right", "middle"], default=None)
    sp.add_argument("--clicks", type=int, default=1)
    sp.add_argument("--interval", type=float, default=None)
    sp.add_argument("--double", action="store_true")
    sp.add_argument("--jitter", type=int, default=0)

    sp = sub.add_parser("type", parents=[common], help="输入文本（支持中文与 emoji，绕过输入法）")
    sp.add_argument("text", type=str)
    sp.add_argument("--interval", type=float, default=None, help="每字符间隔秒数（默认 0.02）")

    sp = sub.add_parser("key", parents=[common], help="组合键序列，如 \"ctrl+a,enter\"")
    sp.add_argument("keys", type=str)

    sp = sub.add_parser("sleep", parents=[common], help="等待指定秒数（可被停止/取消/用户让权打断）")
    sp.add_argument("seconds", type=float)

    sp = sub.add_parser("do", parents=[common], help="批量执行动作序列 JSON（后台单队列串行）")
    sp.add_argument("--file", type=str, default=None, help="动作序列 JSON 文件路径")
    sp.add_argument("--steps", type=str, default=None, help="内联 JSON 数组字符串")

    sp = sub.add_parser("screenshot", parents=[common], help="截图并保存 PNG（纯标准库，截图互斥执行）")
    sp.add_argument("--out", type=str, default=None, help="PNG 输出路径（默认系统临时目录）")
    sp.add_argument("--scale", type=float, default=None, help="缩放比例 0.05~1.0（默认 1.0）")
    sp.add_argument("--region", type=str, default=None, help="区域 \"x,y,w,h\"（默认全虚拟屏）")

    sp = sub.add_parser("task-status", parents=[common], help="查询指定 task_id（不传则返回最近任务）")
    sp.add_argument("task_id", nargs="?", default=None)

    sp = sub.add_parser("task-cancel", parents=[common], help="取消指定任务，或传 all 取消全部排队/运行任务")
    sp.add_argument("task_id", type=str)

    return p.parse_args(argv)


def run_background(args: argparse.Namespace, ctrl: Controller, stop_evt: threading.Event) -> int:
    hide_console()
    enable_dpi_awareness()
    vx, vy, vw, vh = virtual_bounds()
    ctrl.log(f"虚拟屏幕: origin=({vx},{vy}) size={vw}x{vh}；当前光标={get_cursor()}")
    t_ipc = threading.Thread(target=ipc_server, args=(ctrl, args.port, stop_evt), daemon=True)
    t_ipc.start()
    ctrl.yield_to_user = not args.no_yield
    t_hot = None
    if args.enable_hotkeys and not args.no_hotkeys:
        t_hot = threading.Thread(target=hotkey_thread, args=(ctrl, args.port, stop_evt, args.alt_hotkeys), daemon=True)
        t_hot.start()

    ensure_executor(ctrl)

    def worker_entry():
        if args.countdown > 0:
            ctrl.log(f"倒计时 {args.countdown:g} 秒（--stop 或面板可随时完全退出）...")
            if not wait_ready(ctrl, args.countdown):
                ctrl.quit = True
                ctrl.stop_reason = "倒计时期间终止"
                return
        worker_loop(ctrl)

    if args.no_loop:
        ctrl.no_loop = True
        ctrl.paused = True
        ctrl.log("纯待命模式（--no-loop）：不自动连点，仅响应按需子命令与面板指令")
    else:
        worker = threading.Thread(target=worker_entry, daemon=True)
        ctrl.worker_thread = worker
        worker.start()
    try:
        while not (ctrl.quit or stop_evt.is_set()):
            time.sleep(0.1)
    finally:
        ctrl.stopped = True
        stop_evt.set()
        if t_hot:
            t_hot.join(timeout=1.0)
        t_ipc.join(timeout=1.0)
        ctrl.log(f"后台进程完全退出 | 原因：{ctrl.stop_reason}")
    return 0


def run_foreground(args: argparse.Namespace) -> int:
    enable_dpi_awareness()
    ctrl = Controller(countdown=args.countdown, max_seconds=args.max_seconds, repeat=args.repeat)
    ctrl.config.update({
        "x": args.x, "y": args.y, "button": args.button, "clicks": args.clicks,
        "interval": args.interval, "double": args.double, "jitter": args.jitter,
        "type": args.type, "type_interval": args.type_interval, "keys": args.keys,
    })
    if args.sequence:
        with open(args.sequence, "r", encoding="utf-8") as f:
            seq = json.load(f)
        if not isinstance(seq, list):
            raise ValueError("动作序列文件必须是 JSON 数组")
        ctrl.sequence = seq
    ctrl.log(f"前台模式启动 | 动作 {len(ctrl.sequence) if ctrl.sequence else len(build_actions_from_config(ctrl.config))} 项")
    if args.countdown > 0:
        ctrl.log(f"倒计时 {args.countdown:g} 秒...")
        if not wait_ready(ctrl, args.countdown):
            return 0
    worker_loop(ctrl)
    ctrl.log(f"结束：{ctrl.stop_reason} | {ctrl.stats}")
    return 0


# ---------------------------------------------------------------------------
# AI / 脚本友好的按需子命令客户端
# ---------------------------------------------------------------------------
def ensure_daemon_idle(port: int) -> None:
    """连接被拒绝时拉起纯待命后台（--no-loop，绝不自动连点），并等待端口就绪。"""
    cmd = [pythonw_path(), os.path.abspath(__file__), "--background",
           "--port", str(port), "--no-loop", "--no-hotkeys"]
    subprocess.Popen(cmd, creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, close_fds=True)
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            r = ipc_client(port, {"cmd": "status"}, timeout=0.5)
            if r.get("ok"):
                return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"后台自动启动超时（127.0.0.1:{port}）")


def _emit(obj, as_json: bool, human: str | None = None) -> None:
    if as_json or human is None:
        print(json.dumps(obj, ensure_ascii=True))
        return
    try:
        print(human)
    except UnicodeEncodeError:
        print(json.dumps(obj, ensure_ascii=True))


def build_cli_payload(args: argparse.Namespace) -> tuple[dict | None, str | None]:
    """把子命令参数转成后台 JSON 请求；返回 (payload, error)。"""
    c = args.subcmd
    if c == "move":
        return {"cmd": "move", "x": args.x, "y": args.y}, None
    if c == "click":
        p = {
            "cmd": "click", "button": args.button or "left", "clicks": args.clicks,
            "interval": args.interval if args.interval is not None else 0.1,
            "double": bool(args.double), "jitter": args.jitter,
        }
        if args.x is not None:
            p["x"] = args.x
        if args.y is not None:
            p["y"] = args.y
        return p, None
    if c == "type":
        return {"cmd": "type", "text": args.text, "interval": args.interval if args.interval is not None else 0.02}, None
    if c == "key":
        return {"cmd": "key", "keys": args.keys}, None
    if c == "sleep":
        return {"cmd": "sleep", "seconds": args.seconds}, None
    if c == "do":
        raw = args.steps
        if raw is None and args.file:
            try:
                with open(args.file, "r", encoding="utf-8-sig") as f:
                    raw = f.read()
            except Exception as exc:
                return None, f"读取 --file 失败: {exc}"
        if not raw:
            return None, "do 需要 --file <路径> 或 --steps '<JSON数组>'"
        try:
            steps = json.loads(raw)
        except Exception as exc:
            return None, f"steps JSON 解析失败: {exc}"
        return {"cmd": "do", "steps": steps}, None
    if c == "screenshot":
        p = {"cmd": "screenshot", "scale": args.scale if args.scale is not None else 1.0,
             "out": os.path.abspath(args.out) if args.out else None}
        if args.region:
            try:
                reg = [int(v.strip()) for v in args.region.split(",")]
                if len(reg) != 4:
                    raise ValueError
                p["region"] = reg
            except ValueError:
                return None, '--region 格式应为 "x,y,w,h"（4 个整数）'
        return p, None
    if c == "task-status":
        return {"cmd": "task_status", "task_id": args.task_id}, None
    if c == "task-cancel":
        return {"cmd": "task_cancel", "task_id": args.task_id}, None
    return None, f"未知子命令: {c}"


def run_cli(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    if args.subcmd == "pos":
        enable_dpi_awareness()
        x, y = get_cursor()
        vx, vy, vw, vh = virtual_bounds()
        data = {"x": x, "y": y, "cursor": [x, y], "bounds": [vx, vy, vw, vh]}
        _emit({"ok": True, "data": data}, as_json, f"光标=({x}, {y})  虚拟屏幕 origin=({vx},{vy}) size={vw}x{vh}")
        return 0

    payload, err = build_cli_payload(args)
    if err:
        _emit({"ok": False, "error": err}, as_json)
        return 2

    if getattr(args, "dry_run", False):
        _emit({"ok": True, "dry_run": True, "port": args.port, "request": payload}, as_json,
              json.dumps(payload, ensure_ascii=False))
        return 0

    if getattr(args, "run_async", False):
        payload["async"] = True
    if hasattr(args, "wait_timeout") and args.wait_timeout is not None:
        payload["wait_timeout"] = float(args.wait_timeout)

    no_autostart = bool(getattr(args, "no_autostart", False)) or args.subcmd in ("task-status", "task-cancel")
    is_wait = not payload.get("async") and args.subcmd not in ("screenshot", "task-status", "task-cancel")
    sock_timeout = (payload.get("wait_timeout", 120.0) + 10.0) if is_wait else 30.0

    try:
        resp = ipc_client(args.port, payload, timeout=sock_timeout)
    except socket.timeout:
        resp = {"ok": False, "error": "请求超时（未自动重发，避免重复点击/输入）；若为异步任务请用 task-status 查询"}
    except OSError as exc:
        if no_autostart:
            resp = {"ok": False, "error": f"后台未运行（127.0.0.1:{args.port}）：{exc}"}
        else:
            try:
                ensure_daemon_idle(args.port)
                resp = ipc_client(args.port, payload, timeout=sock_timeout)
            except Exception as exc2:
                resp = {"ok": False, "error": f"后台连接/自启失败：{exc2}"}

    human = None
    if resp.get("ok"):
        d = resp.get("data")
        if args.subcmd == "screenshot" and isinstance(d, dict):
            human = f"截图已保存: {d['path']} ({d['width']}x{d['height']}, {d['bytes']}B, {d['elapsed_ms']}ms)"
        elif args.subcmd == "task-status" and isinstance(d, dict):
            human = json.dumps(d, ensure_ascii=True)
        elif resp.get("async") or resp.get("status") == "queued":
            human = f"已入队 task_id={resp.get('task_id')}"
        else:
            res = (d or {}).get("result") if isinstance(d, dict) else None
            human = f"完成 task_id={resp.get('task_id')}: " + json.dumps(res, ensure_ascii=True)
    else:
        human = f"失败: {resp.get('error')} (status={resp.get('status', '')})"
    _emit(resp, as_json, human)
    return 0 if resp.get("ok") else 1


def main() -> int:
    args = parse_args()
    if args.list_keys:
        print("支持的命名键: " + ", ".join(sorted(VK)))
        print("修饰键: " + ", ".join(sorted(MOD_VK)))
        return 0
    if args.subcmd:
        return run_cli(args)
    if args.panel:
        return panel_main(args.port)
    if args.stop:
        try:
            resp = ipc_client(args.port, {"cmd": "quit"})
            if args.json:
                print(json.dumps(resp, ensure_ascii=True))
            else:
                print("已发送完全退出命令:", resp)
            return 0 if resp.get("ok") else 1
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True) if args.json
                  else f"未连接后台或后台已退出: {exc}")
            return 1
    if args.status:
        try:
            resp = ipc_client(args.port, {"cmd": "status"})
            if args.json:
                print(json.dumps(resp, ensure_ascii=True))
                return 0 if resp.get("ok") else 1
            if resp.get("ok"):
                s = resp["data"]
                print(f"PID={s['pid']} 状态={s['state']} 热键={s['hotkeys']} 统计={s['stats']} 耗时={s['elapsed']}s")
                for line in s["logs"][-10:]:
                    print("  " + line)
            return 0
        except Exception as exc:
            print(f"后台未运行: {exc}")
            return 1
    if args.daemon:
        enable_dpi_awareness()
        try:
            ipc_client(args.port, {"cmd": "status"}, timeout=0.4)
            print(f"后台已在运行（端口 {args.port}），可用 --stop 完全关闭后再重启")
            return 0
        except Exception:
            pass
        cmd = [pythonw_path(), os.path.abspath(__file__), "--background",
               "--port", str(args.port), "--countdown", str(args.countdown),
               "--max-seconds", str(args.max_seconds), "--repeat", str(args.repeat),
               "--button", args.button, "--clicks", str(args.clicks),
               "--interval", str(args.interval), "--jitter", str(args.jitter),
               "--type", args.type, "--type-interval", str(args.type_interval),
               "--keys", args.keys]
        if args.no_loop:
            cmd.append("--no-loop")
        if args.x is not None:
            cmd += ["--x", str(args.x)]
        if args.y is not None:
            cmd += ["--y", str(args.y)]
        if args.double:
            cmd.append("--double")
        if args.no_hotkeys:
            cmd.append("--no-hotkeys")
        if args.enable_hotkeys:
            cmd.append("--enable-hotkeys")
        if args.alt_hotkeys:
            cmd.append("--alt-hotkeys")
        if args.no_yield:
            cmd.append("--no-yield")
        if args.sequence:
            cmd += ["--sequence", os.path.abspath(args.sequence)]
        p = subprocess.Popen(cmd, creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP, close_fds=True)
        print(f"后台已启动 PID={p.pid} | 控制端口=127.0.0.1:{args.port}")
        print("不注册全局热键 · 用户一操作即让出控制权 · --panel 打开面板 · --stop 完全关闭")
        return 0
    if args.background:
        ctrl = Controller(countdown=args.countdown, max_seconds=args.max_seconds, repeat=args.repeat)
        ctrl.config.update({
            "x": args.x, "y": args.y, "button": args.button, "clicks": args.clicks,
            "interval": args.interval, "double": args.double, "jitter": args.jitter,
            "type": args.type, "type_interval": args.type_interval, "keys": args.keys,
        })
        if args.sequence:
            with open(args.sequence, "r", encoding="utf-8") as f:
                ctrl.sequence = json.load(f)
        return run_background(args, ctrl, threading.Event())
    return run_foreground(args)


if __name__ == "__main__":
    raise SystemExit(main())
