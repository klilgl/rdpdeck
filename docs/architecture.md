# 架构概览

RdpDeck 在 Windows 客户端版上，借助 RDPWrap 的多会话能力，把多个独立账号/会话的远程桌面
嵌入到一个主界面，并做输入隔离与会话生命周期管理。

## 模块

| 模块 | 职责 |
|---|---|
| `entry.py` / `rdpdeck/__main__.py` | 入口 |
| `rdpdeck/qtgui.py` | 主界面（PySide6 / Qt 6）：子系统列表、嵌入画面、登录/退出/设置、热键、主题（`a` 浅色 / `c` 深色） |
| `rdpdeck/gui.py` | 旧主界面（Tkinter）：保留为回退，`python entry.py --tk` 或 `RDPDECK_UI=tk` |
| `rdpdeck/core.py` | 配置模型与持久化（`config.json`）；子系统定义；密码 DPAPI 加解密 |
| `rdpdeck/accounts.py` | 本地账号管理、凭据注册（cmdkey TERMSRV） |
| `rdpdeck/launcher.py` | 连接编排：回环别名分配（`127.0.0.(2+n)`）、会话查询、客户端进程管理 |
| `rdpdeck/backend.py` / `backend_native.py` | 连接后端抽象 / 原生 FreeRDP 后端 |
| `rdpdeck/host.py` | 原生宿主（`rdpdeck_host.dll`）的 Python 侧封装 |
| `native/src/host.cpp` | 原生 RDP 宿主：FreeRDP 客户端，嵌入子窗口，GFX/输入通道 |
| `rdpdeck/win32.py` | Win32 封装：会话枚举/注销、窗口、输入、版本、ctypes 签名 |
| `rdpdeck/recovery.py` | 连接守卫（preflight）、注销门禁（logoff_until_ready）、自愈 |
| `rdpdeck/watchdog.py` / `supervisor.py` | 连接后看门狗 / 进程守护 |
| `rdpdeck/agent.py` | 会话内代理：按键/前台/播放脚本（与管理器经回环 IPC） |
| `rdpdeck/api.py` | 本地 HTTP 脚本 API：活动子系统编号映射、脚本校验、状态/停止；外部程序入口 |
| `rdpdeck/env.py` / `cli.py` | 环境探测 / 命令行 |

## 连接流程

```
qtgui 点击登录
  → recovery.preflight 守卫（幽灵/配置占用/致命事件 → 拦截）
  → launcher 分配回环别名 + 注册凭据
  → backend_native 启动原生宿主（FreeRDP 连 127.0.0.x）
  → host.cpp 建 GFX/输入通道，嵌入子窗口
  → watchdog 三重断言确认会话建成
  → Interception 输入隔离（F9 接管/释放）
```

## 会话生命周期

- **保留会话**：断开只断画面，会话保留，下次接回（避免新建会话的 winlogon 崩溃）。
- **注销门禁**：`logoff_until_ready` 注销后轮询安全信号（会话消失 + State=0 + 无幽灵 +
  无致命事件，持续稳定）才放行下次登录。
- 生命周期**串行锁**（`_lifecycle_busy`）防止并发新建/拆除。

详见 `docs/wedge-analysis.md` 了解为何这些约束至关重要。

## 外部脚本接口

`qtgui.run()` / `gui.run()` 在窗口启动后启动 `rdpdeck/api.py` 的本地 HTTP 服务（仅
`127.0.0.1` + 随机 token），退出时停止；操作对象是当前有活动 Windows 会话的子系统，
编号按主界面左侧列表顺序从 1 开始。协议见 `docs/script-api.md`，验证程序见
`scripts/verify_script_api.py`。

## 配置与数据

- 配置目录：`%ProgramData%\RdpDeck`（或 beta 变体）。
- `config.json`：子系统列表、后端选择、会话策略；密码以 DPAPI 加密（**绑机器/用户**）。
- `api.json`：主界面运行时写入的本地脚本接口端口与随机 token（退出时删除）。
- 运行时 DLL 在 `native/runtime/`（不提交，见 `scripts/fetch-deps.ps1`）。

## 构建

- Python 侧：PyInstaller（`RdpDeck.spec`）。
- 原生宿主：CMake + MSVC + FreeRDP 开发库（`native/CMakeLists.txt`）。
