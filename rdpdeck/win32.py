"""Win32 绑定：会话、进程、令牌、窗口、版本、GDI 截图。

全部用 ctypes，不依赖 pywin32。函数失败时返回 None / 空列表，不抛栈。
"""

from __future__ import annotations

import ctypes
import struct
import threading
import time
import zlib
from ctypes import wintypes as wt
from pathlib import Path

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
version = ctypes.WinDLL("version", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)

WCHAR = ctypes.c_wchar
INVALID_HANDLE = 0xFFFFFFFFFFFFFFFF


def wide(text: str) -> str:
    return text


def is_admin() -> bool:
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def _bad(handle) -> bool:
    return handle in (None, 0, INVALID_HANDLE)


# ---------------------------------------------------------------- 会话

class _WTS_SESSION_INFO(ctypes.Structure):
    _fields_ = [
        ("SessionId", wt.DWORD),
        ("pWinStationName", wt.LPWSTR),
        ("State", ctypes.c_int),
    ]


wtsapi32.WTSEnumerateSessionsW.argtypes = [
    wt.HANDLE, wt.DWORD, wt.DWORD,
    ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFO)), ctypes.POINTER(wt.DWORD),
]
wtsapi32.WTSEnumerateSessionsW.restype = wt.BOOL
wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
wtsapi32.WTSQuerySessionInformationW.argtypes = [
    wt.HANDLE, wt.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.DWORD),
]
wtsapi32.WTSQuerySessionInformationW.restype = wt.BOOL
wtsapi32.WTSLogoffSession.argtypes = [wt.HANDLE, wt.DWORD, wt.BOOL]
wtsapi32.WTSLogoffSession.restype = wt.BOOL

WTS_CURRENT_SERVER = None
WTSUserName = 5
WTS_STATES = {
    0: "活动", 1: "已连接", 2: "查询中", 3: "影子", 4: "断开",
    5: "空闲", 6: "监听", 7: "重置", 8: "关闭", 9: "初始化",
}


def _session_user(session_id: int) -> str:
    buf = ctypes.c_void_p()
    length = wt.DWORD()
    ok = wtsapi32.WTSQuerySessionInformationW(
        WTS_CURRENT_SERVER, session_id, WTSUserName, ctypes.byref(buf), ctypes.byref(length)
    )
    if not ok or not buf.value:
        return ""
    try:
        return ctypes.wstring_at(buf.value)
    finally:
        wtsapi32.WTSFreeMemory(buf)


def list_sessions() -> list[dict]:
    ptr = ctypes.POINTER(_WTS_SESSION_INFO)()
    count = wt.DWORD()
    ok = wtsapi32.WTSEnumerateSessionsW(
        WTS_CURRENT_SERVER, 0, 1, ctypes.byref(ptr), ctypes.byref(count)
    )
    if not ok:
        return []
    out: list[dict] = []
    try:
        for i in range(count.value):
            item = ptr[i]
            out.append({
                "id": int(item.SessionId),
                "user": _session_user(item.SessionId),
                "state": WTS_STATES.get(item.State, "未知"),
                "active": item.State == 0,
            })
    finally:
        wtsapi32.WTSFreeMemory(ctypes.cast(ptr, ctypes.c_void_p))
    return out


def current_session() -> int:
    sid = wt.DWORD()
    kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(sid))
    return int(sid.value)


def session_of_pid(pid: int) -> int | None:
    sid = wt.DWORD()
    if not kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
        return None
    return int(sid.value)


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


psapi = ctypes.WinDLL("psapi", use_last_error=True)
psapi.GetProcessMemoryInfo.argtypes = [
    wt.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wt.DWORD
]
psapi.GetProcessMemoryInfo.restype = wt.BOOL


def process_memory(pid: int) -> dict:
    """读进程内存占用（MB）。返回 {} 表示读不到（进程已退出或没权限）。"""
    if not pid:
        return {}
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if _bad(handle):
        return {}
    try:
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters),
                                          ctypes.sizeof(counters)):
            return {}
        return {
            "working_set_mb": counters.WorkingSetSize / (1024 * 1024),
            "private_mb": counters.PagefileUsage / (1024 * 1024),
        }
    finally:
        kernel32.CloseHandle(handle)


def logoff_session(session_id: int, wait: bool = False) -> bool:
    """注销会话。用 WTS API，不依赖系统里可能缺失的 logoff.exe。

    wait=True 会等注销真正完成再返回。实测必须这样：
    异步注销后立刻发起新连接，会让 winlogon 在残留状态上崩溃，
    表现为该账号后续所有连接都激活超时（只能重启系统恢复）。
    """
    return bool(wtsapi32.WTSLogoffSession(WTS_CURRENT_SERVER, session_id, wait))


# ---------------------------------------------------------------- 进程

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG), ("dwFlags", wt.DWORD),
        ("szExeFile", WCHAR * 260),
    ]


kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wt.BOOL
kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wt.BOOL
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [
    wt.HANDLE, wt.DWORD, ctypes.c_wchar_p, ctypes.POINTER(wt.DWORD)
]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
kernel32.GetExitCodeProcess.restype = wt.BOOL
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.GetCurrentProcessId.argtypes = []
kernel32.GetCurrentProcessId.restype = wt.DWORD


def _snapshot() -> list[PROCESSENTRY32W]:
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if _bad(snap):
        return []
    items: list[PROCESSENTRY32W] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            items.append(entry)
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return items


def image_path(pid: int) -> str | None:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if _bad(handle):
        return None
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        kernel32.CloseHandle(handle)


def close_window_gracefully(pid: int, timeout: float = 8.0) -> bool:
    """礼貌关闭一个 RDP 客户端进程。

    **强杀 RDP 客户端会把主机 termsrv 推进 wedge 状态（只能重启恢复）**，
    所以一律先发 WM_CLOSE 让它自己退；只有超时才允许调用方走强杀兜底。
    返回 True 表示进程在 timeout 内退出了。
    """
    if not pid or not pid_exists(pid):
        return True
    targets = [w["hwnd"] for w in windows_of(pid, 0, visible_only=False)]
    for hwnd in targets:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)      # WM_CLOSE
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_exists(pid):
            return True
        time.sleep(0.2)
    # 再补一次（有些客户端第一次忽略）
    for hwnd in [w["hwnd"] for w in windows_of(pid, 0, visible_only=False)]:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not pid_exists(pid):
            return True
        time.sleep(0.2)
    return not pid_exists(pid)


def pid_exists(pid: int) -> bool:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if _bad(handle):
        return False
    try:
        code = wt.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def find_in_session(exe: str, session_id: int) -> int | None:
    """在指定会话里按完整路径找进程。"""
    target = str(Path(exe)).lower()
    for entry in _snapshot():
        pid = int(entry.th32ProcessID)
        if pid == 0:
            continue
        if session_of_pid(pid) != session_id:
            continue
        path = image_path(pid)
        if path and path.lower() == target:
            return pid
    return None


