"""路径、配置、日志与 DPAPI 密钥。

这一层不碰 Win32 会话 API，可以在普通权限下运行与单测。
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
from ctypes import wintypes as wt
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import ClassVar

APP = "RdpDeck"
DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080


def _data_dir_name() -> str:
    """配置/日志目录名。带 beta 的版本号用独立目录，与稳定版隔离，互不污染。

    只隔离 data_dir（配置/日志）；public_dir（运行库/agent/kvm）仍共用，
    因为两版原生 DLL 完全相同，且不会同时运行。

    2.0.0 起版本号不再含 beta，正式版目录是 RdpDeck；
    从测试版升级上来时由 migrate_legacy_data() 把配置搬过去。
    """
    try:
        from . import __version__
        if "beta" in str(__version__).lower():
            return APP + "Beta"
    except Exception:  # noqa: BLE001
        pass
    return APP


LEGACY_DATA_DIRS = (APP + "Beta",)


def migrate_legacy_data() -> str:
    """把测试版数据目录（RdpDeckBeta）里的配置/脚本迁到正式版目录。

    版本号去掉 beta 后目录名会从 RdpDeckBeta 变成 RdpDeck：不迁移的话，
    用户升级后会看到「子系统全没了」（配置还在旧目录里）。

    注意**不能**只看"目标文件是否存在"：用户以前跑过更早的开发版时，
    目标目录里会留一份很旧的 config.json，直接跳过会让他丢掉正在用的配置。
    所以按修改时间取较新的一份，覆盖前先备份；写入用临时文件 + os.replace
    保证原子性；迁移完成后把源文件改名，避免用户删掉新配置后旧配置"复活"。

    返回一段说明（空串 = 无需迁移）。
    """
    if os.environ.get("RDPDECK_HOME"):
        # 自定义数据目录：不去猜 ProgramData 里的旧目录（DPAPI 密码跨目录也解不开）
        return ""
    target = data_dir()
    target_cfg = target / "config.json"
    base = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    for name in LEGACY_DATA_DIRS:
        legacy = base / name
        source = legacy / "config.json"
        if not source.exists():
            continue

        if target_cfg.exists():
            try:
                newer = source.stat().st_mtime > target_cfg.stat().st_mtime
            except OSError:
                continue
            if not newer:
                return (f"检测到旧版数据目录 {legacy}，但当前配置更新，未迁移"
                        f"（旧的 config.json 仍在原处）")
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = target / f"config.json.bak-{stamp}"
            try:
                shutil.copy2(target_cfg, backup)
            except OSError as exc:
                return f"迁移前备份现有配置失败：{exc}（未做任何改动）"
        else:
            backup = None

        moved: list[str] = []
        tmp = target / "config.json.tmp"
        try:
            shutil.copy2(source, tmp)
            os.replace(tmp, target_cfg)          # 原子替换，避免读到半截 JSON
            moved.append("config.json")
        except OSError as exc:
            try:
                tmp.unlink()
            except OSError:
                pass
            return f"迁移配置失败：{exc}"

        scripts = legacy / "scripts"
        if scripts.is_dir() and not (target / "scripts").exists():
            try:
                shutil.copytree(scripts, target / "scripts")
                moved.append("scripts/")
            except OSError:
                pass

        # 源文件改名留痕：用户以后删掉新配置时，旧配置不会又"复活"
        try:
            source.rename(source.with_name(source.name + ".migrated"))
        except OSError:
            pass

        note = f"已从旧版数据目录迁移 {', '.join(moved)}：{legacy} → {target}"
        if backup is not None:
            note += f"（原配置已备份为 {backup.name}）"
        return note
    return ""


# ---------------------------------------------------------------- 路径

def _ensure(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_dir() -> Path:
    """配置与日志目录：优先 ProgramData，没有权限时退到 LocalAppData。

    带 beta 的版本号落在 RdpDeckBeta；2.0.0 起是 RdpDeck（见 _data_dir_name），
    升级时由 migrate_legacy_data() 把旧目录的配置搬过来。
    """
    custom = os.environ.get("RDPDECK_HOME")
    if custom:
        return _ensure(Path(custom))
    name = _data_dir_name()
    try:
        return _ensure(Path(os.environ.get("ProgramData", r"C:\ProgramData")) / name)
    except OSError:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return _ensure(Path(base) / name)


def public_dir() -> Path:
    """会话之间共享的目录：子系统账号也要能读写。"""
    base = os.environ.get("PUBLIC") or r"C:\Users\Public"
    return _ensure(Path(base) / APP)


def runtime_dir() -> Path:
    return _ensure(public_dir() / "runtime")


def kvm_dir() -> Path:
    return _ensure(public_dir() / "kvm")


def config_path() -> Path:
    return data_dir() / "config.json"


def log_path() -> Path:
    return data_dir() / "rdpdeck.log"


# ---------------------------------------------------------------- DPAPI

class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_crypt32.CryptProtectData.argtypes = [
    ctypes.POINTER(_BLOB), wt.LPCWSTR, ctypes.POINTER(_BLOB),
    ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB),
]
_crypt32.CryptProtectData.restype = wt.BOOL
_crypt32.CryptUnprotectData.argtypes = [
    ctypes.POINTER(_BLOB), ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(_BLOB),
    ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB),
]
_crypt32.CryptUnprotectData.restype = wt.BOOL
_kernel32.LocalFree.argtypes = [ctypes.c_void_p]
_kernel32.LocalFree.restype = ctypes.c_void_p

_ENTROPY = b"rdpdeck.v1"


def _blob(data: bytes) -> _BLOB:
    buf = ctypes.create_string_buffer(data, len(data))
    return _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))


def protect(text: str) -> str:
    """用当前用户的 DPAPI 加密，返回 base64。"""
    src = _blob(text.encode("utf-8"))
    entropy = _blob(_ENTROPY)
    out = _BLOB()
    if not _crypt32.CryptProtectData(
        ctypes.byref(src), "RdpDeck", ctypes.byref(entropy),
        None, None, 0, ctypes.byref(out),
    ):
        raise OSError(ctypes.get_last_error(), "CryptProtectData 失败")
    try:
        return base64.b64encode(ctypes.string_at(out.pbData, out.cbData)).decode("ascii")
    finally:
        _kernel32.LocalFree(out.pbData)


def unprotect(token: str) -> str:
    """解密 protect() 的结果；换用户或换机器会失败。"""
    raw = base64.b64decode(token)
    src = _blob(raw)
    entropy = _blob(_ENTROPY)
    out = _BLOB()
    if not _crypt32.CryptUnprotectData(
        ctypes.byref(src), None, ctypes.byref(entropy),
        None, None, 0, ctypes.byref(out),
    ):
        raise OSError(ctypes.get_last_error(), "CryptUnprotectData 失败")
    try:
        return ctypes.string_at(out.pbData, out.cbData).decode("utf-8")
    finally:
        _kernel32.LocalFree(out.pbData)


# ---------------------------------------------------------------- 日志

class Log:
    """带滚动的小日志器：超过 2MB 就换文件，最多保留 3 份。"""

    MAX_BYTES = 2 * 1024 * 1024
    KEEP = 3

    def __init__(self, path: Path | None = None, echo: bool = True):
        self.path = Path(path) if path else log_path()
        self.echo = echo

    def _rotate(self) -> None:
        try:
            if self.path.stat().st_size < self.MAX_BYTES:
                return
        except OSError:
            return
        for i in range(self.KEEP - 1, 0, -1):
            old = self.path.with_suffix(f".{i}.log")
            if old.exists():
                old.replace(self.path.with_suffix(f".{i + 1}.log"))
        self.path.replace(self.path.with_suffix(".1.log"))

    def write(self, level: str, message: str) -> None:
        line = f"{datetime.now():%Y-%m-%d %H:%M:%S} [{level:<5}] {message}"
        if self.echo:
            print(line, flush=True)
        try:
            self._rotate()
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def info(self, message: str) -> None:
        self.write("INFO", message)

    def ok(self, message: str) -> None:
        self.write("OK", message)

    def warn(self, message: str) -> None:
        self.write("WARN", message)

    def error(self, message: str) -> None:
        self.write("ERROR", message)


# ---------------------------------------------------------------- 配置

def is_subsystem_user(name: str) -> bool:
    """子系统账号一律是三位数字：001 / 002 / …。"""
    return len(name) == 3 and name.isascii() and name.isdigit()


def next_free_user(used: list[str]) -> str:
    taken = {u.lower() for u in used}
    for n in range(1, 1000):
        name = f"{n:03d}"
        if name not in taken:
            return name
    raise ValueError("001-999 已用尽")


def valid_timer(text: str) -> bool:
    """定时启动格式 HH:MM，空串表示关闭。"""
    if not text:
        return True
    try:
        hh, mm = text.split(":")
        return 0 <= int(hh) <= 23 and 0 <= int(mm) <= 59 and len(hh) == 2 and len(mm) == 2
    except (ValueError, AttributeError):
        return False


@dataclass
class Subsystem:
    id: int
    name: str
    user: str = ""
    enabled: bool = True
    exe: str = ""
    args: str = ""
    autostart: bool = False
    monitor: bool = True
    timer: str = ""
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    mute: bool = True
    mem_limit_mb: int = 0     # 0 = 不限制；>0 时给该子系统的进程树设提交上限
    watch_exe: str = "NRC-Win64-Shipping.exe"  # 登录后自动套上限的进程名
    password: str = ""          # DPAPI base64，空表示未设置
    host: str = ""              # 远程地址覆盖（空=按账号算 127.0.0.(2+n)）；测试沙盒时填 127.0.0.1:13389
    compact: bool = False       # 画面缩略显示（右侧显示状态信息）
    color_depth: int = 32       # 会话色深：32 质量好；16 服务端编码开销约减半

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Subsystem":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Config:
    # 最近一次 load() 的失败原因（空串 = 读取正常）。不是配置字段，不参与序列化；
    # 界面据此判断"要不要用读到的空配置替换现有列表"。
    load_error: ClassVar[str] = ""

    version: int = 1
    subsystems: list[Subsystem] = field(default_factory=list)
    hotkey: str = "F9"
    # 会话后端：native（原生子窗口，推荐）/ freerdp（覆盖窗口）/ activex / mstsc
    backend: str = "native"

    # 画面编码（2.0）：RDPGFX 加速通道 + H.264 解码，实测帧率 2-5 -> 26-29 fps
    gfx: bool = True
    avc: bool = True
    # 诊断：把 FreeRDP 自己的日志写到 C:\ProgramData\RdpDeck\freerdp.log
    rdp_log: bool = False
    # 释放鼠标后，点击是否仍会进入子系统（默认不进入，避免误操作）
    released_input: bool = False
    # 退出登录时是否注销会话。
    # False（默认）= 只断开，会话保留在服务端，下次登录接回同一会话。
    # 实测注销后新建会话会触发 Winlogon 崩溃，因此默认不注销。
    logoff_on_exit: bool = False
    # 关闭程序时是否注销会话（默认注销，避免关机提示其他用户正在使用）
    logoff_on_close: bool = True
    # 登录成功后是否自动接管鼠标。
    # False（默认）= 登录后处于"释放"态，必须按热键才接管（更安全，不会误点）。
    # True = 一连上就接管，光标立刻进入画面中心。
    capture_on_connect: bool = False
    # 界面主题：a = 浅色「墨蓝」（默认）；c = 深色「暗夜」。见 qtgui.THEMES。
    ui_theme: str = "a"

    # -- 查找 ---------------------------------------------------------

    def find(self, key: str | int) -> Subsystem | None:
        text = str(key).strip()
        for sub in self.subsystems:
            if text in (str(sub.id), sub.name, sub.user):
                return sub
        return None

    def next_id(self) -> int:
        return max((s.id for s in self.subsystems), default=0) + 1

    # -- 整理 ---------------------------------------------------------

    def normalize(self) -> bool:
        """补齐账号、去重、夹紧分辨率，返回是否有改动。"""
        changed = False
        used: list[str] = []
        for sub in self.subsystems:
            user = sub.user if is_subsystem_user(sub.user) else ""
            if not user or user.lower() in {u.lower() for u in used}:
                user = next_free_user(used)
                changed = True
            if sub.user != user:
                sub.user = user
                changed = True
            used.append(user)

            width = max(640, min(3840, int(sub.width or DEFAULT_WIDTH)))
            height = max(480, min(2160, int(sub.height or DEFAULT_HEIGHT)))
            if (width, height) != (sub.width, sub.height):
                sub.width, sub.height = width, height
                changed = True

            limit = int(sub.mem_limit_mb or 0)
            limit = max(0, min(131072, limit))
            if limit != sub.mem_limit_mb:
                sub.mem_limit_mb = limit
                changed = True

            if sub.exe:
                normalized = os.path.normpath(sub.exe)
                if normalized != sub.exe:
                    sub.exe = normalized
                    changed = True

            watch = (sub.watch_exe or "").strip()
            if not watch:
                watch = "NRC-Win64-Shipping.exe"
            if watch != sub.watch_exe:
                sub.watch_exe = watch
                changed = True

            if not valid_timer(sub.timer):
                sub.timer = ""
                changed = True
        if not str(self.hotkey or "").strip():
            self.hotkey = "F9"
            changed = True
        if self.backend not in ("native", "freerdp", "activex", "mstsc"):
            self.backend = "native"
            changed = True
        if self.ui_theme not in ("a", "c"):
            self.ui_theme = "a"
            changed = True
        return changed

    # -- 存取 ---------------------------------------------------------

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        target = Path(path) if path else config_path()
        cls.load_error = ""
        try:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            # 首次运行 / 用户删掉配置：这是正常空配置，不是"读盘失败"，
            # 否则界面会每 3 秒刷一条红色错误，而且后续 save 会被误拦。
            return cls()
        except (OSError, ValueError) as exc:
            # 记下失败原因：调用方据此决定"保留当前配置"而不是把手里的列表
            # 换成空配置（否则下一次 save 会把磁盘上的子系统整体清空）。
            cls.load_error = str(exc) or exc.__class__.__name__
            return cls()
        subs = [Subsystem.from_dict(item) for item in raw.get("subsystems", [])]
        cfg = cls(version=int(raw.get("version", 1)), subsystems=subs,
                  hotkey=str(raw.get("hotkey", "F9")),
                  backend=str(raw.get("backend", "native")),
                  gfx=bool(raw.get("gfx", True)),
                  avc=bool(raw.get("avc", True)),
                  rdp_log=bool(raw.get("rdp_log", False)),
                  released_input=bool(raw.get("released_input", False)),
                  logoff_on_exit=bool(raw.get("logoff_on_exit", False)),
                  logoff_on_close=bool(raw.get("logoff_on_close", True)),
                  capture_on_connect=bool(raw.get("capture_on_connect", False)),
                  ui_theme=str(raw.get("ui_theme", "a")))
        cfg.normalize()
        return cfg

    def save(self, path: Path | None = None) -> None:
        # 上一次读取失败时拒绝写入：调用方手里的很可能是空配置，
        # 一写就会把磁盘上的子系统与密码全部抹掉（"配置一夜清空"）。
        # 真要覆盖，用 RDPDECK_ALLOW_OVERWRITE=1 显式放行（例如手工修复后）。
        if Config.load_error and not os.environ.get("RDPDECK_ALLOW_OVERWRITE"):
            raise OSError(
                f"上一次读取配置失败（{Config.load_error}），"
                "为避免覆盖已有配置，本次写入已拒绝")
        target = Path(path) if path else config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        payload = json.dumps(
            {"version": self.version, "hotkey": self.hotkey, "backend": self.backend,
             "gfx": self.gfx, "avc": self.avc, "rdp_log": self.rdp_log,
             "released_input": self.released_input, "logoff_on_exit": self.logoff_on_exit,
                          "logoff_on_close": self.logoff_on_close,
             "capture_on_connect": self.capture_on_connect,
             "ui_theme": self.ui_theme,
             "subsystems": [s.to_dict() for s in self.subsystems]},
            ensure_ascii=False,
            indent=2,
        )
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)
