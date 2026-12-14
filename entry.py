"""打包入口：默认可视化界面；传 agent 参数时作为会话内代理运行。"""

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


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "agent":
        from rdpdeck import agent

        return agent.run()
    from rdpdeck.gui import run

    return run()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        _log_crash(exc)
        raise
