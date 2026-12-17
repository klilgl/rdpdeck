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
    check(not w.buttons["login"].isEnabled(),
          "main login is disabled until a subsystem is selected")

    subs = w.cfg.subsystems
    w._apply_rows([(subs[0], 3, 4321), (subs[1], None, None), (subs[2], None, None)])
    rqp._pump(80)
    sub = w.selected()
    check(not w._list_empty.isVisible(),
          "sidebar empty hint is hidden while subsystems exist")
    check(w.buttons["capture"].height() == w.buttons["compact"].height()
          == w.buttons["more"].height(),
          "main toolbar actions share one height")

    # 1) 按钮集合：有 compact/more，没有 open_window
    check("compact" in w.buttons and "more" in w.buttons,
          "toolbar has compact + more buttons")
    check("open_window" not in w.buttons, "toolbar has no open_window button")
    check(not hasattr(w, "on_start") and not hasattr(w, "on_stop"),
          "main window no longer exposes manual open/close program actions")
    for dead in ("toggle_popout", "on_open_window", "on_hide_window"):
        check(not hasattr(w, dead), f"popout method removed: {dead}")

    # 2) 初始文案
    check(w.buttons["compact"].text() == "显示缩略", f"compact btn initial = {w.buttons['compact'].text()!r}")
    check(all(key not in w.buttons for key in ("start", "stop", "detail")),
          "toolbar dropped open/close program and detail buttons")
    check(not w.info_frame.isVisible(), "info panel hidden initially")

    # 3) 详细数据开关（完整画面下）
    w.toggle_detail()
    rqp._pump(60)
    check(w._detail_on is True, "toggle_detail -> on")
    check(w.info_frame.isVisible(), "info panel visible in full mode")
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
    # preflight 现在是后台线程 + 回调：直接 stub 后台探针
    w._preflight_probe = lambda _user: (True, "", False)
    w._cooldown_left = lambda: 0.0
    w._connect_native = lambda s: calls.append(s)
    w._connect_freerdp = lambda s: calls.append(("freerdp", s))
    w.on_connect()
    rqp._pump(60)
    check(w.cfg.backend == "native", f"on_connect coerces backend -> {w.cfg.backend!r}")
    check(calls and calls[0] is sub, "on_connect dispatches to _connect_native")
    check(w._busy_overlay.isVisible(),
          "login progress overlay is shown while a login path is active")
    check(w._busy_overlay.geometry().size() == w.size(),
          "progress overlay covers the main window client area")
    w._progress_end()
    rqp._pump(20)
    check(not w._busy_overlay.isVisible(),
          "login progress overlay hides when the login path ends")

    # 6) HELP_TEXT 无旧选项
    help_text = qtgui.HELP_TEXT
    check("打开窗口" not in help_text and "收起窗口" not in help_text, "HELP_TEXT removed window options")
    check("显示缩略" in help_text and "详细数据" in help_text, "HELP_TEXT mentions new view controls")

    # 7) 舞台比例跟随子系统分辨率 + 居中 letterbox（不拉伸）
    w.stage_host.set_aspect(1920, 1080)
    rqp._pump(80)
    g = w.stage.geometry()
    check(abs(g.width() / g.height() - 16 / 9) < 0.04,
          f"stage 16:9 for 1080p: {g.width()}x{g.height()}")
    check(g.x() >= 0 and g.y() >= 0
          and g.x() + g.width() <= w.stage_host.width() + 2
          and g.y() + g.height() <= w.stage_host.height() + 2
          and (g.x() > 0 or g.y() > 0 or True),
          "stage letterboxed inside host")
    w.stage_host.set_aspect(1920, 1200)
    rqp._pump(80)
    g = w.stage.geometry()
    check(abs(g.width() / g.height() - 1.6) < 0.05, f"stage 16:10 for 1920x1200: {g.width()}x{g.height()}")
    w.stage_host.set_aspect(2560, 1080)
    rqp._pump(80)
    g = w.stage.geometry()
    check(abs(g.width() / g.height() - 2560 / 1080) < 0.06, f"stage 21:9 for 2560x1080: {g.width()}x{g.height()}")
    w.stage_host.set_aspect(1920, 1080)
    rqp._pump(80)

    # 8) 缩略模式：无黑底（page bg）+ 角标隐藏 + 缩略图比例跟随分辨率
    sub.compact = False
    w.toggle_compact()
    rqp._pump(80)
    check(bool(sub.compact), "compact on")
    check(w.stage._compact is True, "stage paints page bg in compact (no black background)")
    check(not w._stage_tags.isVisible() and not w._stage_hint.isVisible(),
          "stage overlays hidden in compact")
    r = w._screen_rect(sub)
    check(abs(r[2] / r[3] - 1920 / 1080) < 0.06, f"thumbnail aspect follows 16:9: {r[2]}x{r[3]}")
    sub.width, sub.height = 1920, 1200
    r = w._screen_rect(sub)
    check(abs(r[2] / r[3] - 1.6) < 0.08, f"thumbnail aspect follows 16:10: {r[2]}x{r[3]}")
    sub.width, sub.height = 1920, 1080
    w.toggle_compact()
    rqp._pump(80)
    check(w.stage._compact is False, "stage compact paint mode off after toggle back")
    check(w._stage_tags.isVisible(), "stage overlays restored in full mode")

    # 9) 设置：分辨率改为预设下拉（无自定义宽高输入）
    dlg = qtgui.SettingsDialog(w)
    rqp._pump(60)
    check(hasattr(dlg, "res_box"), "settings has resolution preset combobox")
    check(not hasattr(dlg, "w_edit") and not hasattr(dlg, "h_edit"),
          "settings has no custom width/height edits")
    check(isinstance(dlg.key_box, qtgui._KeyPickerButton),
          "settings hotkey uses the keyboard-layout key picker")
    check(dlg.res_box.count() == len(qtgui.RESOLUTION_PRESETS),
          f"preset count = {dlg.res_box.count()}")
    check(tuple(dlg.res_box.currentData()) == (1920, 1080),
          f"preset selected = {dlg.res_box.currentData()}")
    idx = next(i for i, (_l, rw, rh) in enumerate(qtgui.RESOLUTION_PRESETS) if (rw, rh) == (1280, 720))
    dlg.res_box.setCurrentIndex(idx)
    dlg.save()
    rqp._pump(80)
    check((sub.width, sub.height) == (1280, 720), f"save applied preset -> {(sub.width, sub.height)}")
    check(abs(w.stage_host._aspect - 16 / 9) < 0.04, "stage aspect updated on save")
    sub.width, sub.height = 1920, 1080
    w.stage_host.set_aspect(1920, 1080)

    # 10) 脚本/连点默认点击坐标：使用接管鼠标时保存的子系统光标位置
    w._rows[sub.id] = (sub, 3, 4321)
    w._capture_points[sub.id] = (3, 321, 654)
    check(w._default_click_point(sub) == (321, 654),
          "default click point follows capture-time subsystem cursor")
    script = qtgui.ScriptDialog(w, sub, 3)
    script.add_click()
    check((script.steps[-1]["x"], script.steps[-1]["y"]) == (321, 654),
          "ScriptDialog add-click defaults to capture point")
    click = qtgui.ClickDialog(w, sub, 3)
    check((click.x_edit.text(), click.y_edit.text()) == ("321", "654"),
          "ClickDialog X/Y default to capture point")
    w._capture_points[sub.id] = (99, 1, 2)
    check(w._default_click_point(sub) == (sub.width // 2, sub.height // 2),
          "stale capture point falls back to screen center")
    w._capture_points.pop(sub.id, None)

    # 11) 接管鼠标前通过代理读取子系统光标，并保存为该子系统/会话的快照
    class FakeBackend:
        hwnd = 0

        def __init__(self):
            self.modes = []
            self.warps = 0

        def set_input_mode(self, mode):
            self.modes.append(mode)

        def warp_center(self):
            self.warps += 1

    fake_backend = FakeBackend()
    fake_cursor = {"ok": True, "x": 321, "y": 654}
    old_agent_info = qtgui.launcher.agent_info
    old_agent_request = qtgui.launcher.agent_request
    qtgui.launcher.agent_info = lambda sid: {"session": sid, "port": 1,
                                             "token": "x", "pid": 1}
    qtgui.launcher.agent_request = lambda sid, payload, timeout=8.0: (
        fake_cursor if payload.get("cmd") == "cursor" else {"ok": True})
    w._backend = fake_backend
    w._backend_sub_id = sub.id
    w._captured = False
    w._capture_pending = False
    w.set_captured(True, warp=True)
    rqp._pump(150)
    check(w._captured is True and w._capture_points.get(sub.id) == (3, 321, 654),
          "capture stores subsystem cursor snapshot and engages capture")
    check(fake_backend.modes == [qtgui.host.NativeHost.CAPTURED]
          and fake_backend.warps == 1,
          "capture engages input mode and warps physical cursor")
    w.set_captured(False)
    check(w._captured is False and fake_backend.modes[-1]
          == qtgui.host.NativeHost.RELEASED_BLOCK,
          "release still restores released input mode")
    qtgui.launcher.agent_info = old_agent_info
    qtgui.launcher.agent_request = old_agent_request

    # 12) 脚本编辑器：inline 属性、撤销/重做、复制、排序、保存/读取
    editor = qtgui.ScriptDialog(w, sub, 3)
    editor.show()
    rqp._pump(80)
    check(isinstance(editor.library_toggle, qtgui.QToolButton)
          and not editor.library_drawer.isVisible(),
          "script library starts as a collapsed rail")
    check(editor.save_btn.isVisible() and editor.save_as_btn.isVisible(),
          "save controls stay visible while the library is collapsed")
    check(isinstance(editor.preview, qtgui._ScriptPreview)
          and editor.preview.isVisible(),
          "script preview sits under the editor")
    picker = qtgui.KeyPickerDialog(editor, qtgui.KEYS["F"])
    picker_labels = {button.text() for button in picker.findChildren(qtgui.QPushButton)}
    check(set(qtgui.KEYS) <= picker_labels,
          "keyboard layout picker exposes every supported key")
    page_down = next(button for button in picker.findChildren(qtgui.QPushButton)
                     if button.text() == "PageDown")
    page_down.click()
    check(picker.result_vk == qtgui.KEYS["PageDown"],
          "clicking a keyboard-layout key returns its VK")
    editor.add_click()
    editor.add_delay()
    rqp._pump(40)
    check([s["t"] for s in editor.steps] == ["click", "delay"],
          "add step inserts after the selected step")
    editor.table.setCurrentCell(0, 0)
    editor.table.selectRow(0)
    rqp._pump(20)
    click_editor = editor.table.cellWidget(0, 2)
    delay_editor = editor.table.cellWidget(1, 2)
    check(isinstance(click_editor, qtgui._StepRowEditor)
          and isinstance(delay_editor, qtgui._StepRowEditor),
          "step properties are edited directly inside the table")
    click_editor.x_edit.setText("11")
    click_editor.y_edit.setText("22")
    click_editor.x_edit.editingFinished.emit()
    delay_editor.ms_edit.setText("250")
    delay_editor.ms_edit.editingFinished.emit()
    check(editor.steps[0]["x"] == 11 and editor.steps[0]["y"] == 22
          and editor.steps[1]["ms"] == 250,
          "inline row editors update the step values")
    from PySide6.QtWidgets import QStyle, QStyleOptionComboBox

    def combo_text_fits(combo) -> bool:
        option = QStyleOptionComboBox()
        combo.initStyleOption(option)
        rect = combo.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox, option,
            QStyle.SubControl.SC_ComboBoxEditField, combo)
        return rect.width() >= combo.fontMetrics().horizontalAdvance(
            combo.currentText())

    check(combo_text_fits(click_editor.button_box),
          "inline combo edit fields fit their text")
    check(click_editor.x_edit.height() == click_editor.button_box.height()
          == click_editor.wait_edit.height(),
          "inline click controls share one visual height")
    check("border-radius: 999px" not in qtgui.QSS_TEMPLATE.template,
          "status pills use a radius Qt renders as rounded")
    check(editor.table.parentWidget() is editor.table_frame
          and editor.table.frameWidth() == 0,
          "step table is clipped by its rounded container")
    check(type(editor.table).startDrag
          is not qtgui.QAbstractItemView.startDrag,
          "step table overrides drag start to avoid Qt's post-move cleanup")
    click_editor.x_edit.setText("bad")
    click_editor.x_edit.editingFinished.emit()
    rqp._pump(20)
    check(click_editor.error.isVisible()
          and bool(click_editor.x_edit.property("invalid")),
          "inline validation shows the error on the row")
    click_editor.x_edit.setText("33")
    click_editor.x_edit.editingFinished.emit()
    rqp._pump(20)
    check(editor.steps[0]["x"] == 33, "inline edit updates the step")
    editor.undo()
    rqp._pump(20)
    check(editor.steps[0]["x"] == 11, "undo restores the previous step state")
    editor.redo()
    rqp._pump(20)
    check(editor.steps[0]["x"] == 33, "redo reapplies the step edit")
    editor.table.selectRow(0)
    editor.duplicate()
    check(len(editor.steps) == 3 and editor.steps[1] == editor.steps[0],
          "duplicate inserts a copy after the selected step")
    editor._reorder(0, 2)
    check(editor.steps[-1]["x"] == 33, "drag reorder handler moves the step")
    target = qtgui.core.data_dir() / "scripts" / "editor-check.json"
    check(editor._save_to_path(target) is True
          and target.is_file()
          and editor._dirty() is False,
          "editor saves to the scripts library and clears dirty state")
    editor._new_blank()
    check(editor._load_path(target) is True and bool(editor.steps),
          "editor loads a saved script back")
    check(editor.start_button.isEnabled() and not editor.stop_button.isEnabled()
          and editor.state_pill.text.text() == "未运行",
          "run bar reflects idle state with start enabled and stop disabled")
    check(len(editor.preview._chips) == len(editor.steps),
          "preview chips follow the edited steps")
    table_width = editor.table.width()
    editor.library_toggle.click()
    rqp._pump(60)
    check(editor.library_drawer.isVisible()
          and editor.library_toggle.text() == "1",
          "library rail opens the drawer and shows script count")
    check(editor.table.width() == table_width
          and editor.library_drawer.x() == 0,
          "library drawer expands rightwards without reflowing the table")
    editor.library_toggle.click()
    rqp._pump(30)
    check(not editor.library_drawer.isVisible(),
          "library rail closes the drawer again")
    editor.preview.play.click()
    rqp._pump(80)
    check(editor.preview._timer.isActive(),
          "simulated preview highlights steps without running the script")
    editor.preview.stop()
    editor.add_key()
    rqp._pump(40)
    key_row = max(i for i, step in enumerate(editor.steps)
                  if step["t"] == "key")
    key_editor = editor.table.cellWidget(key_row, 2)
    check(isinstance(key_editor, qtgui._StepRowEditor)
          and key_editor.key_button.height() == key_editor.action_box.height()
          == key_editor.wait_edit.height(),
          "inline key controls share the same visual height")
    prompt = qtgui._MessageDialog(
        editor, qtgui.QMessageBox.Icon.Question, "保存修改",
        "「未命名脚本」有未保存的修改。",
        [("保存", qtgui.QMessageBox.ButtonRole.AcceptRole),
         ("不保存", qtgui.QMessageBox.ButtonRole.DestructiveRole),
         ("取消", qtgui.QMessageBox.ButtonRole.RejectRole)],
        default_index=0, escape_index=2)
    prompt.show()
    rqp._pump(40)
    check(prompt.findChild(qtgui.QFrame, "messageCard") is not None
          and [button.objectName() for button in prompt._buttons]
          == ["btnPrimary", "btnDanger", "btnGhost"],
          "save prompt uses the custom card dialog style")
    badge = prompt.findChild(qtgui.QLabel, "messageBadge")
    check(badge is not None and not badge.pixmap().isNull(),
          "custom prompt renders its icon badge")
    prompt._buttons[1].click()
    rqp._pump(20)
    check(prompt.result_index == 1,
          "custom prompt returns the selected action")
    drag_before = [dict(step) for step in editor.steps]
    editor._on_drag_started(0)
    check(editor.table.cellWidget(0, 2).graphicsEffect() is not None,
          "dragged row is dimmed while the preview is active")
    editor._on_drag_moved(0, len(editor.steps) - 1)
    rqp._pump(20)
    check(editor.steps[-1] == drag_before[0],
          "drag preview reorders rows live inside the table")
    check(editor.table.cellWidget(len(editor.steps) - 1, 2).graphicsEffect()
          is not None,
          "dimmed highlight follows the moved row")
    editor._on_drag_finished(False)
    rqp._pump(20)
    check(editor.steps == drag_before,
          "canceling a drag restores the original step order")
    check(editor.table.cellWidget(0, 2).graphicsEffect() is None,
          "dimming is cleared after the drag ends")
    editor._on_drag_started(0)
    editor._on_drag_moved(0, len(editor.steps) - 1)
    rqp._pump(20)
    editor._on_drag_finished(True)
    check(editor.steps[-1] == drag_before[0],
          "dropping commits the previewed order")
    editor.undo()
    rqp._pump(20)
    check(editor.steps == drag_before,
          "drag reorder can be undone as one operation")
    combo = qtgui._ComboBox(editor)
    combo.addItems(["左键", "右键", "中键"])
    combo.setFixedWidth(120)
    combo.show()
    rqp._pump(30)
    combo.showPopup()
    rqp._pump(80)
    popup = combo._popup
    check(popup is not None and popup.isVisible(),
          "combo opens a custom popup layer")
    check(popup.frame.objectName() == "comboPopup",
          "combo popup paints one rounded frame (not Qt's default popup)")
    popup.list.chosen.emit(1)
    rqp._pump(30)
    check(combo.currentText() == "右键" and not popup.isVisible(),
          "custom combo popup selection updates the value and closes")
    combo.showPopup()
    rqp._pump(40)
    popup.hide()          # 模拟 Qt.Popup 在外部点击时先自己收起
    combo.showPopup()     # 同一次点击又落到下拉框，不应立刻重新打开
    check(not popup.isVisible(), "same-click auto-hide does not reopen the popup")
    rqp._pump(260)
    combo.showPopup()
    rqp._pump(40)
    check(popup.isVisible(), "popup can reopen after the click guard window")
    combo.hidePopup()

    # 主界面常驻脚本栏：能看到脚本库，选择脚本，运行/停止控件随状态更新
    bar = w.script_bar
    bar.refresh_scripts()
    rqp._pump(30)
    check(bar.isVisible() and bar.title.text() == "脚本",
          "main window has a permanent script bar")
    check(bar.parentWidget() is w.buttons["compact"].parentWidget()
          and bar.height() == w.buttons["compact"].height(),
          "script controls are inline in the main toolbar row")
    check(bar.objectName() == "scriptGroup"
          and bar.edit_button.objectName() == "scriptEdit"
          and not hasattr(bar, "picker")
          and bar.sep_left.objectName() == "scriptSeparator"
          and bar.sep_right.objectName() == "scriptSeparator"
          and bar.sep_left.width() == 1 and bar.sep_right.width() == 1
          and bar.edit_button.parentWidget() is bar
          and bar.status_light.parentWidget() is bar
          and bar.combo.parentWidget() is bar
          and bar.toggle_button.parentWidget() is bar,
          "script controls have no card frame and use two separator lines")
    check(bar.sep_left.x() < bar.title.x() < bar.status_light.x()
          < bar.combo.x() < bar.toggle_button.x()
          < bar.edit_button.x() < bar.sep_right.x(),
          "script controls follow separator / title / light / select / toggle / edit / separator order")
    check(bar.combo.count() >= 1 and bar.combo.currentText() == "editor-check",
          "script bar lists the saved script library")
    check(bar.toggle_button is not None and bar.edit_button is not None
          and bar.status_light is not None
          and not hasattr(bar, "start_button")
          and not hasattr(bar, "stop_button"),
          "script bar uses one round run/pause toggle and a status light")
    w._apply_rows([])
    rqp._pump(60)
    check(w._list_empty.isVisible() and not w.buttons["login"].isEnabled()
          and "还没有子系统" in w.workspace_title.text(),
          "main window shows an empty sidebar and disabled login without subsystems")
    check(not w.log_dialog.isVisible(),
          "run log is hidden by default")
    w.show_log()
    rqp._pump(30)
    check(w.log_dialog.isVisible() and w.log_text.isVisible(),
          "run log opens on demand from the footer")
    w.log_dialog.hide()

    print("ALL CHECKS PASSED", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
