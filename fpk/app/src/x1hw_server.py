#!/usr/bin/env python3
"""Privilege-dropped Web API & static UI server for lenovo-x1-hw FPK.

Production mode (fnOS Unified Gateway):
  - cmd/main binds ${TRIM_APPDEST}/app.sock (owned nobody:www-data, mode 0660),
    marks the listening socket inheritable, and execs this server via
    setpriv --reuid=65534 --regid=65534 --clear-groups --no-new-privs.
  - Serves static UI assets + /api/* under /app/lenovo-x1-hw/ with zero TCP port.
  - Validates X-Trim-Isadmin when forwarded by fnOS Unified Gateway.

Local/smoke-test mode:
  - Supports --host / --port (TCP loopback) or --socket <path>.
"""

import argparse
import http.server
import json
import os
import pwd
import socket
import socketserver
import sys
import time
import urllib.parse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from x1hw_executor import (
    BEEP_PRESETS,
    BOOT_NUM_RE,
    DEFAULT_CONFIG,
    EXECUTOR_VERSION,
    FNOS_EVENT_LABELS,
    JOURNAL_LABELS,
    LED_TEST_TARGETS,
    ZRAM_ALGO_RE,
    ZRAM_MAX_SIZE_MB,
    ZRAM_MIN_SIZE_MB,
    sanitize_config,
)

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
    "led_test",
    "fan_boost",
    "fan_boost_stop",
    "fan_calibrate",
    "fan_calibrate_stop",
    "set_bootnext",
    "clear_bootnext",
    "test_wakealarm",
    "clear_wakealarm",
    "arm_next_wakealarm",
    "beep",
    "clear_journal_alert",
    "clear_all_alerts",
    "test_journal_alert",
    "test_fnos_alert",
    "zram_set_swappiness",
    "zram_apply",
    "poweroff_now",
}

STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".ico": "image/x-icon",
}
DENIED_STATIC_NAMES = {"config", "index.cgi"}


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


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


def normalize_prefix(prefix):
    if not prefix:
        return ""
    p = "/" + prefix.strip("/")
    return "" if p == "/" else p


