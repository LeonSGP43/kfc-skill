#!/usr/bin/env python3
"""Chrome DevTools helpers for KFC H5 manual auth bootstrap."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from urllib.parse import quote
from pathlib import Path
from typing import Any

import websocket


BASE_URL = "https://order.kfc.com.cn"
HOME_URL = f"{BASE_URL}/preorder-taro/home"
DEFAULT_PROFILE_DIR = Path("state/chrome-profile")
DEFAULT_AUTH_FILE = Path("state/kfc_auth_state.json")
DEFAULT_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


class CdpError(RuntimeError):
    pass


class CdpClient:
    def __init__(self, ws_url: str, timeout: int = 10) -> None:
        self.ws = websocket.create_connection(ws_url, timeout=timeout)
        self.next_id = 1

    def close(self) -> None:
        self.ws.close()

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        msg_id = self.next_id
        self.next_id += 1
        self.ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            response = json.loads(self.ws.recv())
            if response.get("id") != msg_id:
                continue
            if "error" in response:
                raise CdpError(f"{method} failed: {response['error']}")
            return response.get("result") or {}

    def eval_json(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
                "timeout": 5000,
            },
        )
        remote = result.get("result") or {}
        if "value" in remote:
            return remote["value"]
        return None


def abs_path(path: Path) -> Path:
    return path if path.is_absolute() else Path.cwd() / path


def find_free_port(start: int = 9224, limit: int = 50) -> int:
    for port in range(start, start + limit):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.1)
            if sock.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("no free Chrome debugging port found")


def http_json(url: str, timeout: int = 5) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def wait_for_cdp(port: int, timeout: int = 20) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http_json(f"http://127.0.0.1:{port}/json/version", timeout=1)
            return
        except Exception:
            time.sleep(0.3)
    raise TimeoutError(f"Chrome DevTools did not become ready on port {port}")


def cdp_available(port: int) -> bool:
    try:
        http_json(f"http://127.0.0.1:{port}/json/version", timeout=1)
        return True
    except Exception:
        return False


def discover_cdp_ports(start: int = 9224, limit: int = 50) -> list[int]:
    ports: list[int] = []
    for port in range(start, start + limit):
        if cdp_available(port):
            ports.append(port)
    return ports


def open_cdp_page(port: int, url: str) -> None:
    quoted = quote(url, safe=":/?&=%#")
    try:
        http_json(f"http://127.0.0.1:{port}/json/new?{quoted}", timeout=3)
    except Exception:
        # Older Chrome builds sometimes refuse /json/new unless a blank page
        # exists; navigating the first page is good enough for login capture.
        pages = http_json(f"http://127.0.0.1:{port}/json/list", timeout=3)
        for page in pages:
            page_id = page.get("id")
            if page.get("type") == "page" and page_id:
                http_json(f"http://127.0.0.1:{port}/json/activate/{page_id}", timeout=3)
                ws_url = page.get("webSocketDebuggerUrl")
                if ws_url:
                    client = CdpClient(ws_url)
                    try:
                        client.call("Page.navigate", {"url": url})
                    finally:
                        client.close()
                    return
        raise


def launch_or_reuse_chrome(chrome: Path, profile_dir: Path, port: int, url: str) -> int:
    if port and cdp_available(port):
        open_cdp_page(port, url)
        return port
    if not port:
        existing = discover_cdp_ports()
        if existing:
            open_cdp_page(existing[0], url)
            return existing[0]
        port = find_free_port()
    launch_chrome(chrome, profile_dir, port, url)
    wait_for_cdp(port)
    open_cdp_page(port, url)
    return port


def launch_chrome(chrome: Path, profile_dir: Path, port: int, url: str) -> subprocess.Popen[Any]:
    profile_dir.mkdir(parents=True, exist_ok=True)
    chrome_args = [
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--new-window",
        "--window-size=430,920",
        url,
    ]
    if sys.platform == "darwin" and chrome.name == "Google Chrome":
        cmd = ["open", "-na", "Google Chrome", "--args", *chrome_args]
    else:
        cmd = [str(chrome), *chrome_args]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def get_page_ws_url(port: int) -> str:
    pages = http_json(f"http://127.0.0.1:{port}/json/list")
    for page in pages:
        if page.get("type") == "page" and "order.kfc.com.cn" in (page.get("url") or ""):
            return page["webSocketDebuggerUrl"]
    for page in pages:
        if page.get("type") == "page":
            return page["webSocketDebuggerUrl"]
    raise RuntimeError("no debuggable Chrome page found")


def dump_storage(client: CdpClient) -> dict[str, Any]:
    script = r"""
