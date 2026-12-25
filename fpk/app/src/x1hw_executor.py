#!/usr/bin/env python3
"""Root hardware executor for Lenovo X1 Personal Cloud (fnOS FPK: lenovo-x1-hw).

Version: 1.8.0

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
import sqlite3
import stat
import struct
import subprocess
import sys
import threading
import time

EXECUTOR_VERSION = "1.8.0"
MIN_NONZERO_PWM = 20
KICKSTART_PWM = 75
KICKSTART_THRESHOLD_PWM = 65
KICKSTART_SEC = 1.5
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
ENERGY_STATE_PATH = os.path.join(STATUS_DIR, "energy.json")
FAN_CALIBRATION_STEPS = (100, 80, 60, 45, 35, 25, 20, 0)
POWER_DOUBLE_ACTIONS = ("clear_alerts", "toggle_fan_mode", "toggle_leds", "none")
BOOT_NUM_RE = re.compile(r"^[0-9A-Fa-f]{4}$")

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
        "power_double_action": "clear_alerts",
        "power_double_window_sec": 0.55,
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
        "manual_enabled": False,
        "manual_pwm": 65,
        "poll_interval_sec": 10.0,
        "min_pwm": 65,
        "fallback_pwm": 100,
        "allow_zero_rpm": False,
        "hysteresis_c": 2.0,
        "cpu_avg_samples": 3,
        "hdd_curve": [[32, 65], [44, 100], [45, 110], [50, 150], [55, 200], [58, 255]],
        "cpu_curve": [[45, 65], [54, 100], [55, 110], [65, 150], [75, 200], [82, 255]],
    },
    "power_estimate": {
        "base_overhead_w": 6.0,
        "hdd_awake_w": 5.0,
        "hdd_sleep_w": 0.7,
        "price_per_kwh": 0.55,
    },
    "power_schedule": {
        "enabled": False,
        "poweroff_time": "01:00",
        "wake_time": "07:30",
        "weekdays": [1, 2, 3, 4, 5, 6, 7],
    },
    "alerts": {
        "enabled": True,
        "hold_mode": "latch",
        "security_lan_led": False,
        "poweroff_countdown": False,
        "vbat_daytime_led": True,
    },
    "buzzer": {
        "overheat_enabled": False,
        "cpu_alarm_c": 88,
        "hdd_alarm_c": 55,
        "startup_beep": False,
        "quiet_at_night": True,
        "allow_critical_at_night": False,
        "raid_beep": True,
        "reset_beep": True,
        "locate_beep": False,
        "poweroff_beep": False,
    },
    "journal_watch": {
        "enabled": True,
        "storage_io": True,
        "oom_mce": True,
        "service_fail": True,
        "ssh_bruteforce": True,
        "ssh_threshold": 5,
        "hold_sec": 120,
        "beep_on_alert": True,
        "ssh_beep": False,
    },
    "fnos_events": {
        "enabled": True,
        "poll_interval_sec": 20,
        "storage": True,
        "app_crash": True,
        "login_fail": True,
        "login_threshold": 5,
        "cpu_alarm": False,
        "beep_on_alert": True,
    },
}

ALERT_HOLD_MODES = ("latch", "1h", "log_only")
FNOS_EVENT_DB_PATH = "/usr/trim/var/eventlogger_service/logger_data.db3"

ZRAM_SCRIPT_PATH = "/usr/local/sbin/lenovo-x1-zram.sh"
ZRAM_SERVICE_NAME = "lenovo-x1-zram.service"
ZRAM_SERVICE_PATH = f"/etc/systemd/system/{ZRAM_SERVICE_NAME}"
ZRAM_SYSCTL_PATH = "/etc/sysctl.d/99-zram.conf"
ZRAM_ENABLE_LINK = f"/etc/systemd/system/multi-user.target.wants/{ZRAM_SERVICE_NAME}"
ZRAM_SYS_DIR = "/sys/block/zram0"
ZRAM_SAFETY_MARGIN_MB = 128
ZRAM_PRIO = 100
ZRAM_MIN_SIZE_MB = 256
ZRAM_MAX_SIZE_MB = 4096
ZRAM_FALLBACK_ALGOS = ("lz4", "lz4hc", "zstd", "lzo-rle", "lzo", "deflate")
ZRAM_ALGO_RE = re.compile(r"^[a-z0-9-]{2,16}$")

JOURNAL_CRITICAL_UNITS = {
    "docker.service",
    "containerd.service",
    "smbd.service",
    "nmbd.service",
    "nfs-server.service",
    "mdmonitor.service",
    "filestor_service.service",
    "network_service.service",
    "trim_app_center.service",
    "extdev_service.service",
    "dlcenter.service",
    "postgresql.service",
    "nginx.service",
}

JOURNAL_STORAGE_RE = re.compile(
    r"(?:\bBuffer I/O error\b|\bI/O error, dev\b|\bEXT4-fs error\b|\bBTRFS (?:error|critical)\b"
    r"|\bata\d+(?:\.\d+)?: .*(?:failed command|COMRESET failed|exception Emask)\b"
    r"|Sense Key.*(?:Medium Error|Hardware Error)"
    r"|\bmd\d+:.*(?:faulty|Disk failure|degraded)\b"
    r"|\b(?:DegradedArray|FailSpare|DeviceDisappeared)\b)",
    re.IGNORECASE,
)
JOURNAL_OOM_MCE_RE = re.compile(
    r"(?:\bOut of memory: Killed process\b|\bmce:\s*\[Hardware Error\]|\b\[Hardware Error\])",
    re.IGNORECASE,
)
JOURNAL_SVC_FAIL_RE = re.compile(
    r"(?:Failed with result|entered failed state|Failed to start)",
    re.IGNORECASE,
)
JOURNAL_SSH_FAIL_RE = re.compile(
    r"(?:\bFailed password for\b|\bInvalid user\b)",
    re.IGNORECASE,
)

JOURNAL_LABELS = {
    "storage_io": "存储 I/O 异常",
    "oom_mce": "OOM / 硬件错误",
    "service_fail": "关键服务失败",
    "ssh_bruteforce": "SSH 爆破尝试",
}

FNOS_EVENT_LABELS = {
    "fnos_storage": "飞牛存储告警",
    "fnos_app": "飞牛应用异常",
    "fnos_login": "飞牛登录失败",
    "fnos_cpu": "飞牛 CPU 告警",
}

ALL_ALERT_LABELS = {**JOURNAL_LABELS, **FNOS_EVENT_LABELS}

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
EV_SND = 0x12
SND_TONE = 0x02
INPUT_EVENT_FMT = "llHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)

EC_IDX = 0x0A35
EC_DAT = 0x0A36
FAN_PWM_REGS = (0x6B, 0x73, 0xA3)
FAN_TACH_REGS = ((0x19, 0x0E), (0x1A, 0x0F))

RTC_WAKEALARM_PATH = "/sys/class/rtc/rtc0/wakealarm"
RTC_PROC_PATH = "/proc/driver/rtc"
VBAT_LOW_V = 2.70
SLOW_INFO_INTERVAL = 30.0  # WOL / disk_idle / zram / boot_menu cache

BEEP_PRESETS = {
    "short": [(1200, 90, 0)],
    "double": [(1400, 90, 90), (1400, 90, 0)],
    "alarm": [(2200, 140, 100), (2200, 140, 100), (2200, 140, 0)],
    "ok": [(1000, 75, 55), (1500, 110, 0)],
    "fail": [(500, 320, 0)],
    "raid": [(1600, 110, 90), (1600, 110, 0)],
    "countdown": [(800, 80, 120), (800, 80, 0)],
    "locate": [(1200, 50, 0)],
}

LED_TEST_TARGETS = {
    "status_white", "status_breath", "status_blink", "status_orange",
    "lan_white", "lan_blue",
    "disk1_white", "disk2_white", "disk3_white", "disk4_white", "disk5_white",
    "disk1_orange", "disk2_orange", "disk3_orange", "disk4_orange", "disk5_orange",
    "all_white", "all_orange", "all_off",
}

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


def sanitize_curve(points, fallback_pts, allow_zero=False):
    if not isinstance(points, list) or len(points) < 2 or len(points) > 12:
        return [list(p) for p in fallback_pts]
    pwm_lo = 0 if allow_zero else MIN_NONZERO_PWM
    cleaned = []
    for item in points:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            t = max(0, min(100, int(round(float(item[0])))))
            raw_p = int(round(float(item[1])))
            p = 0 if (allow_zero and raw_p < MIN_NONZERO_PWM) else max(pwm_lo, min(255, raw_p))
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
            cfg["buttons"]["power_double_window_sec"] = max(0.30, min(1.00, float(bt.get("power_double_window_sec", 0.55))))
            cfg["buttons"]["reset_long_sec"] = max(2.0, min(15.0, float(bt.get("reset_long_sec", 5.0))))
        except (TypeError, ValueError):
            pass
        dba = str(bt.get("power_double_action") or "clear_alerts")
        cfg["buttons"]["power_double_action"] = dba if dba in POWER_DOUBLE_ACTIONS else "clear_alerts"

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
        cfg["fan"]["manual_enabled"] = bool(fn.get("manual_enabled", False))
        allow_zero = bool(fn.get("allow_zero_rpm", False))
        cfg["fan"]["allow_zero_rpm"] = allow_zero
        try:
            raw_man = int(fn.get("manual_pwm", 65))
            cfg["fan"]["manual_pwm"] = 0 if raw_man <= 0 else max(MIN_NONZERO_PWM, min(255, raw_man))
            cfg["fan"]["poll_interval_sec"] = max(3.0, min(60.0, float(fn.get("poll_interval_sec", 10.0))))
            raw_min = int(fn.get("min_pwm", 65))
            cfg["fan"]["min_pwm"] = 0 if (allow_zero and raw_min < MIN_NONZERO_PWM) else max(MIN_NONZERO_PWM, min(255, raw_min))
            cfg["fan"]["fallback_pwm"] = max(80, min(255, int(fn.get("fallback_pwm", 100))))
            cfg["fan"]["hysteresis_c"] = max(0.0, min(10.0, float(fn.get("hysteresis_c", 2.0))))
            cfg["fan"]["cpu_avg_samples"] = max(1, min(10, int(fn.get("cpu_avg_samples", 3))))
        except (TypeError, ValueError):
            pass
        cfg["fan"]["hdd_curve"] = sanitize_curve(fn.get("hdd_curve"), DEFAULT_CONFIG["fan"]["hdd_curve"], allow_zero=allow_zero)
        cfg["fan"]["cpu_curve"] = sanitize_curve(fn.get("cpu_curve"), DEFAULT_CONFIG["fan"]["cpu_curve"], allow_zero=allow_zero)

    if isinstance(raw.get("power_estimate"), dict):
        pe = raw["power_estimate"]
        try:
            cfg["power_estimate"]["base_overhead_w"] = round(max(0.0, min(50.0, float(pe.get("base_overhead_w", 6.0)))), 1)
            cfg["power_estimate"]["hdd_awake_w"] = round(max(0.0, min(20.0, float(pe.get("hdd_awake_w", 5.0)))), 1)
            cfg["power_estimate"]["hdd_sleep_w"] = round(max(0.0, min(5.0, float(pe.get("hdd_sleep_w", 0.7)))), 1)
            cfg["power_estimate"]["price_per_kwh"] = round(max(0.0, min(5.0, float(pe.get("price_per_kwh", 0.55)))), 2)
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("power_schedule"), dict):
        ps = raw["power_schedule"]
        cfg["power_schedule"]["enabled"] = bool(ps.get("enabled", False))
        try:
            cfg["power_schedule"]["poweroff_time"], _ = parse_hhmm(ps.get("poweroff_time", "01:00"), "01:00")
            cfg["power_schedule"]["wake_time"], _ = parse_hhmm(ps.get("wake_time", "07:30"), "07:30")
        except ValueError:
            pass
        wd = ps.get("weekdays")
        if isinstance(wd, list):
            cleaned_wd = sorted({int(d) for d in wd if str(d).isdigit() and 1 <= int(d) <= 7})
            if cleaned_wd:
                cfg["power_schedule"]["weekdays"] = cleaned_wd

    if isinstance(raw.get("alerts"), dict):
        al = raw["alerts"]
        cfg["alerts"]["enabled"] = bool(al.get("enabled", True))
        hm = str(al.get("hold_mode") or "latch")
        cfg["alerts"]["hold_mode"] = hm if hm in ALERT_HOLD_MODES else "latch"
        cfg["alerts"]["security_lan_led"] = bool(al.get("security_lan_led", False))
        cfg["alerts"]["poweroff_countdown"] = bool(al.get("poweroff_countdown", False))
        cfg["alerts"]["vbat_daytime_led"] = bool(al.get("vbat_daytime_led", True))

    if isinstance(raw.get("buzzer"), dict):
        bz = raw["buzzer"]
        cfg["buzzer"]["overheat_enabled"] = bool(bz.get("overheat_enabled", False))
        cfg["buzzer"]["startup_beep"] = bool(bz.get("startup_beep", False))
        cfg["buzzer"]["quiet_at_night"] = bool(bz.get("quiet_at_night", True))
        cfg["buzzer"]["allow_critical_at_night"] = bool(bz.get("allow_critical_at_night", False))
        cfg["buzzer"]["raid_beep"] = bool(bz.get("raid_beep", True))
        cfg["buzzer"]["reset_beep"] = bool(bz.get("reset_beep", True))
        cfg["buzzer"]["locate_beep"] = bool(bz.get("locate_beep", False))
        cfg["buzzer"]["poweroff_beep"] = bool(bz.get("poweroff_beep", False))
        try:
            cfg["buzzer"]["cpu_alarm_c"] = max(60, min(98, int(bz.get("cpu_alarm_c", 88))))
            cfg["buzzer"]["hdd_alarm_c"] = max(40, min(70, int(bz.get("hdd_alarm_c", 55))))
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("journal_watch"), dict):
        jw = raw["journal_watch"]
        cfg["journal_watch"]["enabled"] = bool(jw.get("enabled", True))
        cfg["journal_watch"]["storage_io"] = bool(jw.get("storage_io", True))
        cfg["journal_watch"]["oom_mce"] = bool(jw.get("oom_mce", True))
        cfg["journal_watch"]["service_fail"] = bool(jw.get("service_fail", True))
        cfg["journal_watch"]["ssh_bruteforce"] = bool(jw.get("ssh_bruteforce", True))
        cfg["journal_watch"]["beep_on_alert"] = bool(jw.get("beep_on_alert", True))
        cfg["journal_watch"]["ssh_beep"] = bool(jw.get("ssh_beep", False))
        try:
            cfg["journal_watch"]["ssh_threshold"] = max(2, min(30, int(jw.get("ssh_threshold", 5))))
            cfg["journal_watch"]["hold_sec"] = max(15, min(600, int(jw.get("hold_sec", 120))))
        except (TypeError, ValueError):
            pass

    if isinstance(raw.get("fnos_events"), dict):
        fn = raw["fnos_events"]
        cfg["fnos_events"]["enabled"] = bool(fn.get("enabled", True))
        cfg["fnos_events"]["storage"] = bool(fn.get("storage", True))
        cfg["fnos_events"]["app_crash"] = bool(fn.get("app_crash", True))
        cfg["fnos_events"]["login_fail"] = bool(fn.get("login_fail", True))
        cfg["fnos_events"]["cpu_alarm"] = bool(fn.get("cpu_alarm", False))
        cfg["fnos_events"]["beep_on_alert"] = bool(fn.get("beep_on_alert", True))
        try:
            cfg["fnos_events"]["poll_interval_sec"] = max(10, min(120, int(fn.get("poll_interval_sec", 20))))
            cfg["fnos_events"]["login_threshold"] = max(2, min(30, int(fn.get("login_threshold", 5))))
        except (TypeError, ValueError):
            pass

    return cfg


def decode_journal_msg(raw_msg):
    if isinstance(raw_msg, str):
        return raw_msg
    if isinstance(raw_msg, list):
        try:
            return bytes(b & 0xFF for b in raw_msg).decode("utf-8", errors="ignore")
        except (TypeError, ValueError):
            return ""
    return ""


def classify_journal_entry(entry, jw_cfg, ssh_hits, now_mono):
    """Classify one journalctl JSON record into (category, short_msg) or None.

    Pure function for unit testing; strictly guards against self-loop noise
    and harmless system units (nut-server, trim_miniscreen, trim_wayland).
    """
    if not isinstance(entry, dict) or not jw_cfg.get("enabled", True):
        return None
    unit_src = str(entry.get("_SYSTEMD_UNIT") or "")
    ident = str(entry.get("SYSLOG_IDENTIFIER") or "")
    transport = str(entry.get("_TRANSPORT") or "")
    msg = decode_journal_msg(entry.get("MESSAGE")).strip()
    if not msg:
        return None
    # Self-loop guard: never react to our own log lines
    if unit_src == "lenovo-x1-hw.service" or "lenovo-x1-hw" in ident or "[lenovo-x1-hw]" in msg:
        return None

    short_msg = re.sub(r"\s+", " ", msg)[:160]

    if transport == "kernel" or ident in ("kernel", "mdadm", "smartd"):
        if jw_cfg.get("storage_io", True) and JOURNAL_STORAGE_RE.search(msg):
            return "storage_io", short_msg
        if jw_cfg.get("oom_mce", True) and JOURNAL_OOM_MCE_RE.search(msg):
            return "oom_mce", short_msg

    if jw_cfg.get("service_fail", True) and (ident == "systemd" or unit_src == "init.scope"):
        target_unit = str(entry.get("UNIT") or "")
        if target_unit in JOURNAL_CRITICAL_UNITS and JOURNAL_SVC_FAIL_RE.search(msg):
            return "service_fail", f"{target_unit}: {short_msg}"[:160]
        if not target_unit and JOURNAL_SVC_FAIL_RE.search(msg):
            for u in JOURNAL_CRITICAL_UNITS:
                if u in msg:
                    return "service_fail", short_msg

    if jw_cfg.get("ssh_bruteforce", True) and ident in ("sshd", "sshd-session"):
        if JOURNAL_SSH_FAIL_RE.search(msg):
            ssh_hits.append(now_mono)
            cutoff = now_mono - 120.0
            while ssh_hits and ssh_hits[0] < cutoff:
                ssh_hits.popleft()
            threshold = max(2, min(30, int(jw_cfg.get("ssh_threshold", 5))))
            if len(ssh_hits) >= threshold:
                count = len(ssh_hits)
                ssh_hits.clear()
                return "ssh_bruteforce", f"120s 内 {count} 次 SSH 登录失败 ({short_msg})"[:160]

    return None


class JournalWatcher:
    """Zero-dependency read-only journalctl -f -n 0 -o json listener."""

    def __init__(self, get_cfg_fn, on_match_fn):
        self._get_cfg = get_cfg_fn
        self._on_match = on_match_fn
        self._stop = threading.Event()
        self._proc = None
        self._thread = None
        self._lock = threading.Lock()
        self.active = False

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._terminate_proc()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self.active = False

    def _terminate_proc(self):
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _loop(self):
        jbin = shutil.which("journalctl")
        if not jbin:
            return
        ssh_hits = collections.deque(maxlen=64)
        while not self._stop.is_set():
            jw_cfg = self._get_cfg().get("journal_watch", {})
            if not jw_cfg.get("enabled", True):
                self.active = False
                self._terminate_proc()
                self._stop.wait(2.0)
                continue
            try:
                proc = subprocess.Popen(
                    [jbin, "-f", "-n", "0", "-o", "json", "--no-pager"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                )
            except OSError:
                self.active = False
                self._stop.wait(5.0)
                continue
            with self._lock:
                self._proc = proc
            self.active = True
            try:
                while not self._stop.is_set():
                    if not self._get_cfg().get("journal_watch", {}).get("enabled", True):
                        break
                    line = proc.stdout.readline()
                    if not line:
                        break
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    res = classify_journal_entry(entry, self._get_cfg().get("journal_watch", {}), ssh_hits, time.monotonic())
                    if res is not None:
                        cat, short_msg = res
                        self._on_match(cat, short_msg)
            finally:
                self.active = False
                self._terminate_proc()
            if not self._stop.is_set():
                self._stop.wait(2.0)


def classify_fnos_event(row, fn_cfg, login_hits, now_mono):
    """Classify one row from fnOS eventlogger_service log table.

    row = (id, serviceId, loglevel, eventId, parameter, logtime)
    Returns (category, severity, short_msg) or None.
    """
    if not fn_cfg.get("enabled", True) or not row or len(row) < 6:
        return None
    _id, service_id, loglevel, event_id, param, _logtime = row
    svc = str(service_id or "")
    ev = str(event_id or "")
    try:
        lvl = int(loglevel or 0)
    except (TypeError, ValueError):
        lvl = 0
    if not ev or lvl < 1:
        return None

    detail = ""
    if param:
        detail = re.sub(r"\s+", " ", str(param)).strip()[:100]
    summary = f"{svc}/{ev}" + (f" ({detail})" if detail else "")

    if ev in ("DiskWarning", "StorageBroken", "DISK_IO_ERR") and fn_cfg.get("storage", True):
        sev = "critical" if (ev in ("StorageBroken", "DISK_IO_ERR") or lvl >= 3) else "warning"
        return "fnos_storage", sev, summary[:160]

    if ev == "APP_CRASH" or (lvl >= 2 and svc == "trim.app-center"):
        if fn_cfg.get("app_crash", True):
            return "fnos_app", "warning", summary[:160]
        return None

    if ev == "CPU_USAGE_ALARM" and fn_cfg.get("cpu_alarm", False):
        return "fnos_cpu", "warning", summary[:160]

    if ev == "LoginFail" and fn_cfg.get("login_fail", True):
        login_hits.append(now_mono)
        cutoff = now_mono - 120.0
        while login_hits and login_hits[0] < cutoff:
            login_hits.popleft()
        thr = max(2, min(30, int(fn_cfg.get("login_threshold", 5))))
        if len(login_hits) >= thr:
            cnt = len(login_hits)
            login_hits.clear()
            return "fnos_login", "security", f"120s 内 {cnt} 次飞牛 Web 登录失败 ({ev})"[:160]

    return None


class FnosEventWatcher:
    """Short-lived read-only SQLite watcher for fnOS eventlogger_service.

    Strictly uses ?mode=ro URI, never holds persistent locks, skips all
    pre-existing historical rows on startup, and degrades silently if the
    DB is absent or fnOS changes schema in a future upgrade.
    """

    REQUIRED_COLS = {"id", "serviceId", "loglevel", "eventId"}

    def __init__(self, get_cfg_fn, on_match_fn, db_path=FNOS_EVENT_DB_PATH):
        self._get_cfg = get_cfg_fn
        self._on_match = on_match_fn
        self._db_path = db_path
        self._stop = threading.Event()
        self._thread = None
        self.available = False
        self.schema_ok = False
        self.last_id = None
        self.status_msg = "初始化中"

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _open_ro(self):
        return sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=2.0)

    def _poll_once(self, login_hits):
        fn_cfg = self._get_cfg().get("fnos_events", {})
        if not fn_cfg.get("enabled", True):
            self.status_msg = "已禁用"
            return
        if not os.path.isfile(self._db_path):
            self.available = False
            self.schema_ok = False
            self.status_msg = "未检测到日志库（已跳过）"
            return
        conn = None
        try:
            conn = self._open_ro()
            cur = conn.cursor()
            if not self.schema_ok:
                cols = {r[1] for r in cur.execute("PRAGMA table_info(log)").fetchall()}
                if not self.REQUIRED_COLS.issubset(cols):
                    self.available = True
                    self.schema_ok = False
                    self.status_msg = "表结构变化（已自动降级）"
                    return
                self.schema_ok = True
            self.available = True
            if self.last_id is None:
                max_row = cur.execute("SELECT MAX(id) FROM log").fetchone()
                self.last_id = int(max_row[0] or 0) if max_row else 0
                self.status_msg = "监听中（只读短连接）"
                return
            rows = cur.execute(
                "SELECT id, serviceId, loglevel, eventId, parameter, logtime FROM log WHERE id > ? ORDER BY id ASC LIMIT 50",
                (self.last_id,),
            ).fetchall()
            self.status_msg = "监听中（只读短连接）"
            now_m = time.monotonic()
            for row in rows:
                try:
                    rid = int(row[0])
                    if rid > self.last_id:
                        self.last_id = rid
                except (TypeError, ValueError):
                    pass
                res = classify_fnos_event(row, fn_cfg, login_hits, now_m)
                if res is not None:
                    cat, sev, short_msg = res
                    self._on_match(cat, sev, short_msg)
        except sqlite3.Error as e:
            self.status_msg = f"只读跳过 ({type(e).__name__})"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _loop(self):
        login_hits = collections.deque(maxlen=64)
        while not self._stop.is_set():
            self._poll_once(login_hits)
            interval = max(10, min(120, int(self._get_cfg().get("fnos_events", {}).get("poll_interval_sec", 20))))
            self._stop.wait(interval)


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


def read_dmi_info():
    fields = (
        "sys_vendor",
        "product_name",
        "board_vendor",
        "board_name",
        "board_version",
        "bios_vendor",
        "bios_version",
        "bios_date",
    )
    info = {}
    for k in fields:
        try:
            with open(f"/sys/class/dmi/id/{k}", "r", encoding="utf-8", errors="ignore") as f:
                info[k] = f.read().strip()
        except OSError:
            info[k] = ""
    return info


def check_dmi_is_x1(dmi):
    vendor_lc = f"{dmi.get('sys_vendor', '')} {dmi.get('board_vendor', '')}".lower()
    product_lc = dmi.get("product_name", "").lower()
    board_lc = dmi.get("board_name", "").lower()
    bios_lc = dmi.get("bios_vendor", "").lower()
    # Skip strict fail only if DMI directory is completely unreadable
    if not vendor_lc.strip() and not product_lc and not bios_lc:
        return True, ""
    is_lenovo = "lenovo" in vendor_lc
    is_x1 = ("cloudstorage x1" in product_lc) or (
        board_lc == "x1"
        and not any(bad in product_lc for bad in ("thinkpad", "yoga", "legion", "ideapad"))
    )
    is_ami = "american megatrends" in bios_lc
    if is_lenovo and is_x1 and is_ami:
        return True, ""
    return False, (
        f"DMI 机型不匹配：{dmi.get('sys_vendor') or '未知'} "
        f"{dmi.get('product_name') or '未知'} (主板: {dmi.get('board_name') or '未知'}, "
        f"BIOS: {dmi.get('bios_vendor') or '未知'})"
    )


def find_pcspkr_dev():
    for name_path in sorted(glob.glob("/sys/class/input/event*/device/name")):
        try:
            with open(name_path, "r", encoding="utf-8", errors="ignore") as f:
                if "PC Speaker" in f.read():
                    ev = os.path.basename(os.path.dirname(os.path.dirname(name_path)))
                    dev_path = f"/dev/input/{ev}"
                    if os.path.exists(dev_path):
                        return dev_path
        except OSError:
            continue
    return None


def probe_hardware():
    """Inspect Lenovo X1 Personal Cloud compatibility without modifying state."""
    reasons = []
    dmi = read_dmi_info()
    dmi_ok, dmi_reason = check_dmi_is_x1(dmi)
    if not dmi_ok:
        reasons.append(dmi_reason)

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
    pcspkr_dev = find_pcspkr_dev()
    return {
        "supported": len(reasons) == 0,
        "dmi": dmi,
        "chip_id": f"0x{chip_id:04x}" if chip_id is not None else None,
        "gpio_base0": gpio_base0,
        "gpio_base1": gpio_base1,
        "power_dev": pwr_dev,
        "pcspkr_dev": pcspkr_dev,
        "it87_loaded": is_it87_loaded(),
        "drivetemp_loaded": has_drivetemp_hwmon(),
        "has_hdparm": shutil.which("hdparm") is not None,
        "has_nmcli": shutil.which("nmcli") is not None,
        "has_ethtool": shutil.which("ethtool") is not None,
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

                old4e = rd(0x4E)
                outb(EC_IDX, 0x4E)
                outb(EC_DAT, old4e & 0xF8)
                try:
                    for hi, lo in FAN_TACH_REGS:
                        c = (rd(hi) << 8) | rd(lo)
                        rpms.append(int(1350000 / (c * 2)) if 0 < c < 0xFFFF else 0)
                finally:
                    outb(EC_IDX, 0x4E)
                    outb(EC_DAT, old4e)
    except OSError:
        pass
    return rpms


def ec_read_voltages():
    """Read IT8613E EC bank-0 voltages (3VSB=0x27, VBAT=0x28, AVCC3=0x2F, LSB 22mV)."""
    if not is_it8613_hardware():
        return {}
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

                old4e = rd(0x4E)
                outb(EC_IDX, 0x4E)
                outb(EC_DAT, old4e & 0xF8)
                try:
                    r_vsb3 = rd(0x27)
                    r_vbat = rd(0x28)
                    r_avcc3 = rd(0x2F)
                finally:
                    outb(EC_IDX, 0x4E)
                    outb(EC_DAT, old4e)
        if 0xFF in (r_vsb3, r_vbat, r_avcc3):
            return {}
        vbat = round(r_vbat * 0.022, 3)
        return {
            "avcc3_v": round(r_avcc3 * 0.022, 3),
            "vsb3_v": round(r_vsb3 * 0.022, 3),
            "vbat_v": vbat,
            "vbat_low": (vbat < VBAT_LOW_V),
        }
    except OSError:
        return {}


class RaplReader:
    DOMAINS = (
        ("package_w", "/sys/class/powercap/intel-rapl:0"),
        ("core_w", "/sys/class/powercap/intel-rapl:0:0"),
        ("uncore_w", "/sys/class/powercap/intel-rapl:0:1"),
        ("dram_w", "/sys/class/powercap/intel-rapl:0:2"),
    )

    def __init__(self):
        self.prev = {}
        self.prev_ts = None

    def sample(self):
        now = time.monotonic()
        cur = {}
        out = {}
        for key, base in self.DOMAINS:
            ep = os.path.join(base, "energy_uj")
            mp = os.path.join(base, "max_energy_range_uj")
            try:
                with open(ep, "r") as f:
                    val = int(f.read().strip())
                with open(mp, "r") as f:
                    max_val = int(f.read().strip())
                cur[key] = (val, max_val)
            except (OSError, ValueError):
                continue
        if self.prev_ts is not None and (now - self.prev_ts) >= 1.0:
            dt = now - self.prev_ts
            for key, (val, max_val) in cur.items():
                if key in self.prev:
                    p_val, _ = self.prev[key]
                    diff = val - p_val
                    if diff < 0:
                        diff += max_val
                    watts = (diff / 1_000_000.0) / dt
                    if 0.0 <= watts <= 60.0:
                        out[key] = round(watts, 2)
        self.prev = cur
        self.prev_ts = now
        return out


def read_cpu_freq_mhz():
    freqs = []
    for p in sorted(glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq")):
        try:
            with open(p) as f:
                freqs.append(int(f.read().strip()) / 1000.0)
        except (OSError, ValueError):
            continue
    return int(round(sum(freqs) / len(freqs))) if freqs else None


def beep_async(preset="short", freq_hz=None, duration_ms=None):
    if freq_hz is not None:
        freq = max(300, min(3000, int(freq_hz)))
        dur_ms = max(40, min(500, int(duration_ms if duration_ms is not None else 180)))
        notes = [(freq, dur_ms, 0)]
    else:
        notes = BEEP_PRESETS.get(preset, BEEP_PRESETS["short"])
    dev = find_pcspkr_dev()
    if not dev:
        return False

    def _run():
        try:
            fd = os.open(dev, os.O_WRONLY | os.O_CLOEXEC)
        except OSError:
            return
        try:
            for idx, (freq, dur_ms, gap_ms) in enumerate(notes):
                ev_on = struct.pack(INPUT_EVENT_FMT, 0, 0, EV_SND, SND_TONE, freq)
                os.write(fd, ev_on)
                time.sleep(dur_ms / 1000.0)
                ev_off = struct.pack(INPUT_EVENT_FMT, 0, 0, EV_SND, SND_TONE, 0)
                os.write(fd, ev_off)
                if gap_ms > 0 and idx + 1 < len(notes):
                    time.sleep(gap_ms / 1000.0)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    threading.Thread(target=_run, daemon=True).start()
    return True


def compute_poweroff_countdown_sec(now_dt, ps_cfg, uptime_sec):
    if not ps_cfg.get("enabled", False) or uptime_sec < 90.0:
        return None
    try:
        _, off_min = parse_hhmm(ps_cfg.get("poweroff_time", "01:00"), "01:00")
    except ValueError:
        return None
    oh, om = divmod(off_min, 60)
    allowed = set(ps_cfg.get("weekdays", [1, 2, 3, 4, 5, 6, 7]))
    for offset in (0, 1):
        cand = (now_dt + datetime.timedelta(days=offset)).replace(hour=oh, minute=om, second=0, microsecond=0)
        if cand.isoweekday() not in allowed:
            continue
        diff = (cand - now_dt).total_seconds()
        if 0 < diff <= 120.0:
            return int(round(diff))
    return None


def read_rtc_info():
    info = {"alarm_irq": False, "alrm_time": "", "alrm_date": "", "batt_status": "", "rtc_utc": ""}
    try:
        with open(RTC_PROC_PATH, "r", encoding="utf-8", errors="ignore") as f:
            kv = {}
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    kv[k.strip()] = v.strip()
        info["alarm_irq"] = (kv.get("alarm_IRQ", "").lower() == "yes")
        info["alrm_time"] = kv.get("alrm_time", "")
        info["alrm_date"] = kv.get("alrm_date", "")
        info["batt_status"] = kv.get("batt_status", "")
        if kv.get("rtc_date") and kv.get("rtc_time"):
            info["rtc_utc"] = f"{kv['rtc_date']} {kv['rtc_time']}"
    except OSError:
        pass
    return info


def set_rtc_wakealarm(epoch):
    """Set (epoch > 0) or clear (epoch == 0) /sys/class/rtc/rtc0/wakealarm."""
    try:
        with open(RTC_WAKEALARM_PATH, "w", encoding="utf-8") as f:
            f.write("0\n")
        if epoch and int(epoch) > 0:
            with open(RTC_WAKEALARM_PATH, "w", encoding="utf-8") as f:
                f.write(f"{int(epoch)}\n")
            return read_rtc_info()["alarm_irq"]
        return True
    except OSError as e:
        log(f"wakealarm 写入失败: {e}")
        return False


def parse_zram_algos(raw_text):
    """Parse /sys/block/zram0/comp_algorithm -> (active_algo, available_list)."""
    active = ""
    algos = []
    for tok in (raw_text or "").split():
        if tok.startswith("[") and tok.endswith("]") and len(tok) > 2:
            name = tok[1:-1]
            active = name
        else:
            name = tok
        if ZRAM_ALGO_RE.match(name) and name not in algos:
            algos.append(name)
    return active, algos


def parse_meminfo(text):
    """Parse /proc/meminfo text into MiB metrics."""
    kb = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            kb[k.strip()] = int(parts[0])
    total = kb.get("MemTotal", 0)
    avail = kb.get("MemAvailable", kb.get("MemFree", 0))
    free = kb.get("MemFree", 0)
    cached = kb.get("Cached", 0) + kb.get("Buffers", 0)
    stotal = kb.get("SwapTotal", 0)
    sfree = kb.get("SwapFree", 0)
    sused = max(0, stotal - sfree)
    return {
        "total_mb": round(total / 1024.0, 1),
        "avail_mb": round(avail / 1024.0, 1),
        "free_mb": round(free / 1024.0, 1),
        "used_mb": round(max(0, total - avail) / 1024.0, 1),
        "cached_mb": round(cached / 1024.0, 1),
        "swap_total_mb": round(stotal / 1024.0, 1),
        "swap_free_mb": round(sfree / 1024.0, 1),
        "swap_used_mb": round(sused / 1024.0, 1),
    }


def parse_swaps(text):
    """Parse /proc/swaps text into structured device list (MiB)."""
    items = []
    for line in (text or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            size_kb = int(parts[2])
            used_kb = int(parts[3])
            prio = int(parts[4])
        except ValueError:
            continue
        path = parts[0]
        items.append({
            "path": path,
            "type": parts[1],
            "size_mb": round(size_kb / 1024.0, 1),
            "used_mb": round(used_kb / 1024.0, 1),
            "prio": prio,
            "is_zram": path.startswith("/dev/zram"),
        })
    return items


def parse_zram_mm_stat(text):
    """Parse /sys/block/zram0/mm_stat into MiB and ratio metrics."""
    vals = []
    for tok in (text or "").split():
        try:
            vals.append(int(tok))
        except ValueError:
            break
    if len(vals) < 3:
        return None
    orig_b = vals[0]
    compr_b = vals[1]
    mem_used_b = vals[2]
    mem_limit_b = vals[3] if len(vals) > 3 else 0
    mem_max_b = vals[4] if len(vals) > 4 else 0
    same_pages = vals[5] if len(vals) > 5 else 0
    pages_compacted = vals[6] if len(vals) > 6 else 0
    ratio = round(orig_b / mem_used_b, 2) if mem_used_b > 0 else 0.0
    data_ratio = round(orig_b / compr_b, 2) if compr_b > 0 else 0.0
    saved_b = max(0, orig_b - mem_used_b)
    return {
        "orig_mb": round(orig_b / (1024.0 * 1024.0), 1),
        "compr_mb": round(compr_b / (1024.0 * 1024.0), 1),
        "mem_used_mb": round(mem_used_b / (1024.0 * 1024.0), 1),
        "mem_limit_mb": round(mem_limit_b / (1024.0 * 1024.0), 1),
        "mem_used_max_mb": round(mem_max_b / (1024.0 * 1024.0), 1),
        "same_pages": same_pages,
        "pages_compacted": pages_compacted,
        "ratio": ratio,
        "data_ratio": data_ratio,
        "saved_mb": round(saved_b / (1024.0 * 1024.0), 1),
    }


def check_zram_reconfig_safety(mem_avail_mb, zram_used_mb, margin_mb=ZRAM_SAFETY_MARGIN_MB):
    """Ensure MemAvailable > zram_used + safety_margin before swapoff."""
    needed = float(zram_used_mb) + float(margin_mb)
    avail = float(mem_avail_mb)
    if avail > needed:
        return True, f"安全检查通过：可用 {avail:.0f} MiB > 需求 {needed:.0f} MiB（含 {margin_mb} MiB 余量）"
    return False, (
        f"已拦截危险操作：当前物理可用内存 {avail:.0f} MiB 不足，无法安全回收 "
        f"zram 已用 {zram_used_mb:.0f} MiB + {margin_mb} MiB 安全余量（共需 {needed:.0f} MiB），"
        "请先释放内存或仅调整 swappiness"
    )


def _read_text_quiet(path):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def _read_int_quiet(path, default=None):
    raw = _read_text_quiet(path).strip()
    try:
        return int(raw)
    except ValueError:
        return default


def read_psi_memory():
    out = {"some_avg10": 0.0, "full_avg10": 0.0}
    raw = _read_text_quiet("/proc/pressure/memory")
    for line in raw.splitlines():
        if line.startswith("some ") or line.startswith("full "):
            key = "some_avg10" if line.startswith("some ") else "full_avg10"
            m = re.search(r"avg10=([0-9.]+)", line)
            if m:
                try:
                    out[key] = round(float(m.group(1)), 2)
                except ValueError:
                    pass
    return out


def read_oom_kill_count():
    for line in _read_text_quiet("/proc/vmstat").splitlines():
        if line.startswith("oom_kill "):
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                return int(parts[1])
    return 0


def read_top_swap_procs(limit=10):
    items = []
    total_kb = 0
    for status_path in glob.glob("/proc/[0-9]*/status"):
        pid_s = status_path.split("/")[2]
        if not pid_s.isdigit():
            continue
        raw = _read_text_quiet(status_path)
        if not raw:
            continue
        name = ""
        swap_kb = 0
        for line in raw.splitlines():
            if line.startswith("Name:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("VmSwap:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    swap_kb = int(parts[1])
                break
        if swap_kb > 0:
            total_kb += swap_kb
            items.append((swap_kb, int(pid_s), name or pid_s))
    items.sort(key=lambda x: x[0], reverse=True)
    out = []
    for swap_kb, pid, name in items[:limit]:
        out.append({
            "pid": pid,
            "name": name,
            "swap_mb": round(swap_kb / 1024.0, 1),
            "share_pct": round((swap_kb / total_kb) * 100.0, 1) if total_kb > 0 else 0.0,
        })
    return out


def read_zram_configured_defaults():
    algo = "lz4"
    size_mb = 1024
    raw = _read_text_quiet(ZRAM_SCRIPT_PATH)
    if raw:
        m_algo = re.search(r'^\s*ALGO="([^"]+)"', raw, re.MULTILINE)
        if m_algo and ZRAM_ALGO_RE.match(m_algo.group(1)):
            algo = m_algo.group(1)
        m_size = re.search(r'^\s*SIZE_BYTES="(\d+)"', raw, re.MULTILINE)
        if m_size:
            try:
                mb = int(round(int(m_size.group(1)) / (1024.0 * 1024.0)))
                if ZRAM_MIN_SIZE_MB <= mb <= ZRAM_MAX_SIZE_MB:
                    size_mb = mb
            except ValueError:
                pass
    return algo, size_mb


def read_zram_status():
    mem = parse_meminfo(_read_text_quiet("/proc/meminfo"))
    swaps = parse_swaps(_read_text_quiet("/proc/swaps"))
    zram_swap = next((s for s in swaps if s["path"] == "/dev/zram0"), None)
    zram_used_mb = zram_swap["used_mb"] if zram_swap else 0.0
    disk_swap_used_mb = round(sum(s["used_mb"] for s in swaps if not s["is_zram"]), 1)

    present = os.path.isdir(ZRAM_SYS_DIR)
    active_algo, avail_algos = parse_zram_algos(_read_text_quiet(os.path.join(ZRAM_SYS_DIR, "comp_algorithm")))
    disksize_b = _read_int_quiet(os.path.join(ZRAM_SYS_DIR, "disksize"), 0) or 0
    disksize_mb = round(disksize_b / (1024.0 * 1024.0), 1)
    mm_stat = parse_zram_mm_stat(_read_text_quiet(os.path.join(ZRAM_SYS_DIR, "mm_stat"))) if present else None

    cfg_algo, cfg_size_mb = read_zram_configured_defaults()
    swappiness = _read_int_quiet("/proc/sys/vm/swappiness", 60)
    page_cluster = _read_int_quiet("/proc/sys/vm/page-cluster", 3)
    psi = read_psi_memory()
    oom_kill = read_oom_kill_count()
    zswap_raw = _read_text_quiet("/sys/module/zswap/parameters/enabled").strip().upper()
    zswap_enabled = zswap_raw in ("Y", "1", "TRUE")
    safety_ok, safety_msg = check_zram_reconfig_safety(mem["avail_mb"], zram_used_mb, ZRAM_SAFETY_MARGIN_MB)

    return {
        "present": present,
        "active": bool(zram_swap),
        "service_exists": os.path.isfile(ZRAM_SERVICE_PATH) and os.path.isfile(ZRAM_SCRIPT_PATH),
        "service_enabled": os.path.islink(ZRAM_ENABLE_LINK) or os.path.exists(ZRAM_ENABLE_LINK),
        "configured_size_mb": int(round(disksize_mb)) if disksize_mb >= ZRAM_MIN_SIZE_MB else cfg_size_mb,
        "configured_algo": active_algo or cfg_algo,
        "disksize_mb": disksize_mb,
        "algo": active_algo or cfg_algo,
        "available_algos": avail_algos if avail_algos else list(ZRAM_FALLBACK_ALGOS),
        "mm_stat": mm_stat,
        "mem": mem,
        "swaps": swaps,
        "zram_used_mb": zram_used_mb,
        "disk_swap_used_mb": disk_swap_used_mb,
        "swappiness": swappiness,
        "page_cluster": page_cluster,
        "psi_some_avg10": psi["some_avg10"],
        "psi_full_avg10": psi["full_avg10"],
        "oom_kill": oom_kill,
        "zswap_enabled": zswap_enabled,
        "top_swap": read_top_swap_procs(10),
        "safety_margin_mb": ZRAM_SAFETY_MARGIN_MB,
        "safety_ok": safety_ok,
        "safety_msg": safety_msg,
    }


def _write_sysctl_zram(swappiness, page_cluster=0):
    sw = max(0, min(200, int(swappiness)))
    pc = max(0, min(8, int(page_cluster)))
    content = (
        "# Managed by lenovo-x1-hw (zram tuning)\n"
        f"vm.swappiness = {sw}\n"
        f"vm.page-cluster = {pc}\n"
    )
    os.makedirs(os.path.dirname(ZRAM_SYSCTL_PATH), exist_ok=True)
    tmp = ZRAM_SYSCTL_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, ZRAM_SYSCTL_PATH)
    for proc_p, val in (("/proc/sys/vm/swappiness", sw), ("/proc/sys/vm/page-cluster", pc)):
        try:
            with open(proc_p, "w", encoding="utf-8") as f:
                f.write(f"{val}\n")
        except OSError as e:
            log(f"sysctl 写入 {proc_p} 失败: {e}")
    return sw, pc


def apply_zram_swappiness(swappiness):
    try:
        sw = int(swappiness)
    except (TypeError, ValueError):
        return False, "swappiness 参数无效（需 0–200 整数）"
    sw = max(0, min(200, sw))
    try:
        cur_pc = _read_int_quiet("/proc/sys/vm/page-cluster", 0)
        _write_sysctl_zram(sw, 0 if cur_pc is None else cur_pc)
        return True, f"已实时应用并持久化 vm.swappiness = {sw}（无需重建 zram0）"
    except OSError as e:
        return False, f"写入 swappiness 失败: {e}"


def _find_sbin(name):
    cand = f"/usr/sbin/{name}"
    if os.path.isfile(cand):
        return cand
    return shutil.which(name) or cand


def _render_zram_script(size_mb, algo, prio=ZRAM_PRIO):
    size_bytes = int(size_mb) * 1024 * 1024
    modprobe_bin = _find_sbin("modprobe")
    mkswap_bin = _find_sbin("mkswap")
    swapon_bin = _find_sbin("swapon")
    swapoff_bin = _find_sbin("swapoff")
    return f"""#!/bin/bash
