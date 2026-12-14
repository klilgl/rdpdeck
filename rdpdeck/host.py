"""RdpDeck 原生 RDP 宿主（rdpdeck_host.dll）的 Python 绑定。

宿主在**调用线程**创建子窗口（因此天然嵌在 Tk 布局里），连接与事件循环在
DLL 内部的后台线程，鼠标键盘由窗口过程直接转发进 RDP 协议。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys
from pathlib import Path


class RdhConfig(ctypes.Structure):
    _fields_ = [
        ("parent", wt.HWND),
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("host", ctypes.c_char_p),
        ("port", ctypes.c_int),
        ("user", ctypes.c_char_p),
        ("password", ctypes.c_char_p),
        ("domain", ctypes.c_char_p),
        ("desktop_width", ctypes.c_int),
        ("desktop_height", ctypes.c_int),
        ("color_depth", ctypes.c_int),
        ("security", ctypes.c_int),
        ("use_gfx", ctypes.c_int),
        ("use_avc", ctypes.c_int),
        ("rdp_log", ctypes.c_int),
    ]


IDLE, CONNECTING, CONNECTED, FAILED, STOPPED = 0, 1, 2, 3, 4

LOG_NAMES = {1: "DEBUG", 2: "INFO", 3: "ERROR"}


def dll_dir() -> Path:
    """宿主 DLL 所在目录：统一为 native/runtime。

    打包后 __file__ 指向临时解包目录，必须用 exe 所在目录。
    开发时若 runtime 还没有（刚 clone），回退到 CMake 输出目录。
    """
    base = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent.parent)
    primary = base / "native" / "runtime"
    if (primary / "rdpdeck_host.dll").exists():
        return primary
    fallback = base / "native" / "build" / "Release"
    if (fallback / "rdpdeck_host.dll").exists():
        return fallback
    return primary


def dll_path() -> Path:
    return dll_dir() / "rdpdeck_host.dll"


def _prepare_runtime() -> None:
    """让 Windows 能在 native/ 里找到依赖 DLL，并让 OpenSSL 找到 legacy provider。"""
    d = dll_dir()
    if d.is_dir() and hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(str(d))
        except OSError:
            pass
    mods = d / "ossl-modules"
    if mods.is_dir():
        os.environ.setdefault("OPENSSL_MODULES", str(mods))


class NativeHost:
    """一个原生 RDP 会话。"""

    def __init__(self, log=None):
        self._log = log
        self._lib = None
        self._handle = None
        self._cb = None

    # ---------------------------------------------------------------- 库

    @staticmethod
    def available() -> bool:
        p = dll_path()
        return p.exists()

    def _load(self):
        if self._lib is not None:
            return self._lib
        path = dll_path()
        if not path.exists():
            raise FileNotFoundError(f"找不到 {path}，先编译 native/")
        _prepare_runtime()
        lib = ctypes.CDLL(str(path))
        lib.rdh_create.argtypes = [ctypes.POINTER(RdhConfig)]
        lib.rdh_create.restype = ctypes.c_void_p
        lib.rdh_wait_connected.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.rdh_wait_connected.restype = ctypes.c_int
        lib.rdh_state.argtypes = [ctypes.c_void_p]
        lib.rdh_state.restype = ctypes.c_int
        lib.rdh_last_error.argtypes = [ctypes.c_void_p]
        lib.rdh_last_error.restype = ctypes.c_char_p
        lib.rdh_resize.argtypes = [ctypes.c_void_p] + [ctypes.c_int] * 4
        lib.rdh_focus.argtypes = [ctypes.c_void_p]
        lib.rdh_disconnect.argtypes = [ctypes.c_void_p]
        lib.rdh_destroy.argtypes = [ctypes.c_void_p]
        lib.rdh_destroy.restype = ctypes.c_int
        lib.rdh_refresh.argtypes = [ctypes.c_void_p]
        lib.rdh_stats.argtypes = [ctypes.c_void_p,
                                  ctypes.POINTER(ctypes.c_int),
                                  ctypes.POINTER(ctypes.c_int),
                                  ctypes.POINTER(ctypes.c_ulonglong)]
        lib.rdh_stats.restype = ctypes.c_int
        lib.rdh_hwnd.argtypes = [ctypes.c_void_p]
        lib.rdh_hwnd.restype = wt.HWND
        lib.rdh_counters.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        lib.rdh_counters.restype = None
        lib.rdh_warp_center.argtypes = [ctypes.c_void_p]
        lib.rdh_warp_center.restype = None
        lib.rdh_frame_stats.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        lib.rdh_frame_stats.restype = None
        lib.rdh_set_input_mode.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.rdh_set_input_mode.restype = None
        lib.rdh_input_mode.argtypes = [ctypes.c_void_p]
        lib.rdh_input_mode.restype = ctypes.c_int
        lib.rdh_set_log.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._lib = lib
        return lib

    def _log_cb(self, level, message):
        if self._log is not None:
            text = message.decode("utf-8", "replace") if isinstance(message, bytes) else message
            try:
                self._log(f"[host] {text}")
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- 生命周期

    def create(self, parent_hwnd: int, host: str, user: str, password: str,
               port: int = 3389, width: int = 1024, height: int = 768,
               x: int = 0, y: int = 0, w: int = 640, h: int = 480,
               security: int = 0, domain: str = "", color_depth: int = 32,
               use_gfx: bool = True, use_avc: bool = True, rdp_log: bool = False) -> bool:
        lib = self._load()
        cfg = RdhConfig(
            parent=parent_hwnd, x=x, y=y, width=w, height=h,
            host=host.encode(), port=port,
            user=user.encode(), password=password.encode(), domain=domain.encode() or None,
            desktop_width=width, desktop_height=height,
            color_depth=color_depth, security=security,
            use_gfx=1 if use_gfx else 0,
            use_avc=1 if use_avc else 0,
            rdp_log=1 if rdp_log else 0,
        )
        handle = lib.rdh_create(ctypes.byref(cfg))
        if not handle:
            return False
        self._handle = handle
        LOGFN = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_char_p)
        self._cb = LOGFN(self._log_cb)
        lib.rdh_set_log(handle, self._cb)
        return True

    def wait_connected(self, timeout_ms: int = 30000) -> int:
        if not self._handle:
            return FAILED
        return self._load().rdh_wait_connected(self._handle, timeout_ms)

    def state(self) -> int:
        return self._load().rdh_state(self._handle) if self._handle else FAILED

    def last_error(self) -> str:
        if not self._handle:
            return "no handle"
        raw = self._load().rdh_last_error(self._handle)
        return raw.decode("utf-8", "replace") if raw else ""

    def resize(self, x: int, y: int, w: int, h: int) -> None:
        if self._handle:
            self._load().rdh_resize(self._handle, x, y, w, h)

    def focus(self) -> None:
        if self._handle:
            self._load().rdh_focus(self._handle)

    def refresh(self) -> None:
        if self._handle:
            self._load().rdh_refresh(self._handle)

    def stats(self) -> tuple[int, int, int]:
        if not self._handle:
            return 0, 0, 0
        w, h, frames = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulonglong()
        self._load().rdh_stats(self._handle, ctypes.byref(w), ctypes.byref(h),
                               ctypes.byref(frames))
        return w.value, h.value, frames.value

    def stop(self) -> None:
        if self._handle:
            self._load().rdh_disconnect(self._handle)

    def destroy(self) -> None:
        if self._handle:
            if self._load().rdh_destroy(self._handle) == 0:
                self._handle = None
            else:
                # 原生侧没释放（RDP 线程仍未退出）：**保留句柄**，否则这个
                # 宿主（子窗口 + 线程）就再也没人能关了；顺手登记为僵尸，
                # 让 _cb 活到进程结束（线程还可能回调日志函数）。
                if self not in _ZOMBIES:
                    _ZOMBIES.append(self)

    @property
    def handle(self):
        return self._handle

    @property
    def orphaned(self) -> bool:
        """True 表示 destroy() 没能真正释放（原生线程未退出）。"""
        return self in _ZOMBIES

    def counters(self) -> list[int]:
        """诊断计数：
        [收到鼠标, 收到键盘, 已发鼠标, 已发键盘, SetFocus, 绘制次数, 真实画面帧数]"""
        if not self._handle:
            return [0] * 7
        arr = (ctypes.c_int * 7)()
        self._load().rdh_counters(self._handle, arr)
        return list(arr)

    # 输入模式：0=接管 1=释放且屏蔽输入 2=释放但可交互
    CAPTURED, RELEASED_BLOCK, RELEASED_PASS = 0, 1, 2

    def set_input_mode(self, mode: int) -> None:
        if self._handle:
            self._load().rdh_set_input_mode(self._handle, int(mode))

    def warp_center(self) -> None:
        """把光标移到画面中心。接管时调用，避免光标停留在画面外。"""
        if self._handle:
            self._load().rdh_warp_center(self._handle)

    def input_mode(self) -> int:
        if not self._handle:
            return self.RELEASED_BLOCK
        return int(self._load().rdh_input_mode(self._handle))

    def frame_stats(self) -> list[int]:
        """帧缓冲自检：[不同颜色数, 非纯白百分比, dvc安装结果]。用于判断画面是否为空。"""
        if not self._handle:
            return [0, 0, 0]
        arr = (ctypes.c_int * 3)()
        self._load().rdh_frame_stats(self._handle, arr)
        return list(arr)

    @property
    def hwnd(self) -> int:
        if not self._handle:
            return 0
        return self._load().rdh_hwnd(self._handle) or 0


# destroy() 未能释放的宿主：保留引用，防止 CFUNCTYPE 回调被回收后线程调进野指针。
_ZOMBIES: list["NativeHost"] = []
