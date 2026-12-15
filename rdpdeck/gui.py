"""RdpDeck 图形界面（tkinter，零第三方依赖）。

概念模型（界面文案都围绕它）：

    一台电脑
      └─ 多个 Windows 账号
           └─ 每个账号一个独立桌面，叫「子系统」
                └─ 桌面里可以跑一个程序

状态：未登录 → 已登录（桌面空闲）→ 程序运行中；随时可以退出登录。
"""

from __future__ import annotations

import ctypes
import faulthandler
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes as wt
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import (__version__, accounts, backend, backend_native, core, env, host,
               launcher, recovery, win32)

APP_TITLE = f"RdpDeck {__version__} · RDP 子系统管理器"

VK_F9 = 0x78
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

HELP_TEXT = """\
这台电脑可以同时登录多个 Windows 账号，每个账号有自己独立的桌面，
我们把它叫做一个「子系统」。RdpDeck 帮你管理这些桌面。

【五个动作】

登录        为选中账号建立桌面。会在屏幕外打开一个远程桌面窗口，
            等 10~20 秒，列表状态变成「已登录」。
打开程序    在它的桌面里启动你配置的 exe。
关闭程序    只结束那个 exe，桌面还在，可以再打开。
退出登录    关闭整个桌面，里面的程序全部结束（相当于注销这个账号）。
打开窗口    把屏幕外的远程桌面窗口拉到眼前，让你亲眼看。
收起窗口    再把它收回屏幕外。

【注意】

· 窗口收在屏幕外时，里面的程序照常运行，右侧预览也照常刷新。
· 不要最小化远程桌面窗口，最小化会让它停止渲染；用「收起窗口」代替。
· 连接、打开程序、退出登录都需要管理员权限（界面右上角会显示）。
· 接管鼠标时会记录子系统内的光标位置；之后打开「脚本」或「模拟点击」，
  默认 X / Y 就是这个位置（没有记录时使用画面中心）。
"""


class GuiLog:
    """界面日志：同时写窗口和落盘文件（出问题时能事后查）。"""

    def __init__(self, sink):
        self.sink = sink
        self._path = None
        try:
            path = core.data_dir() / "gui.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            self._path = path
        except OSError:
            pass

    def _emit(self, level: str, message: str) -> None:
        from datetime import datetime

        line = f"{datetime.now():%H:%M:%S} [{level}] {message}"
        self.sink(line)
        if self._path is not None:
            try:
                with self._path.open("a", encoding="utf-8") as fh:
                    fh.write(f"{datetime.now():%Y-%m-%d} {line}\n")
            except OSError:
                pass

    def info(self, message: str) -> None:
        self._emit("信息", message)

    def ok(self, message: str) -> None:
        self._emit("成功", message)

    def warn(self, message: str) -> None:
        self._emit("警告", message)

    def error(self, message: str) -> None:
        self._emit("错误", message)