def find_by_name(name: str) -> list[int]:
    want = name.lower()
    return [
        int(e.th32ProcessID) for e in _snapshot()
        if e.szExeFile.lower() == want and int(e.th32ProcessID) != 0
    ]


def wait_pid(predicate, timeout: float = 10.0, interval: float = 0.25):
    """轮询 predicate() 直到返回非 None 或超时。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None


# ---------------------------------------------------------------- 令牌启动

TOKEN_ASSIGN_PRIMARY = 0x0001
TOKEN_DUPLICATE = 0x0002
TOKEN_QUERY = 0x0008
TOKEN_ALL_ACCESS = 0xF01FF
PROCESS_QUERY_INFORMATION = 0x0400
SECURITY_IMPERSONATION = 2
TOKEN_PRIMARY = 1
CREATE_UNICODE_ENVIRONMENT = 0x00000400
SE_PRIVILEGE_ENABLED = 0x00000002


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR), ("dwX", wt.DWORD), ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD), ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD), ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wt.HANDLE), ("hStdOutput", wt.HANDLE), ("hStdError", wt.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE), ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD),
    ]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wt.DWORD), ("HighPart", wt.LONG)]


class LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", LUID), ("Attributes", wt.DWORD)]


class TOKEN_PRIVILEGES(ctypes.Structure):
    _fields_ = [("PrivilegeCount", wt.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]


advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
advapi32.OpenProcessToken.restype = wt.BOOL
advapi32.DuplicateTokenEx.argtypes = [
    wt.HANDLE, wt.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
    ctypes.POINTER(wt.HANDLE),
]
advapi32.DuplicateTokenEx.restype = wt.BOOL
userenv.CreateEnvironmentBlock.argtypes = [
    ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.BOOL
]
userenv.CreateEnvironmentBlock.restype = wt.BOOL
userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
advapi32.AdjustTokenPrivileges.argtypes = [
    wt.HANDLE, wt.BOOL, ctypes.POINTER(TOKEN_PRIVILEGES), wt.DWORD,
    ctypes.c_void_p, ctypes.c_void_p,
]
advapi32.AdjustTokenPrivileges.restype = wt.BOOL
advapi32.LookupPrivilegeValueW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.POINTER(LUID)]
advapi32.LookupPrivilegeValueW.restype = wt.BOOL
advapi32.CreateProcessAsUserW.argtypes = [
    wt.HANDLE, wt.LPCWSTR, wt.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
    wt.BOOL, wt.DWORD, ctypes.c_void_p, wt.LPCWSTR,
    ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
]
advapi32.CreateProcessAsUserW.restype = wt.BOOL
advapi32.CreateProcessWithTokenW.argtypes = [
    wt.HANDLE, wt.DWORD, wt.LPCWSTR, wt.LPWSTR, wt.DWORD, ctypes.c_void_p,
    wt.LPCWSTR, ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
]
advapi32.CreateProcessWithTokenW.restype = wt.BOOL


def enable_privilege(name: str) -> bool:
    token = wt.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY | 0x0020, ctypes.byref(token)
    ):
        return False
    try:
        luid = LUID()
        if not advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
            return False
        privs = TOKEN_PRIVILEGES()
        privs.PrivilegeCount = 1
        privs.Privileges[0].Luid = luid
        privs.Privileges[0].Attributes = SE_PRIVILEGE_ENABLED
        advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(privs), 0, None, None)
        return ctypes.get_last_error() == 0
    finally:
        kernel32.CloseHandle(token)


def launch_token(exe: str, args: str, session_id: int, cwd: str | None = None) -> int | None:
    """用目标会话里 explorer.exe 的令牌启动进程。调用方需要管理员权限。"""
    explorer = None
    for entry in _snapshot():
        if entry.szExeFile.lower() != "explorer.exe":
            continue
        pid = int(entry.th32ProcessID)
        if session_of_pid(pid) == session_id:
            explorer = pid
            break
    if explorer is None:
        return None

    for priv in ("SeDebugPrivilege", "SeAssignPrimaryTokenPrivilege",
                 "SeIncreaseQuotaPrivilege", "SeImpersonatePrivilege"):
        enable_privilege(priv)

    process = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, explorer)
    if _bad(process):
        return None
    token = None
    primary = None
    env = ctypes.c_void_p()
    try:
        token = wt.HANDLE()
        if not advapi32.OpenProcessToken(
            process, TOKEN_DUPLICATE | TOKEN_QUERY | TOKEN_ASSIGN_PRIMARY, ctypes.byref(token)
        ):
            return None
        primary = wt.HANDLE()
        if not advapi32.DuplicateTokenEx(
            token, TOKEN_ALL_ACCESS, None, SECURITY_IMPERSONATION, TOKEN_PRIMARY,
            ctypes.byref(primary),
        ):
            return None
        userenv.CreateEnvironmentBlock(ctypes.byref(env), primary, False)

        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(STARTUPINFOW)
        si.lpDesktop = "winsta0\\default"
        pi = PROCESS_INFORMATION()
        cmdline = ctypes.create_unicode_buffer(f'"{exe}" {args}'.strip())
        workdir = cwd or str(Path(exe).parent)

        ok = advapi32.CreateProcessAsUserW(
            primary, exe, cmdline, None, None, False, CREATE_UNICODE_ENVIRONMENT,
            env.value, workdir, ctypes.byref(si), ctypes.byref(pi),
        )
        if not ok:
            ok = advapi32.CreateProcessWithTokenW(
                primary, 0, exe, cmdline, CREATE_UNICODE_ENVIRONMENT,
                env.value, workdir, ctypes.byref(si), ctypes.byref(pi),
            )
        if not ok:
            return None
        kernel32.CloseHandle(pi.hThread)
        pid = int(pi.dwProcessId)
        kernel32.CloseHandle(pi.hProcess)
        return pid
    finally:
        if env.value:
            userenv.DestroyEnvironmentBlock(env)
        if primary is not None:
            kernel32.CloseHandle(primary)
        if token is not None:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(process)


# ---------------------------------------------------------------- Job Object（内存上限）

JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
kernel32.CreateJobObjectW.restype = wt.HANDLE
kernel32.SetInformationJobObject.argtypes = [
    wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD
]
kernel32.SetInformationJobObject.restype = wt.BOOL
kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
kernel32.AssignProcessToJobObject.restype = wt.BOOL


def create_memory_job(limit_mb: int):
    """建一个带提交上限的 Job。返回句柄；调用方必须一直持有，否则限制失效。"""
    job = kernel32.CreateJobObjectW(None, None)
    if _bad(job):
        return None
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_JOB_MEMORY
    )
    limit = int(limit_mb) * 1024 * 1024
    info.ProcessMemoryLimit = limit
    info.JobMemoryLimit = limit
    if not kernel32.SetInformationJobObject(
        job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info), ctypes.sizeof(info),
    ):
        kernel32.CloseHandle(job)
        return None
    return job


def assign_process_to_job(job, pid: int) -> bool:
    handle = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    if _bad(handle):
        return False
    try:
        return bool(kernel32.AssignProcessToJobObject(job, handle))
    finally:
        kernel32.CloseHandle(handle)


kernel32.IsProcessInJob.argtypes = [wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.BOOL)]
kernel32.IsProcessInJob.restype = wt.BOOL


def process_in_job(job, pid: int) -> bool:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if _bad(handle):
        return False
    try:
        result = wt.BOOL(0)
        if not kernel32.IsProcessInJob(handle, job, ctypes.byref(result)):
            return False
        return bool(result.value)
    finally:
        kernel32.CloseHandle(handle)


# ---------------------------------------------------------------- 窗口

GWL_EXSTYLE = -20
GWL_STYLE = -16
SW_SHOWNOACTIVATE = 4
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SW_SHOWNA = 8
SW_RESTORE = 9
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010

WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.EnumWindows.restype = wt.BOOL
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsWindowVisible.restype = wt.BOOL
user32.IsIconic.argtypes = [wt.HWND]
user32.IsIconic.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.SetWindowPos.argtypes = [
    wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT
]
user32.SetWindowPos.restype = wt.BOOL
user32.GetWindowTextW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
gdi32.GetDeviceCaps.argtypes = [wt.HDC, ctypes.c_int]
gdi32.GetDeviceCaps.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindowRect.restype = wt.BOOL
user32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
user32.SetWindowTextW.restype = wt.BOOL
user32.EnumChildWindows.argtypes = [wt.HWND, WNDENUMPROC, wt.LPARAM]
user32.EnumChildWindows.restype = wt.BOOL
user32.GetClassNameW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wt.HWND

try:
    _get_style = user32.GetWindowLongPtrW
    _set_style = user32.SetWindowLongPtrW
    _get_style.argtypes = [wt.HWND, ctypes.c_int]
    _get_style.restype = ctypes.c_ssize_t
    _set_style.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
    _set_style.restype = ctypes.c_ssize_t
except AttributeError:  # 32 位
    _get_style = user32.GetWindowLongW
    _set_style = user32.SetWindowLongW
    _get_style.argtypes = [wt.HWND, ctypes.c_int]
    _get_style.restype = ctypes.c_long
    _set_style.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_long]
    _set_style.restype = ctypes.c_long


class WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("showCmd", ctypes.c_uint),
        ("ptMinPosition", wt.POINT),
        ("ptMaxPosition", wt.POINT),
        ("rcNormalPosition", wt.RECT),
    ]


user32.GetWindowPlacement.argtypes = [wt.HWND, ctypes.POINTER(WINDOWPLACEMENT)]
user32.GetWindowPlacement.restype = wt.BOOL


def main_window(pid: int) -> int:
    """挑出进程的主窗口：按还原尺寸过滤小辅助窗口，取面积最大的那个。"""
    items = windows_of(pid, 0)
    if not items:
        return 0
    best = 0
    best_area = 0
    for item in items:
        placement = WINDOWPLACEMENT()
        placement.length = ctypes.sizeof(WINDOWPLACEMENT)
        if not user32.GetWindowPlacement(item["hwnd"], ctypes.byref(placement)):
            continue
        width = placement.rcNormalPosition.right - placement.rcNormalPosition.left
        height = placement.rcNormalPosition.bottom - placement.rcNormalPosition.top
        if width < 400:
            continue
        area = width * height
        if area > best_area:
            best = item["hwnd"]
            best_area = area
    return best or items[0]["hwnd"]


def window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if not hwnd:
        return None
    rect = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


WS_CHILD = 0x40000000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_SYSMENU = 0x00080000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_FRAMECHANGED = 0x0020

user32.SetParent.argtypes = [wt.HWND, wt.HWND]
user32.SetParent.restype = wt.HWND
user32.GetParent.argtypes = [wt.HWND]
user32.GetParent.restype = wt.HWND


def attach_window(hwnd: int, parent: int) -> bool:
    """把外部窗口嵌进 parent（Tk 控件的 HWND），去掉标题栏和边框。"""
    if not hwnd or not parent:
        return False
    user32.SetParent(hwnd, parent)
    style = _get_style(hwnd, GWL_STYLE)
    style = (style & ~(WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX))
    style |= WS_CHILD
    _set_style(hwnd, GWL_STYLE, style)
    user32.ShowWindow(hwnd, SW_SHOWNA)
    client = wt.RECT()
    user32.GetClientRect(parent, ctypes.byref(client))
    user32.SetWindowPos(hwnd, None, 0, 0, max(1, client.right), max(1, client.bottom),
                        0x0040 | SWP_FRAMECHANGED | SWP_NOZORDER)
    return user32.GetParent(hwnd) == parent


def detach_window(hwnd: int) -> bool:
    if not hwnd:
        return False
    style = _get_style(hwnd, GWL_STYLE)
    style &= ~WS_CHILD
    style |= WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
    _set_style(hwnd, GWL_STYLE, style)
    user32.SetParent(hwnd, None)
    user32.ShowWindow(hwnd, SW_SHOWNA)
    user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                        0x0040 | SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER)
    return not bool(_get_style(hwnd, GWL_STYLE) & WS_CHILD)


def resize_child(hwnd: int, width: int, height: int) -> bool:
    if not hwnd:
        return False
    return bool(user32.SetWindowPos(hwnd, None, 0, 0, max(1, width), max(1, height),
                                    SWP_NOZORDER | SWP_FRAMECHANGED))


GWL_HWNDPARENT = -8
HWND_TOP = 0
WS_POPUP = 0x80000000
WS_OVERLAPPEDWINDOW = 0x00CF0000


GA_ROOT = 2

user32.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
user32.GetAncestor.restype = wt.HWND


def top_level(hwnd: int) -> int:
    """取窗口的顶层祖先（Tk 的 winfo_id 返回的是子窗口，不能直接当 owner）。"""
    if not hwnd:
        return 0
    return user32.GetAncestor(hwnd, GA_ROOT) or hwnd


user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL


def is_window(hwnd: int) -> bool:
    return bool(hwnd) and bool(user32.IsWindow(hwnd))


def raise_overlay(hwnd: int) -> bool:
    if not hwnd:
        return False
    return bool(user32.SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0,
                                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))


def reset_window(hwnd: int) -> bool:
    """把窗口恢复成普通顶层窗口（清理上一次嵌入留下的 owner/样式）。"""
    if not hwnd:
        return False
    user32.SetParent(hwnd, None)
    style = _get_style(hwnd, GWL_STYLE)
    style &= ~(WS_CHILD | WS_POPUP)
    style |= WS_OVERLAPPEDWINDOW
    _set_style(hwnd, GWL_STYLE, style)
    _set_style(hwnd, GWL_HWNDPARENT, 0)
    user32.ShowWindow(hwnd, SW_SHOWNA)
    return True


def make_overlay(hwnd: int, owner: int, x: int, y: int, width: int, height: int) -> bool:
    """无边框置顶窗口：视觉上嵌进主界面，但仍是顶层窗口，鼠标/键盘输入正常。"""
    if not hwnd or not owner:
        return False
    style = _get_style(hwnd, GWL_STYLE)
    style &= ~(WS_CHILD | WS_CAPTION | WS_THICKFRAME | WS_SYSMENU
               | WS_MINIMIZEBOX | WS_MAXIMIZEBOX)
    style |= WS_POPUP
    _set_style(hwnd, GWL_STYLE, style)
    user32.SetParent(hwnd, None)  # 先脱离任何父窗口，再设置 owner
    _set_style(hwnd, GWL_HWNDPARENT, owner)
    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    return bool(user32.SetWindowPos(hwnd, HWND_TOP, int(x), int(y), max(1, int(width)),
                                    max(1, int(height)), SWP_NOACTIVATE | SWP_FRAMECHANGED))


def place_overlay(hwnd: int, x: int, y: int, width: int, height: int) -> bool:
    if not hwnd:
        return False
    return bool(user32.SetWindowPos(hwnd, None, int(x), int(y), max(1, int(width)),
                                    max(1, int(height)), SWP_NOACTIVATE | SWP_NOZORDER))


def restore_overlay(hwnd: int) -> bool:
    if not hwnd:
        return False
    style = _get_style(hwnd, GWL_STYLE)
    style &= ~WS_POPUP
    style |= WS_OVERLAPPEDWINDOW
    _set_style(hwnd, GWL_STYLE, style)
    _set_style(hwnd, GWL_HWNDPARENT, 0)
    user32.ShowWindow(hwnd, SW_SHOWNA)
    return True


def accept_rdp_warning(pid: int) -> bool:
    """点掉未签名 .rdp 的「未知的远程连接」警告：点「连接」。"""
    clicked = False
    for win in windows_of(pid, 0):
        if _class_name(win["hwnd"]) != "#32770":
            continue
        buttons: list[tuple[int, str]] = []

        @WNDENUMPROC
        def collect(hwnd, _lparam):
            buttons.append((hwnd, _title_of(hwnd)))
            return True

        user32.EnumChildWindows(win["hwnd"], collect, 0)
        for hwnd, text in buttons:
            if (text.startswith("连接") or text.startswith("Connect")
                    or user32.GetDlgCtrlID(hwnd) == 1):
                user32.SendMessageW(hwnd, BM_CLICK, 0, 0)
                clicked = True
                break
    return clicked


_user32_text = ctypes.WinDLL("user32")
_user32_text.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, ctypes.c_wchar_p]
_user32_text.SendMessageW.restype = ctypes.c_ssize_t


def _all_top_windows() -> list[int]:
    result: list[int] = []

    @WNDENUMPROC
    def collect(hwnd, _lparam):
        result.append(hwnd)
        return True

    user32.EnumWindows(collect, 0)
    return result


def _fill_dialog(hwnd: int, password: str) -> bool:
    edits: list[int] = []
    buttons: list[tuple[int, str, int]] = []

    @WNDENUMPROC
    def collect(h, _lparam):
        cls = _class_name(h)
        if cls == "Edit":
            edits.append(h)
        elif cls == "Button":
            buttons.append((h, _title_of(h), user32.GetDlgCtrlID(h)))
        return True

    user32.EnumChildWindows(hwnd, collect, 0)
    password_edit = 0
    for h in edits:
        if _get_style(h, GWL_STYLE) & 0x20:  # ES_PASSWORD
            password_edit = h
            break
    if not password_edit and edits:
        password_edit = edits[-1]
    if not password_edit:
        return False
    _user32_text.SendMessageW(password_edit, 0x000C, 0, password)  # WM_SETTEXT
    target = 0
    for h, text, ctrl in buttons:
        if ctrl == 1 or text.startswith("确定") or text.startswith("OK"):
            target = h
            break
    if not target and buttons:
        target = buttons[0][0]
    if target:
        user32.SendMessageW(target, BM_CLICK, 0, 0)
        return True
    return False


def fill_credential_dialog(pid: int, password: str) -> bool:
    """自动填 RDP 客户端的登录框；pid=0 时按标题全局找（对话框可能属于别的进程）。"""
    if pid:
        for win in windows_of(pid, 0, visible_only=False):
            if _class_name(win["hwnd"]) == "#32770" and _fill_dialog(win["hwnd"], password):
                return True
        return False
    for hwnd in _all_top_windows():
        if _class_name(hwnd) != "#32770":
            continue
        title = _title_of(hwnd)
        if ("安全" in title or "Security" in title or "凭据" in title
                or "credential" in title.lower()):
            if _fill_dialog(hwnd, password):
                return True
    return False


# ---------------------------------------------------------------- 键盘输入（Unicode）

KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
        ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUTUNION)]


user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
user32.SendInput.restype = wt.UINT


def _send_key_input(vk: int = 0, scan: int = 0, flags: int = 0) -> None:
    item = _INPUT()
    item.type = INPUT_KEYBOARD
    item.union.ki = _KEYBDINPUT(vk, scan, flags, 0, 0)
    user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(_INPUT))


kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wt.DWORD
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.AttachThreadInput.restype = wt.BOOL
user32.SetFocus.argtypes = [wt.HWND]
user32.SetFocus.restype = wt.HWND


def type_password_in_security_dialog(password: str) -> bool:
    """Windows 11 的凭据框是 Xaml Host，没有 Edit 控件：抢焦点后直接键入密码。"""
    target = 0
    for hwnd in _all_top_windows():
        if not user32.IsWindowVisible(hwnd):
            continue
        cls = _class_name(hwnd)
        title = _title_of(hwnd)
        if cls == "Credential Dialog Xaml Host" or ("Windows" in title and "安全" in title):
            target = hwnd
            break
    if not target:
        return False
    our_tid = kernel32.GetCurrentThreadId()
    target_tid = user32.GetWindowThreadProcessId(target, None)
    attached = bool(user32.AttachThreadInput(our_tid, target_tid, True))
    try:
        user32.SetForegroundWindow(target)
        user32.SetFocus(target)
        time.sleep(0.35)
        for ch in password:
            _send_key_input(0, ord(ch), KEYEVENTF_UNICODE)
            _send_key_input(0, ord(ch), KEYEVENTF_UNICODE | 0x0002)
            time.sleep(0.01)
        _send_key_input(0x0D, 0, 0)
        time.sleep(0.03)
        _send_key_input(0x0D, 0, 0x0002)
    finally:
        if attached:
            user32.AttachThreadInput(our_tid, target_tid, False)
    return True


def _physical_keyboard():
    """返回 (dll, ctx, device)：Interception 里的物理键盘。"""
    dll = ctypes.WinDLL(INTERCEPTION_DLL)
    dll.interception_create_context.restype = ctypes.c_void_p
    dll.interception_create_context.argtypes = []
    dll.interception_get_hardware_id.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint
    ]
    dll.interception_get_hardware_id.restype = ctypes.c_uint
    dll.interception_send.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_KeyStroke), ctypes.c_uint
    ]
    dll.interception_send.restype = ctypes.c_int
    ctx = dll.interception_create_context()
    if not ctx:
        return None
    buffer = ctypes.create_unicode_buffer(512)
    for dev in range(1, 11):
        size = dll.interception_get_hardware_id(ctx, dev, buffer, 512)
        if size and buffer.value.upper().startswith("HID"):
            return dll, ctx, dev
    return None


def _scan_key(dll, ctx, dev, scan: int, up: bool = False, extended: bool = False) -> None:
    state = (0x0001 if up else 0) | (0x0002 if extended else 0)
    stroke = _KeyStroke(scan, state, 0)
    dll.interception_send(ctx, dev, ctypes.byref(stroke), 1)


_CHAR_VK = {}
for _c in "abcdefghijklmnopqrstuvwxyz":
    _CHAR_VK[_c] = ord(_c.upper())
for _c in "0123456789":
    _CHAR_VK[_c] = ord(_c)
_CHAR_VK.update({"-": 0xBD, "_": 0xBD, ".": 0xBE, " ": 0x20, "/": 0xBF})


def security_dialog_present() -> bool:
    """Windows 11 的受保护凭据框（Xaml Host）是否可见。"""
    for hwnd in _all_top_windows():
        if user32.IsWindowVisible(hwnd) and _class_name(hwnd) == "Credential Dialog Xaml Host":
            return True
    return False


user32.AllowSetForegroundWindow.argtypes = [wt.DWORD]
user32.AllowSetForegroundWindow.restype = wt.BOOL
ASFW_ANY = 0xFFFFFFFF


def allow_set_foreground() -> bool:
    """让当前进程（前台时）许可其他进程抢前台，避免凭据框抢不到焦点。"""
    return bool(user32.AllowSetForegroundWindow(ASFW_ANY))


def focus_window(hwnd: int) -> bool:
    """把窗口抢到前台（跨进程用 AttachThreadInput，否则 SetForegroundWindow 会被拒）。"""
    user32.SetForegroundWindow(hwnd)
    if user32.GetForegroundWindow() == hwnd:
        return True
    our_tid = kernel32.GetCurrentThreadId()
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)
    attached = bool(user32.AttachThreadInput(our_tid, target_tid, True))
    try:
        user32.SetForegroundWindow(hwnd)
        user32.SetFocus(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(our_tid, target_tid, False)
    return user32.GetForegroundWindow() == hwnd


def submit_password_to_dialog(password: str) -> bool:
    """把密码注入到 Windows 11 的受保护凭据框。

    凭据框（Credential Dialog Xaml Host）是高完整性窗口：
    WM_SETTEXT 无效、UI Automation 看不到、SendInput 被 UIPI 拦截。
    驱动级注入走硬件路径，不受 UIPI 限制，实测可用。
    """
    target = 0
    for hwnd in _all_top_windows():
        if user32.IsWindowVisible(hwnd) and _class_name(hwnd) == "Credential Dialog Xaml Host":
            target = hwnd
            break
    if not target:
        return False
    if not focus_window(target):
        return False
    time.sleep(0.3)
    return type_text_interception(password, force=True)


def type_text_interception(text: str, force: bool = False) -> bool:
    """用物理键盘注入文本（用于受保护的凭据框）。

    凭据框是高完整性窗口，SendInput 会被 UIPI 拦掉；驱动级注入走硬件路径，
    不受 UIPI 限制。force=True 时不检查前台窗口。
    """
    fg = user32.GetForegroundWindow()
    if not force and _class_name(fg) != "Credential Dialog Xaml Host":
        return False
    handle = _physical_keyboard()
    if handle is None:
        return False
    dll, ctx, dev = handle
    shift_scan = user32.MapVirtualKeyW(0x10, 0)
    for ch in text:
        lower = ch.lower()
        vk = _CHAR_VK.get(lower)
        if vk is None:
            continue
        needs_shift = ch.isupper() or ch == "_"
        scan = user32.MapVirtualKeyW(vk, 0)
        if needs_shift:
            _scan_key(dll, ctx, dev, shift_scan)
        _scan_key(dll, ctx, dev, scan)
        _scan_key(dll, ctx, dev, scan, up=True)
        if needs_shift:
            _scan_key(dll, ctx, dev, shift_scan, up=True)
        time.sleep(0.03)
    enter_scan = user32.MapVirtualKeyW(0x0D, 0)
    _scan_key(dll, ctx, dev, enter_scan)
    _scan_key(dll, ctx, dev, enter_scan, up=True)
    return True


def windows_of(pid: int, min_width: int = 0, visible_only: bool = True) -> list[dict]:
    found: list[dict] = []

    @WNDENUMPROC
    def callback(hwnd, _lparam):
        owner = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid:
            return True
        if visible_only and not user32.IsWindowVisible(hwnd):
            return True
        rect = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width = rect.right - rect.left
        if width >= min_width:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            found.append({"hwnd": hwnd, "title": buf.value, "width": width})
        return True

    user32.EnumWindows(callback, 0)
    return found


def park(pid: int) -> int:
    """把窗口移出屏幕并去掉任务栏按钮，不做最小化（最小化会停 RDP 刷新）。"""
    count = 0
    for item in windows_of(pid, 0):
        hwnd = item["hwnd"]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.ShowWindow(hwnd, SW_SHOWNA)
        user32.SetWindowPos(hwnd, None, -10000, 0, 0, 0,
                            0x0040 | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        style = _get_style(hwnd, GWL_EXSTYLE)
        want = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if want != style:
            user32.ShowWindow(hwnd, 0)  # SW_HIDE
            _set_style(hwnd, GWL_EXSTYLE, want)
            user32.ShowWindow(hwnd, SW_SHOWNA)
            user32.SetWindowPos(hwnd, None, -10000, 0, 0, 0,
                                0x0040 | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        count += 1
    return count


def show(pid: int, width: int, height: int, title: str) -> bool:
    """把停放/最小化的主窗口摆回屏幕并置前。"""
    items = windows_of(pid, 0)
    if not items:
        return False
    # 最小化时 GetWindowRect 返回 -32000、宽度失真，所以不能按宽度过滤
    hwnd = items[0]["hwnd"]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.2)
    style = _get_style(hwnd, GWL_EXSTYLE)
    if style & WS_EX_TOOLWINDOW:
        _set_style(hwnd, GWL_EXSTYLE, style & ~WS_EX_TOOLWINDOW)
    user32.ShowWindow(hwnd, SW_SHOWNA)
    moved = user32.SetWindowPos(hwnd, None, 24, 24, width, height,
                                0x0040 | 0x0020)  # SWP_SHOWWINDOW | SWP_FRAMECHANGED
    user32.SetWindowTextW(hwnd, title)
    user32.SetForegroundWindow(hwnd)
    return bool(moved)


BM_CLICK = 0x00F5
BM_GETCHECK = 0x00F0


def _class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, buf, 64)
    return buf.value


def _title_of(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def foreground_window() -> dict:
    """当前会话的前台窗口信息（标题/类名/进程）。必须在该会话内调用。

    没有前台窗口（例如桌面为空或锁屏）时 hwnd=0，其余字段为空。
    """
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return {"hwnd": 0, "title": "", "class": "", "pid": 0, "process": ""}
    owner = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
    path = image_path(int(owner.value)) or ""
    return {
        "hwnd": int(hwnd),
        "title": _title_of(hwnd),
        "class": _class_name(hwnd),
        "pid": int(owner.value),
        "process": Path(path).name if path else "",
    }


def accept_security_dialog(pid: int) -> bool:
    """自动确认 mstsc 的证书/安全警告：勾“不再询问此计算机”，再点“是”。"""
    clicked = False
    for win in windows_of(pid, 0):
        if _class_name(win["hwnd"]) != "#32770":
            continue
        buttons: list[tuple[int, str]] = []

        @WNDENUMPROC
        def collect(hwnd, _lparam):
            buttons.append((hwnd, _title_of(hwnd)))
            return True

        user32.EnumChildWindows(win["hwnd"], collect, 0)
        yes = 0
        for hwnd, text in buttons:
            if text.startswith("不再询问"):
                if user32.SendMessageW(hwnd, BM_GETCHECK, 0, 0) == 0:
                    user32.SendMessageW(hwnd, BM_CLICK, 0, 0)
            elif text.startswith("是") or text.startswith("Yes"):
                yes = hwnd
        if yes:
            user32.SendMessageW(yes, BM_CLICK, 0, 0)
            clicked = True
    return clicked


# ---------------------------------------------------------------- 版本 / 注册表

class VS_FIXEDFILEINFO(ctypes.Structure):
    _fields_ = [
        ("dwSignature", wt.DWORD), ("dwStrucVersion", wt.DWORD),
        ("dwFileVersionMS", wt.DWORD), ("dwFileVersionLS", wt.DWORD),
        ("dwProductVersionMS", wt.DWORD), ("dwProductVersionLS", wt.DWORD),
        ("dwFileFlagsMask", wt.DWORD), ("dwFileFlags", wt.DWORD),
        ("dwFileOS", wt.DWORD), ("dwFileType", wt.DWORD),
        ("dwFileSubtype", wt.DWORD), ("dwFileDateMS", wt.DWORD), ("dwFileDateLS", wt.DWORD),
    ]


version.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD)]
version.GetFileVersionInfoSizeW.restype = wt.DWORD
version.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p]
version.GetFileVersionInfoW.restype = wt.BOOL
version.VerQueryValueW.argtypes = [
    ctypes.c_void_p, wt.LPCWSTR, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.UINT)
]
version.VerQueryValueW.restype = wt.BOOL


def file_version(path: str) -> str:
    handle = wt.DWORD()
    size = version.GetFileVersionInfoSizeW(path, ctypes.byref(handle))
    if not size:
        return ""
    buf = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(path, 0, size, buf):
        return ""
    ptr = ctypes.c_void_p()
    length = wt.UINT()
    if not version.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
        return ""
    info = ctypes.cast(ptr, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
    ms, ls = info.dwFileVersionMS, info.dwFileVersionLS
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"


def termsrv_version() -> str:
    return file_version(r"C:\Windows\System32\termsrv.dll")


def rdp_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Terminal Server") as key:
            value, _ = winreg.QueryValueEx(key, "fDenyTSConnections")
            return int(value) == 0
    except OSError:
        return False


def set_rdp_enabled(enabled: bool) -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Terminal Server",
                            0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "fDenyTSConnections", 0, winreg.REG_DWORD,
                              0 if enabled else 1)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 模拟点击

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040

user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wt.BOOL
user32.mouse_event.argtypes = [wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t]
user32.mouse_event.restype = None

_BUTTONS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def move_to(x: int, y: int) -> bool:
    return bool(user32.SetCursorPos(int(x), int(y)))


def click_at(x: int, y: int, button: str = "left") -> bool:
    """在调用者所在会话里移动光标并点击（不会影响其它会话）。"""
    if not user32.SetCursorPos(int(x), int(y)):
        return False
    time.sleep(0.02)
    down, up = _BUTTONS.get(button, _BUTTONS["left"])
    user32.mouse_event(down, 0, 0, 0, 0)
    time.sleep(0.03)
    user32.mouse_event(up, 0, 0, 0, 0)
    return True


# ---------------------------------------------------------------- Interception

INTERCEPTION_DLL = r"C:\Users\Public\RdpDeck\interception.dll"

MOUSE_MOVE_RELATIVE = 0x000
MOUSE_MOVE_ABSOLUTE = 0x001
MOUSE_VIRTUAL_DESKTOP = 0x002
MOUSE_LEFT_DOWN = 0x001
MOUSE_LEFT_UP = 0x002
MOUSE_RIGHT_DOWN = 0x004
MOUSE_RIGHT_UP = 0x008
MOUSE_MIDDLE_DOWN = 0x010
MOUSE_MIDDLE_UP = 0x020

_BUTTON_STATES = {
    "left": (MOUSE_LEFT_DOWN, MOUSE_LEFT_UP),
    "right": (MOUSE_RIGHT_DOWN, MOUSE_RIGHT_UP),
    "middle": (MOUSE_MIDDLE_DOWN, MOUSE_MIDDLE_UP),
}


class _InterceptionStroke(ctypes.Structure):
    # 顺序必须和 interception.h 一致：state 在前，flags 在后
    _fields_ = [
        ("state", ctypes.c_ushort),
        ("flags", ctypes.c_ushort),
        ("rolling", ctypes.c_short),
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("extra_info", ctypes.c_uint),
    ]


user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL


class InterceptionMouse:
    """给当前会话的 RDP 虚拟鼠标（TS_INPT\\TS_MOU）注入驱动级鼠标事件。

    物理鼠标设备不能选：它属于控制台会话，往它发事件会打到主桌面。
    """

    def __init__(self, dll_path: str = INTERCEPTION_DLL) -> None:
        self._lock = threading.Lock()
        self._dll = ctypes.WinDLL(dll_path)
        self._dll.interception_create_context.restype = ctypes.c_void_p
        self._dll.interception_create_context.argtypes = []
        self._dll.interception_destroy_context.argtypes = [ctypes.c_void_p]
        self._dll.interception_get_hardware_id.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint
        ]
        self._dll.interception_get_hardware_id.restype = ctypes.c_uint
        self._dll.interception_send.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_InterceptionStroke), ctypes.c_uint
        ]
        self._dll.interception_send.restype = ctypes.c_int
        self._ctx = self._dll.interception_create_context()
        self.device = 0
        self.hardware_id = ""
        self.last_error = ""
        self.moves_absolute = 0
        self.moves_relative = 0
        self.moves_forced = 0
        if self._ctx:
            self._pick_device()

    def _pick_device(self) -> None:
        buffer = ctypes.create_unicode_buffer(512)
        found: list[tuple[int, str]] = []
        for device in range(11, 21):
            size = self._dll.interception_get_hardware_id(self._ctx, device, buffer, 512)
            if size:
                found.append((device, buffer.value))
        for device, hardware_id in found:
            if hardware_id.upper().startswith("TS_INPT"):
                self.device = device
                self.hardware_id = hardware_id
                return

    @property
    def available(self) -> bool:
        return bool(self._ctx and self.device)

    def _send(self, flags: int, state: int, x: int = 0, y: int = 0) -> int:
        stroke = _InterceptionStroke(state, flags, 0, int(x), int(y), 0)
        return self._dll.interception_send(self._ctx, self.device, ctypes.byref(stroke), 1)

    def close(self) -> None:
        """释放驱动上下文。驱动上下文是有限资源，反复创建而不销毁会耗尽。"""
        if self._ctx:
            try:
                self._dll.interception_destroy_context(self._ctx)
            except Exception:  # noqa: BLE001
                pass
            self._ctx = None

    @staticmethod
    def cursor() -> tuple[int, int]:
        point = wt.POINT()
        user32.GetCursorPos(ctypes.byref(point))
        return point.x, point.y

    def move_to(self, x: int, y: int, tolerance: int = 2, attempts: int = 8) -> bool:
        """闭环移动：TS 输入栈会放大相对位移，所以按误差迭代收敛。"""
        with self._lock:
            for _ in range(attempts):
                cx, cy = self.cursor()
                dx, dy = x - cx, y - cy
                if abs(dx) <= tolerance and abs(dy) <= tolerance:
                    return True
                step_x = int(dx * 0.6)
                step_y = int(dy * 0.6)
                if step_x == 0 and dx != 0:
                    step_x = 1 if dx > 0 else -1
                if step_y == 0 and dy != 0:
                    step_y = 1 if dy > 0 else -1
                self._send(MOUSE_MOVE_RELATIVE, 0, step_x, step_y)
                time.sleep(0.04)
            cx, cy = self.cursor()
            return abs(cx - x) <= tolerance + 1 and abs(cy - y) <= tolerance + 1

    def move_absolute(self, x: int, y: int, tolerance: int = 2) -> bool:
        """一次到位的绝对移动。

        相对移动要经过系统的指针速度曲线，闭环收敛在远距离下常常用满 8 次
        迭代仍然失败（误差按 0.4^n 衰减，1279px 需要 7~9 次），失败后原实现
        会直接放弃这次点击。绝对坐标不经过加速度，一次就能落点。
        """
        with self._lock:
            # 绝对坐标按**虚拟桌面**归一化（多显示器时才不会整体偏移）
            vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
            vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
            if vw <= 1 or vh <= 1:          # 取不到就退回主屏
                vx = vy = 0
                vw = user32.GetSystemMetrics(0) or 1
                vh = user32.GetSystemMetrics(1) or 1
            nx = int(round((int(x) - vx) * 65535 / max(1, vw - 1)))
            ny = int(round((int(y) - vy) * 65535 / max(1, vh - 1)))
            nx = max(0, min(65535, nx))
            ny = max(0, min(65535, ny))
            rc = self._send(MOUSE_MOVE_ABSOLUTE | MOUSE_VIRTUAL_DESKTOP, 0, nx, ny)
            time.sleep(0.05)
            cx, cy = self.cursor()
            ok = rc == 1 and abs(cx - x) <= tolerance and abs(cy - y) <= tolerance
            if not ok:
                self.last_error = f"absolute move sent={rc} cursor=({cx},{cy}) target=({x},{y})"
            return ok

    def click(self, x: int, y: int, button: str = "left") -> bool:
        """在 (x, y) 完成一次按下+抬起。

        落点优先绝对移动（确定、不受加速度影响）；绝对不可用时退回相对闭环，
        再不行用 SetCursorPos 强制定位。**移动失败也照样点击**——以前这里直接
        return False，脚本就静默地一次都没点出去。
        """
        if not self.available:
            self.last_error = "interception device unavailable"
            return False
        self.last_error = ""
        if self.move_absolute(x, y):
            self.moves_absolute += 1
        elif self.move_to(x, y, attempts=12):
            self.moves_relative += 1
        else:
            user32.SetCursorPos(int(x), int(y))
            time.sleep(0.03)
            cx, cy = self.cursor()
            if abs(cx - x) > 4 or abs(cy - y) > 4:
                self.last_error = f"cursor stuck at ({cx},{cy}), target ({x},{y})"
                self.moves_forced += 1
                # 光标没能到目标：这次算失败，交给调用方退回 SendInput。
                # 不要在旧位置"假装点成功"——那会把故障伪装成"已点 N/N"。
                return False
            self.moves_forced += 1
        down, up = _BUTTON_STATES.get(button, _BUTTON_STATES["left"])
        with self._lock:
            first = self._send(MOUSE_MOVE_RELATIVE, down)
            time.sleep(0.03)
            second = self._send(MOUSE_MOVE_RELATIVE, up)
        if first != 1 or second != 1:
            self.last_error = f"button send failed down={first} up={second}"
            return False
        return True


# ---------------------------------------------------------------- 键盘注入

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEY_DOWN = 0x0000
KEY_UP = 0x0001
KEY_E0 = 0x0002

user32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
user32.MapVirtualKeyW.restype = wt.UINT
user32.keybd_event.argtypes = [wt.BYTE, wt.BYTE, wt.DWORD, ctypes.c_size_t]
user32.keybd_event.restype = None

_EXTENDED_KEYS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,
    0x90, 0x6F, 0xA3, 0xA5, 0x2C,
}


def is_extended_key(vk: int) -> bool:
    return vk in _EXTENDED_KEYS


class _KeyStroke(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_ushort),
        ("state", ctypes.c_ushort),
        ("information", ctypes.c_uint),
    ]


class InterceptionKeyboard:
    """给当前会话的 RDP 虚拟键盘（TS_INPT\\TS_KBD）注入按键。"""

    def __init__(self, dll_path: str = INTERCEPTION_DLL) -> None:
        self._dll = ctypes.WinDLL(dll_path)
        self._dll.interception_create_context.restype = ctypes.c_void_p
        self._dll.interception_create_context.argtypes = []
        self._dll.interception_destroy_context.argtypes = [ctypes.c_void_p]
        self._dll.interception_get_hardware_id.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint
        ]
        self._dll.interception_get_hardware_id.restype = ctypes.c_uint
        self._dll.interception_send.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(_KeyStroke), ctypes.c_uint
        ]
        self._dll.interception_send.restype = ctypes.c_int
        self._ctx = self._dll.interception_create_context()
        self.device = 0
        self.hardware_id = ""
        if self._ctx:
            self._pick_device()

    def close(self) -> None:
        if self._ctx:
            try:
                self._dll.interception_destroy_context(self._ctx)
            except Exception:  # noqa: BLE001
                pass
            self._ctx = None

    def _pick_device(self) -> None:
        buffer = ctypes.create_unicode_buffer(512)
        found: list[tuple[int, str]] = []
        for device in range(1, 11):
            size = self._dll.interception_get_hardware_id(self._ctx, device, buffer, 512)
            if size:
                found.append((device, buffer.value))
        for device, hardware_id in found:
            if hardware_id.upper().startswith("TS_INPT"):
                self.device = device
                self.hardware_id = hardware_id
                return

    @property
    def available(self) -> bool:
        return bool(self._ctx and self.device)

    def key(self, vk: int, down: bool) -> bool:
        if not self.available:
            return False
        scan = user32.MapVirtualKeyW(int(vk), 0)
        state = KEY_DOWN if down else KEY_UP
        if is_extended_key(int(vk)):
            state |= KEY_E0
        stroke = _KeyStroke(scan, state, 0)
        return self._dll.interception_send(self._ctx, self.device, ctypes.byref(stroke), 1) == 1


def send_key(vk: int, down: bool) -> bool:
    """会话内回退：keybd_event。"""
    flags = 0 if down else KEYEVENTF_KEYUP
    if is_extended_key(int(vk)):
        flags |= KEYEVENTF_EXTENDEDKEY
    user32.keybd_event(int(vk), 0, flags, 0)
    return True


# ---------------------------------------------------------------- GDI 截图 -> PNG

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
gdi32.SelectObject.restype = wt.HANDLE
gdi32.DeleteObject.argtypes = [wt.HANDLE]
gdi32.DeleteObject.restype = wt.BOOL
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.DeleteDC.restype = wt.BOOL
gdi32.SetStretchBltMode.argtypes = [wt.HDC, ctypes.c_int]
gdi32.StretchBlt.argtypes = [
    wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.DWORD,
]
gdi32.GetDIBits.argtypes = [
    wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
    ctypes.POINTER(BITMAPINFO), wt.UINT,
]
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]


def _png(width: int, height: int, rgb: bytes) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + rgb[y * width * 3:(y + 1) * width * 3] for y in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def capture_png(path: str, target_width: int = 960) -> tuple[int, int]:
    """抓当前会话桌面缩略图写 PNG，返回 (宽, 高)。必须在该会话内调用。"""
    screen = user32.GetDC(None)
    if not screen:
        raise OSError("GetDC 失败")
    mem = None
    bmp = None
    old = None
    try:
        width = gdi32.GetDeviceCaps(screen, 8)    # HORZRES
        height = gdi32.GetDeviceCaps(screen, 10)  # VERTRES
        if width <= 0 or height <= 0:
            raise OSError("拿不到屏幕尺寸")
        tw = max(1, min(target_width, width))
        th = max(1, height * tw // width)

        mem = gdi32.CreateCompatibleDC(screen)
        bmp = gdi32.CreateCompatibleBitmap(screen, tw, th)
        old = gdi32.SelectObject(mem, bmp)
        gdi32.SetStretchBltMode(mem, 3)  # COLORONCOLOR
        if not gdi32.StretchBlt(mem, 0, 0, tw, th, screen, 0, 0, width, height, 0x00CC0020):
            raise OSError("StretchBlt 失败")

        info = BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        info.bmiHeader.biWidth = tw
        info.bmiHeader.biHeight = -th
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = 0

        buf = ctypes.create_string_buffer(tw * th * 4)
        lines = gdi32.GetDIBits(mem, bmp, 0, th, buf, ctypes.byref(info), 0)
        if lines == 0:
            raise OSError("GetDIBits 失败")

        data = bytearray(buf.raw)
        rgb = bytearray(tw * th * 3)
        for i in range(tw * th):
            rgb[i * 3] = data[i * 4 + 2]
            rgb[i * 3 + 1] = data[i * 4 + 1]
            rgb[i * 3 + 2] = data[i * 4]

        tmp = Path(str(path) + ".tmp")
        tmp.write_bytes(_png(tw, th, bytes(rgb)))
        tmp.replace(path)
        return tw, th
    finally:
        if old:
            gdi32.SelectObject(mem, old)
        if bmp:
            gdi32.DeleteObject(bmp)
        if mem:
            gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)

# ------------------------------------------------------------------ 热键相关签名
#
# ⚠ 必须在模块导入时一次性设置好。
# 之前在热键线程里动态设置 argtypes，主线程同时在调用同一个函数对象，
# ctypes 不是线程安全的，实测会触发 access violation（gui.py worker 线程崩溃，
# 连带把正在建立的 RDP 会话打断，留下坏会话槽）。
_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

_user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
_user32.RegisterHotKey.restype = wt.BOOL
_user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
_user32.UnregisterHotKey.restype = wt.BOOL
_user32.PostThreadMessageW.argtypes = [wt.DWORD, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
_user32.PostThreadMessageW.restype = wt.BOOL
_user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, ctypes.c_uint, ctypes.c_uint]
_user32.GetMessageW.restype = ctypes.c_int
_user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
_user32.GetWindowRect.restype = wt.BOOL
_user32.GetClipCursor.argtypes = [ctypes.POINTER(wt.RECT)]
_user32.GetClipCursor.restype = wt.BOOL
_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.SetCursorPos.restype = wt.BOOL
_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wt.DWORD