# Managed by lenovo-x1-hw — zram0 swap service script
set -euo pipefail

ALGO="{algo}"
SIZE_BYTES="{size_bytes}"
PRIO="{prio}"
DEV="/dev/zram0"
SYS_DIR="/sys/block/zram0"

start_zram() {{
  if grep -q "^${{DEV}} " /proc/swaps 2>/dev/null; then
    exit 0
  fi
  if [ ! -d "${{SYS_DIR}}" ]; then
    {modprobe_bin} zram num_devices=1
    for _ in $(seq 1 20); do
      [ -d "${{SYS_DIR}}" ] && break
      sleep 0.1
    done
  fi
  echo 1 > "${{SYS_DIR}}/reset" 2>/dev/null || true
  if [ -f "${{SYS_DIR}}/comp_algorithm" ]; then
    echo "${{ALGO}}" > "${{SYS_DIR}}/comp_algorithm"
  fi
  echo "${{SIZE_BYTES}}" > "${{SYS_DIR}}/disksize"
  {mkswap_bin} "${{DEV}}" >/dev/null
  {swapon_bin} -p "${{PRIO}}" "${{DEV}}"
}}

stop_zram() {{
  if grep -q "^${{DEV}} " /proc/swaps 2>/dev/null; then
    {swapoff_bin} "${{DEV}}"
  fi
  if [ -f "${{SYS_DIR}}/reset" ]; then
    echo 1 > "${{SYS_DIR}}/reset" 2>/dev/null || true
  fi
}}

