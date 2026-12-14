# RdpDeck

在 Windows 客户端版（Home/Pro）上管理**多个隔离的远程桌面子系统**的工具。每个子系统是一个
独立的 Windows 会话/账号，画面嵌入到主界面，输入相互隔离——适合"一边在主机办公，一边在
子系统里跑游戏/挂机/测试"这类场景。

> ⚠️ **免责声明**：本项目依赖 [RDPWrap](https://github.com/stascorp/rdpwrap) 在客户端
> Windows 上启用多会话，这会修改微软 `termsrv.dll` 的行为，**可能违反 Microsoft EULA**。
> 请自行评估合规性，**使用风险自负**。本项目按 GPLv3 提供，不含任何担保。

## 功能

- **多子系统管理**：每个子系统独立账号/会话，互不干扰
- **原生嵌入画面**：基于 FreeRDP 的原生宿主（`native/src/host.cpp`），子窗口嵌入主界面
- **输入隔离**：Interception 驱动 + F9 接管/释放，子系统不抢主机键鼠
- **会话生命周期**：保留会话（断开接回）/ 注销；**带门禁的注销流程**（注销→等服务端完全
  释放→安全后才放行下次登录）
- **连接守卫与看门狗**：连接前自检（幽灵会话/配置占用/致命事件），连接后三重断言确认
- **代理宏**：`agent` 支持按键/前台/播放脚本，用于自动化

## 环境要求

- Windows 10/11 **客户端版**（x64）。Server 版原生多会话，无需 RDPWrap。
- 管理员权限（会话管理 / RDPWrap / 驱动安装）
- [RDPWrap](https://github.com/stascorp/rdpwrap)（多会话，**需匹配本机 termsrv 版本的 ini**）
- [Interception](https://github.com/oblitum/Interception)（输入隔离驱动）
- 运行时 DLL（FreeRDP/FFmpeg/OpenSSL 等）：用 `scripts/fetch-deps.ps1` 获取

## 安装 / 运行

```powershell
# 1) 获取第三方运行时 DLL
pwsh -File scripts/fetch-deps.ps1
# 2) 安装 VC++ Redistributable、RDPWrap、Interception（见脚本提示）
# 3) 构建原生宿主（需 CMake + MSVC + FreeRDP 开发库）
cmake -S native -B native/build
cmake --build native/build --config Release
# 4) 运行（源码方式，需要管理员）
pwsh -File scripts/run-admin.ps1     # 弹 UAC，以管理员启动
# 或者：普通终端里 python entry.py，然后在界面右上角点「以管理员重启」
# 或者：在「管理员终端」里 cd 到仓库根，再 python entry.py
# 或打包 exe
pyinstaller RdpDeck.spec
```

> 提权是硬要求：创建/注销会话、`schtasks`、`cmdkey`、RDPWrap 状态检查都要管理员权限。
> 以普通权限启动时界面能打开，但登录会失败。

## 架构概览

```
entry.py / rdpdeck.gui        主界面（Tkinter），子系统列表/画面/生命周期
rdpdeck.launcher / backend*   连接后端（原生 FreeRDP / 进程式）
rdpdeck.host / native host    原生 RDP 宿主（嵌入子窗口）
rdpdeck.win32                 Win32 会话/窗口/输入 API 封装
rdpdeck.recovery              连接守卫 + 注销门禁 + 自愈
rdpdeck.accounts / core       账号/配置（密码 DPAPI 加密）
rdpdeck.agent / supervisor    代理宏 / 进程守护
```

详见 `docs/architecture.md`。

## 已知问题：RDP 重连退化（wedge）

反复"断开→重连保留会话"会触发服务端图形子系统退化，最终所有账号无法登录、需重启。
根因与 **NVIDIA 驱动的 DWM 合成表面显存泄漏**相关（参见 NVIDIA vGPU bug 3583766 及社区
报告）。**无 GPU 的虚拟机不受影响**。缓解：减少重连（保持连接/收起）、注销门禁、必要时重启。
完整分析见 `docs/wedge-analysis.md`。

## 贡献

欢迎 PR！见 `CONTRIBUTING.md`。

## 许可

- 本项目源码：**GNU GPLv3**（`LICENSE`）。可自由使用、修改、再分发，
  但**衍生作品必须以同样许可开源**；闭源分发需另行获得作者授权。
- 2.0.0 及更早的版本曾以 MIT 发布，已获得的副本仍可按 MIT 使用（不可撤回）；
  2.0.1 起适用 GPLv3。
- 第三方组件许可：见 `NOTICES.md`（FreeRDP/FFmpeg/OpenSSL/Interception/RDPWrap 等）
- **不随包分发**微软二进制（termsrv.dll/更新包）。源码仓库不提交任何二进制；
  发布包随附的运行时 DLL 遵循各自许可，FFmpeg 为 GPLv3，详见 `NOTICES.md` 与
  `COMPLIANCE.md`（对应源码与书面要约）。
