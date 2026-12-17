# -*- coding: utf-8 -*-
"""离线渲染 PySide6 界面预览图（docs/ui-qt-preview-a.png / -c.png）。

安全性：
  * 用临时目录作为 RDPDECK_HOME 写入 3 个演示子系统，不读写真实配置；
  * App(preview=True) 跳过全局热键注册、离线任务清理、真实会话扫描与连接；
  * 演示用的“已连接”后端只是一个数据对象，不启动 FreeRDP、不碰任何真实会话。

用法：
    python docs/render_qt_preview.py

与 docs/make_ui_themes.py（生成 HTML 设计稿）配套；产物是
docs/ui-qt-preview-a.png（浅色墨蓝）与 docs/ui-qt-preview-c.png（深色暗夜）。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 离屏 + 2× 渲染（与 docs/ui-preview-*.png 的 2560×1600 一致）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_SCALE_FACTOR", "2")
_PREVIEW_HOME = tempfile.mkdtemp(prefix="rdpdeck-preview-")
os.environ["RDPDECK_HOME"] = _PREVIEW_HOME


def _prepare_fonts() -> str:
    """离屏平台必须显式指定字体目录（Qt 6 不再内置字体）。

    只拷贝界面用到的几款系统字体到临时目录，避免扫描整个 Windows 字体目录
    时被个别特殊字体刷警告。
    """
    windows_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    target = tempfile.mkdtemp(prefix="rdpdeck-fonts-")
    # 注意：Qt 离屏平台的基础字体库不加载 .ttc 集合（msyh.ttc 读不到），
    # 所以中文用等线 DengXian（Deng*.ttf）兜底；正常桌面运行仍优先微软雅黑。
    wanted = (
        "segoeui.ttf", "segoeuib.ttf", "segoeuisl.ttf",
        "msyh.ttc", "msyhbd.ttc", "msyhl.ttc",
        "seguisym.ttf",
        "Deng.ttf", "Dengb.ttf", "Dengl.ttf",
        "consola.ttf", "consolab.ttf",
    )
    copied = 0
    for name in wanted:
        source = windows_fonts / name
        if source.exists():
            try:
                shutil.copy2(source, Path(target) / name)
                copied += 1
            except OSError:
                pass
    if copied == 0:
        shutil.rmtree(target, ignore_errors=True)
        return str(windows_fonts)
    return target


_PREVIEW_FONTS = _prepare_fonts()
os.environ.setdefault("QT_QPA_FONTDIR", _PREVIEW_FONTS)

from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402

from rdpdeck import core, qtgui  # noqa: E402


def _pump(ms: int = 150) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _write_demo_config() -> None:
    """写一份与设计稿一致的演示配置（3 个子系统，001 已登录运行中）。"""
    subs = [
        core.Subsystem(id=1, name="001", user="004", watch_exe="NRC-Win64-Shipping.exe",
                       mem_limit_mb=8192, width=1920, height=1080),
        core.Subsystem(id=2, name="002", user="002", watch_exe="NRC-Win64-Shipping.exe",
                       mem_limit_mb=8192, width=1920, height=1080),
        core.Subsystem(id=3, name="003", user="003", watch_exe="NRC-Win64-Shipping.exe",
                       mem_limit_mb=8192, width=1920, height=1080),
    ]
    cfg = core.Config(ui_theme="a", subsystems=subs)
    cfg.normalize()
    cfg.save()


def _write_demo_scripts() -> None:
    """写入演示脚本，让主界面脚本区在预览图中处于可用状态。"""
    scripts = core.data_dir() / "scripts"
    try:
        scripts.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for name, once in (("自动战斗", False), ("每日领取", True)):
        try:
            (scripts / f"{name}.json").write_text(
                json.dumps({
                    "steps": [{"t": "click", "x": 960, "y": 540,
                               "button": "left", "wait": 100}],
                    "jitter": "2", "delay": "5", "once": once,
                }, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass


class _PreviewLive:
    """演示用“已连接”后端：只提供 stats/counters，不启动 FreeRDP、不碰真实会话。"""

    def __init__(self, hwnd: int) -> None:
        self.hwnd = hwnd
        self._host = self

    # 演示用：让 _sync_embedded / embed / detach 之类调用变成无害的空操作
    def move(self, *args, **kwargs) -> None:
        pass

    def embed(self, *args, **kwargs) -> bool:
        return True

    def detach(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def stats(self) -> tuple[int, int, int]:
        return (1920, 1080, 1024)

    def counters(self) -> list[int]:
        # [收到鼠标, 收到键盘, 已发鼠标, 已发键盘, SetFocus, 绘制次数, 真实画面帧数]
        return [0, 0, 0, 0, 0, 60, 1024]


def main() -> int:
    _write_demo_config()
    _write_demo_scripts()
    app = qtgui.create_application()
    # 预览图展示管理员状态（不改变真实权限判断，仅本进程内生效）。
    qtgui._is_admin = lambda: True

    window = qtgui.App(preview=True)
    window.resize(1280, 800)
    window.show()
    _pump(120)

    subs = window.cfg.subsystems
    window._apply_rows([
        (subs[0], 3, 4321),
        (subs[1], None, None),
        (subs[2], None, None),
    ])

    # 演示“已连接”状态：仅用于信息条 / 按钮状态，不创建任何真实窗口或会话。
    fake_hwnd = 0x7FFE1234
    real_is_window = qtgui.win32.is_window
    qtgui.win32.is_window = lambda hwnd: True if hwnd == fake_hwnd else real_is_window(hwnd)
    window._sessions[subs[0].id] = _PreviewLive(fake_hwnd)

    now = time.time()
    real_frames = 1024
    window._fps[subs[0].id] = (real_frames - 32 * 0.5, now - 0.5)
    window._fps_hist[subs[0].id] = [(now - 1.0, real_frames - 32.0)]
    window._fps_logged[subs[0].id] = now   # 预览图里不追加性能日志

    # 演示日志（与设计稿一致；时间戳为演示固定值）
    window._clear_log_display()
    for ts, level, message in (
        ("15:45:23", "成功", "子系统 004 已登录（原生子窗口）"),
        ("15:45:23", "信息", "已按设置自动接管鼠标"),
        ("15:45:24", "信息", "[host] channel connected: Microsoft::Windows::RDS::Graphics"),
        ("15:45:31", "成功", "001 会话已就绪（看门狗 1.0s）"),
    ):
        window._append_log_line(ts, level, message)

    window._set_status("就绪")
    window._set_env("RDPWrap ✓    INI ✓    远程桌面 ✓    会话 4    管理员 ✓")
    window._update_buttons()
    window._refresh_info()
    # 演示帧率固定显示 32.0 fps（与设计稿一致；真实运行时由 counters 实时计算）
    window._fps_last[subs[0].id] = 32.0
    window._refresh_status_ui()
    _pump(160)

    out_a = ROOT / "docs" / "ui-qt-preview-a.png"
    out_c = ROOT / "docs" / "ui-qt-preview-c.png"
    pixmap = window.grab()
    if not pixmap.save(str(out_a)):
        print(f"保存失败：{out_a}", file=sys.stderr)
        return 1
    print(f"wrote {out_a.relative_to(ROOT)}  ({pixmap.width()}×{pixmap.height()})")

    window.set_theme("c", persist=False)
    _pump(220)
    pixmap = window.grab()
    if not pixmap.save(str(out_c)):
        print(f"保存失败：{out_c}", file=sys.stderr)
        return 1
    print(f"wrote {out_c.relative_to(ROOT)}  ({pixmap.width()}×{pixmap.height()})")

    # ---- 紧凑（缩略）模式预览：舞台=页面底色（无黑底），左侧缩略画面 + 右侧详细数据
    from PySide6.QtCore import QRect, Qt  # noqa: E402
    from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPixmap  # noqa: E402
    from PySide6.QtWidgets import QLabel  # noqa: E402

    window.set_theme("a", persist=False)
    sub0 = subs[0]
    sub0.compact = True
    window._embedded = (0, fake_hwnd, sub0, "native")   # 仅演示：告诉界面"已嵌入"
    window._backend = window._sessions[sub0.id]
    window._set_embedded_ui()
    window._apply_panel(sub0)
    window._update_buttons()
    _pump(120)

    dpr = window._stage_dpr() or 1.0
    dx, dy, tw, th = window._screen_rect(sub0)
    thumb = QLabel(window.stage)
    thumb.setObjectName("previewThumb")
    thumb.setGeometry(int(dx / dpr), int(dy / dpr), int(tw / dpr), int(th / dpr))
    pm = QPixmap(max(1, int(tw)), max(1, int(th)))
    pm.fill(QColor("#0B1020"))
    pt = QPainter(pm)
    pt.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    grad = QLinearGradient(0, 0, pm.width(), pm.height())
    grad.setColorAt(0.0, QColor("#2D3A66"))
    grad.setColorAt(1.0, QColor("#1A2340"))
    pt.fillRect(pm.rect(), grad)
    pt.setPen(QColor("#C9D4EA"))
    f = QFont("Segoe UI", int(max(10, pm.height() / 14)))
    f.setBold(True)
    pt.setFont(f)
    pt.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "001 · 远程桌面（缩略）")
    pt.end()
    thumb.setPixmap(pm)
    thumb.setScaledContents(True)
    thumb.setStyleSheet("border-radius: 10px; border: 1px solid #2A3550; background: #0B1020;")
    thumb.show()
    _pump(150)
    out_compact = ROOT / "docs" / "ui-qt-preview-compact.png"
    pixmap = window.grab()
    if not pixmap.save(str(out_compact)):
        print(f"保存失败：{out_compact}", file=sys.stderr)
        return 1
    print(f"wrote {out_compact.relative_to(ROOT)}  ({pixmap.width()}×{pixmap.height()})")
    thumb.deleteLater()
    _pump(60)

    # 预览模式没有真实会话/热键/定时器：直接关闭，不走 _on_close 的注销逻辑。
    window._skip_close_handler = True
    window.close()
    _pump(60)
    app.quit()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        shutil.rmtree(_PREVIEW_HOME, ignore_errors=True)
        shutil.rmtree(_PREVIEW_FONTS, ignore_errors=True)
