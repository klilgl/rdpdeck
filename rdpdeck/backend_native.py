"""原生宿主后端：把 FreeRDP 渲染进 RdpDeck 自己的子窗口。

和 FreeRDPBackend（覆盖窗口）的区别：
  - 画面是我们自己的子窗口，天然跟随布局、天然裁剪，没有浮层
  - 输入不依赖窗口焦点，由宿主窗口过程直接写进 RDP 协议
"""
from __future__ import annotations

from . import core, host as hostlib, win32

IDLE = "idle"
CONNECTING = "connecting"
CONNECTED = "connected"
FAILED = "failed"
STOPPED = "stopped"

SW_HIDE, SW_SHOWNOACTIVATE = 0, 4


def _show(hwnd: int, visible: bool) -> None:
    if hwnd:
        win32.user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE if visible else SW_HIDE)


class NativeHostBackend:
    """一个原生 RDP 会话。接口与 FreeRDPBackend 保持大体一致。"""

    def __init__(self, server: str, user: str, password: str,
                 width: int, height: int, log: core.Log,
                 security: int = 0, domain: str = "", color_depth: int = 32,
                 use_gfx: bool = True, use_avc: bool = True, rdp_log: bool = False):
        self.server = server
        self.user = user
        self.password = password
        self.width = width
        self.height = height
        self.log = log
        self.security = security
        self.domain = domain
        self.color_depth = color_depth
        self.use_gfx = use_gfx
        self.use_avc = use_avc
        self.rdp_log = rdp_log

        self._host = None
        self.hwnd = 0
        self.state = IDLE
        self._parent = 0
        self._frame = (0, 0, 1, 1)

    # ---------------------------------------------------------------- 启动

    def start(self, parent_hwnd: int = 0, x: int = 0, y: int = 0,
              w: int = 640, h: int = 480) -> bool:
        if not hostlib.NativeHost.available():
            self.log.error("原生宿主 DLL 不存在（先编译 native/）")
            self.state = FAILED
            return False

        server, port = _split_server(self.server)
        self._parent = parent_hwnd
        self._frame = (x, y, w, h)
        self.state = CONNECTING

        nh = hostlib.NativeHost(log=self.log.info)
        ok = nh.create(parent_hwnd, server, self.user, self.password, port=port,
                       width=self.width, height=self.height,
                       x=x, y=y, w=w, h=h,
                       security=self.security, domain=self.domain,
                       color_depth=self.color_depth,
                       use_gfx=self.use_gfx, use_avc=self.use_avc, rdp_log=self.rdp_log)
        if not ok:
            self.log.error(f"原生宿主创建失败：{nh.last_error()}")
            self.state = FAILED
            return False

        self._host = nh
        self.hwnd = nh.hwnd
        self.log.info(f"启动原生宿主 → {self.server}（{self.user}）")
        return True

    def wait_window(self, timeout: float = 45.0) -> int:
        """等连接建立，返回窗口句柄（0 表示失败）。"""
        if self._host is None:
            return 0
        state = self._host.wait_connected(int(timeout * 1000))
        if state != hostlib.CONNECTED:
            self.log.error(f"连接失败：{self._host.last_error() or state}")
            self.state = FAILED
            return 0
        self.state = CONNECTED
        self.hwnd = self._host.hwnd
        return self.hwnd

    # ---------------------------------------------------------------- 布局

    def embed(self, parent_hwnd: int, x: int, y: int, width: int, height: int) -> bool:
        """子窗口本来就嵌在父窗口里，这里只做定位与显示。

        注意：传进来的 x/y 是**屏幕坐标**（Tk 的 winfo_rootx/rooty），
        而子窗口的位置必须相对父窗口，所以要减掉父窗口的屏幕原点。
        """
        if self._host is None:
            return False
        self._parent = parent_hwnd
        self._frame = (x, y, width, height)
        prect = win32.window_rect(parent_hwnd)
        if prect:
            self._host.resize(x - prect[0], y - prect[1], width, height)
        else:
            self._host.resize(0, 0, width, height)
        _show(self.hwnd, True)
        return True

    def move(self, x: int, y: int, width: int, height: int) -> None:
        """x/y 是屏幕坐标（来自 Tk 的 winfo_rootx/rooty），换算成父窗口内坐标。"""
        if self._host is None or not self._parent:
            return
        self._frame = (x, y, width, height)
        prect = win32.window_rect(self._parent)
        if not prect:
            return
        self._host.resize(x - prect[0], y - prect[1], width, height)

    def ensure_overlay(self, x: int, y: int, width: int, height: int) -> bool:
        return False  # 原生子窗口不需要看护

    def raise_above(self) -> None:
        return

    def show(self, visible: bool) -> None:
        _show(self.hwnd, visible)

    def focus(self) -> None:
        if self._host is not None:
            self._host.focus()

    def set_input_mode(self, mode: int) -> None:
        """0=接管（光标锁在画面内）1=释放且屏蔽输入 2=释放但可交互。"""
        if self._host is not None:
            self._host.set_input_mode(mode)

    def warp_center(self) -> None:
        """把光标移到画面中心（接管后调用）。"""
        if self._host is not None:
            self._host.warp_center()

    def detach(self) -> None:
        """弹出：隐藏画面但保持连接。"""
        self.show(False)

    def restore(self) -> None:
        self.show(True)

    # ---------------------------------------------------------------- 状态

    def stats(self) -> tuple[int, int, int]:
        if self._host is None:
            return 0, 0, 0
        return self._host.stats()

    def last_error(self) -> str:
        return self._host.last_error() if self._host is not None else ""

    # ---------------------------------------------------------------- 退出

    def stop(self, timeout: float = 10.0) -> None:
        if self._host is not None:
            self.log.info("正在断开原生宿主…")
            self._host.stop()
            self._host.destroy()
            if self._host.handle:
                self.log.warn(
                    "原生宿主线程仍未退出，已保留其句柄（该画面窗口可能残留，重启程序可清理）")
            self._host = None
        self.hwnd = 0
        self.state = STOPPED


def _split_server(server: str) -> tuple[str, int]:
    if ":" in server:
        host, _, port = server.rpartition(":")
        try:
            return host, int(port)
        except ValueError:
            return server, 3389
    return server, 3389
