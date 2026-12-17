# RdpDeck 2.1.0 (Windows x64)

本版把主界面迁移到 PySide6 / Qt 6，并补齐脚本编辑器、脚本 API 和主界面脚本控制。
旧 Tkinter 界面保留为回退；配置目录、子系统列表和脚本库继续沿用现有格式。

## ✨ 新界面与主界面

- 主界面默认使用 PySide6 / Qt 6，支持浅色「墨蓝」与深色「暗夜」主题。
  可用 `--tk`、`--ui tk` 或 `RDPDECK_UI=tk` 回退 Tkinter；未安装 PySide6 时自动回退。
- 画面按子系统分辨率比例显示并居中，新增分辨率预设；缩略视图不再使用黑底。
- 日志改为按需查看：主界面不再常驻日志卡片，底部「日志」按钮打开运行日志窗口。
- 登录、注销显示居中进度层：旋转指示 + 标题 + 当前步骤，完成后自动收起。
- 主界面工具栏常驻脚本控制：脚本选择、编辑、状态指示灯和圆形运行/暂停切换；
  详细运行信息放在状态灯 tooltip 中。
- 主界面移除手动「打开程序 / 关闭程序」按钮；「详细数据」移到「更多」菜单。
- 提示、确认和问题对话框改为自定义卡片样式，并补上自定义图标。
- 下拉使用带圆角和阴影的自定义弹层；状态胶囊、焦点反馈和深浅主题对比度统一。

## 🧩 脚本编辑与 API

- 脚本编辑器重构：脚本库栏、属性检查器、键盘布局选键、表内步骤编辑、
  实时拖拽排序预览、撤销/重做、未保存提示、快捷键和单轮时长预估。
- 脚本点击默认使用接管鼠标时记录的子系统光标位置。
- 主界面脚本控制可在当前选中的子系统上选择并运行已保存脚本，支持状态轮询、
  停止失败重试、状态未知提示和关闭程序时停止脚本。
- 新增本地 HTTP JSON 脚本 API：外部程序可按当前活动子系统顺序查询状态、
  播放脚本和停止播放。规范见 [docs/script-api.md](docs/script-api.md)，
  验证程序见 [scripts/verify_script_api.py](scripts/verify_script_api.py)。

## 🛠️ 稳定性与行为

- Qt 界面中耗时的登录、注销、会话扫描等操作继续放在后台线程，
  修复登录回退循环和会话显示问题。
- 关闭连点对话框后，尚未完成启动的连点循环会被取消。
- 表格拖拽排序、内联步骤控件高度、长键名/属性标签裁切和下拉框文字裁切已修复。

## 📦 兼容与升级

- 继续使用 2.0.x 的配置目录、子系统列表和脚本库。
- 原生宿主与运行时依赖在本版本中没有变更。

## 📦 包内容

```
RdpDeck/
  RdpDeck.exe              主程序（已包含 PySide6 / Qt 6）
  native/runtime/          FreeRDP、FFmpeg、OpenSSL、rdpdeck_host.dll 与 VC++ 运行时
  docs/                    设计规范、架构说明与界面预览
  patches/                 FreeRDP 修改补丁（Apache-2.0 合规）
  README.md / INSTALL.md
  LICENSE / LICENSE.LGPLv3 / NOTICES.md / COMPLIANCE.md
  RELEASE-NOTES-v2.1.0.md
```

发布包解压后必须保留 `native/runtime/` 目录，不要只拷贝 `RdpDeck.exe`。

## ⚠️ 已知问题

- 主界面「更多」菜单与子系统卡片右键菜单仍使用原生 `QMenu`，
  尚未统一到自定义圆角弹层；这是当前 UI 设计系统记录的已知例外。

## 📄 许可

- 源码：**GNU GPLv3**（`LICENSE`）
- Qt for Python（PySide6）/ Qt 6：**LGPLv3**，许可全文见 `LICENSE.LGPLv3`
- 第三方运行时遵循各自许可，见 `NOTICES.md` 和 `COMPLIANCE.md`

## 💬 反馈 / 贡献

- Bug / 建议：[Issues](https://github.com/klilgl/rdpdeck/issues)
  （请附 Windows build、GPU + 驱动版本、RDPWrap ini 版本、复现步骤，
  并抹掉密码、SID 和用户名）
- 贡献说明见 `CONTRIBUTING.md`
