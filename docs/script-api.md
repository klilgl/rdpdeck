# RdpDeck 脚本接口规范（v1）

RdpDeck 主界面运行时，会在 **127.0.0.1** 上启动一个本地 HTTP JSON 接口，供外部程序调用
"脚本"（播放按键/点击/延时步骤）功能，操作当前已经登录并处于**活动**状态的子系统。

- 接口只操作活动会话，**不会**登录、注销或新建子系统会话，也不会绕过主界面的连接守卫。
- 主界面关闭后接口随之关闭；接口描述文件也会被删除。
- 默认只监听回环地址，并要求随机 token；不要把端口或 token 暴露到本机以外。

## 1. 发现接口：`api.json`

主界面启动接口后，会把实际端口和 token 写到：

```
%ProgramData%\RdpDeck\api.json
```

（如果主界面无法写 `ProgramData`，会退到 `%LOCALAPPDATA%\RdpDeck\api.json`；设置
`RDPDECK_HOME` 时写到该目录。测试/验证程序可以设置 `RDPDECK_API_MANIFEST` 直接指定文件。）

内容示例：

```json
{
  "api_version": 1,
  "host": "127.0.0.1",
  "port": 52341,
  "token": "b0f1c2d3e4f5a6b7c8d9e0f1a2b3c4d5",
  "pid": 12345,
  "started": 1765772400.123,
  "base_path": "/api/v1",
  "url": "http://127.0.0.1:52341/api/v1"
}
```

客户端每次请求必须带请求头：

```
X-RdpDeck-Token: <token>
```

也接受 `Authorization: Bearer <token>`。缺少或错误 token 返回 `401`。

正常情况下主界面退出时会删除 `api.json`。若主界面异常终止，文件可能残留；客户端连接
失败时请先确认主界面正在运行，必要时删除该文件后重启主界面。

### 启动参数（环境变量）

| 变量 | 作用 |
|---|---|
| `RDPDECK_API_PORT` | 固定监听端口（1–65535）。不设置/设为 0 时使用系统分配的随机端口。 |
| `RDPDECK_API_DISABLE` | 设为 `1`/`true`/`yes` 时不启动脚本接口。 |
| `RDPDECK_API_MANIFEST` | 仅验证程序使用：直接指定 `api.json` 路径。 |

## 2. 活动子系统编号规则（重要）

接口里的 `subsystem` 是 **1 起的活动子系统顺序编号**，不是 `config.json` 里的 `id`，
也不是子系统账号名：

1. 只包含当前 Windows 会话列表中存在**活动（Active）**会话、且账号属于 RdpDeck 配置的子系统；
2. 顺序与主界面左侧列表从上到下一致，即 `config.json` 中 `subsystems` 的顺序；
3. 编号从 1 开始。

例如当前配置顺序中活动子系统为 `002`、`003`、`005`（其他子系统未登录或已断开）：

| 接口编号 `subsystem` | 实际操作 |
|---|---|
| 1 | 002 |
| 2 | 003 |
| 3 | 005 |

活动集合每时每刻可能变化（登录/注销/断开）。**编号在每次请求时按当时的活动列表重新计算**，
所以调用前建议先 `GET /api/v1/subsystems` 确认映射。响应里的 `id` 仅作信息展示，不能拿来当
`subsystem` 用。

## 3. 基础约定

- 协议：HTTP/1.1，所有路径以 `/api/v1` 开头。
- 请求/响应：UTF-8 JSON。POST 请求需要 `Content-Length` 和 JSON 对象请求体。
- 最大请求体：1 MiB。
- 正常响应 HTTP `200`，响应 JSON 顶层 `ok: true`。
- 错误响应顶层 `ok: false`，并带 `code`（机器可读）和 `error`（中文说明）。
- 服务端单次请求读超时 15 秒；`scripts/run` 在自动拉起会话内代理时可能耗时更长，
  客户端超时建议不少于 30 秒。

错误响应示例：

```json
{
  "ok": false,
  "code": "subsystem_not_found",
  "error": "活动子系统编号 3 不存在（当前共 2 个）",
  "field": "subsystem",
  "active_count": 2
}
```

## 4. 接口

### 4.1 `GET /api/v1/subsystems`

列出当前活动子系统及接口编号。

响应：

```json
{
  "ok": true,
  "api_version": 1,
  "active_count": 3,
  "subsystems": [
    {"index": 1, "id": 7, "name": "002", "user": "002", "session_id": 2, "state": "活动"},
    {"index": 2, "id": 9, "name": "003", "user": "003", "session_id": 3, "state": "活动"},
    {"index": 3, "id": 12, "name": "005", "user": "005", "session_id": 5, "state": "活动"}
  ]
}
```

