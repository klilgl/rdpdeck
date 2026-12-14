"""服务端会话卡住时的自愈处理。

背景：RDPWrap 补丁在多会话场景下，会话被反复"连接→断开"后，
`termsrv` 可能把后续连接卡在激活阶段（ERRCONNECT_ACTIVATION_TIMEOUT）。
此时会话管理器里通常残留一个"断开"或"查询中"的会话。

这里提供的动作都需要管理员权限（RdpDeck 本来就以管理员运行）：
  1. 注销该账号残留的会话（WTSLogoffSession）
  2. 仍不行则重启 TermService（会断开所有 RDP 会话，本地控制台不受影响）
"""
from __future__ import annotations

import subprocess
import time

from . import win32

NO_WINDOW = 0x08000000
ACTIVATION_TIMEOUT_CODE = "0x0002001C"


def is_activation_timeout(message: str) -> bool:
    text = (message or "").lower()
    return ACTIVATION_TIMEOUT_CODE in message or "activation" in text


def is_admin() -> bool:
    try:
        return win32.is_admin()
    except Exception:  # noqa: BLE001
        return False


def sessions_for_user(user: str) -> list[dict]:
    if not user:
        return []
    target = user.strip().lower()
    result = []
    for item in win32.list_sessions():
        name = (item.get("user") or "").strip().lower()
        if name and (name == target or name.endswith("\\" + target)):
            result.append(item)
    return result


PROFILE_LIST = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList"


def profile_state(user: str) -> int | None:
    r"""返回该用户的配置文件 State（0 = 正常）。

    实测：注销后配置单元（C:\Users\<user>\NTUSER.DAT）不会立刻卸载，
    此时 State 变成 256 且 Win32_UserProfile.Loaded = True。
    在这个状态下再次登录，Windows 加载配置会失败 → winlogon 终止
    （事件 4005）→ 会话卡在"查询中" → 客户端 ERRCONNECT_ACTIVATION_TIMEOUT。
    所以注销后必须等 State 回到 0 才算真正结束。
    """
    try:
        import winreg
    except ImportError:
        return None
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, PROFILE_LIST)
    except OSError:
        return None
    try:
        target = f"\\{user}"
        index = 0
        while True:
            try:
                sid = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(root, sid) as key:
                    path, _ = winreg.QueryValueEx(key, "ProfileImagePath")
                    if not str(path).endswith(target):
                        continue
                    try:
                        state, _ = winreg.QueryValueEx(key, "State")
                    except OSError:
                        state = 0
                    return int(state)
            except OSError:
                continue
    finally:
        root.Close()
    return None


def profile_sid(user: str) -> str | None:
    """查该用户对应的 SID。"""
    try:
        import winreg
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, PROFILE_LIST)
    except (ImportError, OSError):
        return None
    try:
        target = f"\\{user}"
        index = 0
        while True:
            try:
                sid = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(root, sid) as key:
                    path, _ = winreg.QueryValueEx(key, "ProfileImagePath")
                    if str(path).endswith(target):
                        return sid
            except OSError:
                continue
    finally:
        root.Close()
    return None


def hive_mounted(sid: str | None) -> bool:
    """该 SID 的配置单元当前是否挂在 HKU 下。

    这是比 ProfileList\\State 更硬的信号：实测 State 可以被改成 0，
    但配置单元仍挂在 HKU 里（内核持有），此时登录依旧会失败。
    """
    if not sid:
        return False
    try:
        import winreg
        root = winreg.OpenKey(winreg.HKEY_USERS, "")
    except (ImportError, OSError):
        return False
    try:
        target = sid.lower()
        index = 0
        while True:
            try:
                name = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            # 直接 OpenKey 该 SID 会被 ACL 拒绝（拒绝访问），
            # 但枚举 HKU 能看到它 —— 这才是可靠判断。
            if name.lower() == target:
                return True
    finally:
        root.Close()
    return False