def _is_admin() -> bool:
    return win32.is_admin()


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1180x720")
        self.minsize(1000, 600)

        self.cfg = core.Config.load()
        self.log_queue: queue.Queue[str] = queue.Queue()
        # 后台任务完成回调统一走队列：工作线程**不能**直接调 self.after，
        # 主循环还没起来时（__init__ 里就发起过一次列表刷新）会抛 RuntimeError，
        # 回调不执行 → refresh_list 的 _scanning 永远卡住 → 左侧列表再也不更新。
        self._bg_results: queue.Queue = queue.Queue()
        self._scan_started = 0.0
        self._scan_token = 0
        self._relaunching = False
        self.log = GuiLog(self.log_queue.put)
        self._scanning = False
        self._preview_busy = False
        self._connecting = False
        self._preview_img = None
        self._embedded = None
        self._backend = None          # 当前**显示**的后端实例（None = 没显示）
        self._backend_sub_id = 0      # 当前显示的是哪个子系统
        self._sessions: dict[int, object] = {}   # 各子系统的活动会话（可同时存在多个）
        # 覆盖窗口后端（FreeRDP）的会话：接口与 NativeHostBackend 不同，
        # 单独登记，切换/注销/退出时一起清理。
        self._overlay_sessions: dict[int, object] = {}
        self._fps: dict[int, tuple[int, float]] = {}   # 用于计算帧率
        self._fps_hist: dict[int, list] = {}           # 5 秒滑动窗口
        self._fps_logged: dict[int, float] = {}        # 上次写日志的时间
        self._sessions_cache: list = []                 # 会话列表缓存（避免界面线程频繁查询）
        self._sessions_at = 0.0
        self._connect_cooldown_until = 0.0   # 连接失败后的冷却截止时间
        self._recovery_tried = False         # 本次故障是否已尝试过自愈
        self._waiting_recovery = False
        self._preflight_busy = False
        self.preview_on = tk.BooleanVar(value=True)
        self._rows: dict[int, tuple[core.Subsystem, int | None, int | None]] = {}

        self._build()
        self._normalize_clients()
        self._drain_bg()
        self.after(1000, self._embed_tick)
        self.after(1500, self._info_tick)
        self._poll_log()
        self.refresh_env()
        self.refresh_list()
        self.after(3000, self._auto_refresh)
        self.after(2000, self._preview_tick)

        self._install_hotkey()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<FocusIn>", self._on_focus)

        if not _is_admin():
            self.log.warn("当前不是管理员：登录 / 打开程序 / 退出登录 会失败。"
                          "点右上角「以管理员重启」（会弹 UAC），或用管理员终端运行 python entry.py")
        else:
            self.log.info("已以管理员身份运行")

        # 启动自检：放到后台（wevtutil/sc 不能在 UI 线程同步跑，否则首屏卡顿）
        self._startup_preflight()

        # 清理离线账号遗留的加载任务：它们在账号不在线时被触发会挂载用户配置，
        # 把 ProfileList State 顶成非 0，之后该账号登录必然卡死。
        # 放到后台：全量 schtasks 查询 + 若干删除会明显拖慢启动。
        self._run_bg(lambda: launcher.cleanup_offline_tasks(self.log))

    # ---------------------------------------------------------------- 热键

    def _install_hotkey(self) -> None:
        """全局热键：把子系统窗口移出屏幕 / 放回来（组合键可配置）。"""
        self._hotkey_queue: queue.Queue[int] = queue.Queue()
        self._captured = False           # 鼠标是否接管在当前画面里
        self._capture_points: dict[int, tuple[int, int, int]] = {}
        self._capture_pending = False    # 正在读取子系统光标（接管前置动作）
        self._capture_gen = 0
        # 生命周期串行锁：同一时刻只允许一个"连接/拆除"动作。
        # 依据：会话生命周期重叠（并发新建、拆除未完成就重连）是 wedge 的主要触发。
        self._lifecycle_busy: str | None = None
        self._not_ready: set = set()     # 正在初始化、尚未就绪的会话 id（禁止此时拆除）
        self._hotkey_pending = False     # 连接期间被推迟的热键重注册
        self._hotkey_defer_logged = False
        self._hotkey_ready = False
        self._hotkey_logged = False
        self._hotkey_tid = None
        self._hotkey_thread = None
        self._hotkey_applied = None
        self._hotkey_starting = None
        self._hotkey_gen = 0
        self._apply_hotkey()

        def poll():
            if self._hotkey_ready and not self._hotkey_logged:
                self._hotkey_logged = True
                self.log.info(f"热键已启用：{self.cfg.hotkey} 收回 / 交还子系统鼠标")
            try:
                while True:
                    self._hotkey_queue.get_nowait()
                    if not self._hotkey_allowed():
                        # 初始化窗口保护：连接/拆除期间不响应接管热键，
                        # 避免辅助动作干扰会话建立（wedge 触发 T1）。
                        if not self._hotkey_defer_logged:
                            self._hotkey_defer_logged = True
                            self.log.info("连接/拆除进行中，热键暂不生效（保护会话初始化窗口）")
                        continue
                    self._hotkey_defer_logged = False
                    self.toggle_mouse()
            except queue.Empty:
                pass
            self.after(120, poll)

        self.after(120, poll)

    def _apply_hotkey(self) -> None:
        # 初始化窗口保护：连接/拆除期间不重启热键线程
        # （线程启停与主线程调用竞态曾是访问违例崩溃的来源）。
        if getattr(self, "_connecting", False) or getattr(self, "_lifecycle_busy", None):
            self._hotkey_pending = True
            return
        mods, vk = parse_hotkey(self.cfg.hotkey)
        # 热键没变就不重建线程：避免保存设置时反复启停热键线程（也是一种竞态来源）
        target = (mods, vk)
        if target == self._hotkey_applied or target == self._hotkey_starting:
            return
        self._hotkey_starting = target
        self._hotkey_gen += 1
        gen = self._hotkey_gen
        combo = self.cfg.hotkey
        self._hotkey_logged = False
        # 必须等旧线程真正退出（它会 UnregisterHotKey）再注册，否则新注册会失败，
        # 且旧实现已提前更新 applied → 热键永久失效。
        self._stop_hotkey_thread()

        def worker():
            # 签名已在 win32 模块导入时统一设置好（运行期修改 ctypes 签名不是线程安全的）
            user32 = win32.user32
            kernel32 = win32.kernel32
            tid = kernel32.GetCurrentThreadId()
            if self._hotkey_gen != gen:
                return
            self._hotkey_tid = tid
            if not user32.RegisterHotKey(None, 1, mods | MOD_NOREPEAT, vk):
                if self._hotkey_gen == gen:
                    self._hotkey_starting = None
                    self._hotkey_applied = None
                    self._hotkey_ready = False
                    self.log.warn(
                        f"热键 {combo} 注册失败（可能被其他程序占用）；"
                        "可在设置里换一个组合键")
                return
            if self._hotkey_gen != gen:
                user32.UnregisterHotKey(None, 1)
                if self._hotkey_tid == tid:
                    self._hotkey_tid = None
                return
            self._hotkey_starting = None
            self._hotkey_applied = target
            self._hotkey_ready = True
            msg = wt.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    self._hotkey_queue.put(1)
            user32.UnregisterHotKey(None, 1)
            if self._hotkey_tid == tid:
                self._hotkey_tid = None

        thread = threading.Thread(target=worker, daemon=True)
        self._hotkey_thread = thread
        thread.start()

    def _stop_hotkey_thread(self, timeout: float = 1.0) -> None:
        """停止旧的全局热键线程，并等它 UnregisterHotKey 完成。"""
        thread = getattr(self, "_hotkey_thread", None)
        tid = getattr(self, "_hotkey_tid", None)
        if tid:
            try:
                win32.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive():
            try:
                thread.join(timeout)
            except RuntimeError:
                pass
        self._hotkey_thread = None
        self._hotkey_tid = None
        self._hotkey_ready = False
        self._hotkey_applied = None

    def on_settings(self) -> None:
        SettingsDialog(self)

    def on_change_password(self) -> None:
        sub = self.selected()
        if not sub:
            messagebox.showinfo("提示", "先在左侧选一个子系统")
            return
        PasswordDialog(self, sub)

    def toggle_mouse(self) -> None:
        """接管 / 释放鼠标。F9 热键与「接管鼠标」按钮都走这里。

        ⚠ 这里曾经残留着旧实现：在 native 后端直接调用 toggle_compact()，
        导致点「接管鼠标」实际执行的是"缩略视图切换"，缩放画面；
        而 set_captured() 从未被调用，鼠标一直停在"释放（屏蔽输入）"状态，
        所以点不进子系统。别再把它改回去。
        """
        sub = self.selected()
        if sub is None:
            self.log.warn("先选一个子系统，再接管鼠标")
            return
        if self._backend is None or self._session(sub) is None:
            self.log.warn("这个子系统还没登录：先点「登录」，画面出来后再接管鼠标")
            return
        self.set_captured(not self._captured, warp=True)

    def toggle_popout(self) -> None:
        """（旧功能）把外部远程桌面窗口弹出 / 贴回。原生内嵌模式不需要它，保留给外部窗口后端。"""
        sub = self.selected()
        # FreeRDP 后端：客户端由我们持有，不依赖运行时记录
        if self._backend is not None and win32.is_window(self._backend.hwnd):
            if self._embedded:
                self.detach_window()
                self.log.ok(f"{sub.name if sub else ''} 画面已弹出；再按 {self.cfg.hotkey} 可重新贴回")
                return
            target = sub or (self.cfg.subsystems[0] if self.cfg.subsystems else None)
            if target is not None and self.embed_window(target):
                self.log.ok("画面已贴回工作区")
            else:
                self.log.warn("贴回失败，看日志")
            return

        pid = launcher.client_pid(sub.user) if sub else None
        if not pid:
            # 选中的子系统没有窗口时，自动找正在运行的那个
            for candidate in self.cfg.subsystems:
                candidate_pid = launcher.client_pid(candidate.user)
                if candidate_pid:
                    sub = candidate
                    pid = candidate_pid
                    break
        if not sub or not pid:
            self.log.warn("没找到任何子系统的远程桌面窗口，先登录")
            return

        if self._embedded:
            same = self._embedded[2].id == sub.id
            self.detach_window()
            if same:
                self.log.ok(f"{sub.name} 画面已弹出，鼠标回到主系统；再按 {self.cfg.hotkey} 可重新嵌入")
                return

        if self.embed_window(sub):
            self.log.ok(f"{sub.name} 已嵌入界面；再按 {self.cfg.hotkey} 弹出并释放鼠标")
        else:
            win32.park(pid)
            self.deiconify()
            self.lift()
            self.focus_force()
            self.log.ok("嵌入失败，已把窗口移出屏幕；再按一次尝试放回")

    def embed_window(self, sub) -> bool:
        # 原生子窗口：本来就在画面区里，重新定位并显示即可
        if self._backend is not None and win32.is_window(self._backend.hwnd) \
                and isinstance(self._backend, backend_native.NativeHostBackend):
            hwnd = self._backend.hwnd
            f = self.screen_frame
            dx, dy, tw, th = self._screen_rect(sub)
            self._backend.embed(f.winfo_id(),
                                f.winfo_rootx() + dx, f.winfo_rooty() + dy, tw, th)
            self._embedded = (0, hwnd, sub, "native")
            self.preview_label.pack_forget()
            self._apply_panel(sub)
            return True

        # FreeRDP 覆盖窗口：客户端窗口保持顶层（覆盖在上面），输入才可用
        if self._backend is not None and win32.is_window(self._backend.hwnd):
            hwnd = self._backend.hwnd
            x = self.screen_frame.winfo_rootx()
            y = self.screen_frame.winfo_rooty()
            width = max(1, self.screen_frame.winfo_width())
            height = max(1, self.screen_frame.winfo_height())
            ok = self._backend.embed(self.screen_frame.winfo_id(), x, y, width, height)
            if not ok:
                self.log.warn("贴到画面区失败")
                return False
            self._embedded = (0, hwnd, sub, "freerdp")
            self.preview_label.pack_forget()
            self.update_idletasks()
            return True

        pid = launcher.client_pid(sub.user)
        if not pid:
            return False
        hwnd = win32.main_window(pid)
        if not hwnd:
            hwnd = launcher.host_hwnd(sub.user)
        if not hwnd:
            return False
        win32.reset_window(hwnd)
        self.update_idletasks()
        if launcher.host_pid(sub.user):
            ok = win32.attach_window(hwnd, self.screen_frame.winfo_id())
            mode = "child"
        else:
            x = self.screen_frame.winfo_rootx()
            y = self.screen_frame.winfo_rooty()
            width = self.screen_frame.winfo_width()
            height = self.screen_frame.winfo_height()
            ok = win32.make_overlay(hwnd, win32.top_level(self.winfo_id()),
                                    x, y, width, height)
            mode = "overlay"
        if not ok:
            return False
        self._embedded = (pid, hwnd, sub, mode)
        self.preview_label.pack_forget()
        self.update_idletasks()
        self._sync_embedded()
        self.after(300, self._sync_embedded)
        return True

    def detach_window(self) -> None:
        if not self._embedded:
            return
        pid, hwnd, _sub, mode = self._embedded
        self._embedded = None
        if mode == "native":
            if self._backend is not None:
                self._backend.detach()   # 只是隐藏，连接保持
            self.preview_label.pack(fill="both", expand=True)
            return
        if mode == "freerdp":
            if self._backend is not None:
                self._backend.detach()
            self.preview_label.pack(fill="both", expand=True)
            return
        if mode == "child":
            win32.detach_window(hwnd)
        else:
            win32.restore_overlay(hwnd)
        win32.park(pid)
        self.preview_label.pack(fill="both", expand=True)

    def _sync_embedded(self, _event=None) -> None:
        if not self._embedded:
            return
        _pid, hwnd, _sub, mode = self._embedded
        if mode == "native":
            if self._backend is not None and self.state() != "iconic":
                sub = self._embedded[2] if self._embedded else None
                if sub is not None:
                    f = self.screen_frame
                    dx, dy, tw, th = self._screen_rect(sub)
                    self._backend.move(f.winfo_rootx() + dx, f.winfo_rooty() + dy, tw, th)
                    self._apply_panel(sub)
            return
        if mode == "freerdp":
            if self._backend is not None and self.state() != "iconic":
                self._backend.move(
                    self.screen_frame.winfo_rootx(),
                    self.screen_frame.winfo_rooty(),
                    max(1, self.screen_frame.winfo_width()),
                    max(1, self.screen_frame.winfo_height()))
            return
        if mode == "child":
            width = max(1, self.screen_frame.winfo_width())
            height = max(1, self.screen_frame.winfo_height())
            win32.resize_child(hwnd, width, height)
            return
        if self.state() == "iconic":
            win32.user32.ShowWindow(hwnd, 0)
        else:
            x = self.screen_frame.winfo_rootx()
            y = self.screen_frame.winfo_rooty()
            width = max(1, self.screen_frame.winfo_width())
            height = max(1, self.screen_frame.winfo_height())
            win32.place_overlay(hwnd, x, y, width, height)

    def _normalize_clients(self) -> None:
        """启动时把上次异常退出留下的“置顶/子窗口”状态复位成普通窗口并停放。"""
        for sub in self.cfg.subsystems:
            pid = launcher.client_pid(sub.user)
            if not pid:
                continue
            hwnd = win32.main_window(pid)
            if not hwnd:
                hwnd = launcher.host_hwnd(sub.user)
            if not hwnd:
                continue
            style = win32._get_style(hwnd, -16)
            if not (style & win32.WS_CAPTION):
                win32.reset_window(hwnd)
                win32.park(pid)

    def _on_focus(self, _event=None) -> None:
        if not self._embedded:
            return
        mode = self._embedded[3]
        if mode == "freerdp" and self._backend is not None:
            self._backend.raise_above()
        elif mode == "overlay":
            win32.raise_overlay(self._embedded[1])

    def _embed_tick(self) -> None:
        """看护覆盖窗口：SDL 会自己改回窗口样式/尺寸，这里定期纠正。

        没有这个看护，画面会退化成"独立窗口 + 不跟随 + F9 失效"。
        """
        try:
            if self._embedded and self._embedded[3] == "freerdp" and self._backend is not None:
                hwnd = self._backend.hwnd
                if win32.is_window(hwnd):
                    if self.state() == "iconic":
                        win32.user32.ShowWindow(hwnd, 0)
                    else:
                        win32.user32.ShowWindow(hwnd, 4)      # SW_SHOWNOACTIVATE
                        if self._backend.ensure_overlay(
                                self.screen_frame.winfo_rootx(),
                                self.screen_frame.winfo_rooty(),
                                max(1, self.screen_frame.winfo_width()),
                                max(1, self.screen_frame.winfo_height())):
                            self.log.info("画面窗口被重置，已重新贴回")
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.after(1000, self._embed_tick)

    def _on_close(self) -> None:
        # 关闭前：先脱离画面（避免挂到正在销毁的窗口上），再**优雅停掉客户端**
        try:
            if self._embedded:
                self.detach_window()
        except Exception:  # noqa: BLE001
            pass
        for sid, live in list(self._sessions.items()):
            try:
                self.log.info(f"正在关闭会话 {sid}…")
                live.stop()
            except Exception:  # noqa: BLE001
                pass
        for sid, live in list(self._overlay_sessions.items()):
            try:
                self.log.info(f"正在关闭覆盖窗口会话 {sid}…")
                live.stop()
            except Exception:  # noqa: BLE001
                pass
        # 关程序时的处理取决于设置：
        #   logoff_on_close=True（默认）→ 注销，机器上不留"其他用户正在使用"
        #   logoff_on_close=False       → 保留会话，下次启动直接接回
        # 注销会不会触发 Winlogon 崩溃只影响"新建会话"，不影响注销本身。
        if bool(getattr(self.cfg, "logoff_on_close", True)):
            for item in self.cfg.subsystems:
                if item.id in self._sessions or item.id in self._overlay_sessions:
                    try:
                        n = recovery.logoff_user(item.user)
                        if n:
                            self.log.info(f"已注销 {item.name} 的会话 {n} 个")
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        # 账号下线后加载任务只会带来风险（离线时被触发会挂载配置），
                        # 下次连接时按需重建即可。
                        launcher.remove_tasks(item.user, self.log)
                    except Exception:  # noqa: BLE001
                        pass
        else:
            self.log.info("已保留子系统会话（下次启动将直接接回）")
        self._sessions.clear()
        self._overlay_sessions.clear()
        self._backend = None
        self._backend_sub_id = 0
        # 关不掉（未响应 WM_CLOSE）的客户端在退出前再试一次，
        # 否则桌面上会留下一个再也无人管理的 RDP 窗口。
        try:
            if backend.retry_orphans():
                self.log.warn("已关闭先前未能关闭的远程桌面窗口")
        except Exception:  # noqa: BLE001
            pass
        for line in launcher.take_activity():
            self.log.warn(line)
        self.destroy()

    # ---------------------------------------------------------------- 界面

    def _build(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Treeview", rowheight=26)
        style.configure("Big.TButton", padding=(9, 5))

        outer = ttk.Frame(self)
        outer.pack(fill="both", expand=True)

        # ---- 左侧导航
        side = ttk.Frame(outer, width=250)
        side.pack(side="left", fill="y")
        side.pack_propagate(False)
        head = ttk.Frame(side, padding=(14, 12, 14, 6))
        head.pack(fill="x")
        ttk.Label(head, text="RdpDeck", font=("Microsoft YaHei UI", 15, "bold")).pack(anchor="w")
        ttk.Label(head, text="RDP 子系统", foreground="#777777",
                  font=("Microsoft YaHei UI", 9)).pack(anchor="w")

        list_wrap = ttk.Frame(side, padding=(8, 4))
        list_wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(list_wrap, columns=("label",), show="", selectmode="browse")
        self.tree.column("label", width=220)
        self.tree.tag_configure("running", background="#e8f5e9")
        self.tree.tag_configure("idle", background="#ffffff")
        self.tree.tag_configure("offline", foreground="#9e9e9e")
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(list_wrap, orient="vertical", command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_select())
        self.tree.bind("<Double-1>", lambda _e: self.toggle_compact())
        self.tree.bind("<Button-3>", self._popup_menu)

        tools = ttk.Frame(side, padding=(10, 4))
        tools.pack(fill="x")
        ttk.Button(tools, text="添加", command=self.on_add).pack(side="left", padx=2)
        ttk.Button(tools, text="删除", command=self.on_remove).pack(side="left", padx=2)
        ttk.Button(tools, text="设置", command=self.on_settings).pack(side="left", padx=2)
        ttk.Button(tools, text="说明", command=self.show_help).pack(side="left", padx=2)

        self.env_var = tk.StringVar(value="检测环境中…")
        ttk.Label(side, textvariable=self.env_var, wraplength=230,
                  padding=(12, 4, 12, 10), foreground="#666666",
                  font=("Microsoft YaHei UI", 8)).pack(fill="x")

        # ---- 右侧工作区
        work = ttk.Frame(outer, padding=(0, 10, 10, 8))
        work.pack(side="left", fill="both", expand=True)
        header = ttk.Frame(work)
        header.pack(fill="x")
        head_left = ttk.Frame(header)
        head_left.pack(side="left", fill="x", expand=True)
        self.workspace_title = tk.StringVar(value="未选择子系统")
        ttk.Label(head_left, textvariable=self.workspace_title,
                  font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
        self.hint_var = tk.StringVar(value="在左侧选一个子系统")
        ttk.Label(head_left, textvariable=self.hint_var,
                  foreground="#1565c0").pack(anchor="w")

        self.buttons: dict[str, ttk.Button] = {}

        # 不是管理员时给一个显眼的自救入口：登录/打开程序/注销都提权后才能做，
        # 而原来的提示让用户"点右上角「以管理员重启」"，界面上却没有这个按钮。
        if not _is_admin():
            ttk.Button(header, text="以管理员重启", command=self._relaunch_admin,
                       style="Big.TButton").pack(side="right", padx=(6, 0))

        def add_action(key: str, text: str, command, big: bool = False) -> None:
            button = ttk.Button(header, text=text, command=command,
                                style="Big.TButton" if big else "TButton")
            button.pack(side="right", padx=(6, 0))
            self.buttons[key] = button

        add_action("script", "脚本", self.on_script_tool)
        add_action("password", "改密码", self.on_change_password)
        add_action("capture", "接管鼠标", self.toggle_mouse)
        add_action("window", "缩略", self.toggle_compact)
        add_action("logoff", "退出登录", self.on_logoff)
        add_action("login", "登录", self.on_connect, big=True)

        self.screen_frame = ttk.Frame(work, width=640, height=360)
        self.screen_frame.pack(fill="both", expand=True, pady=(8, 6))
        self.screen_frame.bind("<Configure>", self._sync_embedded)
        # 主窗口被拖动时，frame 在父窗口内位置不变、不会触发 Configure，
        # 所以顶层窗口也要绑一次，否则画面不会跟着走。
        self.bind("<Configure>", self._sync_embedded)
        self.preview_label = ttk.Label(self.screen_frame, text="（未嵌入画面）", anchor="center")
        self.preview_label.pack(fill="both", expand=True)

        # 缩略模式下右侧的信息面板（默认不显示）
        self.info_frame = ttk.LabelFrame(self.screen_frame, text="子系统信息", padding=(12, 10))
        self.info_vars: dict[str, tk.StringVar] = {}
        _rows = [
            ("name", "子系统"), ("account", "账号"),
            ("session", "会话"), ("connect", "连接"),
            ("process", "监控进程"), ("memory", "内存占用"),
            ("frames", "画面"), ("reserved", "预留"),
        ]
        for index, (key, label) in enumerate(_rows):
            row = ttk.Frame(self.info_frame)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label, width=9, foreground="#666666").pack(side="left")
            var = tk.StringVar(value="—")
            self.info_vars[key] = var
            ttk.Label(row, textvariable=var, anchor="w").pack(side="left", fill="x", expand=True)
        ttk.Separator(self.info_frame).pack(fill="x", pady=(8, 6))
        ttk.Label(
            self.info_frame, foreground="#999999", wraplength=320, justify="left",
            text="（这里预留给后续功能：延迟、CPU 占用、帧率曲线、自动重启等）"
        ).pack(anchor="w")
        self.info_visible = False

        bottom = ttk.LabelFrame(work, text="日志", padding=(6, 4))
        bottom.pack(fill="x")
        self.log_text = tk.Text(bottom, height=6, wrap="none", font=("Consolas", 9))
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll = ttk.Scrollbar(bottom, orient="vertical", command=self.log_text.yview)
        log_scroll.pack(side="right", fill="y")
        self.log_text.configure(yscrollcommand=log_scroll.set, state="disabled")

        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(self, textvariable=self.status_var, anchor="w", padding=(12, 2)).pack(fill="x")

    # ---------------------------------------------------------------- 基础

    def _poll_log(self) -> None:
        try:
            while True:
                line = self.log_queue.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", line + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass
        finally:
            # 重调度必须放在 finally：回调里一旦抛异常，这条链就永久停了
            # （日志不再上屏、列表不再刷新）。
            self.after(120, self._poll_log)

    def _auto_refresh(self) -> None:
        try:
            self.refresh_list()
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"刷新列表失败：{exc}")
        finally:
            self.after(3000, self._auto_refresh)

    def selected(self) -> core.Subsystem | None:
        selection = self.tree.selection()
        if not selection:
            return None
        return self.cfg.find(selection[0])

    def _run_bg(self, work, done=None) -> None:
        def runner():
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001
                self.log.error(f"{exc}")
                result = None
            if done:
                # 不能从工作线程直接调 self.after（见 __init__ 的说明），
                # 统一投递给主线程的 _drain_bg 消费。
                self._bg_results.put((done, result))

        threading.Thread(target=runner, daemon=True).start()

    def _drain_bg(self) -> None:
        """主线程消费后台任务的结果（替代跨线程 self.after）。"""
        try:
            while True:
                callback, result = self._bg_results.get_nowait()
                try:
                    callback(result)
                except Exception as exc:  # noqa: BLE001
                    self.log.error(f"界面更新失败：{exc}")
        except queue.Empty:
            pass
        finally:
            self.after(50, self._drain_bg)

    def _session(self, sub: core.Subsystem) -> int | None:
        row = self._rows.get(sub.id)
        if row is not None:
            return row[1]
        session = launcher.session_for(sub)
        return session["id"] if session else None

    def _save_cfg(self) -> bool:
        """保存配置；读盘失败后拒绝写入，避免把磁盘上的子系统清空。"""
        try:
            self.cfg.save()
            return True
        except OSError as exc:
            self.log.error(f"保存配置失败：{exc}")
            return False

    def _pid(self, sub: core.Subsystem) -> int | None:
        row = self._rows.get(sub.id)
        if row is not None:
            return row[2]
        sid = self._session(sub)
        if sid and sub.exe:
            return win32.find_in_session(sub.exe, sid)
        return None

    def _on_select(self) -> None:
        """切换选中项：把画面切到该子系统的会话（没有就清空），并刷新按钮。"""
        sub = self.selected()
        if sub is not None and self._backend is not None and self._backend_sub_id != sub.id:
            self._show_session(sub)
            self.refresh_preview()
            return
        if sub is not None and self._backend is None and (
                self._sessions.get(sub.id) is not None
                or self._overlay_sessions.get(sub.id) is not None):
            self._show_session(sub)
            self.refresh_preview()
            return
        if sub is not None:
            self._apply_panel(sub)
        self._update_buttons()
        self.refresh_preview()

    def _update_buttons(self) -> None:
        sub = self.selected()
        if not sub:
            for button in self.buttons.values():
                button.state(["!disabled"])
            self.buttons["logoff"].state(["disabled"])
            self.buttons["window"].state(["disabled"])
            self.workspace_title.set("未选择子系统")
            self.hint_var.set("选一个子系统 → 点「登录」，然后在它的桌面里手动打开游戏。")
            return

        backend_live = False
        live = self._sessions.get(sub.id)
        if live is not None and getattr(live, "hwnd", 0) and win32.is_window(live.hwnd):
            backend_live = True
        connected = backend_live or (self._session(sub) is not None)
        running = self._pid(sub) is not None

        def enable(key: str, ok: bool) -> None:
            self.buttons[key].state(["!disabled"] if ok else ["disabled"])

        enable("login", not connected)
        enable("logoff", connected)
        enable("window", connected)
        enable("capture", backend_live)
        self.buttons["window"].configure(
            text="展开" if bool(getattr(sub, "compact", False)) else "缩略")
        self._refresh_capture_ui()
        self.workspace_title.set(sub.name)

        if not connected:
            self.hint_var.set(f"{sub.name} 未登录 → 点「登录」")
        elif running:
            self.hint_var.set(
                f"{sub.name} 游戏在运行，内存上限自动生效；按 {self.cfg.hotkey} 收回/交还鼠标")
        elif backend_live:
            self.hint_var.set(
                f"{sub.name} 已连接（FreeRDP）→ 在桌面里打开游戏；按 {self.cfg.hotkey} 弹出/贴回画面")
        else:
            self.hint_var.set(
                f"{sub.name} 已登录 → 在桌面里手动打开游戏，内存上限会自动套上")

    # ---------------------------------------------------------------- 环境

    def refresh_env(self) -> None:
        self.status_var.set("检测环境中…")

        def work():
            return env.collect()

        def done(info):
            if info is None:
                self.env_var.set("环境检测失败")
                return
            mark = lambda ok: "✓" if ok else "✗"
            self.env_var.set(
                f"RDPWrap {mark(info.installed)}    INI {mark(info.ini_ok)}    "
                f"远程桌面 {mark(info.rdp_enabled)}    会话 {len(info.sessions)}    "
                f"管理员 {mark(info.admin)}"
            )
            self.status_var.set(f"termsrv {info.termsrv or '?'}    RDPWrap 目录 {info.rdpwrap_dir}")

        self._run_bg(work, done)

    # ---------------------------------------------------------------- 列表

    def refresh_list(self, force: bool = False) -> None:
        now = time.time()
        if self._scanning and not force:
            # 自愈：正常一轮扫描（几次 WTS 查询）远不到 20 秒。超过这个时间
            # 说明回调丢了（旧版跨线程 after 失败的后果），别再让列表永久停更。
            if now - self._scan_started < 20:
                return
            self.log.warn("上一次列表扫描超时，重新扫描")
        self._scanning = True
        self._scan_started = now
        # 每轮扫描一个编号：force 刷新会与在飞的扫描重叠，让旧结果作废，
        # 否则"刚添加的子系统"可能被旧 rows 覆盖掉（闪一下又消失）。
        self._scan_token += 1
        token = self._scan_token
        loaded = core.Config.load()
        if core.Config.load_error:
            # 读盘失败时不要用空配置替换现有列表：否则随后任何 save 都会把
            # 磁盘上的子系统整体清空（历史 bug：「配置一夜清空」）。
            self.log.error(f"读取配置失败（{core.Config.load_error}），保留当前列表")
        else:
            self.cfg = loaded

        def work():
            rows = []
            for sub in self.cfg.subsystems:
                session = launcher.session_for(sub)
                sid = session["id"] if session else None
                try:
                    pid = (win32.find_in_session(sub.watch_exe, sid)
                           if (sid and sub.watch_exe) else None)
                except Exception:  # noqa: BLE001
                    pid = None
                rows.append((sub, sid, pid))
            return rows

        def done(rows):
            if token != self._scan_token:
                return
            self._scanning = False
            try:
                if rows is None:
                    return
                selected = self.tree.selection()
                self.tree.delete(*self.tree.get_children())
                self._rows = {sub.id: (sub, sid, pid) for sub, sid, pid in rows}
                for sub, sid, pid in rows:
                    if sid is None:
                        state, tag = "未登录", "offline"
                    elif pid:
                        state, tag = f"已登录 · 运行中（#{sid}）", "running"
                    else:
                        state, tag = f"已登录 · 空闲（#{sid}）", "idle"
                    self.tree.insert(
                        "", "end", iid=str(sub.id),
                        values=(f"{sub.name}    {state}",),
                        tags=(tag,),
                    )
                for item in selected:
                    if self.tree.exists(item):
                        self.tree.selection_set(item)
                if not self.tree.selection():
                    children = self.tree.get_children()
                    if children:
                        self.tree.selection_set(children[0])
            finally:
                self._update_buttons()

        self._run_bg(work, done)

    # ---------------------------------------------------------------- 预览

    def refresh_preview(self) -> None:
        if self._embedded or not self.preview_on.get() or self._preview_busy:
            return
        sub = self.selected()
        if not sub:
            self._preview_img = None
            self.preview_label.configure(image="", text="（选中子系统后显示）")
            return
        sid = self._session(sub)
        if sid is None:
            self._preview_img = None
            self.preview_label.configure(image="", text="未登录")
            return
        self._preview_busy = True
        path = core.kvm_dir() / f"preview_{sid}.png"

        def work():
            return launcher.agent_request(
                sid, {"cmd": "capture", "path": str(path), "width": 400}
            )

        def done(reply):
            self._preview_busy = False
            if not reply or not reply.get("ok"):
                self.preview_label.configure(image="", text="暂无画面")
                return
            try:
                image = tk.PhotoImage(file=str(path))
            except tk.TclError:
                return
            self._preview_img = image
            self.preview_label.configure(image=image, text="")

        self._run_bg(work, done)

    def _preview_tick(self) -> None:
        try:
            self.refresh_preview()
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"刷新预览失败：{exc}")
        finally:
            self.after(2000, self._preview_tick)

    # ---------------------------------------------------------------- 动作

    def report_callback_exception(self, exc, val, tb) -> None:
        """把 Tk 回调里的异常写进日志（窗口化程序会丢弃 stderr）。"""
        import traceback

        text = "".join(traceback.format_exception(exc, val, tb))
        try:
            self.log.error("界面回调异常：\n" + text)
        except Exception:  # noqa: BLE001
            pass

    def _preflight_probe(self, user: str):
        """在后台线程执行真正的连接前守卫（只读，不碰界面）。"""
        try:
            return recovery.preflight(user)
        except Exception as exc:  # noqa: BLE001
            self.log.warn(f"连接前自检失败（忽略）：{exc}")
            return None

    def _startup_preflight(self) -> None:
        """启动自检：放到后台，避免 sc.exe/wevtutil 阻塞首屏。"""
        user = self.cfg.subsystems[0].user if self.cfg.subsystems else ""

        def work():
            return self._preflight_probe(user)

        def done(result):
            if not result:
                return
            ok, reason, need_reboot = result
            if ok:
                return
            if need_reboot:
                self.log.error(f"服务端状态异常：{reason}")
                self.log.warn("在重启电脑之前，登录会被程序阻止（避免留下更多坏会话）")
            else:
                self.log.warn(f"服务端状态异常：{reason}（稍后会自动恢复）")

        self._run_bg(work, done)

    def _preflight(self, sub) -> None:
        """连接前守卫（异步）：服务端已损坏时拦住，避免把机器推进"只能重启"。"""
        if self._preflight_busy:
            self.log.info("正在检查服务端状态，请稍候…")
            return
        self._preflight_busy = True
        self.buttons["login"].state(["disabled"])
        self.status_var.set(f"正在检查 {sub.user} 的服务端状态…")

        def work():
            return self._preflight_probe(sub.user)

        def done(result):
            self._preflight_busy = False
            if result is None:
                ok, reason, need_reboot = True, "", False
            else:
                ok, reason, need_reboot = result
            if not ok:
                self._handle_preflight_failure(sub, reason, need_reboot)
                self._update_buttons()
                return
            self._waiting_recovery = False
            self._after_preflight(sub)

        self._run_bg(work, done)

    def _handle_preflight_failure(self, sub, reason: str, need_reboot: bool) -> None:
        self.status_var.set("服务端状态异常，暂不连接")
        if need_reboot:
            self.log.error(f"已阻止连接：{reason}")
            self.log.warn("提示：这种情况无法在运行中恢复，请重启电脑后再登录")
            self._connect_cooldown_until = time.time() + 30
            messagebox.showwarning(
                "暂时无法连接",
                f"{reason}\n\n"
                "继续尝试会让服务端状态更糟（每次失败都会留下一个坏会话），"
                "因此程序已阻止本次连接。\n\n"
                "请重启电脑后重试。")
            return

        self.log.warn(f"已阻止连接：{reason}")
        self.log.info("后台每 25 秒自检一次，恢复后会在日志里提示")
        self._start_recovery_waiter(sub)

    def _after_preflight(self, sub) -> None:
        """守卫通过后的连接分派（之后不再有同步的 wevtutil/sc 调用）。"""
        self._update_buttons()
        current = self.selected()
        if current is None or current.id != sub.id:
            self.log.info("所选子系统已变化，本次登录已取消")
            return
        if self._lifecycle_busy or self._connecting:
            self.log.warn("连接/拆除进行中，本次登录已取消")
            return
        self._recovery_tried = False   # 用户主动点登录，允许再试一次自愈
        wait = self._cooldown_left()
        if wait > 0:
            self.log.warn(f"连接冷却中，请 {wait:.0f} 秒后再试")
            return
        if self.cfg.backend == "native":
            self._connect_native(sub)
            return
        if self.cfg.backend == "freerdp":
            self._connect_freerdp(sub)
            return
        if self._session(sub) is not None:
            self.log.info(f"{sub.name} 已经登录，直接显示画面")
            if not self.embed_window(sub):
                self.log.warn("画面窗口还没准备好，稍后再点一次「登录」或按 F9")
            return
        self._connecting = True
        self._lifecycle_busy = f"登录 {sub.name}"
        self.buttons["login"].state(["disabled"])
        self.status_var.set(f"正在登录 {sub.user} …")

        def work():
            return launcher.connect_client(sub, self.log)

        def done(ok):
            self._connecting = False
            self._lifecycle_end()
            self.status_var.set("登录完成" if ok else "登录失败")
            self.refresh_list()
            current = self.selected()
            if ok and current is not None:
                self.after(600, lambda: self.embed_window(current))

        self._run_bg(work, done)

    def _start_recovery_waiter(self, sub) -> None:
        """后台等待服务端恢复（幽灵会话通常 5–10 分钟自行消失）。"""
        if getattr(self, "_waiting_recovery", False):
            return
        self._waiting_recovery = True

        def tick(count: int = 1) -> None:
            if not getattr(self, "_waiting_recovery", False):
                return

            def work():
                return self._preflight_probe(sub.user)

            def done(result):
                if not getattr(self, "_waiting_recovery", False):
                    return
                if result is None:
                    ok, reason, need_reboot = False, "自检异常", False
                else:
                    ok, reason, need_reboot = result
                if ok:
                    self._waiting_recovery = False
                    self.log.ok("服务端已恢复，可以重新点「登录」")
                    self.status_var.set("可以登录")
                    self._update_buttons()
                    return
                if count % 8 == 0:
                    self.log.info(f"仍在等待服务端恢复（{reason}）")
                self.after(25000, lambda: tick(count + 1))

            self._run_bg(work, done)

        self.after(25000, lambda: tick(1))

    def on_connect(self) -> None:
        sub = self.selected()
        if not sub:
            kids = self.tree.get_children()
            if kids:
                self.tree.selection_set(kids[0])
                sub = self.selected()
            if not sub:
                self.log.warn("先在左侧选一个子系统，再点「登录」")
                return
        self.log.info(f"点击登录：{sub.name}（后端子 {self.cfg.backend}）")
        if self._lifecycle_busy:
            self.log.warn(f"{self._lifecycle_busy}进行中，请等它完成再登录（会话生命周期不能重叠）")
            return
        if self._connecting:
            return
        if self._preflight_busy:
            self.log.info("正在检查服务端状态，请稍候…")
            return
        self._preflight(sub)

    # ---------------------------------------------------------------- FreeRDP 后端

    def _lifecycle_begin(self, what: str) -> bool:
        """生命周期串行锁：同一时刻只允许一个连接/拆除动作。

        会话生命周期重叠（并发新建会话、拆除未完成就重连）是 wedge 的主要触发，
        见 docs/WEDGE-ANALYSIS.md 的 T2/T3/T4。Tk 回调都在主线程，标志位即可。
        """
        if self._lifecycle_busy:
            self.log.warn(f"{self._lifecycle_busy}进行中，请等它完成再操作（会话生命周期不能重叠）")
            return False
        self._lifecycle_busy = what
        return True

    def _lifecycle_end(self) -> None:
        self._lifecycle_busy = None
        self._hotkey_defer_logged = False
        if getattr(self, "_hotkey_pending", False):
            self._hotkey_pending = False
            self._apply_hotkey()

    def _hotkey_allowed(self) -> bool:
        """连接/拆除期间不响应接管热键（保护会话初始化窗口）。"""
        return not (getattr(self, "_connecting", False) or self._lifecycle_busy)

    # ---------------------------------------------------------------- 连接后看门狗

    def _ensure_agent_async(self, sub) -> None:
        """确保会话内代理在跑（后台执行，界面不卡）。

        代理提供脚本/连点/抓帧/打开程序这些"会话内代劳"的能力。native 后端不经过
        launcher 的连接编排，所以必须在"会话已就绪"之后主动补这一步；否则
        agent_request 拿不到代理，界面只会弹一个「启动失败 None」。
        """
        def work():
            ok = launcher.ensure_agent(sub, self.log)
            if ok:
                launcher.configure_watch(sub, self.log)
            return ok

        def done(ok):
            if not ok:
                self.log.warn(
                    f"{sub.name}：会话内代理没有启动，脚本 / 连点 / 抓帧 / 打开程序会不可用"
                    "（可重新登录该子系统重试）")

        self._run_bg(work, done)

    def _start_connect_watchdog(self, sub, bk) -> None:
        """连接后 6 秒内用三重断言确认会话真的建成了，替代 30 秒盲等。

        依据 docs/WEDGE-ANALYSIS.md：CONNECTED 只代表协议通了；
        服务端把会话卡在"查询中"时，盲等会让半初始化会话长时间挂着，
        正是坏会话槽形成的窗口。快速失败 + 主动断开能缩短这个窗口。
        """
        from . import watchdog as wd

        started = time.time()

        def tick():
            # 会话已被拆除/替换（用户手动退出等）就不再观察
            if self._sessions.get(sub.id) is not bk:
                return
            elapsed = time.time() - started

            def work():
                # WTS / wevtutil 读观察放后台，避免 UI 线程卡顿。
                try:
                    return self._watchdog_observation(sub, elapsed)
                except Exception as exc:  # noqa: BLE001
                    self.log.warn(f"看门狗采样失败（{exc}）")
                    return None

            def done(obs):
                if self._sessions.get(sub.id) is not bk:
                    return
                if obs is None:
                    self.after(500, tick)
                    return
                # 原生宿主计数只能在主线程读：后台采样期间宿主可能已被销毁，
                # 跨线程访问会竞态（use-after-free）。
                frames, colors = self._host_frame_counters(bk)
                observation = wd.Observation(
                    elapsed=obs["elapsed"],
                    session_present=obs["session_present"],
                    session_active=obs["session_active"],
                    session_query=obs["session_query"],
                    frames=frames, colors=colors,
                    init_failure_age=obs["init_failure_age"])
                verdict = wd.decide(observation)
                if verdict == wd.OK:
                    self._not_ready.discard(sub.id)
                    recovery.note_connect_result(True)
                    self.log.ok(f"{sub.name} 会话已就绪（看门狗 {elapsed:.1f}s）")
                    # native 后端不经过 launcher 的连接编排，这里必须补上"拉起会话内代理"。
                    # 之前漏了这一步：代理从未启动 → 脚本/连点/抓帧/打开程序全部执行不了
                    # （脚本面板表现为「启动失败 None」）。
                    self._ensure_agent_async(sub)
                    return
                if verdict != wd.PENDING:
                    self._watchdog_fail(sub, bk, wd.describe(verdict))
                    return
                self.after(500, tick)

            self._run_bg(work, done)

        self.after(500, tick)

    @staticmethod
    def _host_frame_counters(bk) -> tuple[int, int]:
        """读原生宿主的帧计数（必须在主线程调用）。"""
        frames, colors = 0, 0
        hostobj = getattr(bk, "_host", None)
        if hostobj is not None:
            try:
                frames = hostobj.counters()[6]      # 真实画面帧数
                colors = hostobj.frame_stats()[0]   # 帧缓冲不同颜色数
            except Exception:  # noqa: BLE001
                pass
        return frames, colors

    @staticmethod
    def _watchdog_observation(sub, elapsed: float) -> dict:
        """采集一份现场观察里可在后台线程完成的部分（WTS / 事件日志）。"""
        try:
            sessions = recovery.sessions_for_user(sub.user)
        except Exception:  # noqa: BLE001
            sessions = []
        active = any(s.get("state") == "活动" for s in sessions)
        query = any(s.get("state") in ("查询中", "初始化") for s in sessions)

        # 只看"本次连接期间新出现"的会话初始化失败（事件 36）
        age = None
        if elapsed >= 1.0:
            a = recovery.session_init_failure_age(force=True)
            if a is not None and a <= elapsed + 1.0:
                age = a

        return {
            "elapsed": elapsed,
            "session_present": bool(sessions),
            "session_active": active,
            "session_query": query,
            "init_failure_age": age,
        }

    def _watchdog_fail(self, sub, bk, reason: str) -> None:
        """会话没建成：主动断开并收紧状态，不再盲等超时。"""
        self._not_ready.discard(sub.id)
        recovery.note_connect_result(False)
        self.log.error(f"{sub.name} 连接未就绪（{reason}），已主动断开，避免留下坏会话")
        if self._captured and self._backend is bk:
            self.set_captured(False)
        try:
            bk.stop()
        except Exception:  # noqa: BLE001
            pass
        if self._sessions.get(sub.id) is bk:
            self._sessions.pop(sub.id, None)
        if self._backend is bk:
            self._backend = None
            self._backend_sub_id = 0
            self._embedded = None
        self._connect_cooldown_until = time.time() + 30
        self.status_var.set("连接未就绪")
        self.log.warn("若反复出现，服务端会话层可能已损坏，需要重启电脑（连接前守卫会给出判断）")
        self._update_buttons()
        self.refresh_list()
        self.refresh_preview()

    def _cooldown_left(self) -> float:
        return max(0.0, self._connect_cooldown_until - time.time())

    THUMB_MAX_W = 460

    def _screen_rect(self, sub):
        """画面应放在画面区内的哪个矩形（相对于画面区）。"""
        f = self.screen_frame
        w, h = max(1, f.winfo_width()), max(1, f.winfo_height())
        if not bool(getattr(sub, "compact", False)):
            return (0, 0, w, h)
        thumb_w = min(max(int(w * 0.42), 220), self.THUMB_MAX_W)
        thumb_h = int(thumb_w * 9 / 16)
        if thumb_h > h - 24:
            thumb_h = max(90, h - 24)
            thumb_w = int(thumb_h * 16 / 9)
        return (8, 8, thumb_w, thumb_h)

    def _apply_panel(self, sub) -> None:
        """缩略模式下把信息面板放到右侧；完整模式下收起。"""
        compact = bool(getattr(sub, "compact", False)) and self._backend is not None
        if not compact:
            if self.info_visible:
                self.info_frame.place_forget()
                self.info_visible = False
            return
        f = self.screen_frame
        w, h = max(1, f.winfo_width()), max(1, f.winfo_height())
        dx, _dy, tw, _th = self._screen_rect(sub)
        px = dx + tw + 18
        self.info_frame.place(x=px, y=10, width=max(200, w - px - 12),
                              height=max(120, h - 20))
        self.info_visible = True
        self._refresh_info()

    def _refresh_info(self) -> None:
        if not self.info_visible:
            return
        sub = self.selected()
        if sub is None:
            return
        sid = None
        pid = None
        row = self._rows.get(sub.id)
        if row is not None:
            sid, pid = row[1], row[2]
        if pid is None:
            pid = self._pid(sub)
        live = self._sessions.get(sub.id)
        mem = win32.process_memory(pid) if pid else {}

        now_t = time.time()
        if now_t - self._sessions_at > 2.0:
            self._sessions_cache = win32.list_sessions()
            self._sessions_at = now_t

        self.info_vars["name"].set(sub.name)
        self.info_vars["account"].set(sub.user or "—")
        if sid is not None:
            info = next((s for s in self._sessions_cache if s["id"] == sid), None)
            state = info["state"] if info else "未知"
            self.info_vars["session"].set(f"#{sid} · {state}")
        else:
            self.info_vars["session"].set("未登录")
        if live is not None:
            w, h, frames = live.stats()
            counters = live._host.counters() if getattr(live, "_host", None) else [0] * 7
            real = counters[6] if len(counters) > 6 else frames
            self.info_vars["connect"].set(f"原生宿主 · {w}×{h}")
            prev = self._fps.get(sub.id)
            now = time.time()
            fps = 0.0
            if prev is not None and now - prev[1] > 0.2:
                fps = max(0.0, (real - prev[0]) / (now - prev[1]))
            self._fps[sub.id] = (real, now)
            # 记录帧率样本，用于 5 秒均值和日志遥测
            hist = self._fps_hist.setdefault(sub.id, [])
            hist.append((now, real))
            while hist and now - hist[0][0] > 5.0:
                hist.pop(0)
            avg = 0.0
            if len(hist) >= 2 and now - hist[0][0] > 0.5:
                avg = max(0.0, (real - hist[0][1]) / (now - hist[0][0]))
            self.info_vars["frames"].set(
                f"画面 {real} 帧 · 瞬时 {fps:.1f} / 5秒均 {avg:.1f} fps · 事件 {frames} · 绘制 {counters[5]}")
            # 每 10 秒往日志写一行，便于事后分析
            if now - self._fps_logged.get(sub.id, 0.0) > 10.0:
                self._fps_logged[sub.id] = now
                self.log.info(
                    f"性能 {sub.user}: 画面 {fps:.1f} fps（5秒均 {avg:.1f}）"
                    f" / 画面帧 {real} / 事件 {frames} / 绘制 {counters[5]}")
        else:
            self._fps.pop(sub.id, None)
            self._fps_hist.pop(sub.id, None)
            self.info_vars["connect"].set("未连接")
            self.info_vars["frames"].set("—")
        self.info_vars["process"].set(
            f"{sub.watch_exe or '—'}（PID {pid}）" if pid else f"{sub.watch_exe or '—'}（未运行）")
        if mem:
            limit = f" / 上限 {sub.mem_limit_mb} MB" if sub.mem_limit_mb else ""
            self.info_vars["memory"].set(f"{mem['working_set_mb']:.0f} MB{limit}")
        else:
            self.info_vars["memory"].set("—")
        self.info_vars["reserved"].set("延迟 / CPU / 帧率（待接入）")

    def _info_tick(self) -> None:
        try:
            self._refresh_info()
        except Exception:  # noqa: BLE001
            pass
        self.after(1500, self._info_tick)

    def _popup_menu(self, event) -> None:
        """右键菜单：缩略/完整、切换色深。"""
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        sub = self.selected()
        if sub is None:
            return
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(
            text="展开为完整画面" if getattr(sub, "compact", False) else "缩略显示",
            command=self.toggle_compact)
        depth = 32 if int(getattr(sub, "color_depth", 32) or 32) == 16 else 16
        menu.add_command(
            text=f"切换到 {depth} 位色深（需重新登录生效）",
            command=self.toggle_color_depth)
        menu.tk_popup(event.x_root, event.y_root)

    def toggle_color_depth(self) -> None:
        sub = self.selected()
        if sub is None:
            return
        cur = int(getattr(sub, "color_depth", 32) or 32)
        sub.color_depth = 32 if cur == 16 else 16
        self._save_cfg()
        self.log.info(f"{sub.name}：色深改为 {sub.color_depth} 位（重新登录后生效）")
        self._update_buttons()

    def set_captured(self, on: bool, warp: bool = False) -> None:
        """接管 / 释放 鼠标。

        接管：光标被限制在画面内，所有输入转发给子系统，按热键或按钮解除。
              传入 warp=True 时顺便把光标移到画面中心（按键接管时避免光标
              停在画面外，一接管就能直接操作）。
              接管生效前会读取子系统内的光标位置，供脚本/连点默认坐标使用。
        释放：光标自由移动（可从画面上经过）；是否转发输入由设置项
              "释放后仍可交互" 决定，默认不转发，避免误点。
        """
        sub = self.selected()
        bk = self._backend
        if bk is None or sub is None:
            self._capture_gen += 1
            self._capture_pending = False
            self._captured = False
            self._refresh_capture_ui()
            self.log.warn("没有可接管的画面：先登录一个子系统")
            return

        if on and not self._captured:
            self._begin_capture(sub, bk, warp)
            return
        if not on:
            self._capture_gen += 1
            self._capture_pending = False
        self._apply_capture(sub, bk, bool(on), warp)

    def _begin_capture(self, sub, bk, warp: bool) -> None:
        """接管前先取一次子系统光标位置（不阻塞 UI）。"""
        if self._capture_pending:
            self.log.info("正在接管鼠标，请稍候…")
            return
        # 每次接管都重新取快照；取不到就回退到画面中心，不能沿用旧会话的位置。
        self._capture_points.pop(sub.id, None)
        session_id = self._session(sub)
        if session_id is None or not launcher.agent_info(session_id):
            # 代理未就绪时先接管；没有位置快照就仍用画面中心作为默认点击位置。
            self._apply_capture(sub, bk, True, warp)
            return
        self._capture_pending = True
        self._capture_gen += 1
        gen = self._capture_gen

        def work():
            return launcher.agent_request(
                session_id, {"cmd": "cursor"}, timeout=1.0)

        def done(reply):
            if gen != self._capture_gen:
                return
            self._capture_pending = False
            if not self.winfo_exists():
                return
            current = self.selected()
            if (current is None or current.id != sub.id
                    or self._backend is not bk):
                return
            self._store_capture_point(sub, session_id, reply)
            self._apply_capture(sub, bk, True, warp)

        self._run_bg(work, done)

    def _apply_capture(self, sub, bk, on: bool, warp: bool) -> None:
        hostlib = host.NativeHost
        if on:
            mode = hostlib.CAPTURED
        else:
            mode = hostlib.RELEASED_PASS if bool(getattr(self.cfg, "released_input", False)) \
                else hostlib.RELEASED_BLOCK
        try:
            bk.set_input_mode(mode)
        except Exception:  # noqa: BLE001
            self._captured = False
            self._refresh_capture_ui()
            return

        if on and warp:
            try:
                bk.warp_center()
            except Exception:  # noqa: BLE001
                pass

        self._captured = bool(on)
        self._refresh_capture_ui()
        if on:
            self.log.ok(f"{sub.name}：鼠标已接管（{self.cfg.hotkey} 释放）")
        else:
            self.log.info(f"{sub.name}：鼠标已释放（{self.cfg.hotkey} 接管）")

    def _store_capture_point(self, sub, session_id: int, reply) -> None:
        if not reply or not reply.get("ok"):
            return
        try:
            x = int(reply.get("x"))
            y = int(reply.get("y"))
        except (TypeError, ValueError):
            return
        width = int(getattr(sub, "width", 0) or 1280)
        height = int(getattr(sub, "height", 0) or 720)
        if 0 <= x < width and 0 <= y < height:
            self._capture_points[sub.id] = (int(session_id), x, y)

    def _default_click_point(self, sub) -> tuple[int, int]:
        """脚本/连点对话框的默认点击坐标：接管时保存的子系统光标位置。"""
        width = int(getattr(sub, "width", 0) or 1280)
        height = int(getattr(sub, "height", 0) or 720)
        saved = self._capture_points.get(getattr(sub, "id", None))
        if saved is not None:
            session_id, x, y = saved
            if (self._session(sub) == session_id
                    and 0 <= x < width and 0 <= y < height):
                return x, y
        return width // 2, height // 2

    def _refresh_capture_ui(self) -> None:
        if "capture" in self.buttons:
            self.buttons["capture"].configure(text="释放鼠标" if self._captured else "接管鼠标")
        if self._captured:
            self.hint_var.set(f"鼠标已接管：只能在这个画面内操作，按 {self.cfg.hotkey} 释放")
        else:
            sub = self.selected()
            if sub is not None:
                extra = "（点击仍会进入子系统）" if bool(getattr(self.cfg, "released_input", False)) else ""
                self.hint_var.set(f"鼠标已释放{extra}，按 {self.cfg.hotkey} 接管")

    def toggle_compact(self) -> None:
        """切换当前子系统的「完整画面 / 缩略视图」。每个子系统各自独立。"""
        sub = self.selected()
        if sub is None:
            self.log.warn("先选一个子系统")
            return
        sub.compact = not bool(getattr(sub, "compact", False))
        self._save_cfg()
        if sub.compact and self._captured:
            self.set_captured(False)      # 缩略视图总是释放鼠标
        if self._backend is not None and self._backend_sub_id == sub.id:
            self.embed_window(sub)
        else:
            self._apply_panel(sub)
        self._update_buttons()
        self.log.info(f"{sub.name}：{'缩略视图' if sub.compact else '完整画面'}")

    def _show_session(self, sub) -> None:
        """把界面切换到某个子系统的会话（该会话不存在就清空画面）。"""
        if self._captured and self._backend_sub_id != sub.id:
            self.set_captured(False)      # 切换子系统先交还鼠标
        if self._backend is not None and self._backend_sub_id != sub.id:
            self.detach_window()          # 隐藏当前画面，连接保持不动
        live = self._sessions.get(sub.id) or self._overlay_sessions.get(sub.id)
        if live is not None and getattr(live, "hwnd", 0) and win32.is_window(live.hwnd):
            self._backend = live
            self._backend_sub_id = sub.id
            self.embed_window(sub)
        else:
            self._backend = None
            self._backend_sub_id = 0
            self.preview_label.pack(fill="both", expand=True)
        self._update_buttons()

    def _connect_native(self, sub) -> None:
        """用原生宿主把画面直接建在画面区里（真子窗口，输入走 RDP 协议）。"""
        if self._connecting:
            return
        # 这个子系统已经有活动会话：直接切过去显示
        live = self._sessions.get(sub.id)
        if live is not None and getattr(live, "hwnd", 0) and win32.is_window(live.hwnd):
            self.log.info(f"{sub.name} 的会话已在运行，切换到它")
            self._show_session(sub)
            return
        wait = self._cooldown_left()
        if wait > 0:
            self.log.warn(f"连接失败后冷却中，请 {wait:.0f} 秒后再试（别连续点）")
            return

        self._connecting = True
        self._lifecycle_busy = f"登录 {sub.name}"
        self.buttons["login"].state(["disabled"])
        self.status_var.set(f"正在连接 {sub.user} …")
        self.log.info(f"准备原生宿主：{sub.user}")

        try:
            # 关键：先把该账号残留的"断开"会话清掉，否则连接会卡在激活阶段
            cleaned = recovery.prepare_connect(
                sub.user, self.log.info,
                logoff=bool(getattr(self.cfg, "logoff_on_exit", False)))
            if cleaned:
                self.log.ok(f"已清理 {cleaned} 个残留会话")
            number = int(sub.user) if core.is_subsystem_user(sub.user) else 1
            server = (sub.host or "").strip() or f"127.0.0.{2 + (number % 200)}"
            password = core.unprotect(sub.password) if sub.password else ""

            frame = self.screen_frame
            frame.update_idletasks()
            use_gfx = bool(getattr(self.cfg, "gfx", True))
            # RDPGFX 的 AVC 表面固定 32 位：开启 GFX 时忽略色深设置，
            # 否则会协商到 16 位而画面全白（实测）。色深只对位图路径有效。
            depth = int(sub.color_depth or 32) if not use_gfx else 32
            bk = backend_native.NativeHostBackend(
                server, sub.user, password,
                int(sub.width or 1280), int(sub.height or 720), self.log,
                color_depth=depth,
                use_gfx=use_gfx,
                use_avc=bool(getattr(self.cfg, "avc", True)),
                rdp_log=bool(getattr(self.cfg, "rdp_log", False)))
            started = bk.start(parent_hwnd=frame.winfo_id(), x=0, y=0,
                               w=max(1, frame.winfo_width()), h=max(1, frame.winfo_height()))
        except Exception:  # noqa: BLE001
            import traceback

            self._connecting = False
            self._lifecycle_end()
            self.log.error("启动原生宿主异常：\n" + traceback.format_exc())
            self._update_buttons()
            return

        if not started:
            self._connecting = False
            self._lifecycle_end()
            self.log.warn("原生宿主不可用，回退到覆盖窗口模式")
            self.cfg.backend = "freerdp"
            self._save_cfg()
            self.on_connect()
            return

        def work():
            return bk.wait_window(45)

        def done(hwnd):
            self._connecting = False
            self._lifecycle_end()
            if hwnd:
                self._recovery_tried = False
                self._sessions[sub.id] = bk
                self._backend = bk
                self._backend_sub_id = sub.id
                self._embedded = (0, bk.hwnd, sub, "native")
                self.preview_label.pack_forget()
                self.status_var.set("已连接")
                self.log.ok(f"子系统 {sub.user} 已连接（原生子窗口）")
                self._captured = False
                self._update_buttons()
                # 登录后是否自动接管，由设置项「登录时自动接管鼠标」决定。
                # 默认不接管：新连接处于"释放"态，不会误把点击送进子系统，
                # 用户按热键（或点「接管鼠标」）才接管，接管时光标会移到画面中心。
                if bool(getattr(self.cfg, "capture_on_connect", False)):
                    self.set_captured(True, warp=True)
                    self.log.info("已按设置自动接管鼠标")
                else:
                    self.set_captured(False)
                    self.log.info(f"鼠标未接管：按 {self.cfg.hotkey} 或点「接管鼠标」进入")
                self._start_connect_watchdog(sub, bk)
                self._not_ready.add(sub.id)   # 就绪前禁止拆除（保护初始化窗口）
                return

            err = bk.last_error() or ""
            bk.stop()
            recovery.note_connect_result(False)
            self._connect_cooldown_until = time.time() + 6   # 断开后冷却，避免立即重连

            # 服务端会话卡住：只诊断，不再自动重试。
            # 实测每次失败都会在服务端留下一个"查询中"的幽灵会话，
            # 连续重试会让状态越来越糟（两个幽灵会话之后基本没救）。
            if recovery.is_activation_timeout(err):
                self.log.error(
                    "服务端会话卡住了（激活超时 0x0002001C）。"
                    "每次失败都会留下一个"
                    "查询中"
                    "的会话，因此不再自动重试——请重启电脑后恢复。")
                self._connect_cooldown_until = time.time() + 30
                self._update_buttons()
                return

            self._connect_cooldown_until = time.time() + 15
            if recovery.is_activation_timeout(err):
                self.log.error(
                    "连接失败：服务端会话卡住了（0x0002001C）。"
                    "实测这种情况无法在运行中恢复——请重启电脑后重试。")
            else:
                self.log.warn(f"连接失败：{err}")
            self._update_buttons()

        self._run_bg(work, done)

    def _connect_freerdp(self, sub) -> None:
        """用 FreeRDP 建立会话并贴到画面区（输入走原生，已验证可用）。"""
        if self._connecting:
            return
        wait = self._cooldown_left()
        if wait > 0:
            self.log.warn(f"连接冷却中，请 {wait:.0f} 秒后再试")
            return
        if self._backend is not None and win32.is_window(self._backend.hwnd):
            self.log.info("客户端已在运行，直接贴回画面区")
            self.embed_window(sub)
            return
        self._connecting = True
        self.buttons["login"].state(["disabled"])
        self.status_var.set(f"正在启动客户端 {sub.user} …")

        number = int(sub.user) if core.is_subsystem_user(sub.user) else 1
        server = (sub.host or "").strip() or f"127.0.0.{2 + (number % 200)}"
        password = core.unprotect(sub.password) if sub.password else ""
        exe = backend.free_rdp_exe(launcher.ROOT)

        def work():
            bk = backend.FreeRDPBackend(
                exe, server, sub.user, password,
                int(sub.width or 1280), int(sub.height or 720), self.log)
            if not bk.start():
                return None
            if not bk.wait_window(45):
                bk.stop()
                return None
            return bk

        def done(bk):
            self._connecting = False
            if bk is None:
                self.log.warn("FreeRDP 连接失败，回退到 ActiveX")
                self.cfg.backend = "activex"
                self._save_cfg()
                self.on_connect()
                return
            self._backend = bk
            self._overlay_sessions[sub.id] = bk
            self.status_var.set("已连接")
            self.log.ok(f"子系统 {sub.user} 已连接（FreeRDP）")
            self._update_buttons()
            self.after(300, lambda: self.embed_window(sub))

        self._run_bg(work, done)

    def on_start(self) -> None:
        sub = self.selected()
        if not sub:
            return
        if not sub.exe:
            messagebox.showwarning("还没配程序", "先用「添加子系统」给这个子系统选一个 exe。")
            return
        self.status_var.set(f"正在打开 {sub.exe} …")

        def work():
            if launcher.session_for(sub) is None:
                self.log.info(f"{sub.user} 未登录，先自动登录")
                launcher.connect_client(sub, self.log)
            return launcher.launch(sub, self.log)

        def done(pid):
            self.status_var.set(f"程序已打开（PID {pid}）" if pid else "打开失败，看日志")
            self.refresh_list()

        self._run_bg(work, done)

    def on_stop(self) -> None:
        sub = self.selected()
        if not sub:
            return
        sid = self._session(sub)
        if sid is None or not sub.exe:
            messagebox.showinfo("提示", "这个子系统没有在运行程序。\n要关掉整个桌面，请用「退出登录」。")
            return
        pid = self._pid(sub)
        if not pid:
            messagebox.showinfo("提示", "这个子系统里没有正在运行的程序。\n「关闭程序」只关 exe，不关桌面。")
            return
        if not messagebox.askyesno("确认", f"关闭 {sub.name} 里的程序（PID {pid}）？\n桌面会保留。"):
            return
        launcher.stop(pid)
        self.log.ok(f"已关闭 {sub.name} 的程序（PID {pid}）")
        self.refresh_list()

    def on_logoff(self) -> None:
        sub = self.selected()
        if not sub:
            return
        if self._lifecycle_busy or self._connecting:
            self.log.warn("连接/拆除进行中，请等它完成再退出登录（会话生命周期不能重叠）")
            return
        if sub.id in self._not_ready:
            self.log.warn(f"{sub.name} 登录尚未完成（会话初始化中），请等画面出来再退出——此时拆除会打坏会话")
            return
        if self._captured:
            self.set_captured(False)
        if (self._sessions.get(sub.id) is not None
                or self._overlay_sessions.get(sub.id) is not None):
            keep = not bool(getattr(self.cfg, "logoff_on_exit", False))
            if keep:
                if not messagebox.askyesno(
                    "断开连接",
                    f"断开 {sub.name} 的画面？\n\n"
                    "会话会保留在服务端（程序继续运行），下次登录直接接回，"
                    "不会新建会话。\n\n"
                    "要彻底结束会话，请在设置里打开「退出登录时注销会话」。",
                ):
                    return
            elif not messagebox.askyesno(
                "确认退出登录",
                f"退出 {sub.name} 的登录？\n会话里的程序会全部结束。",
            ):
                return
            if not self._lifecycle_begin(f"退出 {sub.name}"):
                return
            # 先拆除画面/后端（主线程）；出错则释放生命周期锁
            try:
                if self._embedded and self._backend_sub_id == sub.id:
                    self.detach_window()
                live = (self._sessions.pop(sub.id, None)
                        or self._overlay_sessions.pop(sub.id, None))
                try:
                    if live is not None:
                        live.stop()
                except Exception:  # noqa: BLE001
                    pass
                if self._backend is live:
                    self._backend = None
                    self._backend_sub_id = 0
            except Exception:
                self._lifecycle_end()
                raise
            if keep:
                # 只断开连接，会话保留（程序继续跑），下次登录接回同一会话。
                # 服务端拆除会话需要时间，给足 15 秒冷却避免撞坏。
                self._connect_cooldown_until = time.time() + 15
                self.log.info("会话保留中，建议等 15 秒再登录（服务端需要时间释放会话）")
                self.log.ok(f"{sub.name}：已断开画面，会话保留（下次登录直接接回）")
                self.refresh_list()
                self._lifecycle_end()
                return

            # 注销模式：完整门禁流程（后台）——注销→服务端完全释放→安全可用，
            # 整个流程期间 _lifecycle_busy 关闭登录门禁，走完才放行下一次登录。
            user, name = sub.user, sub.name
            self.log.info(f"{name}：启动完整注销流程（注销→服务端完全释放→安全可用）")

            def work():
                res = recovery.logoff_until_ready(
                    user, timeout=60.0, log=self.log.info)
                # 注销后加载任务即可删除：账号离线时它们被触发会挂载用户配置，
                # 把 ProfileList State 顶成非 0，导致下次登录卡死。
                try:
                    launcher.remove_tasks(user, self.log)
                except Exception:  # noqa: BLE001
                    pass
                return res

            def done(res):
                self._lifecycle_end()
                if res and res.get("ready"):
                    self._connect_cooldown_until = time.time() + 3
                    self.log.ok(f"{name}：注销流程完成，环境安全，可重新登录")
                else:
                    self._connect_cooldown_until = time.time() + 30
                    self.log.warn(f"{name}：注销流程未完成（服务端未完全释放），暂不建议登录")
                    self._start_recovery_waiter(sub)
                self.refresh_list()

            self._run_bg(work, done)
            return
        sid = self._session(sub)
        if sid is None:
            messagebox.showinfo("提示", "这个子系统还没有登录")
            return
        if not messagebox.askyesno(
            "确认退出登录",
            f"退出 {sub.name} 的登录？\n整个桌面会关闭，里面的程序全部结束。",
        ):
            return

        if not self._lifecycle_begin(f"退出 {sub.name}"):
            return

        def work():
            return launcher.logoff_session(sid)

        def done(ok):
            self._lifecycle_end()
            if ok:
                self.log.ok(f"已退出登录（会话 #{sid}）")
                launcher.close_client(sub.user)
                self.log.info("已关闭对应的远程桌面窗口")
            else:
                self.log.error(f"退出登录失败（会话 #{sid}），可能需要管理员权限")
            self.refresh_list()
            self.refresh_preview()

        self._run_bg(work, done)

    def on_open_window(self) -> None:
        sub = self.selected()
        if not sub:
            return
        pid = launcher.client_pid(sub.user)
        if not pid:
            messagebox.showinfo("提示", "找不到这个子系统的桌面窗口，先点「① 登录」。")
            return
        if win32.show(pid, sub.width, sub.height, f"子系统 {sub.user}"):
            self.log.ok(f"已打开窗口（PID {pid}）")
        else:
            self.log.error("打开窗口失败：确认右上角「管理员」是 ✓")

    def on_hide_window(self) -> None:
        sub = self.selected()
        if not sub:
            return
        # FreeRDP 后端：在「贴回画面区」和「弹出成独立窗口」之间切换
        if self._backend is not None and win32.is_window(self._backend.hwnd):
            if self._embedded:
                self.detach_window()
                self.log.info("已弹出为独立窗口（再点一次可贴回）")
            elif self.embed_window(sub):
                self.log.info("已贴回工作区")
            else:
                self.log.warn("贴回失败，看日志")
            return
        pid = launcher.client_pid(sub.user)
        if not pid:
            self.log.warn("这个子系统还没有运行中的窗口")
            return
        win32.park(pid)
        self.log.info(f"已收起窗口（PID {pid}），程序继续在后台运行")

    def on_capture(self) -> None:
        sub = self.selected()
        if not sub:
            return
        sid = self._session(sub)
        if sid is None:
            messagebox.showinfo("提示", "这个子系统还没有登录")
            return
        target = core.kvm_dir() / f"shot_{sid}.png"

        def work():
            return launcher.agent_request(
                sid, {"cmd": "capture", "path": str(target), "width": 960}
            )

        def done(reply):
            if not reply or not reply.get("ok"):
                messagebox.showerror("截图失败", f"{reply}\n\n刚登录时请等几秒再试。")
                return
            self.log.ok(f"已截图：{target}")
            self._preview(target)

        self._run_bg(work, done)

    def _preview(self, path) -> None:
        try:
            image = tk.PhotoImage(file=str(path))
        except tk.TclError as exc:
            messagebox.showerror("预览失败", str(exc))
            return
        if image.width() > 900:
            image = image.subsample(2, 2)
        win = tk.Toplevel(self)
        win.title("截图")
        label = tk.Label(win, image=image)
        label.image = image  # type: ignore[attr-defined]
        label.pack()

    def on_add(self) -> None:
        dialog = SubsystemDialog(self)
        self.wait_window(dialog)
        if dialog.result:
            # 交给 refresh_list 自己重新读盘：它会在读盘失败时保留现有列表，
            # 这里先赋值反而会把失败结果（空配置）灌进来。
            # 强制刷新：添加/删除这种用户主动动作不能被"正在扫描"吃掉。
            self.refresh_list(force=True)

    def on_remove(self) -> None:
        sub = self.selected()
        if not sub:
            return
        if not messagebox.askyesno("确认", f"从列表里删除「{sub.name}」？\n（不会删除 Windows 账号）"):
            return
        # 正在运行的会话不属于配置文件：先脱离画面并优雅停掉后端，
        # 否则窗口隐藏但进程/连接仍在后台跑到退出程序。
        live = self._sessions.get(sub.id) or self._overlay_sessions.get(sub.id)
        if live is not None:
            if self._captured and self._backend_sub_id == sub.id:
                self.set_captured(False)
            try:
                embedded = self._embedded[2] if self._embedded else None
                if embedded is not None and embedded.id == sub.id:
                    self.detach_window()
            except Exception:  # noqa: BLE001
                pass
            self._sessions.pop(sub.id, None)
            self._overlay_sessions.pop(sub.id, None)
            try:
                live.stop()
            except Exception as exc:  # noqa: BLE001
                self.log.warn(f"{sub.name}：停止会话失败（{exc}）")
            if self._backend is live:
                self._backend = None
                self._backend_sub_id = 0
            self.log.info(f"{sub.name}：已停止运行中的会话")
        self.cfg.subsystems = [s for s in self.cfg.subsystems if s.id != sub.id]
        self._save_cfg()
        self.log.info(f"已删除 {sub.name}")
        self.refresh_list(force=True)

    def on_click_tool(self) -> None:
        sub = self.selected()
        if not sub:
            messagebox.showinfo("提示", "先在列表里选一个子系统")
            return
        sid = self._session(sub)
        if sid is None:
            messagebox.showinfo("提示", "这个子系统还没有登录")
            return
        # 代理没起来时脚本命令只会拿到 None，先补一次（已在跑时是空操作）
        self._ensure_agent_async(sub)
        ClickDialog(self, sub, sid)

    def on_script_tool(self) -> None:
        sub = self.selected()
        if not sub:
            messagebox.showinfo("提示", "先在列表里选一个子系统")
            return
        sid = self._session(sub)
        if sid is None:
            messagebox.showinfo("提示", "这个子系统还没有登录")
            return
        self._ensure_agent_async(sub)
        ScriptDialog(self, sub, sid)

    def show_help(self) -> None:
        win = tk.Toplevel(self)
        win.title("RdpDeck 怎么用")
        text = tk.Text(win, wrap="word", width=72, height=26, padx=12, pady=10,
                       font=("Microsoft YaHei UI", 10))
        text.insert("1.0", HELP_TEXT)
        text.configure(state="disabled")
        text.pack(fill="both", expand=True)
        ttk.Button(win, text="知道了", command=win.destroy).pack(pady=(0, 10))

    # ---------------------------------------------------------------- 提权

    def _relaunch_admin(self) -> None:
        if self._relaunching:
            return
        self._relaunching = True
        # 关键：先优雅拆除，再启动新实例。直接 destroy() 会让进程退出时
        # 硬切断原生宿主的 RDP 连接（没有断开 PDU）——正是 wedge-analysis
        # 里"强杀客户端"那条路；而且新旧实例会并发写 config.json。
        try:
            self._teardown_for_relaunch()
        except Exception as exc:  # noqa: BLE001
            self.log.warn(f"重启前拆除会话时出错（继续提权）：{exc}")
        if getattr(sys, "frozen", False):
            exe = sys.executable
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", exe, None, os.path.dirname(exe), 1
            )
        else:
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            code = (
                "import os, sys;"
                f"os.chdir({root!r});"
                f"sys.path.insert(0, {root!r});"
                "from rdpdeck.gui import run;"
                "sys.exit(run())"
            )
            params = subprocess.list2cmdline(["-c", code])
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", sys.executable, params, root, 1
            )
        if result <= 32:
            messagebox.showerror("提权失败", f"错误码 {result}（可能取消了 UAC）")
            self._relaunching = False
            return
        self.destroy()

    def _teardown_for_relaunch(self) -> None:
        """提权重启前的轻量拆除：断开画面、优雅停掉客户端，但**不注销会话**。

        注销会丢掉正在运行的子系统；这里只需要保证 RDP 连接是"正常断开"
        而不是被进程退出斩断，新实例起来后可以直接接回原会话。
        """
        try:
            if self._embedded:
                self.detach_window()
        except Exception:  # noqa: BLE001
            pass
        for sid, bk in list(self._sessions.items()):
            try:
                bk.stop()
            except Exception as exc:  # noqa: BLE001
                self.log.warn(f"停止会话 {sid} 失败：{exc}")
        for sid, bk in list(self._overlay_sessions.items()):
            try:
                bk.stop()
            except Exception as exc:  # noqa: BLE001
                self.log.warn(f"停止覆盖窗口会话 {sid} 失败：{exc}")
        self._sessions.clear()
        self._overlay_sessions.clear()
        self._backend = None
        self._backend_sub_id = 0


