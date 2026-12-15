"""本地 HTTP JSON API：让外部程序通过「活动子系统编号」调用脚本功能。

接口只用标准库实现（http.server + urllib 客户端示例见 scripts/verify_script_api.py）。
API 在 RdpDeck 主界面运行时自动启动，仅监听 127.0.0.1，并要求随机 token。
详细协议见 docs/script-api.md。
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import core, launcher, win32

API_VERSION = 1
BASE_PATH = "/api/v1"
MANIFEST_NAME = "api.json"
MAX_BODY_BYTES = 1024 * 1024
TOKEN_HEADER = "X-RdpDeck-Token"


class ApiError(Exception):
    """可预期的接口错误（由 HTTP 层转成 JSON）。"""

    def __init__(self, status: int, code: str, message: str, *,
                 field: str | None = None, extra: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.field = field
        self.extra = extra or {}

    def body(self) -> dict:
        out = {"ok": False, "code": self.code, "error": self.message}
        if self.field:
            out["field"] = self.field
        out.update(self.extra)
        return out


# ---------------------------------------------------------------- 校验

def _require_dict(value, field: str = "body") -> dict:
    if not isinstance(value, dict):
        raise ApiError(400, "invalid_request", f"{field} 必须是 JSON 对象", field=field)
    return value


def _check_keys(obj: dict, allowed: set[str], field: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise ApiError(400, "invalid_request",
                       f"{field} 含未知字段：{', '.join(unknown)}", field=field)


def _as_int(value, field: str, *, minimum: int = 0,
            maximum: int | None = None) -> int:
    # bool 是 int 的子类，这里必须显式拒绝
    if type(value) is not int:
        raise ApiError(400, "invalid_request", f"{field} 必须是整数", field=field)
    if value < minimum:
        raise ApiError(400, "invalid_request",
                       f"{field} 不能小于 {minimum}", field=field)
    if maximum is not None and value > maximum:
        raise ApiError(400, "invalid_request",
                       f"{field} 不能大于 {maximum}", field=field)
    return value


def _optional_int(obj: dict, key: str, default: int, field: str) -> int:
    if key not in obj:
        return default
    return _as_int(obj[key], field, minimum=0)


def _optional_bool(obj: dict, key: str, default: bool, field: str) -> bool:
    if key not in obj:
        return default
    value = obj[key]
    if type(value) is not bool:
        raise ApiError(400, "invalid_request", f"{field} 必须是 true/false",
                       field=field)
    return value


_BUTTONS = ("left", "right", "middle")
_STEP_KEYS = {
    "click": {"t", "x", "y", "button", "wait"},
    "key": {"t", "vk", "down", "wait"},
    "delay": {"t", "ms"},
}


def _normalize_step(step, index: int) -> dict:
    prefix = f"steps[{index}]"
    step = _require_dict(step, prefix)
    kind = step.get("t")
    if kind not in _STEP_KEYS:
        raise ApiError(400, "invalid_request",
                       f"{prefix}.t 必须是 click / key / delay",
                       field=f"{prefix}.t")
    _check_keys(step, _STEP_KEYS[kind], prefix)

    if kind == "click":
        x = _as_int(step.get("x"), f"{prefix}.x", minimum=0, maximum=1000000)
        y = _as_int(step.get("y"), f"{prefix}.y", minimum=0, maximum=1000000)
        button = step.get("button", "left")
        if button not in _BUTTONS:
            raise ApiError(400, "invalid_request",
                           f"{prefix}.button 必须是 left / right / middle",
                           field=f"{prefix}.button")
        wait = _optional_int(step, "wait", 0, f"{prefix}.wait")
        return {"t": "click", "x": x, "y": y, "button": button, "wait": wait}

    if kind == "key":
        vk = _as_int(step.get("vk"), f"{prefix}.vk", minimum=1, maximum=254)
        down = step.get("down")
        if type(down) is not bool:
            raise ApiError(400, "invalid_request",
                           f"{prefix}.down 必须是 true/false",
                           field=f"{prefix}.down")
        wait = _optional_int(step, "wait", 0, f"{prefix}.wait")
        return {"t": "key", "vk": vk, "down": down, "wait": wait}

    ms = _as_int(step.get("ms"), f"{prefix}.ms", minimum=0,
                 maximum=86_400_000)
    return {"t": "delay", "ms": ms}


def normalize_run_request(body) -> dict:
    """校验并规范化「运行脚本」请求；返回要发给代理的完整参数。"""
    body = _require_dict(body)
    _check_keys(body, {"subsystem", "steps", "jitter", "delay_min",
                       "delay_max", "once"}, "body")
    if "subsystem" not in body:
        raise ApiError(400, "invalid_request", "缺少字段 subsystem",
                       field="subsystem")
    index = _as_int(body["subsystem"], "subsystem", minimum=1)
    if "steps" not in body:
        raise ApiError(400, "invalid_request", "缺少字段 steps", field="steps")
    steps = body["steps"]
    if not isinstance(steps, list):
        raise ApiError(400, "invalid_request", "steps 必须是数组", field="steps")
    if not steps:
        raise ApiError(400, "invalid_request", "steps 不能为空", field="steps")
    if len(steps) > 10000:
        raise ApiError(400, "invalid_request", "steps 最多 10000 步", field="steps")
    normalized = [_normalize_step(step, i) for i, step in enumerate(steps)]

    jitter = _optional_int(body, "jitter", 0, "jitter")
    delay_min = _optional_int(body, "delay_min", 0, "delay_min")
    delay_max = _optional_int(body, "delay_max", delay_min, "delay_max")
    if delay_max < delay_min:
        raise ApiError(400, "invalid_request", "delay_max 不能小于 delay_min",
                       field="delay_max")
    once = _optional_bool(body, "once", False, "once")
    return {"subsystem": index, "steps": normalized, "jitter": jitter,
            "delay_min": delay_min, "delay_max": delay_max, "once": once}


def normalize_stop_request(body) -> int:
    body = _require_dict(body)
    _check_keys(body, {"subsystem"}, "body")
    if "subsystem" not in body:
        raise ApiError(400, "invalid_request", "缺少字段 subsystem",
                       field="subsystem")
    return _as_int(body["subsystem"], "subsystem", minimum=1)


def _subsystem_from_query(query: str) -> int:
    values = parse_qs(query).get("subsystem")
    if not values or len(values) != 1:
        raise ApiError(400, "invalid_request", "缺少查询参数 subsystem",
                       field="subsystem")
    raw = values[0].strip()
    if not (raw.isascii() and raw.isdigit()) or int(raw) < 1:
        raise ApiError(400, "invalid_request", "subsystem 必须是正整数",
                       field="subsystem")
    return int(raw)


# ---------------------------------------------------------------- 服务端

class ScriptApiServer:
    """在后台线程提供本地 HTTP 脚本接口；GUI 退出时调用 stop()。"""

    def __init__(self, log=None, *, manifest_path: Path | None = None,
                 host: str = "127.0.0.1", port: int | None = None) -> None:
        self.log = log if log is not None else core.Log(echo=False)
        self._manifest_path = (Path(manifest_path) if manifest_path is not None
                               else core.data_dir() / MANIFEST_NAME)
        self.host = host
        self._explicit_port = port
        self.port = 0
        self.token = ""
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # -- 生命周期 --------------------------------------------------

    def start(self) -> bool:
        with self._lock:
            if self._httpd is not None:
                return True
            if os.environ.get("RDPDECK_API_DISABLE", "").strip().lower() in (
                    "1", "true", "yes", "on"):
                self.log.info("脚本接口已禁用（RDPDECK_API_DISABLE）")
                return False

            port = self._explicit_port
            if port is None:
                raw = os.environ.get("RDPDECK_API_PORT", "").strip()
                if raw:
                    try:
                        port = int(raw)
                    except ValueError:
                        self.log.warn(f"RDPDECK_API_PORT 不是整数，改用随机端口：{raw!r}")
                        port = 0
                    if not 0 <= int(port) <= 65535:
                        self.log.warn("RDPDECK_API_PORT 超出范围，改用随机端口")
                        port = 0
                else:
                    port = 0
            try:
                httpd = _ApiHTTPServer((self.host, port), _ApiHandler, self)
            except OSError as exc:
                self.log.warn(f"脚本接口启动失败：无法监听 {self.host}:{port}（{exc}）")
                return False

            self._httpd = httpd
            self.token = secrets.token_hex(16)
            self.port = int(httpd.server_address[1])
            thread = threading.Thread(
                target=httpd.serve_forever, kwargs={"poll_interval": 0.2},
                name="RdpDeckScriptAPI", daemon=True)
            self._thread = thread
            thread.start()
            try:
                self._write_manifest()
            except OSError as exc:
                self.log.warn(f"脚本接口令牌文件写入失败：{exc}")
                self._shutdown_locked()
                return False
            self.log.info(
                f"脚本接口已启动：http://{self.host}:{self.port}{BASE_PATH} "
                f"（令牌文件：{self._manifest_path}）")
            return True

    def stop(self) -> None:
        with self._lock:
            token = self.token
            self._shutdown_locked()
            self.token = ""
            self.port = 0
        # 只删除属于本实例的令牌文件（不要误删另一个正在运行的实例的）
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            if data.get("token") == token:
                self._manifest_path.unlink()
        except (OSError, ValueError, TypeError):
            pass

    def _shutdown_locked(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        self._thread = None

    def _write_manifest(self) -> None:
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "api_version": API_VERSION,
            "host": self.host,
            "port": self.port,
            "token": self.token,
            "pid": os.getpid(),
            "started": time.time(),
            "base_path": BASE_PATH,
            "url": f"http://{self.host}:{self.port}{BASE_PATH}",
        }
        tmp = self._manifest_path.with_name(
            f"{self._manifest_path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self._manifest_path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _authorized(self, token: str | None) -> bool:
        return bool(self.token and token
                    and hmac.compare_digest(str(token), self.token))

    # -- 活动子系统 ------------------------------------------------

    def _active_entries(self) -> list[tuple[core.Subsystem, dict]]:
        cfg = core.Config.load()
        if core.Config.load_error:
            raise ApiError(500, "config_unavailable",
                           f"读取配置失败：{core.Config.load_error}")
        try:
            sessions = win32.list_sessions()
        except Exception as exc:  # noqa: BLE001
            raise ApiError(503, "session_query_failed",
                           f"查询 Windows 会话失败：{exc}") from exc
        active: dict[str, dict] = {}
        for item in sessions:
            if not item.get("active"):
                continue
            user = str(item.get("user") or "").lower()
            if user and user not in active:
                active[user] = item
        entries: list[tuple[core.Subsystem, dict]] = []
        for sub in cfg.subsystems:
            session = active.get(str(sub.user or "").lower())
            if session is not None:
                entries.append((sub, session))
        return entries

    @staticmethod
    def _entry_payload(index: int, sub: core.Subsystem,
                       session: dict) -> dict:
        return {
            "index": index,
            "id": sub.id,
            "name": sub.name,
            "user": sub.user,
            "session_id": int(session["id"]),
            "state": str(session.get("state") or ""),
        }

    def _resolve(self, index: int) -> tuple[int, core.Subsystem, dict]:
        entries = self._active_entries()
        if not entries:
            raise ApiError(404, "no_active_subsystems",
                           "当前没有活动子系统（请先在 RdpDeck 中登录子系统）")
        if not 1 <= index <= len(entries):
            raise ApiError(404, "subsystem_not_found",
                           f"活动子系统编号 {index} 不存在（当前共 {len(entries)} 个）",
                           field="subsystem",
                           extra={"active_count": len(entries)})
        sub, session = entries[index - 1]
        return index, sub, session

    def _ensure_agent(self, sub: core.Subsystem, session_id: int) -> bool:
        if launcher.agent_info(session_id):
            return True
        try:
            return bool(launcher.ensure_agent(sub, self.log))
        except Exception as exc:  # noqa: BLE001
            self.log.warn(f"启动会话内代理失败：{exc}")
            return False

    # -- 接口实现 --------------------------------------------------

    def handle_list(self) -> dict:
        entries = self._active_entries()
        return {
            "ok": True,
            "api_version": API_VERSION,
            "active_count": len(entries),
            "subsystems": [self._entry_payload(i, sub, session)
                           for i, (sub, session) in enumerate(entries, 1)],
        }

    def handle_run(self, body) -> dict:
        req = normalize_run_request(body)
        index, sub, session = self._resolve(req["subsystem"])
        session_id = int(session["id"])
        if not self._ensure_agent(sub, session_id):
            raise ApiError(503, "agent_unavailable",
                           "目标子系统的会话内代理未运行，且无法自动启动",
                           extra={"subsystem": index})
        reply = launcher.agent_request(session_id, {
            "cmd": "play",
            "steps": req["steps"],
            "jitter": req["jitter"],
            "delay_min": req["delay_min"],
            "delay_max": req["delay_max"],
            "once": req["once"],
        }, timeout=10)
        if reply is None:
            raise ApiError(503, "agent_unavailable", "会话内代理没有响应",
                           extra={"subsystem": index})
        if not reply.get("ok"):
            raise ApiError(502, "agent_error",
                           str(reply.get("error") or reply),
                           extra={"subsystem": index})
        out = self._entry_payload(index, sub, session)
        out.update({
            "ok": True,
            "steps": len(req["steps"]),
            "once": req["once"],
            "mouse": bool(reply.get("mouse")),
            "keyboard": bool(reply.get("keyboard")),
        })
        self.log.info(
            f"脚本接口：在 {sub.name}（{sub.user}，会话 #{session_id}）启动脚本"
            f"（{len(req['steps'])} 步，{'一次性' if req['once'] else '循环'}）")
        return out

    def handle_status(self, index: int) -> dict:
        idx, sub, session = self._resolve(index)
        session_id = int(session["id"])
        out = self._entry_payload(idx, sub, session)
        if not launcher.agent_info(session_id):
            out.update({"ok": True, "agent": False, "running": False,
                        "clicks": 0, "clicked": 0, "sendinput_ok": 0,
                        "failed": 0, "error": "", "channel": "",
                        "mouse": False, "keyboard": False})
            return out
        reply = launcher.agent_request(
            session_id, {"cmd": "play_status"}, timeout=5)
        if reply is None:
            raise ApiError(503, "agent_unavailable", "会话内代理没有响应",
                           extra={"subsystem": idx})
        if not reply.get("ok"):
            raise ApiError(502, "agent_error",
                           str(reply.get("error") or reply),
                           extra={"subsystem": idx})
        out.update({
            "ok": True,
            "agent": True,
            "running": bool(reply.get("running")),
            "clicks": int(reply.get("clicks") or 0),
            "clicked": int(reply.get("clicked") or 0),
            "sendinput_ok": int(reply.get("sendinput_ok") or 0),
            "failed": int(reply.get("failed") or 0),
            "error": str(reply.get("error") or ""),
            "channel": str(reply.get("channel") or ""),
            "mouse": bool(reply.get("mouse")),
            "keyboard": bool(reply.get("keyboard")),
        })
        return out

    def handle_stop(self, body) -> dict:
        index = normalize_stop_request(body)
        idx, sub, session = self._resolve(index)
        session_id = int(session["id"])
        out = self._entry_payload(idx, sub, session)
        if not launcher.agent_info(session_id):
            out.update({"ok": True, "agent": False, "stopped": False,
                        "note": "agent not running"})
            return out
        reply = launcher.agent_request(
            session_id, {"cmd": "stop_play"}, timeout=5)
        if reply is None:
            raise ApiError(503, "agent_unavailable", "会话内代理没有响应",
                           extra={"subsystem": idx})
        if not reply.get("ok"):
            raise ApiError(502, "agent_error",
                           str(reply.get("error") or reply),
                           extra={"subsystem": idx})
        out.update({"ok": True, "agent": True, "stopped": True})
        self.log.info(f"脚本接口：停止 {sub.name}（{sub.user}）的脚本")
        return out


class _ApiHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, api: ScriptApiServer) -> None:
        self.api = api
        super().__init__(addr, handler)


class _ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RdpDeckScriptAPI/1"
    sys_version = ""
    timeout = 15

    def log_message(self, format, *args) -> None:  # noqa: A002
        # 不往控制台打默认访问日志；错误由服务端 logger 记录。
        pass

    def _token(self) -> str:
        token = self.headers.get(TOKEN_HEADER)
        if token:
            return token.strip()
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def _read_json(self) -> dict:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ApiError(411, "length_required", "请求缺少 Content-Length")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ApiError(400, "bad_request", "Content-Length 无效") from exc
        if length <= 0:
            raise ApiError(400, "invalid_request", "请求体不能为空")
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "payload_too_large",
                           f"请求体不能超过 {MAX_BODY_BYTES} 字节")
        data = self.rfile.read(length)
        try:
            body = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError(400, "bad_json", "请求体不是合法的 UTF-8 JSON") from exc
        return _require_dict(body)

    def _send_json(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        api: ScriptApiServer = self.server.api  # type: ignore[attr-defined]
        try:
            if not api._authorized(self._token()):
                raise ApiError(401, "unauthorized",
                               f"缺少或错误的访问令牌（请求头 {TOKEN_HEADER}）")
            parsed = urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            route = (method, path)
            if route == ("GET", BASE_PATH + "/subsystems"):
                self._send_json(200, api.handle_list())
            elif route == ("POST", BASE_PATH + "/scripts/run"):
                self._send_json(200, api.handle_run(self._read_json()))
            elif route == ("GET", BASE_PATH + "/scripts/status"):
                index = _subsystem_from_query(parsed.query)
                self._send_json(200, api.handle_status(index))
            elif route == ("POST", BASE_PATH + "/scripts/stop"):
                self._send_json(200, api.handle_stop(self._read_json()))
            else:
                known_paths = {
                    BASE_PATH + "/subsystems",
                    BASE_PATH + "/scripts/run",
                    BASE_PATH + "/scripts/status",
                    BASE_PATH + "/scripts/stop",
                }
                if path in known_paths:
                    raise ApiError(405, "method_not_allowed",
                                   "该路径不支持此 HTTP 方法")
                raise ApiError(404, "not_found", "未知接口路径")
        except ApiError as exc:
            self._send_json(exc.status, exc.body())
        except Exception:  # noqa: BLE001
            try:
                api.log.error("脚本接口内部错误：\n" + traceback.format_exc())
            except Exception:  # noqa: BLE001
                pass
            self._send_json(500, {"ok": False, "code": "internal_error",
                                  "error": "服务器内部错误"})


__all__ = ["API_VERSION", "ApiError", "ScriptApiServer",
           "normalize_run_request", "normalize_stop_request"]
