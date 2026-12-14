"""三级启动：会话内代理 → 用户令牌 → 计划任务。

优先级按“启动延迟 + 可靠性”排：代理最稳，令牌次之，计划任务最慢但最兼容。
"""

from __future__ import annotations

import csv
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import accounts, core, win32

NO_WINDOW = 0x08000000
FROZEN = bool(getattr(sys, "frozen", False))
ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent.parent


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", "cp936", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", "replace")


def _run(args: list[str]) -> tuple[int, str]:
    # 超时保护：schtasks / net 偶发挂起会让调用线程永远不返回
    # （之前把生命周期锁永久占住，只能重启程序）。
    try:
        proc = subprocess.run(args, capture_output=True, creationflags=NO_WINDOW,
                              timeout=30)
    except subprocess.TimeoutExpired:
        return 1, f"命令超时：{args[0]}"
    return proc.returncode, _decode((proc.stdout or b"") + (proc.stderr or b""))


# ---------------------------------------------------------------- 加载任务
#
# 代理/自启用计划任务实现，任务以目标账号身份注册。它们在账号在线时是有用的
# 功能件，但**账号离线时留着它们很危险**：Task Scheduler 为拿到该身份会做一次
# 批处理登录 → 挂载用户 hive → ProfileList\State 变成非 0 → 该账号再次登录时
# winlogon 直接失败、会话卡在"查询中"（也就是本项目反复遇到的锁死态）。
#
# 所以策略是：只在需要时建、账号下线就删、启动时把离线账号的任务清干净。

TASK_AGENT = "RdpDeck_Agent_{user}"
TASK_APP = "RdpDeck_App_{user}"


def _product_tasks() -> list[tuple[str, str]]:
    """列出本产品建过的加载任务：[(kind, user)]，kind 为 agent / app。"""
    code, text = _run(["schtasks", "/query", "/fo", "CSV", "/nh"])
    if code != 0:
        return []
    found: list[tuple[str, str]] = []
    for row in csv.reader(io.StringIO(text)):
        if not row:
            continue
        tail = row[0].strip().rsplit("\\", 1)[-1]
        for prefix, kind in (("RdpDeck_Agent_", "agent"), ("RdpDeck_App_", "app")):
            if tail.startswith(prefix) and len(tail) > len(prefix):
                found.append((kind, tail[len(prefix):]))
                break
    return found


def remove_tasks(user: str, log: core.Log | None = None) -> None:
    """删掉该账号的加载任务（任务本就不存在时静默忽略）。"""
    for template in (TASK_AGENT, TASK_APP):
        task = template.format(user=user)
        code, _text = _run(["schtasks", "/delete", "/f", "/tn", task])
        if code == 0 and log is not None:
            log.info(f"已删除加载任务 {task}（下次登录按需重建）")


def cleanup_offline_tasks(log: core.Log | None = None) -> int:
    """删除所有"账号当前不在线"的加载任务，返回删除个数。

    启动时调用一次即可：离线账号的任务留下来只会制造锁死态，没有任何收益。
    """
    # 注意：断开的会话（用户仍登录、hive 仍挂载）也算"在线"，
    # 否则每次断开都会误删任务、下次再重建，白白制造抖动。
    online = {item["user"].lower() for item in win32.list_sessions() if item["user"]}
    removed = 0
    for kind, user in _product_tasks():
        if user.lower() in online:
            continue
        task = (TASK_AGENT if kind == "agent" else TASK_APP).format(user=user)
        code, text = _run(["schtasks", "/delete", "/f", "/tn", task])
        if code == 0:
            removed += 1
            if log is not None:
                log.warn(f"已清理离线账号 {user} 的加载任务 {task}"
                         "（这类任务会在账号离线时挂载用户配置，导致后续登录卡死）")
        elif log is not None:
            log.warn(f"清理加载任务 {task} 失败：{text.strip()}")
    return removed


# ---------------------------------------------------------------- 代理

def agent_file(session_id: int) -> Path:
    return core.runtime_dir() / f"agent_{session_id}.json"