def profile_orphaned(user: str) -> bool:
    """配置单元挂着、该账号无会话、且 State≠0（慢性损坏）—— 这才是问题状态。

    正常情况：会话存在（活动/断开）时配置单元本来就在 HKU 里。
    健康注销短暂态：State=0 但 hive 仍挂载（ProfSvc 缓存），同用户重登会复用
    hive，实测可正常登录 —— 不应拦截（2026-12-11 实证：002 State=0 挂载态全新登录成功）。
    慢性损坏：State≠0（如 256）+ hive 挂载 + 无会话 —— 上次登录失败泄漏了 hive，
    再登录会失败，必须拦。post-wedge 的 kernel 锁死态由致命事件 36 检查兜底。
    """
    if not hive_mounted(profile_sid(user)):
        return False
    if sessions_for_user(user):
        return False
    state = profile_state(user)
    return state is not None and state != 0


def profile_busy(user: str) -> bool:
    """配置文件是否仍处于未卸载状态。

    两个信号任一成立即视为"占用"：
      · ProfileList\\State ≠ 0（Windows 认为配置未正常卸载）
      · HKU 下仍挂着该 SID（配置单元实际还在内存里）
    """
    state = profile_state(user)
    if state and state != 0:
        return True
    return hive_mounted(profile_sid(user))


