"""本地账号管理：调用系统 net 命令，不引入 netapi32 绑定。"""

from __future__ import annotations

import secrets
import subprocess

NO_WINDOW = 0x08000000
RDP_GROUP = "Remote Desktop Users"
ADMIN_GROUP = "Administrators"


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", "cp936", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", "replace")


def _run(*args: str, stdin_text: str | None = None) -> tuple[int, str]:
    proc = subprocess.run(
        ["net", *args], capture_output=True, creationflags=NO_WINDOW,
        input=stdin_text.encode("ascii") if stdin_text else None,
    )
    return proc.returncode, _decode((proc.stdout or b"") + (proc.stderr or b""))


def list_users() -> list[str]:
    """解析 `net user` 的账户列表。"""
    code, text = _run("user")
    if code != 0:
        return []
    names: list[str] = []
    started = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if set(stripped) == {"-"}:
            started = True
            continue
        if not started:
            continue
        if "命令成功" in stripped or "successfully" in stripped.lower():
            break
        names.extend(part for part in stripped.split() if part)
    return names


def exists(name: str) -> bool:
    return any(user.lower() == name.lower() for user in list_users())


def generate_password() -> str:
    """14 位、只含安全字符。

    超过 14 位时 net user 会弹“要继续吗 (Y/N)”并且不吃管道输入，
    所以这里固定在 14 位（约 80 bit 熵，够用）。
    """
    return secrets.token_urlsafe(10)


def create(name: str, password: str, admin: bool = False) -> list[str]:
    """建号 + 加入远程桌面用户组；admin=True 时额外加入管理员组。"""
    notes: list[str] = []
    # 密码超过 14 字符时 net 会问“要继续吗 (Y/N)”，这里直接回答 Y
    code, text = _run("user", name, password, "/add", "/expires:never", stdin_text="Y\r\n")
    if code != 0:
        if "already exists" in text.lower() or "已存在" in text:
            notes.append(f"账户 {name} 已存在，跳过创建")
        else:
            raise OSError(text.strip())

    groups = [(RDP_GROUP, "远程桌面用户")]
    if admin:
        groups.append((ADMIN_GROUP, "管理员"))
    for group, label in groups:
        code, text = _run("localgroup", group, name, "/add")
        if code == 0:
            continue
        if "already a member" in text.lower() or "已经是" in text:
            continue
        if "1376" in text or "不存在" in text:
            # 家庭版没有「远程桌面用户」组，RDP 只放行管理员；
            # 退而加入管理员组，否则要么连不上（0x3），要么无法登录会话。
            code2, text2 = _run("localgroup", ADMIN_GROUP, name, "/add")
            if code2 == 0 or "already a member" in text2.lower() or "已经是" in text2:
                notes.append(f"系统缺少{label}组，已改为加入管理员组")
            else:
                notes.append(f"缺少{label}组，且加入管理员组失败：{text2.strip()}")
        else:
            notes.append(f"加入 {label} 组失败：{text.strip()}")
    return notes


def delete(name: str) -> None:
    code, text = _run("user", name, "/delete")
    if code != 0:
        raise OSError(text.strip())


def reset_password(name: str, password: str) -> None:
    code, text = _run("user", name, password, stdin_text="Y\r\n")
    if code != 0:
        raise OSError(text.strip())


def register_credential(host: str, user: str, password: str) -> bool:
    """把凭据写进当前用户的凭据库，供 mstsc 自动登录。"""
    proc = subprocess.run(
        ["cmdkey", f"/generic:TERMSRV/{host}", f"/user:{user}", f"/pass:{password}"],
        capture_output=True, creationflags=NO_WINDOW,
    )
    return proc.returncode == 0


def forget_credential(host: str) -> None:
    subprocess.run(
        ["cmdkey", f"/delete:TERMSRV/{host}"],
        capture_output=True, creationflags=NO_WINDOW,
    )
