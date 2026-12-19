# RdpDeck 安装说明（Windows x64）

## 系统要求
- Windows 10/11 客户端版（Home/Pro），x64
- 管理员权限

## 使用安装程序（推荐）

1. 下载 `RdpDeck-Setup-*.exe`，**右键 → 以管理员身份运行**。
2. 安装程序会检测并安装缺失的依赖：
   - Microsoft Visual C++ 2015-2022 Redistributable x64（缺失时自动安装）
   - RDPWrap（缺失时安装；默认勾选，可取消。会修改 `termsrv.dll`，可能违反 Microsoft EULA）
   - Interception 输入驱动（缺失时安装并复制 x64 DLL；默认勾选，可取消，安装后需重启）
3. 在「准备安装」页可看到依赖的当前状态和即将安装的项。
4. 如安装器提示重启，请重启后再运行 RdpDeck。
5. 从「应用和功能」卸载 RdpDeck 不会自动卸载 VC++、RDPWrap、Interception
   这些共享系统组件。

> 安装器自带上述依赖的安装文件，不需要手动下载。RDPWrap 的 `rdpwrap.ini`
> 需支持本机 `termsrv.dll`；安装器使用与当前发布包相同的组件和当前 ini。

## 便携 zip 安装步骤

1. **解压**本压缩包到任意目录（路径建议不含中文/空格）。
   目录结构应为：
   ```
   RdpDeck/
     RdpDeck.exe
     native/runtime/   （运行时 DLL，必须与 exe 同级保留）
     README.md / LICENSE / NOTICES.md
   ```
   ⚠ 不要只拷 exe——`native/runtime/` 文件夹必须跟着，否则原生宿主加载失败。

2. **安装 Microsoft Visual C++ Redistributable (x64)**
   https://aka.ms/vs/17/release/vc_redist.x64.exe

3. **安装 RDPWrap**（多会话核心）
   https://github.com/stascorp/rdpwrap
   - 用 RDPWInst 安装；确保 rdpwrap.ini 支持本机 termsrv 版本
     （RDPWInst 会提示；不支持时更新 ini）。
   - 注意：RDPWrap 修改 termsrv 行为，可能违反 Microsoft EULA，自担风险。

4. **安装 Interception 驱动**（输入隔离，可选但推荐）
   https://github.com/oblitum/Interception
   安装后需重启。

5. **以管理员身份运行 RdpDeck.exe**，在界面里添加子系统（本地账号），
   设置密码，登录即可。

## 常见问题
- **登录黑屏/卡住**：见 README 与 docs/wedge-analysis.md（RDP 重连退化）。
  减少反复断开重连；必要时重启系统。
- **原生宿主加载失败**：确认 native/runtime/ 与 exe 同级，且装了 VC++ Redist。
- **多会话不生效**：RDPWrap ini 是否匹配本机 termsrv 版本。
- **脚本/连点点了没反应**：脚本面板的状态栏会显示「已点 N/M · 通道」。
  - 若直接弹「启动失败」：说明会话内代理没在跑（日志里会有「会话内代理没有启动」）。
    新版会在连上后自动拉起；仍失败时重新登录该子系统即可。
  - 显示 `SendInput` 且有「退回 SendInput」计数：说明 Interception 通道不可用
    （缺 `C:\Users\Public\RdpDeck\interception.dll`，或 Interception 驱动未装/未重启）。
   使用原始输入的游戏通常会忽略 SendInput 的点击，因此表现为"点了没反应"。
    修复：重装 [Interception](https://github.com/oblitum/Interception)，重启后确认
    服务 `keyboard`/`mouse` 为 Running，并把 `interception.dll`（x64）复制到
    `C:\Users\Public\RdpDeck\`。
  - 计数为 0 且「失败 N」：状态栏会带出具体原因（绝对定位失败 / 光标卡住 / 按钮发送失败）。
  - 抖动（px）默认 0；调大会让每次点击在目标附近随机偏移，小按钮容易打空。
- **登录被阻止，提示「用户配置单元被残留占用（没有对应会话）」**：
  账号离线时 hive 仍挂在 `HKU\<SID>` 下、`ProfileList\State` 非 0。常见原因是历史遗留的
  加载任务（`RdpDeck_Agent_*` / `RdpDeck_App_*`）在账号未登录时被触发，做了一次批处理
  登录把配置挂上了。处理：
  1. 用管理员运行 `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\fix-profile-lock.ps1`（会卸载 hive 并把 State 复位；
     先加 `-WhatIf` 可只看不动作）。
  2. 若脚本提示「still used by a process」，说明有进程仍持有配置，**重启系统**后即释放。
  3. 新版程序会在启动时自动清理离线账号的加载任务，注销/关闭时也会删除，避免再次发生。
- **不想让程序建这些加载任务**：它们只为「登录时拉起会话内代理 / 自启程序」服务，
  账号在线时才建立；若你在排查问题，可直接用管理员执行
  `schtasks /delete /f /tn RdpDeck_Agent_<账号>` 与 `schtasks /delete /f /tn RdpDeck_App_<账号>`。

## 许可
源码 **GNU GPLv3**（LICENSE）；第三方组件见 NOTICES.md。
你可以自由使用、修改、再分发，但衍生作品必须以同样许可开源；闭源分发需作者另行授权。
本包含 FreeRDP/FFmpeg/OpenSSL 等运行时 DLL，各自遵循其许可。其中 **FFmpeg 为
GPLv3 构建**（gyan.dev `9.1-full_build`）：包内随附 `LICENSE`（GPLv3 全文）与
`COMPLIANCE.md`，后者给出对应源码（commit `74e4393595`）的获取方式与书面要约；
不想受 GPLv3 约束可自建最小 LGPL 构建替换，步骤见 `COMPLIANCE.md` 第 6 节。
