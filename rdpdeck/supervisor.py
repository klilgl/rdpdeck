"""守护循环：自动登录、自启、定时、退避重启。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import core, launcher, win32


@dataclass
class State:
    pid: int = 0
    failures: int = 0
    next_try: float = 0.0
    started: float = 0.0
    fired: str = ""


def backoff(failures: int) -> float:
    """5s → 15s → 60s → 300s，连续失败 5 次后不再重试。"""
    if failures >= 5:
        return float("inf")
    return min(300.0, 5.0 * (4 ** (failures - 1))) if failures else 0.0


class Supervisor:
    def __init__(self, cfg: core.Config, log: core.Log, interval: float = 2.0):
        self.cfg = cfg
        self.log = log
        self.interval = interval
        self.states: dict[int, State] = {s.id: State() for s in cfg.subsystems}
        self._mtime = self._config_mtime()

    def _config_mtime(self) -> float:
        try:
            return core.config_path().stat().st_mtime
        except OSError:
            return 0.0

    def _reload(self) -> None:
        mtime = self._config_mtime()
        if mtime and mtime != self._mtime:
            self._mtime = mtime
            self.cfg = core.Config.load()
            for sub in self.cfg.subsystems:
                self.states.setdefault(sub.id, State())
            self.log.info("配置已重新加载")

    # -- 单轮 ---------------------------------------------------------

    def tick(self) -> None:
        now = time.time()
        clock = datetime.now()
        today = clock.strftime("%Y-%m-%d")
        hhmm = clock.strftime("%H:%M")

        for sub in self.cfg.subsystems:
            state = self.states.setdefault(sub.id, State())
            if not sub.enabled:
                continue

            # 进程是否还活着
            if state.pid and not win32.pid_exists(state.pid):
                uptime = now - state.started
                self.log.warn(
                    f"子系统 {sub.id}「{sub.name}」进程 {state.pid} 已退出"
                    f"（存活 {uptime:.0f}s）"
                )
                state.pid = 0
                if uptime < 30:
                    state.failures += 1
                else:
                    state.failures = 0
                delay = backoff(state.failures)
                if delay == float("inf"):
                    self.log.error(f"子系统 {sub.id} 连续失败 5 次，停止重试")
                    continue
                state.next_try = now + delay
                self.log.info(f"子系统 {sub.id} 将在 {delay:.0f}s 后重试")

            # 定时启动
            if sub.timer and sub.timer == hhmm and state.fired != today:
                state.fired = today
                state.next_try = 0
                self.log.info(f"子系统 {sub.id} 到达定时 {sub.timer}")

            wants = sub.autostart or (sub.timer and sub.timer == hhmm and state.fired == today)
            if not wants or state.pid or now < state.next_try:
                continue

            session = launcher.session_for(sub)
            if session is None:
                if sub.autostart:
                    self.log.info(f"子系统 {sub.id} 无活动会话，尝试自动登录 {sub.user}")
                    launcher.connect_mstsc(sub, self.log)
                    session = launcher.session_for(sub)
                if session is None:
                    state.next_try = now + 30
                    continue

            pid = launcher.launch(sub, self.log)
            if pid:
                state.pid = pid
                state.started = now
                state.failures = 0
            else:
                state.failures += 1
                delay = backoff(state.failures)
                state.next_try = now + (delay if delay != float("inf") else 3600)
                if delay == float("inf"):
                    self.log.error(f"子系统 {sub.id} 连续失败 5 次，停止重试")

    # -- 主循环 -------------------------------------------------------

    def run(self) -> int:
        self.log.info(f"守护启动，{len(self.cfg.subsystems)} 个子系统，间隔 {self.interval}s")
        try:
            while True:
                self._reload()
                self.tick()
                time.sleep(self.interval)
        except KeyboardInterrupt:
            self.log.info("守护退出")
            return 0
