"""命令行入口。"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import time

from . import __version__, accounts, core, env, launcher, supervisor, win32


# ---------------------------------------------------------------- 工具

def load() -> core.Config:
    return core.Config.load()


def save(cfg: core.Config) -> None:
    cfg.normalize()
    try:
        cfg.save()
    except OSError as exc:
        print(f"[!] 保存配置失败：{exc}")
        raise SystemExit(1) from exc


def require_admin(action: str) -> bool:
    if win32.is_admin():
        return True
    print(f"[!] {action} 需要管理员权限，请用管理员终端运行，或执行：rdpdeck elevate ...")
    return False


def session_line(sub: core.Subsystem) -> str:
    session = launcher.session_for(sub)
    if not session:
        return "未登录"
    pid = win32.find_in_session(sub.exe, session["id"]) if sub.exe else None
    if pid:
        return f"会话#{session['id']} pid={pid}"
    return f"会话#{session['id']} 空闲"


# ---------------------------------------------------------------- 命令

def cmd_env(args) -> int:
    info = env.collect()
    for line in env.describe(info):
        print(line)
    print()
    for item in info.sessions:
        print(f"  会话 #{item['id']:<3} {item['user'] or '(无用户)':<20} {item['state']}")
    if args.enable_rdp:
        if not require_admin("启用远程桌面"):
            return 2
        try:
            print(env.enable_rdp())
        except (OSError, PermissionError) as exc:
            print(f"[!] {exc}")
            return 1
    if not info.ready():
        print("\n提示：RDPWrap 不完整时多会话不可用；本工具只检测，不内置安装包。")
    return 0


def cmd_sessions(_args) -> int:
    for item in win32.list_sessions():
        marker = "*" if item["active"] else " "
        print(f"{marker} #{item['id']:<3} {item['user'] or '(无用户)':<20} {item['state']}")
    return 0


def cmd_account(args) -> int:
    if args.action == "list":
        for name in accounts.list_users():
            tag = " [子系统]" if core.is_subsystem_user(name) else ""
            print(f"{name}{tag}")
        return 0
    if args.action == "add":
        if not require_admin("创建账号"):
            return 2
        name = args.name
        if not name:
            print("[!] 用法：account add 001")
            return 2
        if not core.is_subsystem_user(name):
            print("[!] 子系统账号必须是三位数字，例如 001")
            return 2
        password = args.password or accounts.generate_password()
        try:
            notes = accounts.create(name, password, admin=args.admin)
        except OSError as exc:
            print(f"[!] 创建失败：{exc}")
            return 1
        for note in notes:
            print(note)
        cfg = load()
        sub = cfg.find(name)
        if sub is None:
            sub = core.Subsystem(id=cfg.next_id(), name=f"子系统 {name}", user=name)
            cfg.subsystems.append(sub)
        sub.password = core.protect(password)
        save(cfg)
        print(f"[+] 账号 {name} 已创建，密码已用 DPAPI 保存")
        if args.admin:
            print("[!] 已加入管理员组：该账号可以提权运行程序，请确认这是你要的")
        return 0
    if args.action == "delete":
        if not require_admin("删除账号"):
            return 2
        accounts.delete(args.name)
        cfg = load()
        cfg.subsystems = [s for s in cfg.subsystems if s.user.lower() != args.name.lower()]
        save(cfg)
        print(f"[+] 已删除 {args.name}")
        return 0
    return 2


def cmd_sub(args) -> int:
    cfg = load()
    if args.action == "list":
        if not cfg.subsystems:
            print("还没有子系统，用 sub add 添加")
            return 0
        print(f"{'ID':<4}{'名称':<16}{'账号':<6}{'自启':<5}{'定时':<7}{'状态':<20}程序")
        for sub in cfg.subsystems:
            print(
                f"{sub.id:<4}{sub.name:<16}{sub.user:<6}"
                f"{'是' if sub.autostart else '否':<5}{sub.timer or '-':<7}"
                f"{session_line(sub):<20}{sub.exe or '-'}"
            )
        return 0
    if args.action == "add":
        user = args.user or ""
        if user and not core.is_subsystem_user(user):
            print("[!] --user 必须是三位数字，例如 001")
            return 2
        if user and not accounts.exists(user):
            print(f"[!] 账号 {user} 不存在，先执行 account add {user}")
            return 1
        sub = core.Subsystem(
            id=cfg.next_id(),
            name=args.name or f"子系统 {user or ''}".strip(),
            user=user,
            exe=args.exe or "",
            args=args.args or "",
            autostart=args.autostart,
            timer=args.timer or "",
        )
        if args.width:
            sub.width = args.width
        if args.height:
            sub.height = args.height
        if args.mem_limit:
            sub.mem_limit_mb = args.mem_limit
        cfg.subsystems.append(sub)
        save(cfg)
        print(f"[+] 已添加子系统 #{sub.id}「{sub.name}」账号 {sub.user}")
        return 0
    if args.action == "rm":
        target = cfg.find(args.id)
        if not target:
            print("[!] 找不到该子系统")
            return 1
        cfg.subsystems = [s for s in cfg.subsystems if s.id != target.id]
        save(cfg)
        print(f"[+] 已删除 #{target.id}")
        return 0
    return 2


def cmd_connect(args) -> int:
    if not require_admin("连接子系统"):
        return 2
    cfg = load()
    sub = cfg.find(args.user)
    if sub is None:
        print(f"[!] 没有账号 {args.user} 对应的子系统，先执行 account add {args.user}")
        return 1
    if launcher.session_for(sub):
        print(f"[+] {sub.user} 已经有活动会话，无需重复连接")
        return 0
    return 0 if launcher.connect_mstsc(sub, core.Log()) else 1


def cmd_start(args) -> int:
    if not require_admin("启动子系统"):
        return 2
    cfg = load()
    targets = cfg.subsystems if args.id == "all" else [cfg.find(args.id)]
    if any(t is None for t in targets):
        print("[!] 找不到该子系统")
        return 1
    log = core.Log()
    code = 0
    for sub in targets:  # type: ignore[union-attr]
        if not sub.exe:
            print(f"[!] #{sub.id} 没有配置程序")
            code = 1
            continue
        if launcher.session_for(sub) is None:
            print(f"[*] #{sub.id} 未登录，正在连接 {sub.user} …")
            launcher.connect_mstsc(sub, log)
        if not launcher.launch(sub, log):
            code = 1
    return code


def cmd_stop(args) -> int:
    cfg = load()
    targets = cfg.subsystems if args.id == "all" else [cfg.find(args.id)]
    if any(t is None for t in targets):
        print("[!] 找不到该子系统")
        return 1
    for sub in targets:  # type: ignore[union-attr]
        session = launcher.session_for(sub)
        if session and sub.exe:
            pid = win32.find_in_session(sub.exe, session["id"])
            if pid:
                launcher.stop(pid)
                print(f"[+] 已结束 #{sub.id} 的进程 {pid}")
            else:
                print(f"[-] #{sub.id} 没有在运行")
        else:
            print(f"[-] #{sub.id} 没有活动会话")
    return 0


def cmd_status(_args) -> int:
    info = env.collect()
    cfg = load()
    print(f"RdpDeck {__version__}  管理员={info.admin}  termsrv={info.termsrv or '?'}")
    print(f"RDPWrap 安装={info.installed} INI={info.ini_ok} 远程桌面={info.rdp_enabled}")
    print()
    if not cfg.subsystems:
        print("没有子系统")
        return 0
    for sub in cfg.subsystems:
        print(f"#{sub.id:<3}{sub.name:<14}{session_line(sub)}")
    return 0


def cmd_watch(args) -> int:
    try:
        while True:
            os.system("cls" if os.name == "nt" else "clear")
            print(time.strftime("%Y-%m-%d %H:%M:%S"))
            cmd_status(args)
            time.sleep(max(1.0, args.interval))
    except KeyboardInterrupt:
        return 0


def cmd_kvm(args) -> int:
    sid = args.session or win32.current_session()
    target = core.kvm_dir() / f"session_{sid}.png"
    reply = launcher.agent_request(sid, {"cmd": "capture", "path": str(target), "width": 960})
    if not reply or not reply.get("ok"):
        print(f"[!] 采集失败：{reply}（确认该会话里代理在运行）")
        return 1
    size = target.stat().st_size if target.exists() else 0
    print(f"[+] 已抓取会话 #{sid}：{target}  {reply.get('width')}x{reply.get('height')}  {size / 1024:.0f} KB")
    return 0


def cmd_agent(_args) -> int:
    from . import agent
    return agent.run()


def cmd_elevate(args) -> int:
    rest = sys.argv[1:]
    if rest and rest[0] == "elevate":
        rest = rest[1:]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if getattr(sys, "frozen", False):
        # 打包后的 exe 不是解释器，传 "-c 代码" 不会执行（旧实现会静默失败）。
        # 直接以管理员重启自身即可，exe 默认就是图形界面。
        params = subprocess.list2cmdline(rest) if rest else None
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, os.path.dirname(sys.executable), 1)
        if result <= 32:
            print(f"[!] 提权失败（{result}）")
            return 1
        return 0
    code = (
        "import os, sys;"
        f"os.chdir({root!r});"
        f"sys.path.insert(0, {root!r});"
        "from rdpdeck.cli import main;"
        f"sys.exit(main({rest!r}))"
    )
    params = subprocess.list2cmdline(["-c", code])
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, root, 1)
    if result <= 32:
        print(f"[!] 提权失败（{result}）")
        return 1
    return 0


def cmd_watchdog(args) -> int:
    cfg = load()
    return supervisor.Supervisor(cfg, core.Log(), interval=args.interval).run()


def cmd_gui(_args) -> int:
    from . import gui
    return gui.run()


# ---------------------------------------------------------------- 入口

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rdpdeck", description="RDP 子系统管理器")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("env", help="检测运行环境")
    p.add_argument("--enable-rdp", action="store_true", help="打开远程桌面开关")
    p.set_defaults(func=cmd_env)

    p = sub.add_parser("sessions", help="列出会话")
    p.set_defaults(func=cmd_sessions)

    p = sub.add_parser("account", help="账号管理")
    p.add_argument("action", choices=["add", "list", "delete"])
    p.add_argument("name", nargs="?")
    p.add_argument("--password")
    p.add_argument("--admin", action="store_true", help="加入管理员组（不推荐）")
    p.set_defaults(func=cmd_account)

    p = sub.add_parser("sub", help="子系统管理")
    p.add_argument("action", choices=["add", "list", "rm"])
    p.add_argument("id", nargs="?")
    p.add_argument("--name")
    p.add_argument("--user")
    p.add_argument("--exe")
    p.add_argument("--args")
    p.add_argument("--autostart", action="store_true")
    p.add_argument("--timer")
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--mem-limit", type=int, help="内存上限 MB（0=不限）")
    p.set_defaults(func=cmd_sub)

    p = sub.add_parser("connect", help="登录子系统")
    p.add_argument("user")
    p.set_defaults(func=cmd_connect)

    p = sub.add_parser("start", help="启动子系统")
    p.add_argument("id")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("stop", help="结束子系统")
    p.add_argument("id")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("status", help="总览")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("watch", help="持续刷新总览")
    p.add_argument("--interval", type=float, default=3.0)
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("kvm", help="抓一帧子会话桌面")
    p.add_argument("session", nargs="?", type=int)
    p.set_defaults(func=cmd_kvm)

    p = sub.add_parser("watchdog", help="守护循环")
    p.add_argument("--interval", type=float, default=2.0)
    p.set_defaults(func=cmd_watchdog)

    p = sub.add_parser("agent", help="（内部）会话内代理")
    p.set_defaults(func=cmd_agent)

    p = sub.add_parser("gui", help="图形界面")
    p.set_defaults(func=cmd_gui)

    p = sub.add_parser("elevate", help="以管理员重启自身")
    p.set_defaults(func=cmd_elevate)

    return parser


def _setup_console() -> None:
    """统一输出为 UTF-8，避免代码页不一致时中文变成乱码。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except OSError:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass


def main(argv: list[str] | None = None) -> int:
    _setup_console()
    migrated = core.migrate_legacy_data()
    if migrated:
        print(f"[+] {migrated}")
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