class SubsystemDialog(tk.Toplevel):
    def __init__(self, master: App) -> None:
        super().__init__(master)
        self.title("添加子系统")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self.result = False
        self.master_app = master

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)

        self.name_var = tk.StringVar()
        self.user_var = tk.StringVar()
        self.watch_var = tk.StringVar(value="NRC-Win64-Shipping.exe")
        self.mem_var = tk.StringVar(value="8192")

        rows = [
            ("名称", self.name_var, None),
            ("账号（三位数字）", self.user_var, None),
            ("游戏进程名", self.watch_var, None),
            ("内存上限 MB（0=不限）", self.mem_var, None),
        ]
        for index, (label, var, extra) in enumerate(rows):
            ttk.Label(frame, text=label).grid(row=index, column=0, sticky="w", pady=4)
            entry = ttk.Entry(frame, textvariable=var, width=46)
            entry.grid(row=index, column=1, sticky="we", pady=4, padx=(8, 4))
        ttk.Label(
            frame, foreground="#666666", wraplength=430, justify="left",
            text="游戏由你手动用登录器启动；代理会监视这个进程名并自动套内存上限。"
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(
            frame, foreground="#666666", wraplength=430, justify="left",
            text="账号不存在会自动创建。登录密码由程序随机生成并用 DPAPI 加密保存，"
                 "不需要你设置或记住。"
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(2, 0))

        buttons = ttk.Frame(frame)
        buttons.grid(row=7, column=0, columnspan=3, pady=(12, 0), sticky="e")
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="right", padx=4)
        ttk.Button(buttons, text="保存", command=self._save).pack(side="right")
        center_on(master, self)

    def _save(self) -> None:
        name = self.name_var.get().strip()
        user = self.user_var.get().strip()
        watch = self.watch_var.get().strip() or "NRC-Win64-Shipping.exe"
        if not re.fullmatch(r"\d{3}", user):
            messagebox.showerror("账号不合法", "子系统账号必须是三位数字，例如 001", parent=self)
            return
        try:
            mem_limit = max(0, int(self.mem_var.get().strip() or "0"))
        except ValueError:
            mem_limit = 0

        cfg = core.Config.load()
        if core.Config.load_error:
            # 先把账号建了再发现配置写不进去，会留下"孤儿 Windows 账号"，
            # 所以这里在建账号之前就拦住。
            messagebox.showerror(
                "配置读取失败",
                f"读取配置出错：{core.Config.load_error}\n\n"
                "为避免覆盖已有子系统，本次未做任何修改。\n"
                "请检查 config.json 是否损坏（可先备份再修复）。", parent=self)
            return
        # 账号重复时 normalize() 会把新条目改成下一个空闲账号，而 Windows 账号
        # 已经按输入的账号重置过：原子系统会被改密锁死，新条目拿到错误密码。
        existing = next((s for s in cfg.subsystems if s.user.lower() == user.lower()), None)
        if existing is not None:
            messagebox.showerror(
                "账号已存在",
                f"账号 {user} 已经分配给子系统「{existing.name}」。\n"
                "请换一个三位数字账号，或直接编辑该子系统。", parent=self)
            return
        password = accounts.generate_password()
        existed = accounts.exists(user)
        try:
            if existed:
                accounts.reset_password(user, password)
            else:
                accounts.create(user, password)
        except OSError as exc:
            hint = "" if _is_admin() else "\n（需要管理员权限）"
            messagebox.showerror("账号设置失败", f"{exc}{hint}", parent=self)
            return

        sub = core.Subsystem(
            id=cfg.next_id(),
            name=name or f"子系统 {user}",
            user=user,
            watch_exe=watch,
            mem_limit_mb=mem_limit,
            password=core.protect(password),
        )
        cfg.subsystems.append(sub)
        cfg.normalize()
        cfg.save()
        action = "重置" if existed else "创建"
        self.master_app.log.ok(
            f"已添加 {sub.name}（账号 {user}），{action}账号并生成随机密码（已加密保存）")
        self.result = True
        self.destroy()