def agent_info(session_id: int) -> dict | None:
    path = agent_file(session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
        if int(data.get("session", -1)) != session_id:
            return None
    except (OSError, ValueError, TypeError):
        return None
    if not pid:
        return None
    # 心跳优先：代理每 5 秒 touch 一次文件，非管理员也能判断，不依赖 OpenProcess 权限
    try:
        fresh = time.time() - path.stat().st_mtime < 15
    except OSError:
        fresh = False
    if fresh:
        return data
    if not win32.pid_exists(pid):
        return None
    return data


def agent_request(session_id: int, payload: dict, timeout: float = 8.0) -> dict | None:
    info = agent_info(session_id)
    if not info:
        return None
    try:
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout) as sock:
            body = json.dumps({"token": info["token"], **payload}, ensure_ascii=False) + "\n"
            sock.sendall(body.encode("utf-8"))
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        return json.loads(data.decode("utf-8") or "{}")
    except (OSError, ValueError):
        return None


def _agent_cmd() -> list[str]:
    """代理的启动命令。

    注意：不能用 .cmd 批处理来启动——那会在子系统里留下一个 cmd 控制台窗口，
    它会占住前台，导致用户在嵌入画面里的点击全部打在控制台上（表现为点击无反应 + 提示音）。
    """
    if FROZEN:
        return [str(Path(sys.executable).resolve()), "agent"]
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else Path(sys.executable)
    # 不能写 "-m rdpdeck"：计划任务的工作目录是 System32，那里导入不到本包，
    # 代理会静默起不来（于是回落到更早留下的 agent.cmd / 旧 exe，跑的是旧代码）。
    # 用 entry.py 的绝对路径，脚本自身目录会自动进 sys.path，与工作目录无关。
    entry = ROOT / "entry.py"
    if entry.exists():
        return [str(exe), str(entry), "agent"]
    return [str(exe), "-m", "rdpdeck", "agent"]


def _quote_task(parts: list[str]) -> str:
    """把命令行拼成 schtasks /tr 需要的单串。

    必须逐个参数处理引号：只给第一个加引号时，像
    `pythonw.exe D:\\My Projects\\rdpdeck\\entry.py agent` 这样的路径会在空格处
    被切成多个参数，任务建得出来但代理永远起不来（静默失败）。
    """
    return subprocess.list2cmdline(parts)


def ensure_agent(sub: core.Subsystem, log: core.Log) -> bool:
    """确保目标账号的会话里有代理在跑。"""
    session = session_for(sub)
    if session is None:
        return False
    # 先看代理是否已经在跑：它健康时无需再建任务，更不该因为"配置锁"报未启动
    # （ProfileList State≠0 恰恰是本项目最常见的历史遗留态）。
    if agent_info(session["id"]):
        return True
    locked = profile_locked(sub.user, log)
    if locked:
        log.warn(f"不创建代理任务：{sub.user} 的用户配置未释放（{locked}）")
        return False
    cmd = _agent_cmd()
    task = TASK_AGENT.format(user=sub.user)
    password = core.unprotect(sub.password) if sub.password else ""
    args = [
        "schtasks", "/create", "/f", "/tn", task, "/tr", _quote_task(cmd),
        "/sc", "onlogon", "/ru", sub.user, "/rl", "HIGHEST", "/it",
    ]
    if password:
        args += ["/rp", password]
    code, text = _run(args)
    if code != 0:
        log.warn(f"创建代理任务失败：{text.strip()}")
        return False
    _run(["schtasks", "/run", "/tn", task])
    return win32.wait_pid(lambda: True if agent_info(session["id"]) else None, timeout=10) is not None


def configure_watch(sub: core.Subsystem, log: core.Log) -> bool:
    """登录后让代理自动给游戏进程套内存上限，不依赖「打开程序」。"""
    session = session_for(sub)
    if session is None:
        return False
    name = sub.watch_exe or "NRC-Win64-Shipping.exe"
    reply = agent_request(session["id"], {
        "cmd": "watch", "exe": name, "mem_limit_mb": int(sub.mem_limit_mb or 0),
    }, timeout=5)
    ok = bool(reply and reply.get("ok"))
    if ok and sub.mem_limit_mb > 0:
        log.info(f"自动内存上限已启用：{name} ≤ {sub.mem_limit_mb} MB")
    return ok


