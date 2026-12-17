"""RdpDeck 图形界面（PySide6 / Qt 6，扁平现代化设计）。

这是 ``gui.py``（Tkinter 旧界面）的 PySide6 移植版，保留全部会话生命周期逻辑：

    一台电脑
      └─ 多个 Windows 账号
           └─ 每个账号一个独立桌面，叫「子系统」
                └─ 桌面里可以跑一个程序

    状态：未登录 → 已登录（桌面空闲）→ 程序运行中；随时可以退出登录。

移植要点（与 gui.py 的对应关系）：
  * ``self.after(ms, fn)`` → QTimer / QTimer.singleShot；
  * 后台线程结果仍走 ``_bg_results`` 队列，由 Qt 信号 ``bg_ready`` 唤醒主线程消费
    （工作线程绝不直接碰 Qt 控件）；
  * ``messagebox`` → ``show_info/show_warning/show_error/ask_yes_no``（自定义对话框）；
  * ``filedialog`` → QFileDialog；
  * 原生宿主子窗口挂到 stage 的 HWND：``int(self.stage.winId())``；
  * 屏幕坐标/尺寸一律用物理像素（Win32 的坐标系），Qt 布局用逻辑像素，
    两者通过 ``_stage_physical()`` / ``_stage_dpr()`` 换算，高 DPI 下也能对齐；
  * 主题：``a`` 浅色「墨蓝」（默认）/ ``c`` 深色「暗夜」，配色与
    ``docs/make_ui_themes.py`` 的 THEMES 完全一致，保存在 config.ui_theme。
"""

from __future__ import annotations

import ctypes
import faulthandler
import html
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes as wt
from pathlib import Path
from string import Template

from PySide6.QtCore import (
    QElapsedTimer,
    QEvent,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDrag,
    QFont,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
    QTextBlockFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import (
    __version__,
    accounts,
    backend,
    backend_native,
    core,
    env,
    host,
    launcher,
    recovery,
    win32,
)

APP_TITLE = f"RdpDeck {__version__} · RDP 子系统管理器"

VK_F9 = 0x78
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

HELP_TEXT = """\
这台电脑可以同时登录多个 Windows 账号，每个账号有自己独立的桌面，
我们把它叫做一个「子系统」。RdpDeck 帮你管理这些桌面。

【常用动作】

登录        为选中账号建立桌面，画面原生嵌入界面（FreeRDP，1080p），
            等 10~20 秒，列表状态变成「已登录」。
退出登录    关闭整个桌面，里面的程序全部结束（相当于注销这个账号）。
脚本        在工具栏的脚本区选择已保存的脚本；圆形按钮用于运行 / 停止，
            点「编辑」打开脚本编辑器。

【画面调整】

显示缩略 / 显示完整   把画面缩成缩略图（右侧显示信息面板）；再点回到完整画面。
详细数据             在画面右侧显示 / 隐藏详细数据（会话、进程、内存、帧率等）。

【注意】

· 画面始终原生嵌入界面，不支持弹出 / 收起成独立窗口。
· 连接、退出登录等操作需要管理员权限（界面左侧会显示管理员徽标）。
· 鼠标默认处于「释放」状态，按热键（默认 F9）或点工具栏「接管鼠标」后
  才能操作子系统画面；再按一次释放。
· 接管鼠标时会记录子系统内的光标位置；之后在工具栏脚本区点「编辑」或
  打开「模拟点击」，默认 X / Y 就是这个位置（没有记录时使用画面中心）。
"""

UI_THEMES = ("a", "c")
DEFAULT_THEME = "a"
THEME_LABELS = {"a": "浅色 · 墨蓝", "c": "深色 · 暗夜"}

# 子系统分辨率预设（不再提供自定义分辨率输入）：(显示名, 宽, 高)
RESOLUTION_PRESETS: list[tuple[str, int, int]] = [
    ("1280 × 720（720p · 16:9）", 1280, 720),
    ("1600 × 900（900p · 16:9）", 1600, 900),
    ("1920 × 1080（1080p · 16:9）", 1920, 1080),
    ("1920 × 1200（16:10）", 1920, 1200),
    ("2560 × 1440（1440p · 16:9）", 2560, 1440),
    ("2560 × 1080（21:9 带鱼屏）", 2560, 1080),
    ("3840 × 2160（4K · 16:9）", 3840, 2160),
]

# 配色必须与 docs/make_ui_themes.py 的 THEMES 保持同步（"a" / "c" 两套）。
THEMES: dict[str, dict[str, str]] = {
    "a": {  # 墨蓝冷调
        "BG": "#F1F3F8", "CARD": "#FFFFFF", "BORDER": "#E3E6EF",
        "TEXT": "#161A24", "MUTED": "#5F6675",
        "ACCENT": "#3346A8", "ACCENT_SOFT": "#EDEFFA",
        "ACCENT_BORDER": "#D6DBF5", "HOVER": "#F5F6FB",
        "OK": "#2E7D5B", "OK_SOFT": "#E7F3ED",
        "WARN": "#9A5E0A", "WARN_SOFT": "#F8F0E3",
        "DANGER": "#B83A3C", "DANGER_SOFT": "#F8E9E9",
        "STAGE": "#0B1020", "STAGE_BORDER": "#1A2238", "STAGE_GRID": "#141C32",
        "STAGE_TAG_BG": "#151E35", "STAGE_TAG_BORDER": "#263250",
        "STAGE_TAG_TEXT": "#A9B6D2", "STAGE_TITLE": "#D7DFF0",
        "STAGE_SUB": "#8C9AB8", "STAGE_ICON_BG": "#172036",
        "LOGO": "#3346A8",
    },
    "c": {  # 深色暗调
        "BG": "#0D0F14", "CARD": "#151821", "BORDER": "#232838",
        "TEXT": "#E9EDF5", "MUTED": "#8A93A8",
        "ACCENT": "#6C7DFF", "ACCENT_SOFT": "#1E2438",
        "ACCENT_BORDER": "#2C3658", "HOVER": "#1A1E2A",
        "OK": "#4FBF8B", "OK_SOFT": "#14261F",
        "WARN": "#E3A73C", "WARN_SOFT": "#2A2216",
        "DANGER": "#F06A6A", "DANGER_SOFT": "#2C1C1E",
        "STAGE": "#090B10", "STAGE_BORDER": "#1A1F2C", "STAGE_GRID": "#10141F",
        "STAGE_TAG_BG": "#12151D", "STAGE_TAG_BORDER": "#232838",
        "STAGE_TAG_TEXT": "#8B95AD", "STAGE_TITLE": "#DCE3F2",
        "STAGE_SUB": "#7F899F", "STAGE_ICON_BG": "#141823",
        "LOGO": "#6C7DFF",
    },
}


def _hex_rgb(text: str) -> tuple[int, int, int]:
    value = text.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _rgb_hex(rgb: tuple[float, float, float]) -> str:
    return "#%02X%02X%02X" % tuple(max(0, min(255, int(round(v)))) for v in rgb)


def _mix(first: str, second: str, ratio: float) -> str:
    """按 ratio 把 first 混向 second（0=first，1=second）。"""
    a, b = _hex_rgb(first), _hex_rgb(second)
    return _rgb_hex(tuple(a[i] + (b[i] - a[i]) * ratio for i in range(3)))


def palette(theme_key: str) -> dict[str, str]:
    """在 THEMES 基础上补齐悬浮/按下/禁用等派生色。"""
    key = theme_key if theme_key in THEMES else DEFAULT_THEME
    pal = dict(THEMES[key])
    dark = key == "c"
    pal["WHITE"] = "#FFFFFF"
    pal["ACCENT_HOVER"] = _mix(pal["ACCENT"], "#FFFFFF" if dark else "#000000", 0.14 if dark else 0.12)
    pal["ACCENT_PRESS"] = _mix(pal["ACCENT"], "#000000", 0.18)
    pal["ACCENT_DISABLED"] = _mix(pal["ACCENT"], pal["CARD"], 0.60 if dark else 0.55)
    pal["CHIP_VAL_MUTED"] = pal["MUTED"]
    return pal


# ---------------------------------------------------------------- 样式表（QSS）

QSS_TEMPLATE = Template(
    """
* { outline: 0; }
QMainWindow { background: $BG; }
QWidget#root { background: $BG; }
QWidget { color: $TEXT; }
QToolTip { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 6px; padding: 4px 8px; font-size: 11.5px; }

/* ---------- 侧栏 ---------- */
QFrame#sidebar { background: $CARD; border-right: 1px solid $BORDER; }
QLabel#logo { background: $LOGO; border-radius: 10px; }
QLabel#brandName { font-size: 16px; font-weight: 600; color: $TEXT; }
QLabel#brandSub { font-size: 11.5px; color: $MUTED; }
QLabel#sectionTitle { color: $MUTED; font-size: 11.5px; font-weight: 600; }
QLabel#countBadge { background: $HOVER; color: $MUTED; border-radius: 8px; padding: 1px 7px; font-size: 11px; }
QScrollArea#subScroll { background: transparent; border: none; }
QWidget#subScrollInner { background: transparent; }
QLabel#sidebarEmpty { color: $MUTED; font-size: 12px; padding: 20px 10px; background: transparent; }

/* 状态胶囊 */
QFrame#pill { border-radius: 9px; }
QFrame#pill[pillSize="lg"] { border-radius: 11px; }
QFrame#pill[kind="run"] { background: $OK_SOFT; }
QFrame#pill[kind="run"] QLabel#pillDot { background: $OK; }
QFrame#pill[kind="run"] QLabel#pillText { color: $OK; }
QFrame#pill[kind="accent"] { background: $ACCENT_SOFT; }
QFrame#pill[kind="accent"] QLabel#pillDot { background: $ACCENT; }
QFrame#pill[kind="accent"] QLabel#pillText { color: $ACCENT; }
QFrame#pill[kind="idle"] { background: $HOVER; }
QFrame#pill[kind="idle"] QLabel#pillDot { background: $MUTED; }
QFrame#pill[kind="idle"] QLabel#pillText { color: $MUTED; }
QFrame#pill[kind="warn"] { background: $WARN_SOFT; }
QFrame#pill[kind="warn"] QLabel#pillDot { background: $WARN; }
QFrame#pill[kind="warn"] QLabel#pillText { color: $WARN; }
QFrame#pill[kind="danger"] { background: $DANGER_SOFT; }
QFrame#pill[kind="danger"] QLabel#pillDot { background: $DANGER; }
QFrame#pill[kind="danger"] QLabel#pillText { color: $DANGER; }
QLabel#pillDot { border-radius: 3px; }
QLabel#pillText { font-size: 11px; font-weight: 600; }
QFrame#pill[pillSize="lg"] QLabel#pillText { font-size: 12px; }

/* 子系统卡片 */
QFrame#subCard { background: transparent; border: 1px solid transparent; border-radius: 11px; }
QFrame#subCard:hover { background: $HOVER; }
QFrame#subCard:focus { background: $HOVER; border-color: $ACCENT; }
QFrame#subCard:hover QLabel#subAvatar { background: $BORDER; }
QFrame#subCard[selected="true"] { background: $ACCENT_SOFT; border: 1px solid $ACCENT_BORDER; }
QFrame#subCard[selected="true"] QLabel#subAvatar { background: $CARD; color: $ACCENT; }
QFrame#accentBar { background: $ACCENT; border-radius: 3px; border: none; }
QLabel#subAvatar { background: $HOVER; color: $MUTED; border-radius: 9px; font-size: 12px; font-weight: 600; }
QLabel#subName { font-size: 13px; font-weight: 600; color: $TEXT; }
QLabel#subSub { font-size: 11.5px; color: $MUTED; }

QPushButton#addButton { background: $CARD; color: $ACCENT; border: 1px dashed $ACCENT_BORDER; border-radius: 10px; padding: 9px; font-size: 12.5px; font-weight: 600; }
QPushButton#addButton:hover { background: $ACCENT_SOFT; border: 1px dashed $ACCENT; }
QPushButton#ghostButton { background: $CARD; color: $MUTED; border: 1px solid $BORDER; border-radius: 10px; padding: 8px; font-size: 12px; }
QPushButton#ghostButton:hover { background: $HOVER; color: $TEXT; }

/* ---------- 主区域 ---------- */
QFrame#main { background: $BG; }
QLabel#pageTitle { font-size: 18px; font-weight: 600; color: $TEXT; }
QLabel#pageSub { font-size: 12px; color: $MUTED; }

QPushButton#btnPrimary { background: $ACCENT; color: #FFFFFF; border: 1px solid $ACCENT; border-radius: 9px; padding: 8px 14px; font-size: 12.5px; font-weight: 600; }
QPushButton#btnPrimary:hover { background: $ACCENT_HOVER; border-color: $ACCENT_HOVER; }
QPushButton#btnPrimary:pressed { background: $ACCENT_PRESS; border-color: $ACCENT_PRESS; }
QPushButton#btnPrimary:disabled { background: $HOVER; color: $MUTED; border-color: $BORDER; }
QPushButton#btnDanger { background: $CARD; color: $DANGER; border: 1px solid $DANGER_SOFT; border-radius: 9px; padding: 8px 14px; font-size: 12.5px; font-weight: 600; }
QPushButton#btnDanger:hover { background: $DANGER_SOFT; border-color: $DANGER; }
QPushButton#btnDanger:pressed { background: $DANGER_SOFT; }
QPushButton#btnDanger:disabled { background: $CARD; color: $MUTED; border-color: $BORDER; }
QPushButton#btnWarn { background: $CARD; color: $WARN; border: 1px solid $WARN_SOFT; border-radius: 9px; padding: 8px 14px; font-size: 12.5px; font-weight: 600; }
QPushButton#btnWarn:hover { background: $WARN_SOFT; border-color: $WARN; }
QPushButton#btnWarn:pressed { background: $WARN_SOFT; }
QPushButton#btnWarn:disabled { background: $CARD; color: $MUTED; border-color: $BORDER; }
QPushButton#toolButton { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 9px; padding: 8px 14px; font-size: 12.5px; font-weight: 600; }
QPushButton#toolButton:hover { background: $HOVER; border-color: $ACCENT_BORDER; }
QPushButton#toolButton:pressed { background: $ACCENT_SOFT; }
QPushButton#toolButton:disabled { background: $CARD; color: $MUTED; }
QPushButton#moreButton { background: $CARD; color: $MUTED; border: 1px solid $BORDER; border-radius: 9px; padding: 0; }
QPushButton#moreButton:hover { background: $HOVER; color: $TEXT; border-color: $ACCENT_BORDER; }
QPushButton#moreButton:disabled { background: $CARD; color: $MUTED; }
QPushButton#captureButton { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 9px; padding: 8px 12px; font-size: 12.5px; font-weight: 600; }
QPushButton#captureButton:hover { background: $HOVER; border-color: $ACCENT_BORDER; }
QPushButton#captureButton[captured="true"] { color: $WARN; background: $WARN_SOFT; border-color: $WARN_SOFT; }
QPushButton#captureButton:disabled { color: $MUTED; }
QLabel#kbd { background: $CARD; color: $MUTED; border: 1px solid $BORDER; border-bottom: 2px solid $BORDER; border-radius: 6px; padding: 1px 6px; }

/* 舞台（嵌入的远程桌面区域） */
QLabel#stageTag { background: $STAGE_TAG_BG; color: $STAGE_TAG_TEXT; border: 1px solid $STAGE_TAG_BORDER; border-radius: 7px; padding: 3px 8px; font-size: 11.5px; }
QFrame#stageHint { background: $STAGE_TAG_BG; border: 1px solid $STAGE_TAG_BORDER; border-radius: 7px; }
QLabel#stageHintText { color: $STAGE_TAG_TEXT; font-size: 11.5px; background: transparent; border: none; }
QLabel#stageKbd { background: $STAGE_TAG_BG; color: $STAGE_TAG_TEXT; border: 1px solid $STAGE_TAG_BORDER; border-bottom: 2px solid $STAGE_TAG_BORDER; border-radius: 6px; padding: 1px 6px; }
QWidget#stageEmpty { background: transparent; }
QLabel#stageTitle { color: $STAGE_TITLE; font-size: 14px; font-weight: 600; background: transparent; }
QLabel#stageSub { color: $STAGE_SUB; font-size: 11.5px; background: transparent; }
QLabel#previewImage { background: transparent; }

/* 信息条 */
QFrame#chip { background: $CARD; border: 1px solid $BORDER; border-radius: 10px; }
QLabel#chipLabel { color: $MUTED; font-size: 11.5px; }
QLabel#chipValue { color: $TEXT; font-size: 12.5px; font-weight: 600; }
QLabel#chipValue[tone="ok"] { color: $OK; }
QLabel#chipValue[tone="muted"] { color: $MUTED; }
QLabel#chipValue[tone="warn"] { color: $WARN; }

/* 日志卡片 */
QFrame#logCard { background: $CARD; border: 1px solid $BORDER; border-radius: 10px; }
QLabel#logHead { color: $MUTED; font-size: 11.5px; font-weight: 600; }
QLabel#logHeadRight { color: $MUTED; font-size: 11.5px; }
QTextEdit#logText { background: transparent; border: none; color: $MUTED; selection-background-color: $ACCENT_SOFT; selection-color: $TEXT; }

/* 底部状态行 */
QLabel#statusLabel { color: $MUTED; font-size: 11.5px; }
QLabel#envLabel { color: $MUTED; font-size: 11.5px; }

/* 缩略模式信息面板（叠在舞台右侧） */
QFrame#infoPanel { background: $CARD; border: 1px solid $BORDER; border-radius: 12px; }
QLabel#infoTitle { color: $TEXT; font-size: 12px; font-weight: 600; }
QLabel#infoKey { color: $MUTED; font-size: 11.5px; }
QLabel#infoVal { color: $TEXT; font-size: 11.5px; }
QFrame#infoSep { background: $BORDER; border: none; max-height: 1px; min-height: 1px; }
QLabel#infoNote { color: $MUTED; font-size: 11.5px; }

/* ---------- 滚动条 ---------- */
QScrollBar:vertical { background: transparent; width: 8px; margin: 0; }
QScrollBar::handle:vertical { background: $BORDER; border-radius: 4px; min-height: 24px; }
QScrollBar::handle:vertical:hover { background: $MUTED; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; width: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 8px; margin: 0; }
QScrollBar::handle:horizontal { background: $BORDER; border-radius: 4px; min-width: 24px; }
QScrollBar::handle:horizontal:hover { background: $MUTED; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { height: 0; width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
QAbstractScrollArea::corner { background: transparent; }

/* ---------- 对话框 / 菜单 / 消息框 ---------- */
QDialog#dialog { background: $BG; }
QFrame#groupCard { background: $CARD; border: 1px solid $BORDER; border-radius: 10px; }
QFrame#runBar { background: $CARD; border: 1px solid $BORDER; border-radius: 10px; }
QLabel#groupTitle { color: $MUTED; font-size: 11.5px; font-weight: 600; }
QLabel#dialogHint { color: $MUTED; font-size: 11.5px; }
QLabel#dialogText { color: $TEXT; font-size: 12.5px; }
QScrollArea#dialogScroll { background: transparent; border: none; }
QWidget#dialogScrollInner { background: transparent; }

QLineEdit { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 8px; padding: 6px 9px; font-size: 12.5px; selection-background-color: $ACCENT; selection-color: #FFFFFF; }
QLineEdit:focus { border: 1px solid $ACCENT; }
QLineEdit:disabled { color: $MUTED; background: $HOVER; }
QLineEdit[invalid="true"] { border: 1px solid $DANGER; }
QLineEdit[invalid="true"]:focus { border: 1px solid $DANGER; }

QComboBox { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 8px; padding: 5px 2px 5px 9px; font-size: 12.5px; min-height: 22px; }
QComboBox:hover { border-color: $ACCENT_BORDER; }
QComboBox:focus { border-color: $ACCENT; }
QComboBox[open="true"] { border-color: $ACCENT; }
QComboBox:disabled { color: $MUTED; background: $HOVER; }
QComboBox::drop-down { border: none; width: 24px; }
QComboBox::down-arrow { image: none; width: 0; height: 0; }
QFrame#comboPopup { background: $CARD; border: 1px solid $BORDER; border-radius: 12px; }
QListWidget#comboPopupList { background: transparent; color: $TEXT; border: none; outline: 0; padding: 4px; font-size: 12.5px; }
QListWidget#comboPopupList::item { padding: 6px 10px; border-radius: 7px; }
QListWidget#comboPopupList::item:hover { background: $HOVER; }
QListWidget#comboPopupList::item:selected { background: $ACCENT_SOFT; color: $TEXT; font-weight: 600; }

QCheckBox { color: $TEXT; font-size: 12.5px; spacing: 7px; }
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid $BORDER; border-radius: 4px; background: $CARD; }
QCheckBox::indicator:hover { border-color: $ACCENT; }
QCheckBox::indicator:checked { background: $ACCENT; border-color: $ACCENT; }
QCheckBox:disabled { color: $MUTED; }

QPushButton#btnGhost { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 9px; padding: 8px 14px; font-size: 12.5px; font-weight: 600; }
QPushButton#btnGhost:hover { background: $HOVER; }
QPushButton#btnGhost:disabled { color: $MUTED; }
QPushButton#smallButton { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 8px; padding: 5px 10px; font-size: 12px; font-weight: 500; }
QPushButton#smallButton:hover { background: $HOVER; }
QPushButton#smallButton:disabled { color: $MUTED; }
QPushButton#smallDanger { background: $CARD; color: $DANGER; border: 1px solid $DANGER_SOFT; border-radius: 8px; padding: 5px 10px; font-size: 12px; font-weight: 500; }
QPushButton#smallDanger:hover { background: $DANGER_SOFT; border-color: $DANGER; }
QPushButton#smallDanger:disabled { color: $MUTED; border-color: $BORDER; }
QPushButton#smallPrimary { background: $ACCENT; color: #FFFFFF; border: 1px solid $ACCENT; border-radius: 8px; padding: 5px 12px; font-size: 12px; font-weight: 600; }
QPushButton#keyPicker { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 8px; padding: 5px 16px 5px 9px; font-size: 12.5px; min-height: 22px; text-align: left; }
QPushButton#keyPicker:hover { border-color: $ACCENT_BORDER; }
QPushButton#keyPicker:pressed { background: $HOVER; }
QPushButton#keyButton { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 7px; padding: 4px 3px; font-size: 12px; }
QPushButton#keyButton:hover { border-color: $ACCENT; background: $HOVER; }
QPushButton#keyButton:pressed { background: $ACCENT_SOFT; }
QPushButton#keyButton[selected="true"] { border: 1px solid $ACCENT; background: $ACCENT_SOFT; color: $ACCENT; font-weight: 600; }
QPushButton#smallPrimary:hover { background: $ACCENT_HOVER; border-color: $ACCENT_HOVER; }
QPushButton#smallPrimary:disabled { background: $HOVER; color: $MUTED; border-color: $BORDER; }
QPushButton#runStart { background: $ACCENT; color: #FFFFFF; border: 1px solid $ACCENT; border-radius: 9px; padding: 8px 18px; font-size: 13px; font-weight: 600; min-width: 72px; }
QPushButton#runStart:hover { background: $ACCENT_HOVER; border-color: $ACCENT_HOVER; }
QPushButton#runStart:pressed { background: $ACCENT_PRESS; border-color: $ACCENT_PRESS; }
QPushButton#runStart:disabled { background: $HOVER; color: $MUTED; border-color: $BORDER; }
QPushButton#runStop { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 9px; padding: 8px 16px; font-size: 13px; font-weight: 600; min-width: 62px; }
QPushButton#runStop:hover { background: $DANGER_SOFT; color: $DANGER; border-color: $DANGER; }
QPushButton#runStop[running="true"] { background: $DANGER_SOFT; color: $DANGER; border-color: $DANGER; }
QPushButton#runStop:disabled { background: $HOVER; color: $MUTED; border-color: $BORDER; }
QPushButton#scriptToggle { background: $ACCENT; border: 1px solid $ACCENT; border-radius: 13px; padding: 0; }
QPushButton#scriptToggle:hover { background: $ACCENT_HOVER; border-color: $ACCENT_HOVER; }
QPushButton#scriptToggle:pressed { background: $ACCENT_PRESS; border-color: $ACCENT_PRESS; }
QPushButton#scriptToggle:disabled { background: $HOVER; border-color: $BORDER; }
QPushButton#scriptToggle:focus { border: 2px solid $TEXT; }
QPushButton#smallButton:focus, QPushButton#smallPrimary:focus, QPushButton#keyPicker:focus,
QPushButton#keyButton:focus, QPushButton#runStart:focus, QPushButton#runStop:focus,
QPushButton#btnPrimary:focus, QPushButton#btnGhost:focus, QPushButton#toolButton:focus,
QPushButton#btnDanger:focus, QPushButton#moreButton:focus,
QPushButton#smallDanger:focus, QPushButton#btnWarn:focus,
QPushButton#addButton:focus, QPushButton#ghostButton:focus,
QPushButton#captureButton:focus { border-color: $ACCENT; }
QCheckBox:focus { color: $ACCENT; }

QFrame#tableFrame { background: $CARD; border: 1px solid $BORDER; border-radius: 10px; }
QFrame#tableFrame[focused="true"] { border-color: $ACCENT; }
QTableWidget { background: transparent; color: $TEXT; border: none; border-radius: 0; gridline-color: $BORDER; font-size: 12px; selection-background-color: $ACCENT_SOFT; selection-color: $TEXT; outline: 0; }
QTableWidget::item { padding: 4px 6px; }
QTableWidget::item:selected { background: $ACCENT_SOFT; color: $TEXT; }
QHeaderView { background: transparent; border: none; }
QHeaderView::section:first { border-top-left-radius: 9px; }
QHeaderView::section:last { border-top-right-radius: 9px; }
QHeaderView::section { background: $HOVER; color: $MUTED; border: none; border-bottom: 1px solid $BORDER; padding: 5px 8px; font-size: 11.5px; font-weight: 600; }
QTableCornerButton::section { background: $HOVER; border: none; }

QTextEdit#helpText { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 10px; padding: 10px 12px; font-size: 13px; }
QFrame#scriptGroup { background: $CARD; border: 1px solid $BORDER; border-radius: 10px; }
QFrame#scriptSeparator { background: $BORDER; border: none; }
QFrame#scriptGroup QComboBox { background: transparent; color: $TEXT; border: 1px solid transparent; border-radius: 7px; padding: 1px 2px 1px 6px; font-size: 12px; min-height: 16px; }
QFrame#scriptGroup QComboBox:hover { background: $HOVER; border-color: $ACCENT_BORDER; }
QFrame#scriptGroup QComboBox:focus, QFrame#scriptGroup QComboBox[open="true"] { background: $HOVER; border-color: $ACCENT; }
QFrame#scriptGroup QComboBox:disabled { background: transparent; border-color: transparent; color: $MUTED; }
QPushButton#scriptEdit { background: transparent; color: $ACCENT; border: 1px solid transparent; border-radius: 7px; padding: 4px 8px; font-size: 12px; font-weight: 600; }
QPushButton#scriptEdit:hover { background: $ACCENT_SOFT; }
QPushButton#scriptEdit:disabled { color: $MUTED; }
QPushButton#scriptEdit:focus { border-color: $ACCENT_BORDER; }
QLabel#scriptBarTitle { color: $TEXT; font-size: 12.5px; font-weight: 600; }
QLabel#scriptStatus { font-size: 12px; color: $MUTED; }
QLabel#scriptStatus[tone="ok"] { color: $OK; }
QLabel#scriptStatus[tone="warn"] { color: $WARN; }
QLabel#scriptStatus[tone="danger"] { color: $DANGER; }
QLabel#rowFieldLabel { color: $MUTED; font-size: 11px; }
QLabel#rowError { color: $DANGER; font-size: 11px; }
QLineEdit#rowEdit { padding: 4px 6px; border-radius: 7px; font-size: 12px; }
QComboBox#rowCombo { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 7px; padding: 4px 2px 4px 6px; font-size: 12px; min-height: 18px; }
QComboBox#rowCombo:hover { border-color: $ACCENT_BORDER; }
QComboBox#rowCombo:focus, QComboBox#rowCombo[open="true"] { border-color: $ACCENT; }
QPushButton#keyPicker[row="true"] { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 7px; padding: 4px 6px; font-size: 12px; min-height: 18px; text-align: left; }
QPushButton#keyPicker[row="true"]:hover { border-color: $ACCENT_BORDER; }
QPushButton#keyPicker[row="true"]:pressed { background: $HOVER; }
QPushButton#keyPicker[row="true"]:focus { border-color: $ACCENT; }
QLabel#scriptPath { color: $MUTED; font-size: 11.5px; }
QToolButton#libraryToggle { background: transparent; color: $MUTED; border: 1px solid transparent; border-radius: 10px; padding: 4px 2px; font-size: 10.5px; font-weight: 600; }
QToolButton#libraryToggle:hover { background: $HOVER; color: $TEXT; }
QToolButton#libraryToggle:focus { border-color: $ACCENT; }
QToolButton#libraryToggle[open="true"] { background: $ACCENT_SOFT; color: $ACCENT; border-color: $ACCENT_BORDER; }
QFrame#scriptLibraryDrawer { background: $CARD; border: 1px solid $BORDER; border-radius: 12px; }
QFrame#scriptPreview { background: $CARD; border: 1px solid $BORDER; border-radius: 10px; }
QLabel#previewTitle { color: $MUTED; font-size: 11.5px; font-weight: 600; }
QLabel#previewSummary { color: $MUTED; font-size: 11.5px; }
QScrollArea#previewScroll { background: transparent; border: none; }
QWidget#previewStrip { background: transparent; }
QFrame#previewChip { background: $HOVER; border: 1px solid $BORDER; border-radius: 8px; }
QFrame#previewChip[kind="click"] { background: $ACCENT_SOFT; border-color: $ACCENT_BORDER; }
QFrame#previewChip[kind="key"] { background: $WARN_SOFT; }
QFrame#previewChip[active="true"] { background: $ACCENT; border-color: $ACCENT; }
QLabel#previewChipTitle { color: $TEXT; font-size: 12px; font-weight: 600; }
QFrame#previewChip[kind="click"] QLabel#previewChipTitle { color: $ACCENT; }
QFrame#previewChip[kind="key"] QLabel#previewChipTitle { color: $WARN; }
QLabel#previewChipDetail { color: $MUTED; font-size: 11px; }
QFrame#previewChip[active="true"] QLabel#previewChipTitle,
QFrame#previewChip[active="true"] QLabel#previewChipDetail { color: #FFFFFF; }
QListWidget#scriptLibrary { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 10px; outline: 0; padding: 4px; font-size: 12px; }
QListWidget#scriptLibrary:focus { border-color: $ACCENT; }
QListWidget#scriptLibrary::item { padding: 5px 7px; border-radius: 6px; }
QListWidget#scriptLibrary::item:selected { background: $ACCENT_SOFT; color: $TEXT; }
QListWidget#scriptLibrary::item:hover { background: $HOVER; }

QMenu { background: $CARD; color: $TEXT; border: 1px solid $BORDER; padding: 6px; }
QMenu::item { background: transparent; padding: 7px 26px 7px 12px; border-radius: 6px; font-size: 12.5px; }
QMenu::item:selected { background: $HOVER; }
QMenu::item:disabled { color: $MUTED; }
QMenu::separator { height: 1px; background: $BORDER; margin: 5px 8px; }

QMessageBox { background: $CARD; }
QMessageBox QLabel { color: $TEXT; font-size: 12.5px; }
QMessageBox QPushButton { background: $CARD; color: $TEXT; border: 1px solid $BORDER; border-radius: 8px; padding: 6px 16px; font-size: 12.5px; font-weight: 600; min-width: 64px; }
QMessageBox QPushButton:hover { background: $HOVER; }
QMessageBox QPushButton:default { background: $ACCENT; color: #FFFFFF; border-color: $ACCENT; }
QMessageBox QPushButton:default:hover { background: $ACCENT_HOVER; }
QFrame#messageCard { background: $CARD; border: 1px solid $BORDER; border-radius: 12px; }
QLabel#messageBadge { border-radius: 19px; }
QLabel#messageBadge[kind="info"], QLabel#messageBadge[kind="question"] { background: $ACCENT_SOFT; }
QLabel#messageBadge[kind="warning"] { background: $WARN_SOFT; }
QLabel#messageBadge[kind="error"] { background: $DANGER_SOFT; }
QLabel#messageTitle { color: $TEXT; font-size: 14px; font-weight: 600; }
QLabel#messageText { color: $TEXT; font-size: 12.5px; }
QFrame#busyCard { background: $CARD; border: 1px solid $BORDER; border-radius: 12px; }
QLabel#busyTitle { color: $TEXT; font-size: 14px; font-weight: 600; }
QLabel#busyStep { color: $MUTED; font-size: 12.5px; }
"""
)


def build_qss(pal: dict[str, str]) -> str:
    return QSS_TEMPLATE.substitute(pal)


# ---------------------------------------------------------------- 图标（QPainter 绘制，无外部资源）

def _paint_icon(painter: QPainter, name: str, color: str, size: float) -> None:
    """在 24×24 视图坐标里画一个线性图标，再缩放到 size。"""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.scale(size / 24.0, size / 24.0)
    col = QColor(color)
    pen = QPen(col)
    pen.setWidthF(2.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)

    if name == "monitor":
        painter.drawRoundedRect(QRectF(3, 4, 18, 12), 2, 2)
        painter.drawLine(QPointF(8, 20), QPointF(16, 20))
        painter.drawLine(QPointF(12, 16), QPointF(12, 20))
    elif name == "play":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        path = QPainterPath()
        path.moveTo(8, 5)
        path.lineTo(19, 12)
        path.lineTo(8, 19)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "logout":
        path = QPainterPath()
        path.moveTo(9, 21)
        path.lineTo(5, 21)
        path.lineTo(3, 19)
        path.lineTo(3, 5)
        path.lineTo(5, 3)
        path.lineTo(9, 3)
        painter.drawPath(path)
        painter.drawLine(QPointF(16, 17), QPointF(21, 12))
        painter.drawLine(QPointF(21, 12), QPointF(16, 7))
        painter.drawLine(QPointF(21, 12), QPointF(9, 12))
    elif name == "open":
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
        painter.drawLine(QPointF(3, 9), QPointF(21, 9))
    elif name == "close":
        painter.drawLine(QPointF(6, 6), QPointF(18, 18))
        painter.drawLine(QPointF(18, 6), QPointF(6, 18))
    elif name == "window":
        painter.drawRoundedRect(QRectF(3, 4, 18, 14), 2, 2)
        painter.drawLine(QPointF(8, 21), QPointF(16, 21))
        painter.drawLine(QPointF(12, 18), QPointF(12, 21))
    elif name == "plus":
        painter.drawLine(QPointF(12, 5), QPointF(12, 19))
        painter.drawLine(QPointF(5, 12), QPointF(19, 12))
    elif name == "gear":
        painter.drawEllipse(QPointF(12, 12), 3.2, 3.2)
        for index in range(8):
            angle = index * 3.141592653589793 / 4.0
            dx, dy = math.cos(angle), math.sin(angle)
            painter.drawLine(QPointF(12 + dx * 6.2, 12 + dy * 6.2),
                             QPointF(12 + dx * 8.6, 12 + dy * 8.6))
    elif name == "help":
        painter.drawEllipse(QPointF(12, 12), 9, 9)
        font = QFont()
        font.setPixelSize(11)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(QRectF(0, 0, 24, 24), Qt.AlignmentFlag.AlignCenter, "?")
    elif name == "thumb":
        painter.drawRoundedRect(QRectF(3, 4, 18, 14), 2, 2)
        painter.drawRoundedRect(QRectF(10.5, 10.5, 7.5, 5.5), 1, 1)
    elif name == "info":
        painter.drawEllipse(QPointF(12, 12), 9, 9)
        painter.drawLine(QPointF(12, 11), QPointF(12, 17))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawEllipse(QPointF(12, 7.6), 1.25, 1.25)
    elif name == "warning":
        path = QPainterPath()
        path.moveTo(12, 3.5)
        path.lineTo(21, 19.5)
        path.lineTo(3, 19.5)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(QPointF(12, 9), QPointF(12, 14))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawEllipse(QPointF(12, 17), 1.1, 1.1)
    elif name == "error":
        painter.drawEllipse(QPointF(12, 12), 9, 9)
        painter.drawLine(QPointF(12, 7), QPointF(12, 13))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawEllipse(QPointF(12, 16.4), 1.15, 1.15)
    elif name == "question":
        # 直接画问号曲线，避免在圆形徽章里再嵌一个圆和小字号字体问号。
        path = QPainterPath()
        path.moveTo(8.2, 9.2)
        path.cubicTo(8.5, 6.6, 10.4, 5.0, 12.5, 5.0)
        path.cubicTo(14.8, 5.0, 16.5, 6.6, 16.5, 8.8)
        path.cubicTo(16.5, 10.6, 15.4, 11.6, 14.0, 12.4)
        path.cubicTo(12.8, 13.1, 12.2, 13.8, 12.2, 15.0)
        path.lineTo(12.2, 15.4)
        painter.drawPath(path)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        painter.drawEllipse(QPointF(12.2, 18.4), 1.4, 1.4)
    elif name == "more":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(col)
        for x in (6.5, 12.0, 17.5):
            painter.drawEllipse(QPointF(x, 12), 1.5, 1.5)
    elif name == "library":
        painter.drawRoundedRect(QRectF(4, 5, 16, 4), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(4, 10, 16, 4), 1.5, 1.5)
        painter.drawRoundedRect(QRectF(4, 15, 16, 4), 1.5, 1.5)
    painter.restore()


def _icon(name: str, color: str, size: int = 14) -> QIcon:
    """生成 2× 像素密度的 QIcon（高分屏下不发虚）。"""
    scale = 2.0
    pixmap = QPixmap(max(1, int(size * scale)), max(1, int(size * scale)))
    pixmap.fill(Qt.GlobalColor.transparent)
    pixmap.setDevicePixelRatio(scale)
    painter = QPainter(pixmap)
    _paint_icon(painter, name, color, float(size))
    painter.end()
    return QIcon(pixmap)


def _app_icon(logo_color: str) -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(logo_color))
    painter.drawRoundedRect(QRectF(0, 0, 64, 64), 16, 16)
    painter.translate(15, 15)
    _paint_icon(painter, "monitor", "#FFFFFF", 34.0)
    painter.end()
    return QIcon(pixmap)


