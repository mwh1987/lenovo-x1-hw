#!/usr/bin/env python3
"""Privilege-dropped Web API backend for lenovo-x1-hw FPK.

Launched by cmd/main via setpriv as nobody:nogroup + NoNewPrivs, listens
strictly on 127.0.0.1:18613, accessed via fnOS native CGI proxy
(/cgi/ThirdParty/lenovo-x1-hw/index.cgi/).
"""

import argparse
import http.server
import json
import os
import pwd
import sys
import time
import urllib.parse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from x1hw_executor import DEFAULT_CONFIG, EXECUTOR_VERSION, sanitize_config

MAX_BODY = 65536
STATUS_CANDIDATES = (
    "/var/lib/lenovo-x1-hw/status.json",
    "/run/lenovo-x1-hw.json",
)
EXECUTOR_BIN = "/usr/local/lib/lenovo-x1-hw/x1hw_executor.py"
ALLOWED_ACTIONS = {
    "toggle_leds",
    "set_leds",
    "locate_disk",
    "test_breath",
    "fan_boost",
    "fan_boost_stop",
    "test_wakealarm",
    "clear_wakealarm",
    "arm_next_wakealarm",
    "beep",
    "poweroff_now",
}


def read_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_json_atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def make_handler(data_dir):
    config_path = os.path.join(data_dir, "config.json")
    action_path = os.path.join(data_dir, "action.json")
    install_src = os.path.join(SCRIPT_DIR, "x1hw_executor.py")

    def get_config():
        raw = read_json_file(config_path)
        if raw is None:
            raw = read_json_file("/etc/lenovo-x1-hw.json")
        return sanitize_config(raw) if raw is not None else sanitize_config(DEFAULT_CONFIG)

    def get_state():
        status = None
        source = None
        for p in STATUS_CANDIDATES:
            s = read_json_file(p)
            if isinstance(s, dict):
                status = s
                source = p
                break

        exec_ver = (status or {}).get("executor_version")
        exec_installed = os.path.isfile(EXECUTOR_BIN)
        exec_outdated = exec_installed and (exec_ver != EXECUTOR_VERSION)
        uid = os.geteuid()
        try:
            api_user = pwd.getpwuid(uid).pw_name
        except KeyError:
            api_user = str(uid)
        return {
            "ok": True,
            "app_version": EXECUTOR_VERSION,
            "managed_mode": True,
            "api_user": api_user,
            "api_uid": uid,
            "api_dropped_priv": (uid != 0),
            "executor_installed": exec_installed,
            "executor_version": exec_ver,
            "executor_outdated": exec_outdated,
            "status_source": source,
            "data_dir": data_dir,
            "install_cmd": f"sudo python3 -I {install_src} --install {data_dir}",
            "uninstall_cmd": f"sudo python3 -I {EXECUTOR_BIN} --uninstall",
            "config": get_config(),
            "status": status or {},
        }

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            sys.stdout.write(f"[x1hw-server] {self.address_string()} - {fmt % args}\n")
            sys.stdout.flush()

        def send_json(self, code, payload):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def read_json_body(self):
            ct = (self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ct:
                return None, (415, "Content-Type must be application/json")
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                return None, (400, "invalid Content-Length")
            if length < 0 or length > MAX_BODY:
                return None, (413, "payload too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    return None, (400, "JSON body must be an object")
                return data, None
            except Exception:
                return None, (400, "invalid JSON")

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path in ("/api/state", "/api/status"):
                self.send_json(200, get_state())
            elif path == "/api/config":
                self.send_json(200, {"ok": True, "config": get_config()})
            elif path == "/api/health":
                self.send_json(200, {"ok": True, "version": EXECUTOR_VERSION})
            else:
                self.send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            body, err = self.read_json_body()
            if err:
                self.send_json(err[0], {"ok": False, "error": err[1]})
                return

            if path == "/api/config":
                cleaned = sanitize_config(body)
                write_json_atomic(config_path, cleaned)
                self.send_json(200, {"ok": True, "config": cleaned})
                return

            if path == "/api/reset-defaults":
                cleaned = sanitize_config(DEFAULT_CONFIG)
                write_json_atomic(config_path, cleaned)
                self.send_json(200, {"ok": True, "config": cleaned})
                return

            if path == "/api/action":
                act = body.get("action")
                if act not in ALLOWED_ACTIONS:
                    self.send_json(400, {"ok": False, "error": "unsupported action"})
                    return
                payload = {
                    "id": f"{int(time.time() * 1000)}",
                    "ts": time.time(),
                    "action": act,
                }
                if act == "set_leds":
                    payload["enabled"] = bool(body.get("enabled", True))
                elif act == "locate_disk":
                    slot = body.get("slot")
                    payload["slot"] = int(slot) if slot in (1, 2, 3, 4, 5, "1", "2", "3", "4", "5") else None
                    payload["seconds"] = max(3, min(60, int(body.get("seconds", 10))))
                elif act == "test_breath":
                    payload["seconds"] = max(3, min(30, int(body.get("seconds", 6))))
                elif act == "fan_boost":
                    payload["seconds"] = max(5, min(120, int(body.get("seconds", 30))))
                elif act == "beep":
                    preset = body.get("preset", "short")
                    payload["preset"] = preset if preset in ("short", "double", "alarm") else "short"
                elif act == "poweroff_now":
                    payload["arm_next"] = bool(body.get("arm_next", True))
                write_json_atomic(action_path, payload)
                self.send_json(200, {"ok": True, "queued": payload})
                return

            self.send_json(404, {"ok": False, "error": "not found"})

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18613)
    parser.add_argument("--data-dir", required=True)
    args = parser.parse_args()

    os.makedirs(args.data_dir, exist_ok=True)
    server = http.server.ThreadingHTTPServer((args.host, args.port), make_handler(args.data_dir))
    print(f"[x1hw-server] listening on http://{args.host}:{args.port} data_dir={args.data_dir}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