def wait_profile_released(user: str, timeout: float = 20.0) -> bool:
    """等配置文件真正卸载。返回是否已释放。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not profile_busy(user):
            return True
        time.sleep(0.5)
    return not profile_busy(user)

def logoff_user(user: str) -> int:
    """注销该账号所有会话，返回成功的个数。

    用同步注销（wait=True）并等会话真正从列表消失——异步注销会让下一次登录的
    winlogon 崩溃，进而把服务端拖进"只能重启"的状态。
    """
    done = 0
    for item in sessions_for_user(user):
        if item["id"] <= 0:
            continue
        try:
            if win32.logoff_session(item["id"], wait=True):
                done += 1
        except Exception:  # noqa: BLE001
            pass
    if done:
        # 1) 等会话从列表消失（最多 6 秒）
        for _ in range(24):
            if not sessions_for_user(user):
                break
            time.sleep(0.25)
        # 2) 等配置文件真正卸载（最多 20 秒）
        #    不等待的话，注销后立刻重连会撞上"配置仍被占用"，
        #    表现为 winlogon 终止 + 会话卡在"查询中"。
        # 若超时仍未卸载，说明有进程占着配置；调用方会在下次连接前再检查
        wait_profile_released(user, timeout=20.0)
    return done


def logoff_until_ready(user: str, timeout: float = 60.0, log=None,
                       poll: float = 1.0) -> dict:
    """完整注销流程：注销 → 等服务端完全释放 → 环境安全可下次登录。

    把"注销—服务端完全释放—安全可用"作为一个整体流程，只有 ready=True
    才允许下一次登录。安全信号（须持续稳定，连续 2 次探测都满足）：
      · 该账号会话已从列表消失（注销完成）
      · ProfileList State=0（配置真正卸载，docstring 见 profile_state）
      · 无"查询中"幽灵会话（坏槽已清）
      · 窗口内无致命事件 36（未跨进 CSRSS 崩溃）
    hive 是否仍挂载仅作信息上报：State=0 时挂载是可复用的健康短暂态，不阻断。
    返回 {ready, elapsed, state, hive_mounted, ghosts, fatal_age, ...}。
    """
    def _log(m):
        if log:
            log(m)

    t0 = time.time()
    _log(f"注销 {user}：结束会话…")
    n = logoff_user(user)
    _log(f"注销 {user}：已注销 {n} 个会话，等待服务端完全释放…")
    sid = profile_sid(user)
    clean_streak = 0
    last: dict = {}
    deadline = t0 + timeout
    while time.time() < deadline:
        sess = sessions_for_user(user)
        state = profile_state(user)
        ghosts = ghost_sessions()
        fatal = fatal_init_failure_age(force=True)
        mounted = hive_mounted(sid)
        state_ok = state is None or state == 0
        fatal_ok = fatal is None or fatal >= 1800
        ready = (not sess) and state_ok and (not ghosts) and fatal_ok
        last = {
            "ready": ready, "session_gone": not sess, "state": state,
            "hive_mounted": mounted, "ghosts": len(ghosts), "fatal_age": fatal,
        }
        if ready:
            clean_streak += 1
            if clean_streak >= 2:
                last["elapsed"] = round(time.time() - t0, 1)
                _log(f"注销 {user}：服务端完全释放，环境安全，可下次登录"
                     f"（耗时 {last['elapsed']}s，hive 挂载={mounted}）")
                return last
        else:
            clean_streak = 0
        time.sleep(poll)
    last["ready"] = False
    last["timeout"] = True
    last["elapsed"] = round(time.time() - t0, 1)
    _log(f"注销 {user}：等待超时（{timeout:.0f}s），服务端未完全释放，暂不放行下次登录")
    return last


# 警告：不要试图用"重启 TermService"来恢复卡死的会话。
#
# 2026-12-10 复核结论（当时标题写成"会拆掉 RDPWrap"，是错的）：
#   RDPWrap 以 ServiceDll 形式挂进 TermService
#     HKLM\SYSTEM\CurrentControlSet\Services\TermService\Parameters\ServiceDll
#       = C:\Program Files\RDP Wrapper\rdpwrap.dll
#   重启服务后该 DLL 会重新加载并**重新打补丁**（读进程内存四处全部命中，
#   见 tools/verify_patches.ps1），所以注入不会永久丢失。
#
# 但依然不要重启它，原因有两个：
#   1. 会打断所有 RDP 会话（包括正在跑的游戏）；
#   2. 它**修不好**真正的问题——损坏的会话槽在 SMSS 里，重启服务碰不到。
#      实测：重启后连接依旧 20 秒超时、白屏、又生成"查询中"会话。
#
# 真正有效的恢复手段只有重启电脑；预防手段见 profile_* / preflight。
# 这里刻意不提供该函数，避免以后又写成"自动重启服务"。


def recover(user: str, log=None) -> bool:
    """尝试把卡住的会话清理掉。返回是否执行过任何恢复动作。"""
    steps = []
    if not is_admin():
        if log:
            log("需要管理员权限才能自动恢复")
        return False

    left = sessions_for_user(user)
    if left:
        if log:
            log(f"发现 {len(left)} 个残留会话，尝试注销")
        n = logoff_user(user)
        steps.append(f"logoff={n}")

    time.sleep(1.0)
    # 实测：重启 TermService 也救不回来，只有重启系统才有效。
    # 所以自愈只做到"清掉残留会话"，剩下的交给用户决定。
    stalled = [s for s in win32.list_sessions() if s["state"] in ("查询中", "初始化")]
    if stalled and log:
        log(f"仍有过渡态会话 {[s['id'] for s in stalled]}，这个状态无法在运行中清除")

    if log:
        log("恢复动作: " + (", ".join(steps) if steps else "无"))
    return bool(steps)


def prepare_connect(user: str, log=None, logoff: bool = True) -> int:
    """连接前清理：注销该账号残留的"断开"会话。

    logoff=False 时什么都不做——用于"保留会话"模式：
    下次连接会直接接回服务端那个"断开"的会话，不新建会话，
    从而避开 Winlogon 崩溃（实测注销后新建会话必崩）。

    ⚠ 注意：函数签名保留了 logoff 参数，默认 True 维持旧行为；
    GUI 在"保留会话"配置下会传 False。

    实测：当账号存在处于"断开"状态的会话时，直接连接会让服务端卡在激活阶段，
    之后所有连接都失败（只能重启系统）。所以连接前必须先清掉。
    返回注销掉的会话数。
    """
    if not logoff:
        if log:
            left = sessions_for_user(user)
            if left:
                log(f"保留会话模式：发现 {len(left)} 个已断开的会话，将直接接回")
        return 0
    if not is_admin():
        return 0
    left = sessions_for_user(user)
    if not left:
        return 0
    if log:
        log(f"连接前发现 {len(left)} 个残留会话，先注销")
    n = logoff_user(user)
    time.sleep(1.0)
    return n

# ---------------------------------------------------------------- 连接前守卫
#
# 为什么要守卫：
#   实测一次"注销后立刻重连"失败，会在会话管理器里留下一个损坏的会话槽，
#   之后【任何账号】的新登录都被塞进那个槽，CSRSS 初始化失败，
#   服务端主动 RPC 断开（ERRINFO_RPC_INITIATED_DISCONNECT），只能重启系统。
#   一旦撞上就不可逆，所以宁可在连接前拦住。

LSM_LOG = "Microsoft-Windows-TerminalServices-LocalSessionManager/Operational"
GHOST_STATES = ("查询中", "初始化", "正在查询", "Query", "Init")

_EVT_CACHE: dict = {"at": 0.0, "age": None, "fatal_age": None}


def boot_time():
    """本次开机的时刻（本地时间）。用 GetTickCount64 推算，避免再起一个进程。"""
    try:
        import ctypes
        from datetime import datetime, timedelta
        uptime_ms = ctypes.windll.kernel32.GetTickCount64()
        return datetime.now() - timedelta(milliseconds=uptime_ms)
    except Exception:  # noqa: BLE001
        from datetime import datetime
        return datetime.min


def ghost_sessions() -> list[dict]:
    """返回没有用户名、且卡在过渡态的会话（这类会话会阻塞所有新登录）。"""
    try:
        return [s for s in win32.list_sessions() if s["state"] in GHOST_STATES]
    except Exception:  # noqa: BLE001
        return []


def _newest_event_age(event_id: int, force: bool = False) -> float | None:
    """某类 LSM 事件中最新一条距今多少秒。事件 id 见 MS-RDPESC 文档：
       21 = 会话登录成功, 36 = 会话初始化失败。
    注意：wevtutil 文本输出的 Date 是【本地时间】但带 Z 后缀，别按 UTC 解析。
    """
    key = f"age{event_id}"
    now = time.time()
    cache = _EVT_CACHE.setdefault("by_id", {})
    hit = cache.get(event_id)
    if not force and hit and now - hit[0] < 30.0:
        return hit[1]
    query = f'/q:*[System[(EventID={event_id})]]'
    try:
        proc = subprocess.run(
            ["wevtutil.exe", "qe", LSM_LOG, query, "/c:1", "/rd:true", "/f:text"],
            capture_output=True, creationflags=NO_WINDOW, timeout=15)
        text = (proc.stdout or b"").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        cache[event_id] = (now, None)
        return None

    result = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("Date:"):
            continue
        from datetime import datetime
        raw = line.split(":", 1)[1].strip().rstrip("Z")
        try:
            stamp = datetime.fromisoformat(raw)
        except ValueError:
            break
        diff = (datetime.now() - stamp).total_seconds()
        if diff < 0 or stamp < boot_time():
            break
        result = diff
        break
    cache[event_id] = (now, result)
    return result


def _refresh_event36(force: bool = False) -> None:
    """取最近至多 10 条事件 36，解析（距今秒数, 是否致命变体）写入缓存。

    事件 36 有两种变体（见 docs/WEDGE-ANALYSIS.md）：
      · 温和：Disconnected* → EvConnected（重连失败），Sandbox 证明下次连接可自愈；
      · 致命：CsrConnected → EvCsrInitialized（会话创建失败），主机上从未自愈。
    取 10 条而不是 1 条：致命变体之后可能紧跟温和变体，只看最新一条会漏判。
    结果缓存 30 秒，避免每次点登录都调 wevtutil。
    """
    now = time.time()
    if not force and now - _EVT_CACHE["at"] < 30.0:
        return
    _EVT_CACHE["at"] = now
    _EVT_CACHE["age"] = None
    _EVT_CACHE["fatal_age"] = None
    try:
        proc = subprocess.run(
            ["wevtutil.exe", "qe", LSM_LOG,
             '/q:*[System[(EventID=36)]]', "/c:10", "/rd:true", "/f:text"],
            capture_output=True, creationflags=NO_WINDOW, timeout=15)
        text = (proc.stdout or b"").decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return

    from datetime import datetime
    boot = boot_time()
    # wevtutil 文本输出每个 Event[n] 一块；/rd:true 最新在前
    for block in text.split("Event["):
        stamp = None
        for line in block.splitlines():
            line = line.strip()
            if not line.startswith("Date:"):
                continue
            raw = line.split(":", 1)[1].strip()
            try:
                # 注意：wevtutil 文本输出里 Date 是【本地时间】却带 Z 后缀，
                # 之前按 UTC 解析得到负数被截成 0（见 a60dd64），这里统一按本地时间。
                stamp = datetime.fromisoformat(raw.rstrip("Z"))
            except ValueError:
                stamp = None
            break
        if stamp is None:
            continue
        age = (datetime.now() - stamp).total_seconds()
        if age < 0:
            # 时间戳在未来（时钟漂移/时区问题），当作不可信，跳过
            continue
        # 早于本次开机的记录属于"上一次运行"，重启后不应再拦人
        if stamp < boot:
            continue
        fatal = "CsrConnected" in block and "EvCsrInitialized" in block
        if _EVT_CACHE["age"] is None:
            _EVT_CACHE["age"] = age
        if fatal and _EVT_CACHE["fatal_age"] is None:
            _EVT_CACHE["fatal_age"] = age


def session_init_failure_age(force: bool = False) -> float | None:
    """最近一次"会话初始化失败"（LSM 事件 36）距今多少秒；没有则 None。"""
    _refresh_event36(force)
    return _EVT_CACHE["age"]


def fatal_init_failure_age(force: bool = False) -> float | None:
    """最近一次【致命变体】事件 36（CsrConnected→EvCsrInitialized）距今秒数；没有则 None。

    主机上该变体从未自愈（历史全部只能重启），窗口内出现一次即足以判定硬化。
    """
    _refresh_event36(force)
    return _EVT_CACHE["fatal_age"]


# ---------------------------------------------------------------- 失败连击计数
#
# Sandbox 实验结论：单次事件 36 多是轻度 wedge（下次连接自愈），
# 只有连续多次连接都完不成登录才是硬化级。用连击计数区分两者，
# 避免把可自愈的轻度情况一刀切判成"必须重启"。
HARDENED_STREAK = 3
_fail_streak = 0


def note_connect_result(success: bool) -> None:
    """GUI 在每次连接有了最终结果时调用：成功清零，失败累加。"""
    global _fail_streak
    if success:
        _fail_streak = 0
    else:
        _fail_streak += 1


def fail_streak() -> int:
    return _fail_streak


def reset_fail_streak() -> None:
    global _fail_streak
    _fail_streak = 0


def preflight(user: str, failure_window: float = 1800.0) -> tuple[bool, str, bool]:
    """连接前自检。

    返回 (能否连接, 原因, 是否需要重启)。

    判定原则（来自 Sandbox 实验，见 docs/WEDGE-ANALYSIS.md）：
      · 单次事件 36 多是"轻度 wedge"，下次连接即自愈，不该一刀切拦死；
      · 只有"连续多次连接都完不成登录"才是硬化级，才建议重启；
      · 幽灵会话 / 孤儿配置是具体阻塞，单独处理。
    """
    try:
        import win32serviceutil  # noqa: F401
    except Exception:  # noqa: BLE001
        pass

    # 1) TermService 是否在跑
    try:
        proc = subprocess.run(
            ["sc.exe", "query", "TermService"],
            capture_output=True, creationflags=NO_WINDOW, timeout=10)
        out = (proc.stdout or b"").decode("gbk", "replace")
        if "RUNNING" not in out.upper():
            return False, "TermService 未在运行", True
    except (OSError, subprocess.SubprocessError):
        pass

    # 2) 幽灵会话（具体阻塞，会让新登录失败）
    ghosts = ghost_sessions()
    if ghosts:
        ids = ", ".join(str(g["id"]) for g in ghosts)
        return False, f"存在卡在查询中的会话 #{ids}，会导致所有新登录失败", False

    # 3) 该账号的配置单元是否被"孤儿"占用（挂着但没有对应会话）
    if profile_orphaned(user):
        return (False,
                f"{user} 的用户配置单元被残留占用（没有对应会话），此刻登录必然失败",
                False)

    # 4) 硬化判定。
    #    致命变体（CsrConnected→EvCsrInitialized）：主机上从未自愈，
    #    窗口内出现一次即拦下并建议重启（2026-12-11 14:57 实证：连击仅 1 次时放行，
    #    结果下一次登录撞进已损坏的服务端）。
    #    温和变体（Disconnected→EvConnected 等）：Sandbox 证明可自愈，
    #    保留"连续多次失败"判定，交给看门狗快速失败 + 冷却处理。
    fatal_age = fatal_init_failure_age()
    if fatal_age is not None and fatal_age < failure_window:
        return (False,
                "服务端出现致命型会话初始化失败（CsrConnected→EvCsrInitialized），"
                "主机上从未自愈，需要重启系统",
                True)
    age = session_init_failure_age()
    if fail_streak() >= HARDENED_STREAK and age is not None and age < failure_window:
        return (False,
                f"已连续 {fail_streak()} 次连接失败且服务端有会话初始化失败，"
                "疑似硬化级 wedge，建议重启系统",
                True)

    return True, "正常", False

# ---------------------------------------------------------------- 账号轮换
#
# 为什么需要：
#   实测某个账号的配置单元可能被内核永久持有（ProfileList\State=256、HKU 里挂着、
#   reg unload 报"拒绝访问"，而且【重启也带不走】）。这时该账号永远登录失败，
#   但其它账号（不同 SID）完全正常。
#   配置单元挂在 HKU\<SID> 下，同一 SID 换 ProfileImagePath 也没用，
#   唯一可行的办法就是换一个 SID —— 也就是新建一个账号。

def next_account_name(base: str = "") -> str:
    """挑一个可用的新账号名。

    注意：Config.normalize() 要求子系统账号必须是【三位数字】（001/002/…），
    非数字名字会在读取配置时被自动改掉。所以这里也必须用三位数字。
    """
    from . import accounts, core
    existing = {u.lower() for u in accounts.list_users()}
    return core.next_free_user(sorted(existing))


def rotate_account(sub, log=None) -> str | None:
    """把子系统的账号换成一个全新的（新 SID → 不受旧的配置单元锁影响）。

    成功返回新账号名，失败返回 None。调用方负责更新 Subsystem.user 并保存配置。
    """
    from . import accounts
    try:
        name = next_account_name(sub.user)
    except RuntimeError as exc:
        if log:
            log(f"轮换失败：{exc}")
        return None

    password = accounts.generate_password()
    try:
        accounts.create(name, password)
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"创建账号 {name} 失败：{exc}")
        return None

    from . import core  # 避免循环导入
    sub.original_user = getattr(sub, "original_user", "") or sub.user
    sub.user = name
    sub.password = core.protect(password)
    if log:
        log(f"已切换到新账号 {name}（原账号 {sub.original_user} 的配置被占用，无法继续使用）")
    return name


def can_rotate(sub) -> bool:
    """只有"配置被单账号锁死、但系统整体正常"时才值得轮换。"""
    if not is_admin():
        return False
    if not profile_busy(sub.user):
        return False
    # 若存在坏会话槽，轮换也没用（那是全局问题）
    age = session_init_failure_age()
    if age is not None and age < 1800.0:
        return False
    return True