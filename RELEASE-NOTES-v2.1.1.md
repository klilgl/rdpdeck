# RdpDeck 2.1.1 beta (Windows x64)

本版修复原生宿主里的鼠标/键盘输入状态残留，并更新了 session wedge 的结论与缓解建议。
功能基础见 [2.1.0 beta](https://github.com/klilgl/rdpdeck/releases/tag/v2.1.0beta)。

## 🎮 输入状态修复

- 原生宿主现在跟踪已经发给远端、尚未收到 keyup / button-up 的键盘键和鼠标按键。
- 失焦、窗口停用、窗口隐藏、捕获丢失、切换「接管/释放鼠标」模式以及断开连接时，
  宿主会主动补发释放，避免远端一直认为键还按着。
- 焦点丢失后迟到的 keydown / WM_CHAR 不再注入，避免按 Win 打开本机开始菜单后
  Win 键卡在子系统中。
- 正常左键抬起时的内部 `ReleaseCapture` 不会误释放仍然按住的键盘键。
- 修复鼠标、键盘互相抢占导致远端卡键或卡鼠标按键的问题。

## 📝 文档更新

- 更新 `docs/wedge-analysis.md`：DWM / 会话重启只释放用户态部分；深层 GPU 泄漏和
  wedge 会跨会话累积，只有重启系统才能清掉。
- 不再建议用 DWM 重启或“诱导释放”类进程作为 wedge 缓解手段；改为避免连接 churn、
  门禁注销、降低泄漏速率，以及按重启预算/看门狗主动重启。

## 📦 升级与兼容

- 推荐直接使用 2.1.1 发布包；手动升级请替换 `RdpDeck.exe` 和
  `native/runtime/rdpdeck_host.dll`。
- 配置目录、子系统列表、脚本库、脚本 API 与 2.1.0 beta 兼容。
- 原生宿主与 Python 侧代码都已重新构建并经过验证。

## ⚠️ 已知问题

- 主界面「更多」菜单与子系统卡片右键菜单仍使用原生 `QMenu`，尚未统一到自定义圆角弹层。

## 📄 许可

- 源码：**GNU GPLv3**（`LICENSE`）
- Qt for Python（PySide6）/ Qt 6：**LGPLv3**，许可全文见 `LICENSE.LGPLv3`
- 第三方运行时遵循各自许可，见 `NOTICES.md` 和 `COMPLIANCE.md`
