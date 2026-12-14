"""会话内常驻代理。

管理器在会话 1，代理在目标会话里以该账号身份运行；两者通过 127.0.0.1
上的随机端口 + 随机令牌通信。代理负责：启动程序、结束进程、抓一帧桌面。
"""

from __future__ import annotations

import getpass
import json
import math
import os
import random
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__, core, win32

NO_WINDOW = 0x08000000


class Agent:
    def __init__(self) -> None:
        self.session = win32.current_session()
        self.token = secrets.token_hex(16)
        self.started = time.time()
        self.running = True
        self.jobs: list = []
        self.loop_stop = threading.Event()
        self.loop_thread = None
        self.interception = None
        self._mouse_retry_at = 0.0
        self.keyboard = None
        self._kb_retry_at = 0.0
        self.play_stats: dict = {"clicks": 0, "clicked": 0, "sendinput_ok": 0,
                                 "failed": 0, "error": "", "channel": ""}
        self.play_stop = threading.Event()
        self.play_thread = None
        self.watch_name = ""
        self.watch_limit = 0
        self.watch_job = None
        self.watch_stop = threading.Event()
        self.watch_thread = None
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.server.settimeout(1.0)
        self.port = self.server.getsockname()[1]
        self.info_path = core.runtime_dir() / f"agent_{self.session}.json"

    # -- 注册 ---------------------------------------------------------

    def register(self) -> None:
        payload = {
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "session": self.session,
            "user": getpass.getuser(),
            "started": self.started,
            # 便于排查"代理是不是旧版本/旧打包 exe"：源码运行与打包运行要能区分
            "version": __version__,
            "frozen": bool(getattr(sys, "frozen", False)),
        }
        tmp = self.info_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.info_path)

    def heartbeat(self) -> None:
        try:
            os.utime(self.info_path, None)
        except OSError:
            pass

    # -- 命令 ---------------------------------------------------------

    def _mouse(self):
        """优先用 Interception 打本会话的 RDP 虚拟鼠标；不可用返回 None。

        失败结果只缓存 10 秒：驱动被重装或会话重连后能自动恢复，不必重启代理。
        """
        if self.interception is None or (
                self.interception is False and time.time() - self._mouse_retry_at > 10):
            self._mouse_retry_at = time.time()
            try:
                mouse = win32.InterceptionMouse()
                if mouse.available:
                    self.interception = mouse
                else:
                    mouse.close()
                    self.interception = False
            except Exception:  # noqa: BLE001
                self.interception = False
        return self.interception or None

    def _keyboard(self):
        """优先用 Interception 打本会话的 RDP 虚拟键盘；不可用返回 None。

        与 _mouse() 同构：失败只缓存 10 秒（驱动重装后能自愈），
        并且不可用时把已创建的驱动上下文关掉，避免反复创建泄漏。
        """
        if self.keyboard is None or (
                self.keyboard is False and time.time() - self._kb_retry_at > 10):
            self._kb_retry_at = time.time()
            try:
                kb = win32.InterceptionKeyboard()
                if kb.available:
                    self.keyboard = kb
                else:
                    kb.close()
                    self.keyboard = False
            except Exception:  # noqa: BLE001
                self.keyboard = False
        return self.keyboard or None

    def _start_watch(self, exe_name: str, limit_mb: int) -> None:
        """登录后自动给会话里的游戏进程套内存上限，不管它怎么启动。"""
        if not exe_name:
            return
        if (self.watch_thread and self.watch_thread.is_alive()
                and self.watch_name == exe_name and self.watch_limit == limit_mb):
            return
        self.watch_stop.set()
        self.watch_name = exe_name
        self.watch_limit = limit_mb
        # 新事件必须让**这个线程**通过闭包持有：如果循环里读 self.watch_stop，
        # 替换后旧线程会拿到新的、未置位的事件，于是永远不会退出，
        # 每次重下 watch 就多叠一个监视线程。
        stop = threading.Event()
        self.watch_stop = stop
        job = None
        if limit_mb > 0:
            job = win32.create_memory_job(limit_mb)
            if job:
                self.jobs.append(job)
        self.watch_job = job

        def run():
            while self.running and not stop.is_set():
                try:
                    for pid in win32.find_by_name(exe_name):
                        if win32.session_of_pid(pid) == self.session:
                            if job is not None and not win32.process_in_job(job, pid):
                                win32.assign_process_to_job(job, pid)
                except Exception:  # noqa: BLE001
                    pass
                stop.wait(2.0)

        self.watch_thread = threading.Thread(target=run, daemon=True)
        self.watch_thread.start()

    def _start_play(self, steps: list, jitter: int, delay_min: int, delay_max: int,
                    once: bool = False) -> None:
        self._stop_play()
        self.play_stats = {"clicks": 0, "clicked": 0, "sendinput_ok": 0,
                           "failed": 0, "error": "", "channel": ""}
        # 同上：事件由线程闭包持有，否则重下 play 会叠出多个点击线程
        # （游戏里表现为双倍/多倍点击）。
        stop = threading.Event()
        self.play_stop = stop
        mouse = self._mouse()
        keyboard = self._keyboard()
        # 记录 play 线程**实际**使用的通道：界面按它显示，而不是每次实时探测
        self.play_stats["channel"] = "interception" if mouse is not None else "sendinput"
        rng = random.Random()

        def run():
            round_left = rng.randint(4, 8)
            while self.running and not stop.is_set():
                for step in steps:
                    if stop.is_set() or not self.running:
                        break
                    kind = step.get("t")
                    if kind == "click":
                        bx = int(step.get("x", 0))
                        by = int(step.get("y", 0))
                        if jitter > 0:
                            if round_left <= 0:
                                px, py = bx, by
                                round_left = rng.randint(4, 8)
                            else:
                                radius = jitter * math.sqrt(rng.random())
                                angle = rng.uniform(0.0, 2.0 * math.pi)
                                px = int(bx + radius * math.cos(angle))
                                py = int(by + radius * math.sin(angle))
                            round_left -= 1
                        else:
                            px, py = bx, by
                        button = str(step.get("button", "left"))
                        # 逐次记录结果：以前失败是静默的，界面只说"运行中"，
                        # 实际一次都没点出去。现在由 play_status 回传计数。
                        self.play_stats["clicks"] += 1
                        if mouse is not None and mouse.click(px, py, button):
                            self.play_stats["clicked"] += 1
                        elif win32.click_at(px, py, button):
                            # 退回 SendInput：普通窗口有效，用原始输入的游戏通常忽略
                            self.play_stats["sendinput_ok"] += 1
                            if not self.play_stats["error"]:
                                self.play_stats["error"] = (
                                    getattr(mouse, "last_error", "") or "interception click failed")
                        else:
                            self.play_stats["failed"] += 1
                            if not self.play_stats["error"]:
                                self.play_stats["error"] = (
                                    getattr(mouse, "last_error", "") or "click_at failed")
                    elif kind == "key":
                        vk = int(step.get("vk", 0))
                        down = bool(step.get("down"))
                        if keyboard is None or not keyboard.key(vk, down):
                            win32.send_key(vk, down)
                    elif kind == "delay":
                        stop.wait(max(0, int(step.get("ms", 100))) / 1000.0)
                        continue

                    wait = int(step.get("wait", 0))
                    extra = rng.randint(delay_min, delay_max) if delay_max >= delay_min else 0
                    if wait + extra > 0:
                        stop.wait((wait + extra) / 1000.0)
                if once:
                    break

        self.play_thread = threading.Thread(target=run, daemon=True)
        self.play_thread.start()

    def _stop_play(self) -> None:
        self.play_stop.set()

    def _start_loop(self, x: int, y: int, button: str, interval_ms: int,
                    jitter: int = 0, delay_min: int = 0, delay_max: int = 0) -> None:
        self._stop_loop()
        stop = threading.Event()      # 闭包持有，理由同 _start_play
        self.loop_stop = stop
        rng = random.Random()
        mouse = self._mouse()

        def do_click(px: int, py: int) -> None:
            if mouse is not None and mouse.click(px, py, button):
                return
            win32.click_at(px, py, button)

        def run():
            round_left = rng.randint(4, 8)
            while self.running and not stop.is_set():
                if jitter > 0:
                    if round_left <= 0:
                        px, py = x, y
                        round_left = rng.randint(4, 8)
                    else:
                        radius = jitter * math.sqrt(rng.random())
                        angle = rng.uniform(0.0, 2.0 * math.pi)
                        px = int(x + radius * math.cos(angle))
                        py = int(y + radius * math.sin(angle))
                    round_left -= 1
                else:
                    px, py = x, y

                do_click(px, py)
                extra = rng.randint(delay_min, delay_max) if delay_max >= delay_min else 0
                stop.wait(max(0.05, (interval_ms + extra) / 1000.0))

        self.loop_thread = threading.Thread(target=run, daemon=True)
        self.loop_thread.start()

    def _stop_loop(self) -> None:
        self.loop_stop.set()

    def _watch_job(self, job, name: str) -> None:
        """游戏经常自我重启，把之后出现的同名进程也拉进同一个 Job。"""
        deadline = time.time() + 300
        while self.running and time.time() < deadline:
            try:
                for pid in win32.find_by_name(name):
                    if win32.session_of_pid(pid) == self.session:
                        if not win32.process_in_job(job, pid):
                            win32.assign_process_to_job(job, pid)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1)

    def handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5)
            raw = b""
            while not raw.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    return
                raw += chunk
                if len(raw) > 1_000_000:
                    return
            request = json.loads(raw.decode("utf-8"))
            if request.get("token") != self.token:
                conn.sendall(b'{"ok":false,"error":"bad token"}\n')
                return
            conn.sendall((json.dumps(self.dispatch(request), ensure_ascii=False) + "\n").encode("utf-8"))
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def dispatch(self, request: dict) -> dict:
        cmd = request.get("cmd")
        if cmd == "ping":
            return {"ok": True, "session": self.session, "user": getpass.getuser()}
        if cmd == "launch":
            exe = str(request.get("exe", ""))
            args = str(request.get("args", ""))
            limit = int(request.get("mem_limit_mb") or 0)
            if not Path(exe).exists():
                return {"ok": False, "error": f"找不到程序：{exe}"}
            proc = subprocess.Popen(
                [exe, *args.split()] if args else [exe],
                cwd=str(Path(exe).parent), creationflags=NO_WINDOW,
            )
            applied = 0
            if limit > 0:
                job = win32.create_memory_job(limit)
                if job:
                    self.jobs.append(job)  # 句柄必须一直持有，否则限制失效
                    win32.assign_process_to_job(job, proc.pid)
                    threading.Thread(
                        target=self._watch_job, args=(job, Path(exe).name), daemon=True
                    ).start()
                    applied = limit
            return {"ok": True, "pid": proc.pid, "mem_limit_mb": applied}
        if cmd == "stop":
            pid = int(request.get("pid", 0))
            if pid:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                               capture_output=True, creationflags=NO_WINDOW)
            return {"ok": True}
        if cmd == "capture":
            path = str(request.get("path", ""))
            width = int(request.get("width", 960))
            try:
                w, h = win32.capture_png(path, width)
                return {"ok": True, "width": w, "height": h}
            except OSError as exc:
                return {"ok": False, "error": str(exc)}
        if cmd == "cursor":
            x, y = win32.InterceptionMouse.cursor()
            return {"ok": True, "x": x, "y": y}
        if cmd == "foreground":
            return {"ok": True, **win32.foreground_window()}
        if cmd == "move":
            return {"ok": win32.move_to(int(request.get("x", 0)), int(request.get("y", 0)))}
        if cmd == "click":
            x = int(request.get("x", 0))
            y = int(request.get("y", 0))
            button = str(request.get("button", "left"))
            mouse = self._mouse()
            if mouse is not None and mouse.click(x, y, button):
                return {"ok": True, "backend": "interception", "cursor": list(mouse.cursor())}
            return {"ok": win32.click_at(x, y, button), "backend": "sendinput"}
        if cmd == "key":
            vk = int(request.get("vk", 0))
            if not 0 < vk < 256:
                return {"ok": False, "error": f"无效 vk：{vk}"}
            keyboard = self._keyboard()
            backend = "interception" if keyboard is not None else "sendinput"

            def emit(down: bool) -> bool:
                if keyboard is not None:
                    return keyboard.key(vk, down)
                return win32.send_key(vk, down)

            if "down" in request:
                down = bool(request.get("down"))
                return {"ok": emit(down), "backend": backend, "vk": vk, "down": down}
            # 未指定 down：完整按一次（按下 + 抬起），同一后端完成
            ok = emit(True)
            time.sleep(0.05)
            ok = emit(False) and ok
            return {"ok": ok, "backend": backend, "vk": vk, "tap": True}
        if cmd == "click_loop":
            self._start_loop(
                int(request.get("x", 0)), int(request.get("y", 0)),
                str(request.get("button", "left")),
                int(request.get("interval_ms", 500)),
                int(request.get("jitter", 0)),
                int(request.get("delay_min", 0)),
                int(request.get("delay_max", 0)),
            )
            return {"ok": True}
        if cmd == "watch":
            self._start_watch(
                str(request.get("exe", "")).strip(),
                int(request.get("mem_limit_mb") or 0),
            )
            return {"ok": True, "watching": self.watch_name, "limit": self.watch_limit}
        if cmd == "watch_status":
            return {"ok": True, "watching": self.watch_name, "limit": self.watch_limit,
                    "job": bool(self.watch_job)}
        if cmd == "stop_play":
            self._stop_play()
            return {"ok": True}
        if cmd == "play_status":
            # 不要再在这里探测 _mouse()/_keyboard()：它们有副作用（打开驱动上下文、
            # 枚举设备），每秒一次会拖慢其它命令；而且状态要反映 play 线程实际用的通道。
            stats = dict(self.play_stats)
            stats["ok"] = True
            stats["running"] = bool(self.play_thread and self.play_thread.is_alive())
            stats["mouse"] = self.interception not in (None, False)
            stats["keyboard"] = self.keyboard not in (None, False)
            return stats
        if cmd == "play":
            once = bool(request.get("once", False))
            self._start_play(
                request.get("steps") or [],
                int(request.get("jitter", 0)),
                int(request.get("delay_min", 0)),
                int(request.get("delay_max", 0)),
                once=once,
            )
            return {"ok": True, "once": once,
                    "mouse": bool(self._mouse()), "keyboard": bool(self._keyboard())}
        if cmd == "click_stop":
            self._stop_loop()
            return {"ok": True}
        if cmd == "shutdown":
            self.running = False
            self._stop_play()
            self._stop_loop()
            self.watch_stop.set()
            # 等线程真的退出再关驱动上下文：否则它们可能正拿着已置 NULL 的
            # ctx 调 interception_send。
            for thread in (self.play_thread, self.loop_thread, self.watch_thread):
                if thread is not None and thread.is_alive():
                    thread.join(timeout=1.0)
            for handle in (self.interception, self.keyboard):
                if handle:
                    try:
                        handle.close()
                    except Exception:  # noqa: BLE001
                        pass
            return {"ok": True}
        return {"ok": False, "error": f"未知命令：{cmd}"}

    # -- 主循环 -------------------------------------------------------

    def serve(self) -> None:
        self.register()
        last_beat = time.time()
        try:
            while self.running:
                try:
                    conn, _ = self.server.accept()
                except socket.timeout:
                    conn = None
                if conn is not None:
                    self.handle(conn)
                if time.time() - last_beat > 5:
                    self.heartbeat()
                    last_beat = time.time()
        finally:
            try:
                self.server.close()
            except OSError:
                pass
            try:
                self.info_path.unlink()
            except OSError:
                pass


def run() -> int:
    # 服务会话（Session 0）没有桌面，抓帧和点击都无意义；直接退出
    if win32.current_session() == 0:
        return 0
    Agent().serve()
    return 0
