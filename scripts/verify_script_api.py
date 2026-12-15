#!/usr/bin/env python3
"""脚本接口简易验证程序（只用标准库）。

运行前提：RdpDeck 主界面（Qt 或 Tk）正在运行；至少有一个活动子系统。

默认流程（不注入任何输入）：
  1. GET  /api/v1/subsystems       列出活动子系统与 1 起编号
  2. POST /api/v1/scripts/run      在选中子系统上跑一个一次性 delay 脚本
  3. GET  /api/v1/scripts/status   轮询到脚本结束
  4. POST /api/v1/scripts/stop     验证停止接口

真实点击测试（可选）：
  python scripts/verify_script_api.py --subsystem 1 --click 640 360

用法见 docs/script-api.md。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API_BASE = "/api/v1"


def _manifest_candidates() -> list[Path]:
    explicit = os.environ.get("RDPDECK_API_MANIFEST", "").strip()
    if explicit:
        return [Path(explicit)]
    home = os.environ.get("RDPDECK_HOME", "").strip()
    if home:
        return [Path(home) / "api.json"]
    candidates = [Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "RdpDeck" / "api.json"]
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        candidates.append(Path(local) / "RdpDeck" / "api.json")
    return candidates


def find_manifest(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise SystemExit(f"找不到接口描述文件：{path}")
        return path
    for path in _manifest_candidates():
        if path.is_file():
            return path
    tried = "\n  ".join(str(p) for p in _manifest_candidates())
    raise SystemExit(
        "找不到 RdpDeck 脚本接口描述文件 api.json。\n"
        "请确认 RdpDeck 主界面正在运行（脚本接口随主界面启动）。\n"
        f"已查找：\n  {tried}")


def load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"读取接口描述文件失败：{exc}") from exc
    if not isinstance(data, dict) or "port" not in data or "token" not in data:
        raise SystemExit(f"接口描述文件格式不对：{path}")
    data.setdefault("host", "127.0.0.1")
    data.setdefault("base_path", API_BASE)
    return data


def api_call(manifest: dict, method: str, path: str, body=None,
             timeout: float = 15.0) -> tuple[int, dict]:
    url = (f"http://{manifest['host']}:{int(manifest['port'])}"
           f"{manifest.get('base_path', API_BASE)}{path}")
    data = None
    headers = {"X-RdpDeck-Token": str(manifest["token"]),
               "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(
            f"无法连接脚本接口 {url}：{exc}\n"
            "请确认 RdpDeck 主界面正在运行，并且 api.json 来自当前实例。") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        payload = {"ok": False, "error": raw[:300].decode("utf-8", "replace")}
    if not isinstance(payload, dict):
        payload = {"ok": False, "error": "响应不是 JSON 对象"}
    return status, payload


def print_subsystems(data: dict) -> None:
    entries = data.get("subsystems") or []
    print(f"活动子系统：{len(entries)} 个")
    for entry in entries:
        print(f"  {entry.get('index')}. {entry.get('name')} "
              f"(账号 {entry.get('user')} / 会话 #{entry.get('session_id')})")
    if not entries:
        print("  （无）")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(description="RdpDeck 脚本接口简易验证")
    parser.add_argument("--manifest", help="api.json 路径（默认自动查找）")
    parser.add_argument("--subsystem", type=int, default=1,
                        help="活动子系统编号（1 起，默认 1）")
    parser.add_argument("--list", action="store_true",
                        help="只列出活动子系统，不运行脚本")
    parser.add_argument("--click", nargs=2, type=int, metavar=("X", "Y"),
                        help="运行一次真实点击（子系统桌面坐标）；不给则跑延时空脚本")
    parser.add_argument("--timeout", type=float, default=15.0,
                        help="单次 HTTP 请求超时秒数（默认 15）")
    args = parser.parse_args()

    manifest_path = find_manifest(args.manifest)
    manifest = load_manifest(manifest_path)
    base = f"http://{manifest['host']}:{int(manifest['port'])}{manifest.get('base_path', API_BASE)}"
    print(f"接口：{base}  （令牌文件：{manifest_path}）")

    status, data = api_call(manifest, "GET", "/subsystems", timeout=args.timeout)
    if status != 200 or not data.get("ok"):
        print(f"FAIL  /subsystems -> HTTP {status}: {data}")
        return 1
    print_subsystems(data)
    if args.list:
        return 0
    entries = data.get("subsystems") or []
    if not entries:
        print("FAIL  当前没有活动子系统：请先在 RdpDeck 中登录一个子系统。")
        return 2
    target = next((e for e in entries if e.get("index") == args.subsystem), None)
    if target is None:
        print(f"FAIL  活动子系统编号 {args.subsystem} 不存在（当前 1..{len(entries)}）。")
        return 2

    if args.click:
        x, y = args.click
        steps = [{"t": "click", "x": x, "y": y, "button": "left"}]
        label = f"click ({x},{y})"
    else:
        steps = [{"t": "delay", "ms": 300}]
        label = "delay 300ms"
    print(f"目标：{target.get('name')} (账号 {target.get('user')} / 会话 #{target.get('session_id')})")
    print(f"运行一次性脚本：{label}")

    status, run = api_call(manifest, "POST", "/scripts/run", body={
        "subsystem": args.subsystem,
        "steps": steps,
        "jitter": 0,
        "delay_min": 0,
        "delay_max": 0,
        "once": True,
    }, timeout=max(args.timeout, 30.0))
    if status != 200 or not run.get("ok"):
        print(f"FAIL  /scripts/run -> HTTP {status}: {run}")
        return 1
    print(f"脚本已启动：{run}")

    deadline = time.monotonic() + 10.0
    last = None
    while time.monotonic() < deadline:
        status, data = api_call(
            manifest, "GET", f"/scripts/status?subsystem={args.subsystem}",
            timeout=args.timeout)
        if status != 200 or not data.get("ok"):
            print(f"FAIL  /scripts/status -> HTTP {status}: {data}")
            return 1
        last = data
        if not data.get("running"):
            break
        time.sleep(0.25)
    if last is None:
        print("FAIL  没有拿到脚本状态")
        return 1
    print(f"状态：running={last.get('running')} clicks={last.get('clicks')} "
          f"clicked={last.get('clicked')} failed={last.get('failed')} "
          f"channel={last.get('channel') or '-'} error={last.get('error') or '-'}")
    if last.get("running"):
        print("WARN  10 秒内脚本仍在运行，将调用 stop 停止")

    status, stopped = api_call(
        manifest, "POST", "/scripts/stop",
        body={"subsystem": args.subsystem}, timeout=args.timeout)
    if status != 200 or not stopped.get("ok"):
        print(f"FAIL  /scripts/stop -> HTTP {status}: {stopped}")
        return 1
    print(f"已停止：{stopped}")
    print("PASS")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"FAIL  {exc}")
        raise SystemExit(1)
    except KeyboardInterrupt:
        raise SystemExit(130)