KEYS: dict[str, int] = {}
for _ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
    KEYS[_ch] = ord(_ch)
for _ch in "0123456789":
    KEYS[_ch] = ord(_ch)
for _n in range(1, 13):
    KEYS[f"F{_n}"] = 0x6F + _n
KEYS.update({
    "Space": 0x20, "Enter": 0x0D, "Esc": 0x1B, "Tab": 0x09,
    "Shift": 0x10, "Ctrl": 0x11, "Alt": 0x12, "Backspace": 0x08,
    "↑": 0x26, "↓": 0x28, "←": 0x25, "→": 0x27,
    "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
    "Insert": 0x2D, "Delete": 0x2E,
})

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000


def parse_hotkey(text: str) -> tuple[int, int]:
    parts = [p.strip() for p in str(text or "F9").replace(" ", "").split("+") if p.strip()]
    mods = 0
    vk = VK_F9
    for part in parts:
        low = part.lower()
        if low in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif low == "alt":
            mods |= MOD_ALT
        elif low == "shift":
            mods |= MOD_SHIFT
        elif low in ("win", "windows"):
            mods |= MOD_WIN
        else:
            vk = KEYS.get(part.upper(), KEYS.get(part, vk))
    return mods, vk


def key_display(vk: int) -> str:
    for name, value in KEYS.items():
        if value == vk:
            return name
    return "F9"


