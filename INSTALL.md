# RdpDeck 安装说明（Windows x64）

## 系统要求
- Windows 10/11 客户端版（Home/Pro），x64
- 管理员权限
- 已安装 RDPWrap 且 ini 匹配本机 termsrv.dll 版本

## 安装步骤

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
  - 显示 `SendInput` 且有「退回 SendInput」计数：说明 Interception 通道不可用
    （缺 `C:\Users\Public\RdpDeck\interception.dll`，或 Interception 驱动未装/未重启）。
   使用原始输入的游戏通常会忽略 SendInput 的点击，因此表现为"点了没反应"。
    修复：重装 [Interception](https://github.com/oblitum/Interception)，重启后确认
    服务 `keyboard`/`mouse` 为 Running，并把 `interception.dll`（x64）复制到
    `C:\Users\Public\RdpDeck\`。
  - 计数为 0 且「失败 N」：状态栏会带出具体原因（绝对定位失败 / 光标卡住 / 按钮发送失败）。
  - 抖动（px）默认 0；调大会让每次点击在目标附近随机偏移，小按钮容易打空。

## 许可
源码 MIT（LICENSE）；第三方组件见 NOTICES.md。
本包含 FreeRDP/FFmpeg/OpenSSL 等运行时 DLL，各自遵循其许可。其中 **FFmpeg 为
GPLv3 构建**（gyan.dev `9.1-full_build`）：包内随附 `LICENSE-GPLv3.txt` 与
`COMPLIANCE.md`，后者给出对应源码（commit `74e4393595`）的获取方式与书面要约；
不想受 GPLv3 约束可自建最小 LGPL 构建替换，步骤见 `COMPLIANCE.md` 第 6 节。