def _ui_font() -> QFont:
    font = QFont()
    # Windows 上优先 Segoe UI + 微软雅黑；DengXian 作为离屏/缺字体时的中文兜底。
    font.setFamilies(["Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei",
                      "Segoe UI Symbol", "DengXian", "Arial"])
    font.setPixelSize(13)
    return font


def _mono_font(size: int = 11) -> QFont:
    font = QFont()
    font.setFamilies(["Consolas", "Cascadia Mono", "Microsoft YaHei UI",
                      "Microsoft YaHei", "Segoe UI Symbol", "DengXian"])
    font.setPixelSize(size)
    return font


# ---------------------------------------------------------------- 小工具

def _repolish_tree(widget: QWidget) -> None:
    """动态属性（selected/kind/tone…）变了以后，重新应用 QSS（含子控件）。"""
    try:
        widgets = [widget, *widget.findChildren(QWidget)]
    except RuntimeError:
        return
    for item in widgets:
        try:
            style = item.style()
            style.unpolish(item)
            style.polish(item)
            item.update()
        except RuntimeError:
            pass


def _center_dialog(parent: QWidget, dialog: QDialog) -> None:
    """把对话框摆在父窗口中间偏上（对应 gui.center_on）。"""
    try:
        parent_geo = parent.frameGeometry()
        width, height = dialog.width(), dialog.height()
        x = parent_geo.x() + max(0, (parent_geo.width() - width) // 2)
        y = parent_geo.y() + max(0, (parent_geo.height() - height) // 3)
        dialog.move(x, y)
    except Exception:  # noqa: BLE001
        pass


def _fit_window_size(widget: QWidget, width: int, height: int, *,
                     min_width: int, min_height: int, margin: int = 48) -> None:
    """按当前屏幕可用区域限制窗口初始尺寸，兼容高 DPI / 小屏。"""
    screen = widget.screen() or QApplication.primaryScreen()
    if screen is None:
        widget.resize(width, height)
        return
    available = screen.availableGeometry()
    w = min(width, max(min_width, available.width() - margin))
    h = min(height, max(min_height, available.height() - margin))
    widget.setMinimumSize(min(min_width, w), min(min_height, h))
    widget.resize(w, h)


# ---------------------------------------------------------------- 消息框封装

def _ask(parent: QWidget | None, icon: QMessageBox.Icon, title: str, text: str,
         buttons: list[tuple[str, QMessageBox.ButtonRole]],
         default_index: int = 0, escape_index: int | None = None) -> int:
    dialog = _MessageDialog(parent, icon, title, text, buttons,
                            default_index, escape_index)
    dialog.exec()
    return dialog.result_index


def show_info(parent: QWidget | None, title: str, text: str) -> None:
    _ask(parent, QMessageBox.Icon.Information, title, text,
         [("确定", QMessageBox.ButtonRole.AcceptRole)])


def show_warning(parent: QWidget | None, title: str, text: str) -> None:
    _ask(parent, QMessageBox.Icon.Warning, title, text,
         [("确定", QMessageBox.ButtonRole.AcceptRole)])


def show_error(parent: QWidget | None, title: str, text: str) -> None:
    _ask(parent, QMessageBox.Icon.Critical, title, text,
         [("确定", QMessageBox.ButtonRole.AcceptRole)])


def ask_yes_no(parent: QWidget | None, title: str, text: str) -> bool:
    """确认框：返回 True 表示用户点了「确定」。"""
    return _ask(parent, QMessageBox.Icon.Question, title, text,
                [("确定", QMessageBox.ButtonRole.AcceptRole),
                 ("取消", QMessageBox.ButtonRole.RejectRole)],
                default_index=0, escape_index=1) == 0


# ---------------------------------------------------------------- 自定义控件

class Pill(QFrame):
    """状态胶囊：小圆点 + 文本；kind 决定配色（run / accent / idle / warn / danger）。"""

    def __init__(self, text: str = "", kind: str = "idle", pill_size: str = "sm",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("pill")
        self.setProperty("kind", kind)
        self.setProperty("pillSize", pill_size)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        layout = QHBoxLayout(self)
        if pill_size == "lg":
            layout.setContentsMargins(10, 3, 10, 3)
            layout.setSpacing(5)
            dot = 7
        else:
            layout.setContentsMargins(8, 2, 8, 2)
            layout.setSpacing(4)
            dot = 6
        self.dot = QLabel(self)
        self.dot.setObjectName("pillDot")
        self.dot.setFixedSize(dot, dot)
        self.text = QLabel(text, self)
        self.text.setObjectName("pillText")
        layout.addWidget(self.dot)
        layout.addWidget(self.text)
        for child in (self.dot, self.text):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_state(self, text: str, kind: str) -> None:
        self.text.setText(text)
        if self.property("kind") != kind:
            self.setProperty("kind", kind)
        _repolish_tree(self)


class SubsystemCard(QFrame):
    """侧栏里的子系统卡片：序号头像 + 名称/账号 + 状态胶囊；整卡可点。"""

    clicked = Signal(int)
    double_clicked = Signal(int)
    menu_requested = Signal(int, object)

    def __init__(self, sub: core.Subsystem, sid: int | None, pid: int | None,
                 index: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.sub = sub
        self.sub_id = sub.id
        self.sid = sid
        self.pid = pid
        self.setObjectName("subCard")
        self.setProperty("selected", False)
        self.setFixedHeight(58)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._bar = QFrame(self)
        self._bar.setObjectName("accentBar")
        self._bar.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._bar.hide()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(13, 9, 11, 9)
        layout.setSpacing(10)

        self.avatar = QLabel(f"{index:02d}", self)
        self.avatar.setObjectName("subAvatar")
        self.avatar.setFixedSize(32, 32)
        self.avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)

        text_box = QVBoxLayout()
        text_box.setContentsMargins(0, 0, 0, 0)
        text_box.setSpacing(0)
        self.name_label = QLabel(sub.name, self)
        self.name_label.setObjectName("subName")
        self.sub_label = QLabel(f"账号 {sub.user}" if sub.user else "未设置账号", self)
        self.sub_label.setObjectName("subSub")
        text_box.addWidget(self.name_label)
        text_box.addWidget(self.sub_label)

        if sid is None:
            state_text, state_kind = "未登录", "idle"
        elif pid:
            state_text, state_kind = "运行中", "run"
        else:
            state_text, state_kind = "已登录", "accent"
        self.pill = Pill(state_text, state_kind, "sm", self)

        layout.addWidget(self.avatar)
        layout.addLayout(text_box)
        layout.addStretch(1)
        layout.addWidget(self.pill)

        for child in (self.avatar, self.name_label, self.sub_label, self.pill,
                      self.pill.dot, self.pill.text):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setToolTip(f"{sub.name} · 账号 {sub.user or '—'} · {state_text}")
        self.setAccessibleName(
            f"{sub.name}，账号 {sub.user or '未设置'}，{state_text}")

    def set_selected(self, selected: bool) -> None:
        if bool(self.property("selected")) == bool(selected):
            return
        self.setProperty("selected", bool(selected))
        self._bar.setVisible(bool(selected))
        _repolish_tree(self)

    def update_state(self, sub: core.Subsystem, sid: int | None, pid: int | None,
                     index: int) -> None:
        """原地更新卡片内容（不重建控件，避免闪烁与丢失 hover/交互）。"""
        self.sub = sub
        self.sid = sid
        self.pid = pid
        self.avatar.setText(f"{index:02d}")
        self.name_label.setText(sub.name)
        self.sub_label.setText(f"账号 {sub.user}" if sub.user else "未设置账号")
        if sid is None:
            state_text, state_kind = "未登录", "idle"
        elif pid:
            state_text, state_kind = "运行中", "run"
        else:
            state_text, state_kind = "已登录", "accent"
        self.pill.set_state(state_text, state_kind)
        self.setToolTip(f"{sub.name} · 账号 {sub.user or '—'} · {state_text}")
        self.setAccessibleName(
            f"{sub.name}，账号 {sub.user or '未设置'}，{state_text}")
        self.updateGeometry()

    def resizeEvent(self, event) -> None:  # noqa: N802（Qt 命名）
        super().resizeEvent(event)
        self._bar.setGeometry(0, 9, 3, max(0, self.height() - 18))
        self._bar.raise_()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.sub_id)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.menu_requested.emit(self.sub_id, event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.double_clicked.emit(self.sub_id)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter,
                           Qt.Key.Key_Space):
            self.clicked.emit(self.sub_id)
            event.accept()
            return
        super().keyPressEvent(event)


class Chip(QFrame):
    """信息条：标签 + 值。"""

    def __init__(self, label: str, value: str = "—", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("chip")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(48)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(0)
        self.label = QLabel(label, self)
        self.label.setObjectName("chipLabel")
        self.value = QLabel(value, self)
        self.value.setObjectName("chipValue")
        layout.addWidget(self.label)
        layout.addWidget(self.value)


class MonitorBadge(QWidget):
    """舞台空状态里的显示器图标块（52×52 圆角底 + 线性图标）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(52, 52)
        self._bg = THEMES[DEFAULT_THEME]["STAGE_ICON_BG"]
        self._fg = THEMES[DEFAULT_THEME]["STAGE_SUB"]

    def set_colors(self, background: str, foreground: str) -> None:
        self._bg = background
        self._fg = foreground
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(self._bg))
        painter.drawRoundedRect(QRectF(0, 0, 52, 52), 14, 14)
        painter.translate(14, 14)
        _paint_icon(painter, "monitor", self._fg, 24.0)
        painter.end()


class StageFrame(QFrame):
    """远程桌面舞台：深色底 + 网格；原生子窗口 / 覆盖窗口挂在这个 HWND 里。

    舞台保持直角：登录后嵌入的原生宿主 / 覆盖窗口本身是直角矩形，
    如果空舞台画圆角，登录前后的画面形状会突然变化。不要在这里恢复圆角，
    除非所有后端都能一致地裁剪（目前不裁剪，避免高 DPI 锯齿和后端差异）。
    """

    resized = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("stage")
        self.setMinimumHeight(260)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._stage = THEMES[DEFAULT_THEME]["STAGE"]
        self._border = THEMES[DEFAULT_THEME]["STAGE_BORDER"]
        self._grid = THEMES[DEFAULT_THEME]["STAGE_GRID"]
        self._plain = THEMES[DEFAULT_THEME]["BG"]
        self._compact = False

    def set_colors(self, stage: str, border: str, grid: str, plain_bg: str | None = None) -> None:
        self._stage, self._border, self._grid = stage, border, grid
        if plain_bg is not None:
            self._plain = plain_bg
        self.update()

    def set_compact(self, compact: bool) -> None:
        """缩略模式：不画深色底/网格，避免缩略时出现大片黑底。"""
        if self._compact != bool(compact):
            self._compact = bool(compact)
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if self._compact:
            # 缩略模式只保留页面底色（与主背景一致），不画黑底/网格/边框
            painter.fillRect(rect, QColor(self._plain))
            painter.end()
            return
        painter.fillRect(rect, QColor(self._stage))
        painter.save()
        painter.setClipRect(rect)
        pen = QPen(QColor(self._grid))
        pen.setWidthF(1.0)
        painter.setPen(pen)
        step = 44
        x = 0
        while x <= self.width():
            painter.drawLine(x, 0, x, self.height())
            x += step
        y = 0
        while y <= self.height():
            painter.drawLine(0, y, self.width(), y)
            y += step
        painter.restore()
        pen = QPen(QColor(self._border))
        pen.setWidthF(1.0)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect)
        painter.end()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.resized.emit()

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        self.resized.emit()


class StageHost(QWidget):
    """舞台容器：按子系统分辨率比例把 StageFrame 居中放进可用区域。

    舞台（画面区）始终保持子系统预设分辨率的宽高比，画面只做等比缩放、不会被拉伸；
    多出来的空间就是页面背景（不是黑边）。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._aspect = 16.0 / 9.0
        self.stage = StageFrame(self)

    def set_aspect(self, width: int, height: int) -> None:
        try:
            aspect = float(width) / float(height)
        except (TypeError, ValueError, ZeroDivisionError):
            aspect = 16.0 / 9.0
        if aspect <= 0.1 or aspect > 8.0:
            aspect = 16.0 / 9.0
        self._aspect = aspect
        self._layout_stage()

    def _layout_stage(self) -> None:
        w, h = self.width(), self.height()
        if w <= 0 or h <= 0:
            return
        if w / h > self._aspect:
            sh = h
            sw = int(round(h * self._aspect))
        else:
            sw = w
            sh = int(round(w / self._aspect))
        sw = max(1, min(w, sw))
        sh = max(1, min(h, sh))
        x = (w - sw) // 2
        y = (h - sh) // 2
        self.stage.setGeometry(x, y, sw, sh)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._layout_stage()


class _CheckBox(QCheckBox):
    """自定义勾选框：QSS 画方框，这里补一个白色对勾。"""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not self.isChecked():
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        rect = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)
        if rect.width() < 8 or rect.height() < 8:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor("#FFFFFF"))
        pen.setWidthF(1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
        path = QPainterPath()
        path.moveTo(x + w * 0.22, y + h * 0.52)
        path.lineTo(x + w * 0.42, y + h * 0.72)
        path.lineTo(x + w * 0.78, y + h * 0.28)
        painter.drawPath(path)
        painter.end()


class _ComboPopupList(QListWidget):
    """自定义下拉弹层里的列表（键盘上下/回车/Esc）。"""

    chosen = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("comboPopupList")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self.itemClicked.connect(lambda item: self.chosen.emit(self.row(item)))

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            row = self.currentRow()
            if row >= 0:
                self.chosen.emit(row)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            self.window().hide()
            event.accept()
            return
        super().keyPressEvent(event)


class _ComboPopup(QWidget):
    """不经过 QComboBoxPrivateContainer 的自定义圆角弹层。

    Qt 自带弹层由外层容器 + 内层 QListView 各画一次边框；主题 QSS 再给
    view 加圆角/内边距后，看起来就像两个下拉框叠在一起。这里整块用一只
    圆角 QFrame 画背景和边框，列表透明，彻底避免双层边框。
    """

    chosen = Signal(int)
    closed = Signal(bool)
    SHADOW_MARGIN = 18

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._choosing = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(self.SHADOW_MARGIN, self.SHADOW_MARGIN,
                                 self.SHADOW_MARGIN, self.SHADOW_MARGIN)
        outer.setSpacing(0)
        # 半透明顶层窗口自己不画 QSS 背景；把圆角底/边框画在子 frame 上，
        # 列表透明叠在里面，这样只有一层完整、干净的圆角。
        self.frame = QFrame(self)
        self.frame.setObjectName("comboPopup")
        self.frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.frame.setFrameShape(QFrame.Shape.NoFrame)
        shadow = QGraphicsDropShadowEffect(self.frame)
        shadow.setBlurRadius(24)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 80))
        self.frame.setGraphicsEffect(shadow)
        layout = QVBoxLayout(self.frame)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(0)
        self.list = _ComboPopupList(self.frame)
        layout.addWidget(self.list)
        outer.addWidget(self.frame)
        self.list.chosen.connect(self._on_chosen)

    def _on_chosen(self, row: int) -> None:
        self._choosing = True
        self.hide()
        self.chosen.emit(row)

    def hideEvent(self, event) -> None:  # noqa: N802
        choosing = self._choosing
        self._choosing = False
        super().hideEvent(event)
        self.closed.emit(choosing)

    def populate(self, texts: list[str], current: int, row_height: int,
                 visible_rows: int) -> None:
        self.list.clear()
        for text in texts:
            item = QListWidgetItem(text)
            item.setSizeHint(QSize(0, row_height))
            self.list.addItem(item)
        if 0 <= current < self.list.count():
            self.list.setCurrentRow(current)
        self.list.setFixedHeight(max(1, visible_rows) * row_height + 8)


