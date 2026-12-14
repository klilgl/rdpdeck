"""会话后端抽象 + FreeRDP 实现。

背景（见 docs/ROUTE.md）：
- mstsc 与 RDP ActiveX 控件作为子窗口时**不转发输入**（实测：客体光标纹丝不动）；
- FreeRDP（sdl-freerdp）作为子窗口时**会转发输入**（实测：客体光标随宿主移动）。

因此 FreeRDP 是主后端，ActiveX / mstsc 保留为回退。
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Protocol

from . import core, win32

# 状态机
IDLE = "idle"
CONNECTING = "connecting"
CONNECTED = "connected"
FAILED = "failed"
STOPPED = "stopped"

WS_CHILD = 0x40000000
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
GWL_STYLE = -16
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
SWP_NOACTIVATE = 0x0010


class SessionBackend(Protocol):
    """把「一条远程会话」抽象成可嵌入的对象。"""

    name: str

    def start(self) -> bool:
        ...

    def embed(self, parent_hwnd: int, width: int, height: int) -> bool:
        ...

    def detach(self) -> None:
        ...

    def stop(self) -> None:
        ...

    @property
    def state(self) -> str:
        ...


def _windows_of_class(pid: int, cls_prefix: str, min_width: int = 600) -> list[dict]:
    found = []
    for item in win32.windows_of(pid, 0, visible_only=False):
        rect = win32.window_rect(item["hwnd"])
        if not rect:
            continue
        if rect[2] - rect[0] < min_width:
            continue
        if win32._class_name(item["hwnd"]).upper().startswith(cls_prefix):
            found.append(item)
    return found


class FreeRDPBackend:
    """用 sdl-freerdp 建立并嵌入一条会话。

    关键细节（都是踩过的坑）：
    - 客户端在连接完成时会**重建窗口句柄**，必须等句柄连续稳定后再 SetParent；
    - `/parent-window` 参数被 SDL 后端忽略，只能自己 SetParent；
    - 退出必须优雅（WM_CLOSE），强杀会让主机 RDPWrap 进入 wedge。
    """

    name = "freerdp"

    def __init__(self, exe: Path, server: str, user: str, password: str,
                 width: int = 1280, height: int = 720,
                 log: core.Log | None = None) -> None:
        self.exe = Path(exe)
        self.server = server
        self.user = user
        self.password = password
        self.width = width
        self.height = height
        self.log = log
        self.proc: subprocess.Popen | None = None
        self.hwnd = 0
        self._state = IDLE
        self._parent = 0

    # ---------------------------------------------------------------- 日志
    def _info(self, msg: str) -> None:
        if self.log is not None:
            self.log.info(msg)

    def _warn(self, msg: str) -> None:
        if self.log is not None:
            self.log.warn(msg)

    # ---------------------------------------------------------------- 生命周期
    @property
    def state(self) -> str:
        if self.proc is not None and self.proc.poll() is not None:
            return FAILED if self._state == CONNECTING else STOPPED
        return self._state

    def start(self) -> bool:
        if not self.exe.exists():
            self._warn(f"找不到 FreeRDP 客户端：{self.exe}")
            self._state = FAILED
            return False
        args = [
            str(self.exe),
            f"/v:{self.server}",
            f"/u:{self.user}",
            f"/p:{self.password}",
            "/cert:ignore",
            f"/w:{self.width}",
            f"/h:{self.height}",
            "/network:auto",
            # 不要开 +dynamic-resolution：GUI 的 <Configure> 会随每次移动/缩放
            # 触发窗口尺寸变化，进而向服务端发动态分辨率 PDU，让显示表面被
            # 驱逐重建——这正是 docs/wedge-analysis.md 记录的显存泄漏触发器。
            # 分辨率在连接时按子系统配置钉死（与原生后端一致）。
        ]
        self._state = CONNECTING
        self._info(f"启动 FreeRDP → {self.server}（{self.user}）")
        try:
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self._warn(f"启动失败：{exc}")
            self._state = FAILED
            return False
        return True

    def wait_window(self, timeout: float = 45.0) -> int:
        """等到客户端窗口句柄**连续稳定**（连接过程中会重建）。"""
        deadline = time.time() + timeout
        last = 0
        stable = 0
        while time.time() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                self._state = FAILED
                return 0
            wins = _windows_of_class(self.proc.pid, "SDL")
            cur = wins[0]["hwnd"] if wins else 0
            stable = stable + 1 if (cur and cur == last) else 0
            last = cur
            if cur and stable >= 6:      # 3 秒（0.5s × 6）
                self.hwnd = cur
                self._state = CONNECTED
                return cur
            time.sleep(0.5)
        self._warn("等待客户端窗口超时"
                   "（若反复出现，多半是主机 RDPWrap 会话卡住，重启可恢复）")
        self._state = FAILED
        return 0

    def embed(self, parent_hwnd: int, x: int, y: int, width: int, height: int) -> bool:
        """用「无边框覆盖窗口」贴到画面区上。

        为什么不用 SetParent：实测 FreeRDP 被 SetParent 成子窗口后**输入会丢失**
        （SDK 只在自己是前台顶层窗口时处理鼠标），和 mstsc/ActiveX 的表现一致。
        覆盖窗口仍是顶层窗口，输入原生可用。
        """
        if not self.hwnd or not win32.is_window(self.hwnd):
            return False
        owner = win32.top_level(parent_hwnd)
        ok = win32.make_overlay(self.hwnd, owner, x, y, width, height)
        if ok:
            self._parent = parent_hwnd
            self._info(f"已贴到画面区（{width}×{height}）")
        else:
            self._warn("覆盖失败")
        return bool(ok)

    def ensure_overlay(self, x: int, y: int, width: int, height: int) -> bool:
        """兜底校正：SDL 可能在渲染时把窗口样式/尺寸改回去，这里检查并重新贴。

        返回 True 表示这次做了修正。
        """
        if not self.hwnd or not win32.is_window(self.hwnd) or not self._parent:
            return False
        style = win32._get_style(self.hwnd, GWL_STYLE)
        rect = win32.window_rect(self.hwnd)
        if not rect:
            return False
        bare = bool(style & WS_POPUP) and not (style & WS_CAPTION)
        placed = (abs(rect[0] - x) <= 2 and abs(rect[1] - y) <= 2
                  and abs((rect[2] - rect[0]) - width) <= 2
                  and abs((rect[3] - rect[1]) - height) <= 2)
        if bare and placed:
            return False
        if not bare:
            owner = win32.top_level(self._parent)
            win32.make_overlay(self.hwnd, owner, x, y, width, height)
        else:
            win32.place_overlay(self.hwnd, x, y, width, height)
        return True

    def move(self, x: int, y: int, width: int, height: int) -> None:
        """画面区移动/缩放时跟随（由 GUI 的 <Configure> 事件驱动）。"""
        if self.hwnd and win32.is_window(self.hwnd):
            win32.place_overlay(self.hwnd, x, y, width, height)

    def raise_above(self) -> None:
        if self.hwnd and win32.is_window(self.hwnd):
            win32.raise_overlay(self.hwnd)

    def detach(self) -> None:
        if not self.hwnd or not win32.is_window(self.hwnd):
            return
        win32.restore_overlay(self.hwnd)
        self._parent = 0
        self._info("已从画面区脱离")

    def stop(self, timeout: float = 10.0) -> None:
        """优雅退出。

        顺序很重要：先把覆盖窗口还原成普通窗口，SDL 才会正常处理 WM_CLOSE。

        **任何情况下都不强杀**：terminate()/kill() 都没有 RDP 断开 PDU，服务端
        图形资源会残留，正是 wedge-analysis 里泄漏累积的路径。关不掉时只记录
        并从 self.proc 上保留句柄，交给上层决定（重试关闭 / 提示用户），
        宁可留一个客户端窗口，也不把主机推进"只能重启"的状态。
        """
        if self.hwnd and win32.is_window(self.hwnd):
            try:
                win32.restore_overlay(self.hwnd)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)

        if self.proc is not None:
            pid = self.proc.pid
            if not win32.close_window_gracefully(pid, timeout=timeout):
                self._warn("客户端未响应关闭；已放弃强杀以避免把服务端推进 wedge。"
                           "程序退出前会再试一次，也可以手动关闭该窗口")
                self._state = FAILED
                # 保留 hwnd/proc 并登记，退出时再试一次；否则覆盖窗口已经
                # 还原成普通顶层窗口，却再也没人管它。
                if self not in _ORPHANS:
                    _ORPHANS.append(self)
                return

        self.proc = None
        self.hwnd = 0
        self._parent = 0
        self._state = STOPPED

    # ---------------------------------------------------------------- 输入
    def click(self, x: int, y: int, right: bool = False) -> bool:
        """向客户端窗口投递一次点击（宿主坐标）。"""
        if not self.hwnd or not win32.is_window(self.hwnd):
            return False
        win32.user32.SetCursorPos(x, y)
        time.sleep(0.05)
        down, up = (0x0008, 0x0010) if right else (0x0002, 0x0004)
        win32.user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.05)
        win32.user32.mouse_event(up, 0, 0, 0, 0)
        return True


def free_rdp_exe(root: Path) -> Path:
    return root / "tools" / "freerdp" / "bin" / "sdl-freerdp.exe"


# ---------------------------------------------------------------- 关不掉的客户端
# 优雅关闭失败时（见 FreeRDPBackend.stop）保留实例，退出前再试一次，
# 避免桌面上留下一个程序再也不管的 RDP 窗口。

_ORPHANS: list["FreeRDPBackend"] = []


def retry_orphans(timeout: float = 3.0) -> int:
    """再试一次关闭之前没能关掉的客户端，返回成功关闭的个数。"""
    closed = 0
    for item in list(_ORPHANS):
        proc = item.proc
        if proc is None or proc.poll() is not None:
            _ORPHANS.remove(item)
            item.hwnd = 0
            closed += 1
            continue
        try:
            if win32.close_window_gracefully(proc.pid, timeout=timeout):
                _ORPHANS.remove(item)
                item.proc = None
                item.hwnd = 0
                closed += 1
        except Exception:  # noqa: BLE001
            pass
    return closed