`subsystems` 为空数组表示当前没有活动子系统；此时不能运行脚本。

### 4.2 `POST /api/v1/scripts/run`

在指定活动子系统上启动脚本播放。脚本会替换该子系统上正在运行的旧脚本（与 GUI 行为一致）。

请求体：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `subsystem` | integer | 是 | 活动子系统编号（1 起） |
| `steps` | array | 是 | 1–10000 个步骤，见第 5 节 |
| `jitter` | integer | 否 | 点击随机偏移半径（px），默认 `0` |
| `delay_min` | integer | 否 | 每步随机延时的最小值（ms），默认 `0` |
| `delay_max` | integer | 否 | 每步随机延时的最大值（ms）；默认等于 `delay_min`；不能小于 `delay_min` |
| `once` | boolean | 否 | `true` 跑完一轮即结束；`false` 循环直到停止。默认 `false` |

顶层或步骤里的未知字段会被拒绝，便于发现拼写错误。

请求示例（按一下 F 键，然后延时 200ms；一次性）：

```json
{
  "subsystem": 1,
  "once": true,
  "steps": [
    {"t": "key", "vk": 70, "down": true},
    {"t": "key", "vk": 70, "down": false},
    {"t": "delay", "ms": 200}
  ]
}
```

响应：

```json
{
  "ok": true,
  "index": 1,
  "id": 7,
  "name": "002",
  "user": "002",
  "session_id": 2,
  "state": "活动",
  "steps": 3,
  "once": true,
  "mouse": true,
  "keyboard": true
}
```

- `id` 是配置里的子系统 id，仅作信息返回；调用方仍应使用编号 `subsystem`。
- `mouse`/`keyboard` 表示代理实际使用的输入通道：`true` 对应 Interception，`false` 对应
  SendInput。
- 如果目标子系统的会话内代理没有运行，接口会尝试通过现有 `launcher.ensure_agent` 拉起；
  拉不起来或代理无响应时返回 `503 agent_unavailable`。

### 4.3 `GET /api/v1/scripts/status?subsystem=<编号>`

读取指定子系统当前脚本播放状态。

响应（代理在运行时）：

```json
{
  "ok": true,
  "index": 1,
  "id": 7,
  "name": "002",
  "user": "002",
  "session_id": 2,
  "state": "活动",
  "agent": true,
  "running": true,
  "clicks": 10,
  "clicked": 10,
  "sendinput_ok": 0,
  "failed": 0,
  "error": "",
  "channel": "interception",
  "mouse": true,
  "keyboard": true
}
```

- `running`: 播放线程是否仍在运行（`once: true` 跑完后为 `false`）。
- `clicks`: 已尝试的点击次数；`clicked`/`sendinput_ok`/`failed`: 各通道成功/失败计数。
- `channel`: 上次播放实际选择的鼠标通道（`interception` 或 `sendinput`）。
- 如果代理进程不在，返回 `200`，其中 `agent: false, running: false`。
- 如果代理在但调用失败，返回 `503 agent_unavailable`。

### 4.4 `POST /api/v1/scripts/stop`

停止指定子系统的脚本播放（幂等）。

请求体：

```json
{"subsystem": 1}
```

响应：

```json
{
  "ok": true,
  "index": 1,
  "id": 7,
  "name": "002",
  "user": "002",
  "session_id": 2,
  "state": "活动",
  "agent": true,
  "stopped": true
}
```

代理不在时返回 `200`，`agent: false, stopped: false, note: "agent not running"`。

## 5. 步骤格式

每个步骤是一个 JSON 对象，必须包含字符串字段 `t`，取值 `click` / `key` / `delay`。
所有数字必须是非负整数（`key.vk` 除外，见下）；`bool` 不能充整数。

### 5.1 点击 `click`

```json
{"t": "click", "x": 640, "y": 360, "button": "left", "wait": 100}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `x`, `y` | 是 | 子系统桌面坐标（左上角为 `(0,0)`，像素），0–1000000 |
| `button` | 否 | `left` / `right` / `middle`，默认 `left` |
| `wait` | 否 | 点击后等待的毫秒数，默认 `0` |

`jitter > 0` 时点击坐标会在 `jitter` 半径内随机偏移。

### 5.2 按键 `key`

```json
{"t": "key", "vk": 70, "down": true, "wait": 50}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `vk` | 是 | Windows 虚拟键码，1–254（例如 `F` = 70、`Enter` = 13） |
| `down` | 是 | `true` 按下，`false` 抬起；轻点一个键请用两步：先 down 再 up |
| `wait` | 否 | 按键后等待的毫秒数，默认 `0` |

