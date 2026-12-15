# -*- coding: utf-8 -*-
"""离线验证 Qt 新界面逻辑：完整/缩略/详细数据切换、无弹出/窗口选项、登录强制 FreeRDP。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 复用 render_qt_preview.py 的安全离屏环境（临时 RDPDECK_HOME + 字体）
spec = importlib.util.spec_from_file_location("rqp", ROOT / "docs" / "render_qt_preview.py")
rqp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rqp)

qtgui = rqp.qtgui


def check(cond: bool, msg: str) -> None:
    print(("PASS" if cond else "FAIL") + "  " + msg, flush=True)
    if not cond:
        raise SystemExit(1)


def main() -> int:
    rqp._write_demo_config()
    app = qtgui.create_application()
    qtgui._is_admin = lambda: True
    w = qtgui.App(preview=True)
    w.resize(1280, 800)
    w.show()
    rqp._pump(150)

    subs = w.cfg.subsystems
    w._apply_rows([(subs[0], 3, 4321), (subs[1], None, None), (subs[2], None, None)])
    rqp._pump(80)
    sub = w.selected()

    # 1) 按钮集合：有 compact/detail，没有 open_window
    check("compact" in w.buttons and "detail" in w.buttons, "toolbar has compact + detail buttons")
    check("open_window" not in w.buttons, "toolbar has no open_window button")
    for dead in ("toggle_popout", "on_open_window", "on_hide_window"):
        check(not hasattr(w, dead), f"popout method removed: {dead}")

    # 2) 初始文案
    check(w.buttons["compact"].text() == "显示缩略", f"compact btn initial = {w.buttons['compact'].text()!r}")
    check(w.buttons["detail"].text() == "详细数据", f"detail btn initial = {w.buttons['detail'].text()!r}")
    check(not w.info_frame.isVisible(), "info panel hidden initially")

    # 3) 详细数据开关（完整画面下）
    w.toggle_detail()
    rqp._pump(60)
    check(w._detail_on is True, "toggle_detail -> on")
    check(w.info_frame.isVisible(), "info panel visible in full mode")
    check(w.buttons["detail"].text() == "隐藏详细数据", f"detail btn text = {w.buttons['detail'].text()!r}")
    geo = w.info_frame.geometry()
    check(geo.x() >= 0 and geo.x() + geo.width() <= w.stage.width() + 2,
          f"info panel within stage: x={geo.x()} w={geo.width()} stage={w.stage.width()}")
    w.toggle_detail()
    rqp._pump(60)
    check(w._detail_on is False and not w.info_frame.isVisible(), "toggle_detail -> off hides panel")

    # 4) 显示缩略 / 显示完整
    w.toggle_compact()
    rqp._pump(60)
    check(bool(sub.compact) is True, "toggle_compact -> compact on")
    check(w.buttons["compact"].text() == "显示完整", f"compact btn -> {w.buttons['compact'].text()!r}")
    check(w.info_frame.isVisible(), "compact mode shows info panel")
    w.toggle_compact()
    rqp._pump(60)
    check(bool(sub.compact) is False, "toggle_compact -> compact off")
    check(w.buttons["compact"].text() == "显示缩略", f"compact btn -> {w.buttons['compact'].text()!r}")

    # 5) 登录强制 FreeRDP（activex -> native，并调 _connect_native）
    calls: list = []
    w.cfg.backend = "activex"
    w._preflight = lambda _s: True
    w._cooldown_left = lambda: 0.0
    w._connect_native = lambda s: calls.append(s)
    w._connect_freerdp = lambda s: calls.append(("freerdp", s))
    w.on_connect()
    rqp._pump(60)
    check(w.cfg.backend == "native", f"on_connect coerces backend -> {w.cfg.backend!r}")
    check(calls and calls[0] is sub, "on_connect dispatches to _connect_native")

    # 6) HELP_TEXT 无旧选项
    help_text = qtgui.HELP_TEXT
    check("打开窗口" not in help_text and "收起窗口" not in help_text, "HELP_TEXT removed window options")
    check("显示缩略" in help_text and "详细数据" in help_text, "HELP_TEXT mentions new view controls")

    print("ALL CHECKS PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