(() => {
  const dump = (store) => {
    const out = {};
    for (let i = 0; i < store.length; i++) {
      const key = store.key(i);
      out[key] = store.getItem(key);
    }
    return out;
  };
  const safeJson = (text) => {
    try { return JSON.parse(text); } catch (_) { return null; }
  };
  return {
    href: location.href,
    title: document.title,
    bodyText: (document.body && document.body.innerText || "").slice(0, 2000),
    documentCookie: document.cookie,
    localStorage: dump(localStorage),
    sessionStorage: dump(sessionStorage),
    stateJson: safeJson(sessionStorage.getItem("__STATE") || localStorage.getItem("__STATE") || "")
  };
})()
"""
    return client.eval_json(script) or {}


def collect_cookies(client: CdpClient) -> list[dict[str, Any]]:
    client.call("Network.enable")
    try:
        return client.call("Network.getAllCookies").get("cookies") or []
    except CdpError:
        return client.call("Storage.getCookies").get("cookies") or []


def parse_json_maybe(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "[{":
        return value
    try:
        return json.loads(text)
    except Exception:
        return value


def find_candidates(value: Any, path: str = "") -> dict[str, list[dict[str, str]]]:
    interesting = ("ticket", "token", "userCode", "user_code", "payUserId", "phone", "openid")
    found: dict[str, list[dict[str, str]]] = {key: [] for key in interesting}
    value = parse_json_maybe(value)
    if isinstance(value, dict):
        for key, child in value.items():
            next_path = f"{path}.{key}" if path else str(key)
            lowered = str(key).lower()
            for target in interesting:
                if lowered == target.lower() or lowered.endswith(target.lower()):
                    if child not in (None, ""):
                        found[target].append({"path": next_path, "value": str(child)})
            child_found = find_candidates(child, next_path)
            for target, entries in child_found.items():
                found[target].extend(entries)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_found = find_candidates(child, f"{path}[{index}]")
            for target, entries in child_found.items():
                found[target].extend(entries)
    elif isinstance(value, str):
        parsed = parse_json_maybe(value)
        if parsed is not value:
            child_found = find_candidates(parsed, path)
            for target, entries in child_found.items():
                found[target].extend(entries)
    return found


def first_candidate(candidates: dict[str, list[dict[str, str]]], *names: str) -> str:
    for name in names:
        entries = candidates.get(name) or []
        if entries:
            return entries[0]["value"]
    return ""


def redact(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}...{value[-4:]}"


def capture_auth_state(profile_dir: Path, auth_file: Path, port: int) -> dict[str, Any]:
    ws_url = get_page_ws_url(port)
    client = CdpClient(ws_url)
    try:
        storage = dump_storage(client)
        cookies = collect_cookies(client)
    finally:
        client.close()

    candidates = find_candidates(
        {
            "localStorage": storage.get("localStorage") or {},
            "sessionStorage": storage.get("sessionStorage") or {},
            "stateJson": storage.get("stateJson") or {},
            "cookies": {item.get("name"): item.get("value") for item in cookies},
        }
    )
    summary = {
        "ticket": first_candidate(candidates, "ticket", "token"),
        "userCode": first_candidate(candidates, "userCode", "user_code"),
        "payUserId": first_candidate(candidates, "payUserId"),
        "phone": first_candidate(candidates, "phone"),
        "openid": first_candidate(candidates, "openid"),
    }
    state = {
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "baseUrl": BASE_URL,
        "profileDir": str(profile_dir),
        "currentPage": {
            "href": storage.get("href"),
            "title": storage.get("title"),
            "bodyTextPreview": storage.get("bodyText"),
        },
        "cookies": cookies,
        "localStorage": storage.get("localStorage") or {},
        "sessionStorage": storage.get("sessionStorage") or {},
        "stateJson": storage.get("stateJson"),
        "candidates": candidates,
        "summary": summary,
        "paymentPwd": None,
    }
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    auth_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(auth_file, 0o600)
    return state


def print_summary(state: dict[str, Any]) -> None:
    summary = state.get("summary") or {}
    print("saved:", state.get("createdAt"))
    print("page:", (state.get("currentPage") or {}).get("href"))
    for key in ("ticket", "userCode", "payUserId", "phone", "openid"):
        print(f"{key}: {redact(str(summary.get(key) or ''))}")
    print("cookies:", len(state.get("cookies") or []))


def load_auth_state(auth_file: Path) -> dict[str, Any]:
    return json.loads(auth_file.read_text(encoding="utf-8"))


def bootstrap_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Open KFC H5 for manual login and save auth state")
    parser.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR))
    parser.add_argument("--auth-file", default=str(DEFAULT_AUTH_FILE))
    parser.add_argument("--chrome", default=str(DEFAULT_CHROME))
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--url", default=HOME_URL)
    args = parser.parse_args(argv)

    chrome = Path(args.chrome)
    if not chrome.exists():
        raise SystemExit(f"Chrome not found: {chrome}")
    profile_dir = abs_path(Path(args.profile_dir))
    auth_file = abs_path(Path(args.auth_file))

    port = args.port or 0
    print("Opening or reusing debuggable Chrome")
    print(f"Profile: {profile_dir}")
    port = launch_or_reuse_chrome(chrome, profile_dir, port, args.url)
    print(f"Chrome DevTools: http://127.0.0.1:{port}")
    print("Log in inside the opened KFC page. After the page shows your account/login success, return here.")
    input("Press Enter to capture and save auth state...")

    state = capture_auth_state(profile_dir, auth_file, port)
    print(f"Auth state written to {auth_file}")
    print_summary(state)
    print("Note: paymentPwd is intentionally not captured.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(bootstrap_main())
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        raise SystemExit(130)