def center_on(parent: tk.Misc, win: tk.Toplevel) -> None:
    win.update_idletasks()
    width = win.winfo_reqwidth()
    height = win.winfo_reqheight()
    x = parent.winfo_rootx() + max(0, (parent.winfo_width() - width) // 2)
    y = parent.winfo_rooty() + max(0, (parent.winfo_height() - height) // 3)
    win.geometry(f"+{x}+{y}")


class SettingsDialog(tk.Toplevel):
    """设置面板：热键、画面编码、诊断日志、当前子系统分辨率/色深。"""

    def __init__(self, master: "App") -> None:
        super().__init__(master)
        self.title("设置")
        self.transient(master)
        self.resizable(False, False)
        self.sub = master.selected()
        frame = ttk.Frame(self, padding=14)
        frame.pack()

        # --- 热键 ---
        hot = ttk.LabelFrame(frame, text="热键", padding=8)
        hot.pack(fill="x")
        mods, vk = parse_hotkey(master.cfg.hotkey)
        self.mods = {
            "Ctrl": tk.BooleanVar(value=bool(mods & MOD_CONTROL)),
            "Alt": tk.BooleanVar(value=bool(mods & MOD_ALT)),
            "Shift": tk.BooleanVar(value=bool(mods & MOD_SHIFT)),
            "Win": tk.BooleanVar(value=bool(mods & MOD_WIN)),
        }
        row = ttk.Frame(hot)
        row.pack(fill="x")
        for name, var in self.mods.items():
            ttk.Checkbutton(row, text=name, variable=var).pack(side="left", padx=3)
        self.key_var = tk.StringVar(value=key_display(vk))
        ttk.Combobox(row, textvariable=self.key_var, values=sorted(KEYS), width=8,
                     state="readonly").pack(side="left", padx=(8, 0))
        ttk.Label(hot, foreground="#666666",
                  text="用于收回 / 交还子系统鼠标").pack(anchor="w", pady=(4, 0))

        # --- 画面编码 ---
        enc = ttk.LabelFrame(frame, text="画面编码（重新登录后生效）", padding=8)
        enc.pack(fill="x", pady=(10, 0))
        self.gfx_var = tk.BooleanVar(value=bool(getattr(master.cfg, "gfx", True)))
        self.avc_var = tk.BooleanVar(value=bool(getattr(master.cfg, "avc", True)))
        ttk.Checkbutton(enc, text="启用 RDPGFX 画面加速通道",
                        variable=self.gfx_var,
                        command=self._sync_avc).pack(anchor="w")
        ttk.Checkbutton(enc, text="启用 H.264（AVC）解码",
                        variable=self.avc_var).pack(anchor="w")
        ttk.Label(enc, foreground="#666666", wraplength=330, justify="left",
                  text="RDPGFX 让服务端按区域编码，比位图少传大量冗余数据；"
                       "实测帧率 2–5 fps → 26–29 fps。关闭后回到 1.x 的位图路径。"
                       "H.264 依赖 RDPGFX，关闭上面那项时自动失效。").pack(anchor="w", pady=(4, 0))

        # --- 诊断 ---
        diag = ttk.LabelFrame(frame, text="诊断", padding=8)
        diag.pack(fill="x", pady=(10, 0))
        self.logoff_close_var = tk.BooleanVar(
            value=bool(getattr(master.cfg, "logoff_on_close", True)))
        ttk.Checkbutton(diag, text="关闭程序时注销所有会话（推荐，关机不会提示其他用户在用）",
                        variable=self.logoff_close_var).pack(anchor="w")

        self.logoff_var = tk.BooleanVar(value=bool(getattr(master.cfg, "logoff_on_exit", False)))
        ttk.Checkbutton(diag, text="退出登录时注销会话（默认只断开，下次直接接回）",
                        variable=self.logoff_var).pack(anchor="w")
        ttk.Label(diag, foreground="#666666", wraplength=330, justify="left",
                  text="实测注销后新建会话会触发服务端 Winlogon 崩溃（事件 4005），"
                       "导致后续连接全部激活超时。保持默认即可长期稳定使用；"
                       "只有确实要结束会话时才打开。").pack(anchor="w", pady=(0, 6))

        self.log_var = tk.BooleanVar(value=bool(getattr(master.cfg, "rdp_log", False)))
        ttk.Checkbutton(diag, text="记录 FreeRDP 日志", variable=self.log_var).pack(anchor="w")

        # --- 鼠标接管 ---
        mouse = ttk.LabelFrame(frame, text="鼠标接管", padding=8)
        mouse.pack(fill="x", pady=(10, 0))
        self.capture_on_connect_var = tk.BooleanVar(
            value=bool(getattr(master.cfg, "capture_on_connect", False)))
        ttk.Checkbutton(mouse, text="登录时自动接管鼠标",
                        variable=self.capture_on_connect_var).pack(anchor="w")
        ttk.Label(mouse, foreground="#666666", wraplength=330, justify="left",
                  text="勾选：一连上就接管，光标立刻移到画面中心，可以直接操作。\n"
                       "不勾选：登录后处于释放态，需要按热键（或点「接管鼠标」）才进入；"
                       "按键接管时光标同样会移到画面中心。").pack(anchor="w", pady=(0, 6))

        self.released_input_var = tk.BooleanVar(
            value=bool(getattr(master.cfg, "released_input", False)))
        ttk.Checkbutton(mouse, text="释放状态下滑到画面上时仍可交互（点击会进入子系统）",
                        variable=self.released_input_var).pack(anchor="w")
        ttk.Label(mouse, foreground="#666666", wraplength=330, justify="left",
                  text="不勾选：释放后鼠标可以从画面上经过，但点击不会传给子系统，避免误操作。"
                       "接管（热键）时光标会被限制在画面内。缩略视图会自动释放。").pack(
            anchor="w", pady=(4, 0))
        ttk.Label(diag, foreground="#666666", wraplength=330, justify="left",
                  text="写到 C:\\ProgramData\\RdpDeck\\freerdp.log，排查用；"
                       "平时不用开，会增加磁盘写入。").pack(anchor="w", pady=(4, 0))

        # --- 当前子系统 ---
        if self.sub is not None:
            sd = ttk.LabelFrame(frame, text=f"当前子系统 · {self.sub.name}", padding=8)
            sd.pack(fill="x", pady=(10, 0))
            line = ttk.Frame(sd)
            line.pack(anchor="w")
            ttk.Label(line, text="分辨率").pack(side="left")
            self.w_var = tk.StringVar(value=str(self.sub.width or 1280))
            self.h_var = tk.StringVar(value=str(self.sub.height or 720))
            ttk.Entry(line, textvariable=self.w_var, width=6).pack(side="left", padx=4)
            ttk.Label(line, text="×").pack(side="left")
            ttk.Entry(line, textvariable=self.h_var, width=6).pack(side="left", padx=4)
            line.pack(anchor="w")
            line2 = ttk.Frame(sd)
            line2.pack(anchor="w", pady=(6, 0))
            ttk.Label(line2, text="色深").pack(side="left")
            self.depth_var = tk.StringVar(value=f"{int(self.sub.color_depth or 32)} 位")
            self.depth_box = ttk.Combobox(line2, textvariable=self.depth_var, width=8,
                                          state="readonly", values=["32 位", "16 位"])
            self.depth_box.pack(side="left", padx=(4, 0))
            self.depth_hint = ttk.Label(sd, foreground="#666666", wraplength=330,
                                        justify="left",
                                        text="16 位可减轻服务端编码压力；改完需重新登录")
            self.depth_hint.pack(anchor="w", pady=(4, 0))
            self._sync_depth()

        buttons = ttk.Frame(frame)
        buttons.pack(pady=(12, 0))
        ttk.Button(buttons, text="保存", command=self.save).pack(side="left", padx=4)
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="left", padx=4)
        center_on(master, self)
        self.grab_set()

    def _sync_avc(self) -> None:
        if not self.gfx_var.get():
            self.avc_var.set(False)
        self._sync_depth()

    def _sync_depth(self) -> None:
        """RDPGFX 的表面固定 32 位：开启 GFX 时色深不可选（否则画面会白）。"""
        if not hasattr(self, "depth_box"):
            return
        if self.gfx_var.get():
            self.depth_var.set("32 位")
            self.depth_box.configure(state="disabled")
            self.depth_hint.configure(
                text="RDPGFX / H.264 固定 32 位色深，色深选项仅在关闭画面加速（位图路径）时有效")
        else:
            self.depth_box.configure(state="readonly")
            self.depth_hint.configure(text="16 位可减轻服务端编码压力；改完需重新登录")

    def save(self) -> None:
        app = self.master
        parts = [name for name, var in self.mods.items() if var.get()]
        parts.append(self.key_var.get())
        combo = "+".join(parts)
        app.cfg.hotkey = combo
        app._apply_hotkey()

        gfx = bool(self.gfx_var.get())
        app.cfg.gfx = gfx
        app.cfg.avc = bool(self.avc_var.get()) and gfx
        app.cfg.rdp_log = bool(self.log_var.get())
        app.cfg.logoff_on_exit = bool(self.logoff_var.get())
        app.cfg.logoff_on_close = bool(self.logoff_close_var.get())
        app.cfg.released_input = bool(self.released_input_var.get())
        app.cfg.capture_on_connect = bool(self.capture_on_connect_var.get())

        # 对话框可能开了很久，期间 _auto_refresh 会整体替换 app.cfg，
        # 手里这个 self.sub 可能已经是孤儿对象：按 id 重新取一次，
        # 否则分辨率/色深的修改会静默丢失。
        target = None
        if self.sub is not None:
            target = app.cfg.find(self.sub.id) or self.sub
            try:
                w = max(640, min(3840, int(self.w_var.get())))
                h = max(480, min(2160, int(self.h_var.get())))
                target.width, target.height = w, h
            except ValueError:
                app.log.warn("分辨率必须是数字，已忽略该项")
            # GFX 开启时色深被强制 32，不要覆盖用户原先的选择（关掉 GFX 后还要用）
            if not gfx:
                target.color_depth = 16 if self.depth_var.get().startswith("16") else 32

        if not app._save_cfg():
            return
        app.log.ok(f"设置已保存（热键 {combo}"
                   + (f"，编码 {'GFX' if gfx else '位图'}"
                      + ('+H.264' if app.cfg.avc else '') + "）"))
        if self.sub is not None and self.sub.id in app._sessions:
            app.log.info("分辨率 / 色深 / 编码的改动需要重新登录才生效")
        self.destroy()


class PasswordDialog(tk.Toplevel):
    def __init__(self, master: "App", sub: core.Subsystem) -> None:
        super().__init__(master)
        self.title(f"修改密码 · {sub.name}")
        self.transient(master)
        self.resizable(False, False)
        self.sub = sub
        frame = ttk.Frame(self, padding=14)
        frame.pack()
        ttk.Label(frame, text=f"账号 {sub.user} 的新密码").pack(anchor="w")
        self.pwd_var = tk.StringVar(value="")
        ttk.Entry(frame, textvariable=self.pwd_var, width=24).pack(pady=6)
        ttk.Label(frame, foreground="#666666",
                  text="会同时修改 Windows 账号密码并保存到配置").pack()
        buttons = ttk.Frame(frame)
        buttons.pack(pady=(10, 0))
        ttk.Button(buttons, text="保存", command=self.save).pack(side="left", padx=4)
        ttk.Button(buttons, text="取消", command=self.destroy).pack(side="left", padx=4)
        center_on(master, self)
        self.grab_set()

    def save(self) -> None:
        password = self.pwd_var.get().strip()
        if not password:
            messagebox.showerror("密码为空", "请输入新密码", parent=self)
            return
        # 顺序很重要：先确认配置可读、把新密码加密落盘，再改 Windows 密码。
        # 反过来做的话，一旦写配置失败（磁盘/DPAPI），账号密码已经变了、
        # 管理器却还存着旧密码，这个子系统就再也登不进去了。
        cfg = core.Config.load()
        if core.Config.load_error:
            messagebox.showerror(
                "修改失败",
                f"读取配置出错：{core.Config.load_error}\n为避免覆盖已有子系统，未做任何修改。",
                parent=self)
            return
        target = cfg.find(self.sub.id)
        previous = target.password if target is not None else ""
        if target is not None:
            target.password = core.protect(password)
            try:
                cfg.save()
            except OSError as exc:
                messagebox.showerror("修改失败", f"保存配置失败：{exc}", parent=self)
                return
        try:
            if accounts.exists(self.sub.user):
                accounts.reset_password(self.sub.user, password)
            else:
                accounts.create(self.sub.user, password)
        except OSError as exc:
            if target is not None:
                target.password = previous      # 回滚，避免两边不一致
                try:
                    cfg.save()
                except OSError:
                    pass
            messagebox.showerror("修改失败", str(exc), parent=self)
            return
        self.master.log.ok(f"{self.sub.name} 的密码已更新")
        self.destroy()


class ScriptDialog(tk.Toplevel):
    """步骤序列编辑器：点击 / 按键 / 延时，循环或一次性播放。"""

    def __init__(self, master: App, sub: core.Subsystem, sid: int) -> None:
        super().__init__(master)
        self.title(f"点击脚本 · {sub.name}")
        self.transient(master)
        self.sid = sid
        self.steps: list[dict] = []

        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)

        top = ttk.Frame(frame)
        top.pack(fill="x")
        x0, y0 = master._default_click_point(sub)
        self.x_var = tk.StringVar(value=str(x0))
        self.y_var = tk.StringVar(value=str(y0))
        self.button_var = tk.StringVar(value="左键")
        # 默认不抖动：抖动是"点击位置随机偏移上限"，默认 30px 会让点击落在目标
        # 之外（游戏里的小按钮尤其明显），看起来就是"点了没反应"。
        self.jitter_var = tk.StringVar(value="0")
        self.delay_var = tk.StringVar(value="5")
        self.once_var = tk.BooleanVar(value=False)
        self._poll_id = None
        self._logged_failure = False
        self._alive = True
        self._starting = False
        self._polling = False
        self._gen = 0
        ttk.Label(top, text="X").pack(side="left")
        ttk.Entry(top, textvariable=self.x_var, width=6).pack(side="left", padx=(4, 10))
        ttk.Label(top, text="Y").pack(side="left")
        ttk.Entry(top, textvariable=self.y_var, width=6).pack(side="left", padx=(4, 10))
        ttk.Combobox(top, textvariable=self.button_var, values=["左键", "右键", "中键"],
                     width=5, state="readonly").pack(side="left", padx=(0, 10))
        ttk.Label(top, text="抖动(px)").pack(side="left")
        ttk.Entry(top, textvariable=self.jitter_var, width=5).pack(side="left", padx=(4, 10))
        ttk.Label(top, text="随机延时±ms").pack(side="left")
        ttk.Entry(top, textvariable=self.delay_var, width=5).pack(side="left", padx=(4, 0))

        self.tree = ttk.Treeview(frame, columns=("no", "step"), show="headings", height=10)
        self.tree.heading("no", text="#")
        self.tree.heading("step", text="步骤")
        self.tree.column("no", width=44, anchor="center")
        self.tree.column("step", width=460)
        self.tree.pack(fill="both", expand=True, pady=(10, 8))

        tools = ttk.Frame(frame)
        tools.pack(fill="x")
        ttk.Button(tools, text="添加点击", command=self.add_click).pack(side="left", padx=2)
        self.key_var = tk.StringVar(value="F")
        ttk.Combobox(tools, textvariable=self.key_var, values=sorted(KEYS), width=6,
                     state="readonly").pack(side="left", padx=(8, 2))
        self.key_action = tk.StringVar(value="按下")
        ttk.Combobox(tools, textvariable=self.key_action, values=["按下", "抬起"], width=5,
                     state="readonly").pack(side="left", padx=2)
        ttk.Button(tools, text="添加按键", command=self.add_key).pack(side="left", padx=2)
        self.delay_ms = tk.StringVar(value="500")
        ttk.Entry(tools, textvariable=self.delay_ms, width=6).pack(side="left", padx=(10, 2))
        ttk.Button(tools, text="添加延时", command=self.add_delay).pack(side="left", padx=2)

        tools2 = ttk.Frame(frame)
        tools2.pack(fill="x", pady=(6, 0))
        ttk.Button(tools2, text="上移", command=lambda: self.move(-1)).pack(side="left", padx=2)
        ttk.Button(tools2, text="下移", command=lambda: self.move(1)).pack(side="left", padx=2)
        ttk.Button(tools2, text="删除", command=self.delete).pack(side="left", padx=2)
        ttk.Button(tools2, text="清空", command=self.clear).pack(side="left", padx=2)
        ttk.Button(tools2, text="保存", command=self.save).pack(side="right", padx=2)
        ttk.Button(tools2, text="读取", command=self.load).pack(side="right", padx=2)

        bottom = ttk.Frame(frame)
        bottom.pack(fill="x", pady=(10, 0))
        ttk.Button(bottom, text="开始", command=self.start).pack(side="left", padx=2)
        ttk.Button(bottom, text="停止", command=self.stop).pack(side="left", padx=2)
        ttk.Checkbutton(bottom, text="只跑一遍", variable=self.once_var).pack(
            side="left", padx=(8, 2))
        ttk.Button(bottom, text="关闭", command=self.close).pack(side="right", padx=2)
        self.status = ttk.Label(bottom, text="", foreground="#1a6b1a")
        self.status.pack(side="left", padx=10)

        self.protocol("WM_DELETE_WINDOW", self.close)
        center_on(master, self)

    def _refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for index, step in enumerate(self.steps, 1):
            self.tree.insert("", "end", values=(index, self._describe(step)))

    def _describe(self, step: dict) -> str:
        kind = step.get("t")
        if kind == "click":
            name = {"left": "左键", "right": "右键", "middle": "中键"}.get(
                step.get("button"), "左键")
            return f"点击 ({step.get('x')}, {step.get('y')}) {name} · 等待 {step.get('wait', 0)} ms"
        if kind == "key":
            action = "按下" if step.get("down") else "抬起"
            return f"按键 {self._key_name(step.get('vk'))} {action} · 等待 {step.get('wait', 0)} ms"
        return f"延时 {step.get('ms')} ms"

    @staticmethod
    def _key_name(vk) -> str:
        for name, value in KEYS.items():
            if value == vk:
                return name
        return f"VK({vk})"

    def _xy(self):
        try:
            return int(self.x_var.get()), int(self.y_var.get())
        except ValueError:
            messagebox.showerror("参数错误", "X / Y 必须是整数", parent=self)
            return None

    def add_click(self) -> None:
        xy = self._xy()
        if not xy:
            return
        button = {"左键": "left", "右键": "right", "中键": "middle"}.get(
            self.button_var.get(), "left")
        self.steps.append({"t": "click", "x": xy[0], "y": xy[1], "button": button, "wait": 150})
        self._refresh()

    def add_key(self) -> None:
        vk = KEYS.get(self.key_var.get())
        if vk is None:
            return
        down = self.key_action.get() == "按下"
        self.steps.append({"t": "key", "vk": vk, "down": down, "wait": 80})
        self._refresh()

    def add_delay(self) -> None:
        try:
            ms = max(0, int(self.delay_ms.get()))
        except ValueError:
            messagebox.showerror("参数错误", "延时必须是整数", parent=self)
            return
        self.steps.append({"t": "delay", "ms": ms})
        self._refresh()

    def _selected(self):
        selection = self.tree.selection()
        if not selection:
            return None
        return self.tree.index(selection[0])

    def move(self, delta: int) -> None:
        index = self._selected()
        if index is None:
            return
        target = index + delta
        if 0 <= target < len(self.steps):
            self.steps[index], self.steps[target] = self.steps[target], self.steps[index]
            self._refresh()
            children = self.tree.get_children()
            if target < len(children):
                self.tree.selection_set(children[target])

    def delete(self) -> None:
        index = self._selected()
        if index is None:
            return
        del self.steps[index]
        self._refresh()

    def clear(self) -> None:
        self.steps.clear()
        self._refresh()

    def start(self) -> None:
        if not self._alive or self._starting:
            return
        if not self.steps:
            messagebox.showinfo("提示", "先添加步骤", parent=self)
            return
        try:
            jitter = max(0, int(self.jitter_var.get()))
            delay = max(0, int(self.delay_var.get()))
        except ValueError:
            messagebox.showerror("参数错误", "抖动/随机延时必须是整数", parent=self)
            return
        once = bool(self.once_var.get())
        payload = {
            "cmd": "play", "steps": list(self.steps), "jitter": jitter,
            "delay_min": 0, "delay_max": delay, "once": once,
        }
        self._starting = True
        self._gen += 1
        gen = self._gen
        self.status.config(text="正在启动…")

        def work():
            return launcher.agent_request(self.sid, payload, timeout=10)

        def done(reply):
            self._starting = False
            if not self._alive:
                return
            try:
                if not self.winfo_exists():
                    return
            except Exception:  # noqa: BLE001
                return
            if gen != self._gen:
                if reply and reply.get("ok"):
                    self.master._run_bg(
                        lambda: launcher.agent_request(
                            self.sid, {"cmd": "stop_play"}, timeout=3))
                return
            if not reply:
                self.status.config(text="启动失败")
                messagebox.showerror(
                    "启动失败",
                    "会话内代理没有响应。\n\n"
                    "刚登录时它需要几秒才起来；若一直如此，请重新登录该子系统后再试。\n"
                    "（日志里会出现「会话内代理没有启动」的提示）", parent=self)
                return
            if not reply.get("ok"):
                self.status.config(text="启动失败")
                messagebox.showerror("启动失败", str(reply), parent=self)
                return
            mouse = "Interception" if reply.get("mouse") else "SendInput"
            keyboard = "Interception" if reply.get("keyboard") else "SendInput"
            mode = "一次性" if once else "循环"
            self.status.config(text=f"运行中（{mode} · 鼠标 {mouse} / 键盘 {keyboard}）")
            self.master.log.ok(
                f"脚本开始（{mode}）：{len(self.steps)} 步，鼠标 {mouse}，键盘 {keyboard}")
            if mouse == "SendInput":
                self.master.log.warn(
                    "Interception 不可用，点击会退回 SendInput：普通窗口有效，"
                    "使用原始输入的游戏可能忽略。请确认 C:\\Users\\Public\\RdpDeck\\interception.dll "
                    "存在且 Interception 驱动已安装。")
            self._poll_tick()

        self.master._run_bg(work, done)

    def stop(self) -> None:
        if self._poll_id:
            try:
                self.after_cancel(self._poll_id)
            except (RuntimeError, tk.TclError):
                pass
            self._poll_id = None
        self._gen += 1
        self.status.config(text="正在停止…")

        def work():
            return launcher.agent_request(self.sid, {"cmd": "stop_play"}, timeout=5)

        def done(reply):
            if not self._alive:
                return
            if reply and reply.get("ok"):
                self.status.config(text="已停止")
                self.master.log.info("脚本已停止")
            else:
                self.status.config(text="停止请求失败")

        self.master._run_bg(work, done)

    # -- 运行状态回读 -------------------------------------------------

    def _poll_tick(self) -> None:
        """每秒后台问一次代理：到底点出去几次、走的哪条通道。

        结果经主线程队列回传（不要在工作线程里调 self.after：主循环没在跑
        或控件已销毁时它会抛错，整条轮询链就永久停了）。
        """
        if not self._alive or self._polling:
            return
        self._polling = True
        self.master._run_bg(
            lambda: launcher.agent_request(self.sid, {"cmd": "play_status"}, timeout=2),
            self._show_status)

    def _show_status(self, reply) -> None:
        self._polling = False
        if not self._alive:
            return
        try:
            if not self.winfo_exists():
                return
        except Exception:  # noqa: BLE001
            return
        if reply and reply.get("ok"):
            # 用 play 线程实际选中的通道，而不是实时探测的结果
            channel = str(reply.get("channel") or
                          ("Interception" if reply.get("mouse") else "SendInput"))
            clicked = int(reply.get("clicked") or 0)
            total = int(reply.get("clicks") or 0)
            fallback = int(reply.get("sendinput_ok") or 0)
            failed = int(reply.get("failed") or 0)
            text = f"运行中 · {channel} · 已点 {clicked}/{total}"
            if fallback:
                text += f"（退回 SendInput {fallback}）"
            if failed:
                text += f" · 失败 {failed}"
            error = str(reply.get("error") or "")
            if error:
                text += f" · {error}"
            colour = "#1a6b1a" if not failed and not error else "#b06a00"
            self.status.config(text=text, foreground=colour)
            if failed and not self._logged_failure:
                self._logged_failure = True
                self.master.log.warn(f"脚本点击失败：{error or '未知原因'}")
            if not reply.get("running"):
                # 一次性脚本已跑完：停下来显示最终计数
                self.status.config(text=text.replace("运行中", "已结束"), foreground=colour)
                return
        try:
            self._poll_id = self.after(1000, self._poll_tick)
        except (RuntimeError, tk.TclError):
            self._poll_id = None

    def save(self) -> None:
        directory = core.data_dir() / "scripts"
        directory.mkdir(parents=True, exist_ok=True)
        path = filedialog.asksaveasfilename(
            parent=self, initialdir=str(directory), defaultextension=".json",
            filetypes=[("JSON", "*.json")])
        if not path:
            return
        payload = {"steps": self.steps, "jitter": self.jitter_var.get(),
                   "delay": self.delay_var.get(), "once": bool(self.once_var.get())}
        Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.master.log.ok(f"脚本已保存：{path}")

    def load(self) -> None:
        directory = core.data_dir() / "scripts"
        directory.mkdir(parents=True, exist_ok=True)
        path = filedialog.askopenfilename(
            parent=self, initialdir=str(directory), filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            messagebox.showerror("读取失败", str(exc), parent=self)
            return
        self.steps = payload.get("steps", [])
        self.jitter_var.set(str(payload.get("jitter", 0)))
        self.delay_var.set(str(payload.get("delay", 5)))
        self.once_var.set(bool(payload.get("once", False)))
        self._refresh()
        self.master.log.ok(f"脚本已读取：{path}")

    def close(self) -> None:
        self._alive = False
        self._gen += 1
        if self._poll_id:
            try:
                self.after_cancel(self._poll_id)
            except (RuntimeError, tk.TclError):
                pass
            self._poll_id = None

        def work():
            try:
                launcher.agent_request(self.sid, {"cmd": "stop_play"}, timeout=3)
            except Exception:  # noqa: BLE001
                pass

        self.master._run_bg(work)
        self.destroy()


class ClickDialog(tk.Toplevel):
    def __init__(self, master: App, sub: core.Subsystem, sid: int) -> None:
        super().__init__(master)
        self.title(f"模拟点击 · {sub.name}")
        self.resizable(False, False)
        self.transient(master)
        self.sid = sid
        self._alive = True
        self._cleaned = False

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)

        x0, y0 = master._default_click_point(sub)
        self.x_var = tk.StringVar(value=str(x0))
        self.y_var = tk.StringVar(value=str(y0))
        self.interval_var = tk.StringVar(value="500")
        self.button_var = tk.StringVar(value="左键")
        self.jitter_var = tk.StringVar(value="30")
        self.delay_var = tk.StringVar(value="5")

        ttk.Label(frame, text="X").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=self.x_var, width=10).grid(row=0, column=1, padx=(6, 12))
        ttk.Label(frame, text="Y").grid(row=0, column=2, sticky="w")
        ttk.Entry(frame, textvariable=self.y_var, width=10).grid(row=0, column=3, padx=(6, 12))
        ttk.Label(frame, text="按键").grid(row=0, column=4, sticky="w")
        ttk.Combobox(frame, textvariable=self.button_var, values=["左键", "右键", "中键"],
                     width=6, state="readonly").grid(row=0, column=5, padx=(6, 0))

        ttk.Label(frame, text="连点间隔 ms").grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=self.interval_var, width=10).grid(
            row=1, column=1, sticky="w", padx=(6, 12))

        ttk.Label(frame, text="抖动半径 px").grid(row=2, column=0, columnspan=2, sticky="w", pady=4)
        ttk.Entry(frame, textvariable=self.jitter_var, width=10).grid(
            row=2, column=1, sticky="w", padx=(6, 12))
        ttk.Label(frame, text="随机延时 ±ms").grid(row=2, column=2, columnspan=2, sticky="w")
        ttk.Entry(frame, textvariable=self.delay_var, width=10).grid(
            row=2, column=3, sticky="w", padx=(6, 12))

        ttk.Label(frame, foreground="#666666",
                  text="坐标是子系统桌面的坐标；抖动会围绕该点随机偏移；连点一直重复到「停止」。").grid(
            row=3, column=0, columnspan=6, sticky="w", pady=(8, 4))

        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, columnspan=6, sticky="e", pady=(8, 0))
        ttk.Button(buttons, text="点一下", command=self.on_once).pack(side="left", padx=4)
        ttk.Button(buttons, text="开始连点", command=self.on_start).pack(side="left", padx=4)
        ttk.Button(buttons, text="停止", command=self.on_stop).pack(side="left", padx=4)
        ttk.Button(buttons, text="关闭", command=self._close).pack(side="left", padx=4)

        self.protocol("WM_DELETE_WINDOW", self._close)
        center_on(master, self)

    def _values(self):
        try:
            x = int(self.x_var.get())
            y = int(self.y_var.get())
            interval = max(50, int(self.interval_var.get()))
            jitter = max(0, int(self.jitter_var.get()))
            delay = max(0, int(self.delay_var.get()))
        except ValueError:
            messagebox.showerror("参数不合法", "X / Y / 间隔 / 抖动 / 延时必须是整数", parent=self)
            return None
        button = {"左键": "left", "右键": "right", "中键": "middle"}.get(
            self.button_var.get(), "left")
        return x, y, button, interval, jitter, delay

    def _send(self, payload, on_ok=None) -> None:
        """后台发命令，结果回主线程处理；不阻塞界面。"""
        cmd = str(payload.get("cmd", ""))

        def work():
            return launcher.agent_request(self.sid, payload)

        def done(reply):
            if self._cleaned:
                # 对话框已关闭；关闭时 click_loop 可能还没有到达代理，
                # 等它返回后补发一次停止，避免连点停不下来。
                if cmd == "click_loop" and reply and reply.get("ok"):
                    self.master._run_bg(
                        lambda: launcher.agent_request(
                            self.sid, {"cmd": "click_stop"}, timeout=3))
                return
            if not self._alive:
                return
            try:
                if not self.winfo_exists():
                    return
            except Exception:  # noqa: BLE001
                return
            if not reply:
                messagebox.showerror(
                    "点击失败",
                    "会话内代理没有响应（多半是代理未运行）。\n"
                    "请重新登录该子系统后再试。", parent=self)
                return
            if not reply.get("ok"):
                messagebox.showerror("点击失败", str(reply), parent=self)
                return
            if on_ok is not None:
                on_ok(reply)

        self.master._run_bg(work, done)

    def on_once(self) -> None:
        values = self._values()
        if not values:
            return
        x, y, button, _interval, _jitter, _delay = values

        def done(reply):
            backend = reply.get("backend", "")
            suffix = f" [{backend}]" if backend else ""
            self.master.log.ok(f"已点击 ({x}, {y}){suffix}")

        self._send({"cmd": "click", "x": x, "y": y, "button": button}, done)

    def on_start(self) -> None:
        values = self._values()
        if not values:
            return
        x, y, button, interval, jitter, delay = values
        def done(_reply):
            self.master.log.ok(
                f"连点开始：({x}, {y})，每 {interval} ms，抖动 {jitter} px，随机延时 0~{delay} ms")

        self._send({"cmd": "click_loop", "x": x, "y": y, "button": button,
                    "interval_ms": interval, "jitter": jitter,
                    "delay_min": 0, "delay_max": delay}, done)

    def on_stop(self) -> None:
        self._send({"cmd": "click_stop"},
                   lambda _reply: self.master.log.info("连点已停止"))

    def _close(self) -> None:
        self._alive = False
        self._cleaned = True

        def work():
            try:
                launcher.agent_request(self.sid, {"cmd": "click_stop"}, timeout=3)
            except Exception:  # noqa: BLE001
                pass

        self.master._run_bg(work)
        self.destroy()


def run() -> int:
    # 从测试版目录升级上来时先把配置搬过来，否则看起来像"子系统全没了"
    migrated = core.migrate_legacy_data()
    try:
        crash = open(core.data_dir() / "gui-crash.log", "a", buffering=1, encoding="utf-8")
        faulthandler.enable(crash)
    except OSError:
        pass
    app = App()
    if migrated:
        app.log.ok(migrated)
    server = None
    try:
        from . import api as script_api
        server = script_api.ScriptApiServer(app.log)
        server.start()
    except Exception as exc:  # noqa: BLE001
        app.log.warn(f"脚本接口启动失败：{exc}")
    try:
        app.mainloop()
    finally:
        if server is not None:
            try:
                server.stop()
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    sys.exit(run())
