# RdpDeck 2.0.1 (Windows x64)

在 Windows 客户端版（Home/Pro）上管理**多个隔离的远程桌面子系统**：每个子系统是独立的
Windows 会话/账号，画面嵌入主界面，输入相互隔离。适合"主机办公的同时，在子系统里跑
游戏 / 挂机 / 测试"。

> 2.0.1 在 2.0.0 的基础上**只改了许可证**，功能与 2.0.0 完全相同。
>
> **请使用 2.0.1。** 2.0.0 及更早版本（含 2.0 beta）曾以 MIT 发布，允许闭源衍生；
> 2.0.1 起改为 GPLv3。此前已下载的副本仍按 MIT 有效（许可不可撤回），但从本版
> 起新发布的代码与二进制均为 GPLv3。
>
> 这是 2.0 线的**第一个正式版**（此前为 2.0 beta）。
> 从 beta 升级：程序首次启动会把 `C:\ProgramData\RdpDeckBeta\config.json`
> 与 `scripts/` 自动迁移到 `C:\ProgramData\RdpDeck\`，子系统与密码不会丢。

## ⚖️ 许可证变更（2.0.1）

**源码许可由 MIT 改为 GNU GPLv3。**

- 你可以继续自由使用、修改、再分发。
- 但**衍生作品必须以同样许可（GPLv3）开源**——不能拿本项目的代码做成闭源产品分发。
- 收费本身仍然允许；GPLv3 限制的是"闭源"，不是"赚钱"。
- **不可撤回**：已经按 MIT 发布的 2.0.0 及更早副本，收到它们的人可以永久按 MIT 使用。
  本变更只约束 2.0.1 及之后的版本。
- 如需闭源集成或商业授权，请联系作者另行协商。

> ⚠️ **使用前必读**：本工具依赖 RDPWrap 启用多会话，会修改微软 `termsrv.dll` 行为，
> **可能违反 Microsoft EULA，请自行评估合规性，使用风险自负**。软件按 GPLv3 提供，无任何担保。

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
  LICENSE / NOTICES.md   许可（GPLv3 全文）与第三方声明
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

## 🔧 2.0.0 修复与改进

**稳定性**
- 原生宿主断开时先 `freerdp_abort_connect` 打断连接，并确认 RDP 线程真的退出后才释放
  资源（原来等 10 秒超时仍照常释放 → 随机 `0xc0000005` 崩溃）
- 上下文/线程创建失败时清理整条资源链；关闭泄漏的内核事件；修掉悬空指针
- 列表刷新不再从工作线程直接调用 Tk，改用主线程队列（旧实现会让左侧列表永久冻住，
  表现为"添加子系统后不显示"）；周期性刷新加自愈与 `finally` 重调度
- 读取配置失败时保留现有列表，避免"空配置覆盖 + 下次保存清空全部子系统"

**输入与脚本**
- 脚本/连点的点击改为绝对定位（一次到位）+ 相对闭环 + `SetCursorPos` 三级兜底，
  并对每次发送做返回值校验；面板实时显示「已点 N/M · 通道」，不再静默失败
- 修掉 `WM_KEYDOWN` 与 `WM_CHAR` 双通道导致的字符重复输入；滚轮坐标改为客户区换算
- 抖动默认值 30px → 0（旧默认会让点击落在目标之外）
- 客户端连接后自动拉起会话内代理（native 后端此前从未启动代理，脚本直接报
  「启动失败 None」）

**防止把服务端推进 wedge**
- 移除 FreeRDP 后端 `+dynamic-resolution`（窗口移动就会触发服务端表面重建）
- 不再强杀 RDP 客户端（无断开 PDU，正是 wedge 成因）
- 登录超时只同步注销本账号的过渡态会话，不再波及其它账号
- 加载任务只在账号在线期间存在：启动时清理离线的 `RdpDeck_Agent_*` / `RdpDeck_App_*`，
  注销/关闭时删除；建任务前检查用户配置是否已被残留占用

**其它**
- 补上缺失的「以管理员重启」按钮；新增 `scripts/run-admin.ps1` 提权启动脚本
- `scripts/fix-profile-lock.ps1`：修复被残留挂载的用户配置（卸载 hive + 复位 State）
- FFmpeg 许可由错误的 LGPL 更正为 **GPLv3**，随包附许可证全文、对应源码与书面要约

## 📄 许可

- 源码：**GNU GPLv3**（`LICENSE`）
- 第三方运行时（FreeRDP/FFmpeg/OpenSSL 等）遵循各自许可，见 `NOTICES.md`
- **FFmpeg 为 GPLv3 构建**（gyan.dev `9.1-full_build`）：随包附 `LICENSE`
  （GPLv3 全文）；`COMPLIANCE.md` 给出对应源码
  （commit `74e4393595cf2b5857f0da925c4e0dd74ea306e5`，官方 tarball
  https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz）与 GPLv3 §6b 书面要约
- 不含微软二进制（termsrv.dll / 更新包）

## 💬 反馈 / 贡献

- Bug / 建议：[Issues](https://github.com/klilgl/rdpdeck/issues)（请附 Windows build、
  GPU+驱动版本、复现步骤，**抹掉密码/SID/用户名**）
- 贡献：见仓库 `CONTRIBUTING.md`

源码：https://github.com/klilgl/rdpdeck