# ---------------------------------------------------------------- 会话定位

def session_for_user(user: str) -> dict | None:
    for item in win32.list_sessions():
        if item["user"].lower() == user.lower() and item["active"]:
            return item
    return None


def session_for(sub: core.Subsystem) -> dict | None:
    return session_for_user(sub.user)


def profile_locked(user: str, log: core.Log | None = None) -> str:
    """账号的用户配置是否处于"锁死/被残留占用"状态；返回原因，空串表示健康。

    锁死态登录必然失败并留下坏会话，所以此时连加载任务都不该再建——
    建任务这件事本身就会让 Task Scheduler 去登录该账号、再次挂载 hive。
    """
    try:
        from . import recovery  # 延迟导入，避免与 recovery 形成循环
        state = recovery.profile_state(user)
        if state not in (None, 0):
            return f"ProfileList State={state}"
        sid = recovery.profile_sid(user)
        if sid and recovery.hive_mounted(sid) and session_for_user(user) is None:
            return "用户配置单元仍挂载但没有会话"
    except Exception as exc:  # noqa: BLE001
        # 这里是 fail-open（宁可放行也不误拦），但必须留痕：
        # 之前静默吞掉异常，等于门禁悄悄失效而没人知道。
        if log is not None:
            log.warn(f"无法判断 {user} 的用户配置状态（{exc}），暂按健康处理")
        return ""
    return ""


def mstsc_file(user: str) -> Path:
    return core.runtime_dir() / f"mstsc_{user}.json"


def remember_mstsc(user: str, pid: int) -> None:
    try:
        mstsc_file(user).write_text(json.dumps({"pid": pid}), encoding="utf-8")
    except OSError:
        pass


def mstsc_pid(user: str) -> int | None:
    try:
        pid = int(json.loads(mstsc_file(user).read_text(encoding="utf-8")).get("pid", 0))
    except (OSError, ValueError, TypeError):
        pid = 0
    if pid and win32.pid_exists(pid):
        path = win32.image_path(pid) or ""
        if path.lower().endswith("mstsc.exe"):
            return pid
    # 回退：按窗口标题找（老版本是 connect_<user>.rdp，新版本标题是「子系统 002」）
    for candidate in win32.find_by_name("mstsc.exe"):
        for window in win32.windows_of(candidate, 0):
            title = window["title"]
            if f"connect_{user}" in title or user in title:
                remember_mstsc(user, candidate)
                return candidate
    return None


def _close_pid(pid: int, label: str) -> None:
    """先优雅关闭，再兜底强杀。强杀会让主机 termsrv wedge，所以必须留痕。"""
    if not pid:
        return
    if win32.close_window_gracefully(pid, timeout=8.0):
        return
    try:
        _ACTIVITY.append(f"{label} 未响应 WM_CLOSE，已强杀（可能导致会话 wedge）")
    except Exception:  # noqa: BLE001
        pass
    subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                   capture_output=True, creationflags=NO_WINDOW)


_ACTIVITY: list[str] = []


def take_activity() -> list[str]:
    """取出并清空关闭/强杀动作记录，供界面写日志。"""
    items = list(_ACTIVITY)
    _ACTIVITY.clear()
    return items


def close_mstsc(user: str) -> None:
    """关掉这个账号残留的远程桌面客户端窗口（优雅优先）。"""
    _close_pid(mstsc_pid(user), f"mstsc({user})")


def close_client(user: str) -> None:
    """关掉这个账号的客户端：ActiveX 宿主和 mstsc（优雅优先）。"""
    host = host_pid(user)
    if host:
        _close_pid(host, f"ActiveX({user})")
        try:
            host_file(user).unlink()
        except OSError:
            pass
    close_mstsc(user)
    # 账号下线后加载任务没有用处，留着只会在它下次被触发时挂载用户配置。
    # 下次登录时 ensure_agent / _run_app 会按需重建。
    remove_tasks(user)


