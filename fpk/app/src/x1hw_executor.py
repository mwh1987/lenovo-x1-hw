#!/usr/bin/env python3
"""Root hardware executor for Lenovo X1 Personal Cloud (fnOS FPK: lenovo-x1-hw).

Version: 1.1.1

Architecture (Option A: Zero-SSH App Center managed + privilege-dropped API):
  - Installed, upgraded, and uninstalled automatically by fnOS App Center hooks
    (cmd/install_init, install_callback, upgrade_callback, uninstall_init).
  - Refuses non-Lenovo X1 hardware (requires ITE IT8613E 0x8613 + INT3453:00).
  - Runs as a standalone root systemd service (lenovo-x1-hw.service) from
    /usr/local/lib/lenovo-x1-hw/ (immutable root copy, independent of /vol1).
  - Web API (x1hw_server.py) drops privileges to nobody:nogroup + NoNewPrivs.
  - Reads validated config & one-shot actions from <data_dir>/{config,action}.json
    (refuses symlinks, strictly clamps every field).
  - Writes world-readable status JSON atomically to /var/lib/lenovo-x1-hw/status.json
    (and mirrors /run/lenovo-x1-hw.json for CLI convenience).
  - Hardware safety:
      * Zero /dev/mem, zero gcc/dkms, zero disk-waking SMART polls
      * Strict IT8613E (0x8613) guard before any SuperIO or EC port access
      * No unsafe GPIO base fallback if INT3453:00 is missing
      * PCI physical ATA paths (immune to hostN renumbering)
      * Global threading.Lock around all /dev/port SuperIO & EC accesses
      * Auto-yields EC fan control if kernel `it87` module is loaded
      * Sensor-failure fallback uses fallback_pwm (never min_pwm)
      * Fan stall detection (0 RPM x2 -> boosts to safe speed)
      * ExecStopPost=--restore-fan protects even against SIGKILL / OOM
      * Power button 1.8s debounce (GeminiLake ACPI double-pulse fix)
      * Reset button INT3453:01 pin 31 5s hold -> nmcli DHCP restore (wired link-up only)
"""

import collections
import datetime
import errno
import glob
import json
import os
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import threading
import time

EXECUTOR_VERSION = "1.1.1"
_it8613_verified = None

INSTALL_DIR = "/usr/local/lib/lenovo-x1-hw"
INSTALL_BIN = os.path.join(INSTALL_DIR, "x1hw_executor.py")
DATADIR_FILE = "/etc/lenovo-x1-hw-datadir"
FALLBACK_CFG_PATH = "/etc/lenovo-x1-hw.json"
SERVICE_PATH = "/etc/systemd/system/lenovo-x1-hw.service"
OLD_SERVICE_NAME = "lenovo-x1-leds.service"
LOGIND_DROPIN = "/etc/systemd/logind.conf.d/lenovo-x1-power.conf"
STATUS_DIR = "/var/lib/lenovo-x1-hw"
STATUS_PATH = os.path.join(STATUS_DIR, "status.json")
RUN_STATUS_PATH = "/run/lenovo-x1-hw.json"

MAX_JSON_BYTES = 65536

DEFAULT_CONFIG = {
    "night_mode": {
        "enabled": True,
        "off_start": "23:00",
        "off_end": "07:00",
        "keep_alerts": True,
    },
    "buttons": {
        "power_short_max_sec": 1.5,
        "power_long_sec": 2.5,
        "power_debounce_sec": 1.8,
        "reset_long_sec": 5.0,
    },
    "standby": {
        "enabled": True,
        "poll_interval_sec": 10.0,
        "disk_heartbeat_period_sec": 2.5,
        "disk_heartbeat_on_sec": 2.0,
        "all_sleep_status_breath": True,
    },
    "fan": {
        "enabled": True,
        "poll_interval_sec": 10.0,
        "min_pwm": 65,
        "fallback_pwm": 100,
        "hysteresis_c": 2.0,
        "cpu_avg_samples": 3,
        "hdd_curve": [[32, 65], [44, 100], [45, 110], [50, 150], [55, 200], [58, 255]],
        "cpu_curve": [[45, 65], [54, 100], [55, 110], [65, 150], [75, 200], [82, 255]],
    },
}

SLOT_TO_OFFSET = {
    1: (21, 30),  # Marvell 0000:01:00.0/ata3 -> DISK1 (white, orange)
    2: (22, 31),  # Marvell 0000:01:00.0/ata4 -> DISK2
    3: (23, 32),  # Marvell 0000:01:00.0/ata5 -> DISK3
    4: (26, 33),  # Marvell 0000:01:00.0/ata6 -> DISK4
    5: (29, 34),  # Intel   0000:00:12.0/ata2 -> DISK5 (internal onboard SATA)
}
SYS_ORANGE_OFFSET = 39
LAN_WHITE_OFFSET = 40
LAN_BLUE_OFFSET = 41
RESET_BTN_OFFSET = 31  # INT3453:01 pin 31 = PMU_RESETBUTTON_B

PCI_ATA_TO_SLOT = {
    "/0000:01:00.0/ata3/": 1,
    "/0000:01:00.0/ata4/": 2,
    "/0000:01:00.0/ata5/": 3,
    "/0000:01:00.0/ata6/": 4,
    "/0000:00:12.0/ata2/": 5,
}

LED_POLL_INTERVAL = 2.0
DRIVETEMP_POLL_INTERVAL = 30.0  # throttle ATA temp reads (120/h vs 1800/h) to stay standby-friendly
IDLE_TICK = 0.5
ACTIVE_TICK = 0.1

EV_KEY = 1
KEY_POWER = 116
INPUT_EVENT_FMT = "llHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)

EC_IDX = 0x0A35
EC_DAT = 0x0A36
FAN_PWM_REGS = (0x6B, 0x73, 0xA3)
FAN_TACH_REGS = ((0x19, 0x0E), (0x1A, 0x0F))

io_lock = threading.Lock()
running = True
events = collections.deque(maxlen=40)
history = collections.deque(maxlen=60)  # last 60 samples (tmpfs only, zero SSD wear)


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[lenovo-x1-hw] {msg}", flush=True)
    events.append({"time": ts, "msg": str(msg)[:240]})


def handle_stop(signum, frame):
    global running
    running = False


def safe_read_json(path):
    """Read JSON safely: refuse symlinks and cap size."""
    try:
        st = os.lstat(path)
    except OSError:
        return None, None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, None
    if st.st_size > MAX_JSON_BYTES or st.st_size <= 0:
        return None, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), st.st_mtime
    except Exception:
        return None, None


