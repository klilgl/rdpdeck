# RdpDeck 2.0 Beta (Windows x64)

在 Windows 客户端版（Home/Pro）上管理**多个隔离的远程桌面子系统**：每个子系统是独立的
Windows 会话/账号，画面嵌入主界面，输入相互隔离。适合"主机办公的同时，在子系统里跑
游戏 / 挂机 / 测试"。

> ⚠️ **使用前必读**：本工具依赖 RDPWrap 启用多会话，会修改微软 `termsrv.dll` 行为，
> **可能违反 Microsoft EULA，请自行评估合规性，使用风险自负**。软件按 MIT 提供，无任何担保。

## ✨ 功能

- 多子系统管理，独立账号/会话互不干扰
- 基于 FreeRDP 的原生嵌入画面
- Interception 输入隔离（F9 接管/释放），子系统不抢主机键鼠
- 会话保留（断开接回）/ 带门禁的注销流程
- 连接守卫 + 看门狗，代理宏（按键/前台/脚本）

## 📦 包内容

```
RdpDeck/
  RdpDeck.exe            主程序
  native/runtime/        运行时 DLL（必须与 exe 同级保留！）
  INSTALL.md             详细安装说明
  README.md / docs/      文档与架构/已知问题分析
  LICENSE / NOTICES.md   许可与第三方声明
  LICENSE-GPLv3.txt      FFmpeg(GPLv3) 许可证全文
  COMPLIANCE.md          FFmpeg 对应源码获取方式与书面要约
```

## 🚀 安装（详见 INSTALL.md）

1. 解压到任意目录（**保留 native/runtime 文件夹**，别只拷 exe）
2. 装 [VC++ Redistributable x64](https://aka.ms/vs/17/release/vc_redist.x64.exe)
3. 装 [RDPWrap](https://github.com/stascorp/rdpwrap)（ini 需匹配本机 termsrv 版本）
4. 装 [Interception](https://github.com/oblitum/Interception)（输入隔离，需重启）
5. **以管理员身份**运行 RdpDeck.exe，添加子系统账号即可

**系统要求**：Windows 10/11 客户端版 x64 + 管理员权限。

## ⚠️ 已知问题

反复"断开→重连保留会话"可能触发服务端图形子系统退化（黑屏→所有账号无法登录，需重启）。
根因与 NVIDIA 驱动的 DWM 合成表面显存泄漏相关（NVIDIA vGPU bug 3583766 同源），
**无 GPU 虚拟机不受影响**。建议减少反复重连（保持连接/收起）、用门禁注销。
详见包内 `docs/wedge-analysis.md`。

## 📄 许可

- 源码：MIT
- 第三方运行时（FreeRDP/FFmpeg/OpenSSL 等）遵循各自许可，见 `NOTICES.md`
- **FFmpeg 为 GPLv3 构建**（gyan.dev `9.1-full_build`）：随包附
  `LICENSE-GPLv3.txt` 全文；`COMPLIANCE.md` 给出对应源码
  （commit `74e4393595cf2b5857f0da925c4e0dd74ea306e5`，官方 tarball
  https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz）与 GPLv3 §6b 书面要约
- 不含微软二进制（termsrv.dll / 更新包）

## 💬 反馈 / 贡献

- Bug / 建议：[Issues](https://github.com/klilgl/rdpdeck/issues)（请附 Windows build、
  GPU+驱动版本、复现步骤，**抹掉密码/SID/用户名**）
- 贡献：见仓库 `CONTRIBUTING.md`

源码：https://github.com/klilgl/rdpdeck