_CONNECT_LOCK = threading.Lock()

_PENDING_STATES = ("查询中", "初始化")


def _pending_sessions() -> list[dict]:
    return [item for item in win32.list_sessions() if item["state"] in _PENDING_STATES]


HOST_EXE = ROOT / "tools" / "RdpHost.exe"


def host_file(user: str) -> Path:
    return core.runtime_dir() / f"host_{user}.json"


def host_pid(user: str) -> int | None:
    try:
        data = json.loads(host_file(user).read_text(encoding="utf-8"))
        pid = int(data.get("pid", 0))
    except (OSError, ValueError, TypeError):
        return None
    if not pid or not win32.pid_exists(pid):
        return None
    path = (win32.image_path(pid) or "").lower()
    if not path.endswith("rdphost.exe"):
        return None  # PID 被系统复用，旧记录失效
    return pid


def client_pid(user: str) -> int | None:
    """当前子系统客户端的进程号：优先 ActiveX 宿主，其次 mstsc。"""
    return host_pid(user) or mstsc_pid(user)


def remember_host(user: str, pid: int, hwnd: int) -> None:
    try:
        host_file(user).write_text(json.dumps({"pid": pid, "hwnd": hwnd}), encoding="utf-8")
    except OSError:
        pass


def host_hwnd(user: str) -> int:
    """宿主记录过的主窗口句柄（窗口被隐藏时也能用来恢复）。"""
    try:
        data = json.loads(host_file(user).read_text(encoding="utf-8"))
        hwnd = int(data.get("hwnd", 0))
    except (OSError, ValueError, TypeError):
        return 0
    return hwnd if win32.is_window(hwnd) else 0


_HOST_PROMPTED = False