case "${{1:-}}" in
  start) start_zram ;;
  stop) stop_zram ;;
  *) echo "Usage: $0 {{start|stop}}" >&2; exit 2 ;;
esac
"""


def _render_zram_service():
    return f"""[Unit]
Description=Configure Lenovo X1 zram0 compressed swap
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={ZRAM_SCRIPT_PATH} start
ExecStop={ZRAM_SCRIPT_PATH} stop

[Install]
WantedBy=multi-user.target
"""


def apply_zram_config(enabled, size_mb, algo, swappiness):
    """Apply zram0 configuration safely with mandatory swapoff OOM guard."""
    try:
        enabled = bool(enabled)
        size_mb = max(ZRAM_MIN_SIZE_MB, min(ZRAM_MAX_SIZE_MB, int(size_mb)))
        swappiness = max(0, min(200, int(swappiness)))
        algo = str(algo or "lz4").strip().lower()
    except (TypeError, ValueError):
        return False, "zram 参数格式无效"

    if not ZRAM_ALGO_RE.match(algo):
        return False, f"不支持的压缩算法: {algo}"

    cur = read_zram_status()
    if enabled and not cur["present"]:
        subprocess.run([_find_sbin("modprobe"), "zram", "num_devices=1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.2)
        cur = read_zram_status()

    avail_algos = cur["available_algos"]
    if enabled and algo not in avail_algos:
        return False, f"内核不支持压缩算法 {algo}（可选: {', '.join(avail_algos)}）"

    cur_active = cur["active"]
    cur_size_mb = int(round(cur["disksize_mb"])) if cur["disksize_mb"] > 0 else 0
    cur_algo = cur["algo"]
    needs_swapoff = cur_active and (not enabled or size_mb != cur_size_mb or algo != cur_algo)

    if needs_swapoff:
        ok, reason = check_zram_reconfig_safety(cur["mem"]["avail_mb"], cur["zram_used_mb"], ZRAM_SAFETY_MARGIN_MB)
        if not ok:
            return False, reason

    try:
        _write_sysctl_zram(swappiness, 0 if enabled else 3)
        os.makedirs(os.path.dirname(ZRAM_SCRIPT_PATH), exist_ok=True)
        with open(ZRAM_SCRIPT_PATH + ".tmp", "w", encoding="utf-8") as f:
            f.write(_render_zram_script(size_mb, algo, ZRAM_PRIO))
        os.chmod(ZRAM_SCRIPT_PATH + ".tmp", 0o755)
        os.replace(ZRAM_SCRIPT_PATH + ".tmp", ZRAM_SCRIPT_PATH)

        with open(ZRAM_SERVICE_PATH + ".tmp", "w", encoding="utf-8") as f:
            f.write(_render_zram_service())
        os.chmod(ZRAM_SERVICE_PATH + ".tmp", 0o644)
        os.replace(ZRAM_SERVICE_PATH + ".tmp", ZRAM_SERVICE_PATH)
    except OSError as e:
        return False, f"写入 zram 配置脚本失败: {e}"

    subprocess.run(["systemctl", "daemon-reload"], check=False, timeout=20)
    try:
        if not enabled:
            res = subprocess.run(
                ["systemctl", "disable", "--now", ZRAM_SERVICE_NAME],
                capture_output=True, text=True, timeout=60,
            )
            after = read_zram_status()
            if after["active"]:
                detail = (res.stderr or res.stdout or "").strip()[:120]
                return False, f"停用 zram0 失败，仍处于激活状态：{detail}"
            return True, f"已安全停用并取消开机自启 zram0（swappiness={swappiness}）"

        subprocess.run(["systemctl", "enable", ZRAM_SERVICE_NAME], check=False, timeout=20)
        if needs_swapoff:
            res = subprocess.run(
                ["systemctl", "restart", ZRAM_SERVICE_NAME],
                capture_output=True, text=True, timeout=90,
            )
        elif not cur_active:
            res = subprocess.run(
                ["systemctl", "start", ZRAM_SERVICE_NAME],
                capture_output=True, text=True, timeout=45,
            )
        else:
            return True, f"zram0 容量与算法未变，已更新并持久化 swappiness={swappiness}"

        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()[:140]
            return False, f"应用 zram0 失败 (rc={res.returncode}): {detail}"
        after = read_zram_status()
        if not after["active"]:
            return False, "服务已执行，但 /dev/zram0 未出现在 /proc/swaps"
        return True, (
            f"已应用并开机自启：zram0 {int(round(after['disksize_mb']))} MiB · "
            f"{after['algo']} · prio {ZRAM_PRIO} · swappiness={swappiness}"
        )
    except subprocess.TimeoutExpired:
        return False, "执行 systemctl 操作超时，请检查内存压力与服务状态"


def compute_next_wake_epoch(now_dt, wake_str, weekdays):
    _, wake_min = parse_hhmm(wake_str, "07:30")
    wh, wm = divmod(wake_min, 60)
    allowed = set(weekdays or [1, 2, 3, 4, 5, 6, 7])
    for offset in range(0, 8):
        day = (now_dt + datetime.timedelta(days=offset)).replace(hour=wh, minute=wm, second=0, microsecond=0)
        if day.isoweekday() not in allowed:
            continue
        if (day - now_dt).total_seconds() >= 60:
            return int(day.timestamp()), day.strftime("%Y-%m-%d %H:%M")
    return None, None


def read_net_speed_mbps(ifname):
    raw = _read_text_quiet(f"/sys/class/net/{ifname}/speed").strip()
    try:
        sp = int(raw)
        return sp if sp > 0 else None
    except ValueError:
        return None


def read_wol_status():
    res = []
    for ifname in physical_wired_ifaces():
        entry = {"iface": ifname, "mac": "", "carrier": False, "speed_mbps": None, "wakeup": "", "wol": ""}
        for key, path in (
            ("mac", f"/sys/class/net/{ifname}/address"),
            ("wakeup", f"/sys/class/net/{ifname}/device/power/wakeup"),
        ):
            try:
                with open(path) as f:
                    entry[key] = f.read().strip()
            except OSError:
                pass
        try:
            with open(f"/sys/class/net/{ifname}/carrier") as f:
                entry["carrier"] = (f.read().strip() == "1")
        except OSError:
            pass
        if entry["carrier"]:
            entry["speed_mbps"] = read_net_speed_mbps(ifname)
        if shutil.which("ethtool"):
            try:
                out = subprocess.check_output(["ethtool", ifname], text=True, stderr=subprocess.DEVNULL, timeout=3)
                for line in out.splitlines():
                    s = line.strip()
                    if s.startswith("Wake-on:"):
                        entry["wol"] = s.split(":", 1)[1].strip()
                        break
            except Exception:
                pass
        res.append(entry)
    return res


def read_detailed_sensors():
    """Read fine-grained Core 0/1 temp & freq, iGPU (i915) temp & freq, and board (acpitz) temp."""
    out = {"package_c": None, "board_c": None, "cores": [], "gpu": {"temp_c": None, "cur_mhz": None, "act_mhz": None, "max_mhz": None}}
    core_temps = {}
    for hdir in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = _read_text_quiet(os.path.join(hdir, "name")).strip().lower()
        if name == "acpitz":
            v = _read_int_quiet(os.path.join(hdir, "temp1_input"))
            if v is not None:
                out["board_c"] = round(v / 1000.0, 1)
        elif name == "i915":
            v = _read_int_quiet(os.path.join(hdir, "temp1_input"))
            if v is not None:
                out["gpu"]["temp_c"] = round(v / 1000.0, 1)
        elif name == "coretemp":
            for inp_p in sorted(glob.glob(os.path.join(hdir, "temp*_input"))):
                lbl_p = inp_p.replace("_input", "_label")
                lbl = _read_text_quiet(lbl_p).strip()
                v = _read_int_quiet(inp_p)
                if v is None:
                    continue
                deg = round(v / 1000.0, 1)
                if lbl.startswith("Package"):
                    out["package_c"] = deg
                else:
                    m = re.match(r"Core\s+(\d+)", lbl)
                    if m:
                        core_temps[int(m.group(1))] = deg
    if out["board_c"] is None:
        v = _read_int_quiet("/sys/class/thermal/thermal_zone0/temp")
        if v is not None and _read_text_quiet("/sys/class/thermal/thermal_zone0/type").strip() == "acpitz":
            out["board_c"] = round(v / 1000.0, 1)
    # Pair cores with cpufreq scaling_cur_freq
    cpu_freqs = {}
    for p in sorted(glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")):
        m = re.search(r"/cpu(\d+)/", p)
        v = _read_int_quiet(p)
        if m and v is not None:
            cpu_freqs[int(m.group(1))] = int(round(v / 1000.0))
    for cid in sorted(set(core_temps) | set(cpu_freqs)):
        out["cores"].append({"id": cid, "temp_c": core_temps.get(cid), "freq_mhz": cpu_freqs.get(cid)})
    # Intel i915 GT freqs (card0 / card1)
    for cdir in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
        cur_p = os.path.join(cdir, "gt_cur_freq_mhz")
        if os.path.isfile(cur_p):
            out["gpu"]["cur_mhz"] = _read_int_quiet(cur_p)
            out["gpu"]["act_mhz"] = _read_int_quiet(os.path.join(cdir, "gt_act_freq_mhz"))
            out["gpu"]["max_mhz"] = _read_int_quiet(os.path.join(cdir, "gt_max_freq_mhz"))
            break
    return out


def parse_efibootmgr(text):
    """Parse `efibootmgr -v` output -> real OS boot entries (deduplicating fallback UEFI OS)."""
    boot_current = ""
    boot_next = ""
    raw_entries = []
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("BootCurrent:"):
            val = s.split(":", 1)[1].strip()
            if BOOT_NUM_RE.match(val):
                boot_current = val.upper()
        elif s.startswith("BootNext:"):
            val = s.split(":", 1)[1].strip()
            if BOOT_NUM_RE.match(val):
                boot_next = val.upper()
        else:
            m = re.match(r"^Boot([0-9A-Fa-f]{4})(\*?)\s+(.+)$", s)
            if not m:
                continue
            num = m.group(1).upper()
            rest = m.group(3)
            if "\t" in rest:
                label, desc = rest.split("\t", 1)
            else:
                parts = re.split(r"\s{2,}", rest, maxsplit=1)
                label = parts[0]
                desc = parts[1] if len(parts) > 1 else ""
            label = label.strip()
            desc = desc.strip()
            desc_u = desc.upper()
            # Filter out PXE / HTTP / VenHw-only firmware entries
            if "PXE" in label.upper() or "HTTP" in label.upper() or "PXE" in desc_u:
                continue
            if "HD(" not in desc_u or "FILE(" not in desc_u:
                continue
            m_hd = re.search(r"HD\([^)]+\)", desc, re.IGNORECASE)
            hd_sig = m_hd.group(0).upper() if m_hd else ""
            m_file = re.search(r"File\(([^)]+)\)", desc, re.IGNORECASE)
            efi_path = m_file.group(1) if m_file else ""
            raw_entries.append({
                "num": num,
                "label": label or f"Boot{num}",
                "efi_path": efi_path,
                "hd_sig": hd_sig,
                "is_fallback": ("\\EFI\\BOOT\\BOOTX64.EFI" in efi_path.upper()) or label.upper() == "UEFI OS",
            })
    named_hds = {e["hd_sig"] for e in raw_entries if not e["is_fallback"] and e["hd_sig"]}
    entries = []
    for e in raw_entries:
        if e["is_fallback"] and e["hd_sig"] in named_hds:
            continue
        entries.append({
            "num": e["num"],
            "label": e["label"],
            "efi_path": e["efi_path"],
            "current": (e["num"] == boot_current),
            "next": (e["num"] == boot_next),
        })
    return {
        "supported": bool(entries),
        "multi_os": len(entries) >= 2,
        "boot_current": boot_current,
        "boot_next": boot_next,
        "entries": entries,
    }


def read_efibootmgr_info():
    ebm = shutil.which("efibootmgr") or "/usr/bin/efibootmgr"
    if not os.path.isfile(ebm):
        return {"supported": False, "multi_os": False, "boot_current": "", "boot_next": "", "entries": []}
    try:
        out = subprocess.check_output([ebm, "-v"], text=True, stderr=subprocess.DEVNULL, timeout=5)
        return parse_efibootmgr(out)
    except Exception:
        return {"supported": False, "multi_os": False, "boot_current": "", "boot_next": "", "entries": []}


def apply_bootnext(boot_num, reboot=False):
    bn = str(boot_num or "").strip().upper()
    if not BOOT_NUM_RE.match(bn):
        return False, "无效的引导项编号"
    info = read_efibootmgr_info()
    target = next((e for e in info["entries"] if e["num"] == bn), None)
    if not target:
        return False, f"引导项 Boot{bn} 不在可切换的系统列表中"
    ebm = shutil.which("efibootmgr") or "/usr/bin/efibootmgr"
    try:
        subprocess.check_call([ebm, "-n", bn], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
    except Exception as e:
        return False, f"设置 BootNext 失败: {e}"
    verify = read_efibootmgr_info()
    if verify["boot_next"] != bn:
        return False, f"校验 BootNext 失败（期望 {bn}，实际 {verify['boot_next'] or '无'}）"
    if reboot:
        def _delayed_reboot():
            time.sleep(1.5)
            os.sync()
            subprocess.Popen(["systemctl", "reboot"])
        threading.Thread(target=_delayed_reboot, daemon=True).start()
        return True, f"已设定下次启动 {target['label']} (Boot{bn})，即将重启..."
    return True, f"已设定下次启动 {target['label']} (Boot{bn})，下次重启自动生效"


def clear_bootnext():
    ebm = shutil.which("efibootmgr") or "/usr/bin/efibootmgr"
    try:
        res = subprocess.run([ebm, "-N"], capture_output=True, text=True, timeout=8)
        if res.returncode == 0 and not read_efibootmgr_info()["boot_next"]:
            return True, "已清除 BootNext（恢复默认引导顺序）"
    except Exception:
        pass
    # Fallback for efibootmgr 17 bug ("Boot entry 0001 does not exist", rc=17)
    efivar = "/sys/firmware/efi/efivars/BootNext-8be4df61-93ca-11d2-aa0d-00e098032b8c"
    try:
        if os.path.exists(efivar):
            chattr = shutil.which("chattr") or "/usr/bin/chattr"
            if os.path.isfile(chattr):
                subprocess.run([chattr, "-i", efivar], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            os.remove(efivar)
        if not read_efibootmgr_info()["boot_next"]:
            return True, "已清除 BootNext（恢复默认引导顺序）"
        return False, "清除 BootNext 后校验仍存在"
    except Exception as e:
        return False, f"清除 BootNext 失败: {e}"


def snapshot_proc_io():
    """Lightweight snapshot of per-process read_bytes + write_bytes for HDD wake culprit diffing."""
    snap = {}
    my_pid = os.getpid()
    for io_path in glob.glob("/proc/[0-9]*/io"):
        pid_s = io_path.split("/")[2]
        if not pid_s.isdigit():
            continue
        pid = int(pid_s)
        if pid == my_pid:
            continue
        raw = _read_text_quiet(io_path)
        if not raw:
            continue
        rb = wb = 0
        for line in raw.splitlines():
            if line.startswith("read_bytes:"):
                try:
                    rb = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif line.startswith("write_bytes:"):
                try:
                    wb = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
        if rb > 0 or wb > 0:
            name = _read_text_quiet(f"/proc/{pid}/comm").strip() or pid_s
            snap[pid] = (name, rb, wb)
    return snap


def compute_proc_io_delta(prev_snap, cur_snap, limit=5):
    """Diff two proc I/O snapshots and return top processes causing real disk I/O."""
    items = []
    for pid, (name, rb, wb) in (cur_snap or {}).items():
        if pid not in (prev_snap or {}):
            continue
        _, prb, pwb = prev_snap[pid]
        dr = max(0, rb - prb)
        dw = max(0, wb - pwb)
        tot = dr + dw
        if tot >= 4096:
            items.append((tot, pid, name, round(dr / 1024.0, 1), round(dw / 1024.0, 1)))
    items.sort(key=lambda x: x[0], reverse=True)
    return [
        {"pid": pid, "name": name, "read_kb": rk, "write_kb": wk}
        for _, pid, name, rk, wk in items[:limit]
    ]


def compute_calibration_summary(results):
    """Return (min_spin_pwm, recommended_min_pwm) from calibration points."""
    spinning_pwms = sorted(int(r["pwm"]) for r in (results or []) if r.get("pwm", 0) > 0 and r.get("spinning"))
    if not spinning_pwms:
        return None, None
    min_spin = spinning_pwms[0]
    rec = min(255, max(MIN_NONZERO_PWM, min_spin + 5))
    return min_spin, rec


def compute_energy_metrics(est_cfg, pkg_w, awake_hdd_cnt, sleep_hdd_cnt, total_sec, sleep_sec, pkg_wh, est_wh, since_str):
    base_w = float(est_cfg.get("base_overhead_w", 6.0))
    awake_w = float(est_cfg.get("hdd_awake_w", 5.0))
    sleep_w = float(est_cfg.get("hdd_sleep_w", 0.7))
    price = float(est_cfg.get("price_per_kwh", 0.55))
    cur_pkg = float(pkg_w) if pkg_w is not None else 0.0
    est_now_w = round(cur_pkg + base_w + awake_hdd_cnt * awake_w + sleep_hdd_cnt * sleep_w, 2)
    if total_sec > 0:
        est_avg_w = round((est_wh * 3600.0) / total_sec, 2)
        sleep_pct = round((sleep_sec / total_sec) * 100.0, 1) if (awake_hdd_cnt + sleep_hdd_cnt) > 0 else None
    else:
        est_avg_w = est_now_w
        sleep_pct = None
    est_month_kwh = round((est_avg_w * 24.0 * 30.0) / 1000.0, 2)
    est_month_cost = round(est_month_kwh * price, 2)
    return {
        "est_now_w": est_now_w,
        "est_avg_w": est_avg_w,
        "est_month_kwh": est_month_kwh,
        "est_month_cost": est_month_cost,
        "pkg_wh": round(pkg_wh, 4),
        "est_wh": round(est_wh, 3),
        "hdd_sleep_pct": sleep_pct,
        "tracked_sec": int(round(total_sec)),
        "since": since_str or "",
        "awake_hdd_cnt": int(awake_hdd_cnt),
        "sleep_hdd_cnt": int(sleep_hdd_cnt),
    }


def load_energy_buckets():
    try:
        with open(ENERGY_STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("buckets"), list):
            cutoff = int(time.time() // 300) - 288
            cleaned = [b for b in data["buckets"] if isinstance(b, list) and len(b) == 5 and b[0] >= cutoff]
            return cleaned, str(data.get("since") or "")
    except (OSError, ValueError, TypeError):
        pass
    return [], datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def save_energy_buckets(buckets, since_str):
    try:
        os.makedirs(os.path.dirname(ENERGY_STATE_PATH), exist_ok=True)
        tmp = ENERGY_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "since": since_str, "buckets": list(buckets)}, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, ENERGY_STATE_PATH)
    except OSError:
        pass


def read_hdd_rw_per_dev(hdd_devs):
    """Read per-HDD (ops, sectors) from /proc/diskstats (zero wake)."""
    out = {}
    if not hdd_devs:
        return out
    try:
        with open("/proc/diskstats", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 10 and parts[2] in hdd_devs:
                    ops = int(parts[3]) + int(parts[7])
                    sectors = int(parts[5]) + int(parts[9])
                    out[parts[2]] = (ops, sectors)
    except (OSError, ValueError):
        pass
    return out


def read_fnos_disk_sleep_config():
    cfg = {"internal_min": None, "external_min": None, "wakeup_mode": None}
    try:
        with open("/usr/trim/etc/disk_idle", "r", encoding="utf-8", errors="ignore") as f:
            nums = [int(x) for x in f.read().split() if x.isdigit()]
        if len(nums) >= 1:
            cfg["internal_min"] = nums[0]
        if len(nums) >= 2:
            cfg["external_min"] = nums[1]
    except (OSError, ValueError):
        pass
    try:
        with open("/usr/trim/etc/disk_wakeup", "r", encoding="utf-8", errors="ignore") as f:
            val = f.read().strip()
        if val.isdigit():
            cfg["wakeup_mode"] = int(val)
    except (OSError, ValueError):
        pass
    return cfg


def read_hdd_rw_counter(hdd_devs):
    """Read cumulative read+write I/O count for HDDs from /proc/diskstats (zero wake)."""
    return sum(v[0] for v in read_hdd_rw_per_dev(hdd_devs).values())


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
        with zram_op_lock:
            z_busy_snap = zram_busy
            z_msg_snap = zram_last_msg
            z_ok_snap = zram_last_ok
        with fan_cal_lock:
            fcal_snap = dict(fan_cal_state)
            fcal_snap["results"] = list(fan_cal_state["results"])
        with energy_lock:
            e_tot = sum(b[1] for b in energy_buckets)
            e_slp = sum(b[2] for b in energy_buckets)
            e_pwh = sum(b[3] for b in energy_buckets)
            e_ewh = sum(b[4] for b in energy_buckets)
            e_since = energy_since
        hdd_total_cnt = sum(1 for m in disk_meta.values() if m.get("is_hdd"))
        hdd_sleep_cnt = sum(1 for m in disk_meta.values() if m.get("is_hdd") and m.get("dev") in sleeping_devs)
        hdd_awake_cnt = max(0, hdd_total_cnt - hdd_sleep_cnt)
        energy_snap = compute_energy_metrics(
            cfg.get("power_estimate", {}),
            cached_rapl.get("package_w"),
            hdd_awake_cnt,
            hdd_sleep_cnt,
            e_tot,
            e_slp,
            e_pwh,
            e_ewh,
            e_since,
        )
        lan_speeds = [w["speed_mbps"] for w in cached_wol if w.get("carrier") and w.get("speed_mbps")]
        lan_speed_mbps = max(lan_speeds) if lan_speeds else None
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

    rapl = RaplReader()
    last_slow_poll = 0.0
    cached_wol = []
    cached_fnos_sleep = read_fnos_disk_sleep_config()
    cached_voltages = {}
    cached_rapl = {}
    cached_detailed_sensors = read_detailed_sensors()
    cached_cpu_mhz = None
    cached_rtc = read_rtc_info()
    cached_boot = read_efibootmgr_info()
    boot_last_msg = ""
    boot_last_ok = True
    cached_zram = read_zram_status()
    zram_op_lock = threading.Lock()
    zram_busy = False
    zram_last_msg = ""
    zram_last_ok = True
    prev_hdd_rw = None
    prev_hdd_dev_rw = {}
    prev_proc_io = {}
    wake_events = collections.deque(maxlen=20)
    last_hdd_io_ts = time.monotonic()
    last_overheat_beep_ts = -999.0
    last_poweroff_date = None

    # 24h rolling energy & HDD sleep-rate buckets (288 x 5-min buckets)
    energy_lock = threading.Lock()
    loaded_buckets, loaded_since = load_energy_buckets()
    energy_buckets = collections.deque(loaded_buckets, maxlen=288)
    energy_since = loaded_since or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    last_energy_mono = time.monotonic()
    last_energy_save_mono = time.monotonic()

    # Fan PWM-RPM calibration state (background daemon thread)
    fan_cal_lock = threading.Lock()
    fan_cal_cancel = threading.Event()
    fan_cal_state = {
        "active": False,
        "step": 0,
        "total": len(FAN_CALIBRATION_STEPS),
        "current_pwm": None,
        "results": [],
        "min_spin_pwm": None,
        "recommended_min_pwm": None,
        "msg": "",
    }

    if cfg["buzzer"].get("startup_beep", False):
        beep_async("short")

    cpu_samples = collections.deque(maxlen=cfg["fan"]["cpu_avg_samples"])
    cur_pwm = None
    last_hdd_eff = None
    last_cpu_eff = None
    last_rpms = []
    sensor_fail_active = False
    fan_stall_count = 0
    fan_stall_boost = False
    overheat_active = False
    overheat_streak = 0
    raid_degraded = False
    prev_raid_degraded = False
    last_countdown_beep_date = None
    last_hdd_t = None
    last_cpu_t = None
    last_cpu_avg = None
    cur_status_alert_mode = None
    cur_status_alert_reason = None
    cur_poweroff_cd = None

    # Unified AlertBus (hardware state machine + journald + read-only fnOS eventlogger)
    alert_lock = threading.Lock()
    recent_alerts = collections.deque(maxlen=15)
    latched_alerts = {}  # category -> dict(source, category, severity, label, msg, time, expires_mono, is_drill)
    jw_matched_count = 0
    fnos_matched_count = 0
    alert_last_beep_ts = {}
    alert_pending_publish = False

    def dispatch_alert(source, cat, severity, short_msg, override_hold=None, is_drill=False):
        nonlocal jw_matched_count, fnos_matched_count, alert_pending_publish
        now_m = time.monotonic()
        al_cfg = cfg.get("alerts", {})
        hold_mode = override_hold if override_hold is not None else str(al_cfg.get("hold_mode") or "latch")
        label = ALL_ALERT_LABELS.get(cat, cat)
        tag = "[演练] " if is_drill else ""
        ts_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if is_drill:
            expires_mono = now_m + 10.0
        elif hold_mode == "1h":
            expires_mono = now_m + 3600.0
        elif hold_mode == "latch":
            expires_mono = None
        else:
            expires_mono = now_m  # log_only: do not latch physical LED

        with alert_lock:
            if not is_drill:
                if source == "journald":
                    jw_matched_count += 1
                elif source == "fnos_events":
                    fnos_matched_count += 1
            recent_alerts.append({
                "time": ts_str,
                "source": source,
                "category": cat,
                "severity": severity,
                "label": f"{tag}{label}",
                "msg": short_msg,
            })
            if hold_mode != "log_only" or is_drill:
                latched_alerts[cat] = {
                    "id": cat,
                    "source": source,
                    "category": cat,
                    "severity": severity,
                    "label": f"{tag}{label}",
                    "msg": f"{tag}{short_msg}",
                    "time": ts_str,
                    "latched": (expires_mono is None),
                    "expires_mono": expires_mono,
                    "is_drill": is_drill,
                }
            alert_pending_publish = True

        log(f"统一告警 [{source}] {tag}{label}: {short_msg[:120]}")

        jw_cfg = cfg.get("journal_watch", {})
        fn_cfg = cfg.get("fnos_events", {})
        allow_beep = (jw_cfg.get("beep_on_alert", True) if source == "journald" else fn_cfg.get("beep_on_alert", True))
        if allow_beep:
            if severity == "security":
                if jw_cfg.get("ssh_beep", False) and can_beep(critical=False):
                    if now_m - alert_last_beep_ts.get(cat, -999.0) >= 120.0:
                        alert_last_beep_ts[cat] = now_m
                        beep_async("double")
            elif severity == "critical":
                if can_beep(critical=True) and (now_m - alert_last_beep_ts.get(cat, -999.0) >= 120.0):
                    alert_last_beep_ts[cat] = now_m
                    beep_async("alarm")
            elif severity == "warning":
                if can_beep(critical=False) and (now_m - alert_last_beep_ts.get(cat, -999.0) >= 180.0):
                    alert_last_beep_ts[cat] = now_m
                    beep_async("raid")

    def handle_journal_match(cat, short_msg, override_hold=None, is_drill=False):
        sev = "security" if cat == "ssh_bruteforce" else ("critical" if cat in ("storage_io", "oom_mce") else "warning")
        dispatch_alert("journald", cat, sev, short_msg, override_hold=override_hold, is_drill=is_drill)

    def handle_fnos_match(cat, severity, short_msg, override_hold=None, is_drill=False):
        dispatch_alert("fnos_events", cat, severity, short_msg, override_hold=override_hold, is_drill=is_drill)

    def clear_all_latched():
        with alert_lock:
            latched_alerts.clear()

    journal_watcher = JournalWatcher(lambda: cfg, handle_journal_match)
    journal_watcher.start()
    fnos_watcher = FnosEventWatcher(lambda: cfg, handle_fnos_match)
    fnos_watcher.start()

    # Interactive action overrides
    last_action_id = None
    locate_slot = None
    locate_until = 0.0
    breath_preview_until = 0.0
    led_test_target = None
    led_test_until = 0.0
    fan_boost_until = 0.0

    pwr_press_ts = None
    pwr_long_fired = False
    pwr_pending_single_at = None
    pwr_last_click_release_ts = -100.0
    pwr_last_toggle_ts = -100.0
    rst_press_ts = None
    rst_long_fired = False

    def can_beep(critical=False):
        bz = cfg["buzzer"]
        if in_night and bz.get("quiet_at_night", True):
            return bool(critical and bz.get("allow_critical_at_night", False))
        return True

    def build_active_alerts():
        now_m = time.monotonic()
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        items = []
        # 1. Live persistent hardware states (auto-clear on recovery)
        if fan_stall_boost:
            items.append({"id": "fan_stall", "source": "hardware", "category": "fan_stall", "severity": "critical", "label": "风扇停转", "msg": f"检测到转速异常 {last_rpms}，已强制拉升", "time": now_str, "latched": False, "remaining_sec": 0})
        if sensor_fail_active:
            items.append({"id": "sensor_fail", "source": "hardware", "category": "sensor_fail", "severity": "critical", "label": "传感器失效", "msg": "温度读数缺失，已切入安全兜底转速", "time": now_str, "latched": False, "remaining_sec": 0})
        if overheat_active:
            items.append({"id": "overheat", "source": "hardware", "category": "overheat", "severity": "critical", "label": "持续高温", "msg": f"CPU均温 {None if last_cpu_avg is None else round(last_cpu_avg,1)}°C / HDD {last_hdd_t}°C", "time": now_str, "latched": False, "remaining_sec": 0})
        if raid_degraded:
            items.append({"id": "raid_degraded", "source": "hardware", "category": "raid_degraded", "severity": "warning", "label": "阵列降级", "msg": "检测到 /proc/mdstat 阵列降级，请尽快检查硬盘", "time": now_str, "latched": False, "remaining_sec": 0})
        # 2. Latched / timed log alerts (from journald + fnOS eventlogger)
        with alert_lock:
            expired = [k for k, v in latched_alerts.items() if v["expires_mono"] is not None and now_m >= v["expires_mono"]]
            for k in expired:
                latched_alerts.pop(k, None)
            for v in latched_alerts.values():
                rem = 0 if v["expires_mono"] is None else max(0, int(round(v["expires_mono"] - now_m)))
                items.append({
                    "id": v["id"],
                    "source": v["source"],
                    "category": v["category"],
                    "severity": v["severity"],
                    "label": v["label"],
                    "msg": v["msg"],
                    "time": v["time"],
                    "latched": v["latched"],
                    "remaining_sec": rem,
                })
        sev_rank = {"critical": 0, "warning": 1, "security": 2, "info": 3}
        items.sort(key=lambda x: sev_rank.get(x["severity"], 9))
        return items

    def compute_status_alert():
        al = cfg.get("alerts", {})
        al_enabled = bool(al.get("enabled", True))
        cd_enabled = bool(al.get("poweroff_countdown", False))
        vbat_led = bool(al.get("vbat_daytime_led", True))
        sec_lan = bool(al.get("security_lan_led", False))
        cd_sec = compute_poweroff_countdown_sec(
            datetime.datetime.now(), cfg["power_schedule"], time.monotonic() - _started_mono
        )
        active = build_active_alerts()
        has_sec = sec_lan and any(a["severity"] == "security" for a in active)
        if al_enabled:
            crit = next((a for a in active if a["severity"] == "critical"), None)
            if crit:
                return "orange_fast", crit["label"], True, cd_sec, has_sec, active
            warn = next((a for a in active if a["severity"] == "warning"), None)
            if warn:
                return "orange_slow", warn["label"], True, cd_sec, has_sec, active
        if cd_enabled and cd_sec is not None and 0 < cd_sec <= 120:
            return "white_blink", "关机倒计时", False, cd_sec, has_sec, active
        if disk_states and all(st == "absent" for st in disk_states.values()):
            return "orange_on", "无硬盘", True, cd_sec, has_sec, active
        if vbat_led and cached_voltages.get("vbat_low") and not in_night:
            return "orange_on", "CMOS 电池偏低", False, cd_sec, has_sec, active
        return None, None, False, cd_sec, has_sec, active

    def publish_status(hdd_t=None, cpu_t=None, cpu_avg=None):
        hdd_idle_sec = None if prev_hdd_rw is None else int(max(0.0, time.monotonic() - last_hdd_io_ts))
        next_wake_epoch, next_wake_str = compute_next_wake_epoch(
            datetime.datetime.now(),
            cfg["power_schedule"]["wake_time"],
            cfg["power_schedule"]["weekdays"],
        )
        al_mode, al_reason, _, cd_sec, j_ssh, active_alerts = compute_status_alert()
        with alert_lock:
            j_cnt = jw_matched_count
            fn_cnt = fnos_matched_count
            rec = list(recent_alerts)
            has_latched = bool(latched_alerts)
            top_latched = next((a for a in active_alerts if a["source"] in ("journald", "fnos_events")), None)
        with zram_op_lock:
            z_busy_snap = zram_busy
            z_msg_snap = zram_last_msg
            z_ok_snap = zram_last_ok
        with fan_cal_lock:
            fcal_snap = dict(fan_cal_state)
            fcal_snap["results"] = list(fan_cal_state["results"])
        with energy_lock:
            e_tot = sum(b[1] for b in energy_buckets)
            e_slp = sum(b[2] for b in energy_buckets)
            e_pwh = sum(b[3] for b in energy_buckets)
            e_ewh = sum(b[4] for b in energy_buckets)
            e_since = energy_since
        hdd_total_cnt = sum(1 for m in disk_meta.values() if m.get("is_hdd"))
        hdd_sleep_cnt = sum(1 for m in disk_meta.values() if m.get("is_hdd") and m.get("dev") in sleeping_devs)
        hdd_awake_cnt = max(0, hdd_total_cnt - hdd_sleep_cnt)
        energy_snap = compute_energy_metrics(
            cfg.get("power_estimate", {}),
            cached_rapl.get("package_w"),
            hdd_awake_cnt,
            hdd_sleep_cnt,
            e_tot,
            e_slp,
            e_pwh,
            e_ewh,
            e_since,
        )
        lan_speeds = [w["speed_mbps"] for w in cached_wol if w.get("carrier") and w.get("speed_mbps")]
        lan_speed_mbps = max(lan_speeds) if lan_speeds else None
        write_status_atomic({
            "executor_version": EXECUTOR_VERSION,
            "executor_active": True,
            "hardware_supported": True,
            "dmi": hw.get("dmi", {}),
            "chip_id": hw["chip_id"],
            "gpio_base0": hw["gpio_base0"],
            "pcspkr_dev": hw.get("pcspkr_dev"),
            "drivetemp_loaded": has_drivetemp_hwmon(),
            "has_hdparm": hw["has_hdparm"],
            "has_nmcli": hw["has_nmcli"],
            "has_ethtool": hw.get("has_ethtool", False),
            "started_at": _started_at,
            "uptime_sec": int(time.monotonic() - _started_mono),
            "data_dir": data_dir,
            "it87_conflict": it87_conflict,
            "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            "leds_enabled": leds_enabled,
            "in_night_schedule": in_night,
            "status_led_mode": last_sys_white_mode,
            "status_alert_mode": al_mode,
            "status_alert_reason": al_reason,
            "raid_degraded": raid_degraded,
            "overheat_active": overheat_active,
            "poweroff_countdown_sec": cd_sec,
            "active_alerts": active_alerts,
            "has_latched_alerts": has_latched,
            "recent_alerts": rec,
            "journal_watch": {
                "active": journal_watcher.active,
                "alert_active": bool(top_latched),
                "alert_category": top_latched["category"] if top_latched else None,
                "alert_label": top_latched["label"] if top_latched else "",
                "alert_message": top_latched["msg"] if top_latched else "",
                "alert_remaining_sec": top_latched["remaining_sec"] if top_latched else 0,
                "ssh_alert_active": j_ssh,
                "matched_count": j_cnt,
                "recent_matches": [r for r in rec if r["source"] == "journald"],
            },
            "fnos_events": {
                "available": fnos_watcher.available,
                "schema_ok": fnos_watcher.schema_ok,
                "status_msg": fnos_watcher.status_msg,
                "last_id": fnos_watcher.last_id,
                "matched_count": fn_cnt,
                "recent_matches": [r for r in rec if r["source"] == "fnos_events"],
            },
            "lan_ok": lan_ok,
            "lan_speed_mbps": lan_speed_mbps,
            "disk_states": {str(k): v for k, v in disk_states.items()},
            "disks": disk_meta,
            "sleeping_disks": sorted(sleeping_devs),
            "all_hdds_asleep": all_hdds_asleep,
            "hdd_max_c": None if hdd_t is None else round(hdd_t, 1),
            "cpu_c": None if cpu_t is None else round(cpu_t, 1),
            "cpu_avg_c": None if cpu_avg is None else round(cpu_avg, 1),
            "cpu_freq_mhz": cached_cpu_mhz,
            "detailed_sensors": cached_detailed_sensors,
            "voltages": cached_voltages,
            "rapl": cached_rapl,
            "energy": energy_snap,
            "rtc": cached_rtc,
            "wol": cached_wol,
            "boot_menu": {**cached_boot, "last_msg": boot_last_msg, "last_ok": boot_last_ok},
            "next_wake_at": next_wake_str,
            "next_wake_epoch": next_wake_epoch,
            "standby_diag": {
                "disk_idle_min": cached_fnos_sleep.get("internal_min"),
                "disk_idle_ext_min": cached_fnos_sleep.get("external_min"),
                "wakeup_mode": cached_fnos_sleep.get("wakeup_mode"),
                "hdd_idle_sec": hdd_idle_sec,
                "wake_events": list(wake_events),
            },
            "zram": {**cached_zram, "busy": z_busy_snap, "last_msg": z_msg_snap, "last_ok": z_ok_snap},
            "fan_control_active": (cfg["fan"]["enabled"] and not it87_conflict),
            "fan_manual_active": (cfg["fan"]["enabled"] and not it87_conflict and bool(cfg["fan"].get("manual_enabled", False))),
            "fan_calibration": fcal_snap,
            "fan_sensor_fallback": sensor_fail_active,
            "fan_stall_boost": fan_stall_boost,
            "fan_boost_active": time.monotonic() < fan_boost_until,
            "locate_slot": locate_slot if time.monotonic() < locate_until else None,
            "breath_preview_active": time.monotonic() < breath_preview_until,
            "led_test_target": led_test_target if time.monotonic() < led_test_until else None,
            "led_test_remaining_sec": max(0, int(round(led_test_until - time.monotonic()))) if time.monotonic() < led_test_until else 0,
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
        nonlocal last_action_id, locate_slot, locate_until, breath_preview_until, led_test_target, led_test_until, fan_boost_until
        nonlocal last_fan_poll, last_led_poll, cached_zram, zram_busy, zram_last_msg, zram_last_ok, alert_pending_publish
        nonlocal cached_boot, boot_last_msg, boot_last_ok, cur_pwm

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
                    publish_now = True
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
                            if cfg["buzzer"].get("locate_beep", False) and can_beep(critical=False):
                                beep_async("locate")
                            log(f"界面操作: 定位闪烁 DISK{slot}（{int(secs)}s）")
                        elif slot is None:
                            locate_slot = None
                            locate_until = 0.0
                    elif kind == "test_breath":
                        secs = max(3.0, min(30.0, float(act.get("seconds", 6))))
                        breath_preview_until = now + secs
                        log(f"界面操作: 预览 STATUS 呼吸灯（{int(secs)}s）")
                    elif kind == "led_test":
                        target = act.get("target")
                        if not target or target == "stop":
                            led_test_target = None
                            led_test_until = 0.0
                            log("界面操作: 停止指示灯自检")
                        elif target in LED_TEST_TARGETS:
                            secs = max(3.0, min(30.0, float(act.get("seconds", 5))))
                            led_test_target = target
                            led_test_until = now + secs
                            log(f"界面操作: 指示灯自检 {target}（{int(secs)}s）")
                    elif kind == "fan_boost":
                        secs = max(5.0, min(120.0, float(act.get("seconds", 30))))
                        fan_boost_until = now + secs
                        last_fan_poll = 0.0
                        log(f"界面操作: 风扇临时全速（{int(secs)}s）")
                    elif kind == "fan_boost_stop":
                        fan_boost_until = 0.0
                        last_fan_poll = 0.0
                        log("界面操作: 停止风扇临时全速")
                    elif kind == "fan_calibrate":
                        if it87_conflict:
                            with fan_cal_lock:
                                fan_cal_state["msg"] = "检测到内核 it87 模块已加载，无法执行标定"
                        elif not cfg["fan"].get("enabled", True):
                            with fan_cal_lock:
                                fan_cal_state["msg"] = "请先开启「接管风扇控制」再执行标定"
                        else:
                            with fan_cal_lock:
                                already = fan_cal_state["active"]
                                if not already:
                                    fan_cal_cancel.clear()
                                    fan_cal_state.update({
                                        "active": True,
                                        "step": 0,
                                        "total": len(FAN_CALIBRATION_STEPS),
                                        "current_pwm": None,
                                        "results": [],
                                        "min_spin_pwm": None,
                                        "recommended_min_pwm": None,
                                        "msg": "正在执行 PWM–RPM 实机标定（约 25s，结束后自动恢复温控）...",
                                    })
                            if not already:
                                def _run_fan_cal():
                                    nonlocal cur_pwm, last_fan_poll, alert_pending_publish
                                    res_list = []
                                    log("风扇标定: 开始 PWM–RPM 扫描")
                                    try:
                                        for idx, pwm_v in enumerate(FAN_CALIBRATION_STEPS, 1):
                                            if fan_cal_cancel.is_set() or not running:
                                                break
                                            with fan_cal_lock:
                                                fan_cal_state["step"] = idx
                                                fan_cal_state["current_pwm"] = pwm_v
                                            ec_set_pwm(pwm_v)
                                            cur_pwm = pwm_v
                                            with alert_lock:
                                                alert_pending_publish = True
                                            wait_s = 3.5 if pwm_v == 0 else 2.8
                                            deadline = time.monotonic() + wait_s
                                            while time.monotonic() < deadline:
                                                if fan_cal_cancel.is_set() or not running:
                                                    break
                                                time.sleep(0.2)
                                            if fan_cal_cancel.is_set() or not running:
                                                break
                                            rpms = ec_read_rpms()
                                            lr = rpms[0] if len(rpms) >= 1 else None
                                            rr = rpms[1] if len(rpms) >= 2 else None
                                            mx = max([r for r in (lr, rr) if r is not None], default=0)
                                            res_list.append({
                                                "pwm": pwm_v,
                                                "left_rpm": lr,
                                                "right_rpm": rr,
                                                "max_rpm": mx,
                                                "spinning": (mx > 0),
                                            })
                                            with fan_cal_lock:
                                                fan_cal_state["results"] = list(res_list)
                                            with alert_lock:
                                                alert_pending_publish = True
                                        min_sp, rec_min = compute_calibration_summary(res_list)
                                        cancelled = fan_cal_cancel.is_set()
                                        if cancelled:
                                            msg = "风扇标定已取消，已恢复正常温控"
                                        elif min_sp is not None:
                                            msg = f"标定完成：最低稳转 PWM {min_sp}，建议静音下限 PWM {rec_min}（已恢复温控）"
                                        else:
                                            msg = "标定完成：未检测到转速反馈（已恢复安全转速）"
                                        with fan_cal_lock:
                                            fan_cal_state["min_spin_pwm"] = min_sp
                                            fan_cal_state["recommended_min_pwm"] = rec_min
                                            fan_cal_state["msg"] = msg
                                        log(f"风扇标定: {msg}")
                                    except Exception as e:
                                        with fan_cal_lock:
                                            fan_cal_state["msg"] = f"标定异常: {e}（已恢复安全转速）"
                                        log(f"风扇标定异常: {e}")
                                    finally:
                                        try:
                                            ec_set_pwm(cfg["fan"]["fallback_pwm"])
                                        except OSError:
                                            pass
                                        cur_pwm = None
                                        last_fan_poll = 0.0
                                        with fan_cal_lock:
                                            fan_cal_state["active"] = False
                                            fan_cal_state["current_pwm"] = None
                                        with alert_lock:
                                            alert_pending_publish = True
                                threading.Thread(target=_run_fan_cal, daemon=True).start()
                    elif kind == "fan_calibrate_stop":
                        fan_cal_cancel.set()
                        log("界面操作: 取消风扇标定")
                    elif kind == "set_bootnext":
                        ok, msg = apply_bootnext(act.get("boot_num"), reboot=bool(act.get("reboot", False)))
                        boot_last_ok, boot_last_msg = ok, msg
                        cached_boot = read_efibootmgr_info()
                        log(f"引导切换: {msg}")
                    elif kind == "clear_bootnext":
                        ok, msg = clear_bootnext()
                        boot_last_ok, boot_last_msg = ok, msg
                        cached_boot = read_efibootmgr_info()
                        log(f"引导切换: {msg}")
                    elif kind == "test_wakealarm":
                        target_ep = int(time.time()) + 120
                        ok = set_rtc_wakealarm(target_ep)
                        cached_rtc = read_rtc_info()
                        log(f"界面操作: 测试 wakealarm (+120s) -> {'已生效' if ok else '失败'}")
                        last_fan_poll = 0.0
                    elif kind == "clear_wakealarm":
                        set_rtc_wakealarm(0)
                        cached_rtc = read_rtc_info()
                        log("界面操作: 已清除 wakealarm 唤醒闹钟")
                        last_fan_poll = 0.0
                    elif kind == "arm_next_wakealarm":
                        ep, label = compute_next_wake_epoch(
                            datetime.datetime.now(),
                            cfg["power_schedule"]["wake_time"],
                            cfg["power_schedule"]["weekdays"],
                        )
                        if ep and set_rtc_wakealarm(ep):
                            cached_rtc = read_rtc_info()
                            log(f"界面操作: 已设定下次自动开机 {label}")
                        else:
                            log("界面操作: 设定下次自动开机失败")
                        last_fan_poll = 0.0
                    elif kind == "beep":
                        preset = act.get("preset", "short")
                        freq_hz = act.get("freq_hz")
                        dur_ms = act.get("duration_ms")
                        if freq_hz is not None:
                            try:
                                fval = max(300, min(3000, int(freq_hz)))
                                dval = max(40, min(500, int(dur_ms if dur_ms is not None else 180)))
                                ok = beep_async(freq_hz=fval, duration_ms=dval)
                                log(f"界面操作: 蜂鸣器自定义试响 ({fval}Hz / {dval}ms) -> {'已播放' if ok else 'PC Speaker 不可用'}")
                            except (TypeError, ValueError):
                                log("界面操作: 蜂鸣器参数无效")
                        else:
                            ok = beep_async(preset)
                            log(f"界面操作: 蜂鸣器试响 ({preset}) -> {'已播放' if ok else 'PC Speaker 不可用'}")
                    elif kind in ("clear_journal_alert", "clear_all_alerts"):
                        clear_all_latched()
                        log("界面操作: 已确认并清除所有锁存告警")
                    elif kind == "test_journal_alert":
                        cat = str(act.get("category") or "storage_io")
                        if cat not in JOURNAL_LABELS:
                            cat = "storage_io"
                        handle_journal_match(cat, f"模拟 {JOURNAL_LABELS[cat]} 演练事件", is_drill=True)
                    elif kind == "test_fnos_alert":
                        cat = str(act.get("category") or "fnos_storage")
                        if cat not in FNOS_EVENT_LABELS:
                            cat = "fnos_storage"
                        sev = "critical" if cat == "fnos_storage" else ("security" if cat == "fnos_login" else "warning")
                        handle_fnos_match(cat, sev, f"模拟 {FNOS_EVENT_LABELS[cat]} 演练事件", is_drill=True)
                    elif kind == "zram_set_swappiness":
                        with zram_op_lock:
                            if zram_busy:
                                zram_last_ok, zram_last_msg = False, "已有 zram 操作正在后台执行中，请稍候完成"
                            else:
                                ok, msg = apply_zram_swappiness(act.get("swappiness", 100))
                                zram_last_ok, zram_last_msg = ok, msg
                                cached_zram = read_zram_status()
                                log(f"zram 操作: {msg}")
                    elif kind == "zram_apply":
                        z_en = act.get("enabled", True)
                        z_sz = act.get("size_mb", 1024)
                        z_al = act.get("algo", "lz4")
                        z_sw = act.get("swappiness", 100)
                        with zram_op_lock:
                            if zram_busy:
                                zram_last_ok, zram_last_msg = False, "已有 zram 操作正在后台执行中，请勿重复提交"
                                spawn_zram = False
                            else:
                                zram_busy = True
                                zram_last_ok = True
                                zram_last_msg = "正在后台安全应用 zram 设置（不阻塞灯控与风扇）..."
                                spawn_zram = True
                        if spawn_zram:
                            def _run_zram_apply(en=z_en, sz=z_sz, al=z_al, sw=z_sw):
                                nonlocal zram_busy, zram_last_ok, zram_last_msg, cached_zram, alert_pending_publish
                                try:
                                    ok, msg = apply_zram_config(en, sz, al, sw)
                                except Exception as e:
                                    ok, msg = False, f"后台应用 zram 异常: {e}"
                                fresh = read_zram_status()
                                with zram_op_lock:
                                    cached_zram = fresh
                                    zram_last_ok, zram_last_msg = ok, msg
                                    zram_busy = False
                                log(f"zram 操作: {msg}")
                                with alert_lock:
                                    alert_pending_publish = True
                            threading.Thread(target=_run_zram_apply, daemon=True).start()
                    elif kind == "poweroff_now":
                        arm_next = bool(act.get("arm_next", True))
                        if arm_next and cfg["power_schedule"]["enabled"]:
                            ep, label = compute_next_wake_epoch(
                                datetime.datetime.now(),
                                cfg["power_schedule"]["wake_time"],
                                cfg["power_schedule"]["weekdays"],
                            )
                            if ep and set_rtc_wakealarm(ep):
                                log(f"立即关机: 已挂载下次唤醒 {label}")
                            else:
                                log("立即关机中止: 挂载 wakealarm 失败")
                                return
                        log("界面操作: 执行安全关机")
                        publish_now = False
                        publish_status(hdd_t=last_hdd_t, cpu_t=last_cpu_t, cpu_avg=last_cpu_avg)
                        trigger_safe_poweroff()
                    if publish_now:
                        apply_leds(now)
                        publish_status(hdd_t=last_hdd_t, cpu_t=last_cpu_t, cpu_avg=last_cpu_avg)

    def compute_next_timeout(now):
        if (
            pwr_press_ts is not None
            or pwr_pending_single_at is not None
            or rst_press_ts is not None
            or now < locate_until
            or now < led_test_until
            or cur_status_alert_mode == "orange_fast"
        ):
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
        nonlocal blink_phase, last_blink, cur_status_alert_mode, cur_status_alert_reason, cur_poweroff_cd
        if now - last_blink >= 0.5:
            blink_phase = not blink_phase
            last_blink = now

        fast_blink = (int(now * 5) % 2 == 0)

        if rst_press_ts is not None and not rst_long_fired:
            lan_white.set(0)
            lan_blue.set(1 if fast_blink else 0)
            return

        if led_test_target and now < led_test_until:
            t = led_test_target
            lan_white.set(1 if t in ("lan_white", "all_white") else 0)
            lan_blue.set(1 if t in ("lan_blue", "all_orange") else 0)
            for slot, (w_pin, o_pin) in disk_pins.items():
                w_pin.set(1 if t in (f"disk{slot}_white", "all_white") else 0)
                o_pin.set(1 if t in (f"disk{slot}_orange", "all_orange") else 0)
            if t in ("status_white", "all_white"):
                set_sys_led("on", False)
            elif t == "status_breath":
                set_sys_led("breath", False)
            elif t == "status_blink":
                set_sys_led("blink", False)
            elif t in ("status_orange", "all_orange"):
                set_sys_led("off", True)
            else:
                set_sys_led("off", False)
            return

        loc_active = (locate_slot is not None and now < locate_until)
        br_preview = (now < breath_preview_until)
        keep_alerts = bool(cfg["night_mode"].get("keep_alerts", True))
        al_mode, al_reason, al_critical, cd_sec, j_ssh, _ = compute_status_alert()
        cur_status_alert_mode = al_mode
        cur_status_alert_reason = al_reason
        cur_poweroff_cd = cd_sec

        def apply_status_led(allow_normal):
            if br_preview:
                set_sys_led("breath", False)
                return
            if al_mode == "white_blink":
                set_sys_led("blink", False)
                return
            if al_mode in ("orange_fast", "orange_slow", "orange_on"):
                if allow_normal or (keep_alerts and al_critical):
                    if al_mode == "orange_fast":
                        set_sys_led("off", fast_blink)
                    elif al_mode == "orange_slow":
                        set_sys_led("off", blink_phase)
                    else:
                        set_sys_led("off", True)
                    return
            if not allow_normal:
                set_sys_led("off", False)
            elif all_hdds_asleep and cfg["standby"]["all_sleep_status_breath"]:
                set_sys_led("breath", False)
            else:
                set_sys_led("on", False)

        if not leds_enabled and not br_preview:
            if not keep_alerts:
                lan_white.set(0)
                lan_blue.set(0)
                for slot, (w_pin, o_pin) in disk_pins.items():
                    w_pin.set(0)
                    o_pin.set(1 if (loc_active and slot == locate_slot and fast_blink) else 0)
                if al_mode == "white_blink":
                    set_sys_led("blink", False)
                else:
                    set_sys_led("off", False)
                return
            # Night mode keeping critical alerts visible
            lan_white.set(0)
            lan_blue.set(1 if ((not lan_ok or j_ssh) and blink_phase) else 0)
            for slot, (w_pin, o_pin) in disk_pins.items():
                w_pin.set(0)
                if loc_active and slot == locate_slot:
                    o_pin.set(1 if fast_blink else 0)
                elif disk_states.get(slot) == "warn":
                    o_pin.set(1 if blink_phase else 0)
                else:
                    o_pin.set(0)
            apply_status_led(False)
            return

        if j_ssh:
            lan_white.set(0)
            lan_blue.set(1 if blink_phase else 0)
        elif lan_ok:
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

        apply_status_led(True)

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
        nonlocal overheat_active, overheat_streak, raid_degraded, prev_raid_degraded
        nonlocal last_countdown_beep_date, last_hdd_t, last_cpu_t, last_cpu_avg
        nonlocal cached_voltages, cached_rapl, cached_cpu_mhz, cached_rtc
        nonlocal last_overheat_beep_ts, last_slow_poll, cached_wol, cached_fnos_sleep, cached_zram
        nonlocal cached_detailed_sensors, cached_boot, prev_hdd_rw, prev_hdd_dev_rw, prev_proc_io, last_hdd_io_ts, last_poweroff_date
        nonlocal last_energy_mono, last_energy_save_mono

        cpu_t = read_cpu_temp_c()
        if cpu_t is not None:
            cpu_samples.append(cpu_t)
        cpu_avg = (sum(cpu_samples) / len(cpu_samples)) if cpu_samples else None
        temp_map = get_drivetemp_cached(now)
        dev_to_slot = {m.get("dev"): slot for slot, m in disk_meta.items() if m.get("dev")}
        hdd_devs = {m.get("dev") for m in disk_meta.values() if m.get("is_hdd") and m.get("dev")}
        hdd_temps = [t for dev, t in temp_map.items() if dev in hdd_devs]
        hdd_t = max(hdd_temps) if hdd_temps else None

        # Extended lightweight sensors (voltages, RAPL power, detailed core/GPU/board, RTC)
        cached_voltages = ec_read_voltages()
        cached_rapl = rapl.sample()
        cached_cpu_mhz = read_cpu_freq_mhz()
        cached_detailed_sensors = read_detailed_sensors()
        cached_rtc = read_rtc_info()

        # HDD idle tracking + Wake culprit tracer (zero wake: /proc/diskstats + /proc/*/io delta)
        cur_dev_rw = read_hdd_rw_per_dev(hdd_devs)
        cur_rw = sum(v[0] for v in cur_dev_rw.values())
        cur_proc_io = snapshot_proc_io() if hdd_devs else {}
        if prev_hdd_rw is None:
            prev_hdd_rw = cur_rw
            prev_hdd_dev_rw = cur_dev_rw
            prev_proc_io = cur_proc_io
            last_hdd_io_ts = now
        else:
            if cur_rw != prev_hdd_rw:
                # Identify devs with sector increase since last quiet cycle (>= 20s idle or woke from standby)
                idle_before = now - last_hdd_io_ts
                changed_devs = []
                for dev, (ops, secs) in cur_dev_rw.items():
                    p_ops, p_secs = prev_hdd_dev_rw.get(dev, (ops, secs))
                    if secs > p_secs:
                        changed_devs.append((dev, round((secs - p_secs) * 0.5, 1)))
                if changed_devs and (idle_before >= 20.0 or any(d in sleeping_devs for d, _ in changed_devs)):
                    culprits = compute_proc_io_delta(prev_proc_io, cur_proc_io, limit=4)
                    ts_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    for dev, rw_kb in changed_devs:
                        slot_num = dev_to_slot.get(dev)
                        wake_events.append({
                            "time": ts_str,
                            "dev": dev,
                            "slot": slot_num,
                            "kind": "wake",
                            "rw_kb": rw_kb,
                            "top_procs": culprits,
                        })
                    top_txt = ", ".join(f"{c['name']}({c['write_kb']:.0f}K写/{c['read_kb']:.0f}K读)" for c in culprits[:2]) or "内核/页缓存"
                    log(f"HDD I/O 唤醒追踪: {[d for d,_ in changed_devs]} ← {top_txt}")
                prev_hdd_rw = cur_rw
                last_hdd_io_ts = now
            prev_hdd_dev_rw = cur_dev_rw
            prev_proc_io = cur_proc_io

        # Energy & HDD sleep-rate rolling 24h accumulator (zero HDD write)
        dt_e = max(0.0, min(60.0, now - last_energy_mono))
        last_energy_mono = now
        if dt_e > 0.0:
            hdd_total_cnt = sum(1 for m in disk_meta.values() if m.get("is_hdd"))
            hdd_sleep_cnt = sum(1 for m in disk_meta.values() if m.get("is_hdd") and m.get("dev") in sleeping_devs)
            hdd_awake_cnt = max(0, hdd_total_cnt - hdd_sleep_cnt)
            pe_cfg = cfg.get("power_estimate", {})
            pkg_w_cur = float(cached_rapl.get("package_w") or 0.0)
            est_w_cur = (
                pkg_w_cur
                + float(pe_cfg.get("base_overhead_w", 6.0))
                + hdd_awake_cnt * float(pe_cfg.get("hdd_awake_w", 5.0))
                + hdd_sleep_cnt * float(pe_cfg.get("hdd_sleep_w", 0.7))
            )
            bucket_id = int(time.time() // 300)
            slp_dt = dt_e if (hdd_total_cnt > 0 and all_hdds_asleep) else 0.0
            d_pwh = (pkg_w_cur * dt_e) / 3600.0
            d_ewh = (est_w_cur * dt_e) / 3600.0
            with energy_lock:
                if energy_buckets and energy_buckets[-1][0] == bucket_id:
                    b = energy_buckets[-1]
                    b[1] += dt_e
                    b[2] += slp_dt
                    b[3] += d_pwh
                    b[4] += d_ewh
                else:
                    energy_buckets.append([bucket_id, dt_e, slp_dt, d_pwh, d_ewh])
                if (now - last_energy_save_mono) >= 1800.0:
                    save_energy_buckets(energy_buckets, energy_since)
                    last_energy_save_mono = now

        if last_slow_poll == 0.0 or (now - last_slow_poll) >= SLOW_INFO_INTERVAL:
            cached_wol = read_wol_status()
            cached_fnos_sleep = read_fnos_disk_sleep_config()
            cached_zram = read_zram_status()
            cached_boot = read_efibootmgr_info()
            last_slow_poll = now

        fan_cfg = cfg["fan"]
        fan_min_pwm = fan_cfg["min_pwm"]
        fan_fallback_pwm = fan_cfg["fallback_pwm"]
        fan_hyst = fan_cfg["hysteresis_c"]
        allow_zero = bool(fan_cfg.get("allow_zero_rpm", False))
        manual_enabled = bool(fan_cfg.get("manual_enabled", False))
        manual_pwm = int(fan_cfg.get("manual_pwm", 65))
        with fan_cal_lock:
            cal_active = fan_cal_state["active"]

        if fan_cfg["enabled"] and not it87_conflict and not cal_active:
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

            if now < fan_boost_until or (manual_enabled and overheat_active):
                target = 255
            elif sensor_fail_active:
                target = fan_fallback_pwm
            elif manual_enabled:
                target = 0 if manual_pwm <= 0 else max(MIN_NONZERO_PWM, min(255, manual_pwm))
            else:
                pwm_hdd = eval_curve(last_hdd_eff, fan_cfg["hdd_curve"])
                pwm_cpu = eval_curve(last_cpu_eff, fan_cfg["cpu_curve"])
                target = max(fan_min_pwm, pwm_hdd, pwm_cpu)
                if not allow_zero and target < MIN_NONZERO_PWM:
                    target = max(MIN_NONZERO_PWM, fan_min_pwm)

            if fan_stall_boost:
                target = max(target, fan_fallback_pwm, 150)
            target = max(0, min(255, target))

            if target != cur_pwm:
                try:
                    # General kickstart boost when spinning up from stopped (or unknown) to low PWM (< 65)
                    needs_kick = (
                        0 < target < KICKSTART_THRESHOLD_PWM
                        and (cur_pwm in (None, 0) or not last_rpms or any(r == 0 for r in last_rpms))
                    )
                    if needs_kick:
                        ec_set_pwm(KICKSTART_PWM)
                        time.sleep(KICKSTART_SEC)
                    ec_set_pwm(target)
                    kick_note = f" [助推 {KICKSTART_PWM}/{KICKSTART_SEC}s]" if needs_kick else ""
                    log(f"风扇 PWM {cur_pwm} → {target}{kick_note} (HDD={None if hdd_t is None else round(hdd_t,1)}°C, CPU={None if cpu_avg is None else round(cpu_avg,1)}°C)")
                    cur_pwm = target
                except OSError as e:
                    log(f"风扇 PWM 写入失败: {e}")

            last_rpms = ec_read_rpms()
            min_active_check = MIN_NONZERO_PWM if (manual_enabled or allow_zero) else max(MIN_NONZERO_PWM, fan_min_pwm)
            if (cur_pwm or 0) >= min_active_check and last_rpms and all(r == 0 for r in last_rpms):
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

        # Cache last temperature snapshot for instant publish_status() on interactive actions
        last_hdd_t = hdd_t
        last_cpu_t = cpu_t
        last_cpu_avg = cpu_avg

        # Overheat hysteresis (2 consecutive samples to trigger, -3°C to clear)
        bz = cfg["buzzer"]
        cpu_hot = (cpu_avg is not None and cpu_avg >= bz["cpu_alarm_c"])
        hdd_hot = (hdd_t is not None and hdd_t >= bz["hdd_alarm_c"])
        if cpu_hot or hdd_hot:
            overheat_streak += 1
            if overheat_streak >= 2 and not overheat_active:
                overheat_active = True
                log(f"高温告警触发: CPU均温={None if cpu_avg is None else round(cpu_avg,1)}°C HDD={hdd_t}°C")
        else:
            overheat_streak = 0
            if overheat_active:
                cpu_cool = (cpu_avg is None or cpu_avg <= bz["cpu_alarm_c"] - 3.0)
                hdd_cool = (hdd_t is None or hdd_t <= bz["hdd_alarm_c"] - 3.0)
                if cpu_cool and hdd_cool:
                    overheat_active = False
                    log("高温告警已解除")

        # Critical thermal/hardware sound-light alert (120s cooldown)
        if (overheat_active or fan_stall_boost or sensor_fail_active):
            if bz.get("overheat_enabled", False) and can_beep(critical=True) and (now - last_overheat_beep_ts) >= 120.0:
                last_overheat_beep_ts = now
                beep_async("alarm")
                log(f"声光报警: overheat={overheat_active} stall={fan_stall_boost} sensor_fail={sensor_fail_active}")

        # RAID degraded edge-triggered alert
        cur_raid_degraded = bool(get_degraded_md_devs())
        raid_degraded = cur_raid_degraded
        if cur_raid_degraded and not prev_raid_degraded:
            log("告警: 检测到 RAID 阵列降级")
            if bz.get("raid_beep", True) and can_beep(critical=False):
                beep_async("raid")
        prev_raid_degraded = cur_raid_degraded

        # Scheduled power-off countdown beep (last 10s, once per day) & shutdown arming
        ps = cfg["power_schedule"]
        if ps.get("enabled", False) and (now - _started_mono) >= 90.0:
            now_dt = datetime.datetime.now()
            today_str = now_dt.strftime("%Y-%m-%d")
            cd_sec = compute_poweroff_countdown_sec(now_dt, ps, now - _started_mono)
            if (
                cd_sec is not None
                and 0 < cd_sec <= 10
                and last_countdown_beep_date != today_str
                and bz.get("poweroff_beep", False)
                and can_beep(critical=False)
            ):
                last_countdown_beep_date = today_str
                beep_async("countdown")
                log(f"定时关机倒计时提示音（剩余 {cd_sec}s）")
            _, off_min = parse_hhmm(ps["poweroff_time"], "01:00")
            cur_min = now_dt.hour * 60 + now_dt.minute
            if (
                last_poweroff_date != today_str
                and now_dt.isoweekday() in set(ps.get("weekdays", [1, 2, 3, 4, 5, 6, 7]))
                and 0 <= (cur_min - off_min) < 2
            ):
                last_poweroff_date = today_str
                ep, label = compute_next_wake_epoch(now_dt, ps["wake_time"], ps["weekdays"])
                if ep and set_rtc_wakealarm(ep):
                    cached_rtc = read_rtc_info()
                    log(f"定时关机触发: 已挂载下次唤醒 {label}，即将安全关机")
                    publish_status(hdd_t=hdd_t, cpu_t=cpu_t, cpu_avg=cpu_avg)
                    trigger_safe_poweroff()
                    return
                else:
                    log("定时关机中止: 写入或校验 wakealarm 失败，避免无法自动开机")

        history.append({
            "t": datetime.datetime.now().strftime("%H:%M:%S"),
            "cpu": None if cpu_t is None else round(cpu_t, 1),
            "hdd": None if hdd_t is None else round(hdd_t, 1),
            "pwm": cur_pwm,
            "rpm": max(last_rpms) if last_rpms else None,
        })
        publish_status(hdd_t=hdd_t, cpu_t=cpu_t, cpu_avg=cpu_avg)

    def handle_power_double_click(now):
        nonlocal leds_enabled, fan_boost_until, last_fan_poll
        action = cfg["buttons"].get("power_double_action", "clear_alerts")
        if action == "clear_alerts":
            clear_all_latched()
            beep_async("ok")
            log("电源键双击: 已确认并清除所有锁存告警")
        elif action == "toggle_fan_mode":
            if time.monotonic() < fan_boost_until:
                fan_boost_until = 0.0
                last_fan_poll = 0.0
                beep_async("ok")
                log("电源键双击: 已恢复自动风扇温控")
            else:
                fan_boost_until = time.monotonic() + 300.0
                last_fan_poll = 0.0
                beep_async("double")
                log("电源键双击: 已切换临时强冷模式（PWM 255 / 5 分钟）")
        elif action == "toggle_leds":
            leds_enabled = not leds_enabled
            log(f"电源键双击: 切换指示灯 -> {'开' if leds_enabled else '关'}")
            apply_leds(now)
        publish_status(hdd_t=last_hdd_t, cpu_t=last_cpu_t, cpu_avg=last_cpu_avg)

    def drain_power_events(now):
        nonlocal pwr_press_ts, pwr_long_fired, pwr_pending_single_at, pwr_last_click_release_ts, pwr_last_toggle_ts, leds_enabled
        if pwr_fd is None:
            return
        bt = cfg["buttons"]
        dbl_action = bt.get("power_double_action", "clear_alerts")
        dbl_win = float(bt.get("power_double_window_sec", 0.55))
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
                        if 0.04 <= held < bt["power_short_max_sec"]:
                            if dbl_action == "none":
                                if (now - pwr_last_toggle_ts) >= bt["power_debounce_sec"]:
                                    leds_enabled = not leds_enabled
                                    pwr_last_toggle_ts = now
                                    log(f"电源键短按: 切换指示灯 -> {'开' if leds_enabled else '关'}")
                                    apply_leds(now)
                            else:
                                # Double-click window check with minimum gap to filter ACPI contact bounce
                                gap = pwr_press_ts - pwr_last_click_release_ts
                                if pwr_pending_single_at is not None and now <= pwr_pending_single_at and gap >= 0.08:
                                    pwr_pending_single_at = None
                                    pwr_last_toggle_ts = now
                                    handle_power_double_click(now)
                                elif (now - pwr_last_toggle_ts) >= bt["power_debounce_sec"]:
                                    pwr_last_click_release_ts = now
                                    pwr_pending_single_at = now + dbl_win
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

            if alert_pending_publish:
                with alert_lock:
                    alert_pending_publish = False
                apply_leds(now)
                publish_status(hdd_t=last_hdd_t, cpu_t=last_cpu_t, cpu_avg=last_cpu_avg)

            if pwr_pending_single_at is not None and now >= pwr_pending_single_at:
                pwr_pending_single_at = None
                pwr_last_toggle_ts = now
                leds_enabled = not leds_enabled
                log(f"电源键短按: 切换指示灯 -> {'开' if leds_enabled else '关'}")
                apply_leds(now)
                publish_status(hdd_t=last_hdd_t, cpu_t=last_cpu_t, cpu_avg=last_cpu_avg)

            if cfg["standby"]["enabled"] and (now - last_sb_poll >= cfg["standby"]["poll_interval_sec"]):
                new_sleeping = poll_sleeping_hdds()
                if new_sleeping != sleeping_devs:
                    woke_devs = sorted(sleeping_devs - new_sleeping)
                    log(f"机械盘休眠状态变化: {sorted(sleeping_devs)} → {sorted(new_sleeping)}")
                    if woke_devs:
                        last_temp_poll = 0.0
                        cur_io = snapshot_proc_io()
                        culprits = compute_proc_io_delta(prev_proc_io, cur_io, limit=4)
                        dev_to_slot = {m.get("dev"): s for s, m in disk_meta.items() if m.get("dev")}
                        ts_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        for wdev in woke_devs:
                            wake_events.append({
                                "time": ts_str,
                                "dev": wdev,
                                "slot": dev_to_slot.get(wdev),
                                "kind": "wake",
                                "rw_kb": 0.0,
                                "top_procs": culprits,
                            })
                        top_txt = ", ".join(f"{c['name']}({c['write_kb']:.0f}K写/{c['read_kb']:.0f}K读)" for c in culprits[:2]) or "硬件/系统唤醒"
                        log(f"唤醒元凶追踪: {woke_devs} 离开 standby ← {top_txt}")
                        prev_proc_io = cur_io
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
                        if cfg["buzzer"].get("reset_beep", True):
                            beep_async("ok" if ok else "fail")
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
        fan_cal_cancel.set()
        with energy_lock:
            save_energy_buckets(energy_buckets, energy_since)
        journal_watcher.stop()
        fnos_watcher.stop()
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
