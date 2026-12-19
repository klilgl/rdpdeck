# RdpDeck

在 Windows 客户端版（Home/Pro）上管理**多个隔离的远程桌面子系统**的工具。每个子系统是一个
独立的 Windows 会话/账号，画面嵌入到主界面，输入相互隔离——适合"一边在主机办公，一边在
子系统里跑游戏/挂机/测试"这类场景。

> ⚠️ **免责声明**：本项目依赖 [RDPWrap](https://github.com/stascorp/rdpwrap) 在客户端
> Windows 上启用多会话，这会修改微软 `termsrv.dll` 的行为，**可能违反 Microsoft EULA**。
> 请自行评估合规性，**使用风险自负**。本项目按 GPLv3 提供，不含任何担保。

> **当前版本：2.1.1 beta**（修复鼠标/键盘输入状态残留，更新 wedge 分析）。
> 更新说明见 [RELEASE-NOTES-v2.1.1.md](RELEASE-NOTES-v2.1.1.md)。

## 功能

- **多子系统管理**：每个子系统独立账号/会话，互不干扰
- **现代界面**：PySide6 / Qt 6 扁平界面，支持浅色「墨蓝」与深色「暗夜」主题（设置里切换，
  保存在配置 `ui_theme`；旧 Tkinter 界面保留为回退）
- **原生嵌入画面**：基于 FreeRDP 的原生宿主（`native/src/host.cpp`），子窗口嵌入主界面
- **输入隔离**：Interception 驱动 + F9 接管/释放，子系统不抢主机键鼠
- **会话生命周期**：保留会话（断开接回）/ 注销；**带门禁的注销流程**（注销→等服务端完全
  释放→安全后才放行下次登录）
- **连接守卫与看门狗**：连接前自检（幽灵会话/配置占用/致命事件），连接后三重断言确认
- **代理宏**：`agent` 支持按键/前台/播放脚本，用于自动化
- **脚本编辑器**：步骤库 + 属性检查器、键盘布局选键、选中后插入、复制、拖拽排序、撤销/重做、
  未保存提示、脚本库管理、快捷键与单轮时长预估
- **脚本 API**：主界面运行时提供本地 HTTP JSON 接口，外部程序可按"当前活动子系统顺序"
  调用脚本播放/状态/停止（规范见 [docs/script-api.md](docs/script-api.md)）

## 环境要求

- Windows 10/11 **客户端版**（x64）。Server 版原生多会话，无需 RDPWrap。
- 管理员权限（会话管理 / RDPWrap / 驱动安装）
- [RDPWrap](https://github.com/stascorp/rdpwrap)（多会话，**需匹配本机 termsrv 版本的 ini**）
- [Interception](https://github.com/oblitum/Interception)（输入隔离驱动）
- 运行时 DLL（FreeRDP/FFmpeg/OpenSSL 等）：用 `scripts/fetch-deps.ps1` 获取

## 安装 / 运行

### 方式 A：安装程序（推荐，普通用户）

1. 从 [Releases](https://github.com/klilgl/rdpdeck/releases) 下载 `RdpDeck-Setup-*.exe`
2. **右键 → 以管理员身份运行**
3. 安装器会自动检测缺失的依赖并安装：Visual C++ 运行库、RDPWrap、Interception
   - 后两项为默认勾选任务，可在「依赖组件」页取消
   - RDPWrap 会修改 `termsrv.dll`，可能违反 Microsoft EULA；Interception 安装后需重启
4. 如提示重启，请重启后再运行 RdpDeck
5. 通过「应用和功能」卸载 RdpDeck 不会自动卸载 VC++、RDPWrap、Interception 这些共享系统组件

### 方式 A2：便携 zip（普通用户，手动装依赖）

1. 从 [Releases](https://github.com/klilgl/rdpdeck/releases) 下载 `RdpDeck-*-win-x64.zip`
2. 解压（**保留 `native/runtime/`**，别只拷 exe）
3. 安装 [VC++ Redistributable x64](https://aka.ms/vs/17/release/vc_redist.x64.exe)
4. 安装 [RDPWrap](https://github.com/stascorp/rdpwrap)（多会话核心，ini 需匹配本机 termsrv）
5. 安装 [Interception](https://github.com/oblitum/Interception)（输入隔离，可选但推荐，需重启）
6. **右键 `RdpDeck.exe` → 以管理员身份运行**

### 方式 B：从源码运行（开发者）

```powershell
git clone https://github.com/klilgl/rdpdeck.git
cd rdpdeck
pip install -r requirements.txt                                              # PySide6（界面依赖）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/fetch-deps.ps1    # 取回预编译的 native/runtime（含 rdpdeck_host.dll）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/check-env.ps1     # 自检：缺什么、下一步做什么
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/run-admin.ps1     # 以管理员启动（或 python entry.py 后点右上角「以管理员重启」）
```

> 源码运行默认启动 PySide6 新界面；想用旧 Tkinter 界面：`python entry.py --tk`
> （或 `set RDPDECK_UI=tk`）。PySide6 未安装时会自动回退 Tkinter。
> 重新生成界面预览图：`python docs/render_qt_preview.py`（离屏渲染，不会连接任何会话）。
> 外部程序调用脚本：主界面运行时见 [docs/script-api.md](docs/script-api.md)，自带的验证程序是
> `python scripts/verify_script_api.py`。

> **源码克隆不需要编译原生宿主**：`fetch-deps.ps1` 会下载固定版本的发布包并解出
> 预编译的 `rdpdeck_host.dll` 与全部运行时 DLL。只有想改 `native/src/host.cpp` 时才需要
> 方式 C。

### 方式 C：自行编译原生宿主（需要 FreeRDP 开发树）

```powershell
cmake -S native -B native/build -DFREERDP_ROOT=C:/path/to/freerdp
cmake --build native/build --config Release
```

`FREERDP_ROOT` 必须指向包含 `include/freerdp3`、`include/winpr3`、`lib` 的目录
（也可用环境变量或 `CMAKE_PREFIX_PATH` 提供）。没提供时 CMake 会直接报错并给出指引，
不会像旧版那样默认指向作者机器上的路径。

> **关于 FreeRDP 补丁**：官方 FreeRDP 3.x **可以**直接构建并运行本宿主；但服务端在
> 激活阶段就创建的动态通道（`rdpgfx`）事件可能丢失，表现为整屏白。要拿到完整 GFX
> 画面，请按 [`patches/README.md`](patches/README.md) 给 FreeRDP 打上
> `patches/freerdp-3.34.2-drdynvc-flush.patch` 再构建。随发布包分发的
> `freerdp-client3.dll` 就是打过补丁的版本（已在 `NOTICES.md` 声明修改）。

### 源码克隆可用的后端

| 后端 | 源码克隆 | 说明 |
|---|---|---|
| `native`（原生嵌入，推荐） | ✅ | `scripts/fetch-deps.ps1` 或方式 C |
| `mstsc`（回退） | ✅ | Windows 自带，无需额外文件 |
| `freerdp`（覆盖窗口） | ❌ | 需 `tools/freerdp/bin/sdl-freerdp.exe`，不在仓库 |
| `activex` | ❌ | 需 `tools/RdpHost.exe`，不在仓库 |

打包：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-release.ps1`
（会先运行验证，再构建 `dist\RdpDeck.exe`，在 `releases\` 下生成 zip，
解包复核全部文件与运行时依赖并输出 SHA256；可用 `-SkipTests` / `-SkipBuild` 跳过对应步骤。）

安装器：`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-installer.ps1`
（需要先把 VC++、Interception、RDPWrap 放到 `installer\deps\`，见 `installer\README.md`；
生成 `releases\RdpDeck-Setup-*.exe` 和对应 `.sha256`。）

> 提权是硬要求：创建/注销会话、`schtasks`、`cmdkey`、RDPWrap 状态检查都要管理员权限。
> 以普通权限启动时界面能打开，但登录会失败。

## 架构概览

```
entry.py / rdpdeck.qtgui      主界面（PySide6）；rdpdeck.gui 为 Tkinter 回退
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
- Qt for Python / Qt 6 与 Interception 使用 LGPLv3，随附 `LICENSE.LGPLv3`；
  RDPWrap 使用 Apache 2.0，全文见 `LICENSE.Apache-2.0`。
- **不随包分发**微软二进制（termsrv.dll/更新包）。源码仓库不提交任何二进制；
  发布包随附的运行时 DLL 遵循各自许可，FFmpeg 为 GPLv3，详见 `NOTICES.md` 与
  `COMPLIANCE.md`（对应源码与书面要约）。
