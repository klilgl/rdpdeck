# RDP 重连退化（wedge）分析

> 本文记录一类严重的服务端故障及其根因、证据与缓解。供贡献者理解会话/图形路径的
> 约束。**所有机器特定信息（SID/用户名/路径）已泛化。**

## 现象

在多会话（RDPWrap）环境下，反复"断开 → 重连保留会话"会逐步退化：

1. 每次重连耗时递增，"黑屏 → 桌面"时间越来越长；
2. 若干轮后，会话连上但**只有黑屏、无画面帧**；
3. 此后**任何账号**都无法登录，新连接挂起超时；
4. **只能重启系统**恢复。

## 事件签名

- `TerminalServices-LocalSessionManager` **事件 36**：
  `CsrConnected → EvCsrInitialized` 失败，`ErrorCode 0x80070102`（`ERROR_TIMEOUT`）。
  即 CSRSS 未能完成会话图形子系统初始化。
- `RemoteConnectionManager` **事件 263**（WDDM enabled）在失败轮**缺失**，健康轮都在。
- 会话管理器残留"查询中"幽灵会话，阻塞所有新登录。

事件 36 有两种变体：
- **温和**：`Disconnected* → EvConnected`（重连失败），可能自愈；
- **致命**：`CsrConnected → EvCsrInitialized`（会话创建失败），主机上不自愈，需重启。

## 根因（证据链）

| 实验 | 结论 |
|---|---|
| 用系统自带 mstsc 复现 | **客户端无关**，问题在服务端 |
| 无真实 GPU 的 VM（termsrv 与主机逐字节一致）跑相同虐待节奏 | **完全干净** → **GPU 路径必要** |
| `nvidia-smi memory.used` 跨重连采样 | **单调爬升不回落**（GPU 侧资源泄漏） |
| 注销会话 / 重启 dwm.exe | 只释放用户态部分；深层残留不随 DWM/会话消失，需重启 |

**根因指向 NVIDIA 驱动的 DWM 合成表面显存泄漏**：每次合成表面被驱逐/重建（RDP 重连、
Alt+Tab、显存压力），就有一块显存不释放，单调累积。与 NVIDIA vGPU **bug 3583766**
（"多次 RDP 重连耗尽 frame buffer"）及社区多个 dwm.exe 泄漏报告同源。

**重要 nuance**：12GB 显卡在仅占用 ~1.7GB 时即 wedge，**不是总显存耗尽**，而是某个更小的
专用资源池/句柄先到顶，或图形重初始化在残留状态上同步死锁（CSRSS WAIT_TIMEOUT）。
`memory.used` 爬升是泄漏的证据，但确切先耗尽的资源未完全锁定。

**补充（2026-12-17）**：每次注销/重登都会创建新会话和新 DWM；泄漏/wedge 仍跨会话累积、
只有重启系统才恢复，说明泄漏主体不在 DWM 进程的用户态分配里，而在驱动/内核
（WDDM/GPU 会话/小资源池）。因此重启 DWM（以及"伪造进程/诱导释放"）**不能**作为 wedge 的
缓解手段：DWM 重启最多释放用户态那一小部分，还伴随闪屏与一次图形重初始化。

## 缓解（按推荐）

1. **避免 churn**：保持连接活着（"收起"窗口而非断开），不重连就不泄漏——最治本，且保 GPU。
2. **门禁注销流程**：注销 → 等服务端完全释放（会话消失 + State=0 + 无幽灵 + 无致命事件，
   持续稳定）→ 才放行下次登录。见 `rdpdeck/recovery.py: logoff_until_ready`。
3. **降泄漏速率**：禁 NVENC 硬件编码、降分辨率/色深。
4. **不要依赖 DWM 重启/伪造进程**：每次注销/重登本来就会换新 DWM，问题仍跨会话累积；
   DWM 重启只释放用户态部分（且闪屏、触发一次重初始化），不能解决 wedge；
   "诱导显存释放"类进程同样触达不到驱动/内核残留。
5. **重启预算/看门狗**：按注销/重连次数或 `nvidia-smi memory.used` 趋势，在达到历史
   wedge 水位/事件 36 前停止新会话并重启（NVIDIA 官方 workaround，清深层残留）。

**软件渲染**（Microsoft Basic Render Driver）可彻底避开 GPU 路径，但**牺牲 GPU 加速**，
不适合需要在子系统里跑 GPU 应用的场景。

## 对代码的约束

- **会话生命周期必须串行**：并发新建/拆除会话是 wedge 的主要触发之一。
- **注销后不要立刻新建会话**：等服务端释放（State 回 0），否则 winlogon 崩溃 → 坏会话槽。
- **连接前守卫**（`recovery.preflight`）：幽灵会话 / 配置单元占用 / 致命事件 36 时拦截。
- **加载任务只在账号在线时存在**：代理/自启用计划任务实现，若在账号离线时被触发，
  Task Scheduler 会为该身份做一次批处理登录 → 挂载用户 hive → `ProfileList\State`
  变非 0 → 之后再登录必然卡死。代码侧对策（`launcher.cleanup_offline_tasks`）：
  启动时删除所有"账号不在线"的 `RdpDeck_Agent_*` / `RdpDeck_App_*` 任务，
  注销/关闭时也随即删除；建任务前先检查配置是否已处于锁死态，是则拒绝创建。
  复原被挂载的配置：`scripts/fix-profile-lock.ps1`（管理员，必要时重启）。
- **不要用重启 TermService 来恢复**：修不好损坏的会话槽（在 SMSS），反而打断所有会话。
- 守卫的时间窗判恢复有局限：致命事件出窗 ≠ 服务端已恢复，需结合实测。

## 参考

- NVIDIA vGPU bug 3583766（多次 RDP 重连耗尽 frame buffer）
- NVIDIA 开发者论坛 Drivers 板块多个 dwm.exe 显存/内核池泄漏报告
- Microsoft Q&A：Event 36 `CsrConnected→EvCsrInitialized` 0x80070102 案例