### 5.3 延时 `delay`

```json
{"t": "delay", "ms": 500}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `ms` | 是 | 等待毫秒数，0–86400000（24 小时） |

延时步骤只等待 `ms`，不会再叠加 `wait`、`delay_min`、`delay_max`。点击/按键步骤的实际等待为：
`wait + random(delay_min, delay_max)` 毫秒。

## 6. 错误码

| HTTP | `code` | 含义 |
|---|---|---|
| 400 | `invalid_request` | 参数缺失/类型错误/未知字段/空步骤等 |
| 400 | `bad_json` | 请求体不是合法的 UTF-8 JSON |
| 400 | `bad_request` | 请求格式错误（例如 `Content-Length` 无效） |
| 401 | `unauthorized` | token 缺失或错误 |
| 404 | `not_found` | 未知路径 |
| 404 | `no_active_subsystems` | 当前没有活动子系统 |
| 404 | `subsystem_not_found` | 编号超出当前活动子系统数量 |
| 405 | `method_not_allowed` | 路径存在但 HTTP 方法不对 |
| 411 | `length_required` | POST 缺少 `Content-Length` |
| 413 | `payload_too_large` | 请求体超过 1 MiB |
| 500 | `config_unavailable` | 读取 RdpDeck 配置失败 |
| 500 | `internal_error` | 服务端未预期错误 |
| 502 | `agent_error` | 会话内代理返回错误 |
| 503 | `agent_unavailable` | 代理未运行、无法启动或没有响应 |
| 503 | `session_query_failed` | 查询 Windows 活动会话失败 |

## 7. 调用示例

### PowerShell

```powershell
$manifest = Get-Content "$env:ProgramData\RdpDeck\api.json" -Raw | ConvertFrom-Json
$headers = @{ "X-RdpDeck-Token" = $manifest.token }

# 查看活动子系统及编号
Invoke-RestMethod -Method Get -Uri "$($manifest.url)/subsystems" -Headers $headers |
    ConvertTo-Json -Depth 5

# 在 1 号活动子系统上跑一个一次性延时脚本
$body = @{
    subsystem = 1
    once      = $true
    steps     = @(@{ t = "delay"; ms = 300 })
} | ConvertTo-Json -Depth 5
Invoke-RestMethod -Method Post -Uri "$($manifest.url)/scripts/run" `
    -Headers $headers -ContentType "application/json; charset=utf-8" -Body $body
```

### curl（Git Bash / WSL 访问 Windows 回环）

```bash
MANIFEST=/c/ProgramData/RdpDeck/api.json
TOKEN=$(python -c "import json;print(json.load(open(r'C:\\ProgramData\\RdpDeck\\api.json'))['token'])")
curl -s -H "X-RdpDeck-Token: $TOKEN" http://127.0.0.1:<port>/api/v1/subsystems
```

### 验证程序

仓库自带：

```powershell
# 列出活动子系统
python scripts/verify_script_api.py --list

# 默认跑安全的 300ms 延时空脚本，并验证 status / stop
python scripts/verify_script_api.py

# 在 2 号活动子系统上执行一次真实点击（坐标是子系统桌面坐标）
python scripts/verify_script_api.py --subsystem 2 --click 640 360
```

验证程序只使用 Python 标准库，默认自动查找 `api.json`；也可以 `--manifest <路径>` 指定。

不想启动真实界面时，可以运行离线逻辑测试（mock 活动会话与代理）：

```powershell
python docs/verify_script_api_logic.py
```

## 8. 安全与限制

- 接口只绑定 `127.0.0.1`，没有 TLS；token 是随机生成的，主界面每次启动都会更换。
- `api.json` 含访问 token，默认继承 `ProgramData\RdpDeck` 的目录权限。若本机存在不可信
  用户，请收紧该目录权限，或设置 `RDPDECK_API_DISABLE=1` 关闭接口。
- API 以主界面的权限运行，脚本可在子系统内注入输入；只应运行可信脚本。
- 接口不负责建立/拆除 RDP 会话；必须先通过主界面登录，且目标子系统仍处于活动状态。
- 同一主界面实例只有一个接口端口；重复启动第二个实例会因端口/清单竞争而有一个接口不可用。
  正常情况下请不要同时运行两个 RdpDeck 主界面。
- 版本 1 的路径为 `/api/v1`；后续不兼容修改会升级路径版本。
