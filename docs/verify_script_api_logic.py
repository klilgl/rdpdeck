#!/usr/bin/env python3
"""离线验证 ScriptApiServer 的接口逻辑（不连接任何真实会话/代理）。

运行：
    python docs/verify_script_api_logic.py

测试覆盖：api.json 生成/删除、token 鉴权、活动子系统排序与编号、步骤校验、
run/status/stop 路由、错误码、无活动子系统、代理自动拉起与缺失情况。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="rdpdeck-api-test-"))
os.environ["RDPDECK_HOME"] = str(TMP)
os.environ.pop("RDPDECK_API_DISABLE", None)
sys.path.insert(0, str(ROOT))

from rdpdeck import api, core, win32  # noqa: E402

PASSED = 0


class CheckError(AssertionError):
    pass


def check(cond, message: str) -> None:
    global PASSED
    if not cond:
        raise CheckError(message)
    PASSED += 1
    print(f"PASS  {message}")


class FakeLog:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, msg: str) -> None:
        self.lines.append("INFO " + msg)

    def warn(self, msg: str) -> None:
        self.lines.append("WARN " + msg)

    def error(self, msg: str) -> None:
        self.lines.append("ERROR " + msg)

    def ok(self, msg: str) -> None:
        self.lines.append("OK " + msg)


# 配置顺序故意是 002, 003, 004(未活动), 005；会话列表顺序故意反过来。
SUBS = [
    core.Subsystem(id=7, name="002", user="002"),
    core.Subsystem(id=9, name="003", user="003"),
    core.Subsystem(id=3, name="004", user="004"),
    core.Subsystem(id=12, name="005", user="005"),
]
cfg = core.Config(subsystems=SUBS)
cfg.normalize()
cfg.save()

SESSIONS = [
    {"id": 12, "user": "005", "state": "活动", "active": True},
    {"id": 9, "user": "003", "state": "活动", "active": True},
    {"id": 7, "user": "002", "state": "活动", "active": True},
    {"id": 4, "user": "004", "state": "断开", "active": False},
]
api.win32.list_sessions = lambda: [dict(s) for s in SESSIONS]


def _session_id_for(user: str) -> int:
    return next(s["id"] for s in SESSIONS if s["user"] == user)


AGENTS = {_session_id_for("002"), _session_id_for("003"), _session_id_for("005")}
ENSURED: list[tuple[str, str]] = []
REQUESTS: list[tuple[int, dict]] = []


def fake_agent_info(session_id: int):
    if session_id in AGENTS:
        return {"session": session_id, "port": 1, "token": "x", "pid": 1}
    return None


def fake_agent_request(session_id: int, payload: dict, timeout: float = 8.0):
    REQUESTS.append((session_id, dict(payload)))
    if payload.get("cmd") == "play":
        return {"ok": True, "mouse": True, "keyboard": False}
    if payload.get("cmd") == "play_status":
        return {"ok": True, "running": True, "clicks": 4, "clicked": 3,
                "sendinput_ok": 1, "failed": 0, "error": "", "channel": "interception",
                "mouse": True, "keyboard": True}
    if payload.get("cmd") == "stop_play":
        return {"ok": True}
    return {"ok": False, "error": "unexpected command"}


def fake_ensure_agent(sub, log=None):
    ENSURED.append((sub.name, sub.user))
    # 模拟成功拉起：把该账号所有活动会话加入 AGENTS
    for s in SESSIONS:
        if s.get("active") and s.get("user") == sub.user:
            AGENTS.add(int(s["id"]))
    return True


api.launcher.agent_info = fake_agent_info
api.launcher.agent_request = fake_agent_request
api.launcher.ensure_agent = fake_ensure_agent

MANIFEST = TMP / "api.json"
log = FakeLog()
server = api.ScriptApiServer(log=log, manifest_path=MANIFEST, port=0)

BASE = ""
ACTIVE_MANIFEST: dict | None = None


def request(method: str, path: str, body=None, token: str | None = None,
            manifest: dict | None = None):
    headers = {"Accept": "application/json"}
    if token is None:
        if manifest is None:
            manifest = ACTIVE_MANIFEST
        token = manifest["token"]
    if token:
        headers["X-RdpDeck-Token"] = token
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            data = body
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except ValueError:
            return exc.code, {"raw": raw.decode("utf-8", "replace")}


try:
    check(server.start() is True, "server starts")
    check(MANIFEST.is_file(), "api.json is written")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    ACTIVE_MANIFEST = manifest
    check(manifest["api_version"] == 1 and manifest["host"] == "127.0.0.1",
          "manifest has version/host")
    check(manifest["port"] > 0 and len(manifest["token"]) >= 16,
          "manifest has port and token")
    BASE = f"http://127.0.0.1:{manifest['port']}{manifest['base_path']}"

    status, data = request("GET", "/subsystems", token="")
    check(status == 401 and data["code"] == "unauthorized",
          "missing token -> 401 unauthorized")
    status, data = request("GET", "/subsystems", token="bad")
    check(status == 401 and data["code"] == "unauthorized",
          "wrong token -> 401 unauthorized")

    # ---- 活动子系统编号（按配置顺序，而不是 id 或会话顺序） ----
    status, data = request("GET", "/subsystems")
    check(status == 200 and data["ok"] and data["active_count"] == 3,
          "list returns 3 active subsystems")
    names = [s["name"] for s in data["subsystems"]]
    check(names == ["002", "003", "005"], "active numbering follows config order")
    check([s["index"] for s in data["subsystems"]] == [1, 2, 3],
          "subsystem index is 1-based")
    check([s["id"] for s in data["subsystems"]] == [7, 9, 12],
          "id is informational, not the interface number")
    check([s["session_id"] for s in data["subsystems"]] == [7, 9, 12],
          "session ids follow config order")

    status, data = request("GET", "/scripts/status?subsystem=2")
    check(status == 200 and data["name"] == "003" and data["agent"] is True,
          "status resolves index 2 to 003")
    check(data["running"] is True and data["clicks"] == 4 and data["clicked"] == 3,
          "status returns play counters")
    check(not ENSURED, "status does not start an agent")

    status, data = request("GET", "/scripts/status")
    check(status == 400 and data["code"] == "invalid_request",
          "status without subsystem -> 400")
    status, data = request("GET", "/scripts/status?subsystem=0")
    check(status == 400 and data["code"] == "invalid_request",
          "status with invalid subsystem -> 400")

    # ---- 请求校验 ----
    status, data = request("POST", "/scripts/run", body={"subsystem": 1, "steps": []})
    check(status == 400 and data["code"] == "invalid_request",
          "empty steps -> 400")
    status, data = request("POST", "/scripts/run", body={"steps": [
        {"t": "delay", "ms": 1}]})
    check(status == 400 and data.get("field") == "subsystem",
          "missing subsystem -> 400")
    status, data = request("POST", "/scripts/run", body={"subsystem": 1, "steps": [
        {"t": "click", "x": True, "y": 1}]})
    check(status == 400 and data.get("field") == "steps[0].x",
          "bool coordinates are rejected")
    status, data = request("POST", "/scripts/run", body={"subsystem": 1, "steps": [
        {"t": "click", "x": 1, "y": 1, "buton": "left"}]})
    check(status == 400 and data["code"] == "invalid_request",
          "unknown step field is rejected")
    status, data = request("POST", "/scripts/run", body={"subsystem": 1, "steps": [
        {"t": "key", "vk": 70}]})
    check(status == 400 and data.get("field") == "steps[0].down",
          "key step requires down")
    status, data = request("POST", "/scripts/run", body={"subsystem": 1, "steps": [
        {"t": "delay", "ms": 1}], "delay_min": 10, "delay_max": 5})
    check(status == 400 and data.get("field") == "delay_max",
          "delay_max < delay_min is rejected")
    status, data = request("POST", "/scripts/run", body=b"{not json")
    check(status == 400 and data["code"] == "bad_json",
          "bad JSON -> 400 bad_json")

    # ---- 运行 ----
    REQUESTS.clear()
    steps = [
        {"t": "click", "x": 100, "y": 200},
        {"t": "key", "vk": 70, "down": True, "wait": 50},
        {"t": "click", "x": 300, "y": 400, "button": "right", "wait": 20},
        {"t": "delay", "ms": 300},
    ]
    status, data = request("POST", "/scripts/run", body={
        "subsystem": 2, "steps": steps, "jitter": 3,
        "delay_min": 10, "delay_max": 20, "once": True,
    })
    check(status == 200 and data["ok"] and data["name"] == "003" and data["index"] == 2,
          "run resolves index 2 to 003")
    check(not ENSURED, "run with live agent does not call ensure_agent")
    sent = [r for r in REQUESTS if r[1].get("cmd") == "play"]
    check(len(sent) == 1 and sent[0][0] == 9, "play sent to session 9")
    payload = sent[0][1]
    check(payload["jitter"] == 3 and payload["delay_min"] == 10
          and payload["delay_max"] == 20 and payload["once"] is True,
          "run parameters forwarded")
    check(payload["steps"][0] == {"t": "click", "x": 100, "y": 200,
                                  "button": "left", "wait": 0},
          "click defaults are filled in")
    check(payload["steps"][1]["wait"] == 50 and payload["steps"][3]["ms"] == 300,
          "key wait and delay ms preserved")

    status, data = request("POST", "/scripts/run", body={
        "subsystem": 9, "steps": [{"t": "delay", "ms": 1}]})
    check(status == 404 and data["code"] == "subsystem_not_found"
          and data.get("active_count") == 3,
          "out-of-range subsystem index -> 404")

    # ---- 停止 ----
    REQUESTS.clear()
    status, data = request("POST", "/scripts/stop", body={"subsystem": 3})
    check(status == 200 and data["name"] == "005" and data["stopped"] is True,
          "stop resolves index 3 to 005")
    check(any(r[0] == 12 and r[1].get("cmd") == "stop_play" for r in REQUESTS),
          "stop_play sent to session 12")

    # ---- 代理缺失：状态/停止幂等，运行会尝试拉起代理 ----
    AGENTS.discard(9)
    status, data = request("GET", "/scripts/status?subsystem=2")
    check(status == 200 and data["agent"] is False and data["running"] is False,
          "status with no agent returns agent=false")
    status, data = request("POST", "/scripts/stop", body={"subsystem": 2})
    check(status == 200 and data["agent"] is False and data["stopped"] is False,
          "stop with no agent is idempotent")
    ENSURED.clear()
    status, data = request("POST", "/scripts/run", body={
        "subsystem": 2, "steps": [{"t": "delay", "ms": 1}], "once": True})
    check(status == 200 and ENSURED == [("003", "003")],
          "run tries to start missing agent")
    check(9 in AGENTS, "mock ensure adds the session")

    # 拉起失败
    AGENTS.discard(7)
    ENSURED.clear()
    old_ensure = api.launcher.ensure_agent
    api.launcher.ensure_agent = lambda sub, log=None: False
    try:
        status, data = request("POST", "/scripts/run", body={
            "subsystem": 1, "steps": [{"t": "delay", "ms": 1}], "once": True})
    finally:
        api.launcher.ensure_agent = old_ensure
    check(status == 503 and data["code"] == "agent_unavailable",
          "run fails with 503 when agent cannot start")
    AGENTS.add(7)

    # ---- 无活动子系统 ----
    api.win32.list_sessions = lambda: [
        {"id": 4, "user": "004", "state": "断开", "active": False}]
    status, data = request("GET", "/subsystems")
    check(status == 200 and data["active_count"] == 0, "no active -> empty list")
    status, data = request("POST", "/scripts/run", body={
        "subsystem": 1, "steps": [{"t": "delay", "ms": 1}]})
    check(status == 404 and data["code"] == "no_active_subsystems",
          "run with no active subsystems -> 404")
    api.win32.list_sessions = lambda: [dict(s) for s in SESSIONS]

    # ---- 方法/路径 ----
    status, data = request("PUT", "/subsystems")
    check(status == 405 and data["code"] == "method_not_allowed",
          "wrong method -> 405")
    status, data = request("GET", "/nope")
    check(status == 404 and data["code"] == "not_found", "unknown path -> 404")

    server.stop()
    check(not MANIFEST.exists(), "api.json removed on stop")
    check(server.port == 0 and server.token == "", "server state reset on stop")

    # ---- 禁用开关 ----
    os.environ["RDPDECK_API_DISABLE"] = "1"
    disabled = api.ScriptApiServer(log=log, manifest_path=TMP / "disabled.json", port=0)
    check(disabled.start() is False and not (TMP / "disabled.json").exists(),
          "RDPDECK_API_DISABLE disables the server")
    os.environ.pop("RDPDECK_API_DISABLE", None)
finally:
    server.stop()

print(f"ALL {PASSED} CHECKS PASSED")
