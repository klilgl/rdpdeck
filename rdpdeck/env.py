"""环境检测：termsrv 版本、RDPWrap 状态、远程桌面开关。"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass, field
from pathlib import Path

from . import win32

RDPWRAP_DIR = Path(r"C:\Program Files\RDP Wrapper")


@dataclass
class Environment:
    admin: bool = False
    windows: str = ""
    build: str = ""
    termsrv: str = ""
    rdpwrap_dir: str = str(RDPWRAP_DIR)
    installed: bool = False
    ini_ok: bool = False
    rdp_enabled: bool = False
    sessions: list[dict] = field(default_factory=list)

    def ready(self) -> bool:
        return self.installed and self.ini_ok and self.rdp_enabled


def ini_supports(ini: Path, version: str) -> bool:
    """RDPWrap 按 termsrv.dll 版本匹配节名，支持 10.0.26100.* 通配。"""
    parts = version.split(".")
    if len(parts) < 3:
        return False
    base = ".".join(parts[:3])
    wildcard = base + ".*"
    try:
        text = ini.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    for line in text.splitlines():
        line = line.strip()
        if not (line.startswith("[") and line.endswith("]")):
            continue
        name = line[1:-1]
        if name.endswith("-SLInit"):
            continue
        if name in (version, base, wildcard):
            return True
    return False


def collect() -> Environment:
    env = Environment()
    env.admin = win32.is_admin()
    env.windows = platform.platform()
    env.build = platform.version()
    env.termsrv = win32.termsrv_version()
    env.installed = (RDPWRAP_DIR / "rdpwrap.dll").exists() and (RDPWRAP_DIR / "rdpwrap.ini").exists()
    env.ini_ok = env.installed and ini_supports(RDPWRAP_DIR / "rdpwrap.ini", env.termsrv)
    env.rdp_enabled = win32.rdp_enabled()
    env.sessions = win32.list_sessions()
    return env


def enable_rdp() -> str:
    """只打开远程桌面开关；不改 NLA、不碰防火墙、不开空密码。"""
    if not win32.is_admin():
        raise PermissionError("需要管理员权限")
    if win32.set_rdp_enabled(True):
        return "已启用远程桌面（fDenyTSConnections=0）"
    raise OSError("写入注册表失败")


def describe(env: Environment) -> list[str]:
    def mark(ok: bool) -> str:
        return "[ok]" if ok else "[--]"

    return [
        f"管理员      {mark(env.admin)}",
        f"系统        {env.windows}  (build {env.build})",
        f"termsrv     {env.termsrv or '读取失败'}",
        f"RDPWrap     {mark(env.installed)} {env.rdpwrap_dir}",
        f"INI 匹配    {mark(env.ini_ok)}",
        f"远程桌面    {mark(env.rdp_enabled)}",
        f"会话数      {len(env.sessions)}",
    ]