def parse_hhmm(s, default_val="00:00"):
    if not isinstance(s, str):
        s = default_val
    parts = s.strip().split(":", 1)
    if len(parts) != 2:
        raise ValueError(f"invalid HH:MM: {s}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"invalid HH:MM: {s}")
    return f"{h:02d}:{m:02d}", h * 60 + m


def sanitize_curve(points, fallback_pts):
    if not isinstance(points, list) or len(points) < 2 or len(points) > 12:
        return [list(p) for p in fallback_pts]
    cleaned = []
    for item in points:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            t = max(0, min(100, int(round(float(item[0])))))
            p = max(50, min(255, int(round(float(item[1])))))
            cleaned.append([t, p])
        except (TypeError, ValueError):
            continue
    if len(cleaned) < 2:
        return [list(p) for p in fallback_pts]
    cleaned.sort(key=lambda x: x[0])
    return cleaned


def sanitize_config(raw):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if not isinstance(raw, dict):
        return cfg

    if isinstance(raw.get("night_mode"), dict):
        nm = raw["night_mode"]
        cfg["night_mode"]["enabled"] = bool(nm.get("enabled", True))
        cfg["night_mode"]["keep_alerts"] = bool(nm.get("keep_alerts", True))
        try:
            cfg["night_mode"]["off_start"], _ = parse_hhmm(nm.get("off_start", "23:00"), "23:00")
            cfg["night_mode"]["off_end"], _ = parse_hhmm(nm.get("off_end", "07:00"), "07:00")
        except ValueError:
            pass

    if isinstance(raw.get("buttons"), dict):
        bt = raw["buttons"]
        try:
            cfg["buttons"]["power_short_max_sec"] = max(0.3, min(2.0, float(bt.get("power_short_max_sec", 1.5))))
            cfg["buttons"]["power_long_sec"] = max(1.8, min(3.5, float(bt.get("power_long_sec", 2.5))))
            cfg["buttons"]["power_debounce_sec"] = max(0.5, min(5.0, float(bt.get("power_debounce_sec", 1.8))))
            cfg["buttons"]["reset_long_sec"] = max(2.0, min(15.0, float(bt.get("reset_long_sec", 5.0))))
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("standby"), dict):
        sb = raw["standby"]
        cfg["standby"]["enabled"] = bool(sb.get("enabled", True))
        cfg["standby"]["all_sleep_status_breath"] = bool(sb.get("all_sleep_status_breath", True))
        try:
            cfg["standby"]["poll_interval_sec"] = max(5.0, min(120.0, float(sb.get("poll_interval_sec", 10.0))))
            period = max(0.5, min(10.0, float(sb.get("disk_heartbeat_period_sec", 2.5))))
            on_sec = max(0.1, min(period - 0.1, float(sb.get("disk_heartbeat_on_sec", 2.0))))
            cfg["standby"]["disk_heartbeat_period_sec"] = round(period, 2)
            cfg["standby"]["disk_heartbeat_on_sec"] = round(on_sec, 2)
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("fan"), dict):
        fn = raw["fan"]
        cfg["fan"]["enabled"] = bool(fn.get("enabled", True))
        try:
            cfg["fan"]["poll_interval_sec"] = max(3.0, min(60.0, float(fn.get("poll_interval_sec", 10.0))))
            cfg["fan"]["min_pwm"] = max(50, min(255, int(fn.get("min_pwm", 65))))
            cfg["fan"]["fallback_pwm"] = max(80, min(255, int(fn.get("fallback_pwm", 100))))
            cfg["fan"]["hysteresis_c"] = max(0.0, min(10.0, float(fn.get("hysteresis_c", 2.0))))
            cfg["fan"]["cpu_avg_samples"] = max(1, min(10, int(fn.get("cpu_avg_samples", 3))))
        except (TypeError, ValueError):
            pass
        cfg["fan"]["hdd_curve"] = sanitize_curve(fn.get("hdd_curve"), DEFAULT_CONFIG["fan"]["hdd_curve"])
        cfg["fan"]["cpu_curve"] = sanitize_curve(fn.get("cpu_curve"), DEFAULT_CONFIG["fan"]["cpu_curve"])

    return cfg


def get_configured_datadir():
    try:
        with open(DATADIR_FILE, "r", encoding="utf-8") as f:
            d = f.read().strip()
        if d and os.path.isabs(d):
            return d
    except OSError:
        pass
    return None


def load_active_config(data_dir):
    if data_dir:
        raw, mtime = safe_read_json(os.path.join(data_dir, "config.json"))
        if raw is not None:
            return sanitize_config(raw), mtime, os.path.join(data_dir, "config.json")
    raw, mtime = safe_read_json(FALLBACK_CFG_PATH)
    if raw is not None:
        return sanitize_config(raw), mtime, FALLBACK_CFG_PATH
    return sanitize_config(DEFAULT_CONFIG), None, None


def is_it87_loaded():
    return os.path.isdir("/sys/module/it87")


def has_drivetemp_hwmon():
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            with open(os.path.join(h, "name")) as f:
                if f.read().strip() == "drivetemp":
                    return True
        except OSError:
            continue
    return os.path.isdir("/sys/module/drivetemp")


def detect_sio_chip_id():
    """Read SuperIO chip ID at 0x2e/0x2f safely and always exit config mode."""
    with io_lock:
        with open("/dev/port", "r+b", buffering=0) as p:
            def outb(port, val):
                p.seek(port)
                p.write(bytes([val & 0xFF]))

            def inb(port):
                p.seek(port)
                return p.read(1)[0]

            def rd(reg):
                outb(0x2E, reg)
                return inb(0x2F)

            for b in (0x87, 0x01, 0x55, 0x55):
                outb(0x2E, b)
            try:
                chip_id = (rd(0x20) << 8) | rd(0x21)
            finally:
                outb(0x2E, 0x02)
                outb(0x2F, 0x02)
            return chip_id


def is_it8613_hardware(force_refresh=False):
    global _it8613_verified
    if _it8613_verified is None or force_refresh:
        try:
            _it8613_verified = (detect_sio_chip_id() == 0x8613)
        except OSError:
            _it8613_verified = False
    return _it8613_verified


def probe_hardware():
    """Inspect Lenovo X1 Personal Cloud compatibility without modifying state."""
    reasons = []
    chip_id = None
    try:
        chip_id = detect_sio_chip_id()
    except OSError as e:
        reasons.append(f"无法读取 SuperIO 端口 0x2e/0x2f: {e}")

    if chip_id != 0x8613:
        got = f"0x{chip_id:04x}" if chip_id is not None else "未知"
        reasons.append(f"SuperIO 芯片不匹配：期望 IT8613E (0x8613)，检测到 {got}")

    gpio_base0 = find_gpio_base("INT3453:00")
    if gpio_base0 is None:
        reasons.append("未找到 GeminiLake GPIO 控制器 INT3453:00（或未开启 CONFIG_GPIO_SYSFS）")

    gpio_base1 = find_gpio_base("INT3453:01")
    pwr_dev = find_power_button_dev()
    return {
        "supported": len(reasons) == 0,
        "chip_id": f"0x{chip_id:04x}" if chip_id is not None else None,
        "gpio_base0": gpio_base0,
        "gpio_base1": gpio_base1,
        "power_dev": pwr_dev,
        "it87_loaded": is_it87_loaded(),
        "drivetemp_loaded": has_drivetemp_hwmon(),
        "has_hdparm": shutil.which("hdparm") is not None,
        "has_nmcli": shutil.which("nmcli") is not None,
        "reasons": reasons,
    }