class _ComboBox(QComboBox):
    """自定义下拉框：QSS 画外框，这里补一个跟随主题色的 V 形箭头，并使用
    自己的圆角弹层（不使用 Qt 自带 QComboBox 弹层）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._arrow_color = THEMES[DEFAULT_THEME]["MUTED"]
        self._popup: _ComboPopup | None = None
        self._last_popup_close = 0.0
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # 按键列表有 60+ 项，统一限制可见行数。
        self.setMaxVisibleItems(8)

    def set_arrow_color(self, color: str) -> None:
        self._arrow_color = color
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(self._arrow_color))
        pen.setWidthF(1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        x = self.width() - 17.0
        y = self.height() / 2.0 - 2.0
        path = QPainterPath()
        if self.property("open"):
            path.moveTo(x, y + 4.0)
            path.lineTo(x + 4.0, y)
            path.lineTo(x + 8.0, y + 4.0)
        else:
            path.moveTo(x, y)
            path.lineTo(x + 4.0, y + 4.0)
            path.lineTo(x + 8.0, y)
        painter.drawPath(path)
        painter.end()

    def _set_open(self, opened: bool) -> None:
        opened = bool(opened)
        if bool(self.property("open")) == opened:
            return
        self.setProperty("open", opened)
        _repolish_tree(self)
        self.update()

    def _ensure_popup(self) -> _ComboPopup:
        if self._popup is None:
            self._popup = _ComboPopup(self)
            self._popup.chosen.connect(self._on_popup_chosen)
            self._popup.closed.connect(self._on_popup_closed)
        return self._popup

    def _on_popup_chosen(self, row: int) -> None:
        if 0 <= row < self.count():
            self.setCurrentIndex(row)
        self.hidePopup()

    def _on_popup_closed(self, choosing: bool) -> None:
        self._set_open(False)
        if not choosing:
            # Qt.Popup 会在外部点击时先自己收起；如果这次点击又落到下拉框上，
            # QComboBox 可能立刻重新 showPopup()。用短暂时间窗吃掉这次重开，
            # 否则“再次点击同一位置”看起来永远关不掉。
            self._last_popup_close = time.monotonic()

    def showPopup(self) -> None:  # noqa: N802
        if self.count() <= 0:
            return
        popup = self._ensure_popup()
        if popup.isVisible():
            self.hidePopup()
            return
        if time.monotonic() - self._last_popup_close < 0.2:
            return
        row_height = max(34, self.fontMetrics().height() + 18)
        max_rows = max(1, int(self.maxVisibleItems()))
        visible_rows = min(self.count(), max_rows)
        texts = [self.itemText(index) for index in range(self.count())]
        popup.populate(texts, self.currentIndex(), row_height, visible_rows)
        text_width = max((self.fontMetrics().horizontalAdvance(text)
                          for text in texts), default=0)
        extra = 28 + (16 if self.count() > max_rows else 0)
        width = min(560, max(self.width(), text_width + extra))
        margin = popup.SHADOW_MARGIN
        popup.setFixedWidth(width + margin * 2)
        popup.adjustSize()

        anchor = self.mapToGlobal(QPoint(0, self.height()))
        screen = self.screen() or QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        frame_height = popup.height() - margin * 2
        x, y = anchor.x(), anchor.y() + 2
        if available is not None:
            if y + frame_height > available.bottom() + 1:
                y = self.mapToGlobal(QPoint(0, 0)).y() - frame_height - 2
            if x + width > available.right() + 1:
                x = available.right() + 1 - width
            x = max(available.left(), x)
        popup.move(x - margin, y - margin)
        popup.show()
        popup.raise_()
        popup.list.setFocus(Qt.FocusReason.PopupFocusReason)
        self._set_open(True)

    def hidePopup(self) -> None:  # noqa: N802
        if self._popup is not None and self._popup.isVisible():
            self._popup.hide()
        self._set_open(False)


# ---------------------------------------------------------------- 日志

class GuiLog:
    """界面日志：同时写窗口和落盘文件（出问题时能事后查）。"""

    def __init__(self, sink) -> None:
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


# ---------------------------------------------------------------- 热键解析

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
    "CapsLock": 0x14, "PrintScreen": 0x2C,
    "↑": 0x26, "↓": 0x28, "←": 0x25, "→": 0x27,
    "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
    "Insert": 0x2D, "Delete": 0x2E,
})
_VK_NAMES = {value: name for name, value in KEYS.items()}


def vk_name(vk: int) -> str:
    try:
        return _VK_NAMES.get(int(vk), f"VK({int(vk)})")
    except (TypeError, ValueError):
        return f"VK({vk})"


def vk_from_name(text: str) -> int | None:
    text = str(text or "").strip()
    if text in KEYS:
        return KEYS[text]
    match = re.fullmatch(r"VK\((\d+)\)", text)
    if match:
        value = int(match.group(1))
        if 1 <= value <= 254:
            return value
    return None

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000


def parse_hotkey(text: str) -> tuple[int, int]:
    """解析配置里的热键字符串（如 "Ctrl+F9"），返回 (mods, vk)。"""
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
            parsed = vk_from_name(part)
            if parsed is not None:
                vk = parsed
            else:
                vk = KEYS.get(part.upper(), vk)
    return mods, vk


def key_display(vk: int) -> str:
    for name, value in KEYS.items():
        if value == vk:
            return name
    return "F9"


def _is_admin() -> bool:
    return win32.is_admin()


# ---------------------------------------------------------------- 应用 / 异常兜底

_ACTIVE_APP: "App | None" = None


def _report_ui_exception(exc: BaseException) -> None:
    """把 Qt 回调里未捕获的异常写进日志（窗口化程序会丢弃 stderr）。"""
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        if _ACTIVE_APP is not None:
            _ACTIVE_APP.log.error("界面回调异常：\n" + text)
        else:
            sys.stderr.write(text)
    except Exception:  # noqa: BLE001
        pass


def _excepthook(exc_type, exc, tb) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    try:
        if _ACTIVE_APP is not None:
            _ACTIVE_APP.log.error("界面回调异常：\n" + text)
        else:
            sys.stderr.write(text)
    except Exception:  # noqa: BLE001
        pass


class _QtApplication(QApplication):
    """捕获事件处理里的 Python 异常，避免 PySide6 直接终止进程。"""

    def notify(self, receiver, event) -> bool:  # noqa: N802
        try:
            return super().notify(receiver, event)
        except Exception as exc:  # noqa: BLE001
            _report_ui_exception(exc)
            return False


def create_application(argv: list[str] | None = None) -> QApplication:
    """创建（或复用）QApplication：Fusion 风格 + 统一字体。"""
    app = QApplication.instance()
    if app is None:
        app = _QtApplication([sys.argv[0]] if argv is None else list(argv))
    app.setApplicationName("RdpDeck")
    app.setApplicationDisplayName("RdpDeck")
    app.setStyle("Fusion")
    app.setFont(_ui_font())
    return app


_LOG_LINE_RE = re.compile(
    r"^(\d{2}:\d{2}:\d{2}) \[(信息|成功|警告|错误)\] (.*)$", re.DOTALL)


class App(QMainWindow):
    """RdpDeck 主窗口（PySide6 版，逻辑与 gui.App 对齐）。"""

    bg_ready = Signal()

    def __init__(self, preview: bool = False) -> None:
        super().__init__()
        self._preview = bool(preview)
        self._closing = False
        self._skip_close_handler = False
        self._relaunching = False
        self._admin = _is_admin()
        self.setWindowTitle(APP_TITLE)
        if self._preview:
            self.resize(1280, 800)
            self.setMinimumSize(1060, 660)
        else:
            _fit_window_size(self, 1280, 800, min_width=1000, min_height=620,
                             margin=32)

        self.cfg = core.Config.load()
        theme = self.cfg.ui_theme if self.cfg.ui_theme in THEMES else DEFAULT_THEME
        self._theme = theme
        self._pal = palette(theme)

        self.log_queue: queue.Queue[str] = queue.Queue()
        # 后台任务完成回调统一走队列 + Qt 信号：工作线程**不能**直接碰 Qt 控件。
        self._bg_results: queue.Queue = queue.Queue()
        self._scan_started = 0.0
        self._scan_token = 0
        self.log = GuiLog(self.log_queue.put)
        self._scanning = False
        self._preview_busy = False
        self._connecting = False
        self._preview_img = None            # 兼容旧字段名；Qt 下存 QPixmap
        self._embedded = None
        self._backend = None                # 当前**显示**的后端实例（None = 没显示）
        self._backend_sub_id = 0            # 当前显示的是哪个子系统
        self._sessions: dict[int, object] = {}   # 各子系统的活动会话（可同时存在多个）
        # 覆盖窗口后端（FreeRDP）的会话；接口和 NativeHostBackend 不同（没有
        # stats/set_input_mode），所以单独登记，退出/切换/注销时一起清理。
        self._overlay_sessions: dict[int, object] = {}
        self._fps: dict[int, tuple[int, float]] = {}
        self._fps_hist: dict[int, list] = {}
        self._fps_logged: dict[int, float] = {}
        self._fps_last: dict[int, float] = {}    # 最近一次算出的帧率（给信息条用）
        self._sessions_cache: list = []
        self._sessions_at = 0.0
        self._connect_cooldown_until = 0.0
        self._recovery_tried = False
        self._waiting_recovery = False
        self._preflight_busy = False
        self.preview_on = not self._preview     # tk.BooleanVar → 普通 bool
        self._rows: dict[int, tuple[core.Subsystem, int | None, int | None]] = {}
        self._selected_id: int | None = None
        self._detail_on = False              # 「详细数据」面板是否显示（独立于缩略）
        self._cards: dict[int, SubsystemCard] = {}
        self._log_lines: list[tuple[str, str, str]] = []
        self._preview_for: int | None = None
        self._preview_pixmap: QPixmap | None = None
        self._preview_note: str | None = None   # 抓帧失败等临时提示（"暂无画面"）
        self.hint_text = ""
        self._icon_specs: list[tuple[QWidget, str, str, int]] = []
        self._logo_label: QLabel | None = None
        self._hotkey_timer: QTimer | None = None
        self._log_timer: QTimer | None = None
        self._auto_timer: QTimer | None = None
        self._info_timer: QTimer | None = None
        self._preview_timer: QTimer | None = None
        self._embed_timer: QTimer | None = None
        self._init_hotkey_state()

        self._build()
        self.log_dialog = _LogDialog(self)
        self.log_text = self.log_dialog.log_text
        self._busy_overlay = _BusyOverlay(self)
        self._busy_active = False
        self._apply_theme()
        self._update_buttons()      # 初始按钮/空状态（未选子系统）
        self.bg_ready.connect(self._drain_bg)

        if self._preview:
            # 离线预览：不注册全局热键、不清理计划任务、不扫真实会话；
            # 演示数据由 tools/render_qt_preview.py 注入。
            self._set_status("就绪")
            self._set_env("")
            return

        self._normalize_clients()
        self._start_timers()
        self.refresh_env()
        self.refresh_list()
        self._install_hotkey()

        if not self._admin:
            self.log.warn("当前不是管理员：登录 / 退出登录 会失败。"
                          "点右上角「以管理员重启」（会弹 UAC），或用管理员终端运行 python entry.py")
        else:
            self.log.info("已以管理员身份运行")

        # 启动自检：放到后台（wevtutil/sc 不能在 UI 线程同步跑，否则首屏卡顿）
        self._startup_preflight()

        # 清理离线账号遗留的加载任务（放到后台，避免拖慢启动）
        self._run_bg(lambda: launcher.cleanup_offline_tasks(self.log))

    # ---------------------------------------------------------------- 构建界面

    def _register_icon(self, widget: QWidget, name: str, color_role: str,
                       size: int = 14) -> None:
        self._icon_specs.append((widget, name, color_role, size))
        widget.setIcon(_icon(name, self._pal.get(color_role, self._pal["MUTED"]), size))

    def _button(self, text: str, object_name: str, icon_name: str | None = None,
                color_role: str = "TEXT", icon_size: int = 14,
                parent: QWidget | None = None) -> QPushButton:
        button = QPushButton(text, parent if parent is not None else self)
        button.setObjectName(object_name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        if icon_name:
            button.setIconSize(QSize(icon_size, icon_size))
            self._register_icon(button, icon_name, color_role, icon_size)
        return button

    @staticmethod
    def _letter_spacing(label: QLabel, value: float) -> None:
        try:
            font = label.font()
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, value)
            label.setFont(font)
        except Exception:  # noqa: BLE001
            pass

    def _build(self) -> None:
        root = QWidget(self)
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_sidebar())
        outer.addWidget(self._build_main(), 1)

    def _build_sidebar(self) -> QFrame:
        side = QFrame(self)
        side.setObjectName("sidebar")
        side.setFixedWidth(272)
        v = QVBoxLayout(side)
        v.setContentsMargins(14, 18, 14, 14)
        v.setSpacing(0)

        # ---- 品牌
        brand = QWidget(side)
        bh = QHBoxLayout(brand)
        bh.setContentsMargins(6, 0, 6, 14)
        bh.setSpacing(10)
        self._logo_label = QLabel(brand)
        self._logo_label.setObjectName("logo")
        self._logo_label.setFixedSize(34, 34)
        self._logo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._logo_label.setPixmap(_icon("monitor", "#FFFFFF", 18).pixmap(QSize(18, 18)))
        brand_texts = QVBoxLayout()
        brand_texts.setContentsMargins(0, 0, 0, 0)
        brand_texts.setSpacing(0)
        brand_name = QLabel("RdpDeck", brand)
        brand_name.setObjectName("brandName")
        brand_sub = QLabel("多会话远程桌面管理", brand)
        brand_sub.setObjectName("brandSub")
        brand_texts.addWidget(brand_name)
        brand_texts.addWidget(brand_sub)
        bh.addWidget(self._logo_label)
        bh.addLayout(brand_texts)
        bh.addStretch(1)
        v.addWidget(brand)

        # ---- 管理员徽标
        badge_row = QWidget(side)
        brh = QHBoxLayout(badge_row)
        brh.setContentsMargins(6, 0, 6, 14)
        brh.setSpacing(0)
        if self._admin:
            self.admin_pill = Pill("管理员", "run", "lg", badge_row)
            self.admin_pill.setToolTip("当前以管理员身份运行")
        else:
            self.admin_pill = Pill("非管理员", "warn", "lg", badge_row)
        self.admin_pill.setToolTip("当前不是管理员：登录 / 退出登录会失败")
        brh.addWidget(self.admin_pill)
        brh.addStretch(1)
        v.addWidget(badge_row)

        # ---- 子系统标题 + 计数
        section = QWidget(side)
        sh = QHBoxLayout(section)
        sh.setContentsMargins(6, 4, 6, 8)
        sh.setSpacing(6)
        section_title = QLabel("子系统", section)
        section_title.setObjectName("sectionTitle")
        self._letter_spacing(section_title, 0.6)
        self._count_badge = QLabel("0", section)
        self._count_badge.setObjectName("countBadge")
        self._count_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sh.addWidget(section_title)
        sh.addStretch(1)
        sh.addWidget(self._count_badge)
        v.addWidget(section)

        # ---- 子系统卡片列表
        scroll = QScrollArea(side)
        scroll.setObjectName("subScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        inner = QWidget()
        inner.setObjectName("subScrollInner")
        self._list_layout = QVBoxLayout(inner)
        self._list_layout.setContentsMargins(2, 2, 2, 2)
        self._list_layout.setSpacing(6)
        self._list_empty = QLabel(
            "还没有子系统\n点下方「添加子系统」", inner)
        self._list_empty.setObjectName("sidebarEmpty")
        self._list_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._list_empty.setWordWrap(True)
        self._list_empty.hide()
        self._list_layout.addStretch(1)
        scroll.setWidget(inner)
        self._list_scroll = scroll
        self._list_inner = inner
        v.addWidget(scroll, 1)

        # ---- 底部操作
        self.add_button = self._button("添加子系统", "addButton", "plus", "ACCENT", 14)
        self.add_button.clicked.connect(self.on_add)
        v.addWidget(self.add_button)
        v.addSpacing(6)

        foot = QWidget(side)
        fh = QHBoxLayout(foot)
        fh.setContentsMargins(0, 0, 0, 0)
        fh.setSpacing(6)
        self.settings_button = self._button("设置", "ghostButton", "gear", "MUTED", 13)
        self.help_button = self._button("帮助", "ghostButton", "help", "MUTED", 13)
        self.settings_button.clicked.connect(self.on_settings)
        self.help_button.clicked.connect(self.show_help)
        fh.addWidget(self.settings_button, 1)
        fh.addWidget(self.help_button, 1)
        v.addWidget(foot)
        return side

    def _build_main(self) -> QFrame:
        main = QFrame(self)
        main.setObjectName("main")
        v = QVBoxLayout(main)
        v.setContentsMargins(20, 18, 20, 12)
        v.setSpacing(0)
        self.buttons: dict[str, QPushButton] = {}
        self.relaunch_button: QPushButton | None = None

        # ---- 顶栏：标题 / 账号 / 状态 + 登录 / 退出登录
        top = QWidget(main)
        th = QHBoxLayout(top)
        th.setContentsMargins(0, 0, 0, 0)
        th.setSpacing(8)
        title_box = QHBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(10)
        self.workspace_title = QLabel("未选择子系统", top)
        self.workspace_title.setObjectName("pageTitle")
        self.workspace_sub = QLabel("在左侧选一个子系统", top)
        self.workspace_sub.setObjectName("pageSub")
        self.top_pill = Pill("未选择", "idle", "lg", top)
        title_box.addWidget(self.workspace_title)
        title_box.addWidget(self.workspace_sub)
        title_box.addWidget(self.top_pill)
        th.addLayout(title_box)
        th.addStretch(1)

        if not self._admin:
            self.relaunch_button = self._button("以管理员重启", "btnWarn", None)
            self.relaunch_button.setToolTip("重新以管理员身份启动（会弹 UAC）；重启前会先优雅断开画面")
            self.relaunch_button.clicked.connect(self._relaunch_admin)
            th.addWidget(self.relaunch_button)

        login = self._button("登录", "btnPrimary", "play", "WHITE", 13)
        login.setToolTip("为选中的账号建立桌面（需要管理员权限）")
        login.clicked.connect(self.on_connect)
        logoff = self._button("退出登录", "btnDanger", "logout", "DANGER", 13)
        logoff.setToolTip("关闭该子系统的桌面（注销或断开，取决于设置）")
        logoff.clicked.connect(self.on_logoff)
        self.buttons["login"] = login
        self.buttons["logoff"] = logoff
        th.addWidget(login)
        th.addWidget(logoff)
        v.addWidget(top)
        v.addSpacing(12)

        # ---- 工具栏
        bar = QWidget(main)
        bh = QHBoxLayout(bar)
        bh.setContentsMargins(0, 0, 0, 0)
        bh.setSpacing(8)
        compact = self._button("显示缩略", "toolButton", "thumb", "TEXT", 13)
        compact.setToolTip("切换完整画面 / 缩略视图（缩略时右侧显示信息面板）")
        compact.clicked.connect(self.toggle_compact)
        more = self._button("", "moreButton", "more", "MUTED", 16)
        more.setFixedSize(35, 35)
        more.setToolTip("更多操作：详细数据 / 模拟点击 / 截图 / 改密码 / 删除")
        more.setAccessibleName("更多操作")
        more.clicked.connect(self._show_more_menu)
        for key, button in (("compact", compact), ("more", more)):
            self.buttons[key] = button
        self.script_bar = _ScriptBar(self)
        bh.addWidget(compact)
        bh.addWidget(self.script_bar)
        bh.addWidget(more)
        bh.addStretch(1)
        capture = self._button("接管鼠标", "captureButton")
        capture.setToolTip(f"接管 / 释放鼠标（与热键 {self.cfg.hotkey} 等效）")
        capture.clicked.connect(self.toggle_mouse)
        self.buttons["capture"] = capture
        bh.addWidget(capture)
        v.addWidget(bar)
        v.addSpacing(12)

        # ---- 舞台（远程桌面画面）：按子系统分辨率比例居中，等比缩放不拉伸
        self.stage_host = StageHost(main)
        self.stage = self.stage_host.stage
        self.stage.resized.connect(self._on_stage_resized)
        v.addWidget(self.stage_host, 1)
        self._build_stage_overlays()
        self._build_info_panel()

        # ---- 信息条
        v.addSpacing(12)
        chips = QWidget(main)
        ch = QHBoxLayout(chips)
        ch.setContentsMargins(0, 0, 0, 0)
        ch.setSpacing(8)
        self.chip_session = Chip("会话", "—", chips)
        self.chip_resolution = Chip("分辨率", "—", chips)
        self.chip_fps = Chip("画面帧率", "—", chips)
        self.chip_program = Chip("程序", "—", chips)
        for chip in (self.chip_session, self.chip_resolution, self.chip_fps, self.chip_program):
            ch.addWidget(chip, 1)
        self._chips = {
            "session": self.chip_session,
            "resolution": self.chip_resolution,
            "fps": self.chip_fps,
            "program": self.chip_program,
        }
        v.addWidget(chips)

        # ---- 底部状态行（环境检测 + 操作状态；对应旧界面底部状态栏）
        v.addSpacing(6)
        foot = QWidget(main)
        fh = QHBoxLayout(foot)
        fh.setContentsMargins(0, 0, 0, 0)
        fh.setSpacing(8)
        self.status_label = QLabel("就绪", foot)
        self.status_label.setObjectName("statusLabel")
        self.env_label = QLabel("", foot)
        self.env_label.setObjectName("envLabel")
        self.env_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.log_button = QPushButton("日志", main)
        self.log_button.setObjectName("smallButton")
        self.log_button.setToolTip("查看运行日志")
        self.log_button.setAccessibleName("查看运行日志")
        self.log_button.clicked.connect(self.show_log)
        fh.addWidget(self.status_label)
        fh.addStretch(1)
        fh.addWidget(self.env_label)
        fh.addWidget(self.log_button)
        v.addWidget(foot)
        return main

    def _build_stage_overlays(self) -> None:
        stage = self.stage

        # 左上角：会话 / 分辨率 / 色深
        tags = QWidget(stage)
        tags.setObjectName("stageTags")
        th = QHBoxLayout(tags)
        th.setContentsMargins(0, 0, 0, 0)
        th.setSpacing(6)
        self._tag_session = QLabel("会话 —", tags)
        self._tag_session.setObjectName("stageTag")
        self._tag_resolution = QLabel("分辨率 —", tags)
        self._tag_resolution.setObjectName("stageTag")
        self._tag_bpp = QLabel("色深 —", tags)
        self._tag_bpp.setObjectName("stageTag")
        for label in (self._tag_session, self._tag_resolution, self._tag_bpp):
            th.addWidget(label)
        tags.adjustSize()
        self._stage_tags = tags

        # 右下角：热键提示
        hint = QFrame(stage)
        hint.setObjectName("stageHint")
        hl = QHBoxLayout(hint)
        hl.setContentsMargins(9, 4, 9, 4)
        hl.setSpacing(5)
        self._hint_prefix = QLabel("按", hint)
        self._hint_prefix.setObjectName("stageHintText")
        self._hint_kbd = QLabel(self.cfg.hotkey, hint)
        self._hint_kbd.setObjectName("stageKbd")
        self._hint_kbd.setFont(_mono_font(11))
        self._hint_kbd.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._hint_suffix = QLabel("接管 / 释放鼠标", hint)
        self._hint_suffix.setObjectName("stageHintText")
        hl.addWidget(self._hint_prefix)
        hl.addWidget(self._hint_kbd)
        hl.addWidget(self._hint_suffix)
        hint.adjustSize()
        self._stage_hint = hint

        # 中央：空状态 / 画面预览
        empty = QWidget(stage)
        empty.setObjectName("stageEmpty")
        ev = QVBoxLayout(empty)
        ev.setContentsMargins(0, 0, 0, 0)
        ev.setSpacing(0)
        self._empty_icon = MonitorBadge(empty)
        self.preview_image = QLabel(empty)
        self.preview_image.setObjectName("previewImage")
        self.preview_image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_image.hide()
        self._empty_title = QLabel("远程桌面画面", empty)
        self._empty_title.setObjectName("stageTitle")
        self._empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_sub = QLabel("在左侧选一个子系统 → 点「登录」", empty)
        self._empty_sub.setObjectName("stageSub")
        self._empty_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_sub.setWordWrap(True)
        ev.addWidget(self._empty_icon, 0, Qt.AlignmentFlag.AlignHCenter)
        ev.addWidget(self.preview_image, 0, Qt.AlignmentFlag.AlignHCenter)
        ev.addSpacing(12)
        ev.addWidget(self._empty_title)
        ev.addSpacing(4)
        ev.addWidget(self._empty_sub)
        self._empty_state = empty
        # gui.py 的 preview_label（preview_label.pack / pack_forget）在 Qt 里
        # 对应整个空状态/预览区：_empty_state.setVisible(...) 就是它的显隐。
        self.preview_label = empty
        self._empty_state.setFixedWidth(480)

        for widget in (tags, hint, empty):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def _build_info_panel(self) -> None:
        panel = QFrame(self.stage)
        panel.setObjectName("infoPanel")
        panel.hide()
        v = QVBoxLayout(panel)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(6)
        title = QLabel("子系统信息", panel)
        title.setObjectName("infoTitle")
        v.addWidget(title)
        self.info_vars: dict[str, QLabel] = {}
        rows = [
            ("name", "子系统"), ("account", "账号"),
            ("session", "会话"), ("connect", "连接"),
            ("process", "监控进程"), ("memory", "内存占用"),
            ("frames", "画面"), ("reserved", "预留"),
        ]
        for key, label in rows:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            key_label = QLabel(label, panel)
            key_label.setObjectName("infoKey")
            key_label.setFixedWidth(64)
            value = QLabel("—", panel)
            value.setObjectName("infoVal")
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.info_vars[key] = value
            row.addWidget(key_label, 0, Qt.AlignmentFlag.AlignTop)
            row.addWidget(value, 1)
            v.addLayout(row)
        separator = QFrame(panel)
        separator.setObjectName("infoSep")
        separator.setFixedHeight(1)
        v.addWidget(separator)
        note = QLabel("（这里预留给后续功能：延迟、CPU 占用、帧率曲线、自动重启等）", panel)
        note.setObjectName("infoNote")
        note.setWordWrap(True)
        v.addWidget(note)
        v.addStretch(1)
        self.info_frame = panel
        self.info_visible = False

    # ---------------------------------------------------------------- 主题

    def set_theme(self, key: str, persist: bool = False) -> None:
        """切换主题：a=浅色墨蓝，c=深色暗夜；QSS 立即重新应用。"""
        key = key if key in THEMES else DEFAULT_THEME
        self._theme = key
        self.cfg.ui_theme = key
        self._apply_theme()
        if persist:
            self._save_cfg()

    def _apply_theme(self) -> None:
        self._pal = palette(self._theme)
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(build_qss(self._pal))
            app.setWindowIcon(_app_icon(self._pal["LOGO"]))
        self.stage.set_colors(self._pal["STAGE"], self._pal["STAGE_BORDER"], self._pal["STAGE_GRID"], self._pal["BG"])
        self._empty_icon.set_colors(self._pal["STAGE_ICON_BG"], self._pal["STAGE_SUB"])
        self._refresh_icons()
        self._render_logs()
        if hasattr(self, "script_bar"):
            self.script_bar.refresh_theme()
        for widget in QApplication.allWidgets():
            if isinstance(widget, _ComboBox):
                widget.set_arrow_color(self._pal["MUTED"])

    def _refresh_icons(self) -> None:
        for widget, name, role, size in list(self._icon_specs):
            try:
                widget.setIcon(_icon(name, self._pal.get(role, self._pal["MUTED"]), size))
            except RuntimeError:
                pass
        if self._logo_label is not None:
            self._logo_label.setPixmap(_icon("monitor", "#FFFFFF", 18).pixmap(QSize(18, 18)))

    # ---------------------------------------------------------------- 日志 / 状态

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def _set_env(self, text: str) -> None:
        self.env_label.setText(text)

    def _log_html(self, ts: str, level: str, message: str) -> str:
        colors = {
            "成功": self._pal["OK"],
            "警告": self._pal["WARN"],
            "错误": self._pal["DANGER"],
            "信息": self._pal["ACCENT"],
        }
        color = colors.get(level, self._pal["MUTED"])
        body = html.escape(message).replace("\n", "<br>")
        parts: list[str] = []
        if ts:
            parts.append(f'<span style="color:{self._pal["MUTED"]};">{html.escape(ts)}</span>')
        parts.append(f'<span style="color:{color}; font-weight:700;">{html.escape(level)}</span>')
        parts.append(f'<span style="color:{self._pal["MUTED"]};">{body}</span>')
        return "&nbsp;&nbsp;".join(parts)

    def _insert_log_html(self, html_text: str, new_block: bool) -> None:
        cursor = self.log_text.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if new_block:
            cursor.insertBlock()
        # 固定行高 19px（≈ 11px × 1.75），与设计稿的日志行距一致
        block_format = QTextBlockFormat()
        block_format.setLineHeight(19.0, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
        cursor.setBlockFormat(block_format)
        cursor.insertHtml(html_text)
        self.log_text.setTextCursor(cursor)
        self.log_text.ensureCursorVisible()

    def _append_log_line(self, ts: str, level: str, message: str) -> None:
        self._log_lines.append((ts, level, message))
        if len(self._log_lines) > 1000:
            self._log_lines = self._log_lines[-1000:]
            self._render_logs()
            return
        self._insert_log_html(self._log_html(ts, level, message), len(self._log_lines) > 1)

    def _render_logs(self) -> None:
        if not hasattr(self, "log_text"):
            return
        self.log_text.clear()
        for index, (ts, level, message) in enumerate(self._log_lines):
            self._insert_log_html(self._log_html(ts, level, message), index > 0)

    def _clear_log_display(self) -> None:
        self._log_lines.clear()
        self.log_text.clear()

    def show_log(self) -> None:
        if not hasattr(self, "log_dialog"):
            return
        self.log_dialog.show()
        self.log_dialog.raise_()
        self.log_dialog.activateWindow()

    def _progress_begin(self, title: str, step: str = "") -> None:
        if not hasattr(self, "_busy_overlay"):
            return
        self._busy_active = True
        self._busy_overlay.show_busy(title, step)

    def _progress_step(self, step: str) -> None:
        if getattr(self, "_busy_active", False):
            self._busy_overlay.set_step(step)

    def _progress_end(self) -> None:
        self._busy_active = False
        if hasattr(self, "_busy_overlay"):
            self._busy_overlay.hide_busy()

    def _poll_log(self) -> None:
        try:
            while True:
                line = self.log_queue.get_nowait()
                match = _LOG_LINE_RE.match(line)
                if match:
                    self._append_log_line(match.group(1), match.group(2), match.group(3))
                else:
                    self._append_log_line("", "信息", line)
        except queue.Empty:
            pass
        except Exception as exc:  # noqa: BLE001
            self._report_exception(exc)

    def report_callback_exception(self, exc, val, tb) -> None:
        """把界面回调里的异常写进日志（兼容旧接口；Qt 侧见 _report_exception）。"""
        text = "".join(traceback.format_exception(exc, val, tb))
        try:
            self.log.error("界面回调异常：\n" + text)
        except Exception:  # noqa: BLE001
            pass

    def _report_exception(self, exc: BaseException) -> None:
        text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        try:
            self.log.error("界面回调异常：\n" + text)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- 后台任务

    def _run_bg(self, work, done=None) -> None:
        def runner():
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001
                self.log.error(f"{exc}")
                result = None
            if done:
                # 工作线程只入队 + 发信号（Qt 自动排队到主线程），不直接碰控件。
                self._bg_results.put((done, result))
                try:
                    self.bg_ready.emit()
                except RuntimeError:
                    pass

        threading.Thread(target=runner, daemon=True).start()

    def _drain_bg(self) -> None:
        """主线程消费后台任务结果（槽函数，由 bg_ready 排队触发）。"""
        if self._closing:
            return
        try:
            while True:
                callback, result = self._bg_results.get_nowait()
                try:
                    callback(result)
                except Exception as exc:  # noqa: BLE001
                    self.log.error(f"界面更新失败：{exc}")
        except queue.Empty:
            pass

    # ---------------------------------------------------------------- 定时器

    def _start_timers(self) -> None:
        def make(interval: int, slot) -> QTimer:
            timer = QTimer(self)
            timer.setInterval(interval)
            timer.timeout.connect(slot)
            timer.start()
            return timer

        self._log_timer = make(120, self._poll_log)
        self._auto_timer = make(3000, self._auto_refresh)
        self._info_timer = make(1500, self._info_tick)
        self._preview_timer = make(2000, self._preview_tick)
        self._embed_timer = make(1000, self._embed_tick)

    def _stop_timers(self) -> None:
        for name in ("_log_timer", "_auto_timer", "_info_timer", "_preview_timer",
                     "_embed_timer", "_hotkey_timer"):
            timer = getattr(self, name, None)
            if timer is not None:
                try:
                    timer.stop()
                except RuntimeError:
                    pass

    def _auto_refresh(self) -> None:
        try:
            self.refresh_list()
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"刷新列表失败：{exc}")

    def _info_tick(self) -> None:
        try:
            self._refresh_info()
        except Exception:  # noqa: BLE001
            pass

    def _preview_tick(self) -> None:
        try:
            self.refresh_preview()
        except Exception as exc:  # noqa: BLE001
            self.log.error(f"刷新预览失败：{exc}")

    # ---------------------------------------------------------------- 热键

    def _init_hotkey_state(self) -> None:
        self._hotkey_queue: queue.Queue[int] = queue.Queue()
        self._captured = False            # 鼠标是否接管在当前画面里
        self._capture_points: dict[int, tuple[int, int, int]] = {}
        self._capture_pending = False     # 正在读取子系统光标（接管前置动作）
        self._capture_gen = 0
        # 生命周期串行锁：同一时刻只允许一个"连接/拆除"动作。
        self._lifecycle_busy: str | None = None
        self._not_ready: set = set()      # 正在初始化、尚未就绪的会话 id（禁止此时拆除）
        self._hotkey_pending = False      # 连接期间被推迟的热键重注册
        self._hotkey_defer_logged = False
        self._hotkey_ready = False
        self._hotkey_logged = False
        self._hotkey_tid = None
        self._hotkey_thread = None
        self._hotkey_applied = None
        self._hotkey_starting = None
        self._hotkey_gen = 0

    def _install_hotkey(self) -> None:
        """全局热键：收回 / 交还子系统鼠标（组合键可配置）。"""
        self._apply_hotkey()
        self._hotkey_timer = QTimer(self)
        self._hotkey_timer.setInterval(120)
        self._hotkey_timer.timeout.connect(self._poll_hotkey)
        self._hotkey_timer.start()

    def _poll_hotkey(self) -> None:
        if self._hotkey_ready and not self._hotkey_logged:
            self._hotkey_logged = True
            self.log.info(f"热键已启用：{self.cfg.hotkey} 收回 / 交还子系统鼠标")
        try:
            while True:
                self._hotkey_queue.get_nowait()
                if not self._hotkey_allowed():
                    # 初始化窗口保护：连接/拆除期间不响应接管热键
                    if not self._hotkey_defer_logged:
                        self._hotkey_defer_logged = True
                        self.log.info("连接/拆除进行中，热键暂不生效（保护会话初始化窗口）")
                    continue
                self._hotkey_defer_logged = False
                self.toggle_mouse()
        except queue.Empty:
            pass
        except Exception as exc:  # noqa: BLE001
            self._report_exception(exc)

    def _apply_hotkey(self) -> None:
        self._refresh_hotkey_labels()
        if self._preview:
            return
        # 初始化窗口保护：连接/拆除期间不重启热键线程
        if getattr(self, "_connecting", False) or getattr(self, "_lifecycle_busy", None):
            self._hotkey_pending = True
            return
        mods, vk = parse_hotkey(self.cfg.hotkey)
        # 热键没变就不重建线程：避免保存设置时反复启停热键线程
        target = (mods, vk)
        if target == self._hotkey_applied or target == self._hotkey_starting:
            return
        self._hotkey_starting = target
        self._hotkey_logged = False
        self._hotkey_gen += 1
        gen = self._hotkey_gen
        combo = self.cfg.hotkey
        # 必须先等旧线程真正退出（它会 UnregisterHotKey），否则新线程的
        # RegisterHotKey 会因"热键已被占用"失败，且旧实现已把 applied 更新成
        # 新值，之后永远不会再重试——热键就永久失效了。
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
            # 只有真正注册成功才算"已应用"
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

    def _refresh_hotkey_labels(self) -> None:
        """热键文本更新后同步舞台提示和接管按钮的说明。"""
        capture = getattr(self, "buttons", {}).get("capture")
        if capture is not None:
            capture.setToolTip(
                f"接管 / 释放鼠标（与热键 {self.cfg.hotkey} 等效）")
        hint_kbd = getattr(self, "_hint_kbd", None)
        if hint_kbd is not None:
            hint_kbd.setText(self.cfg.hotkey)
            self._stage_hint.adjustSize()
            self._position_stage_overlays()

    def _lifecycle_begin(self, what: str) -> bool:
        """生命周期串行锁：同一时刻只允许一个连接/拆除动作。"""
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

    # ---------------------------------------------------------------- 列表 / 选中

    def selected(self) -> core.Subsystem | None:
        if self._selected_id is None:
            return None
        return self.cfg.find(self._selected_id)

    def _first_row_id(self) -> int | None:
        if not self._rows:
            return None
        return next(iter(self._rows))

    def _select_id(self, sub_id: int | None, notify: bool = True,
                   force_notify: bool = False) -> None:
        if sub_id is not None and sub_id not in self._rows:
            sub_id = None
        changed = sub_id != self._selected_id
        self._selected_id = sub_id
        for card_id, card in self._cards.items():
            card.set_selected(card_id == sub_id)
        if sub_id is not None:
            card = self._cards.get(sub_id)
            if card is not None:
                try:
                    self._list_scroll.ensureWidgetVisible(card, 0, 8)
                except Exception:  # noqa: BLE001
                    pass
        if notify and (changed or force_notify):
            self._on_select()

    def _on_card_clicked(self, sub_id: int) -> None:
        if sub_id == self._selected_id:
            return
        self._select_id(sub_id)

    def _on_card_double_clicked(self, sub_id: int) -> None:
        if sub_id != self._selected_id:
            self._select_id(sub_id)
        self.toggle_compact()

    def _on_card_context_menu(self, sub_id: int, pos: QPoint) -> None:
        if sub_id != self._selected_id:
            self._select_id(sub_id)
        sub = self.selected()
        if sub is None:
            return
        menu = QMenu(self)
        action = menu.addAction("显示完整画面" if getattr(sub, "compact", False) else "显示缩略视图")
        action.triggered.connect(self.toggle_compact)
        action = menu.addAction("隐藏详细数据" if getattr(self, "_detail_on", False) else "显示详细数据")
        action.triggered.connect(self.toggle_detail)
        depth = 32 if int(getattr(sub, "color_depth", 32) or 32) == 16 else 16
        action = menu.addAction(f"切换到 {depth} 位色深（需重新登录生效）")
        action.triggered.connect(self.toggle_color_depth)
        menu.addSeparator()
        menu.addAction("模拟点击…").triggered.connect(self.on_click_tool)
        menu.addAction("截图").triggered.connect(self.on_capture)
        menu.addSeparator()
        menu.addAction("删除子系统").triggered.connect(self.on_remove)
        menu.exec(pos)

    def _show_more_menu(self) -> None:
        sub = self.selected()
        menu = QMenu(self)

        def add(text: str, handler, enabled: bool = True):
            action = menu.addAction(text)
            action.setEnabled(bool(enabled))
            action.triggered.connect(handler)
            return action

        detail_text = "隐藏详细数据" if getattr(self, "_detail_on", False) else "显示详细数据"
        add(detail_text, self.toggle_detail, sub is not None)
        add("模拟点击…", self.on_click_tool, sub is not None)
        add("截图", self.on_capture, sub is not None)
        menu.addSeparator()
        add("修改密码…", self.on_change_password, sub is not None)
        add("删除子系统", self.on_remove, sub is not None)
        button = self.buttons.get("more")
        if button is not None:
            pos = button.mapToGlobal(QPoint(0, button.height() + 4))
        else:
            pos = QPoint(0, 0)
        menu.exec(pos)

    def _apply_rows(self, rows: list) -> None:
        """按扫描结果更新侧栏卡片（复用已有控件，只增删/更新变化的项）。"""
        prev = self._selected_id
        # 先把布局里的项摘下来（不删除控件），稍后按新顺序重新排。
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
        new_ids = {sub.id for sub, _sid, _pid in rows}
        old_cards = self._cards
        for sid, card in list(old_cards.items()):
            if sid not in new_ids:
                card.hide()
                card.setParent(None)
                card.deleteLater()
        self._cards = {}
        self._rows = {sub.id: (sub, sid, pid) for sub, sid, pid in rows}
        self._count_badge.setText(str(len(rows)))
        for index, (sub, sid, pid) in enumerate(rows, 1):
            card = old_cards.get(sub.id)
            if card is not None:
                card.update_state(sub, sid, pid, index)
            else:
                card = SubsystemCard(sub, sid, pid, index, self._list_inner)
                card.clicked.connect(self._on_card_clicked)
                card.double_clicked.connect(self._on_card_double_clicked)
                card.menu_requested.connect(self._on_card_context_menu)
            self._cards[sub.id] = card
            self._list_layout.addWidget(card)
            card.show()
        if not rows:
            self._list_layout.addWidget(self._list_empty)
            self._list_empty.show()
        else:
            self._list_empty.hide()
        self._list_layout.addStretch(1)
        target = prev if prev in self._rows else self._first_row_id()
        self._select_id(target, notify=True, force_notify=True)

    def _on_select(self) -> None:
        """切换选中项：把画面切到该子系统的会话（没有就清空），并刷新按钮。"""
        sub = self.selected()
        if sub is not None:
            self.stage_host.set_aspect(sub.width or core.DEFAULT_WIDTH,
                                       sub.height or core.DEFAULT_HEIGHT)
        else:
            self.stage_host.set_aspect(core.DEFAULT_WIDTH, core.DEFAULT_HEIGHT)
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
            for key in ("login",):
                self.buttons[key].setEnabled(False)
            for key in ("logoff", "compact", "capture", "more"):
                self.buttons[key].setEnabled(False)
            self._refresh_status_ui(None)
            self._refresh_capture_ui()
            if hasattr(self, "script_bar"):
                self.script_bar.sync()
            return

        row = self._rows.get(sub.id)
        sid = row[1] if row is not None else self._session(sub)
        pid = row[2] if row is not None else self._pid(sub)
        live = self._sessions.get(sub.id)
        backend_live = bool(live is not None and getattr(live, "hwnd", 0)
                            and win32.is_window(live.hwnd))
        connected = backend_live or (sid is not None)
        running = pid is not None

        self.buttons["login"].setEnabled(not connected)
        self.buttons["logoff"].setEnabled(connected)
        self.buttons["capture"].setEnabled(backend_live)
        self.buttons["compact"].setEnabled(True)
        self.buttons["more"].setEnabled(True)
        self.buttons["compact"].setText("显示完整" if getattr(sub, "compact", False) else "显示缩略")
        self._refresh_capture_ui()
        self._refresh_status_ui(sub, sid=sid, pid=pid, live=live,
                                backend_live=backend_live, connected=connected,
                                running=running)
        if not connected:
            self.hint_text = f"{sub.name} 未登录 → 点「登录」"
        elif running:
            self.hint_text = (f"{sub.name} 游戏在运行，内存上限自动生效；"
                              f"按 {self.cfg.hotkey} 收回/交还鼠标")
        elif backend_live:
            self.hint_text = (f"{sub.name} 已连接（FreeRDP）→ 在桌面里打开游戏；"
                              f"按 {self.cfg.hotkey} 收回/交还鼠标")
        else:
            self.hint_text = f"{sub.name} 已登录 → 在桌面里手动打开游戏，内存上限会自动套上"
        self.top_pill.setToolTip(self.hint_text)
        if hasattr(self, "script_bar"):
            self.script_bar.sync()

    def _refresh_status_ui(self, sub=None, *, sid=None, pid=None, live=None,
                           backend_live: bool | None = None,
                           connected: bool | None = None,
                           running: bool | None = None) -> None:
        """刷新顶栏标题 / 状态胶囊 / 舞台标签 / 信息条 / 空状态文案。"""
        if sub is None:
            sub = self.selected()
        if sub is None:
            if self._rows:
                self.workspace_title.setText("未选择子系统")
                self.workspace_sub.setText("在左侧选一个子系统")
                pill_text = "未选择"
            else:
                self.workspace_title.setText("还没有子系统")
                self.workspace_sub.setText("在左侧添加一个子系统")
                pill_text = "无子系统"
            self.top_pill.set_state(pill_text, "idle")
            self._set_stage_tags("会话 —", "分辨率 —", "色深 —")
            self._set_chip("session", "—", "muted")
            self._set_chip("resolution", "—", "muted")
            self._set_chip("fps", "—", "muted")
            self._set_chip("program", "—", "muted")
            self._reset_preview_visual(self._no_selection_text(), None)
            return

        row = self._rows.get(sub.id)
        if sid is None and row is not None:
            sid = row[1]
        if pid is None and row is not None:
            pid = row[2]
        if live is None:
            live = self._sessions.get(sub.id)
        if backend_live is None:
            backend_live = bool(live is not None and getattr(live, "hwnd", 0)
                                and win32.is_window(live.hwnd))
        if connected is None:
            connected = backend_live or (sid is not None)
        if running is None:
            running = pid is not None

        self.workspace_title.setText(sub.name)
        self.workspace_sub.setText(f"账号 {sub.user}" if sub.user else "未设置账号")
        if running:
            self.top_pill.set_state("运行中", "run")
        elif connected:
            self.top_pill.set_state("已登录", "accent")
        else:
            self.top_pill.set_state("未登录", "idle")

        bpp = 32 if bool(getattr(self.cfg, "gfx", True)) else int(getattr(sub, "color_depth", 32) or 32)
        self._set_stage_tags(
            f"会话 #{sid}" if sid is not None else "会话 未登录",
            f"{int(sub.width or core.DEFAULT_WIDTH)} × {int(sub.height or core.DEFAULT_HEIGHT)}",
            f"{bpp} bpp",
        )
        self._set_chip("session", f"#{sid}" if sid is not None else "未登录",
                       "" if sid is not None else "muted")
        self._set_chip("resolution", f"{int(sub.width or core.DEFAULT_WIDTH)} × {int(sub.height or core.DEFAULT_HEIGHT)}", "")
        fps = self._fps_last.get(sub.id)
        if live is not None and fps is not None and fps > 0.05:
            self._set_chip("fps", f"{fps:.1f} fps", "ok")
        else:
            self._set_chip("fps", "—", "muted")
        if running:
            self._set_chip("program", "运行中", "muted")
        elif sub.watch_exe:
            self._set_chip("program", "未运行", "muted")
        else:
            self._set_chip("program", "未配置", "muted")

        empty_text = self._default_empty_text(sub)
        self._refresh_empty_state(empty_text, sub.id)
        self._empty_state.setVisible(not self._embedded)

    def _set_chip(self, key: str, text: str, tone: str = "") -> None:
        label = self._chips[key].value
        label.setText(text)
        if (label.property("tone") or "") != tone:
            label.setProperty("tone", tone)
            _repolish_tree(label)

    def _set_stage_tags(self, session: str, resolution: str, bpp: str) -> None:
        self._tag_session.setText(session)
        self._tag_resolution.setText(resolution)
        self._tag_bpp.setText(bpp)
        self._stage_tags.adjustSize()
        self._position_stage_overlays()

    def _set_stage_hint(self, prefix: str, key: str, suffix: str) -> None:
        self._hint_prefix.setText(prefix)
        self._hint_prefix.setVisible(bool(prefix))
        self._hint_kbd.setText(key)
        self._hint_suffix.setText(suffix)
        self._stage_hint.adjustSize()
        self._position_stage_overlays()

    # ---------------------------------------------------------------- 基础查询 / 配置

    def _session(self, sub) -> int | None:
        row = self._rows.get(sub.id)
        if row is not None:
            return row[1]
        session = launcher.session_for(sub)
        return session["id"] if session else None

    def _pid(self, sub) -> int | None:
        row = self._rows.get(sub.id)
        if row is not None:
            return row[2]
        sid = self._session(sub)
        if sid and sub.exe:
            return win32.find_in_session(sub.exe, sid)
        return None

    def _save_cfg(self) -> bool:
        """保存配置；读盘失败后拒绝写入，避免把磁盘上的子系统清空。"""
        try:
            self.cfg.save()
            return True
        except OSError as exc:
            self.log.error(f"保存配置失败：{exc}")
            return False

    # ---------------------------------------------------------------- 环境 / 列表

    def refresh_env(self) -> None:
        self._set_status("检测环境中…")

        def work():
            return env.collect()

        def done(info):
            if info is None:
                self._set_env("环境检测失败")
                return
            mark = lambda ok: "✓" if ok else "✗"  # noqa: E731
            self._set_env(
                f"RDPWrap {mark(info.installed)}    INI {mark(info.ini_ok)}    "
                f"远程桌面 {mark(info.rdp_enabled)}    会话 {len(info.sessions)}    "
                f"管理员 {mark(info.admin)}"
            )
            self._set_status(f"termsrv {info.termsrv or '?'}    RDPWrap 目录 {info.rdpwrap_dir}")

        self._run_bg(work, done)

    def refresh_list(self, force: bool = False) -> None:
        now = time.time()
        if self._scanning and not force:
            # 自愈：正常一轮扫描远不到 20 秒；超时说明回调丢了，别再让列表永久停更。
            if now - self._scan_started < 20:
                return
            self.log.warn("上一次列表扫描超时，重新扫描")
        self._scanning = True
        self._scan_started = now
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
                self._apply_rows(rows)
            finally:
                self._update_buttons()

        self._run_bg(work, done)

    # ---------------------------------------------------------------- 预览

    def _reset_preview_visual(self, text: str, key: int | None) -> None:
        self._preview_for = key
        self._preview_pixmap = None
        self._preview_img = None
        self._preview_note = None
        self.preview_image.hide()
        self._empty_icon.show()
        self._empty_title.show()
        self._empty_sub.show()
        self._empty_sub.setText(text)
        width = min(520, max(240, self.stage.width() - 80)) if self.stage.width() > 0 else 480
        self._empty_state.setFixedWidth(width)
        self._position_stage_overlays()

    def _refresh_empty_state(self, text: str, key: int | None) -> None:
        """当前选中项对应的空状态：若该子系统正在显示抓帧预览就保留图片，否则更新文案。"""
        if self._preview_for != key:
            self._reset_preview_visual(text, key)
        elif self._preview_pixmap is None:
            wanted = self._preview_note or text
            if self._empty_sub.text() != wanted:
                self._empty_sub.setText(wanted)
                self._position_stage_overlays()

    def _show_preview_image(self, pixmap: QPixmap, key: int) -> None:
        self._preview_for = key
        self._preview_pixmap = pixmap
        self._preview_img = pixmap
        self._preview_note = None
        self._empty_icon.hide()
        self._empty_title.hide()
        self._empty_sub.hide()
        self.preview_image.show()
        self._rescale_preview_image()

    def _rescale_preview_image(self) -> None:
        if self._preview_pixmap is None or self.stage.width() <= 0:
            return
        max_w = max(200, min(self.stage.width() - 80, 900))
        max_h = max(120, int(self.stage.height() * 0.74))
        scaled = self._preview_pixmap.scaled(
            max_w, max_h,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
        self.preview_image.setPixmap(scaled)
        self._empty_state.setFixedWidth(max(200, scaled.width() + 8))
        self._position_stage_overlays()

    def refresh_preview(self) -> None:
        if self._embedded or not self.preview_on or self._preview_busy:
            return
        sub = self.selected()
        if not sub:
            self._refresh_empty_state(self._no_selection_text(), None)
            return
        sid = self._session(sub)
        if sid is None:
            self._preview_note = None
            self._refresh_empty_state(self._default_empty_text(sub), sub.id)
            return  # 未登录：保留舞台说明文案（状态胶囊已显示未登录）
        self._preview_busy = True
        path = core.kvm_dir() / f"preview_{sid}.png"
        key = sub.id

        def work():
            return launcher.agent_request(
                sid, {"cmd": "capture", "path": str(path), "width": 400}
            )

        def done(reply):
            self._preview_busy = False
            current = self.selected()
            if current is None or current.id != key:
                return
            if reply and reply.get("ok"):
                pixmap = QPixmap(str(path))
                if not pixmap.isNull():
                    self._show_preview_image(pixmap, key)
                    self._empty_state.setVisible(not self._embedded)
                    return
            self._reset_preview_visual("暂无画面", key)
            self._preview_note = "暂无画面"
            self._empty_state.setVisible(not self._embedded)

        self._run_bg(work, done)

    # ---------------------------------------------------------------- 舞台几何 / 嵌入

    def _stage_hwnd(self) -> int:
        """舞台的原生 HWND（原生宿主子窗口 / 覆盖窗口都挂在这里）。"""
        return int(self.stage.winId())

    def _stage_dpr(self) -> float:
        """舞台的物理像素 / 逻辑像素比（高 DPI 下 > 1）。"""
        try:
            w = self.stage.width()
            _x, _y, pw, _ph = self._stage_physical()
            if w > 0 and pw > 0:
                return pw / float(w)
        except Exception:  # noqa: BLE001
            pass
        try:
            return float(self.stage.devicePixelRatioF()) or 1.0
        except Exception:  # noqa: BLE001
            return 1.0

    def _stage_physical(self) -> tuple[int, int, int, int]:
        """舞台客户区的屏幕物理像素矩形 (x, y, w, h)；Win32 接口一律用这个。"""
        try:
            rect = win32.window_rect(self._stage_hwnd())
        except Exception:  # noqa: BLE001
            rect = None
        if rect:
            x, y, right, bottom = rect
            return x, y, max(1, right - x), max(1, bottom - y)
        dpr = float(self.stage.devicePixelRatioF()) or 1.0
        pos = self.stage.mapToGlobal(QPoint(0, 0))
        return (int(pos.x() * dpr), int(pos.y() * dpr),
                max(1, int(self.stage.width() * dpr)),
                max(1, int(self.stage.height() * dpr)))

    THUMB_MAX_W = 460

    def _screen_rect(self, sub):
        """画面应放在画面区内的哪个矩形（物理像素，相对画面区左上角）。"""
        _x, _y, w, h = self._stage_physical()
        if not bool(getattr(sub, "compact", False)):
            return (0, 0, w, h)
        dpr = self._stage_dpr()
        try:
            aspect = float(getattr(sub, "width", 0) or 0) / float(getattr(sub, "height", 0) or 0)
        except ZeroDivisionError:
            aspect = 16.0 / 9.0
        if aspect <= 0.1 or aspect > 8.0:
            aspect = 16.0 / 9.0
        thumb_w = min(max(int(w * 0.42), int(round(220 * dpr))),
                      int(round(self.THUMB_MAX_W * dpr)))
        thumb_h = int(round(thumb_w / aspect))
        margin = int(round(24 * dpr))
        if thumb_h > h - margin:
            thumb_h = max(int(round(90 * dpr)), h - margin)
            thumb_w = int(round(thumb_h * aspect))
        inset = int(round(8 * dpr))
        return (inset, inset, thumb_w, thumb_h)

    def _on_stage_resized(self) -> None:
        self._position_stage_overlays()
        if self._preview_pixmap is not None and self.preview_image.isVisible():
            self._rescale_preview_image()
        # 舞台因比例/窗口尺寸变化时，同步原生/覆盖窗口（否则嵌入画面不会跟着缩放）
        try:
            self._sync_embedded()
        except Exception:  # noqa: BLE001
            pass

    def _position_stage_overlays(self) -> None:
        w, h = self.stage.width(), self.stage.height()
        if w <= 0 or h <= 0:
            return
        self._stage_tags.adjustSize()
        self._stage_tags.move(14, 12)
        self._stage_hint.adjustSize()
        self._stage_hint.move(max(14, w - self._stage_hint.width() - 14),
                              max(12, h - self._stage_hint.height() - 12))
        self._empty_state.adjustSize()
        ew, eh = self._empty_state.width(), self._empty_state.height()
        self._empty_state.move(max(0, (w - ew) // 2), max(0, (h - eh) // 2))

    def _set_embedded_ui(self) -> None:
        """嵌入状态变化后：隐藏/显示空状态与预览（对应旧版 pack / pack_forget）。"""
        self._empty_state.setVisible(not self._embedded)
        if self._embedded:
            self._empty_state.setVisible(False)
        else:
            sub = self.selected()
            self._empty_state.setVisible(True)
            self._refresh_empty_state(
                self._default_empty_text(sub), sub.id if sub is not None else None)

    def _default_empty_text(self, sub) -> str:
        if sub is None:
            return self._no_selection_text()
        name = f"{sub.name}（账号 {sub.user}）" if sub.user else sub.name
        if self._session(sub) is None:
            return f"点右上角「登录」连接 {name} 的桌面"
        return f"子系统 {name} 的桌面将嵌入这里"

    def _no_selection_text(self) -> str:
        if not self._rows:
            return "还没有子系统，先在左侧添加一个"
        return "在左侧选一个子系统 → 点「登录」"

    def _apply_panel(self, sub) -> None:
        """缩略或「详细数据」模式下把信息面板放到舞台右侧；否则收起。"""
        compact = bool(getattr(sub, "compact", False))
        detail = bool(getattr(self, "_detail_on", False))
        # 缩略模式：舞台改为页面底色（不显示黑底/网格），并隐藏角标提示
        self.stage.set_compact(compact)
        if hasattr(self, "_stage_tags"):
            self._stage_tags.setVisible(not compact)
            self._stage_hint.setVisible(not compact)
            if not compact:
                # 原生 RDP 子窗口是单独的 HWND，会盖住同一舞台上的 Qt 浮层；
                # setVisible(True) 对已可见控件不会重新置顶，必须显式 raise_()。
                self._stage_tags.raise_()
                self._stage_hint.raise_()
        if not (compact or detail):
            if self.info_visible:
                self.info_frame.hide()
                self.info_visible = False
            return
        dpr = self._stage_dpr() or 1.0
        w, h = self.stage.width(), self.stage.height()
        if compact:
            dx, _dy, tw, _th = self._screen_rect(sub)
            px = int(round((dx + tw) / dpr)) + 18
        else:
            # 完整画面 + 详细数据：面板浮在舞台右侧
            px = max(8, w - 272 - 12)
        self.info_frame.setGeometry(px, 10, max(200, w - px - 12), max(120, h - 20))
        self.info_frame.show()
        self.info_frame.raise_()
        self.info_visible = True
        self._refresh_info()

    def _refresh_info(self) -> None:
        """刷新缩略信息面板 + 信息条（对应旧版 _refresh_info，但始终更新信息条）。"""
        sub = self.selected()
        if sub is None:
            self._refresh_status_ui(None)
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

        self.info_vars["name"].setText(sub.name)
        self.info_vars["account"].setText(sub.user or "—")
        if sid is not None:
            info = next((s for s in self._sessions_cache if s["id"] == sid), None)
            state = info["state"] if info else "未知"
            self.info_vars["session"].setText(f"#{sid} · {state}")
        else:
            self.info_vars["session"].setText("未登录")
        if live is not None:
            w, h, frames = live.stats()
            counters = live._host.counters() if getattr(live, "_host", None) else [0] * 7
            real = counters[6] if len(counters) > 6 else frames
            self.info_vars["connect"].setText(f"原生宿主 · {w}×{h}")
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
            self._fps_last[sub.id] = avg if avg > 0 else fps
            self.info_vars["frames"].setText(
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
            self._fps_last.pop(sub.id, None)
            self.info_vars["connect"].setText("未连接")
            self.info_vars["frames"].setText("—")
        self.info_vars["process"].setText(
            f"{sub.watch_exe or '—'}（PID {pid}）" if pid else f"{sub.watch_exe or '—'}（未运行）")
        if mem:
            limit = f" / 上限 {sub.mem_limit_mb} MB" if sub.mem_limit_mb else ""
            self.info_vars["memory"].setText(f"{mem['working_set_mb']:.0f} MB{limit}")
        else:
            self.info_vars["memory"].setText("—")
        self.info_vars["reserved"].setText("延迟 / CPU / 帧率（待接入）")
        self._refresh_status_ui(sub, sid=sid, pid=pid, live=live)

    def _set_embedded(self, embedded) -> None:
        self._embedded = embedded
        if embedded is None:
            self._preview_for = None
        self._set_embedded_ui()

    def embed_window(self, sub) -> bool:
        # 原生子窗口：本来就在画面区里，重新定位并显示即可
        if (self._backend is not None and win32.is_window(self._backend.hwnd)
                and isinstance(self._backend, backend_native.NativeHostBackend)):
            hwnd = self._backend.hwnd
            x0, y0, _w, _h = self._stage_physical()
            dx, dy, tw, th = self._screen_rect(sub)
            self._backend.embed(self._stage_hwnd(), x0 + dx, y0 + dy, tw, th)
            self._set_embedded((0, hwnd, sub, "native"))
            self._apply_panel(sub)
            return True

        # FreeRDP 覆盖窗口：客户端窗口保持顶层（覆盖在上面），输入才可用
        if self._backend is not None and win32.is_window(self._backend.hwnd):
            hwnd = self._backend.hwnd
            x0, y0, width, height = self._stage_physical()
            ok = self._backend.embed(self._stage_hwnd(), x0, y0, width, height)
            if not ok:
                self.log.warn("贴到画面区失败")
                return False
            self._set_embedded((0, hwnd, sub, "freerdp"))
            return True

        # 外部进程窗口（host / mstsc）：子窗口或覆盖窗口
        pid = launcher.client_pid(sub.user)
        if not pid:
            return False
        hwnd = win32.main_window(pid)
        if not hwnd:
            hwnd = launcher.host_hwnd(sub.user)
        if not hwnd:
            return False
        win32.reset_window(hwnd)
        x0, y0, width, height = self._stage_physical()
        if launcher.host_pid(sub.user):
            ok = win32.attach_window(hwnd, self._stage_hwnd())
            mode = "child"
        else:
            ok = win32.make_overlay(hwnd, win32.top_level(int(self.winId())),
                                    x0, y0, width, height)
            mode = "overlay"
        if not ok:
            return False
        self._set_embedded((pid, hwnd, sub, mode))
        self._sync_embedded()
        QTimer.singleShot(300, self._sync_embedded)
        return True

    def detach_window(self) -> None:
        if not self._embedded:
            return
        pid, hwnd, sub, mode = self._embedded
        self._embedded = None
        if mode == "native":
            if self._backend is not None:
                self._backend.detach()   # 只是隐藏，连接保持
        elif mode == "freerdp":
            if self._backend is not None:
                self._backend.detach()
        elif mode == "child":
            win32.detach_window(hwnd)
            win32.park(pid)
        else:
            win32.restore_overlay(hwnd)
            win32.park(pid)
        self._preview_for = None
        self._set_embedded_ui()
        if sub is not None:
            self._apply_panel(sub)

    def _sync_embedded(self, _event=None) -> None:
        if not self._embedded:
            return
        _pid, hwnd, sub, mode = self._embedded
        if mode == "native":
            if self._backend is not None and not self.isMinimized():
                if sub is not None:
                    x0, y0, _w, _h = self._stage_physical()
                    dx, dy, tw, th = self._screen_rect(sub)
                    self._backend.move(x0 + dx, y0 + dy, tw, th)
                    self._apply_panel(sub)
            return
        if mode == "freerdp":
            if self._backend is not None and not self.isMinimized():
                x0, y0, width, height = self._stage_physical()
                self._backend.move(x0, y0, width, height)
            return
        if mode == "child":
            _x, _y, width, height = self._stage_physical()
            win32.resize_child(hwnd, width, height)
            return
        if self.isMinimized():
            win32.user32.ShowWindow(hwnd, 0)
        else:
            x0, y0, width, height = self._stage_physical()
            win32.place_overlay(hwnd, x0, y0, width, height)

    def _normalize_clients(self) -> None:
        """启动时把上次异常退出留下的"置顶/子窗口"状态复位成普通窗口并停放。"""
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

    def _on_focus(self) -> None:
        if not self._embedded:
            return
        mode = self._embedded[3]
        if mode == "freerdp" and self._backend is not None:
            self._backend.raise_above()
        elif mode == "overlay":
            win32.raise_overlay(self._embedded[1])

    def _embed_tick(self) -> None:
        """看护覆盖窗口：SDL 会自己改回窗口样式/尺寸，这里定期纠正。"""
        try:
            if self._embedded and self._embedded[3] == "freerdp" and self._backend is not None:
                hwnd = self._backend.hwnd
                if win32.is_window(hwnd):
                    if self.isMinimized():
                        win32.user32.ShowWindow(hwnd, 0)
                    else:
                        win32.user32.ShowWindow(hwnd, 4)      # SW_SHOWNOACTIVATE
                        x0, y0, width, height = self._stage_physical()
                        if self._backend.ensure_overlay(x0, y0, width, height):
                            self.log.info("画面窗口被重置，已重新贴回")
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- 鼠标接管

    def toggle_mouse(self) -> None:
        """接管 / 释放鼠标。F9 热键与「接管鼠标」按钮都走这里。"""
        sub = self.selected()
        if sub is None:
            self.log.warn("先选一个子系统，再接管鼠标")
            return
        if self._backend is None or self._session(sub) is None:
            self.log.warn("这个子系统还没登录：先点「登录」，画面出来后再接管鼠标")
            return
        self.set_captured(not self._captured, warp=True)

    def set_captured(self, on: bool, warp: bool = False) -> None:
        """接管 / 释放 鼠标。

        接管：光标限制在画面内，所有输入转发给子系统，按热键或按钮解除；
              warp=True 时顺便把光标移到画面中心。
              接管生效前会读取子系统内的光标位置，供脚本/连点默认坐标使用。
        释放：光标自由移动；是否转发输入由设置项 "released_input" 决定，默认不转发。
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
            if self._closing:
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
            mode = (hostlib.RELEASED_PASS if bool(getattr(self.cfg, "released_input", False))
                    else hostlib.RELEASED_BLOCK)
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
        width = int(getattr(sub, "width", 0) or core.DEFAULT_WIDTH)
        height = int(getattr(sub, "height", 0) or core.DEFAULT_HEIGHT)
        if 0 <= x < width and 0 <= y < height:
            self._capture_points[sub.id] = (int(session_id), x, y)

    def _default_click_point(self, sub) -> tuple[int, int]:
        """脚本/连点对话框的默认点击坐标：接管时保存的子系统光标位置。"""
        width = int(getattr(sub, "width", 0) or core.DEFAULT_WIDTH)
        height = int(getattr(sub, "height", 0) or core.DEFAULT_HEIGHT)
        saved = self._capture_points.get(getattr(sub, "id", None))
        if saved is not None:
            session_id, x, y = saved
            if (self._session(sub) == session_id
                    and 0 <= x < width and 0 <= y < height):
                return x, y
        return width // 2, height // 2

    def _refresh_capture_ui(self) -> None:
        if "capture" in self.buttons:
            button = self.buttons["capture"]
            button.setText("释放鼠标" if self._captured else "接管鼠标")
            captured = bool(self._captured)
            if bool(button.property("captured")) != captured:
                button.setProperty("captured", captured)
                _repolish_tree(button)
        sub = self.selected()
        if self._captured:
            self.hint_text = f"鼠标已接管：只能在这个画面内操作，按 {self.cfg.hotkey} 释放"
            self._set_stage_hint("鼠标已接管 · 按", self.cfg.hotkey, "释放鼠标")
        else:
            if sub is not None:
                extra = ("（点击仍会进入子系统）"
                         if bool(getattr(self.cfg, "released_input", False)) else "")
                self.hint_text = f"鼠标已释放{extra}，按 {self.cfg.hotkey} 接管"
            self._set_stage_hint("按", self.cfg.hotkey, "接管 / 释放鼠标")

    # ---------------------------------------------------------------- 会话显示切换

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

    def toggle_detail(self) -> None:
        """显示 / 隐藏「详细数据」面板（独立于缩略视图）。"""
        sub = self.selected()
        if sub is None:
            self.log.warn("先选一个子系统")
            return
        self._detail_on = not bool(getattr(self, "_detail_on", False))
        self._apply_panel(sub)
        self._update_buttons()
        self.log.info(f"{sub.name}：{'显示详细数据' if self._detail_on else '隐藏详细数据'}")

    def toggle_color_depth(self) -> None:
        sub = self.selected()
        if sub is None:
            return
        cur = int(getattr(sub, "color_depth", 32) or 32)
        sub.color_depth = 32 if cur == 16 else 16
        self._save_cfg()
        self.log.info(f"{sub.name}：色深改为 {sub.color_depth} 位（重新登录后生效）")
        self._update_buttons()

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
            self._set_embedded(None)
            self._apply_panel(sub)
        self._update_buttons()

    # ---------------------------------------------------------------- 连接前守卫 / 恢复等待

    def _preflight_probe(self, user: str):
        """在后台线程执行真正的连接前守卫（只读，不碰界面）。"""
        try:
            return recovery.preflight(user)
        except Exception as exc:  # noqa: BLE001
            self.log.warn(f"连接前自检失败（忽略）：{exc}")
            return None

    def _startup_preflight(self) -> None:
        """启动自检：用与连接前相同的守卫，尽早把"服务端已损坏"暴露出来。

        必须在后台线程跑：preflight 会启动 sc.exe / wevtutil，在 UI 线程同步调用
        会拖慢首屏（甚至几秒无响应）。
        """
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
        self.buttons["login"].setEnabled(False)
        self._set_status(f"正在检查 {sub.user} 的服务端状态…")

        def work():
            return self._preflight_probe(sub.user)

        def done(result):
            self._preflight_busy = False
            if result is None:
                # 自检本身出错：沿用旧行为（忽略错误，继续尝试连接）
                ok, reason, need_reboot = True, "", False
            else:
                ok, reason, need_reboot = result
            if not ok:
                self._progress_end()
                self._handle_preflight_failure(sub, reason, need_reboot)
                self._update_buttons()
                return
            self._waiting_recovery = False
            self._progress_step("准备登录…")
            self._after_preflight(sub)

        self._run_bg(work, done)

    def _handle_preflight_failure(self, sub, reason: str, need_reboot: bool) -> None:
        self._set_status("服务端状态异常，暂不连接")
        if need_reboot:
            self.log.error(f"已阻止连接：{reason}")
            self.log.warn("提示：这种情况无法在运行中恢复，请重启电脑后再登录")
            self._connect_cooldown_until = time.time() + 30
            show_warning(
                self, "暂时无法连接",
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
            self._progress_end()
            self._set_status("登录已取消")
            self.log.info("所选子系统已变化，本次登录已取消")
            return
        if self._lifecycle_busy or self._connecting:
            self._progress_end()
            self._set_status("请稍候，当前操作尚未完成")
            self.log.warn("连接/拆除进行中，本次登录已取消")
            return
        self._recovery_tried = False   # 用户主动点登录，允许再试一次自愈
        wait = self._cooldown_left()
        if wait > 0:
            self._progress_end()
            self._set_status(f"连接冷却中，请 {wait:.0f} 秒后再试")
            self.log.warn(f"连接冷却中，请 {wait:.0f} 秒后再试")
            return
        if self.cfg.backend not in ("native", "freerdp"):
            # 新界面统一使用 FreeRDP 原生嵌入，不再使用 ActiveX / mstsc 旧后端
            self.cfg.backend = "native"
            self._save_cfg()
            self.log.info("已切换为 FreeRDP 原生嵌入（native）")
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
            self._progress_end()
            return
        self._connecting = True
        self._lifecycle_busy = f"登录 {sub.name}"
        self.buttons["login"].setEnabled(False)
        self._set_status(f"正在登录 {sub.user} …")

        def work():
            return launcher.connect_client(sub, self.log)

        def done(ok):
            self._connecting = False
            self._lifecycle_end()
            self._progress_end()
            self._set_status("登录完成" if ok else "登录失败")
            self.refresh_list()
            current = self.selected()
            if ok and current is not None:
                self._embed_later(current)

        self._run_bg(work, done)

    def _start_recovery_waiter(self, sub) -> None:
        """后台等待服务端恢复（幽灵会话通常 5–10 分钟自行消失）。"""
        if getattr(self, "_waiting_recovery", False):
            return
        self._waiting_recovery = True

        def tick(count: int = 1) -> None:
            if not getattr(self, "_waiting_recovery", False) or self._closing:
                return

            def work():
                return self._preflight_probe(sub.user)

            def done(result):
                if not getattr(self, "_waiting_recovery", False) or self._closing:
                    return
                if result is None:
                    ok, reason, need_reboot = False, "自检异常", False
                else:
                    ok, reason, need_reboot = result
                if ok:
                    self._waiting_recovery = False
                    self.log.ok("服务端已恢复，可以重新点「登录」")
                    self._set_status("可以登录")
                    self._update_buttons()
                    return
                if count % 8 == 0:
                    self.log.info(f"仍在等待服务端恢复（{reason}）")
                QTimer.singleShot(25000, lambda: tick(count + 1))

            self._run_bg(work, done)

        QTimer.singleShot(25000, lambda: tick(1))

    # ---------------------------------------------------------------- 登录 / 连接

    def on_connect(self) -> None:
        sub = self.selected()
        if not sub:
            first_id = self._first_row_id()
            if first_id is not None:
                self._select_id(first_id)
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
        self._progress_begin(f"正在登录 {sub.name}", "检查服务端状态…")
        # preflight 在后台线程执行（sc.exe/wevtutil 不阻塞界面），
        # 结果回来后由 _after_preflight 继续分发连接。
        self._preflight(sub)

    def _embed_later(self, sub, delay: int = 600) -> None:
        def run() -> None:
            if self._closing:
                return
            self.embed_window(sub)

        QTimer.singleShot(delay, run)

    def _connect_native(self, sub) -> None:
        """用原生宿主把画面直接建在舞台里（真子窗口，输入走 RDP 协议）。"""
        if self._connecting:
            return
        live = self._sessions.get(sub.id)
        if live is not None and getattr(live, "hwnd", 0) and win32.is_window(live.hwnd):
            self.log.info(f"{sub.name} 的会话已在运行，切换到它")
            self._progress_end()
            self._set_status("已连接")
            self._show_session(sub)
            return
        wait = self._cooldown_left()
        if wait > 0:
            self._progress_end()
            self._set_status(f"连接冷却中，请 {wait:.0f} 秒后再试")
            self.log.warn(f"连接失败后冷却中，请 {wait:.0f} 秒后再试（别连续点）")
            return

        self._connecting = True
        self._lifecycle_busy = f"登录 {sub.name}"
        self.buttons["login"].setEnabled(False)
        if not self._busy_active:
            self._progress_begin(f"正在登录 {sub.name}", "清理残留会话…")
        else:
            self._progress_step("清理残留会话…")
        self._set_status(f"正在连接 {sub.user} …")
        self.log.info(f"准备原生宿主：{sub.user}")

        logoff = bool(getattr(self.cfg, "logoff_on_exit", False))

        def prepare():
            # 关键：先把该账号残留的"断开"会话清掉，否则连接会卡在激活阶段。
            # prepare_connect 可能注销会话并等待配置卸载（可达数十秒），必须在
            # 后台线程执行，否则界面会冻结。
            return recovery.prepare_connect(sub.user, self.log.info, logoff=logoff)

        def prepared(cleaned):
            if cleaned is None:
                # prepare_connect 抛异常（_run_bg 已写日志）：收尾并释放生命周期锁
                self._connecting = False
                self._lifecycle_end()
                self._progress_end()
                self._set_status("登录失败")
                self._update_buttons()
                return
            current = self.selected()
            if current is None or current.id != sub.id:
                self._connecting = False
                self._lifecycle_end()
                self._progress_end()
                self._set_status("登录已取消")
                self.log.info("所选子系统已变化，取消本次连接")
                self._update_buttons()
                return
            if cleaned:
                self.log.ok(f"已清理 {cleaned} 个残留会话")
            self._progress_step("启动远程桌面…")
            try:
                number = int(sub.user) if core.is_subsystem_user(sub.user) else 1
                server = (sub.host or "").strip() or f"127.0.0.{2 + (number % 200)}"
                password = core.unprotect(sub.password) if sub.password else ""

                self.stage.update()   # 对应 Tk 的 update_idletasks：确保舞台 HWND 已就绪
                use_gfx = bool(getattr(self.cfg, "gfx", True))
                # RDPGFX 的 AVC 表面固定 32 位：开启 GFX 时忽略色深设置，否则画面全白。
                depth = int(sub.color_depth or 32) if not use_gfx else 32
                # 缩略视图的子系统：一开始就按缩略图矩形创建宿主窗口，避免连接后
                # 画面按整块舞台尺寸显示（直到窗口尺寸变化才会被纠正）。
                dx, dy, tw, th = self._screen_rect(sub)
                bk = backend_native.NativeHostBackend(
                    server, sub.user, password,
                    int(sub.width or core.DEFAULT_WIDTH),
                    int(sub.height or core.DEFAULT_HEIGHT), self.log,
                    color_depth=depth,
                    use_gfx=use_gfx,
                    use_avc=bool(getattr(self.cfg, "avc", True)),
                    rdp_log=bool(getattr(self.cfg, "rdp_log", False)))
                started = bk.start(parent_hwnd=self._stage_hwnd(), x=dx, y=dy,
                                   w=max(1, tw), h=max(1, th))
            except Exception:  # noqa: BLE001
                self._connecting = False
                self._lifecycle_end()
                self._progress_end()
                self._set_status("登录失败")
                self.log.error("启动原生宿主异常：\n" + traceback.format_exc())
                self._update_buttons()
                return

            if not started:
                self._connecting = False
                self._lifecycle_end()
                self.log.warn("原生宿主不可用，回退到覆盖窗口模式")
                # 不写成配置项的永久切换：下次仍先试原生宿主（DLL 补齐后自动恢复）。
                # 直接调用而不是再走 on_connect：避免 activex→native 的强制转换
                # 与 freerdp 失败回退 activex 相互递归，形成无限循环。
                self._connect_freerdp(sub)
                return

            self._progress_step("等待远程桌面画面…")
            def work():
                return bk.wait_window(45)

            def done(hwnd):
                self._connecting = False
                self._lifecycle_end()
                self._progress_end()
                if hwnd:
                    self._recovery_tried = False
                    self._sessions[sub.id] = bk
                    self._backend = bk
                    self._backend_sub_id = sub.id
                    # 用 embed_window 而不是直接 _set_embedded：前者会按
                    # _screen_rect() 把宿主窗口放到正确位置/尺寸（缩略视图、
                    # 舞台缩放后尤其重要），并刷新信息面板。
                    if not self.embed_window(sub):
                        self._set_embedded((0, bk.hwnd, sub, "native"))
                    self._set_status("已连接")
                    self.log.ok(f"子系统 {sub.user} 已连接（原生子窗口）")
                    self._captured = False
                    self._update_buttons()
                    # 登录后是否自动接管，由设置项「登录时自动接管鼠标」决定。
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

                # 服务端会话卡住：只诊断，不再自动重试（每次失败都会留下幽灵会话）。
                if recovery.is_activation_timeout(err):
                    self.log.error(
                        "服务端会话卡住了（激活超时 0x0002001C）。"
                        "每次失败都会留下一个查询中的会话，因此不再自动重试——请重启电脑后恢复。")
                    self._connect_cooldown_until = time.time() + 30
                    self._set_status("连接失败：服务端会话卡住")
                    self._update_buttons()
                    return

                self._connect_cooldown_until = time.time() + 15
                self._set_status("连接失败")
                self.log.warn(f"连接失败：{err}")
                self._update_buttons()

            self._run_bg(work, done)

        self._run_bg(prepare, prepared)

    def _connect_freerdp(self, sub) -> None:
        """用 FreeRDP 建立会话并贴到画面区（覆盖窗口；输入走原生）。"""
        if self._connecting:
            return
        wait = self._cooldown_left()
        if wait > 0:
            self._progress_end()
            self._set_status(f"连接冷却中，请 {wait:.0f} 秒后再试")
            self.log.warn(f"连接冷却中，请 {wait:.0f} 秒后再试")
            return
        if self._backend is not None and win32.is_window(self._backend.hwnd):
            self.log.info("客户端已在运行，直接贴回画面区")
            self._progress_end()
            self._set_status("已连接")
            self.embed_window(sub)
            return
        self._connecting = True
        self.buttons["login"].setEnabled(False)
        if not self._busy_active:
            self._progress_begin(f"正在登录 {sub.name}", "启动 FreeRDP 客户端…")
        else:
            self._progress_step("启动 FreeRDP 客户端…")
        self._set_status(f"正在启动客户端 {sub.user} …")

        number = int(sub.user) if core.is_subsystem_user(sub.user) else 1
        server = (sub.host or "").strip() or f"127.0.0.{2 + (number % 200)}"
        password = core.unprotect(sub.password) if sub.password else ""
        exe = backend.free_rdp_exe(launcher.ROOT)

        def work():
            bk = backend.FreeRDPBackend(
                exe, server, sub.user, password,
                int(sub.width or core.DEFAULT_WIDTH), int(sub.height or core.DEFAULT_HEIGHT), self.log)
            if not bk.start():
                return None
            if not bk.wait_window(45):
                bk.stop()
                return None
            return bk

        def done(bk):
            self._connecting = False
            self._progress_end()
            if bk is None:
                # 新界面不再使用 ActiveX / mstsc 后端：这里回退 activex 会被
                # on_connect 强制改回 native，native 再回退 freerdp → 无限循环。
                self.log.error(
                    "FreeRDP 覆盖窗口连接失败（找不到 sdl-freerdp.exe 或连接超时）。\n"
                    "原生宿主与覆盖窗口都不可用时请先运行 scripts/fetch-deps.ps1，"
                    "或检查 native/runtime 是否完整。")
                self._connect_cooldown_until = time.time() + 15
                self._set_status("连接失败")
                self._update_buttons()
                return
            self._backend = bk
            self._backend_sub_id = sub.id
            self._overlay_sessions[sub.id] = bk
            self._set_status("已连接")
            self.log.ok(f"子系统 {sub.user} 已连接（FreeRDP）")
            self._update_buttons()
            self._embed_later(sub, 300)

        self._run_bg(work, done)

    # ---------------------------------------------------------------- 连接后看门狗 / 代理

    def _ensure_agent_async(self, sub) -> None:
        """确保会话内代理在跑（后台执行，界面不卡）。"""
        def work():
            ok = launcher.ensure_agent(sub, self.log)
            if ok:
                launcher.configure_watch(sub, self.log)
            return ok

        def done(ok):
            if not ok:
                self.log.warn(
            f"{sub.name}：会话内代理没有启动，脚本 / 连点 / 抓帧会不可用"
                    "（可重新登录该子系统重试）")

        self._run_bg(work, done)

    def _start_connect_watchdog(self, sub, bk) -> None:
        """连接后 6 秒内用三重断言确认会话真的建成了，替代 30 秒盲等。"""
        from . import watchdog as wd

        started = time.time()

        def tick() -> None:
            # 会话已被拆除/替换（用户手动退出等）就不再观察
            if self._closing or self._sessions.get(sub.id) is not bk:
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
                if self._closing or self._sessions.get(sub.id) is not bk:
                    return
                if obs is None:
                    QTimer.singleShot(500, tick)
                    return
                # 原生宿主计数只能在主线程读：后台采样期间用户可能已经
                # 断开/销毁宿主，跨线程访问会竞态（use-after-free）。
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
                    self._ensure_agent_async(sub)
                    return
                if verdict != wd.PENDING:
                    self._watchdog_fail(sub, bk, wd.describe(verdict))
                    return
                QTimer.singleShot(500, tick)

            self._run_bg(work, done)

        QTimer.singleShot(500, tick)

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
            self._set_embedded(None)
        self._connect_cooldown_until = time.time() + 30
        self._set_status("连接未就绪")
        self.log.warn("若反复出现，服务端会话层可能已损坏，需要重启电脑（连接前守卫会给出判断）")
        self._update_buttons()
        self.refresh_list()
        self.refresh_preview()

    def _cooldown_left(self) -> float:
        return max(0.0, self._connect_cooldown_until - time.time())

    # ---------------------------------------------------------------- 截图

    def on_capture(self) -> None:
        sub = self.selected()
        if not sub:
            return
        sid = self._session(sub)
        if sid is None:
            show_info(self, "提示", "这个子系统还没有登录")
            return
        target = core.kvm_dir() / f"shot_{sid}.png"

        def work():
            return launcher.agent_request(
                sid, {"cmd": "capture", "path": str(target), "width": 960}
            )

        def done(reply):
            if not reply or not reply.get("ok"):
                show_error(self, "截图失败", f"{reply}\n\n刚登录时请等几秒再试。")
                return
            self.log.ok(f"已截图：{target}")
            self._preview(target)

        self._run_bg(work, done)

    def _preview(self, path) -> None:
        pixmap = QPixmap(str(path))
        if pixmap.isNull():
            show_error(self, "预览失败", f"读不到截图：{path}")
            return
        if pixmap.width() > 900:
            pixmap = pixmap.scaledToWidth(900, Qt.TransformationMode.SmoothTransformation)
        ImageDialog(self, pixmap).exec()

    # ---------------------------------------------------------------- 退出登录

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
                if not ask_yes_no(
                    self, "断开连接",
                    f"断开 {sub.name} 的画面？\n\n"
                    "会话会保留在服务端（程序继续运行），下次登录直接接回，"
                    "不会新建会话。\n\n"
                    "要彻底结束会话，请在设置里打开「退出登录时注销会话」。",
                ):
                    return
            elif not ask_yes_no(
                self, "确认退出登录",
                f"退出 {sub.name} 的登录？\n会话里的程序会全部结束。",
            ):
                return
            if not self._lifecycle_begin(f"退出 {sub.name}"):
                return
            self._progress_begin(f"正在退出 {sub.name}", "断开远程桌面…")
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
                self._progress_end()
                raise
            if keep:
                # 只断开连接，会话保留（程序继续跑），下次登录接回同一会话。
                self._progress_end()
                self._connect_cooldown_until = time.time() + 15
                self._set_status("已断开（会话保留）")
                self.log.info("会话保留中，建议等 15 秒再登录（服务端需要时间释放会话）")
                self.log.ok(f"{sub.name}：已断开画面，会话保留（下次登录直接接回）")
                self.refresh_list()
                self._lifecycle_end()
                return

            # 注销模式：完整门禁流程（后台）——注销→服务端完全释放→安全可用
            user, name = sub.user, sub.name
            self._progress_step("注销会话并等待服务端释放…")
            self.log.info(f"{name}：启动完整注销流程（注销→服务端完全释放→安全可用）")

            def work():
                res = recovery.logoff_until_ready(
                    user, timeout=60.0, log=self.log.info)
                # 注销后加载任务即可删除（账号离线时被触发会挂载配置，导致下次登录卡死）
                try:
                    launcher.remove_tasks(user, self.log)
                except Exception:  # noqa: BLE001
                    pass
                return res

            def done(res):
                self._lifecycle_end()
                self._progress_end()
                if res and res.get("ready"):
                    self._connect_cooldown_until = time.time() + 3
                    self._set_status("已退出登录")
                    self.log.ok(f"{name}：注销流程完成，环境安全，可重新登录")
                else:
                    self._connect_cooldown_until = time.time() + 30
                    self._set_status("退出未完成，请稍后重试")
                    self.log.warn(f"{name}：注销流程未完成（服务端未完全释放），暂不建议登录")
                    self._start_recovery_waiter(sub)
                self.refresh_list()

            self._run_bg(work, done)
            return
        sid = self._session(sub)
        if sid is None:
            show_info(self, "提示", "这个子系统还没有登录")
            return
        if not ask_yes_no(
            self, "确认退出登录",
            f"退出 {sub.name} 的登录？\n整个桌面会关闭，里面的程序全部结束。",
        ):
            return

        if not self._lifecycle_begin(f"退出 {sub.name}"):
            return
        self._progress_begin(f"正在退出 {sub.name}", "注销会话…")

        def work():
            return launcher.logoff_session(sid)

        def done(ok):
            self._lifecycle_end()
            self._progress_end()
            if ok:
                self._set_status("已退出登录")
                self.log.ok(f"已退出登录（会话 #{sid}）")
                launcher.close_client(sub.user)
                self.log.info("已关闭对应的远程桌面窗口")
            else:
                self._set_status("退出登录失败")
                self.log.error(f"退出登录失败（会话 #{sid}），可能需要管理员权限")
            self.refresh_list()
            self.refresh_preview()

        self._run_bg(work, done)

    # ---------------------------------------------------------------- 子系统增删 / 工具

    def on_add(self) -> None:
        dialog = SubsystemDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            # 交给 refresh_list 自己重新读盘：读盘失败时它会保留现有列表。
            self.refresh_list(force=True)

    def on_remove(self) -> None:
        sub = self.selected()
        if not sub:
            return
        if not ask_yes_no(self, "确认", f"从列表里删除「{sub.name}」？\n（不会删除 Windows 账号）"):
            return
        # 正在运行的会话不属于配置文件：删除前先脱离画面并优雅停掉后端，
        # 否则窗口会隐藏但进程/连接仍在后台跑到退出程序。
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
        self._select_id(None)
        self.cfg.subsystems = [s for s in self.cfg.subsystems if s.id != sub.id]
        self._save_cfg()
        self.log.info(f"已删除 {sub.name}")
        self.refresh_list(force=True)

    def on_click_tool(self) -> None:
        sub = self.selected()
        if not sub:
            show_info(self, "提示", "先在列表里选一个子系统")
            return
        sid = self._session(sub)
        if sid is None:
            show_info(self, "提示", "这个子系统还没有登录")
            return
        # 代理没起来时脚本命令只会拿到 None，先补一次（已在跑时是空操作）
        self._ensure_agent_async(sub)
        ClickDialog(self, sub, sid).exec()

    def open_script_editor(self, script_path=None) -> None:
        sub = self.selected()
        if not sub:
            show_info(self, "提示", "先在列表里选一个子系统")
            return
        sid = self._session(sub)
        if sid is None:
            show_info(self, "提示", "这个子系统还没有登录")
            return
        if hasattr(self, "script_bar") and self.script_bar.is_active():
            show_info(self, "提示", "脚本正在运行，请先停止后再编辑。")
            return
        self._ensure_agent_async(sub)
        ScriptDialog(self, sub, sid, script_path).exec()
        if hasattr(self, "script_bar"):
            self.script_bar.refresh_scripts()
            self.script_bar.sync()

    def on_script_tool(self) -> None:
        self.open_script_editor()

    def show_help(self) -> None:
        HelpDialog(self, HELP_TEXT).exec()

    def on_settings(self) -> None:
        SettingsDialog(self).exec()

    def on_change_password(self) -> None:
        sub = self.selected()
        if not sub:
            show_info(self, "提示", "先在左侧选一个子系统")
            return
        PasswordDialog(self, sub).exec()

    # ---------------------------------------------------------------- 提权重启

    def _relaunch_admin(self) -> None:
        if self._relaunching:
            return
        self._relaunching = True
        # 关键：先优雅拆除，再启动新实例。直接退出会硬切断原生宿主 RDP 连接。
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
                "from rdpdeck.qtgui import run;"
                "sys.exit(run())"
            )
            params = subprocess.list2cmdline(["-c", code])
            result = ctypes.windll.shell32.ShellExecuteW(
                None, "runas", sys.executable, params, root, 1
            )
        if result <= 32:
            show_error(self, "提权失败", f"错误码 {result}（可能取消了 UAC）")
            self._relaunching = False
            return
        self._skip_close_handler = True
        self._stop_timers()
        self.close()
        QApplication.quit()

    def _teardown_for_relaunch(self) -> None:
        """提权重启前的轻量拆除：断开画面、优雅停掉客户端，但**不注销会话**。"""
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
        self._embedded = None

    # ---------------------------------------------------------------- 窗口事件 / 关闭

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        event_type = event.type()
        if event_type == QEvent.Type.ActivationChange:
            if self.isActiveWindow():
                self._on_focus()
            self._sync_embedded()
        elif event_type == QEvent.Type.WindowStateChange:
            self._sync_embedded()

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        self._sync_embedded()

    def _on_close(self) -> None:
        """关闭前：先脱离画面（避免挂到正在销毁的窗口上），再**优雅停掉客户端**。"""
        self._waiting_recovery = False
        self._progress_end()
        if hasattr(self, "log_dialog"):
            self.log_dialog.hide()
        if hasattr(self, "script_bar"):
            self.script_bar.shutdown()
        self._stop_timers()
        if self._hotkey_tid:
            try:
                win32.user32.PostThreadMessageW(self._hotkey_tid, WM_QUIT, 0, 0)
            except Exception:  # noqa: BLE001
                pass
            self._hotkey_tid = None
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
                        # 账号下线后加载任务只会带来风险（离线时被触发会挂载配置）。
                        launcher.remove_tasks(item.user, self.log)
                    except Exception:  # noqa: BLE001
                        pass
        else:
            self.log.info("已保留子系统会话（下次启动将直接接回）")
        self._sessions.clear()
        self._overlay_sessions.clear()
        self._backend = None
        self._backend_sub_id = 0
        self._embedded = None
        # 关不掉（未响应 WM_CLOSE）的客户端在退出前再试一次。
        try:
            if backend.retry_orphans():
                self.log.warn("已关闭先前未能关闭的远程桌面窗口")
        except Exception:  # noqa: BLE001
            pass
        for line in launcher.take_activity():
            self.log.warn(line)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._skip_close_handler or self._closing:
            event.accept()
            return
        self._closing = True
        try:
            self._on_close()
        except Exception as exc:  # noqa: BLE001
            self._report_exception(exc)
        finally:
            event.accept()
            QApplication.quit()