def _connect_host(sub: core.Subsystem, log: core.Log) -> bool | None:
    """用 ActiveX 宿主登录；返回 None 表示宿主不可用（回退 mstsc）。"""
    global _HOST_PROMPTED
    _HOST_PROMPTED = False
    if not HOST_EXE.exists():
        return None
    number = int(sub.user) if core.is_subsystem_user(sub.user) else 1
    host = f"127.0.0.{2 + (number % 200)}"
    password = core.unprotect(sub.password) if sub.password else ""
    hwnd_file = core.runtime_dir() / f"host_{sub.user}.hwnd"
    try:
        hwnd_file.unlink()
    except OSError:
        pass
    env = dict(os.environ)
    env["RDP_PASSWORD"] = password
    # GUI 此刻通常是前台，先放开前台限制，宿主的凭据框才能拿到焦点
    win32.allow_set_foreground()
    proc = subprocess.Popen(
        [str(HOST_EXE), host, sub.user, str(max(640, sub.width)),
         str(max(480, sub.height)), str(hwnd_file), f"子系统 {sub.name}"],
        env=env, creationflags=NO_WINDOW,
    )
    log.info(f"已拉起 ActiveX 客户端 {sub.user} → {host}（PID {proc.pid}）")
    deadline = time.time() + 45
    hwnd = 0
    prompted = False
    password_sent = False
    tried_warned = False
    while time.time() < deadline:
        try:
            win32.accept_rdp_warning(proc.pid)
        except Exception:  # noqa: BLE001
            pass
        if not hwnd:
            try:
                hwnd = int(hwnd_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                pass
        if win32.security_dialog_present():
            if not prompted:
                prompted = True
                _HOST_PROMPTED = True
                deadline = time.time() + 180
            if not password_sent:
                # 凭据框是高完整性窗口，SendInput 会被 UIPI 拦掉；
                # 驱动级注入走硬件路径，可以打进去。
                if win32.submit_password_to_dialog(password):
                    password_sent = True
                    log.info("已自动填写登录密码")
                elif not tried_warned:
                    tried_warned = True
                    log.warn("自动填密码没抢到焦点，请在客户端窗口里点一下再输入密码")
            time.sleep(0.5)
            continue
        if session_for(sub) is not None and hwnd and win32.main_window(proc.pid):
            time.sleep(2.0)
            if session_for(sub) is None:
                log.warn("会话在登录过程中被注销，继续等待客户端重新连接")
                continue
            remember_host(sub.user, proc.pid, hwnd)
            time.sleep(1.0)
            log.ok(f"子系统 {sub.user} 已登录（ActiveX 客户端）")
            ensure_agent(sub, log)
            configure_watch(sub, log)
            return True
        time.sleep(0.5)
    log.warn(f"等待 {sub.user} 登录超时（ActiveX 客户端）")
    if not prompted:
        _close_pid(proc.pid, f"ActiveX({sub.user})")
    return False


def connect_client(sub: core.Subsystem, log: core.Log) -> bool:
    """登录：优先 ActiveX 宿主，失败回退 mstsc。"""
    session = session_for(sub)
    if session is not None:
        if client_pid(sub.user):
            log.info(f"子系统 {sub.user} 已有活动会话（#{session['id']}），不重复连接")
            ensure_agent(sub, log)
            configure_watch(sub, log)
            return True
        log.info("会话已存在，但客户端窗口已丢失，等待旧会话退出后重新连接")
        for _ in range(20):
            if session_for(sub) is None:
                break
            time.sleep(0.5)

    old_host = host_pid(sub.user)
    if old_host:
        _close_pid(old_host, f"ActiveX({sub.user})")
        time.sleep(1)

    result = _connect_host(sub, log)
    if result is None:
        log.warn("找不到 ActiveX 宿主，回退到 mstsc")
        return connect_mstsc(sub, log)
    if result:
        return True
    if _HOST_PROMPTED:
        log.warn("ActiveX 客户端已弹出登录框：请在窗口里手动输入密码，输入后画面即可使用")
        return False
    log.warn("ActiveX 客户端登录失败，回退到 mstsc")
    return connect_mstsc(sub, log)


def connect_mstsc(sub: core.Subsystem, log: core.Log) -> bool:
    """用 mstsc 连 127.0.0.x 回环，登录到子系统账号。

    同一时间只允许一个登录流程，且不在客户端登录途中杀进程——
    以前在「正在初始化连接」时 taskkill 会留下卡死的「查询中」会话，
    后续登录不断堆积，RDPWrap 还会被拖到整个监听器不可用。
    """
    with _CONNECT_LOCK:
        return _connect_locked(sub, log)


def _connect_locked(sub: core.Subsystem, log: core.Log) -> bool:
    session = session_for(sub)
    if session is not None:
        log.info(f"子系统 {sub.user} 已有活动会话（#{session['id']}），不重复连接")
        ensure_agent(sub, log)
        configure_watch(sub, log)
        return True

    pending = _pending_sessions()
    if pending:
        log.warn("有会话卡在「查询中」，RDP 服务状态异常：请重启系统后再登录（不要重复点登录）")
        return False

    stale = mstsc_pid(sub.user)
    if stale:
        # 先给它最多 8 秒完成登录，别在连接途中直接杀掉
        log.info(f"发现残留的远程桌面客户端（PID {stale}），等待它完成登录…")
        deadline = time.time() + 8
        while time.time() < deadline and session_for(sub) is None:
            time.sleep(0.5)
        session = session_for(sub)
        if session is not None:
            log.info(f"残留客户端已登录成功（#{session['id']}）")
            ensure_agent(sub, log)
            configure_watch(sub, log)
            return True
        log.warn(f"残留客户端没有登录成功，关闭它（PID {stale}）")
        close_mstsc(sub.user)
        time.sleep(3)
        if _pending_sessions():
            log.warn("残留会话仍卡在「查询中」，停止登录，避免继续堆积；请重启系统")
            return False

    number = int(sub.user) if core.is_subsystem_user(sub.user) else 1
    host = f"127.0.0.{2 + (number % 200)}"  # 127.0.0.1 被系统特殊处理，从 2 开始
    password = core.unprotect(sub.password) if sub.password else ""
    if password:
        accounts.register_credential(host, sub.user, password)

    # 用 .rdp：只有它才能开启 smart sizing（远程桌面按窗口缩放，嵌入后不出现滚动条）；
    # 未签名 .rdp 会弹「未知的远程连接」警告，用 accept_rdp_warning 自动点「连接」。
    rdp = core.data_dir() / f"connect_{sub.user}.rdp"
    rdp.write_text(
        "screen mode id:i:1\r\n"
        "use multimon:i:0\r\n"
        "smart sizing:i:1\r\n"
        f"desktopwidth:i:{max(640, sub.width)}\r\n"
        f"desktopheight:i:{max(480, sub.height)}\r\n"
        "session bpp:i:32\r\n"
        "dynamic resolution:i:0\r\n"
        f"full address:s:{host}\r\n"
        f"username:s:{sub.user}\r\n"
        "prompt for credentials:i:0\r\n"
        "promptcredentialonce:i:0\r\n"
        "authentication level:i:0\r\n"
        "enablecredsspsupport:i:1\r\n"
        "audiomode:i:2\r\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(["mstsc.exe", str(rdp)], creationflags=NO_WINDOW)
    remember_mstsc(sub.user, proc.pid)
    log.info(f"已拉起 mstsc 连接 {sub.user} → {host}（PID {proc.pid}）")

    # 自动确认安全提示（未签名 .rdp 的「连接」和证书的「是」）
    def _accept():
        for _ in range(60):
            try:
                if win32.accept_rdp_warning(proc.pid):
                    log.info("已自动确认 .rdp 安全警告")
                if win32.accept_security_dialog(proc.pid):
                    log.info("已自动确认证书提示")
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)

    threading.Thread(target=_accept, daemon=True).start()

    # 登录完成后把窗口停放：不最小化，否则 RDP 停止刷新、会话内程序会卡住
    def ready():
        session = session_for(sub)
        return session["id"] if session else None

    if win32.wait_pid(ready, timeout=45):
        time.sleep(1.5)
        win32.park(proc.pid)
        log.ok(f"子系统 {sub.user} 已登录，mstsc 窗口已停放")
        ensure_agent(sub, log)
        configure_watch(sub, log)
        return True

    log.warn(f"等待 {sub.user} 登录超时，请检查凭据或 RDPWrap 状态")
    # 超时不要把半途的客户端留在后台；但必须优雅关闭——强杀正是 wedge 的成因
    _close_pid(proc.pid, f"mstsc({sub.user})")
    try:
        mstsc_file(sub.user).unlink()
    except OSError:
        pass
    # 只清理**本账号**卡在过渡态的会话。原来遍历所有用户的"查询中"会话，
    # 会顺手注销掉别的子系统正在建立的会话；而且 wait=False 的异步注销
    # 正是 winlogon 崩溃、会话卡死的成因（见 win32.logoff_session 注释）。
    for item in _pending_sessions():
        if item["user"].lower() != sub.user.lower():
            continue
        try:
            win32.logoff_session(item["id"], wait=True)
        except Exception:  # noqa: BLE001
            pass
    return False


# ---------------------------------------------------------------- 启动

_JOBS: list = []


def _watch_limit(job, exe: str, session_id: int, log: core.Log) -> None:
    """游戏自我重启后，把新出现的同名进程继续纳入同一个 Job。"""
    name = Path(exe).name
    deadline = time.time() + 300
    while time.time() < deadline:
        try:
            for pid in win32.find_by_name(name):
                if win32.session_of_pid(pid) == session_id:
                    if not win32.process_in_job(job, pid):
                        if win32.assign_process_to_job(job, pid):
                            log.ok(f"已把新进程 {pid} 纳入内存上限")
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)