def is_night_time(now_dt, start_str, end_str):
    _, start_min = parse_hhmm(start_str, "23:00")
    _, end_min = parse_hhmm(end_str, "07:00")
    cur = now_dt.hour * 60 + now_dt.minute
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= cur < end_min
    return cur >= start_min or cur < end_min


def eval_curve(temp_c, points):
    if temp_c is None or not points:
        return 0
    pts = sorted((float(t), float(p)) for t, p in points)
    if temp_c <= pts[0][0]:
        return int(round(pts[0][1]))
    if temp_c >= pts[-1][0]:
        return int(round(pts[-1][1]))
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        if t0 <= temp_c <= t1:
            if t1 == t0:
                return int(round(max(p0, p1)))
            ratio = (temp_c - t0) / (t1 - t0)
            return int(round(p0 + ratio * (p1 - p0)))
    return int(round(pts[-1][1]))


def dev_to_slot(real_dev_path):
    for marker, slot in PCI_ATA_TO_SLOT.items():
        if marker in real_dev_path:
            return slot
    return None


def find_gpio_base(target_label):
    for path in sorted(glob.glob("/sys/class/gpio/gpiochip*")):
        try:
            with open(os.path.join(path, "label")) as f:
                if f.read().strip() == target_label:
                    with open(os.path.join(path, "base")) as bf:
                        return int(bf.read().strip())
        except OSError:
            continue
    return None


class GpioOutPin:
    def __init__(self, num):
        self.num = num
        self.dir_path = f"/sys/class/gpio/gpio{num}/direction"
        self.val_path = f"/sys/class/gpio/gpio{num}/value"
        self.last_val = None
        if not os.path.exists(self.val_path):
            with open("/sys/class/gpio/export", "w") as f:
                f.write(str(num))
        with open(self.dir_path, "w") as f:
            f.write("out")

    def set(self, val):
        v = 1 if val else 0
        if self.last_val == v:
            return
        with open(self.val_path, "w") as f:
            f.write(str(v))
        self.last_val = v


class GpioInPin:
    def __init__(self, num):
        self.num = num
        self.dir_path = f"/sys/class/gpio/gpio{num}/direction"
        self.val_path = f"/sys/class/gpio/gpio{num}/value"
        if not os.path.exists(self.val_path):
            with open("/sys/class/gpio/export", "w") as f:
                f.write(str(num))
        with open(self.dir_path) as f:
            cur = f.read().strip()
        if cur != "in":
            with open(self.dir_path, "w") as f:
                f.write("in")

    def read(self):
        with open(self.val_path) as f:
            return int(f.read().strip())


def find_power_button_dev():
    for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            with open(name_path) as f:
                if f.read().strip() == "Power Button":
                    ev = os.path.basename(os.path.dirname(os.path.dirname(name_path)))
                    dev_path = f"/dev/input/{ev}"
                    if os.path.exists(dev_path):
                        return dev_path
        except OSError:
            continue
    return None


def set_sys_white_sio(mode):
    try:
        with io_lock:
            with open("/dev/port", "r+b", buffering=0) as p:
                def outb(port, val):
                    p.seek(port)
                    p.write(bytes([val & 0xFF]))

                def inb(port):
                    p.seek(port)
                    return p.read(1)[0]

                def rd(reg):
                    outb(0x2E, reg)
                    return inb(0x2F)

                def wr(reg, val):
                    outb(0x2E, reg)
                    outb(0x2F, val)

                def andor(reg, am, om):
                    wr(reg, (rd(reg) & am) | om)

                for b in (0x87, 0x01, 0x55, 0x55):
                    outb(0x2E, b)
                chip_id = (rd(0x20) << 8) | rd(0x21)
                if chip_id != 0x8613:
                    outb(0x2E, 0x02)
                    outb(0x2F, 0x02)
                    return
                wr(0x07, 0x07)
                andor(0x25, 0xFE, 0x01)
                andor(0xC0, 0xFE, 0x00)
                if mode == "on":
                    wr(0xF8, 0x00)
                    andor(0xB0, 0xFE, 0x00)
                    wr(0xDB, 0x00)
                elif mode == "off":
                    wr(0xF8, 0x00)
                    andor(0xB0, 0xFE, 0x01)
                    wr(0xDB, 0x00)
                elif mode == "breath":
                    wr(0xF8, 0x08)
                    wr(0xDB, 0xC4)
                elif mode == "blink":
                    wr(0xDB, 0x00)
                    wr(0xF8, 0x08)
                    wr(0xF9, 0x08)
                outb(0x2E, 0x02)
                outb(0x2F, 0x02)
    except OSError as e:
        log(f"SuperIO LED write failed: {e}")


def ec_set_pwm(pwm):
    if not is_it8613_hardware():
        raise OSError("非 IT8613E 硬件，拒绝写入 EC 风扇端口 0x0a35/0x0a36")
    val = max(0, min(255, int(pwm)))
    with io_lock:
        with open("/dev/port", "r+b", buffering=0) as p:
            def outb(port, b):
                p.seek(port)
                p.write(bytes([b & 0xFF]))

            def inb(port):
                p.seek(port)
                return p.read(1)[0]

            def rd(reg):
                outb(EC_IDX, reg)
                return inb(EC_DAT)

            def wr(reg, b):
                outb(EC_IDX, reg)
                outb(EC_DAT, b & 0xFF)

            wr(0x4E, rd(0x4E) & 0xF8)
            for r in (0x16, 0x17, 0x1F):
                wr(r, 0x00)
            for r in FAN_PWM_REGS:
                wr(r, val)


def ec_read_rpms():
    if not is_it8613_hardware():
        return []
    rpms = []
    try:
        with io_lock:
            with open("/dev/port", "r+b", buffering=0) as p:
                def outb(port, b):
                    p.seek(port)
                    p.write(bytes([b & 0xFF]))

                def inb(port):
                    p.seek(port)
                    return p.read(1)[0]

                def rd(reg):
                    outb(EC_IDX, reg)
                    return inb(EC_DAT)

                outb(EC_IDX, 0x4E)
                b = inb(EC_DAT)
                outb(EC_IDX, 0x4E)
                outb(EC_DAT, b & 0xF8)
                for hi, lo in FAN_TACH_REGS:
                    c = (rd(hi) << 8) | rd(lo)
                    rpms.append(int(1350000 / (c * 2)) if 0 < c < 0xFFFF else 0)
    except OSError:
        pass
    return rpms


def read_cpu_temp_c():
    for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        try:
            with open(os.path.join(z, "type")) as f:
                if f.read().strip() == "x86_pkg_temp":
                    with open(os.path.join(z, "temp")) as tf:
                        return int(tf.read().strip()) / 1000.0
        except (OSError, ValueError):
            continue
    return None


def read_drivetemp_map(sleeping_devs):
    temps = {}
    for h in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            with open(os.path.join(h, "name")) as f:
                if f.read().strip() != "drivetemp":
                    continue
            blocks = glob.glob(os.path.join(h, "device", "block", "sd*"))
            if not blocks:
                continue
            dev_name = os.path.basename(blocks[0])
            if dev_name in sleeping_devs:
                continue
            with open(os.path.join(h, "temp1_input")) as tf:
                t = int(tf.read().strip()) / 1000.0
                if 0 < t < 100:
                    temps[dev_name] = round(t, 1)
        except (OSError, ValueError):
            continue
    return temps