def make_handler(data_dir, static_dir=None, gateway_prefix="", gateway_mode=False):
    config_path = os.path.join(data_dir, "config.json")
    action_path = os.path.join(data_dir, "action.json")
    install_src = os.path.join(SCRIPT_DIR, "x1hw_executor.py")
    real_static_dir = os.path.realpath(static_dir) if static_dir and os.path.isdir(static_dir) else None
    prefix = normalize_prefix(gateway_prefix)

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
            "gateway_mode": gateway_mode,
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
        def address_string(self):
            if isinstance(self.client_address, tuple) and self.client_address:
                return str(self.client_address[0])
            return "unix"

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

        def check_gateway_admin(self):
            if not gateway_mode:
                return True
            hdr = self.headers.get("X-Trim-Isadmin")
            if hdr is not None and hdr.strip().lower() != "true":
                self.send_json(403, {"ok": False, "error": "admin required"})
                return False
            return True

        def strip_prefix(self, raw_path):
            if prefix:
                if raw_path == prefix:
                    return None  # needs trailing-slash redirect
                if raw_path.startswith(prefix + "/"):
                    return raw_path[len(prefix):]
            return raw_path

        def serve_static(self, rel_path):
            if not real_static_dir:
                self.send_json(404, {"ok": False, "error": "not found"})
                return
            decoded = urllib.parse.unquote(rel_path)
            if "\x00" in decoded or "\\" in decoded:
                self.send_json(400, {"ok": False, "error": "bad path"})
                return
            if decoded in ("", "/"):
                decoded = "/index.html"
            parts = [p for p in decoded.split("/") if p]
            if any(p == ".." or p.startswith(".") for p in parts):
                self.send_json(400, {"ok": False, "error": "bad path"})
                return
            if len(parts) == 1 and parts[0] in DENIED_STATIC_NAMES:
                self.send_json(403, {"ok": False, "error": "forbidden"})
                return
            candidate = os.path.join(real_static_dir, *parts)
            if os.path.islink(candidate):
                self.send_json(403, {"ok": False, "error": "forbidden"})
                return
            real_target = os.path.realpath(candidate)
            if not real_target.startswith(real_static_dir + os.sep):
                self.send_json(403, {"ok": False, "error": "forbidden"})
                return
            ext = os.path.splitext(real_target)[1].lower()
            mime = STATIC_MIME.get(ext)
            if not mime or not os.path.isfile(real_target):
                self.send_json(404, {"ok": False, "error": "not found"})
                return
            try:
                with open(real_target, "rb") as f:
                    data = f.read()
            except OSError:
                self.send_json(404, {"ok": False, "error": "not found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache" if ext in (".html", ".js", ".css") else "public, max-age=3600")
            self.end_headers()
            self.wfile.write(data)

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
            raw_path = urllib.parse.urlparse(self.path).path
            path = self.strip_prefix(raw_path)
            if path is None:
                self.send_response(302)
                self.send_header("Location", prefix + "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if path.startswith("/api/"):
                if not self.check_gateway_admin():
                    return
                if path in ("/api/state", "/api/status"):
                    self.send_json(200, get_state())
                elif path == "/api/config":
                    self.send_json(200, {"ok": True, "config": get_config()})
                elif path == "/api/health":
                    self.send_json(200, {"ok": True, "version": EXECUTOR_VERSION, "gateway_mode": gateway_mode})
                else:
                    self.send_json(404, {"ok": False, "error": "not found"})
                return

            self.serve_static(path)

        def do_POST(self):
            raw_path = urllib.parse.urlparse(self.path).path
            path = self.strip_prefix(raw_path) or raw_path
            if not self.check_gateway_admin():
                return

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
                elif act == "led_test":
                    target = str(body.get("target") or "stop")
                    if target != "stop" and target not in LED_TEST_TARGETS:
                        self.send_json(400, {"ok": False, "error": "unsupported led target"})
                        return
                    payload["target"] = target
                    payload["seconds"] = max(3, min(30, int(body.get("seconds", 5))))
                elif act == "fan_boost":
                    payload["seconds"] = max(5, min(120, int(body.get("seconds", 30))))
                elif act == "set_bootnext":
                    bn = str(body.get("boot_num") or "").strip().upper()
                    if not BOOT_NUM_RE.match(bn):
                        self.send_json(400, {"ok": False, "error": "invalid boot_num"})
                        return
                    payload["boot_num"] = bn
                    payload["reboot"] = bool(body.get("reboot", False))
                elif act == "beep":
                    if body.get("freq_hz") is not None:
                        try:
                            payload["freq_hz"] = max(300, min(3000, int(body.get("freq_hz"))))
                            payload["duration_ms"] = max(40, min(500, int(body.get("duration_ms", 180))))
                        except (TypeError, ValueError):
                            self.send_json(400, {"ok": False, "error": "invalid beep params"})
                            return
                    else:
                        preset = body.get("preset", "short")
                        payload["preset"] = preset if preset in BEEP_PRESETS else "short"
                elif act == "test_journal_alert":
                    cat = str(body.get("category") or "storage_io")
                    if cat not in JOURNAL_LABELS:
                        self.send_json(400, {"ok": False, "error": "unsupported journal category"})
                        return
                    payload["category"] = cat
                elif act == "test_fnos_alert":
                    cat = str(body.get("category") or "fnos_storage")
                    if cat not in FNOS_EVENT_LABELS:
                        self.send_json(400, {"ok": False, "error": "unsupported fnos event category"})
                        return
                    payload["category"] = cat
                elif act == "zram_set_swappiness":
                    try:
                        sw = int(body.get("swappiness"))
                    except (TypeError, ValueError):
                        self.send_json(400, {"ok": False, "error": "invalid swappiness"})
                        return
                    if sw < 0 or sw > 200:
                        self.send_json(400, {"ok": False, "error": "swappiness must be 0..200"})
                        return
                    payload["swappiness"] = sw
                elif act == "zram_apply":
                    try:
                        size_mb = int(body.get("size_mb", 1024))
                        sw = int(body.get("swappiness", 100))
                    except (TypeError, ValueError):
                        self.send_json(400, {"ok": False, "error": "invalid zram numeric params"})
                        return
                    algo = str(body.get("algo") or "lz4").strip().lower()
                    if not ZRAM_ALGO_RE.match(algo):
                        self.send_json(400, {"ok": False, "error": "invalid zram algorithm"})
                        return
                    payload["enabled"] = bool(body.get("enabled", True))
                    payload["size_mb"] = max(ZRAM_MIN_SIZE_MB, min(ZRAM_MAX_SIZE_MB, size_mb))
                    payload["algo"] = algo
                    payload["swappiness"] = max(0, min(200, sw))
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
    parser.add_argument("--socket", default="")
    parser.add_argument("--listen-fd", type=int, default=None)
    parser.add_argument("--static-dir", default=os.path.join(os.path.dirname(SCRIPT_DIR), "ui"))
    parser.add_argument("--gateway-prefix", default="/app/lenovo-x1-hw")
    parser.add_argument("--data-dir", required=True)
    args = parser.parse_args()

    os.makedirs(args.data_dir, exist_ok=True)
    gateway_mode = (args.listen_fd is not None) or bool(args.socket)
    handler = make_handler(
        args.data_dir,
        static_dir=args.static_dir,
        gateway_prefix=args.gateway_prefix,
        gateway_mode=gateway_mode,
    )

    created_sock = None
    if args.listen_fd is not None:
        server = ThreadingUnixHTTPServer("app.sock", handler, bind_and_activate=False)
        server.socket = socket.fromfd(args.listen_fd, socket.AF_UNIX, socket.SOCK_STREAM)
        os.close(args.listen_fd)
        print(f"[x1hw-server] listening on inherited unix fd={args.listen_fd} prefix={args.gateway_prefix} data_dir={args.data_dir}", flush=True)
    elif args.socket:
        if os.path.exists(args.socket):
            os.unlink(args.socket)
        server = ThreadingUnixHTTPServer(args.socket, handler)
        created_sock = args.socket
        print(f"[x1hw-server] listening on unix:{args.socket} prefix={args.gateway_prefix} data_dir={args.data_dir}", flush=True)
    else:
        server = http.server.ThreadingHTTPServer((args.host, args.port), handler)
        print(f"[x1hw-server] listening on http://{args.host}:{args.port} data_dir={args.data_dir}", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if created_sock and os.path.exists(created_sock):
            try:
                os.unlink(created_sock)
            except OSError:
                pass


if __name__ == "__main__":
    main()
