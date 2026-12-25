#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FPK_SRC="$ROOT/fpk"
DIST_DIR="$ROOT/dist"
FNPACK="${FNPACK:-/usr/local/bin/fnpack}"

if [ ! -x "$FNPACK" ]; then
  echo "错误：未找到 fnpack：$FNPACK" >&2
  exit 1
fi

get_manifest() {
  local key="$1"
  grep -E "^${key}[[:space:]]*=" "$FPK_SRC/manifest" | head -n1 | awk -F '=' '{print $2}' | tr -d ' \r'
}

APPNAME="$(get_manifest appname)"
VERSION="$(get_manifest version)"
PLATFORM="$(get_manifest platform)"
OUT_FILE="$DIST_DIR/${APPNAME}_${VERSION}_${PLATFORM}.fpk"

echo "==> 构建 ${APPNAME} v${VERSION} (${PLATFORM})"

# 1. 执行权限与清理
chmod +x "$FPK_SRC"/cmd/* "$FPK_SRC"/app/src/*.py
rm -rf "$FPK_SRC/app/src/__pycache__"

# 2. 静态语法校验
echo "==> 运行语法校验..."
python3 -m py_compile "$FPK_SRC/app/src/x1hw_executor.py" "$FPK_SRC/app/src/x1hw_server.py"
if command -v node >/dev/null 2>&1; then
  node --check "$FPK_SRC/app/ui/app.js"
fi
for f in "$FPK_SRC"/cmd/*; do
  bash -n "$f"
done

# 3. 后端 API & 统一网关 Unix Socket 冒烟测试
echo "==> 运行 API 与 Unix Socket 网关冒烟测试..."
ROOT_ENV="$ROOT" APP_VER="$VERSION" python3 - <<'PY'
import http.client, json, os, shutil, socket, subprocess, sys, tempfile, time

base = os.environ["ROOT_ENV"]
ver = os.environ["APP_VER"]
tmp = tempfile.mkdtemp(prefix="x1hw_smoke_")
sock_path = os.path.join(tmp, "app.sock")
ui_dir = os.path.join(base, "fpk/app/ui")
proc = None

class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self._sock_path = path
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._sock_path)

try:
    proc = subprocess.Popen(
        [sys.executable, os.path.join(base, "fpk/app/src/x1hw_server.py"),
         "--socket", sock_path, "--data-dir", tmp,
         "--static-dir", ui_dir, "--gateway-prefix", "/app/lenovo-x1-hw"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    for _ in range(30):
        if os.path.exists(sock_path):
            break
        time.sleep(0.1)
    assert os.path.exists(sock_path), "app.sock not created"

    def req(method, path, data=None, headers=None):
        conn = UnixHTTPConnection(sock_path)
        hdrs = dict(headers or {})
        body = None
        if data is not None:
            if isinstance(data, bytes):
                body = data
            else:
                body = json.dumps(data).encode()
                hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), raw

    # Trailing slash redirect
    code, hdrs, _ = req("GET", "/app/lenovo-x1-hw")
    assert code == 302 and hdrs.get("Location") == "/app/lenovo-x1-hw/", (code, hdrs)

    # Static UI & traversal protection
    code, hdrs, raw = req("GET", "/app/lenovo-x1-hw/")
    assert code == 200 and b"<!DOCTYPE html>" in raw, code
    code, _, _ = req("GET", "/app/lenovo-x1-hw/../manifest")
    assert code in (400, 403), code
    code, _, _ = req("GET", "/app/lenovo-x1-hw/config")
    assert code == 403, code

    # Gateway admin enforcement
    code, _, _ = req("GET", "/app/lenovo-x1-hw/api/state", headers={"X-Trim-Isadmin": "false"})
    assert code == 403, code

    # API health / state / config clamping (low PWM floor 20)
    code, _, raw = req("GET", "/app/lenovo-x1-hw/api/health", headers={"X-Trim-Isadmin": "true"})
    d = json.loads(raw)
    assert code == 200 and d["ok"] and d["version"] == ver and d["gateway_mode"] is True, (code, d)

    code, _, raw = req("GET", "/app/lenovo-x1-hw/api/state", headers={"X-Trim-Isadmin": "true"})
    d = json.loads(raw)
    assert code == 200 and d["ok"] and d["gateway_mode"] is True, (code, d)

    code, _, _ = req("POST", "/app/lenovo-x1-hw/api/config", b"x=1", headers={"Content-Type": "text/plain", "X-Trim-Isadmin": "true"})
    assert code == 415, code

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/config", {"fan": {"min_pwm": 5, "fallback_pwm": 999}}, headers={"X-Trim-Isadmin": "true"})
    d = json.loads(raw)
    assert code == 200 and d["config"]["fan"]["min_pwm"] == 20 and d["config"]["fan"]["fallback_pwm"] == 255, (code, d)

    code, _, _ = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "unsupported"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 400, code

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "led_test", "target": "disk1_orange", "seconds": 5}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["target"] == "disk1_orange"

    code, _, _ = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "led_test", "target": "bad_led"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 400, code

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "beep", "freq_hz": 5000, "duration_ms": 100}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["freq_hz"] == 3000

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "beep", "preset": "ok"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["preset"] == "ok"

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "test_journal_alert", "category": "storage_io"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["category"] == "storage_io"

    code, _, _ = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "test_journal_alert", "category": "bogus"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 400

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "clear_journal_alert"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "test_fnos_alert", "category": "fnos_storage"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["category"] == "fnos_storage"

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "clear_all_alerts"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/config", {"alerts": {"enabled": False, "hold_mode": "1h", "vbat_daytime_led": False}, "buzzer": {"reset_beep": True, "quiet_at_night": True}, "journal_watch": {"enabled": True, "ssh_threshold": 1}, "fnos_events": {"enabled": True, "poll_interval_sec": 3}}, headers={"X-Trim-Isadmin": "true"})
    d = json.loads(raw)
    assert code == 200 and d["config"]["alerts"]["hold_mode"] == "1h" and d["config"]["journal_watch"]["ssh_threshold"] == 2 and d["config"]["fnos_events"]["poll_interval_sec"] == 10

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "zram_set_swappiness", "swappiness": 120}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["swappiness"] == 120

    code, _, _ = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "zram_set_swappiness", "swappiness": 250}, headers={"X-Trim-Isadmin": "true"})
    assert code == 400

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "zram_apply", "enabled": True, "size_mb": 99999, "algo": "zstd", "swappiness": 250}, headers={"X-Trim-Isadmin": "true"})
    q = json.loads(raw)["queued"]
    assert code == 200 and q["size_mb"] == 4096 and q["algo"] == "zstd" and q["swappiness"] == 200, (code, q)

    code, _, _ = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "zram_apply", "enabled": True, "size_mb": 1024, "algo": "bad;algo", "swappiness": 100}, headers={"X-Trim-Isadmin": "true"})
    assert code == 400

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "fan_calibrate"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["action"] == "fan_calibrate"

    code, _, _ = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "set_bootnext", "boot_num": "ZZZZ"}, headers={"X-Trim-Isadmin": "true"})
    assert code == 400

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/action", {"action": "set_bootnext", "boot_num": "0005", "reboot": False}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["queued"]["boot_num"] == "0005"

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/config", {"fan": {"manual_enabled": True, "manual_pwm": 10}, "buttons": {"power_double_action": "toggle_fan_mode", "power_double_window_sec": 0.45}, "power_estimate": {"base_overhead_w": 7.5, "price_per_kwh": 0.6}}, headers={"X-Trim-Isadmin": "true"})
    dc = json.loads(raw)["config"]
    assert code == 200 and dc["fan"]["manual_enabled"] is True and dc["fan"]["manual_pwm"] == 20 and dc["buttons"]["power_double_action"] == "toggle_fan_mode" and dc["power_estimate"]["base_overhead_w"] == 7.5, dc

    code, _, raw = req("POST", "/app/lenovo-x1-hw/api/reset-defaults", {}, headers={"X-Trim-Isadmin": "true"})
    assert code == 200 and json.loads(raw)["config"]["fan"]["min_pwm"] == 65
    print("    Unix Socket Gateway API smoke test OK")
finally:
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()
    shutil.rmtree(tmp, ignore_errors=True)
PY

# 4. 再次清理 __pycache__ 后打包
rm -rf "$FPK_SRC/app/src/__pycache__"
mkdir -p "$DIST_DIR"
rm -f "$DIST_DIR/${APPNAME}.fpk" "$OUT_FILE"

echo "==> 执行 fnpack build..."
(cd "$DIST_DIR" && "$FNPACK" build -d "$FPK_SRC")
if [ -f "$DIST_DIR/${APPNAME}.fpk" ]; then
  mv -f "$DIST_DIR/${APPNAME}.fpk" "$OUT_FILE"
fi

echo "==> 构建完成："
ls -lh "$OUT_FILE"
sha256sum "$OUT_FILE"