def is_disk_standby(dev_name):
    try:
        out = subprocess.check_output(
            ["hdparm", "-C", f"/dev/{dev_name}"],
            text=True, stderr=subprocess.DEVNULL, timeout=3,
        ).lower()
        return ("standby" in out) or ("sleeping" in out)
    except Exception:
        return False


def get_degraded_md_devs():
    degraded = set()
    try:
        with open("/proc/mdstat") as f:
            lines = f.read().splitlines()
        cur_devs = []
        for line in lines:
            if line.startswith("md") and " : " in line:
                cur_devs = []
                for tok in line.split():
                    if "[" in tok and tok.startswith("sd"):
                        cur_devs.append(tok.split("[")[0].rstrip("0123456789"))
            elif "[" in line and "]" in line and cur_devs:
                if "_" in line.split("[")[-1]:
                    degraded.update(cur_devs)
                cur_devs = []
    except OSError:
        pass
    return degraded


def read_disk_topology(sleeping_devs, temp_map):
    states = {s: "absent" for s in range(1, 6)}
    meta = {str(s): {"slot": s, "state": "absent"} for s in range(1, 6)}
    hdd_slots = set()
    hdd_sleeping_slots = set()
    degraded = get_degraded_md_devs()

    for path in glob.glob("/sys/block/sd*"):
        name = os.path.basename(path)
        try:
            real = os.path.realpath(os.path.join(path, "device"))
        except OSError:
            continue
        slot = dev_to_slot(real)
        if not slot:
            continue

        is_hdd = True
        rot_path = os.path.join(path, "queue", "rotational")
        if os.path.exists(rot_path):
            try:
                with open(rot_path) as rf:
                    if rf.read().strip() == "0":
                        is_hdd = False
            except OSError:
                pass
        if is_hdd:
            hdd_slots.add(slot)

        model = ""
        try:
            with open(os.path.join(path, "device", "model")) as mf:
                model = mf.read().strip()
        except OSError:
            pass
        size_gb = None
        try:
            with open(os.path.join(path, "size")) as sf:
                size_gb = round(int(sf.read().strip()) * 512 / (1000 ** 3), 1)
        except (OSError, ValueError):
            pass

        has_parts = bool(glob.glob(os.path.join(path, f"{name}[0-9]*")))
        if name in degraded or not has_parts:
            st = "warn"
        elif is_hdd and name in sleeping_devs:
            st = "sleep"
            hdd_sleeping_slots.add(slot)
        else:
            st = "ok"

        states[slot] = st
        meta[str(slot)] = {
            "slot": slot,
            "state": st,
            "dev": name,
            "model": model,
            "size_gb": size_gb,
            "is_hdd": is_hdd,
            "temp_c": temp_map.get(name),
        }

    all_asleep = bool(hdd_slots) and (hdd_sleeping_slots == hdd_slots)
    return states, meta, hdd_slots, all_asleep


def poll_sleeping_hdds():
    sleeping = set()
    for path in glob.glob("/sys/block/sd*"):
        name = os.path.basename(path)
        try:
            real = os.path.realpath(os.path.join(path, "device"))
            if not dev_to_slot(real):
                continue
            rot_path = os.path.join(path, "queue", "rotational")
            if os.path.exists(rot_path):
                with open(rot_path) as rf:
                    if rf.read().strip() == "0":
                        continue
            if is_disk_standby(name):
                sleeping.add(name)
        except OSError:
            continue
    return sleeping


def physical_wired_ifaces():
    ifaces = []
    for path in sorted(glob.glob("/sys/class/net/*")):
        ifname = os.path.basename(path)
        if not os.path.exists(os.path.join(path, "device")):
            continue
        if os.path.exists(os.path.join(path, "wireless")):
            continue
        ifaces.append(ifname)
    return ifaces


def is_lan_ok():
    for ifname in physical_wired_ifaces():
        try:
            with open(f"/sys/class/net/{ifname}/operstate") as f:
                op = f.read().strip()
            with open(f"/sys/class/net/{ifname}/carrier") as f:
                car = f.read().strip()
            if op == "up" and car == "1":
                return True
        except OSError:
            continue
    return False


def safe_nmcli_reset_dhcp():
    ifaces = set(physical_wired_ifaces())
    log(f"触发 Reset 网络急救，检测物理有线口: {sorted(ifaces)}")
    if not ifaces:
        return False
    try:
        out = subprocess.check_output(
            ["nmcli", "-t", "-f", "UUID,NAME,TYPE,DEVICE", "con", "show"],
            text=True, timeout=10,
        )
    except Exception as e:
        log(f"nmcli 读取失败: {e}")
        return False

    targets = []
    for line in out.splitlines():
        parts = [p.replace("\\:", ":").replace("\\\\", "\\") for p in re.split(r"(?<!\\):", line)]
        if len(parts) < 4:
            continue
        uuid, name, ctype, dev = parts[0], parts[1], parts[2], parts[3]
        if ctype != "802-3-ethernet":
            continue
        if dev in ifaces:
            targets.append((uuid, name, dev))
            continue
        try:
            iface_prop = subprocess.check_output(
                ["nmcli", "-g", "connection.interface-name", "con", "show", uuid],
                text=True, timeout=5,
            ).strip()
            if iface_prop in ifaces:
                targets.append((uuid, name, iface_prop))
        except Exception:
            continue

    matched_devs = {d for _, _, d in targets}
    unmatched_devs = sorted(ifaces - matched_devs)
    ok_any = False

    for uuid, name, dev in targets:
        try:
            subprocess.check_call(
                [
                    "nmcli", "con", "modify", uuid,
                    "connection.autoconnect", "yes",
                    "ipv4.method", "auto",
                    "ipv4.addresses", "",
                    "ipv4.gateway", "",
                    "ipv4.dns", "",
                    "ipv4.ignore-auto-dns", "no",
                ],
                timeout=10,
            )
            carrier_ok = False
            try:
                with open(f"/sys/class/net/{dev}/carrier") as cf:
                    carrier_ok = (cf.read().strip() == "1")
            except OSError:
                pass
            if carrier_ok:
                subprocess.check_call(["nmcli", "con", "up", uuid], timeout=20)
                log(f"已恢复并激活 DHCP: {name} ({dev})")
                ok_any = True
            else:
                log(f"已将 {name} ({dev}) 设为 DHCP（未插网线，跳过激活）")
        except Exception as e:
            log(f"恢复 DHCP 失败 {name} ({dev}): {e}")

    for dev in unmatched_devs:
        try:
            with open(f"/sys/class/net/{dev}/carrier") as f:
                if f.read().strip() != "1":
                    continue
            subprocess.check_call(["nmcli", "dev", "connect", dev], timeout=20)
            log(f"已通过 NM 连接 {dev}")
            ok_any = True
        except Exception as e:
            log(f"nmcli dev connect {dev} 失败: {e}")

    return ok_any