class _Dialog(QDialog):
    """统一风格的对话框基类（去掉标题栏问号按钮，QSS 用 #dialog）。"""

    def __init__(self, parent: QWidget | None, title: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.setObjectName("dialog")


class _MessageDialog(_Dialog):
    """与主界面一致的确认/提示对话框，替代原生 QMessageBox。"""

    def __init__(self, parent: QWidget | None, icon: QMessageBox.Icon,
                 title: str, text: str,
                 buttons: list[tuple[str, QMessageBox.ButtonRole]],
                 default_index: int = 0,
                 escape_index: int | None = None) -> None:
        super().__init__(parent, title)
        self._result_index = -1
        self._escape_index = escape_index
        self._buttons: list[QPushButton] = []
        master = getattr(parent, "master", None)
        palette = (getattr(parent, "_pal", None)
                   or getattr(master, "_pal", None)
                   or THEMES[DEFAULT_THEME])
        if icon == QMessageBox.Icon.Warning:
            kind, icon_name, role_color = "warning", "warning", "WARN"
        elif icon == QMessageBox.Icon.Critical:
            kind, icon_name, role_color = "error", "error", "DANGER"
        elif icon == QMessageBox.Icon.Question:
            kind, icon_name, role_color = "question", "question", "ACCENT"
        else:
            kind, icon_name, role_color = "info", "info", "ACCENT"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        card = QFrame(self)
        card.setObjectName("messageCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(12)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(12)
        badge = QLabel(card)
        badge.setObjectName("messageBadge")
        badge.setProperty("kind", kind)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(38, 38)
        badge.setPixmap(_icon(icon_name, palette.get(role_color, "#3346A8"),
                              22).pixmap(QSize(22, 22)))
        top.addWidget(badge, 0, Qt.AlignmentFlag.AlignTop)
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(5)
        heading = QLabel(title, card)
        heading.setObjectName("messageTitle")
        heading.setWordWrap(True)
        body = QLabel(text, card)
        body.setObjectName("messageText")
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        body.setMaximumWidth(430)
        text_col.addWidget(heading)
        text_col.addWidget(body)
        top.addLayout(text_col, 1)
        card_layout.addLayout(top)
        outer.addWidget(card)

        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        button_row.addStretch(1)
        for index, (label, role) in enumerate(buttons):
            button = QPushButton(label, self)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoDefault(False)
            if role == QMessageBox.ButtonRole.DestructiveRole:
                button.setObjectName("btnDanger")
            elif role == QMessageBox.ButtonRole.RejectRole:
                button.setObjectName("btnGhost")
            elif index == default_index:
                button.setObjectName("btnPrimary")
            else:
                button.setObjectName("btnGhost")
            button.clicked.connect(
                lambda checked=False, value=index: self._choose(value))
            self._buttons.append(button)
            button_row.addWidget(button)
        outer.addLayout(button_row)
        if 0 <= default_index < len(self._buttons):
            self._buttons[default_index].setDefault(True)
            self._buttons[default_index].setFocus()

        self.setMinimumWidth(440)
        self.adjustSize()
        _fit_window_size(self, self.width(), self.height(),
                         min_width=440, min_height=160)
        _center_dialog(parent, self)

    @property
    def result_index(self) -> int:
        return self._result_index

    def _choose(self, index: int) -> None:
        self._result_index = index
        self.accept()

    def reject(self) -> None:
        if (self._escape_index is not None
                and 0 <= self._escape_index < len(self._buttons)):
            self._result_index = self._escape_index
        super().reject()


def _group(parent: QWidget, title: str) -> tuple[QFrame, QVBoxLayout]:
    """设置 / 表单里的扁平分组卡片：替代 ttk.LabelFrame。"""
    frame = QFrame(parent)
    frame.setObjectName("groupCard")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(14, 12, 14, 12)
    layout.setSpacing(7)
    label = QLabel(title, frame)
    label.setObjectName("groupTitle")
    layout.addWidget(label)
    return frame, layout


def _hint(parent: QWidget, text: str) -> QLabel:
    label = QLabel(text, parent)
    label.setObjectName("dialogHint")
    label.setWordWrap(True)
    return label


def _dialog_text(parent: QWidget, text: str) -> QLabel:
    label = QLabel(text, parent)
    label.setObjectName("dialogText")
    return label


class _BusySpinner(QWidget):
    """无文本的旋转等待指示。"""

    def __init__(self, parent: QWidget | None = None,
                 host: QWidget | None = None) -> None:
        super().__init__(parent)
        self._host = host
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(36)
        self._timer.timeout.connect(self._advance)
        self.setFixedSize(40, 40)

    def showEvent(self, event) -> None:  # noqa: N802
        self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def _advance(self) -> None:
        self._angle = (self._angle + 30) % 360
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        palette = (getattr(self._host, "_pal", None)
                   or THEMES[DEFAULT_THEME])
        color = QColor(palette.get("ACCENT", "#3346A8"))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.translate(self.width() / 2.0, self.height() / 2.0)
        painter.rotate(self._angle)
        painter.setPen(Qt.PenStyle.NoPen)
        for index in range(10):
            shade = QColor(color)
            shade.setAlpha(35 + index * 22)
            painter.setBrush(shade)
            angle = math.radians(index * 36)
            painter.drawEllipse(
                QPointF(math.cos(angle) * 12, math.sin(angle) * 12),
                1.9, 1.9)
        painter.end()


class _BusyOverlay(QDialog):
    """登录/注销期间覆盖主窗口的进度层。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setObjectName("busyOverlay")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addStretch(1)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        card = QFrame(self)
        card.setObjectName("busyCard")
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 90))
        card.setGraphicsEffect(shadow)
        card.setMinimumWidth(320)
        card.setMaximumWidth(420)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(28, 22, 28, 22)
        card_layout.setSpacing(10)
        self.spinner = _BusySpinner(card, parent)
        self.title = QLabel("", card)
        self.title.setObjectName("busyTitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setWordWrap(True)
        self.step = QLabel("", card)
        self.step.setObjectName("busyStep")
        self.step.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.step.setWordWrap(True)
        card_layout.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignHCenter)
        card_layout.addWidget(self.title)
        card_layout.addWidget(self.step)
        row.addWidget(card)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(1)

    def _cover(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        origin = parent.mapToGlobal(QPoint(0, 0))
        self.setGeometry(QRect(origin, parent.size()))

    def show_busy(self, title: str, step: str = "") -> None:
        self.title.setText(title)
        self.step.setText(step)
        self._cover()
        self.show()
        self.raise_()
        self.activateWindow()

    def set_step(self, step: str) -> None:
        self.step.setText(step)

    def hide_busy(self) -> None:
        self.hide()

    def showEvent(self, event) -> None:  # noqa: N802
        self._cover()
        super().showEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(8, 12, 22, 112))
        painter.end()

    def reject(self) -> None:
        # 进度层不由用户关闭，只由生命周期代码收尾。
        pass

    def closeEvent(self, event) -> None:  # noqa: N802
        event.ignore()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        event.accept()


class _LogDialog(_Dialog):
    """按需打开的运行日志窗口。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, "运行日志")
        self.setModal(False)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        outer.addWidget(_hint(
            self, "登录、连接、脚本等后台操作的详细记录。只有排查问题时才需要查看。"))
        card = QFrame(self)
        card.setObjectName("logCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 8, 12, 8)
        card_layout.setSpacing(2)
        self.log_text = QTextEdit(card)
        self.log_text.setObjectName("logText")
        self.log_text.setReadOnly(True)
        self.log_text.setFrameShape(QFrame.Shape.NoFrame)
        self.log_text.setFont(_mono_font(11))
        self.log_text.document().setDocumentMargin(0)
        self.log_text.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.log_text.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.log_text.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.log_text.setSizePolicy(QSizePolicy.Policy.Expanding,
                                    QSizePolicy.Policy.Expanding)
        card_layout.addWidget(self.log_text, 1)
        outer.addWidget(card, 1)
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.addStretch(1)
        close = QPushButton("关闭", self)
        close.setObjectName("smallButton")
        close.clicked.connect(self.hide)
        footer.addWidget(close)
        outer.addLayout(footer)
        self.resize(760, 480)
        _fit_window_size(self, 760, 480, min_width=520, min_height=320)
        _center_dialog(parent, self)


class SubsystemDialog(_Dialog):
    """添加子系统：名称 / 账号 / 监控进程 / 内存上限（对应 gui.SubsystemDialog）。"""

    def __init__(self, master: "App") -> None:
        super().__init__(master, "添加子系统")
        self.master_app = master
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(12)

        card, v = _group(self, "新建子系统")
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.name_edit = QLineEdit()
        self.user_edit = QLineEdit()
        self.watch_edit = QLineEdit("NRC-Win64-Shipping.exe")
        self.mem_edit = QLineEdit("8192")
        rows = [
            ("名称", self.name_edit, "例如 001 / 游戏一号"),
            ("账号（三位数字）", self.user_edit, "例如 004；账号不存在会自动创建"),
            ("游戏进程名", self.watch_edit, "代理会监视这个进程并自动套内存上限"),
            ("内存上限 MB（0=不限）", self.mem_edit, "0 表示不限制"),
        ]
        for index, (label, edit, placeholder) in enumerate(rows):
            edit.setPlaceholderText(placeholder)
            edit.setMinimumWidth(260)
            grid.addWidget(_dialog_text(card, label), index, 0)
            grid.addWidget(edit, index, 1)
        grid.setColumnStretch(1, 1)
        v.addLayout(grid)
        v.addSpacing(4)
        v.addWidget(_hint(card, "游戏由你手动用登录器启动；代理会监视这个进程名并自动套内存上限。"))
        v.addWidget(_hint(card, "账号不存在会自动创建。登录密码由程序随机生成并用 DPAPI 加密保存，"
                                  "不需要你设置或记住。"))
        outer.addWidget(card)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        cancel = QPushButton("取消")
        cancel.setObjectName("btnGhost")
        cancel.clicked.connect(self.reject)
        save = QPushButton("保存")
        save.setObjectName("btnPrimary")
        save.setDefault(True)
        save.clicked.connect(self._save)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        outer.addLayout(buttons)
        self.adjustSize()
        _center_dialog(master, self)

    def _save(self) -> None:
        name = self.name_edit.text().strip()
        user = self.user_edit.text().strip()
        watch = self.watch_edit.text().strip() or "NRC-Win64-Shipping.exe"
        if not re.fullmatch(r"\d{3}", user):
            show_error(self, "账号不合法", "子系统账号必须是三位数字，例如 001")
            return
        try:
            mem_limit = max(0, int(self.mem_edit.text().strip() or "0"))
        except ValueError:
            mem_limit = 0

        cfg = core.Config.load()
        if core.Config.load_error:
            # 先把账号建了再发现配置写不进去，会留下"孤儿 Windows 账号"。
            show_error(
                self, "配置读取失败",
                f"读取配置出错：{core.Config.load_error}\n\n"
                "为避免覆盖已有子系统，本次未做任何修改。\n"
                "请检查 config.json 是否损坏（可先备份再修复）。")
            return
        # 账号重复时 normalize() 会把新条目的 user 改成下一个空闲账号，但
        # Windows 账号的密码已经按输入的账号重置过了：原子系统会被改密锁死，
        # 新条目又拿到错误的密码。必须在动 Windows 账号之前拦住。
        existing = next((s for s in cfg.subsystems if s.user.lower() == user.lower()), None)
        if existing is not None:
            show_error(
                self, "账号已存在",
                f"账号 {user} 已经分配给子系统「{existing.name}」。\n"
                "请换一个三位数字账号，或直接编辑该子系统。")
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
            show_error(self, "账号设置失败", f"{exc}{hint}")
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
        try:
            cfg.save()
        except OSError as exc:
            show_error(self, "保存失败", str(exc))
            return
        action = "重置" if existed else "创建"
        self.master_app.log.ok(
            f"已添加 {sub.name}（账号 {user}），{action}账号并生成随机密码（已加密保存）")
        self.accept()


class SettingsDialog(_Dialog):
    """设置面板：外观主题、热键、画面编码、诊断、鼠标接管、当前子系统。"""

    def __init__(self, master: "App") -> None:
        super().__init__(master, "设置")
        self.master = master
        self._orig_theme = master._theme
        self._saved = False
        self.sub = master.selected()
        self.depth_box: _ComboBox | None = None
        self.depth_hint: QLabel | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        scroll = QScrollArea(self)
        scroll.setObjectName("dialogScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        inner.setObjectName("dialogScrollInner")
        v = QVBoxLayout(inner)
        v.setContentsMargins(2, 0, 2, 2)
        v.setSpacing(10)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        # --- 外观（主题切换立即生效）
        card, cv = _group(inner, "外观")
        theme_row = QHBoxLayout()
        theme_row.setContentsMargins(0, 0, 0, 0)
        theme_row.setSpacing(8)
        theme_row.addWidget(_dialog_text(card, "界面主题"))
        self.theme_box = _ComboBox(card)
        for key in UI_THEMES:
            self.theme_box.addItem(THEME_LABELS[key], key)
        index = self.theme_box.findData(master._theme)
        if index >= 0:
            self.theme_box.setCurrentIndex(index)
        self.theme_box.setMinimumWidth(190)
        theme_row.addWidget(self.theme_box)
        theme_row.addStretch(1)
        cv.addLayout(theme_row)
        cv.addWidget(_hint(card, "切换后立即生效，并随「保存」写入配置（ui_theme）；取消会恢复原主题。"))
        v.addWidget(card)
        self.theme_box.currentIndexChanged.connect(self._on_theme_changed)

        # --- 热键
        card, cv = _group(inner, "热键")
        mods, vk = parse_hotkey(master.cfg.hotkey)
        self.mods: dict[str, _CheckBox] = {}
        mrow = QHBoxLayout()
        mrow.setContentsMargins(0, 0, 0, 0)
        mrow.setSpacing(12)
        for name, mask in (("Ctrl", MOD_CONTROL), ("Alt", MOD_ALT),
                           ("Shift", MOD_SHIFT), ("Win", MOD_WIN)):
            box = _CheckBox(name, card)
            box.setChecked(bool(mods & mask))
            self.mods[name] = box
            mrow.addWidget(box)
        self.key_box = _KeyPickerButton(card, vk=vk)
        self.key_box.setFixedWidth(124)
        mrow.addWidget(self.key_box)
        mrow.addStretch(1)
        cv.addLayout(mrow)
        cv.addWidget(_hint(card, "用于收回 / 交还子系统鼠标（全局生效）。"))
        v.addWidget(card)

        # --- 画面编码
        card, cv = _group(inner, "画面编码（重新登录后生效）")
        self.gfx_box = _CheckBox("启用 RDPGFX 画面加速通道", card)
        self.gfx_box.setChecked(bool(getattr(master.cfg, "gfx", True)))
        self.avc_box = _CheckBox("启用 H.264（AVC）解码", card)
        self.avc_box.setChecked(bool(getattr(master.cfg, "avc", True)))
        cv.addWidget(self.gfx_box)
        cv.addWidget(self.avc_box)
        cv.addWidget(_hint(
            card,
            "RDPGFX 让服务端按区域编码，比位图少传大量冗余数据；实测帧率 2–5 fps → 26–29 fps。"
            "关闭后回到 1.x 的位图路径。H.264 依赖 RDPGFX，关闭上面那项时自动失效。"))
        self.gfx_box.toggled.connect(self._sync_avc)
        v.addWidget(card)

        # --- 诊断
        card, cv = _group(inner, "诊断")
        self.logoff_close_box = _CheckBox("关闭程序时注销所有会话（推荐，关机不会提示其他用户在用）", card)
        self.logoff_close_box.setChecked(bool(getattr(master.cfg, "logoff_on_close", True)))
        self.logoff_box = _CheckBox("退出登录时注销会话（默认只断开，下次直接接回）", card)
        self.logoff_box.setChecked(bool(getattr(master.cfg, "logoff_on_exit", False)))
        self.log_box = _CheckBox("记录 FreeRDP 日志", card)
        self.log_box.setChecked(bool(getattr(master.cfg, "rdp_log", False)))
        cv.addWidget(self.logoff_close_box)
        cv.addWidget(self.logoff_box)
        cv.addWidget(_hint(
            card,
            "实测注销后新建会话会触发服务端 Winlogon 崩溃（事件 4005），导致后续连接全部激活超时。"
            "保持默认即可长期稳定使用；只有确实要结束会话时才打开。"))
        cv.addWidget(self.log_box)
        cv.addWidget(_hint(
            card,
            "写到 C:\\ProgramData\\RdpDeck\\freerdp.log，排查用；平时不用开，会增加磁盘写入。"))
        v.addWidget(card)

        # --- 鼠标接管
        card, cv = _group(inner, "鼠标接管")
        self.capture_box = _CheckBox("登录时自动接管鼠标", card)
        self.capture_box.setChecked(bool(getattr(master.cfg, "capture_on_connect", False)))
        self.released_box = _CheckBox("释放状态下滑到画面上时仍可交互（点击会进入子系统）", card)
        self.released_box.setChecked(bool(getattr(master.cfg, "released_input", False)))
        cv.addWidget(self.capture_box)
        cv.addWidget(_hint(
            card,
            "勾选：一连上就接管，光标立刻移到画面中心，可以直接操作。\n"
            "不勾选：登录后处于释放态，需要按热键（或点「接管鼠标」）才进入；"
            "按键接管时光标同样会移到画面中心。"))
        cv.addWidget(self.released_box)
        cv.addWidget(_hint(
            card,
            "不勾选：释放后鼠标可以从画面上经过，但点击不会传给子系统，避免误操作。"
            "接管（热键）时光标会被限制在画面内。缩略视图会自动释放。"))
        v.addWidget(card)

        # --- 当前子系统
        if self.sub is not None:
            card, cv = _group(inner, f"当前子系统 · {self.sub.name}")
            line = QHBoxLayout()
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(6)
            line.addWidget(_dialog_text(card, "分辨率"))
            self.res_box = _ComboBox(card)
            for label, rw, rh in RESOLUTION_PRESETS:
                self.res_box.addItem(label, (rw, rh))
            cur = (int(self.sub.width or core.DEFAULT_WIDTH),
                   int(self.sub.height or core.DEFAULT_HEIGHT))
            index = next((i for i, (_l, rw, rh) in enumerate(RESOLUTION_PRESETS)
                          if (rw, rh) == cur), -1)
            if index < 0:
                # 旧配置里的非预设值：选最接近的预设
                index = min(range(len(RESOLUTION_PRESETS)),
                            key=lambda i: abs(RESOLUTION_PRESETS[i][1] - cur[0])
                            + abs(RESOLUTION_PRESETS[i][2] - cur[1]))
            self.res_box.setCurrentIndex(index)
            self.res_box.setMinimumWidth(200)
            line.addWidget(self.res_box)
            line.addStretch(1)
            cv.addLayout(line)
            cv.addWidget(_hint(card, "预设分辨率（16:9 等比例）；画面区按此比例缩放显示，不拉伸。更改需重新登录生效。"))
            line2 = QHBoxLayout()
            line2.setContentsMargins(0, 0, 0, 0)
            line2.setSpacing(6)
            line2.addWidget(_dialog_text(card, "色深"))
            self.depth_box = _ComboBox(card)
            self.depth_box.addItems(["32 位", "16 位"])
            self.depth_box.setCurrentText(f"{int(self.sub.color_depth or 32)} 位")
            self.depth_box.setFixedWidth(96)
            line2.addWidget(self.depth_box)
            line2.addStretch(1)
            cv.addLayout(line2)
            self.depth_hint = _hint(card, "16 位可减轻服务端编码压力；改完需重新登录")
            cv.addWidget(self.depth_hint)
            v.addWidget(card)
        v.addStretch(1)

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        cancel = QPushButton("取消")
        cancel.setObjectName("btnGhost")
        cancel.clicked.connect(self.reject)
        save = QPushButton("保存")
        save.setObjectName("btnPrimary")
        save.setDefault(True)
        save.clicked.connect(self.save)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        outer.addLayout(buttons)
        self._sync_depth()
        _fit_window_size(self, 620, 740, min_width=520, min_height=480)
        _center_dialog(master, self)

    def _on_theme_changed(self, _index: int) -> None:
        key = self.theme_box.currentData()
        if key in THEMES:
            self.master.set_theme(str(key), persist=False)

    def _sync_avc(self) -> None:
        if not self.gfx_box.isChecked():
            self.avc_box.setChecked(False)
        self._sync_depth()

    def _sync_depth(self) -> None:
        """RDPGFX 的表面固定 32 位：开启 GFX 时色深不可选（否则画面会白）。"""
        if self.depth_box is None or self.depth_hint is None:
            return
        if self.gfx_box.isChecked():
            self.depth_box.setCurrentText("32 位")
            self.depth_box.setEnabled(False)
            self.depth_hint.setText(
                "RDPGFX / H.264 固定 32 位色深，色深选项仅在关闭画面加速（位图路径）时有效")
        else:
            self.depth_box.setEnabled(True)
            self.depth_hint.setText("16 位可减轻服务端编码压力；改完需重新登录")

    def reject(self) -> None:
        """取消时把实时预览的主题恢复成打开设置前的主题。"""
        if not self._saved and self._orig_theme in THEMES:
            self.master.set_theme(self._orig_theme, persist=False)
        super().reject()

    def save(self) -> None:
        app = self.master
        parts = [name for name, box in self.mods.items() if box.isChecked()]
        parts.append(self.key_box.currentText())
        combo = "+".join(parts)
        app.cfg.hotkey = combo
        app._apply_hotkey()

        gfx = bool(self.gfx_box.isChecked())
        app.cfg.gfx = gfx
        app.cfg.avc = bool(self.avc_box.isChecked()) and gfx
        app.cfg.rdp_log = bool(self.log_box.isChecked())
        app.cfg.logoff_on_exit = bool(self.logoff_box.isChecked())
        app.cfg.logoff_on_close = bool(self.logoff_close_box.isChecked())
        app.cfg.released_input = bool(self.released_box.isChecked())
        app.cfg.capture_on_connect = bool(self.capture_box.isChecked())
        theme = self.theme_box.currentData()
        if theme in THEMES:
            app.cfg.ui_theme = str(theme)
            app.set_theme(str(theme), persist=False)

        # 对话框可能开了很久，期间 _auto_refresh 会整体替换 app.cfg，
        # 手里这个 self.sub 可能已经是孤儿对象：按 id 重新取一次。
        target = None
        if self.sub is not None:
            target = app.cfg.find(self.sub.id) or self.sub
            res = self.res_box.currentData() if hasattr(self, "res_box") else None
            if isinstance(res, (tuple, list)) and len(res) == 2:
                target.width, target.height = int(res[0]), int(res[1])
                if hasattr(app, "stage_host"):
                    app.stage_host.set_aspect(target.width, target.height)
            # GFX 开启时色深被强制 32，不要覆盖用户原先的选择（关掉 GFX 后还要用）
            if not gfx and self.depth_box is not None:
                target.color_depth = 16 if self.depth_box.currentText().startswith("16") else 32

        if not app._save_cfg():
            return
        self._saved = True
        app.log.ok(f"设置已保存（热键 {combo}"
                   + (f"，编码 {'GFX' if gfx else '位图'}"
                      + ("+H.264" if app.cfg.avc else "") + "）"))
        if self.sub is not None and self.sub.id in app._sessions:
            app.log.info("分辨率 / 色深 / 编码的改动需要重新登录才生效")
        self.accept()


class PasswordDialog(_Dialog):
    """改密码：先落盘新密码，再改 Windows 账号密码；失败回滚。"""

    def __init__(self, master: "App", sub: core.Subsystem) -> None:
        super().__init__(master, f"修改密码 · {sub.name}")
        self.master = master
        self.sub = sub
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)
        outer.addWidget(_dialog_text(self, f"账号 {sub.user} 的新密码"))
        self.pwd_edit = QLineEdit(self)
        self.pwd_edit.setMinimumWidth(280)
        self.pwd_edit.setPlaceholderText("输入新密码")
        outer.addWidget(self.pwd_edit)
        outer.addWidget(_hint(self, "会同时修改 Windows 账号密码并保存到配置。"))
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch(1)
        cancel = QPushButton("取消")
        cancel.setObjectName("btnGhost")
        cancel.clicked.connect(self.reject)
        save = QPushButton("保存")
        save.setObjectName("btnPrimary")
        save.setDefault(True)
        save.clicked.connect(self.save)
        buttons.addWidget(cancel)
        buttons.addWidget(save)
        outer.addLayout(buttons)
        self.adjustSize()
        _center_dialog(master, self)

    def save(self) -> None:
        password = self.pwd_edit.text().strip()
        if not password:
            show_error(self, "密码为空", "请输入新密码")
            return
        # 顺序很重要：先确认配置可读、把新密码加密落盘，再改 Windows 密码。
        # 反过来做的话，一旦写配置失败，账号密码已变、管理器却还存旧密码，就再也登不进去。
        cfg = core.Config.load()
        if core.Config.load_error:
            show_error(
                self, "修改失败",
                f"读取配置出错：{core.Config.load_error}\n为避免覆盖已有子系统，未做任何修改。")
            return
        target = cfg.find(self.sub.id)
        previous = target.password if target is not None else ""
        if target is not None:
            target.password = core.protect(password)
            try:
                cfg.save()
            except OSError as exc:
                show_error(self, "修改失败", f"保存配置失败：{exc}")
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
            show_error(self, "修改失败", str(exc))
            return
        self.master.log.ok(f"{self.sub.name} 的密码已更新")
        self.accept()


class KeyPickerDialog(_Dialog):
    """弹出式键盘布局选键面板（点击按键即选中）。"""

    def __init__(self, parent: QWidget | None, current_vk: int = 0) -> None:
        super().__init__(parent, "选择按键")
        self.result_vk = 0
        self._current_vk = int(current_vk or 0)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.addWidget(_dialog_text(self, "点击键盘布局上的按键"))
        header.addStretch(1)
        current = QLabel(f"当前：{vk_name(self._current_vk)}", self)
        current.setObjectName("dialogHint")
        header.addWidget(current)
        outer.addLayout(header)

        keyboard = QWidget(self)
        kb = QVBoxLayout(keyboard)
        kb.setContentsMargins(0, 0, 0, 0)
        kb.setSpacing(5)
        rows = [
            [("Esc", 46)] + [(f"F{i}", 40) for i in range(1, 13)],
            [(str(i), 38) for i in range(1, 10)] + [("0", 38), ("Backspace", 74)],
            [("Tab", 46)] + [(ch, 38) for ch in "QWERTYUIOP"] + [("CapsLock", 82)],
            [("Shift", 72)] + [(ch, 38) for ch in "ASDFGHJKL"] + [("Enter", 72)],
            [("Shift", 72)] + [(ch, 38) for ch in "ZXCVBNM"] + [("Shift", 72)],
            [("Ctrl", 52), ("Alt", 52), ("Space", 180), ("Insert", 56),
             ("Delete", 56), ("Home", 56), ("End", 56)],
            [("PageUp", 62), ("PageDown", 74), ("↑", 48), ("↓", 48),
             ("←", 48), ("→", 48), ("PrintScreen", 84)],
        ]
        self._rows_buttons: list[list[QPushButton]] = []
        self._button_vk: dict[QPushButton, int] = {}
        for row in rows:
            line = QHBoxLayout()
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(5)
            row_buttons: list[QPushButton] = []
            for label, width in row:
                vk = KEYS[label]
                button = QPushButton(label, keyboard)
                button.setObjectName("keyButton")
                button.setFixedSize(width, 34)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                if vk == self._current_vk:
                    button.setProperty("selected", True)
                button.setToolTip(f"{label} · VK {vk}")
                button.clicked.connect(
                    lambda checked=False, value=vk: self._choose(value))
                button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                button.installEventFilter(self)
                self._button_vk[button] = vk
                row_buttons.append(button)
                line.addWidget(button)
            line.addStretch(1)
            kb.addLayout(line)
            self._rows_buttons.append(row_buttons)
        outer.addWidget(keyboard)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.addWidget(_hint(self, "点击即选中并关闭；按 Esc 取消。"))
        footer.addStretch(1)
        cancel = QPushButton("取消", self)
        cancel.setObjectName("smallButton")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        outer.addLayout(footer)
        self.setMinimumWidth(620)
        current_button = next(
            (button for button, vk in self._button_vk.items()
             if vk == self._current_vk), None)
        if current_button is None and self._rows_buttons:
            current_button = self._rows_buttons[0][0]
        if current_button is not None:
            current_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            current_button.setFocus(Qt.FocusReason.TabFocusReason)
        self.adjustSize()
        _center_dialog(parent, self)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if (event.type() == QEvent.Type.KeyPress
                and isinstance(obj, QPushButton) and obj in self._button_vk):
            key = event.key()
            if key in (Qt.Key.Key_Left, Qt.Key.Key_Right,
                       Qt.Key.Key_Up, Qt.Key.Key_Down):
                self._move_key_focus(key)
                event.accept()
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                self._choose(self._button_vk[obj])
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def _move_key_focus(self, key) -> None:
        current = QApplication.focusWidget()
        if not isinstance(current, QPushButton) or current not in self._button_vk:
            return
        row_index = col_index = -1
        for row_no, buttons in enumerate(self._rows_buttons):
            if current in buttons:
                row_index = row_no
                col_index = buttons.index(current)
                break
        if row_index < 0:
            return
        buttons = self._rows_buttons[row_index]
        target = current
        if key == Qt.Key.Key_Left:
            target = buttons[max(0, col_index - 1)]
        elif key == Qt.Key.Key_Right:
            target = buttons[min(len(buttons) - 1, col_index + 1)]
        else:
            next_row = row_index + (-1 if key == Qt.Key.Key_Up else 1)
            if 0 <= next_row < len(self._rows_buttons):
                target_buttons = self._rows_buttons[next_row]
                if target_buttons:
                    current_x = current.mapTo(
                        self, current.rect().center()).x()
                    target = min(
                        target_buttons,
                        key=lambda button: abs(
                            button.mapTo(self, button.rect().center()).x()
                            - current_x))
        if target is current:
            return
        current.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        target.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        target.setFocus(Qt.FocusReason.TabFocusReason)

    def _choose(self, vk: int) -> None:
        self.result_vk = int(vk)
        self.accept()


class _KeyPickerButton(QPushButton):
    """显示当前按键；点击打开键盘布局选键面板。"""

    currentTextChanged = Signal(str)

    def __init__(self, parent: QWidget | None = None, vk: int = 0x46) -> None:
        super().__init__(parent)
        try:
            self._vk = int(vk) if 1 <= int(vk) <= 254 else 0x46
        except (TypeError, ValueError):
            self._vk = 0x46
        self.setObjectName("keyPicker")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self._pick)
        self._refresh_text()

    def _refresh_text(self) -> None:
        self.setText(f"{vk_name(self._vk)}  ▾")
        self.setToolTip("点击打开键盘布局选择按键")

    def current_vk(self) -> int:
        return self._vk

    def currentText(self) -> str:  # noqa: N802（兼容 QComboBox 调用）
        return vk_name(self._vk)

    def set_vk(self, vk: int) -> None:
        try:
            value = int(vk)
        except (TypeError, ValueError):
            return
        if value == self._vk:
            self._refresh_text()
            return
        self._vk = value
        self._refresh_text()
        self.currentTextChanged.emit(self.currentText())

    def setCurrentText(self, text: str) -> None:  # noqa: N802
        vk = vk_from_name(text)
        if vk is not None:
            self.set_vk(vk)

    def _pick(self) -> None:
        dialog = KeyPickerDialog(self.window(), self._vk)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.result_vk:
            self.set_vk(dialog.result_vk)


class _ScriptStepTable(QTableWidget):
    """脚本步骤表：支持拖拽排序和表格内快捷键。"""

    delete_requested = Signal()
    duplicate_requested = Signal()
    move_requested = Signal(int)
    undo_requested = Signal()
    redo_requested = Signal()
    reorder_requested = Signal(int, int)
    drag_started = Signal(int)
    drag_moved = Signal(int, int)
    drag_finished = Signal(bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(0, 3, parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalHeaderLabels(["#", "类型", "步骤属性"])
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(40)
        self.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(0, 40)
        self.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(1, 64)
        self.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setShowGrid(False)
        self.setMinimumHeight(200)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(False)
        self.setDragDropOverwriteMode(False)

    def focusInEvent(self, event) -> None:  # noqa: N802
        parent = self.parentWidget()
        if parent is not None:
            parent.setProperty("focused", True)
            _repolish_tree(parent)
        super().focusInEvent(event)

    def focusOutEvent(self, event) -> None:  # noqa: N802
        parent = self.parentWidget()
        if parent is not None:
            parent.setProperty("focused", False)
            _repolish_tree(parent)
        super().focusOutEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        key = event.key()
        if key == Qt.Key.Key_Delete:
            self.delete_requested.emit()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_D:
            self.duplicate_requested.emit()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Z:
            (self.redo_requested if shift else self.undo_requested).emit()
            event.accept()
            return
        if ctrl and key == Qt.Key.Key_Y:
            self.redo_requested.emit()
            event.accept()
            return
        if alt and key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.move_requested.emit(-1 if key == Qt.Key.Key_Up else 1)
            event.accept()
            return
        super().keyPressEvent(event)

    def startDrag(self, supportedActions) -> None:  # noqa: N802
        """使用自己的 QDrag，避免 QAbstractItemView 在拖拽结束后再删一次源行。

        自定义 dropEvent 已经通过 reorder_requested 重建了步骤表；如果调用
        QAbstractItemView 的默认 startDrag，它在 MoveAction 结束后还会执行
        clearOrRemove()，把被拖动的源行从模型里删掉，于是步骤会在预览中消失。
        """
        rows = sorted({index.row() for index in self.selectedIndexes()})
        if not rows:
            return
        indexes = []
        for row in rows:
            for column in range(self.columnCount()):
                index = self.model().index(row, column)
                if index.isValid():
                    indexes.append(index)
        mime = self.model().mimeData(indexes)
        if mime is None:
            return
        drag = QDrag(self)
        drag.setMimeData(mime)
        # 不显示跟随鼠标的整行截图；拖动预览只在步骤表内部完成。
        blank = QPixmap(1, 1)
        blank.fill(Qt.GlobalColor.transparent)
        drag.setPixmap(blank)
        drag.setHotSpot(QPoint(0, 0))
        self.drag_started.emit(rows[0])
        result = drag.exec(Qt.DropAction.MoveAction,
                           Qt.DropAction.MoveAction)
        self.drag_finished.emit(result == Qt.DropAction.MoveAction)

    def _drop_target(self, event) -> int:
        pos = event.position().toPoint()
        target = self.rowAt(pos.y())
        if target < 0:
            target = max(0, self.rowCount() - 1) if pos.y() > 0 else 0
        return target

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.source() is not self:
            event.ignore()
            return
        rows = sorted({index.row() for index in self.selectedIndexes()})
        if rows:
            self.drag_moved.emit(rows[0], self._drop_target(event))
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()

    def dropEvent(self, event) -> None:  # noqa: N802
        if event.source() is not self:
            event.ignore()
            return
        rows = sorted({index.row() for index in self.selectedIndexes()})
        if rows:
            self.drag_moved.emit(rows[0], self._drop_target(event))
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()


class _StepRowEditor(QWidget):
    """直接嵌在步骤表里的行内属性编辑器。"""

    changed = Signal(int, dict)
    activated = Signal(int)

    def __init__(self, dialog: "ScriptDialog", row: int, step: dict) -> None:
        super().__init__(dialog)
        self._dialog = dialog
        self._row = row
        self._kind = str(step.get("t") or "")
        self._line_edits: list[QLineEdit] = []
        self._activation_widgets: list[QWidget] = []
        self._drag_origin: QPoint | None = None
        self._updating = True
        self.setObjectName("stepRowEditor")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)

        def label(text: str) -> QLabel:
            widget = QLabel(text, self)
            widget.setObjectName("rowFieldLabel")
            self._activation_widgets.append(widget)
            return widget

        def line(text: str, width: int) -> QLineEdit:
            widget = QLineEdit(text, self)
            widget.setObjectName("rowEdit")
            widget.setFixedWidth(width)
            self._line_edits.append(widget)
            self._activation_widgets.append(widget)
            return widget

        def combo(items: list[str], width: int) -> _ComboBox:
            widget = _ComboBox(self)
            widget.setObjectName("rowCombo")
            widget.addItems(items)
            widget.setFixedWidth(width)
            self._activation_widgets.append(widget)
            return widget

        if self._kind == "click":
            self.x_edit = line(str(step.get("x", 0)), 56)
            self.y_edit = line(str(step.get("y", 0)), 56)
            self.button_box = combo(["左键", "右键", "中键"], 86)
            self.button_box.setCurrentText({
                "left": "左键", "right": "右键", "middle": "中键",
            }.get(step.get("button"), "左键"))
            self.wait_edit = line(str(step.get("wait", 0)), 56)
            for widget in (label("X"), self.x_edit, label("Y"), self.y_edit,
                           self.button_box, label("等待"), self.wait_edit):
                layout.addWidget(widget)
        elif self._kind == "key":
            self.key_button = _KeyPickerButton(self, vk=int(step.get("vk", 0)))
            self.key_button.setProperty("row", True)
            self.key_button.setFixedWidth(128)
            self._activation_widgets.append(self.key_button)
            self.action_box = combo(["按下", "抬起"], 76)
            self.action_box.setCurrentText(
                "按下" if step.get("down") else "抬起")
            self.wait_edit = line(str(step.get("wait", 0)), 56)
            for widget in (self.key_button, self.action_box,
                           label("等待"), self.wait_edit):
                layout.addWidget(widget)
        elif self._kind == "delay":
            self.ms_edit = line(str(step.get("ms", 0)), 72)
            for widget in (label("延时"), self.ms_edit, label("ms")):
                layout.addWidget(widget)
        else:
            layout.addWidget(label(f"未知步骤：{self._kind}"))

        self.error = QLabel("", self)
        self.error.setObjectName("rowError")
        self.error.hide()
        layout.addWidget(self.error)
        layout.addStretch(1)
        for widget in self._activation_widgets:
            widget.installEventFilter(self)
        if self._kind in ("click", "key"):
            for widget in self._line_edits:
                widget.editingFinished.connect(self._emit)
            for widget in self.findChildren(_ComboBox):
                widget.currentTextChanged.connect(self._emit)
            if self._kind == "key":
                self.key_button.currentTextChanged.connect(self._emit)
        elif self._kind == "delay":
            self.ms_edit.editingFinished.connect(self._emit)
        self._updating = False

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.FocusIn):
            self.activated.emit(self._row)
        return super().eventFilter(obj, event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self._drag_origin = (event.position().toPoint()
                             if event.button() == Qt.MouseButton.LeftButton
                             else None)
        self.activated.emit(self._row)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if (self._drag_origin is not None
                and event.buttons() & Qt.MouseButton.LeftButton
                and (event.position().toPoint() - self._drag_origin)
                .manhattanLength() >= QApplication.startDragDistance()):
            self._drag_origin = None
            self._dialog.table.startDrag(Qt.DropAction.MoveAction)
            return
        super().mouseMoveEvent(event)

    def _clear_invalid(self) -> None:
        for widget in self._line_edits:
            if bool(widget.property("invalid")):
                widget.setProperty("invalid", False)
                _repolish_tree(widget)
        self.error.clear()
        self.error.hide()

    def _emit(self, *_args) -> None:
        if self._updating:
            return
        self._clear_invalid()
        errors: list[str] = []

        def read(widget: QLineEdit, name: str) -> int | None:
            try:
                value = int(widget.text())
            except (TypeError, ValueError):
                value = None
            if value is None or value < 0:
                widget.setProperty("invalid", True)
                _repolish_tree(widget)
                errors.append(f"{name}必须是非负整数")
                return None
            return value

        if self._kind == "click":
            x = read(self.x_edit, "X ")
            y = read(self.y_edit, "Y ")
            wait = read(self.wait_edit, "等待时间")
            if errors:
                self.error.setText("；".join(errors))
                self.error.show()
                return
            new = {"t": "click", "x": x, "y": y,
                   "button": {"左键": "left", "右键": "right", "中键": "middle"}.get(
                       self.button_box.currentText(), "left"),
                   "wait": wait}
        elif self._kind == "key":
            wait = read(self.wait_edit, "等待时间")
            vk = self.key_button.current_vk()
            if not 1 <= vk <= 254:
                errors.append("按键无效")
            if errors:
                self.error.setText("；".join(errors))
                self.error.show()
                return
            new = {"t": "key", "vk": vk,
                   "down": self.action_box.currentText() == "按下",
                   "wait": wait}
        elif self._kind == "delay":
            ms = read(self.ms_edit, "延时")
            if errors:
                self.error.setText("；".join(errors))
                self.error.show()
                return
            new = {"t": "delay", "ms": ms}
        else:
            return
        self.changed.emit(self._row, new)

    def focus_first(self) -> None:
        if self._kind == "click":
            self.x_edit.setFocus()
            self.x_edit.selectAll()
        elif self._kind == "key":
            self.key_button.setFocus()
        elif self._kind == "delay":
            self.ms_edit.setFocus()
            self.ms_edit.selectAll()


class _ScriptPreview(QFrame):
    """脚本执行顺序预览：时间线芯片 + 只高亮的模拟播放。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("scriptPreview")
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Fixed)
        self._slots: list[dict] = []
        self._chips: list[QFrame] = []
        self._sim_ranges: list[tuple[int, int]] = []
        self._sim_total = 0
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)
        self._elapsed = QElapsedTimer()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        title = QLabel("执行顺序预览", self)
        title.setObjectName("previewTitle")
        self.summary = QLabel("", self)
        self.summary.setObjectName("previewSummary")
        self.summary.setSizePolicy(QSizePolicy.Policy.Ignored,
                                   QSizePolicy.Policy.Preferred)
        self.play = QPushButton("模拟播放", self)
        self.play.setObjectName("smallButton")
        self.play.setToolTip("只高亮步骤，不发送输入；时间按当前等待/延时估算")
        self.play.clicked.connect(self.toggle)
        head.addWidget(title)
        head.addWidget(self.summary, 1)
        head.addWidget(self.play)
        outer.addLayout(head)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("previewScroll")
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFixedHeight(76)
        self.strip = QWidget(self.scroll)
        self.strip.setObjectName("previewStrip")
        self.strip.setFixedHeight(62)
        self.strip_layout = QHBoxLayout(self.strip)
        self.strip_layout.setContentsMargins(2, 2, 2, 2)
        self.strip_layout.setSpacing(6)
        self.strip_layout.addStretch(1)
        self.scroll.setWidget(self.strip)
        outer.addWidget(self.scroll)

    def set_slots(self, slots: list[dict], summary: str) -> None:
        self.stop()
        self._slots = list(slots)
        self.summary.setText(summary)
        while self.strip_layout.count():
            item = self.strip_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._chips = []
        self._sim_ranges = []
        self._sim_total = 0
        fm = self.fontMetrics()
        for index, slot in enumerate(self._slots):
            title_text = f"{index + 1:02d}  {slot['title']}"
            detail_text = str(slot.get("detail") or "")
            chip = QFrame(self.strip)
            chip.setObjectName("previewChip")
            chip.setProperty("kind", slot.get("kind", "delay"))
            chip.setProperty("active", False)
            chip_layout = QVBoxLayout(chip)
            chip_layout.setContentsMargins(9, 4, 9, 4)
            chip_layout.setSpacing(0)
            title = QLabel(title_text, chip)
            title.setObjectName("previewChipTitle")
            detail = QLabel(detail_text, chip)
            detail.setObjectName("previewChipDetail")
            chip_layout.addWidget(title)
            chip_layout.addWidget(detail)
            width = max(100, fm.horizontalAdvance(title_text) + 22,
                        fm.horizontalAdvance(detail_text) + 22)
            chip.setFixedSize(width, 56)
            chip.setToolTip(
                f"{title_text} · {detail_text} · 开始 {int(slot['start'])} ms")
            self.strip_layout.addWidget(chip)
            self._chips.append(chip)
            visible_ms = max(90, int(slot["end"] - slot["start"]))
            self._sim_ranges.append((self._sim_total,
                                     self._sim_total + visible_ms))
            self._sim_total += visible_ms
        total_width = sum(chip.width() for chip in self._chips)
        total_width += max(0, len(self._chips) - 1) * 6 + 8
        self.strip.setFixedWidth(max(1, total_width))
        self.play.setEnabled(bool(self._slots))
        if not self._slots:
            self.summary.setText("添加步骤后即可预览")

    def toggle(self) -> None:
        if self._timer.isActive():
            self.stop()
        elif self._slots:
            self._elapsed.start()
            self._timer.start()
            self.play.setText("停止预览")
            self._tick()

    def stop(self) -> None:
        if self._timer.isActive():
            self._timer.stop()
        self.play.setText("模拟播放")
        self._set_active(-1)

    def _set_active(self, index: int) -> None:
        for i, chip in enumerate(self._chips):
            active = i == index
            if bool(chip.property("active")) != active:
                chip.setProperty("active", active)
                _repolish_tree(chip)
        if 0 <= index < len(self._chips):
            chip = self._chips[index]
            self.scroll.ensureVisible(chip.x() + chip.width() // 2, 28,
                                      chip.width() // 2 + 2, 0)

    def _tick(self) -> None:
        now = self._elapsed.elapsed()
        for index, (start, end) in enumerate(self._sim_ranges):
            if start <= now < end:
                self._set_active(index)
                return
        if now >= self._sim_total:
            self.stop()

    def cleanup(self) -> None:
        self.stop()


class ScriptDialog(_Dialog):
    """脚本编辑器：脚本库抽屉 + 内联步骤表 + 时间线预览 + 播放控制。"""

    def __init__(self, master: "App", sub: core.Subsystem, sid: int,
                 script_path: Path | str | None = None) -> None:
        super().__init__(master, f"脚本 · {sub.name}")
        self.master = master
        self.sub = sub
        self.sid = sid
        self.steps: list[dict] = []
        self._script_path: Path | None = None
        self._scripts_dir = core.data_dir() / "scripts"
        self._undo_stack: list[list[dict]] = []
        self._redo_stack: list[list[dict]] = []
        self._saved_state: dict = {}
        self._alive = True
        self._cleaned = False
        self._logged_failure = False
        self._starting = False
        self._stopping = False
        self._running = False
        self._stop_failed = False
        self._poll_failures = 0
        self._run_state = "idle"
        self._polling = False
        self._gen = 0
        self._drag_original: list[dict] | None = None
        self._drag_source = 0
        self._drag_visual_row: int | None = None
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1000)
        self._poll_timer.timeout.connect(self._poll_tick)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(12)

        # ---- 左侧：脚本库收拢栏
        rail = QWidget(self)
        rail.setFixedWidth(48)
        rail_layout = QVBoxLayout(rail)
        rail_layout.setContentsMargins(4, 4, 4, 4)
        rail_layout.setSpacing(6)
        self.library_toggle = QToolButton(rail)
        self.library_toggle.setObjectName("libraryToggle")
        self.library_toggle.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.library_toggle.setIconSize(QSize(18, 18))
        self.library_toggle.setIcon(
            _icon("library", master._pal.get("MUTED", "#6B7280"), 18))
        self.library_toggle.setFixedSize(40, 54)
        self.library_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.library_toggle.setToolTip("脚本库")
        self.library_toggle.clicked.connect(self._toggle_library)
        rail_layout.addWidget(self.library_toggle, 0,
                              Qt.AlignmentFlag.AlignHCenter)
        rail_layout.addStretch(1)
        body.addWidget(rail, 0)

        self.main_widget = QWidget(self)
        right = QVBoxLayout(self.main_widget)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(6)
        body.addWidget(self.main_widget, 1)
        self.library_drawer: QFrame | None = None
        self._library_open = False

        run_bar = QFrame(self)
        run_bar.setObjectName("runBar")
        run_layout = QHBoxLayout(run_bar)
        run_layout.setContentsMargins(12, 10, 12, 10)
        run_layout.setSpacing(10)
        self.state_pill = Pill("未运行", "idle", "lg", run_bar)
        self.status = QLabel("", run_bar)
        self.status.setObjectName("scriptStatus")
        self.status.setWordWrap(True)
        self.once_box = _CheckBox("只跑一遍", run_bar)
        self.start_button = QPushButton("开始", run_bar)
        self.start_button.setObjectName("runStart")
        self.start_button.clicked.connect(self.start)
        self.stop_button = QPushButton("停止", run_bar)
        self.stop_button.setObjectName("runStop")
        self.stop_button.clicked.connect(self.stop)
        run_layout.addWidget(self.state_pill)
        run_layout.addWidget(self.status, 1)
        run_layout.addWidget(self.once_box)
        run_layout.addWidget(self.start_button)
        run_layout.addWidget(self.stop_button)
        right.addWidget(run_bar)

        options = QHBoxLayout()
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(6)
        self.jitter_edit = QLineEdit("0", self)
        self.jitter_edit.setFixedWidth(48)
        self.delay_edit = QLineEdit("5", self)
        self.delay_edit.setFixedWidth(48)
        self.save_btn = QPushButton("保存", self)
        self.save_as_btn = QPushButton("另存为…", self)
        for button in (self.save_btn, self.save_as_btn):
            button.setObjectName("smallButton")
        self.save_btn.clicked.connect(self.save)
        self.save_as_btn.clicked.connect(self.save_as)
        options.addWidget(_dialog_text(self, "点击抖动(px)"))
        options.addWidget(self.jitter_edit)
        options.addWidget(_dialog_text(self, "随机延时±ms"))
        options.addWidget(self.delay_edit)
        options.addStretch(1)
        options.addWidget(self.save_btn)
        options.addWidget(self.save_as_btn)
        right.addLayout(options)

        self.table_frame = QFrame(self)
        self.table_frame.setObjectName("tableFrame")
        table_layout = QVBoxLayout(self.table_frame)
        table_layout.setContentsMargins(1, 1, 1, 1)
        table_layout.setSpacing(0)
        self.table = _ScriptStepTable(self.table_frame)
        table_layout.addWidget(self.table)
        self.table.delete_requested.connect(self.delete)
        self.table.duplicate_requested.connect(self.duplicate)
        self.table.move_requested.connect(self.move)
        self.table.undo_requested.connect(self.undo)
        self.table.redo_requested.connect(self.redo)
        self.table.reorder_requested.connect(self._reorder)
        self.table.drag_started.connect(self._on_drag_started)
        self.table.drag_moved.connect(self._on_drag_moved)
        self.table.drag_finished.connect(self._on_drag_finished)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.setToolTip(
            "拖动 # 列、类型列或行空白处可在表内实时调整顺序；Alt+↑/↓ 移动；"
            "Ctrl+D 复制；Delete 删除；"
            "Ctrl+Z/Y 撤销/重做")
        right.addWidget(self.table_frame, 1)

        tools = QHBoxLayout()
        tools.setContentsMargins(0, 0, 0, 0)
        tools.setSpacing(6)
        self.move_up_btn = QPushButton("上移", self)
        self.move_down_btn = QPushButton("下移", self)
        self.duplicate_btn = QPushButton("复制", self)
        self.delete_step_btn = QPushButton("删除", self)
        self.clear_btn = QPushButton("清空", self)
        self.move_up_btn.setToolTip("上移所选步骤 (Alt+↑)")
        self.move_down_btn.setToolTip("下移所选步骤 (Alt+↓)")
        self.duplicate_btn.setToolTip("复制所选步骤并插到其后 (Ctrl+D)")
        self.delete_step_btn.setToolTip("删除所选步骤 (Delete)")
        self.move_up_btn.clicked.connect(lambda: self.move(-1))
        self.move_down_btn.clicked.connect(lambda: self.move(1))
        self.duplicate_btn.clicked.connect(self.duplicate)
        self.delete_step_btn.clicked.connect(self.delete)
        self.clear_btn.clicked.connect(self.clear)
        self.add_click_btn = QPushButton("＋ 点击", self)
        self.add_key_btn = QPushButton("＋ 按键", self)
        self.add_delay_btn = QPushButton("＋ 延时", self)
        self.add_click_btn.setToolTip("在所选步骤后插入点击，默认使用捕获点")
        self.add_key_btn.setToolTip("在所选步骤后插入按键")
        self.add_delay_btn.setToolTip("在所选步骤后插入延时")
        self.add_click_btn.clicked.connect(self.add_click)
        self.add_key_btn.clicked.connect(self.add_key)
        self.add_delay_btn.clicked.connect(self.add_delay)
        for button in (self.add_click_btn, self.add_key_btn, self.add_delay_btn,
                       self.move_up_btn, self.move_down_btn, self.duplicate_btn,
                       self.delete_step_btn, self.clear_btn):
            button.setObjectName(
                "smallDanger" if button in (self.delete_step_btn, self.clear_btn)
                else "smallButton")
            tools.addWidget(button)
        tools.addStretch(1)
        self.undo_btn = QPushButton("撤销", self)
        self.redo_btn = QPushButton("重做", self)
        self.undo_btn.setToolTip("撤销步骤修改 (Ctrl+Z)")
        self.redo_btn.setToolTip("重做步骤修改 (Ctrl+Y / Ctrl+Shift+Z)")
        self.undo_btn.clicked.connect(self.undo)
        self.redo_btn.clicked.connect(self.redo)
        for button in (self.undo_btn, self.redo_btn):
            button.setObjectName("smallButton")
            tools.addWidget(button)
        self._step_buttons = [self.move_up_btn, self.move_down_btn,
                              self.duplicate_btn, self.delete_step_btn]
        right.addLayout(tools)

        self.preview = _ScriptPreview(self)
        right.addWidget(self.preview, 0)

        # ---- 底部
        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(8)
        bottom.addWidget(_hint(
            self, "快捷键：Ctrl+S 保存 · Ctrl+O 打开 · Ctrl+Z/Y 撤销/重做"))
        bottom.addStretch(1)
        close_button = QPushButton("关闭", self)
        close_button.setObjectName("smallButton")
        close_button.clicked.connect(self.reject)
        bottom.addWidget(close_button)
        right.addLayout(bottom)
        outer.addLayout(body)

        # ---- 脚本库抽屉（覆盖在主编辑区左侧，默认收起）
        self.library_drawer = QFrame(self.main_widget)
        self.library_drawer.setObjectName("scriptLibraryDrawer")
        self.library_drawer.hide()
        shadow = QGraphicsDropShadowEffect(self.library_drawer)
        shadow.setBlurRadius(24)
        shadow.setOffset(4, 6)
        shadow.setColor(QColor(0, 0, 0, 80))
        self.library_drawer.setGraphicsEffect(shadow)
        drawer = QVBoxLayout(self.library_drawer)
        drawer.setContentsMargins(12, 10, 12, 10)
        drawer.setSpacing(6)
        drawer_head = QHBoxLayout()
        drawer_head.setContentsMargins(0, 0, 0, 0)
        drawer_head.setSpacing(6)
        drawer_title = QLabel("脚本库", self.library_drawer)
        drawer_title.setObjectName("previewTitle")
        self.library_close = QPushButton("×", self.library_drawer)
        self.library_close.setObjectName("smallButton")
        self.library_close.setFixedSize(26, 26)
        self.library_close.clicked.connect(self._close_library)
        drawer_head.addWidget(drawer_title)
        drawer_head.addStretch(1)
        drawer_head.addWidget(self.library_close)
        drawer.addLayout(drawer_head)
        self.search_edit = QLineEdit(self.library_drawer)
        self.search_edit.setPlaceholderText("搜索脚本…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._filter_library)
        drawer.addWidget(self.search_edit)
        self.script_list = QListWidget(self.library_drawer)
        self.script_list.setObjectName("scriptLibrary")
        self.script_list.itemClicked.connect(self._on_library_clicked)
        self.script_list.itemActivated.connect(self._on_library_clicked)
        drawer.addWidget(self.script_list, 1)
        lib_buttons = QGridLayout()
        lib_buttons.setContentsMargins(0, 0, 0, 0)
        lib_buttons.setHorizontalSpacing(5)
        lib_buttons.setVerticalSpacing(5)
        self.new_btn = QPushButton("新建", self.library_drawer)
        self.open_btn = QPushButton("打开…", self.library_drawer)
        self.delete_btn = QPushButton("删除", self.library_drawer)
        for button in (self.new_btn, self.open_btn, self.delete_btn):
            button.setObjectName("smallButton")
        self.delete_btn.setObjectName("smallDanger")
        self.new_btn.clicked.connect(self.new_script)
        self.open_btn.clicked.connect(self.load)
        self.delete_btn.clicked.connect(self.delete_script)
        lib_buttons.addWidget(self.new_btn, 0, 0)
        lib_buttons.addWidget(self.open_btn, 0, 1)
        lib_buttons.addWidget(self.delete_btn, 1, 0, 1, 2)
        drawer.addLayout(lib_buttons)
        self.path_label = QLabel("尚未保存", self.library_drawer)
        self.path_label.setObjectName("scriptPath")
        self.path_label.setWordWrap(True)
        drawer.addWidget(self.path_label)
        self.main_widget.installEventFilter(self)

        # ---- 信号
        self.jitter_edit.textChanged.connect(self._global_changed)
        self.delay_edit.textChanged.connect(self._global_changed)
        self.once_box.toggled.connect(self._global_changed)

        self._shortcuts = []
        for sequence, slot in (
                (QKeySequence.StandardKey.Save, self.save),
                (QKeySequence.StandardKey.SaveAs, self.save_as),
                (QKeySequence.StandardKey.Open, self.load),
                (QKeySequence.StandardKey.New, self.new_script)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.activated.connect(slot)
            self._shortcuts.append(shortcut)

        if getattr(master, "_preview", False):
            self.resize(1120, 760)
            self.setMinimumSize(980, 560)
        else:
            _fit_window_size(self, 1120, 760, min_width=980, min_height=560)
        _center_dialog(master, self)
        self._refresh_library()
        self._saved_state = self._snapshot()
        self._refresh()
        self._update_history_buttons()
        if script_path is not None:
            path = Path(script_path)
            if path.is_file():
                self._load_path(path)

    # -- 表格 ---------------------------------------------------------

    @staticmethod
    def _item(text: str, *, align=None, color: str | None = None) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                      | Qt.ItemFlag.ItemIsDragEnabled | Qt.ItemFlag.ItemIsDropEnabled)
        if align is not None:
            item.setTextAlignment(align)
        if color is not None:
            item.setForeground(QColor(color))
        return item

    def _refresh(self, select: int | None = None) -> None:
        if select is None:
            select = self.table.currentRow()
        if select is not None and select < 0:
            select = None
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for index, step in enumerate(self.steps, 1):
            row = self.table.rowCount()
            self.table.insertRow(row)
            self.table.setItem(row, 0, self._item(
                str(index), align=Qt.AlignmentFlag.AlignCenter))
            self.table.setItem(row, 1, self._item(
                self._type_name(step), color=self._type_color(step)))
            self.table.setItem(row, 2, self._item(""))
            editor = _StepRowEditor(self, row, step)
            editor.changed.connect(self._on_step_editor_changed)
            editor.activated.connect(self._on_step_editor_activated)
            self.table.setCellWidget(row, 2, editor)
        if self.steps and select is not None:
            select = max(0, min(select, len(self.steps) - 1))
            self.table.setCurrentCell(select, 0)
            self.table.selectRow(select)
        else:
            self.table.setCurrentItem(None)
            self.table.clearSelection()
        self.table.blockSignals(False)
        self._update_controls()
        self._update_preview()
        self._update_title()
        self._update_history_buttons()

    @staticmethod
    def _type_name(step: dict) -> str:
        return {"click": "点击", "key": "按键", "delay": "延时"}.get(
            step.get("t"), str(step.get("t") or "未知"))

    def _type_color(self, step: dict) -> str:
        palette = getattr(self.master, "_pal", {}) or {}
        return {
            "click": palette.get("ACCENT", "#3346A8"),
            "key": palette.get("WARN", "#A96A12"),
            "delay": palette.get("MUTED", "#6B7280"),
        }.get(step.get("t"), palette.get("MUTED", "#6B7280"))

    @staticmethod
    def _key_name(vk) -> str:
        for name, value in KEYS.items():
            if value == vk:
                return name
        return f"VK({vk})"

    def _selected(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self.steps):
            return None
        return row

    def _select_row(self, row: int) -> None:
        if not 0 <= row < len(self.steps):
            return
        if self.table.currentRow() != row:
            self.table.blockSignals(True)
            self.table.setCurrentCell(row, 0)
            self.table.selectRow(row)
            self.table.blockSignals(False)
        self._update_controls()

    def _on_step_editor_activated(self, row: int) -> None:
        self._select_row(row)

    def _on_step_editor_changed(self, row: int, step: dict) -> None:
        if not 0 <= row < len(self.steps) or step == self.steps[row]:
            return
        self._push_steps_undo()
        self.steps[row] = dict(step)
        self._update_preview()
        self._update_title()
        self._update_history_buttons()

    def _insert_step(self, step: dict) -> None:
        index = self._selected()
        insert_at = index + 1 if index is not None else len(self.steps)
        self._push_steps_undo()
        self.steps.insert(insert_at, step)
        self._refresh(select=insert_at)
        editor = self.table.cellWidget(insert_at, 2)
        if isinstance(editor, _StepRowEditor):
            editor.focus_first()

    def add_click(self) -> None:
        x, y = self.master._default_click_point(self.sub)
        self._insert_step({"t": "click", "x": x, "y": y,
                           "button": "left", "wait": 150})

    def add_key(self) -> None:
        self._insert_step({"t": "key", "vk": KEYS["F"], "down": True, "wait": 80})

    def add_delay(self) -> None:
        self._insert_step({"t": "delay", "ms": 500})

    def _on_selection_changed(self) -> None:
        self._update_controls()

    def _update_controls(self) -> None:
        has_selected = self._selected() is not None
        for button in self._step_buttons:
            button.setEnabled(has_selected)
        self.clear_btn.setEnabled(bool(self.steps))
        self._update_run_controls()

    def _update_run_controls(self) -> None:
        if not hasattr(self, "start_button"):
            return
        active = self._starting or self._running or self._stopping
        self.start_button.setEnabled(bool(self.steps) and not active)
        self.stop_button.setEnabled((self._starting or self._running)
                                    and not self._stopping)
        self.once_box.setEnabled(not active)
        live = self._starting or self._running
        if bool(self.stop_button.property("running")) != live:
            self.stop_button.setProperty("running", live)
            _repolish_tree(self.stop_button)

    def _set_run_state(self, state: str) -> None:
        labels = {
            "idle": ("未运行", "idle"),
            "starting": ("启动中…", "warn"),
            "running": ("运行中", "run"),
            "stopping": ("停止中…", "warn"),
            "stopped": ("已停止", "idle"),
            "finished": ("已结束", "run"),
            "unknown": ("状态未知", "warn"),
            "start_failed": ("启动失败", "danger"),
            "stop_failed": ("停止失败", "danger"),
        }
        text, kind = labels.get(state, labels["idle"])
        self._run_state = state
        self.state_pill.set_state(text, kind)
        self._update_run_controls()

    # -- 属性检查器 ---------------------------------------------------

    # -- 撤销 / 重做 --------------------------------------------------

    def _push_steps_undo(self) -> None:
        state = [dict(step) for step in self.steps]
        if not self._undo_stack or self._undo_stack[-1] != state:
            self._undo_stack.append(state)
            if len(self._undo_stack) > 100:
                del self._undo_stack[0]
        self._redo_stack.clear()
        self._update_history_buttons()

    def _restore_steps(self, steps: list[dict]) -> None:
        selected = self._selected()
        self.steps = [dict(step) for step in steps]
        self._refresh(select=selected if selected is not None else None)

    def undo(self) -> None:
        if not self._undo_stack:
            return
        current = [dict(step) for step in self.steps]
        state = self._undo_stack.pop()
        self._redo_stack.append(current)
        self._restore_steps(state)

    def redo(self) -> None:
        if not self._redo_stack:
            return
        current = [dict(step) for step in self.steps]
        state = self._redo_stack.pop()
        self._undo_stack.append(current)
        self._restore_steps(state)

    def _update_history_buttons(self) -> None:
        self.undo_btn.setEnabled(bool(self._undo_stack))
        self.redo_btn.setEnabled(bool(self._redo_stack))

    # -- 步骤操作 -----------------------------------------------------

    def _on_drag_started(self, row: int) -> None:
        if not 0 <= row < len(self.steps):
            self._drag_original = None
            return
        self._drag_original = [dict(step) for step in self.steps]
        self._drag_source = row
        self._mark_drag_row(row)

    def _clear_drag_visual(self) -> None:
        row = self._drag_visual_row
        self._drag_visual_row = None
        if row is None or not 0 <= row < len(self.steps):
            return
        editor = self.table.cellWidget(row, 2)
        if isinstance(editor, _StepRowEditor):
            editor.setGraphicsEffect(None)
        palette = getattr(self.master, "_pal", {}) or {}
        for column in (0, 1):
            item = self.table.item(row, column)
            if item is None:
                continue
            if column == 0:
                item.setForeground(QColor(palette.get("TEXT", "#161A24")))
            else:
                item.setForeground(QColor(self._type_color(self.steps[row])))

    def _mark_drag_row(self, row: int) -> None:
        self._clear_drag_visual()
        if not 0 <= row < len(self.steps):
            return
        editor = self.table.cellWidget(row, 2)
        if isinstance(editor, _StepRowEditor):
            effect = QGraphicsOpacityEffect(editor)
            effect.setOpacity(0.48)
            editor.setGraphicsEffect(effect)
        palette = getattr(self.master, "_pal", {}) or {}
        muted = QColor(palette.get("MUTED", "#6B7280"))
        for column in (0, 1):
            item = self.table.item(row, column)
            if item is not None:
                item.setForeground(muted)
        self._drag_visual_row = row

    def _on_drag_moved(self, source: int, target: int) -> None:
        if self._drag_original is None:
            return
        if not (0 <= source < len(self.steps)
                and 0 <= target < len(self.steps)):
            return
        if source == target:
            return
        self._clear_drag_visual()
        step = self.steps.pop(source)
        self.steps.insert(target, step)
        self._refresh(select=target)
        self._mark_drag_row(target)

    def _on_drag_finished(self, committed: bool) -> None:
        if self._drag_original is None:
            return
        self._clear_drag_visual()
        original = self._drag_original
        source = self._drag_source
        self._drag_original = None
        if committed and self.steps != original:
            snapshot = [dict(step) for step in original]
            if not self._undo_stack or self._undo_stack[-1] != snapshot:
                self._undo_stack.append(snapshot)
                if len(self._undo_stack) > 100:
                    del self._undo_stack[0]
            self._redo_stack.clear()
            self._update_history_buttons()
            self._update_title()
        elif not committed:
            self.steps = [dict(step) for step in original]
            self._refresh(select=source if 0 <= source < len(self.steps)
                          else None)

    def _reorder(self, source: int, target: int) -> None:
        if source == target or not (0 <= source < len(self.steps)):
            return
        if not (0 <= target < len(self.steps)):
            return
        self._push_steps_undo()
        step = self.steps.pop(source)
        self.steps.insert(target, step)
        self._refresh(select=target)

    def move(self, delta: int) -> None:
        index = self._selected()
        if index is None:
            return
        target = index + delta
        if not 0 <= target < len(self.steps):
            return
        self._push_steps_undo()
        self.steps[index], self.steps[target] = self.steps[target], self.steps[index]
        self._refresh(select=target)

    def duplicate(self) -> None:
        index = self._selected()
        if index is None:
            return
        self._push_steps_undo()
        self.steps.insert(index + 1, dict(self.steps[index]))
        self._refresh(select=index + 1)

    def delete(self) -> None:
        index = self._selected()
        if index is None:
            return
        self._push_steps_undo()
        del self.steps[index]
        if self.steps:
            self._refresh(select=min(index, len(self.steps) - 1))
        else:
            self._refresh(select=None)

    def clear(self) -> None:
        if not self.steps:
            return
        self._push_steps_undo()
        self.steps.clear()
        self._refresh(select=None)

    # -- 全局选项 / 状态 ----------------------------------------------

    def _global_changed(self, *_args) -> None:
        self._update_summary()
        self._update_title()

    def _step_snapshot(self) -> dict:
        return {
            "steps": [dict(step) for step in self.steps],
            "jitter": self.jitter_edit.text(),
            "delay": self.delay_edit.text(),
            "once": bool(self.once_box.isChecked()),
        }

    def _snapshot(self) -> dict:
        return self._step_snapshot()

    def _dirty(self) -> bool:
        return self._snapshot() != self._saved_state

    def _update_summary(self) -> None:
        try:
            delay = max(0, int(self.delay_edit.text()))
        except (TypeError, ValueError):
            delay = 0
        total_ms = 0.0
        slots: list[dict] = []
        for step in self.steps:
            kind = step.get("t")
            width = 0.0
            title = "步骤"
            detail = ""
            try:
                if kind == "delay":
                    ms = max(0, int(step.get("ms", 0)))
                    width = float(ms)
                    title = "延时"
                    detail = f"{ms} ms"
                elif kind == "click":
                    wait = max(0, int(step.get("wait", 0)))
                    width = wait + delay / 2.0
                    button = {"left": "左键", "right": "右键", "middle": "中键"}.get(
                        step.get("button"), "左键")
                    title = f"点击 · {button}"
                    detail = f"({step.get('x')}, {step.get('y')}) · 等待 {wait} ms"
                elif kind == "key":
                    wait = max(0, int(step.get("wait", 0)))
                    width = wait + delay / 2.0
                    title = f"按键 {self._key_name(step.get('vk'))}"
                    action = "按下" if step.get("down") else "抬起"
                    detail = f"{action} · 等待 {wait} ms"
                else:
                    width = 0.0
                    title = str(kind or "未知")
            except (TypeError, ValueError):
                width = 0.0
            slots.append({
                "kind": kind or "delay",
                "title": title,
                "detail": detail,
                "start": total_ms,
                "end": total_ms + width,
            })
            total_ms += width
        mode = "一次性" if self.once_box.isChecked() else "循环"
        summary = (f"{len(self.steps)} 步 · 一轮约 {total_ms / 1000:.1f} 秒 · {mode}"
                   if self.steps else f"还没有步骤 · {mode}")
        self.preview.set_slots(slots, summary)

    def _update_preview(self) -> None:
        self._update_summary()

    def _update_title(self) -> None:
        name = self._script_path.stem if self._script_path else "未命名"
        dirty = " *" if self._dirty() else ""
        self.setWindowTitle(f"脚本 · {self.sub.name} — {name}{dirty}")
        if self._script_path:
            self.path_label.setText(str(self._script_path))
            self.path_label.setToolTip(str(self._script_path))
        else:
            self.path_label.setText("尚未保存")
            self.path_label.setToolTip("使用「保存」或「另存为…」写入脚本库/文件")

    # -- 脚本库抽屉 ---------------------------------------------------

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.main_widget and event.type() == QEvent.Type.Resize:
            self._position_library_drawer()
        if (self.library_drawer is not None
                and self.library_drawer.isVisible()
                and event.type() == QEvent.Type.MouseButtonPress):
            try:
                pos = event.globalPosition().toPoint()
            except AttributeError:
                pos = QPoint()
            drawer_rect = QRect(
                self.library_drawer.mapToGlobal(QPoint(0, 0)),
                self.library_drawer.size())
            rail_rect = QRect(
                self.library_toggle.mapToGlobal(QPoint(0, 0)),
                self.library_toggle.size())
            if not drawer_rect.contains(pos) and not rail_rect.contains(pos):
                self._close_library()
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if (event.key() == Qt.Key.Key_Escape and self.library_drawer is not None
                and self.library_drawer.isVisible()):
            self._close_library()
            event.accept()
            return
        super().keyPressEvent(event)

    def _position_library_drawer(self) -> None:
        if self.library_drawer is None:
            return
        self.library_drawer.setGeometry(
            0, 0, 264, max(1, self.main_widget.height()))

    def _toggle_library(self) -> None:
        if self.library_drawer is not None and self.library_drawer.isVisible():
            self._close_library()
        else:
            self._open_library()

    def _open_library(self) -> None:
        if self.library_drawer is None:
            return
        self._refresh_library()
        self._position_library_drawer()
        self.library_drawer.show()
        self.library_drawer.raise_()
        self._library_open = True
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        if not bool(self.library_toggle.property("open")):
            self.library_toggle.setProperty("open", True)
            _repolish_tree(self.library_toggle)
        self.search_edit.setFocus()

    def _close_library(self) -> None:
        if self.library_drawer is None:
            return
        self.library_drawer.hide()
        self._library_open = False
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        if bool(self.library_toggle.property("open")):
            self.library_toggle.setProperty("open", False)
            _repolish_tree(self.library_toggle)
        self.table.setFocus()

    # -- 脚本库 / 文件 -------------------------------------------------

    def _refresh_library(self) -> None:
        try:
            self._scripts_dir.mkdir(parents=True, exist_ok=True)
            files = sorted(self._scripts_dir.glob("*.json"),
                           key=lambda p: p.stem.lower())
        except OSError:
            files = []
        self.script_list.blockSignals(True)
        self.script_list.clear()
        for path in files:
            item = QListWidgetItem(path.stem)
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            item.setToolTip(str(path))
            self.script_list.addItem(item)
        self.script_list.blockSignals(False)
        self._select_library_path(self._script_path)
        self._filter_library(self.search_edit.text())
        count = self.script_list.count()
        self.library_toggle.setText(str(count))
        self.library_toggle.setToolTip(f"脚本库 · {count} 个脚本")
        self.library_toggle.setAccessibleName(f"脚本库，{count} 个脚本")

    def _filter_library(self, text: str) -> None:
        query = text.strip().lower()
        for index in range(self.script_list.count()):
            item = self.script_list.item(index)
            item.setHidden(bool(query and query not in item.text().lower()))

    def _select_library_path(self, path: Path | None) -> None:
        self.script_list.blockSignals(True)
        try:
            self.script_list.setCurrentItem(None)
            if path is None:
                return
            target = str(path)
            for index in range(self.script_list.count()):
                item = self.script_list.item(index)
                if item.data(Qt.ItemDataRole.UserRole) == target:
                    self.script_list.setCurrentItem(item)
                    return
        finally:
            self.script_list.blockSignals(False)

    def _on_library_clicked(self, item: QListWidgetItem) -> None:
        path = item.data(Qt.ItemDataRole.UserRole)
        if not path:
            return
        target = Path(path)
        if self._script_path is not None and target == self._script_path:
            self._close_library()
            return
        if not self._confirm_discard():
            self._select_library_path(self._script_path)
            return
        if self._load_path(target):
            self._close_library()

    def _confirm_discard(self) -> bool:
        if not self._dirty():
            return True
        name = self._script_path.name if self._script_path else "未命名脚本"
        choice = _ask(
            self, QMessageBox.Icon.Question, "保存修改",
            f"「{name}」有未保存的修改。",
            [("保存", QMessageBox.ButtonRole.AcceptRole),
             ("不保存", QMessageBox.ButtonRole.DestructiveRole),
             ("取消", QMessageBox.ButtonRole.RejectRole)],
            default_index=0, escape_index=2)
        if choice == 0:
            return bool(self.save())
        return choice == 1

    @staticmethod
    def _sanitize_steps(raw_steps: list) -> tuple[list[dict], int]:
        out: list[dict] = []
        skipped = 0
        for raw in raw_steps:
            if not isinstance(raw, dict):
                skipped += 1
                continue
            kind = raw.get("t")
            try:
                if kind == "click":
                    x = int(raw.get("x", 0))
                    y = int(raw.get("y", 0))
                    if x < 0 or y < 0:
                        raise ValueError
                    button = str(raw.get("button", "left"))
                    if button not in ("left", "right", "middle"):
                        button = "left"
                    out.append({"t": "click", "x": x, "y": y, "button": button,
                                "wait": max(0, int(raw.get("wait", 0)))})
                elif kind == "key":
                    vk = int(raw.get("vk", 0))
                    if not 0 < vk < 256:
                        raise ValueError
                    out.append({"t": "key", "vk": vk,
                                "down": bool(raw.get("down")),
                                "wait": max(0, int(raw.get("wait", 0)))})
                elif kind == "delay":
                    out.append({"t": "delay", "ms": max(0, int(raw.get("ms", 0)))})
                else:
                    skipped += 1
            except (TypeError, ValueError):
                skipped += 1
        return out, skipped

    def _load_path(self, path: Path) -> bool:
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            show_error(self, "读取失败", str(exc))
            return False
        if not isinstance(payload, dict):
            show_error(self, "读取失败", "脚本文件格式不正确")
            return False
        raw_steps = payload.get("steps", [])
        if not isinstance(raw_steps, list):
            show_error(self, "读取失败", "脚本 steps 必须是数组")
            return False
        steps, skipped = self._sanitize_steps(raw_steps)
        self.steps = steps
        self.jitter_edit.setText(str(payload.get("jitter", 0)))
        self.delay_edit.setText(str(payload.get("delay", 5)))
        self.once_box.setChecked(bool(payload.get("once", False)))
        self._script_path = Path(path)
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._saved_state = self._snapshot()
        self._refresh(select=0 if self.steps else None)
        self._refresh_library()
        self._select_library_path(self._script_path)
        self._update_title()
        if skipped:
            self.master.log.warn(f"脚本中有 {skipped} 个无效步骤已忽略")
            self._set_status(f"已读取：{Path(path).name}（忽略 {skipped} 个无效步骤）", "warn")
        else:
            self._set_status(f"已读取：{Path(path).name}", "ok")
        self.master.log.ok(f"脚本已读取：{path}")
        return True

    def _save_to_path(self, path: Path) -> bool:
        path = Path(path)
        payload = {
            "steps": self.steps,
            "jitter": self.jitter_edit.text(),
            "delay": self.delay_edit.text(),
            "once": bool(self.once_box.isChecked()),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        except OSError as exc:
            show_error(self, "保存失败", str(exc))
            return False
        self._script_path = path
        self._saved_state = self._snapshot()
        self._refresh_library()
        self._select_library_path(self._script_path)
        self._update_title()
        self.master.log.ok(f"脚本已保存：{path}")
        self._set_status(f"已保存：{path.name}", "ok")
        return True

    def _new_blank(self) -> None:
        self.steps = []
        self.jitter_edit.setText("0")
        self.delay_edit.setText("5")
        self.once_box.setChecked(False)
        self._script_path = None
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._saved_state = self._snapshot()
        self._refresh(select=None)
        self._refresh_library()
        self._select_library_path(None)
        self._update_title()

    def new_script(self) -> None:
        if not self._confirm_discard():
            return
        self._new_blank()
        self.master.log.info("已新建空白脚本")

    def delete_script(self) -> None:
        item = self.script_list.currentItem()
        if item is None:
            show_info(self, "提示", "先在左侧选中要删除的脚本")
            return
        path = Path(item.data(Qt.ItemDataRole.UserRole))
        if not ask_yes_no(self, "删除脚本",
                          f"确定从脚本库删除「{path.stem}」？\n{path}"):
            return
        try:
            path.unlink()
        except OSError as exc:
            show_error(self, "删除失败", str(exc))
            return
        self.master.log.ok(f"脚本已删除：{path}")
        if self._script_path == path:
            self._new_blank()
            self._set_status(f"已删除：{path.name}", "")
        else:
            self._refresh_library()

    def save_as(self) -> bool:
        try:
            self._scripts_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        suggested = (self._script_path.name if self._script_path
                     else f"脚本_{self.sub.name}.json")
        path, _filter = QFileDialog.getSaveFileName(
            self, "另存为脚本", str(self._scripts_dir / suggested), "JSON (*.json)")
        if not path:
            return False
        if not path.lower().endswith(".json"):
            path += ".json"
        return self._save_to_path(Path(path))

    # -- 播放 ---------------------------------------------------------

    def _set_status(self, text: str, tone: str = "") -> None:
        self.status.setText(text)
        if (self.status.property("tone") or "") != tone:
            self.status.setProperty("tone", tone)
            _repolish_tree(self.status)

    def start(self) -> None:
        if not self._alive or self._starting or self._stopping:
            return
        if not self.steps:
            show_info(self, "提示", "先添加步骤")
            return
        try:
            jitter = max(0, int(self.jitter_edit.text()))
            delay = max(0, int(self.delay_edit.text()))
        except ValueError:
            show_error(self, "参数错误", "抖动/随机延时必须是整数")
            return
        once = bool(self.once_box.isChecked())
        payload = {
            "cmd": "play", "steps": list(self.steps), "jitter": jitter,
            "delay_min": 0, "delay_max": delay, "once": once,
        }
        self._stop_failed = False
        self._poll_failures = 0
        self._starting = True
        self._gen += 1
        gen = self._gen
        self._set_status("正在启动…", "")
        self._set_run_state("starting")

        def work():
            return launcher.agent_request(self.sid, payload, timeout=10)

        def done(reply):
            self._starting = False
            if not self._alive:
                return
            if gen != self._gen:
                # 启动请求还没回来用户已经点了停止/关闭：把可能刚启动的脚本停掉
                if reply and reply.get("ok"):
                    self.master._run_bg(
                        lambda: launcher.agent_request(
                            self.sid, {"cmd": "stop_play"}, timeout=3))
                self._update_run_controls()
                return
            if not reply:
                self._set_status("启动失败", "warn")
                self._set_run_state("start_failed")
                show_error(
                    self, "启动失败",
                    "会话内代理没有响应。\n\n"
                    "刚登录时它需要几秒才起来；若一直如此，请重新登录该子系统后再试。\n"
                    "（日志里会出现「会话内代理没有启动」的提示）")
                return
            if not reply.get("ok"):
                self._set_status("启动失败", "warn")
                self._set_run_state("start_failed")
                show_error(self, "启动失败", str(reply))
                return
            mouse = "Interception" if reply.get("mouse") else "SendInput"
            keyboard = "Interception" if reply.get("keyboard") else "SendInput"
            mode = "一次性" if once else "循环"
            self._logged_failure = False
            self._running = True
            self._set_run_state("running")
            self._set_status(f"运行中（{mode} · 鼠标 {mouse} / 键盘 {keyboard}）", "ok")
            self.master.log.ok(
                f"脚本开始（{mode}）：{len(self.steps)} 步，鼠标 {mouse}，键盘 {keyboard}")
            if mouse == "SendInput":
                self.master.log.warn(
                    "Interception 不可用，点击会退回 SendInput：普通窗口有效，"
                    "使用原始输入的游戏可能忽略。请确认 C:\\Users\\Public\\RdpDeck\\interception.dll "
                    "存在且 Interception 驱动已安装。")
            self._poll_timer.start()
            self._poll_tick()

        self.master._run_bg(work, done)

    def stop(self) -> None:
        if self._stopping:
            return
        self._poll_timer.stop()
        self._gen += 1
        self._stopping = True
        self._stop_failed = False
        self._poll_failures = 0
        self._set_status("正在停止…", "")
        self._set_run_state("stopping")

        def work():
            return launcher.agent_request(self.sid, {"cmd": "stop_play"}, timeout=5)

        def done(reply):
            self._stopping = False
            if not self._alive:
                return
            if reply and reply.get("ok"):
                self._running = False
                self._stop_failed = False
                self._poll_failures = 0
                self._set_run_state("stopped")
                self._set_status("已停止", "")
                self.master.log.info("脚本已停止")
            else:
                if self._running:
                    self._stop_failed = True
                    self._set_run_state("stop_failed")
                    self._set_status("停止请求失败，脚本仍在运行，可再次点击停止", "warn")
                    self._poll_timer.start()
                    self._poll_tick()
                elif self._starting:
                    self._set_status("停止请求失败", "warn")
                    self._set_run_state("starting")
                else:
                    self._set_status("停止请求失败", "warn")
                    self._set_run_state("stop_failed")

        self.master._run_bg(work, done)

    # -- 运行状态回读 -------------------------------------------------

    def _poll_tick(self) -> None:
        """每秒后台问一次代理：到底点出去几次、走的哪条通道。"""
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
        if self._stopping:
            return
        try:
            if not self.isVisible():
                return
        except RuntimeError:
            return
        if reply and reply.get("ok"):
            self._poll_failures = 0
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
            tone = "ok" if not failed and not error else "warn"
            if failed and not self._logged_failure:
                self._logged_failure = True
                self.master.log.warn(f"脚本点击失败：{error or '未知原因'}")
            if not reply.get("running"):
                # 一次性脚本已跑完：停下来显示最终计数
                self._running = False
                self._stop_failed = False
                self._poll_timer.stop()
                self._set_run_state("finished")
                self._set_status(text.replace("运行中", "已结束"), tone)
                return
            self._running = True
            desired = "stop_failed" if self._stop_failed else "running"
            if self._run_state != desired:
                self._set_run_state(desired)
            if self._stop_failed:
                text = "停止失败 · " + text
                tone = "warn"
            self._set_status(text, tone)
        else:
            self._poll_failures += 1
            if self._running and self._poll_failures >= 2:
                if self._run_state != "unknown":
                    self._set_run_state("unknown")
                self._set_status(
                    "状态未知：代理无响应或返回错误；可点击停止重试", "warn")

    # -- 文件 ---------------------------------------------------------

    def save(self) -> bool:
        if self._script_path is None:
            return self.save_as()
        return self._save_to_path(self._script_path)

    def load(self) -> None:
        try:
            self._scripts_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        path, _filter = QFileDialog.getOpenFileName(
            self, "打开脚本", str(self._scripts_dir), "JSON (*.json)")
        if not path:
            return
        if not self._confirm_discard():
            return
        self._load_path(Path(path))

    def reject(self) -> None:
        if not self._confirm_discard():
            return
        super().reject()

    def closeEvent(self, event) -> None:  # noqa: N802
        # 统一走 reject，确保窗口 X 也触发未保存提示和播放清理。
        event.ignore()
        self.reject()

    def _cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        self._alive = False
        self._gen += 1
        self._poll_timer.stop()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        if hasattr(self, "preview"):
            self.preview.cleanup()

        def work():
            try:
                launcher.agent_request(self.sid, {"cmd": "stop_play"}, timeout=3)
            except Exception:  # noqa: BLE001
                pass

        # 关闭对话框时不能在 UI 线程等代理回应：后台发一下即可
        self.master._run_bg(work)

    def done(self, result: int) -> None:
        self._cleanup()
        super().done(result)


class _ScriptStatusLight(QWidget):
    """工具栏里的脚本状态指示灯；文字放在 tooltip 里。"""

    _ROLES = {
        "idle": "MUTED",
        "run": "OK",
        "warn": "WARN",
        "danger": "DANGER",
        "accent": "ACCENT",
    }

    def __init__(self, host: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._host = host
        self._kind = "idle"
        self.setFixedSize(14, 14)
        self.set_state("未运行", "idle", "未运行")

    def set_state(self, label: str, kind: str, detail: str) -> None:
        self._kind = kind
        self.setToolTip(detail or label)
        self.setAccessibleName(
            f"脚本状态：{label}" + (f"。{detail}" if detail and detail != label else ""))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        palette = getattr(self._host, "_pal", None) or THEMES[DEFAULT_THEME]
        role = self._ROLES.get(self._kind, "MUTED")
        color = QColor(palette.get(role, palette.get("MUTED", "#5F6675")))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        halo = QColor(color)
        halo.setAlpha(48)
        painter.setBrush(halo)
        painter.drawEllipse(0, 0, 14, 14)
        painter.setBrush(color)
        painter.drawEllipse(QRectF(3.5, 3.5, 7, 7))
        painter.end()


class _ScriptToggleButton(QPushButton):
    """圆形播放/暂停切换按钮（不是两个独立按钮）。"""

    def __init__(self, host: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._host = host
        self._running = False
        self.setObjectName("scriptToggle")
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sync_accessibility()

    def set_running(self, running: bool) -> None:
        running = bool(running)
        if self._running == running:
            return
        self._running = running
        self._sync_accessibility()
        self.update()

    def _sync_accessibility(self) -> None:
        if self._running:
            self.setToolTip("停止当前脚本")
            self.setAccessibleName("停止脚本")
        else:
            self.setToolTip("运行所选脚本")
            self.setAccessibleName("运行脚本")

    def paintEvent(self, event) -> None:  # noqa: N802
        option = QStyleOptionButton()
        self.initStyleOption(option)
        painter = QStylePainter(self)
        painter.drawControl(QStyle.ControlElement.CE_PushButton, option)
        palette = getattr(self._host, "_pal", None) or THEMES[DEFAULT_THEME]
        color = QColor(palette.get("WHITE", "#FFFFFF") if self.isEnabled()
                       else palette.get("MUTED", "#5F6675"))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        if self._running:
            painter.drawRoundedRect(QRectF(cx - 5.0, cy - 6.0, 3.0, 12.0), 1.0, 1.0)
            painter.drawRoundedRect(QRectF(cx + 2.0, cy - 6.0, 3.0, 12.0), 1.0, 1.0)
        else:
            path = QPainterPath()
            path.moveTo(cx - 3.5, cy - 5.5)
            path.lineTo(cx - 3.5, cy + 5.5)
            path.lineTo(cx + 5.5, cy)
            path.closeSubpath()
            painter.drawPath(path)
        painter.end()


class _ScriptBar(QFrame):
    """工具栏内的圆角脚本控制组：脚本 · [状态灯/选择/切换] · 编辑。"""

    _STATE_PILLS = {
        "idle": ("未运行", "idle"),
        "starting": ("启动中…", "warn"),
        "running": ("运行中", "run"),
        "stopping": ("停止中…", "warn"),
        "stopped": ("已停止", "idle"),
        "finished": ("已结束", "idle"),
        "unknown": ("状态未知", "warn"),
        "start_failed": ("启动失败", "danger"),
        "stop_failed": ("停止失败", "danger"),
    }

    def __init__(self, master: "App") -> None:
        super().__init__(master)
        self.master = master
        self.setObjectName("scriptGroup")
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(35)
        self._scripts_dir = core.data_dir() / "scripts"
        self._sub_id: int | None = None
        self._connected = False
        self._paths: list[Path] = []
        self._choices: dict[int, str] = {}
        self._loading = False
        self._gen = 0
        self._polling = False
        self._poll_failures = 0
        self._starting = False
        self._running = False
        self._stopping = False
        self._stop_failed = False
        self._once = False
        self._run_state = "idle"
        self._detail_text = "未运行"
        self._status_tone = ""

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 2, 4, 2)
        layout.setSpacing(6)
        self.sep_left = QFrame(self)
        self.sep_left.setObjectName("scriptSeparator")
        self.sep_left.setFixedSize(1, 18)
        self.sep_right = QFrame(self)
        self.sep_right.setObjectName("scriptSeparator")
        self.sep_right.setFixedSize(1, 18)
        self.title = QLabel("脚本", self)
        self.title.setObjectName("scriptBarTitle")
        self.title.setToolTip("选择并运行已保存的脚本；编辑请点「编辑」")
        self.combo = _ComboBox(self)
        self.combo.setMinimumWidth(150)
        self.combo.setMaximumWidth(220)
        self.combo.setFixedHeight(25)
        self.combo.setToolTip("选择要运行的脚本")
        self.combo.setAccessibleName("选择脚本")
        self.edit_button = QPushButton("编辑", self)
        self.edit_button.setObjectName("scriptEdit")
        self.edit_button.setToolTip("编辑所选脚本")
        self.edit_button.setAccessibleName("编辑脚本")
        self.edit_button.clicked.connect(self._edit)
        self.status_light = _ScriptStatusLight(master, self)
        self.toggle_button = _ScriptToggleButton(master, self)
        self.toggle_button.clicked.connect(self._on_toggle)

        layout.addWidget(self.title)
        layout.addWidget(self.status_light)
        layout.addWidget(self.sep_left)
        layout.addWidget(self.combo)
        layout.addWidget(self.sep_right)
        layout.addWidget(self.toggle_button)
        layout.addWidget(self.edit_button)
        for widget in (self.sep_left, self.title, self.status_light, self.combo,
                       self.toggle_button, self.edit_button, self.sep_right):
            layout.setAlignment(widget, Qt.AlignmentFlag.AlignVCenter)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1500)
        self._poll_timer.timeout.connect(self._poll_tick)
        self.combo.currentIndexChanged.connect(self._on_script_changed)
        self.refresh_scripts()
        self.sync()

    # ---------------------------------------------------------------- 主界面同步
    def sync(self) -> None:
        sub = self.master.selected()
        sid = self.master._session(sub) if sub is not None else None
        new_id = sub.id if sub is not None else None
        connected = sid is not None
        if new_id != self._sub_id:
            self._sub_id = new_id
            self._connected = connected
            self._reset_run_state()
            self.refresh_scripts()
        elif connected != self._connected:
            self._connected = connected
            if not connected:
                self._poll_timer.stop()
                self._reset_run_state()
        if not connected:
            self._poll_timer.stop()
        self._sync_poll_timer()
        self._update_controls()

    def is_active(self) -> bool:
        return bool(self._starting or self._running or self._stopping)

    def selected_path(self) -> Path | None:
        value = self.combo.currentData()
        if not value:
            return None
        path = Path(str(value))
        return path if path.is_file() else None

    def _reset_run_state(self) -> None:
        self._gen += 1
        self._poll_failures = 0
        self._starting = False
        self._running = False
        self._stopping = False
        self._stop_failed = False
        self._once = False
        self._run_state = "idle"

    def _sync_poll_timer(self) -> None:
        should_poll = (self._connected and bool(self._paths)
                       and not getattr(self.master, "_preview", False))
        if should_poll:
            if not self._poll_timer.isActive():
                self._poll_timer.start()
                self._poll_tick()
        else:
            self._poll_timer.stop()

    # ---------------------------------------------------------------- 脚本库
    def refresh_scripts(self) -> None:
        try:
            self._scripts_dir.mkdir(parents=True, exist_ok=True)
            files = sorted(self._scripts_dir.glob("*.json"),
                           key=lambda p: p.stem.casefold())
        except OSError:
            files = []
        current = self.combo.currentData()
        self._paths = files
        self._loading = True
        self.combo.blockSignals(True)
        try:
            self.combo.clear()
            if files:
                for path in files:
                    self.combo.addItem(path.stem)
                    index = self.combo.count() - 1
                    self.combo.setItemData(index, str(path),
                                           Qt.ItemDataRole.UserRole)
                    self.combo.setItemData(index, str(path),
                                           Qt.ItemDataRole.ToolTipRole)
                choices = [str(path) for path in files]
                preferred = (self._choices.get(self._sub_id)
                             if self._sub_id is not None else None)
                target = preferred if preferred in choices else None
                if target is None and current in choices:
                    target = current
                if target is None:
                    target = choices[0]
                self.combo.setCurrentIndex(choices.index(target))
                if self._sub_id is not None:
                    self._choices[self._sub_id] = target
            else:
                self.combo.addItem("还没有脚本", None)
                self.combo.setCurrentIndex(0)
        finally:
            self.combo.blockSignals(False)
            self._loading = False
        self._sync_poll_timer()
        self._update_controls()

    def _on_script_changed(self, *args) -> None:
        if self._loading:
            return
        path = self.selected_path()
        if path is not None and self._sub_id is not None:
            self._choices[self._sub_id] = str(path)
        if not self.is_active():
            self._run_state = "idle"
            self._once = False
        self._update_controls()

    def _read_selected_script(self) -> dict | None:
        path = self.selected_path()
        if path is None:
            show_error(self.master, "脚本读取失败", "当前没有可运行的脚本。")
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            show_error(self.master, "脚本读取失败",
                       f"无法读取 {path.name}：{exc}")
            return None
        if not isinstance(payload, dict):
            show_error(self.master, "脚本读取失败", "脚本文件格式不正确。")
            return None
        raw_steps = payload.get("steps", [])
        if not isinstance(raw_steps, list):
            show_error(self.master, "脚本读取失败", "脚本 steps 必须是数组。")
            return None
        steps, skipped = ScriptDialog._sanitize_steps(raw_steps)
        if not steps:
            show_error(self.master, "脚本读取失败",
                       "这个脚本没有可运行步骤，请点「编辑」添加步骤。")
            return None
        try:
            jitter = max(0, int(payload.get("jitter", 0)))
            delay = max(0, int(payload.get("delay", 5)))
        except (TypeError, ValueError):
            show_error(self.master, "脚本读取失败",
                       "抖动/随机延时必须是整数。")
            return None
        if skipped:
            self.master.log.warn(f"脚本 {path.name} 有 {skipped} 个无效步骤已忽略")
        once = bool(payload.get("once", False))
        return {
            "cmd": "play", "steps": steps, "jitter": jitter,
            "delay_min": 0, "delay_max": delay, "once": once,
        }

    # ---------------------------------------------------------------- 运行
    def _preview_blocked(self) -> bool:
        if getattr(self.master, "_preview", False):
            show_info(self.master, "预览模式",
                      "这是只读预览，不会运行或编辑脚本。")
            return True
        return False

    def _edit(self) -> None:
        if self._preview_blocked():
            return
        path = self.selected_path()
        self.master.open_script_editor(path)

    def _on_toggle(self) -> None:
        if self._starting or self._running:
            self.stop()
        else:
            self.start()

    def start(self) -> None:
        if self._preview_blocked():
            return
        if self._starting or self._running or self._stopping:
            return
        sub = self.master.selected()
        if sub is None:
            show_info(self.master, "提示", "先在列表里选一个子系统")
            return
        sid = self.master._session(sub)
        if sid is None:
            show_info(self.master, "提示", "这个子系统还没有登录")
            return
        payload = self._read_selected_script()
        if payload is None:
            return
        self._gen += 1
        gen = self._gen
        self._starting = True
        self._stop_failed = False
        self._poll_failures = 0
        self._once = bool(payload["once"])
        self._set_status("正在启动脚本…", "")
        self._set_run_state("starting")

        def work():
            return launcher.agent_request(sid, payload, timeout=10)

        def done(reply):
            self._starting = False
            if (gen != self._gen or self._sub_id != sub.id
                    or getattr(self.master, "_closing", False)):
                if reply and reply.get("ok"):
                    self.master._run_bg(
                        lambda: launcher.agent_request(
                            sid, {"cmd": "stop_play"}, timeout=3))
                self._update_controls()
                return
            if not reply:
                self._running = False
                self._set_run_state("start_failed")
                self._set_status("启动失败：会话内代理没有响应", "danger")
                show_error(
                    self.master, "启动失败",
                    "会话内代理没有响应。\n\n"
                    "刚登录时它需要几秒才起来；若一直如此，请重新登录该子系统后再试。")
                return
            if not reply.get("ok"):
                self._running = False
                self._set_run_state("start_failed")
                self._set_status(f"启动失败：{reply}", "danger")
                show_error(self.master, "启动失败", str(reply))
                return
            mouse = "Interception" if reply.get("mouse") else "SendInput"
            keyboard = "Interception" if reply.get("keyboard") else "SendInput"
            mode = "一次性" if payload["once"] else "循环"
            self._running = True
            self._stop_failed = False
            self._set_run_state("running")
            self._set_status(f"运行中（{mode} · 鼠标 {mouse} / 键盘 {keyboard}）",
                             "ok")
            self.master.log.ok(
                f"脚本开始（{mode}）：{len(payload['steps'])} 步，"
                f"鼠标 {mouse}，键盘 {keyboard}")
            if mouse == "SendInput":
                self.master.log.warn(
                    "Interception 不可用，点击会退回 SendInput：普通窗口有效，"
                    "使用原始输入的游戏可能忽略。")

        self.master._run_bg(work, done)
        self._update_controls()

    def stop(self) -> None:
        if self._preview_blocked():
            return
        if self._stopping or not (self._starting or self._running):
            return
        sub = self.master.selected()
        if sub is None:
            return
        sid = self.master._session(sub)
        if sid is None:
            self._poll_timer.stop()
            self._reset_run_state()
            self._set_status("未登录", "")
            self._update_controls()
            return
        self._poll_timer.stop()
        self._gen += 1
        gen = self._gen
        self._stopping = True
        self._stop_failed = False
        self._poll_failures = 0
        self._set_status("正在停止脚本…", "")
        self._set_run_state("stopping")

        def work():
            return launcher.agent_request(sid, {"cmd": "stop_play"}, timeout=5)

        def done(reply):
            self._stopping = False
            if (gen != self._gen or self._sub_id != sub.id
                    or getattr(self.master, "_closing", False)):
                self._update_controls()
                return
            if reply and reply.get("ok"):
                self._running = False
                self._stop_failed = False
                self._set_run_state("stopped")
                self._set_status("已停止", "ok")
            else:
                self._running = True
                self._stop_failed = True
                self._set_run_state("stop_failed")
                self._set_status(
                    "停止失败：脚本可能仍在运行，可再次点击停止", "danger")
            self._sync_poll_timer()
            self._update_controls()

        self.master._run_bg(work, done)
        self._update_controls()

    def _poll_tick(self) -> None:
        if (getattr(self.master, "_preview", False) or self._polling
                or not self._connected or self._starting or self._stopping):
            return
        sub = self.master.selected()
        if sub is None or self._sub_id != sub.id:
            return
        sid = self.master._session(sub)
        if sid is None:
            return
        self._polling = True
        gen = self._gen
        self.master._run_bg(
            lambda: launcher.agent_request(sid, {"cmd": "play_status"}, timeout=2),
            lambda reply: self._show_status(reply, gen))

    def _show_status(self, reply, gen: int) -> None:
        self._polling = False
        if gen != self._gen or getattr(self.master, "_closing", False):
            return
        sub = self.master.selected()
        if (sub is None or sub.id != self._sub_id or not self._connected
                or self._starting or self._stopping):
            return
        if reply and reply.get("ok"):
            self._poll_failures = 0
            running = bool(reply.get("running"))
            if not running:
                if self._run_state == "start_failed":
                    return
                if self._run_state in ("running", "stop_failed", "unknown"):
                    self._running = False
                    self._stop_failed = False
                    final = "finished" if self._once else "stopped"
                    self._set_run_state(final)
                    self._set_status("已结束" if final == "finished" else "已停止",
                                     "ok")
                return
            self._running = True
            desired = "stop_failed" if self._stop_failed else "running"
            if self._run_state != desired:
                self._set_run_state(desired)
            raw_channel = str(reply.get("channel") or
                              ("Interception" if reply.get("mouse") else "SendInput"))
            channel = {"interception": "Interception",
                       "sendinput": "SendInput"}.get(raw_channel.lower(), raw_channel)
            clicked = int(reply.get("clicked") or 0)
            total = int(reply.get("clicks") or 0)
            fallback = int(reply.get("sendinput_ok") or 0)
            failed = int(reply.get("failed") or 0)
            error = str(reply.get("error") or "")
            text = f"运行中 · {channel} · 已点 {clicked}/{total}"
            if fallback:
                text += f"（退回 SendInput {fallback}）"
            if failed:
                text += f" · 失败 {failed}"
            if error:
                text += f" · {error}"
            tone = "ok" if not failed and not error else "warn"
            if self._stop_failed:
                text = "停止失败 · " + text
                tone = "danger"
            self._set_status(text, tone)
        else:
            self._poll_failures += 1
            if self._running and self._poll_failures >= 2:
                if self._run_state != "unknown":
                    self._set_run_state("unknown")
                self._set_status(
                    "状态未知：代理无响应或返回错误；可点击停止重试", "warn")

    def shutdown(self) -> None:
        self._gen += 1
        self._poll_timer.stop()
        if self.is_active():
            sub = self.master.selected()
            sid = self.master._session(sub) if sub is not None else None
            if sid is not None:
                try:
                    launcher.agent_request(
                        sid, {"cmd": "stop_play"}, timeout=1.5)
                except Exception:  # noqa: BLE001
                    pass

    def refresh_theme(self) -> None:
        self.status_light.update()
        self.toggle_button.update()
        self._update_status_light()

    # ---------------------------------------------------------------- 显示
    def _set_run_state(self, state: str) -> None:
        self._run_state = state
        self._update_controls()

    def _set_status(self, text: str, tone: str = "") -> None:
        self._detail_text = text
        self._status_tone = tone
        self._update_status_light()

    def _update_status_light(self) -> None:
        sub = self.master.selected()
        if sub is None:
            label, kind = "未选择", "idle"
        elif not self._connected:
            label, kind = "未登录", "idle"
        else:
            label, kind = self._STATE_PILLS.get(
                self._run_state, self._STATE_PILLS["idle"])
            if (self._run_state in ("running", "stop_failed", "unknown")
                    and self._status_tone in ("warn", "danger")):
                kind = self._status_tone
        self.status_light.set_state(
            label, kind, self._detail_text or label)

    def _update_controls(self) -> None:
        sub = self.master.selected()
        connected = self._connected and sub is not None
        active = self.is_active()
        has_scripts = bool(self._paths)
        selected = self.selected_path() is not None
        self.combo.setEnabled(has_scripts and not active)
        self.edit_button.setEnabled(connected and not active)
        self.toggle_button.setEnabled(
            connected and not self._stopping
            and (self._starting or self._running or selected))
        self.toggle_button.set_running(self._starting or self._running)
        if active:
            self.edit_button.setToolTip("脚本运行中，停止后可编辑")
        elif not connected:
            self.edit_button.setToolTip("登录后可编辑脚本")
        else:
            self.edit_button.setToolTip("编辑所选脚本")

        if not active and self._run_state not in (
                "start_failed", "stop_failed", "unknown"):
            if sub is None:
                message = "先选择子系统"
            elif not connected:
                message = "先登录该子系统，再运行脚本"
            elif not has_scripts:
                message = "还没有脚本，点「编辑」创建"
            elif self._run_state == "stopped":
                message = "已停止"
            elif self._run_state == "finished":
                message = "已结束"
            else:
                message = "未运行"
            self._set_status(message, "")
        self._update_status_light()


class ClickDialog(_Dialog):
    """模拟点击：单次 / 连点，带抖动与随机延时（对应 gui.ClickDialog）。"""

    def __init__(self, master: "App", sub: core.Subsystem, sid: int) -> None:
        super().__init__(master, f"模拟点击 · {sub.name}")
        self.master = master
        self.sid = sid
        self._alive = True
        self._cleaned = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        x0, y0 = master._default_click_point(sub)
        self.x_edit = QLineEdit(str(x0))
        self.y_edit = QLineEdit(str(y0))
        self.interval_edit = QLineEdit("500")
        self.button_box = _ComboBox(self)
        self.button_box.addItems(["左键", "右键", "中键"])
        self.jitter_edit = QLineEdit("30")
        self.delay_edit = QLineEdit("5")
        for edit in (self.x_edit, self.y_edit, self.interval_edit,
                     self.jitter_edit, self.delay_edit):
            edit.setFixedWidth(84)
        self.button_box.setFixedWidth(84)
        grid.addWidget(_dialog_text(self, "X"), 0, 0)
        grid.addWidget(self.x_edit, 0, 1)
        grid.addWidget(_dialog_text(self, "Y"), 0, 2)
        grid.addWidget(self.y_edit, 0, 3)
        grid.addWidget(_dialog_text(self, "按键"), 0, 4)
        grid.addWidget(self.button_box, 0, 5)
        grid.addWidget(_dialog_text(self, "连点间隔 ms"), 1, 0, 1, 2)
        grid.addWidget(self.interval_edit, 1, 2)
        grid.addWidget(_dialog_text(self, "抖动半径 px"), 2, 0, 1, 2)
        grid.addWidget(self.jitter_edit, 2, 2)
        grid.addWidget(_dialog_text(self, "随机延时 ±ms"), 2, 3, 1, 2)
        grid.addWidget(self.delay_edit, 2, 5)
        grid.setColumnStretch(6, 1)
        outer.addLayout(grid)
        outer.addWidget(_hint(
            self, "坐标是子系统桌面的坐标；抖动会围绕该点随机偏移；连点一直重复到「停止」。"))

        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(6)
        once = QPushButton("点一下")
        once.setObjectName("smallButton")
        once.clicked.connect(self.on_once)
        start = QPushButton("开始连点")
        start.setObjectName("smallPrimary")
        start.clicked.connect(self.on_start)
        stop = QPushButton("停止")
        stop.setObjectName("smallButton")
        stop.clicked.connect(self.on_stop)
        close = QPushButton("关闭")
        close.setObjectName("smallButton")
        close.clicked.connect(self.close)
        for button in (once, start, stop):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(close)
        outer.addLayout(buttons)
        self.adjustSize()
        _center_dialog(master, self)

    def _values(self):
        try:
            x = int(self.x_edit.text())
            y = int(self.y_edit.text())
            interval = max(50, int(self.interval_edit.text()))
            jitter = max(0, int(self.jitter_edit.text()))
            delay = max(0, int(self.delay_edit.text()))
        except ValueError:
            show_error(self, "参数不合法", "X / Y / 间隔 / 抖动 / 延时必须是整数")
            return None
        button = {"左键": "left", "右键": "right", "中键": "middle"}.get(
            self.button_box.currentText(), "left")
        return x, y, button, interval, jitter, delay

    def _send(self, payload, on_ok=None) -> None:
        """后台发命令，结果回主线程处理；不阻塞界面。"""
        cmd = str(payload.get("cmd", ""))

        def work():
            return launcher.agent_request(self.sid, payload)

        def done(reply):
            if self._cleaned:
                # 对话框已关闭。若关闭时 click_loop 请求还在路上，停止请求
                # 可能先到代理：等启动返回后补发一次 click_stop，避免连点停不下来。
                if cmd == "click_loop" and reply and reply.get("ok"):
                    self.master._run_bg(
                        lambda: launcher.agent_request(
                            self.sid, {"cmd": "click_stop"}, timeout=3))
                return
            if not self._alive:
                return
            if not reply:
                show_error(
                    self, "点击失败",
                    "会话内代理没有响应（多半是代理未运行）。\n"
                    "请重新登录该子系统后再试。")
                return
            if not reply.get("ok"):
                show_error(self, "点击失败", str(reply))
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
            backend_name = reply.get("backend", "")
            suffix = f" [{backend_name}]" if backend_name else ""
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

    def _cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        self._alive = False

        def work():
            try:
                launcher.agent_request(self.sid, {"cmd": "click_stop"}, timeout=3)
            except Exception:  # noqa: BLE001
                pass

        self.master._run_bg(work)

    def done(self, result: int) -> None:
        self._cleanup()
        super().done(result)


class HelpDialog(_Dialog):
    def __init__(self, parent: QWidget | None, text: str) -> None:
        super().__init__(parent, "RdpDeck 怎么用")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        view = QTextEdit(self)
        view.setObjectName("helpText")
        view.setReadOnly(True)
        view.setFrameShape(QFrame.Shape.NoFrame)
        view.setPlainText(text)
        view.document().setDocumentMargin(8)
        view.setMinimumWidth(600)
        outer.addWidget(view, 1)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.addStretch(1)
        ok = QPushButton("知道了")
        ok.setObjectName("btnPrimary")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        buttons.addWidget(ok)
        outer.addLayout(buttons)
        self.resize(700, 640)
        _center_dialog(parent, self)


class ImageDialog(_Dialog):
    """截图预览窗口（对应旧版 _preview 的 Toplevel）。"""

    def __init__(self, parent: QWidget | None, pixmap: QPixmap) -> None:
        super().__init__(parent, "截图")
        if pixmap.height() > 680:
            pixmap = pixmap.scaledToHeight(680, Qt.TransformationMode.SmoothTransformation)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)
        image = QLabel(self)
        image.setObjectName("previewImage")
        image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        image.setPixmap(pixmap)
        image.setMinimumSize(pixmap.width(), pixmap.height())
        outer.addWidget(image, 1, Qt.AlignmentFlag.AlignCenter)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.addStretch(1)
        close = QPushButton("关闭")
        close.setObjectName("btnGhost")
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        outer.addLayout(buttons)
        self.resize(pixmap.width() + 36, min(pixmap.height() + 72, 760))
        _center_dialog(parent, self)


def run() -> int:
    """启动 PySide6 界面（entry.py 默认走这里；RDPDECK_UI=tk 回退 gui.py）。"""
    global _ACTIVE_APP
    # 从测试版目录升级上来时先把配置搬过来，否则看起来像"子系统全没了"
    migrated = core.migrate_legacy_data()
    try:
        crash = open(core.data_dir() / "gui-crash.log", "a", buffering=1, encoding="utf-8")
        faulthandler.enable(crash)
    except OSError:
        pass
    app = create_application()
    sys.excepthook = _excepthook
    window = App()
    _ACTIVE_APP = window
    if migrated:
        window.log.ok(migrated)
    server = None
    try:
        from . import api as script_api
        server = script_api.ScriptApiServer(window.log)
        server.start()
    except Exception as exc:  # noqa: BLE001
        window.log.warn(f"脚本接口启动失败：{exc}")
    try:
        window.show()
        code = app.exec()
    finally:
        _ACTIVE_APP = None
        if server is not None:
            try:
                server.stop()
            except Exception:  # noqa: BLE001
                pass
    return int(code)


if __name__ == "__main__":
    sys.exit(run())
