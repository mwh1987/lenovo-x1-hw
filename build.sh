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
chmod +x "$FPK_SRC"/cmd/* "$FPK_SRC/app/ui/index.cgi" "$FPK_SRC"/app/src/*.py
rm -rf "$FPK_SRC/app/src/__pycache__"

# 2. 静态语法校验
echo "==> 运行语法校验..."
python3 -m py_compile "$FPK_SRC/app/src/x1hw_executor.py" "$FPK_SRC/app/src/x1hw_server.py"
if command -v node >/dev/null 2>&1; then
  node --check "$FPK_SRC/app/ui/app.js"
fi
for f in "$FPK_SRC"/cmd/* "$FPK_SRC/app/ui/index.cgi"; do
  bash -n "$f"
done

# 3. 后端 API 冒烟测试
echo "==> 运行 API 冒烟测试..."
ROOT_ENV="$ROOT" APP_VER="$VERSION" python3 - <<'PY'
import json, os, shutil, socket, subprocess, sys, tempfile, time, urllib.error, urllib.request

base = os.environ["ROOT_ENV"]
ver = os.environ["APP_VER"]
tmp = tempfile.mkdtemp(prefix="x1hw_smoke_")
proc = None
try:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, os.path.join(base, "fpk/app/src/x1hw_server.py"),
         "--host", "127.0.0.1", "--port", str(port), "--data-dir", tmp],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    time.sleep(0.5)
    url = f"http://127.0.0.1:{port}"

    def req(method, path, data=None, ct="application/json"):
        body = None if data is None else (data if isinstance(data, bytes) else json.dumps(data).encode())
        headers = {"Content-Type": ct} if data is not None else {}
        r = urllib.request.Request(url + path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    code, d = req("GET", "/api/health")
    assert code == 200 and d["ok"] and d["version"] == ver, (code, d)
    code, d = req("GET", "/api/state")
    assert code == 200 and d["ok"] and "install_cmd" in d, (code, d)
    code, _ = req("POST", "/api/config", b"x=1", ct="text/plain")
    assert code == 415
    code, d = req("POST", "/api/config", {"fan": {"min_pwm": 1, "fallback_pwm": 999}})
    assert code == 200 and d["config"]["fan"]["min_pwm"] == 50 and d["config"]["fan"]["fallback_pwm"] == 255
    code, _ = req("POST", "/api/action", {"action": "unsupported"})
    assert code == 400
    code, d = req("POST", "/api/reset-defaults", {})
    assert code == 200 and d["config"]["fan"]["min_pwm"] == 65
    print("    API smoke test OK")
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