def _apply_memory_limit(pid: int, limit_mb: int, log: core.Log,
                        exe: str = "", session_id: int = 0) -> bool:
    """给进程套一个提交上限；Job 句柄留在这里，管理器退出前一直有效。"""
    if limit_mb <= 0:
        return False
    job = win32.create_memory_job(limit_mb)
    if job and win32.assign_process_to_job(job, pid):
        _JOBS.append(job)
        log.ok(f"已给 PID {pid} 设置内存上限 {limit_mb} MB")
        if exe and session_id:
            threading.Thread(target=_watch_limit,
                             args=(job, exe, session_id, log), daemon=True).start()
        return True
    log.warn(f"给 PID {pid} 设置内存上限失败")
    return False


def launch(sub: core.Subsystem, log: core.Log) -> int | None:
    if not sub.exe:
        return None
    session = session_for(sub)
    if session is None:
        log.warn(f"子系统 {sub.user} 没有活动会话，先执行 connect")
        return None
    session_id = session["id"]

    # 1. 代理
    if ensure_agent(sub, log):
        reply = agent_request(session_id, {
            "cmd": "launch", "exe": sub.exe, "args": sub.args,
            "mem_limit_mb": sub.mem_limit_mb,
        })
        if reply and reply.get("ok"):
            pid = int(reply.get("pid", 0))
            limit = int(reply.get("mem_limit_mb") or 0)
            if limit:
                log.ok(f"子系统 {sub.user} 通过代理启动（PID {pid}，内存上限 {limit} MB）")
            else:
                log.ok(f"子系统 {sub.user} 通过代理启动（PID {pid}）")
            return pid
        log.warn(f"代理启动失败：{reply}")

    # 2. 用户令牌
    pid = win32.launch_token(sub.exe, sub.args, session_id)
    if pid:
        _apply_memory_limit(pid, sub.mem_limit_mb, log, sub.exe, session_id)
        log.ok(f"子系统 {sub.user} 通过令牌启动（PID {pid}）")
        return pid

    # 3. 计划任务
    # 只有交互式任务能安全地以该身份启动程序；账号不在线时绝不能注册加载任务，
    # 否则 Task Scheduler 会为它做批处理登录、挂载用户配置（见文件头的说明）。
    if session_for(sub) is None:
        log.warn(f"子系统 {sub.user} 已离线，跳过创建启动任务")
        return None
    locked = profile_locked(sub.user, log)
    if locked:
        log.warn(f"不创建启动任务：{sub.user} 的用户配置未释放（{locked}）")
        return None
    task = TASK_APP.format(user=sub.user)
    command = f'"{sub.exe}" {sub.args}'.strip()
    args = [
        "schtasks", "/create", "/f", "/tn", task, "/tr", command,
        "/sc", "once", "/st", "00:00", "/ru", sub.user, "/rl", "HIGHEST", "/it",
    ]
    password = core.unprotect(sub.password) if sub.password else ""
    if password:
        args += ["/rp", password]
    code, text = _run(args)
    if code != 0:
        log.error(f"计划任务创建失败：{text.strip()}")
        return None
    _run(["schtasks", "/run", "/tn", task])
    pid = win32.wait_pid(lambda: win32.find_in_session(sub.exe, session_id), timeout=15)
    if pid:
        _apply_memory_limit(pid, sub.mem_limit_mb, log, sub.exe, session_id)
        log.ok(f"子系统 {sub.user} 通过计划任务启动（PID {pid}）")
    else:
        log.error(f"计划任务已执行，但 15 秒内没在会话 {session_id} 里找到进程")
    return pid


def stop(pid: int) -> None:
    if pid:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                       capture_output=True, creationflags=NO_WINDOW)


def stop_by_name(exe: str, session_id: int) -> bool:
    """按进程名 + 会话过滤强杀，用于完整路径匹配不到的场合。"""
    name = Path(exe).name
    proc = subprocess.run(
        ["taskkill", "/F", "/T", "/FI", f"SESSION eq {session_id}", "/IM", name],
        capture_output=True, creationflags=NO_WINDOW,
    )
    return proc.returncode == 0


def logoff_session(session_id: int) -> bool:
    """注销会话：结束里面的所有程序并关闭桌面。"""
    try:
        if win32.logoff_session(session_id):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        proc = subprocess.run(
            ["logoff", str(session_id)], capture_output=True, creationflags=NO_WINDOW
        )
        return proc.returncode == 0
    except FileNotFoundError:
        return False
