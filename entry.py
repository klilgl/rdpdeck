"""打包入口：默认可视化界面（PySide6）；传 agent 参数时作为会话内代理运行。

界面选择（按优先级）：
  python entry.py                → PySide6 新界面（rdpdeck.qtgui）
  python entry.py --tk           → 旧 Tkinter 界面（rdpdeck.gui），保底用
  python entry.py --ui tk        → 同上（也可写 --ui=tk / --ui qt）
  set RDPDECK_UI=tk              → 环境变量回退 Tkinter
  PySide6 未安装时自动回退 Tkinter
"""

import os
import sys
import traceback


def _log_crash(exc: BaseException) -> None:
    try:
        from pathlib import Path

        base = Path(os.environ.get("LOCALAPPDATA", os.environ.get("TEMP", "."))) / "RdpDeck"
        base.mkdir(parents=True, exist_ok=True)
        with (base / "crash.log").open("a", encoding="utf-8") as fh:
            fh.write("\n" + "=" * 60 + "\n")
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=fh)
    except Exception:
        pass


def _pick_ui(args: list[str]) -> str:
    """返回 "qt" 或 "tk"；默认 qt（新界面），可用参数/环境变量回退。"""
    env = os.environ.get("RDPDECK_UI", "").strip().lower()
    choice = env if env in ("qt", "tk") else "qt"
    for index, arg in enumerate(args):
        low = arg.lower()
        if low == "--tk":
            choice = "tk"
        elif low == "--qt":
            choice = "qt"
        elif low == "--ui" and index + 1 < len(args):
            choice = args[index + 1].strip().lower()
        elif low.startswith("--ui="):
            choice = low.split("=", 1)[1].strip()
    return "tk" if choice == "tk" else "qt"


def _launch_gui(args: list[str]) -> int:
    if _pick_ui(args) == "tk":
        from rdpdeck.gui import run

        return run()
    try:
        from rdpdeck.qtgui import run
    except ImportError as exc:  # PySide6 缺失：回退 Tkinter，老机器也能开
        if not (exc.name or "").startswith("PySide6"):
            raise
        print(f"PySide6 不可用（{exc}），回退 Tkinter 界面", file=sys.stderr)
        from rdpdeck.gui import run

        return run()
    return run()


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "agent":
        from rdpdeck import agent

        return agent.run()
    return _launch_gui(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        _log_crash(exc)
        raise