def blink_pin(pin, count, on_sec=0.18, off_sec=0.18):
    for _ in range(count):
        pin.set(1)
        time.sleep(on_sec)
        pin.set(0)
        time.sleep(off_sec)


def write_status_atomic(data):
    for path, mode in ((STATUS_PATH, 0o644), (RUN_STATUS_PATH, 0o644)):
        try:
            parent = os.path.dirname(path)
            os.makedirs(parent, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError:
            pass


def restore_fan_cli():
    data_dir = get_configured_datadir()
    cfg, _, _ = load_active_config(data_dir)
    fb = max(80, min(255, int(cfg["fan"].get("fallback_pwm", 100))))
    if not bool(cfg["fan"].get("enabled", True)):
        return
    if is_it87_loaded():
        log("restore-fan skipped: it87 loaded")
        return
    if not is_it8613_hardware():
        log("restore-fan skipped: not IT8613E hardware")
        return
    try:
        ec_set_pwm(fb)
        log(f"ExecStopPost 已恢复风扇 fallback_pwm={fb}")
    except OSError as e:
        log(f"restore-fan failed: {e}")


def do_install(data_dir):
    if os.geteuid() != 0:
        print("请使用 sudo 执行安装命令。", file=sys.stderr)
        sys.exit(1)

    hw = probe_hardware()
    if not hw["supported"]:
        print("硬件兼容性检查未通过：" + "；".join(hw["reasons"]), file=sys.stderr)
        sys.exit(1)

    data_dir = os.path.abspath(data_dir)
    if not os.path.isdir(data_dir):
        os.makedirs(data_dir, exist_ok=True)

    # Stop legacy standalone service if migrating from an older manual setup
    subprocess.run(["systemctl", "disable", "--now", OLD_SERVICE_NAME], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    os.makedirs(INSTALL_DIR, exist_ok=True)
    os.makedirs(STATUS_DIR, exist_ok=True)
    os.chmod(STATUS_DIR, 0o755)
    shutil.copy2(os.path.abspath(__file__), INSTALL_BIN)
    os.chmod(INSTALL_BIN, 0o755)

    with open(DATADIR_FILE, "w", encoding="utf-8") as f:
        f.write(data_dir + "\n")
    os.chmod(DATADIR_FILE, 0o644)

    # Migrate existing /etc/lenovo-x1-hw.json into data_dir/config.json if data_dir has none
    target_cfg = os.path.join(data_dir, "config.json")
    if not os.path.exists(target_cfg):
        raw, _ = safe_read_json(FALLBACK_CFG_PATH)
        cfg = sanitize_config(raw) if raw else sanitize_config(DEFAULT_CONFIG)
        with open(target_cfg, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(target_cfg, 0o644)
        st = os.stat(data_dir)
        if st.st_uid != 0:
            os.chown(target_cfg, st.st_uid, st.st_gid)

    # Install logind drop-in idempotently so short Power press doesn't shut down immediately
    desired_logind = "[Login]\nHandlePowerKey=ignore\nHandlePowerKeyLongPress=ignore\n"
    cur_logind = None
    try:
        with open(LOGIND_DROPIN, "r", encoding="utf-8") as f:
            cur_logind = f.read()
    except OSError:
        pass
    if cur_logind != desired_logind:
        os.makedirs(os.path.dirname(LOGIND_DROPIN), exist_ok=True)
        with open(LOGIND_DROPIN, "w", encoding="utf-8") as f:
            f.write(desired_logind)
        os.chmod(LOGIND_DROPIN, 0o644)
        subprocess.run(["systemctl", "try-reload-or-restart", "systemd-logind"], check=False)

    unit = f"""[Unit]
Description=Lenovo X1 Personal Cloud Hardware Executor (lenovo-x1-hw)
After=local-fs.target network.target time-sync.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 -I {INSTALL_BIN}
ExecStopPost=-/usr/bin/python3 -I {INSTALL_BIN} --restore-fan
OOMScoreAdjust=-900
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""
    with open(SERVICE_PATH, "w", encoding="utf-8") as f:
        f.write(unit)
    os.chmod(SERVICE_PATH, 0o644)

    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "lenovo-x1-hw.service"], check=True)
    subprocess.run(["systemctl", "restart", "lenovo-x1-hw.service"], check=True)
    print(f"lenovo-x1-hw 执行器 v{EXECUTOR_VERSION} 部署成功！数据目录: {data_dir}")


def do_uninstall():
    if os.geteuid() != 0:
        print("请使用 sudo 执行卸载命令。", file=sys.stderr)
        sys.exit(1)
    subprocess.run(["systemctl", "disable", "--now", "lenovo-x1-hw.service"], check=False)
    for p in (SERVICE_PATH, LOGIND_DROPIN, DATADIR_FILE, STATUS_PATH, RUN_STATUS_PATH):
        try:
            os.remove(p)
        except OSError:
            pass
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "try-reload-or-restart", "systemd-logind"], check=False)
    shutil.rmtree(INSTALL_DIR, ignore_errors=True)
    if not is_it87_loaded() and is_it8613_hardware():
        try:
            ec_set_pwm(100)
        except OSError:
            pass
    print("lenovo-x1-hw 执行器已卸载，电源键与风扇已恢复默认。")


def main():
    if len(sys.argv) >= 2:
        if sys.argv[1] == "--probe":
            hw = probe_hardware()
            print(json.dumps(hw, ensure_ascii=False))
            sys.exit(0 if hw["supported"] else 1)
        if sys.argv[1] == "--restore-fan":
            restore_fan_cli()
            return
        if sys.argv[1] == "--install":
            if len(sys.argv) < 3:
                print("用法: --install <data_dir>", file=sys.stderr)
                sys.exit(2)
            do_install(sys.argv[2])
            return
        if sys.argv[1] == "--uninstall":
            do_uninstall()
            return

    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    hw = probe_hardware()
    if not hw["supported"]:
        msg = "硬件兼容性检查未通过，拒绝接管：" + "；".join(hw["reasons"])
        log(msg)
        write_status_atomic({
            "executor_version": EXECUTOR_VERSION,
            "executor_active": False,
            "hardware_supported": False,
            "hardware_reasons": hw["reasons"],
            "chip_id": hw["chip_id"],
            "gpio_base0": hw["gpio_base0"],
            "it87_conflict": hw["it87_loaded"],
            "drivetemp_loaded": hw["drivetemp_loaded"],
            "has_hdparm": hw["has_hdparm"],
            "has_nmcli": hw["has_nmcli"],
            "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "events": list(events)[-20:],
        })
        sys.exit(1)

    _started_mono = time.monotonic()
    _started_at = datetime.datetime.now().isoformat(timespec="seconds")
    data_dir = get_configured_datadir()
    cfg, last_cfg_mtime, cfg_src = load_active_config(data_dir)
    it87_conflict = hw["it87_loaded"]
    if it87_conflict:
        log("检测到内核 it87 模块已加载，已自动禁用 EC 风扇直控以避免冲突")
    log(f"执行器 v{EXECUTOR_VERSION} 启动 (chip={hw['chip_id']}, gpio0={hw['gpio_base0']}, config={cfg_src or 'default'})")

    base0 = hw["gpio_base0"]
    disk_pins = {
        slot: (GpioOutPin(base0 + w), GpioOutPin(base0 + o))
        for slot, (w, o) in SLOT_TO_OFFSET.items()
    }
    sys_orange = GpioOutPin(base0 + SYS_ORANGE_OFFSET)
    lan_white = GpioOutPin(base0 + LAN_WHITE_OFFSET)
    lan_blue = GpioOutPin(base0 + LAN_BLUE_OFFSET)

    rst_pin = None
    base1 = hw["gpio_base1"]
    if base1 is not None:
        try:
            rst_pin = GpioInPin(base1 + RESET_BTN_OFFSET)
            log(f"Reset 按键就绪: gpio{rst_pin.num} (val={rst_pin.read()})")
        except OSError as e:
            log(f"Reset 按键初始化跳过: {e}")

    pwr_fd = None
    pwr_dev = find_power_button_dev()
    if pwr_dev:
        try:
            pwr_fd = os.open(pwr_dev, os.O_RDONLY | os.O_NONBLOCK)
            log(f"电源按键就绪: {pwr_dev}")
        except OSError as e:
            log(f"电源按键初始化跳过 ({pwr_dev}): {e}")
    else:
        log("未找到 Power Button evdev 设备")

    nm = cfg["night_mode"]
    in_night = is_night_time(datetime.datetime.now(), nm["off_start"], nm["off_end"]) if nm["enabled"] else False
    leds_enabled = not in_night
    last_sys_white_mode = None

    def set_sys_led(white_mode, orange_on):
        nonlocal last_sys_white_mode
        sys_orange.set(1 if orange_on else 0)
        if white_mode != last_sys_white_mode:
            set_sys_white_sio(white_mode)
            last_sys_white_mode = white_mode

    set_sys_led("on" if leds_enabled else "off", False)

    last_cfg_poll = 0.0
    last_led_poll = 0.0
    last_sb_poll = 0.0
    last_fan_poll = 0.0
    last_temp_poll = 0.0
    last_blink = 0.0
    blink_phase = False

    cached_temp_map = {}
    sleeping_devs = set()
    disk_states = {}
    disk_meta = {}
    hdd_slots = set()
    all_hdds_asleep = False
    lan_ok = True

    cpu_samples = collections.deque(maxlen=cfg["fan"]["cpu_avg_samples"])
    cur_pwm = None
    last_hdd_eff = None
    last_cpu_eff = None
    last_rpms = []
    sensor_fail_active = False
    fan_stall_count = 0
    fan_stall_boost = False

    # Interactive action overrides
    last_action_id = None
    locate_slot = None
    locate_until = 0.0
    breath_preview_until = 0.0
    fan_boost_until = 0.0

    pwr_press_ts = None
    pwr_long_fired = False
    pwr_last_toggle_ts = -100.0
    rst_press_ts = None
    rst_long_fired = False

    def publish_status(hdd_t=None, cpu_t=None, cpu_avg=None):
        write_status_atomic({
            "executor_version": EXECUTOR_VERSION,
            "executor_active": True,
            "hardware_supported": True,
            "chip_id": hw["chip_id"],
            "gpio_base0": hw["gpio_base0"],
            "drivetemp_loaded": has_drivetemp_hwmon(),
            "has_hdparm": hw["has_hdparm"],
            "has_nmcli": hw["has_nmcli"],
            "started_at": _started_at,
            "uptime_sec": int(time.monotonic() - _started_mono),
            "data_dir": data_dir,
            "it87_conflict": it87_conflict,
            "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "leds_enabled": leds_enabled,
            "in_night_schedule": in_night,
            "status_led_mode": last_sys_white_mode,
            "lan_ok": lan_ok,
            "disk_states": {str(k): v for k, v in disk_states.items()},
            "disks": disk_meta,
            "sleeping_disks": sorted(sleeping_devs),
            "all_hdds_asleep": all_hdds_asleep,
            "hdd_max_c": None if hdd_t is None else round(hdd_t, 1),
            "cpu_c": None if cpu_t is None else round(cpu_t, 1),
            "cpu_avg_c": None if cpu_avg is None else round(cpu_avg, 1),
            "fan_control_active": (cfg["fan"]["enabled"] and not it87_conflict),
            "fan_sensor_fallback": sensor_fail_active,
            "fan_stall_boost": fan_stall_boost,
            "fan_boost_active": time.monotonic() < fan_boost_until,
            "locate_slot": locate_slot if time.monotonic() < locate_until else None,
            "breath_preview_active": time.monotonic() < breath_preview_until,
            "fan_pwm": cur_pwm,
            "fan_rpms": last_rpms,
            "power_dev": pwr_dev,
            "reset_gpio": rst_pin.num if rst_pin else None,
            "config": cfg,
            "events": list(events)[-20:],
            "history": list(history),
        })

    def poll_config_and_actions(now):
        nonlocal cfg, last_cfg_mtime, cfg_src, cpu_samples, in_night, leds_enabled
        nonlocal last_action_id, locate_slot, locate_until, breath_preview_until, fan_boost_until
        nonlocal last_fan_poll, last_led_poll

        if data_dir and os.path.isdir(data_dir):
            raw, mtime = safe_read_json(os.path.join(data_dir, "config.json"))
            if raw is not None and mtime != last_cfg_mtime:
                new_cfg = sanitize_config(raw)
                old_samples = cfg["fan"]["cpu_avg_samples"]
                cfg = new_cfg
                last_cfg_mtime = mtime
                cfg_src = os.path.join(data_dir, "config.json")
                if cfg["fan"]["cpu_avg_samples"] != old_samples:
                    cpu_samples = collections.deque(cpu_samples, maxlen=cfg["fan"]["cpu_avg_samples"])
                if cfg["night_mode"]["enabled"]:
                    in_night = is_night_time(datetime.datetime.now(), cfg["night_mode"]["off_start"], cfg["night_mode"]["off_end"])
                else:
                    in_night = False
                last_fan_poll = 0.0
                last_led_poll = 0.0
                log("已热加载新配置")

            act, _ = safe_read_json(os.path.join(data_dir, "action.json"))
            if isinstance(act, dict):
                aid = act.get("id")
                ats = float(act.get("ts", 0) or 0)
                if aid and aid != last_action_id and (time.time() - ats) < 30:
                    last_action_id = aid
                    kind = act.get("action")
                    if kind == "toggle_leds":
                        leds_enabled = not leds_enabled
                        log(f"界面操作: 切换指示灯 -> {'开' if leds_enabled else '关'}")
                    elif kind == "set_leds":
                        leds_enabled = bool(act.get("enabled", True))
                        log(f"界面操作: 指示灯设为 {'开' if leds_enabled else '关'}")
                    elif kind == "locate_disk":
                        slot = act.get("slot")
                        secs = max(3.0, min(60.0, float(act.get("seconds", 10))))
                        if slot in (1, 2, 3, 4, 5):
                            locate_slot = slot
                            locate_until = now + secs
                            log(f"界面操作: 定位闪烁 DISK{slot}（{int(secs)}s）")
                        elif slot is None:
                            locate_slot = None
                            locate_until = 0.0
                    elif kind == "test_breath":
                        secs = max(3.0, min(30.0, float(act.get("seconds", 6))))
                        breath_preview_until = now + secs
                        log(f"界面操作: 预览 STATUS 呼吸灯（{int(secs)}s）")
                    elif kind == "fan_boost":
                        secs = max(5.0, min(120.0, float(act.get("seconds", 30))))
                        fan_boost_until = now + secs
                        last_fan_poll = 0.0
                        log(f"界面操作: 风扇临时全速（{int(secs)}s）")
                    elif kind == "fan_boost_stop":
                        fan_boost_until = 0.0
                        last_fan_poll = 0.0
                        log("界面操作: 停止风扇临时全速")

    def compute_next_timeout(now):
        if pwr_press_ts is not None or rst_press_ts is not None or now < locate_until:
            return ACTIVE_TICK
        hb_period = cfg["standby"]["disk_heartbeat_period_sec"]
        hb_on = cfg["standby"]["disk_heartbeat_on_sec"]
        if leds_enabled and any(st == "sleep" for st in disk_states.values()):
            phase = now % hb_period
            if phase < hb_on:
                return max(0.05, hb_on - phase)
            return min(IDLE_TICK, max(0.05, hb_period - phase))
        return IDLE_TICK

    def apply_leds(now):
        nonlocal blink_phase, last_blink
        if now - last_blink >= 0.5:
            blink_phase = not blink_phase
            last_blink = now

        fast_blink = (int(now * 5) % 2 == 0)

        if rst_press_ts is not None and not rst_long_fired:
            lan_white.set(0)
            lan_blue.set(1 if fast_blink else 0)
            return

        loc_active = (locate_slot is not None and now < locate_until)
        br_preview = (now < breath_preview_until)
        keep_alerts = bool(cfg["night_mode"].get("keep_alerts", True))

        if not leds_enabled and not br_preview:
            if not keep_alerts:
                lan_white.set(0)
                lan_blue.set(0)
                for slot, (w_pin, o_pin) in disk_pins.items():
                    w_pin.set(0)
                    o_pin.set(1 if (loc_active and slot == locate_slot and fast_blink) else 0)
                set_sys_led("off", False)
                return
            # Night mode keeping critical alerts visible
            lan_white.set(0)
            lan_blue.set(0 if lan_ok else (1 if blink_phase else 0))
            for slot, (w_pin, o_pin) in disk_pins.items():
                w_pin.set(0)
                if loc_active and slot == locate_slot:
                    o_pin.set(1 if fast_blink else 0)
                elif disk_states.get(slot) == "warn":
                    o_pin.set(1 if blink_phase else 0)
                else:
                    o_pin.set(0)
            set_sys_led("off", all(st == "absent" for st in disk_states.values()))
            return

        if lan_ok:
            lan_white.set(1)
            lan_blue.set(0)
        else:
            lan_white.set(0)
            lan_blue.set(1 if blink_phase else 0)

        hb_period = cfg["standby"]["disk_heartbeat_period_sec"]
        hb_on = cfg["standby"]["disk_heartbeat_on_sec"]
        hb_active = (now % hb_period) < hb_on
        for slot, (w_pin, o_pin) in disk_pins.items():
            if loc_active and slot == locate_slot:
                w_pin.set(0)
                o_pin.set(1 if fast_blink else 0)
                continue
            st = disk_states.get(slot, "absent")
            if st == "ok":
                w_pin.set(1)
                o_pin.set(0)
            elif st == "sleep":
                w_pin.set(1 if hb_active else 0)
                o_pin.set(0)
            elif st == "warn":
                w_pin.set(0)
                o_pin.set(1 if blink_phase else 0)
            else:
                w_pin.set(0)
                o_pin.set(0)

        if br_preview:
            set_sys_led("breath", False)
        elif all(st == "absent" for st in disk_states.values()):
            set_sys_led("off", True)
        elif all_hdds_asleep and cfg["standby"]["all_sleep_status_breath"]:
            set_sys_led("breath", False)
        else:
            set_sys_led("on", False)

    def get_drivetemp_cached(now):
        nonlocal cached_temp_map, last_temp_poll
        if last_temp_poll == 0.0 or (now - last_temp_poll) >= DRIVETEMP_POLL_INTERVAL:
            cached_temp_map = read_drivetemp_map(sleeping_devs)
            last_temp_poll = now
        elif sleeping_devs:
            cached_temp_map = {k: v for k, v in cached_temp_map.items() if k not in sleeping_devs}
        return cached_temp_map

    def update_fan(now):
        nonlocal cur_pwm, last_hdd_eff, last_cpu_eff, last_rpms
        nonlocal sensor_fail_active, fan_stall_count, fan_stall_boost

        cpu_t = read_cpu_temp_c()
        if cpu_t is not None:
            cpu_samples.append(cpu_t)
        cpu_avg = (sum(cpu_samples) / len(cpu_samples)) if cpu_samples else None
        temp_map = get_drivetemp_cached(now)
        hdd_temps = [t for dev, t in temp_map.items() if dev in {m.get("dev") for m in disk_meta.values() if m.get("is_hdd")}]
        hdd_t = max(hdd_temps) if hdd_temps else None

        fan_cfg = cfg["fan"]
        fan_min_pwm = fan_cfg["min_pwm"]
        fan_fallback_pwm = fan_cfg["fallback_pwm"]
        fan_hyst = fan_cfg["hysteresis_c"]

        if fan_cfg["enabled"] and not it87_conflict:
            cpu_sensor_bad = (cpu_t is None)
            awake_hdd_sensor_bad = bool(hdd_slots) and (not all_hdds_asleep) and (hdd_t is None)
            cur_sensor_bad = cpu_sensor_bad or awake_hdd_sensor_bad

            if cur_sensor_bad != sensor_fail_active:
                if cur_sensor_bad:
                    log(f"告警: 温度传感器缺失 (cpu={cpu_t}, hdd={hdd_t})，切换安全转速 PWM={fan_fallback_pwm}")
                else:
                    log("温度传感器恢复，切回曲线温控")
                sensor_fail_active = cur_sensor_bad

            if cpu_avg is not None:
                if last_cpu_eff is None or cpu_avg >= last_cpu_eff or (last_cpu_eff - cpu_avg) >= fan_hyst:
                    last_cpu_eff = cpu_avg
            if hdd_t is not None:
                if last_hdd_eff is None or hdd_t >= last_hdd_eff or (last_hdd_eff - hdd_t) >= fan_hyst:
                    last_hdd_eff = hdd_t
            else:
                last_hdd_eff = None

            if now < fan_boost_until:
                target = 255
            elif sensor_fail_active:
                target = fan_fallback_pwm
            else:
                pwm_hdd = eval_curve(last_hdd_eff, fan_cfg["hdd_curve"])
                pwm_cpu = eval_curve(last_cpu_eff, fan_cfg["cpu_curve"])
                target = max(fan_min_pwm, pwm_hdd, pwm_cpu)

            if fan_stall_boost:
                target = max(target, fan_fallback_pwm, 150)
            target = max(0, min(255, target))

            if target != cur_pwm:
                try:
                    ec_set_pwm(target)
                    log(f"风扇 PWM {cur_pwm} → {target} (HDD={None if hdd_t is None else round(hdd_t,1)}°C, CPU={None if cpu_avg is None else round(cpu_avg,1)}°C)")
                    cur_pwm = target
                except OSError as e:
                    log(f"风扇 PWM 写入失败: {e}")

            last_rpms = ec_read_rpms()
            if last_rpms and all(r == 0 for r in last_rpms) and (cur_pwm or 0) >= fan_min_pwm:
                fan_stall_count += 1
                if fan_stall_count >= 2 and not fan_stall_boost:
                    fan_stall_boost = True
                    log(f"告警: 检测到风扇停转 {last_rpms}，强制拉升转速")
                    try:
                        boost = max(fan_fallback_pwm, 150)
                        ec_set_pwm(boost)
                        cur_pwm = boost
                    except OSError:
                        pass
            else:
                if fan_stall_boost and any(r > 0 for r in last_rpms):
                    log(f"风扇转速已恢复: {last_rpms}")
                fan_stall_count = 0
                fan_stall_boost = False

        history.append({
            "t": datetime.datetime.now().strftime("%H:%M:%S"),
            "cpu": None if cpu_t is None else round(cpu_t, 1),
            "hdd": None if hdd_t is None else round(hdd_t, 1),
            "pwm": cur_pwm,
            "rpm": max(last_rpms) if last_rpms else None,
        })
        publish_status(hdd_t=hdd_t, cpu_t=cpu_t, cpu_avg=cpu_avg)

    def drain_power_events(now):
        nonlocal pwr_press_ts, pwr_long_fired, pwr_last_toggle_ts, leds_enabled
        if pwr_fd is None:
            return
        bt = cfg["buttons"]
        while True:
            try:
                buf = os.read(pwr_fd, INPUT_EVENT_SIZE * 8)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                break
            if not buf:
                break
            for off in range(0, len(buf) - (len(buf) % INPUT_EVENT_SIZE), INPUT_EVENT_SIZE):
                _sec, _usec, ev_type, code, value = struct.unpack_from(INPUT_EVENT_FMT, buf, off)
                if ev_type != EV_KEY or code != KEY_POWER:
                    continue
                if value == 1:
                    pwr_press_ts = now
                    pwr_long_fired = False
                elif value == 0:
                    if pwr_press_ts is not None and not pwr_long_fired:
                        held = now - pwr_press_ts
                        if held < bt["power_short_max_sec"]:
                            if (now - pwr_last_toggle_ts) >= bt["power_debounce_sec"]:
                                leds_enabled = not leds_enabled
                                pwr_last_toggle_ts = now
                                log(f"电源键短按: 切换指示灯 -> {'开' if leds_enabled else '关'}")
                                apply_leds(now)
                    pwr_press_ts = None
                    pwr_long_fired = False

    def trigger_safe_poweroff():
        log("电源键长按: 触发安全关机")
        sys_orange.set(0)
        for _ in range(4):
            set_sys_white_sio("off")
            time.sleep(0.12)
            set_sys_white_sio("on")
            time.sleep(0.12)
        os.sync()
        subprocess.Popen(["systemctl", "poweroff"])

    try:
        while running:
            now = time.monotonic()

            if now - last_cfg_poll >= 2.0:
                poll_config_and_actions(now)
                last_cfg_poll = now

            if cfg["standby"]["enabled"] and (now - last_sb_poll >= cfg["standby"]["poll_interval_sec"]):
                new_sleeping = poll_sleeping_hdds()
                if new_sleeping != sleeping_devs:
                    log(f"机械盘休眠状态变化: {sorted(sleeping_devs)} → {sorted(new_sleeping)}")
                    if len(new_sleeping) < len(sleeping_devs):
                        last_temp_poll = 0.0
                    sleeping_devs = new_sleeping
                    cached_temp_map = {k: v for k, v in cached_temp_map.items() if k not in sleeping_devs}
                    last_led_poll = 0.0
                last_sb_poll = now
            elif not cfg["standby"]["enabled"] and sleeping_devs:
                sleeping_devs = set()
                last_temp_poll = 0.0
                last_led_poll = 0.0

            if now - last_led_poll >= LED_POLL_INTERVAL:
                temp_map = {k: v for k, v in cached_temp_map.items() if k not in sleeping_devs}
                disk_states, disk_meta, hdd_slots, new_all_asleep = read_disk_topology(sleeping_devs, temp_map)
                if new_all_asleep != all_hdds_asleep:
                    log(f"全机械盘休眠: {all_hdds_asleep} → {new_all_asleep}")
                    all_hdds_asleep = new_all_asleep
                lan_ok = is_lan_ok()
                if cfg["night_mode"]["enabled"]:
                    cur_night = is_night_time(datetime.datetime.now(), cfg["night_mode"]["off_start"], cfg["night_mode"]["off_end"])
                    if cur_night != in_night:
                        in_night = cur_night
                        leds_enabled = not in_night
                        log(f"夜间定时切换: {'熄灯' if in_night else '亮灯'}")
                else:
                    in_night = False
                last_led_poll = now

            if now - last_fan_poll >= cfg["fan"]["poll_interval_sec"]:
                update_fan(now)
                last_fan_poll = now

            if rst_pin is not None:
                try:
                    val = rst_pin.read()
                except OSError:
                    val = 1
                if val == 0:
                    if rst_press_ts is None:
                        rst_press_ts = now
                        rst_long_fired = False
                        log("Reset 按键按下")
                    elif not rst_long_fired and (now - rst_press_ts >= cfg["buttons"]["reset_long_sec"]):
                        rst_long_fired = True
                        ok = safe_nmcli_reset_dhcp()
                        lan_white.set(0)
                        lan_blue.set(0)
                        blink_pin(lan_white if ok else lan_blue, 3 if ok else 5)
                        last_led_poll = 0.0
                else:
                    if rst_press_ts is not None:
                        log(f"Reset 按键松开（按住 {now - rst_press_ts:.2f}s）")
                    rst_press_ts = None
                    rst_long_fired = False

            if pwr_press_ts is not None and not pwr_long_fired:
                if now - pwr_press_ts >= cfg["buttons"]["power_long_sec"]:
                    pwr_long_fired = True
                    trigger_safe_poweroff()
                    break

            apply_leds(now)

            timeout = compute_next_timeout(time.monotonic())
            if pwr_fd is not None:
                try:
                    rlist, _, _ = select.select([pwr_fd], [], [], timeout)
                    if rlist:
                        drain_power_events(time.monotonic())
                except (OSError, ValueError):
                    time.sleep(timeout)
            else:
                time.sleep(timeout)
    finally:
        if pwr_fd is not None:
            try:
                os.close(pwr_fd)
            except OSError:
                pass
        if cfg["fan"]["enabled"] and not it87_conflict:
            try:
                ec_set_pwm(cfg["fan"]["fallback_pwm"])
            except OSError:
                pass
        sys_orange.set(0)
        set_sys_white_sio("off")


if __name__ == "__main__":
    main()
