"""连接后看门狗：判断"协议连上了，但会话到底建成了没有"。

背景（见 docs/FAILURE-FLOW.md 第十节）：
    FreeRDP 的 CONNECTED 只表示协议握手完成，**不代表服务端会话建成了**。
    服务端把会话卡在"查询中"时，客户端只会看到一块白屏，然后一直等到超时；
    而这段等待正是坏会话槽形成的窗口。

本模块只做"决策"，不碰 IO，方便用真实场景做确定性测试。
"""
from __future__ import annotations

from dataclasses import dataclass

# 判定结果
PENDING = "pending"                 # 还不确定，继续观察
OK = "ok"                           # 会话真的建成了
FAIL_QUERY = "query_stuck"          # 一直卡在"查询中"
FAIL_NO_FRAME = "no_frame"          # 连上了但一直没有画面
FAIL_SERVER_ERROR = "server_error"  # 服务端出现了会话初始化失败

# 默认阈值（秒）
QUERY_GRACE = 3.0       # 允许"查询中"持续多久
TOTAL_TIMEOUT = 6.0     # 总观察时长
FRESH_FAILURE = 10.0    # 事件 36 距今小于这个值算"本次连接期间的新故障"


@dataclass
class Observation:
    """一次现场观察。全部来自现有能力，不需要管理员权限。"""

    elapsed: float = 0.0            # 自 CONNECTED 起经过的秒数
    session_present: bool = False   # WTS 列表里有该账号
    session_active: bool = False    # 状态 = 活动
    session_query: bool = False     # 状态 = 查询中/初始化
    frames: int = 0                 # 累计帧数
    colors: int = 0                 # 帧缓冲里的不同颜色数
    init_failure_age: float | None = None   # 最近一次 LSM 事件 36 距今秒数


def decide(
    obs: Observation,
    *,
    query_grace: float = QUERY_GRACE,
    total_timeout: float = TOTAL_TIMEOUT,
    fresh_failure: float = FRESH_FAILURE,
) -> str:
    """根据现场观察给出判定。

    优先级：服务端故障 > 成功 > 查询卡死 > 无画面超时 > 继续等。
    """
    # 1) 服务端在本次连接期间出现了会话初始化失败 —— 立即放弃
    if obs.init_failure_age is not None and obs.init_failure_age <= fresh_failure:
        return FAIL_SERVER_ERROR

    # 2) 会话真的建成了：WTS 显示活动，或者画面已经出来
    if obs.session_active:
        return OK
    if obs.colors > 1 and obs.frames > 0:
        return OK

    # 3) 只在"查询中"并超过宽限 —— 判定失败（不要等满超时）
    if obs.session_query and obs.elapsed >= query_grace:
        return FAIL_QUERY

    # 4) 观察窗口用完还没有画面
    if obs.elapsed >= total_timeout:
        return FAIL_NO_FRAME

    return PENDING


def describe(result: str) -> str:
    return {
        PENDING: "继续观察",
        OK: "会话已就绪",
        FAIL_QUERY: "卡在查询中",
        FAIL_NO_FRAME: "没有画面",
        FAIL_SERVER_ERROR: "服务端会话初始化失败",
    }.get(result, result)