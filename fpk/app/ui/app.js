(() => {
  "use strict";

  const MIN_NONZERO_PWM = 20;

  const FAN_PRESETS = {
    zero: {
      allow_zero_rpm: true,
      min_pwm: 0,
      fallback_pwm: 100,
      hysteresis_c: 3.0,
      hdd_curve: [[34, 0], [38, 40], [44, 85], [50, 140], [55, 200], [58, 255]],
      cpu_curve: [[48, 0], [54, 40], [60, 95], [68, 145], [76, 200], [82, 255]],
    },
    quiet: {
      allow_zero_rpm: false,
      min_pwm: 40,
      fallback_pwm: 100,
      hysteresis_c: 2.5,
      hdd_curve: [[34, 40], [42, 65], [46, 100], [50, 150], [55, 205], [58, 255]],
      cpu_curve: [[48, 40], [56, 70], [64, 115], [72, 160], [78, 210], [84, 255]],
    },
    balanced: {
      allow_zero_rpm: false,
      min_pwm: 55,
      fallback_pwm: 100,
      hysteresis_c: 2.0,
      hdd_curve: [[32, 55], [42, 85], [46, 115], [50, 155], [55, 205], [58, 255]],
      cpu_curve: [[45, 55], [54, 90], [60, 125], [68, 165], [75, 210], [82, 255]],
    },
    cool: {
      allow_zero_rpm: false,
      min_pwm: 85,
      fallback_pwm: 130,
      hysteresis_c: 1.5,
      hdd_curve: [[30, 85], [38, 120], [42, 150], [46, 190], [50, 230], [54, 255]],
      cpu_curve: [[40, 85], [50, 120], [58, 160], [66, 200], [72, 235], [78, 255]],
    },
  };

  const SLOT_HINT = {
    1: "外置 SATA1",
    2: "外置 SATA2",
    3: "外置 SATA3",
    4: "外置 SATA4",
    5: "内置板载 SATA",
  };

  const THEME_CYCLE = ["auto", "light", "dark"];
  const THEME_LABEL = { auto: "自动", light: "浅色", dark: "深色" };

  const state = {
    latest: null,
    draftConfig: null,
    dirty: false,
    pollTimer: null,
    hbPreviewTimer: null,
    chassisHbTimer: null,
    sleepingLedSlots: [],
    activeTab: "overview",
    selectedSlot: null,
    ledTestDuration: 5,
    zramFormDirty: false,
    zramFormInit: false,
  };

  const $ = (id) => document.getElementById(id);
  const deepClone = (obj) => JSON.parse(JSON.stringify(obj));

  function toast(msg, kind = "") {
    const wrap = $("toast-wrap");
    const el = document.createElement("div");
    el.className = "toast" + (kind ? ` ${kind}` : "");
    el.textContent = msg;
    wrap.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s";
      setTimeout(() => el.remove(), 220);
    }, 2800);
  }

  function applyTheme(mode) {
    const valid = THEME_CYCLE.includes(mode) ? mode : "auto";
    document.documentElement.setAttribute("data-theme", valid);
    try { localStorage.setItem("x1hw-theme", valid); } catch (_) {}
    const btn = $("btn-theme");
    if (btn) btn.textContent = THEME_LABEL[valid];
  }

  function apiBase() {
    const p = window.location.pathname || "/";
    return p.endsWith("/") ? "./api/" : `${p}/api/`;
  }

  async function apiGet(path) {
    const res = await fetch(`${apiBase()}${path}`, { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  async function apiPost(path, body) {
    const res = await fetch(`${apiBase()}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function clampNum(v, lo, hi, fallback) {
    const n = parseFloat(v);
    if (Number.isNaN(n)) return fallback;
    return Math.max(lo, Math.min(hi, n));
  }

  function isNightTimeNow(offStart, offEnd) {
    const parse = (s) => {
      const m = String(s || "00:00").split(":");
      return (parseInt(m[0], 10) || 0) * 60 + (parseInt(m[1], 10) || 0);
    };
    const now = new Date();
    const cur = now.getHours() * 60 + now.getMinutes();
    const a = parse(offStart);
    const b = parse(offEnd);
    if (a === b) return false;
    return a < b ? (cur >= a && cur < b) : (cur >= a || cur < b);
  }

  function setDirty(flag) {
    state.dirty = Boolean(flag);
    $("btn-save-top").disabled = !state.dirty;
    $("save-bar").classList.toggle("hidden", !state.dirty);
  }

  function switchTab(name) {
    state.activeTab = name;
    document.querySelectorAll(".tab").forEach((btn) => btn.classList.toggle("active", btn.dataset.tab === name));
    document.querySelectorAll(".tab-panel").forEach((sec) => sec.classList.toggle("active", sec.id === `tab-${name}`));
    if (name === "fan") renderCurveChart();
    if (name === "overview") renderTrendChart();
  }

  function copyText(text, okMsg = "已复制到剪贴板") {
    if (!text) return;
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(() => toast(okMsg, "ok"), () => fallbackCopy(text, okMsg));
    } else {
      fallbackCopy(text, okMsg);
    }
  }

  function fallbackCopy(text, okMsg) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    try {
      document.execCommand("copy");
      toast(okMsg, "ok");
    } catch (_) {
      toast("复制失败，请手动选中复制", "err");
    }
    ta.remove();
  }

  function evalCurve(temp, pts) {
    if (temp == null || !Array.isArray(pts) || pts.length === 0) return 0;
    const sorted = [...pts].sort((a, b) => a[0] - b[0]);
    if (temp <= sorted[0][0]) return sorted[0][1];
    if (temp >= sorted[sorted.length - 1][0]) return sorted[sorted.length - 1][1];
    for (let i = 0; i < sorted.length - 1; i++) {
      const [t0, p0] = sorted[i];
      const [t1, p1] = sorted[i + 1];
      if (t0 <= temp && temp <= t1) {
        if (t1 === t0) return p1;
        return Math.round(p0 + (p1 - p0) * (temp - t0) / (t1 - t0));
      }
    }
    return sorted[sorted.length - 1][1];
  }

  function formatUptime(sec) {
    if (sec == null || Number.isNaN(sec)) return "—";
    const s = Math.max(0, Math.floor(sec));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d > 0) return `${d}天 ${h}小时 ${m}分`;
    if (h > 0) return `${h}小时 ${m}分`;
    if (m > 0) return `${m}分 ${s % 60}秒`;
    return `${s}秒`;
  }

  function updateHeartbeatPreview() {
    const period = Math.max(0.5, Math.min(10, parseFloat($("sb-period").value) || 2.5));
    const onSec = Math.max(0.1, Math.min(period - 0.1, parseFloat($("sb-on").value) || 2.0));
    const offSec = Math.max(0.1, period - onSec);
    const pct = Math.round((onSec / period) * 100);

    $("sb-period-val").textContent = `${period.toFixed(1)}s`;
    $("sb-on-val").textContent = `${onSec.toFixed(1)}s`;
    $("sb-on-range").max = (period - 0.1).toFixed(1);
    $("sb-on").max = (period - 0.1).toFixed(1);
    $("hb-bar-on").style.width = `${pct}%`;
    $("hb-preview-text").textContent = `亮 ${onSec.toFixed(1)}s / 灭 ${offSec.toFixed(1)}s（周期 ${period.toFixed(1)}s，占空比 ${pct}%）`;

    if (state.hbPreviewTimer) clearInterval(state.hbPreviewTimer);
    const led = $("hb-preview-led");
    const tick = () => {
      const phase = ((Date.now() / 1000) % period);
      led.className = phase < onSec ? "led-bulb white small" : "led-bulb small";
    };
    tick();
    state.hbPreviewTimer = setInterval(tick, 80);
  }

  function updateFanMinLabels() {
    const allowZero = !!state.draftConfig?.fan?.allow_zero_rpm;
    $("fan-min-label").textContent = allowZero ? `最低 PWM (0 或 ${MIN_NONZERO_PWM}–255)` : `最低 PWM (${MIN_NONZERO_PWM}–255)`;
    $("hdd-pwm-th").textContent = allowZero ? `PWM (0/${MIN_NONZERO_PWM}–255)` : `PWM (${MIN_NONZERO_PWM}–255)`;
    $("cpu-pwm-th").textContent = allowZero ? `PWM (0/${MIN_NONZERO_PWM}–255)` : `PWM (${MIN_NONZERO_PWM}–255)`;
  }

  function syncDraftToForm() {
    const cfg = state.draftConfig;
    if (!cfg) return;

    $("nm-enabled").checked = !!cfg.night_mode.enabled;
    $("nm-start").value = cfg.night_mode.off_start || "23:00";
    $("nm-end").value = cfg.night_mode.off_end || "07:00";
    $("nm-keep-alerts").checked = cfg.night_mode.keep_alerts !== false;

    $("sb-enabled").checked = !!cfg.standby.enabled;
    $("sb-all-breath").checked = cfg.standby.all_sleep_status_breath !== false;
    $("sb-poll").value = cfg.standby.poll_interval_sec;
    $("sb-period").value = cfg.standby.disk_heartbeat_period_sec;
    $("sb-period-range").value = cfg.standby.disk_heartbeat_period_sec;
    $("sb-on").value = cfg.standby.disk_heartbeat_on_sec;
    $("sb-on-range").value = cfg.standby.disk_heartbeat_on_sec;
    updateHeartbeatPreview();

    $("fan-enabled").checked = !!cfg.fan.enabled;
    $("fan-allow-zero").checked = !!cfg.fan.allow_zero_rpm;
    updateFanMinLabels();
    $("fan-min-pwm").value = cfg.fan.min_pwm;
    $("fan-fallback-pwm").value = cfg.fan.fallback_pwm;
    $("fan-hyst").value = cfg.fan.hysteresis_c;
    $("fan-samples").value = cfg.fan.cpu_avg_samples;
    $("fan-poll").value = cfg.fan.poll_interval_sec;
    const manEn = !!cfg.fan.manual_enabled;
    const manPwm = cfg.fan.manual_pwm != null ? cfg.fan.manual_pwm : 65;
    document.querySelectorAll("#fan-mode-seg .seg-btn").forEach((b) => b.classList.toggle("active", b.dataset.fanMode === (manEn ? "manual" : "auto")));
    $("fan-manual-range").value = manPwm;
    $("fan-manual-pwm").value = manPwm;
    $("fan-manual-val").textContent = manEn ? `手动 PWM ${manPwm} (${Math.round((manPwm / 255) * 100)}%)` : "当前为自动双曲线模式";
    document.querySelector(".fan-manual-box")?.classList.toggle("disabled-slider", !manEn);

    const pe = cfg.power_estimate || { base_overhead_w: 6.0, hdd_awake_w: 5.0, hdd_sleep_w: 0.7, price_per_kwh: 0.55 };
    $("pe-base-w").value = pe.base_overhead_w ?? 6.0;
    $("pe-awake-w").value = pe.hdd_awake_w ?? 5.0;
    $("pe-sleep-w").value = pe.hdd_sleep_w ?? 0.7;
    $("pe-price").value = pe.price_per_kwh ?? 0.55;

    const ps = cfg.power_schedule || { enabled: false, poweroff_time: "01:00", wake_time: "07:30", weekdays: [1, 2, 3, 4, 5, 6, 7] };
    $("ps-enabled").checked = !!ps.enabled;
    $("ps-off-time").value = ps.poweroff_time || "01:00";
    $("ps-wake-time").value = ps.wake_time || "07:30";
    const wdSet = new Set(ps.weekdays || [1, 2, 3, 4, 5, 6, 7]);
    document.querySelectorAll("#ps-weekdays .wd-btn").forEach((b) => {
      b.classList.toggle("active", wdSet.has(parseInt(b.dataset.wd, 10)));
    });
    $("ps-state-pill").className = ps.enabled ? "status-pill pill-ok" : "status-pill pill-muted";
    $("ps-state-pill").textContent = ps.enabled ? `已启用 (${ps.poweroff_time}关 → ${ps.wake_time}开)` : "未启用";

    const al = cfg.alerts || { enabled: true, hold_mode: "latch", security_lan_led: false, poweroff_countdown: false, vbat_daytime_led: true };
    $("al-enabled").checked = al.enabled !== false;
    $("al-hold-mode").value = al.hold_mode || "latch";
    $("al-sec-lan").checked = !!al.security_lan_led;
    $("al-countdown").checked = !!al.poweroff_countdown;
    $("al-vbat").checked = al.vbat_daytime_led !== false;

    const bz = cfg.buzzer || { overheat_enabled: false, cpu_alarm_c: 88, hdd_alarm_c: 55, startup_beep: false };
    $("bz-overheat").checked = !!bz.overheat_enabled;
    $("bz-cpu-c").value = bz.cpu_alarm_c ?? 88;
    $("bz-hdd-c").value = bz.hdd_alarm_c ?? 55;
    $("bz-quiet-night").checked = bz.quiet_at_night !== false;
    $("bz-crit-night").checked = !!bz.allow_critical_at_night;
    $("bz-raid").checked = bz.raid_beep !== false;
    $("bz-reset").checked = bz.reset_beep !== false;
    $("bz-locate").checked = !!bz.locate_beep;
    $("bz-poweroff").checked = !!bz.poweroff_beep;
    $("bz-startup").checked = !!bz.startup_beep;

    const jw = cfg.journal_watch || { enabled: true, storage_io: true, oom_mce: true, service_fail: true, ssh_bruteforce: true, ssh_threshold: 5, beep_on_alert: true, ssh_beep: false };
    $("jw-enabled").checked = jw.enabled !== false;
    $("jw-storage").checked = jw.storage_io !== false;
    $("jw-oom").checked = jw.oom_mce !== false;
    $("jw-svc").checked = jw.service_fail !== false;
    $("jw-ssh").checked = jw.ssh_bruteforce !== false;
    $("jw-beep").checked = jw.beep_on_alert !== false;
    $("jw-ssh-beep").checked = !!jw.ssh_beep;
    $("jw-ssh-thr").value = jw.ssh_threshold ?? 5;

    const fn = cfg.fnos_events || { enabled: true, poll_interval_sec: 20, storage: true, app_crash: true, login_fail: true, login_threshold: 5, cpu_alarm: false, beep_on_alert: true };
    $("fn-enabled").checked = fn.enabled !== false;
    $("fn-storage").checked = fn.storage !== false;
    $("fn-app").checked = fn.app_crash !== false;
    $("fn-login").checked = fn.login_fail !== false;
    $("fn-cpu").checked = !!fn.cpu_alarm;
    $("fn-beep").checked = fn.beep_on_alert !== false;
    $("fn-login-thr").value = fn.login_threshold ?? 5;
    $("fn-poll").value = fn.poll_interval_sec ?? 20;

    $("btn-pwr-short").value = cfg.buttons.power_short_max_sec;
    $("btn-pwr-debounce").value = cfg.buttons.power_debounce_sec;
    $("btn-pwr-long").value = cfg.buttons.power_long_sec;
    $("btn-pwr-dbl-act").value = cfg.buttons.power_double_action || "clear_alerts";
    $("btn-pwr-dbl-win").value = cfg.buttons.power_double_window_sec ?? 0.55;
    $("btn-rst-long").value = cfg.buttons.reset_long_sec;

    renderCurveTable("hdd");
    renderCurveTable("cpu");
    renderCurveChart();
    updateNightBadge();
  }

  function readFormIntoDraft() {
    if (!state.draftConfig) return;
    const cfg = state.draftConfig;

    cfg.night_mode.enabled = $("nm-enabled").checked;
    cfg.night_mode.off_start = $("nm-start").value || "23:00";
    cfg.night_mode.off_end = $("nm-end").value || "07:00";
    cfg.night_mode.keep_alerts = $("nm-keep-alerts").checked;

    cfg.standby.enabled = $("sb-enabled").checked;
    cfg.standby.all_sleep_status_breath = $("sb-all-breath").checked;
    cfg.standby.poll_interval_sec = clampNum($("sb-poll").value, 5, 120, 10);
    const period = clampNum($("sb-period").value, 0.5, 10, 2.5);
    const onSec = clampNum($("sb-on").value, 0.1, period - 0.1, Math.min(2.0, period - 0.1));
    cfg.standby.disk_heartbeat_period_sec = Math.round(period * 100) / 100;
    cfg.standby.disk_heartbeat_on_sec = Math.round(onSec * 100) / 100;

    cfg.fan.enabled = $("fan-enabled").checked;
    cfg.fan.allow_zero_rpm = $("fan-allow-zero").checked;
    const manBtn = document.querySelector("#fan-mode-seg .seg-btn.active");
    cfg.fan.manual_enabled = (manBtn ? manBtn.dataset.fanMode === "manual" : false);
    const rawMan = Math.round(clampNum($("fan-manual-pwm").value, 0, 255, 65));
    cfg.fan.manual_pwm = rawMan <= 0 ? 0 : Math.max(MIN_NONZERO_PWM, Math.min(255, rawMan));
    $("fan-manual-val").textContent = cfg.fan.manual_enabled
      ? `手动 PWM ${cfg.fan.manual_pwm} (${Math.round((cfg.fan.manual_pwm / 255) * 100)}%)`
      : "当前为自动双曲线模式";
    document.querySelector(".fan-manual-box")?.classList.toggle("disabled-slider", !cfg.fan.manual_enabled);
    updateFanMinLabels();
    const rawMin = Math.round(clampNum($("fan-min-pwm").value, 0, 255, 65));
    cfg.fan.min_pwm = (cfg.fan.allow_zero_rpm && rawMin < MIN_NONZERO_PWM) ? 0 : Math.max(MIN_NONZERO_PWM, Math.min(255, rawMin));
    cfg.fan.fallback_pwm = Math.round(clampNum($("fan-fallback-pwm").value, 80, 255, 100));
    cfg.fan.hysteresis_c = clampNum($("fan-hyst").value, 0, 10, 2.0);
    cfg.fan.cpu_avg_samples = Math.round(clampNum($("fan-samples").value, 1, 10, 3));
    cfg.fan.poll_interval_sec = clampNum($("fan-poll").value, 3, 60, 10);

    cfg.power_estimate = cfg.power_estimate || {};
    cfg.power_estimate.base_overhead_w = Math.round(clampNum($("pe-base-w").value, 0, 50, 6.0) * 10) / 10;
    cfg.power_estimate.hdd_awake_w = Math.round(clampNum($("pe-awake-w").value, 0, 20, 5.0) * 10) / 10;
    cfg.power_estimate.hdd_sleep_w = Math.round(clampNum($("pe-sleep-w").value, 0, 5, 0.7) * 10) / 10;
    cfg.power_estimate.price_per_kwh = Math.round(clampNum($("pe-price").value, 0, 5, 0.55) * 100) / 100;

    cfg.power_schedule = cfg.power_schedule || {};
    cfg.power_schedule.enabled = $("ps-enabled").checked;
    cfg.power_schedule.poweroff_time = $("ps-off-time").value || "01:00";
    cfg.power_schedule.wake_time = $("ps-wake-time").value || "07:30";
    const wds = [];
    document.querySelectorAll("#ps-weekdays .wd-btn.active").forEach((b) => wds.push(parseInt(b.dataset.wd, 10)));
    cfg.power_schedule.weekdays = wds.length ? wds.sort((a, b) => a - b) : [1, 2, 3, 4, 5, 6, 7];
    $("ps-state-pill").className = cfg.power_schedule.enabled ? "status-pill pill-ok" : "status-pill pill-muted";
    $("ps-state-pill").textContent = cfg.power_schedule.enabled
      ? `已启用 (${cfg.power_schedule.poweroff_time}关 → ${cfg.power_schedule.wake_time}开)` : "未启用";

    cfg.alerts = cfg.alerts || {};
    cfg.alerts.enabled = $("al-enabled").checked;
    cfg.alerts.hold_mode = $("al-hold-mode").value || "latch";
    cfg.alerts.security_lan_led = $("al-sec-lan").checked;
    cfg.alerts.poweroff_countdown = $("al-countdown").checked;
    cfg.alerts.vbat_daytime_led = $("al-vbat").checked;

    cfg.buzzer = cfg.buzzer || {};
    cfg.buzzer.overheat_enabled = $("bz-overheat").checked;
    cfg.buzzer.cpu_alarm_c = Math.round(clampNum($("bz-cpu-c").value, 60, 98, 88));
    cfg.buzzer.hdd_alarm_c = Math.round(clampNum($("bz-hdd-c").value, 40, 70, 55));
    cfg.buzzer.quiet_at_night = $("bz-quiet-night").checked;
    cfg.buzzer.allow_critical_at_night = $("bz-crit-night").checked;
    cfg.buzzer.raid_beep = $("bz-raid").checked;
    cfg.buzzer.reset_beep = $("bz-reset").checked;
    cfg.buzzer.locate_beep = $("bz-locate").checked;
    cfg.buzzer.poweroff_beep = $("bz-poweroff").checked;
    cfg.buzzer.startup_beep = $("bz-startup").checked;

    cfg.journal_watch = cfg.journal_watch || {};
    cfg.journal_watch.enabled = $("jw-enabled").checked;
    cfg.journal_watch.storage_io = $("jw-storage").checked;
    cfg.journal_watch.oom_mce = $("jw-oom").checked;
    cfg.journal_watch.service_fail = $("jw-svc").checked;
    cfg.journal_watch.ssh_bruteforce = $("jw-ssh").checked;
    cfg.journal_watch.beep_on_alert = $("jw-beep").checked;
    cfg.journal_watch.ssh_beep = $("jw-ssh-beep").checked;
    cfg.journal_watch.ssh_threshold = Math.round(clampNum($("jw-ssh-thr").value, 2, 30, 5));

    cfg.fnos_events = cfg.fnos_events || {};
    cfg.fnos_events.enabled = $("fn-enabled").checked;
    cfg.fnos_events.storage = $("fn-storage").checked;
    cfg.fnos_events.app_crash = $("fn-app").checked;
    cfg.fnos_events.login_fail = $("fn-login").checked;
    cfg.fnos_events.cpu_alarm = $("fn-cpu").checked;
    cfg.fnos_events.beep_on_alert = $("fn-beep").checked;
    cfg.fnos_events.login_threshold = Math.round(clampNum($("fn-login-thr").value, 2, 30, 5));
    cfg.fnos_events.poll_interval_sec = Math.round(clampNum($("fn-poll").value, 10, 120, 20));

    cfg.buttons.power_short_max_sec = clampNum($("btn-pwr-short").value, 0.3, 2.0, 1.5);
    cfg.buttons.power_debounce_sec = clampNum($("btn-pwr-debounce").value, 0.5, 5.0, 1.8);
    cfg.buttons.power_long_sec = clampNum($("btn-pwr-long").value, 1.8, 3.5, 2.5);
    cfg.buttons.power_double_action = $("btn-pwr-dbl-act").value || "clear_alerts";
    cfg.buttons.power_double_window_sec = Math.round(clampNum($("btn-pwr-dbl-win").value, 0.3, 1.0, 0.55) * 100) / 100;
    cfg.buttons.reset_long_sec = clampNum($("btn-rst-long").value, 2.0, 15.0, 5.0);

    updateNightBadge();
    renderCurveChart();
  }

  function updateNightBadge() {
    const pill = $("night-state-pill");
    const cfg = state.draftConfig;
    if (!cfg || !cfg.night_mode.enabled) {
      pill.className = "status-pill pill-muted";
      pill.textContent = "定时已禁用";
      return;
    }
    const active = isNightTimeNow(cfg.night_mode.off_start, cfg.night_mode.off_end);
    pill.className = active ? "status-pill pill-info" : "status-pill pill-ok";
    pill.textContent = active ? "当前：夜间熄灯时段" : "当前：日间亮灯时段";
  }

  function renderCurveTable(kind) {
    const tbody = $(`${kind}-curve-tbody`);
    const pts = state.draftConfig.fan[`${kind}_curve`];
    const minP = state.draftConfig.fan.allow_zero_rpm ? 0 : MIN_NONZERO_PWM;
    tbody.innerHTML = "";
    pts.forEach((pt, idx) => {
      const tr = document.createElement("tr");
      const pct = Math.round((pt[1] / 255) * 100);
      tr.innerHTML = `
        <td><input type="number" class="input" min="0" max="100" step="1" value="${pt[0]}" data-kind="${kind}" data-idx="${idx}" data-col="0"></td>
        <td><input type="number" class="input" min="${minP}" max="255" step="1" value="${pt[1]}" data-kind="${kind}" data-idx="${idx}" data-col="1"></td>
        <td class="mono">${pct}%</td>
        <td class="text-right"><button class="btn btn-xs btn-danger-outline" data-del-kind="${kind}" data-del-idx="${idx}" ${pts.length <= 2 ? "disabled" : ""}>删除</button></td>
      `;
      tbody.appendChild(tr);
    });
  }

  function renderVoltageGauges(voltages) {
    const wrap = $("voltage-gauges");
    const items = [
      { key: "avcc3_v", label: "AVCC3 (3.3V 主供电)", min: 2.9, max: 3.7, okLo: 3.13, okHi: 3.47, warnBelow: null },
      { key: "vsb3_v", label: "3VSB (3.3V 待机)", min: 2.9, max: 3.7, okLo: 3.13, okHi: 3.47, warnBelow: null },
      { key: "vbat_v", label: "CMOS 纽扣电池 (VBAT)", min: 2.2, max: 3.5, okLo: 2.75, okHi: 3.4, warnBelow: 2.70 },
    ];
    const rows = items.filter((it) => voltages[it.key] != null).map((it) => {
      const val = voltages[it.key];
      const pct = Math.max(0, Math.min(100, ((val - it.min) / (it.max - it.min)) * 100));
      const okLeft = ((it.okLo - it.min) / (it.max - it.min)) * 100;
      const okWidth = ((it.okHi - it.okLo) / (it.max - it.min)) * 100;
      const isLow = it.warnBelow != null && val < it.warnBelow;
      const warnHtml = it.warnBelow != null
        ? `<div class="gauge-zone-warn" style="width:${(((it.warnBelow - it.min) / (it.max - it.min)) * 100).toFixed(1)}%"></div>`
        : "";
      return `
        <div class="gauge-item">
          <div class="gauge-top">
            <span class="gauge-name">${it.label}</span>
            <span class="gauge-val ${isLow ? "danger" : ""}">${val.toFixed(2)} V${isLow ? " · 偏低" : ""}</span>
          </div>
          <div class="gauge-track">
            ${warnHtml}
            <div class="gauge-zone-ok" style="left:${okLeft.toFixed(1)}%;width:${okWidth.toFixed(1)}%"></div>
            <div class="gauge-needle ${isLow ? "danger" : ""}" style="left:${pct.toFixed(1)}%"></div>
          </div>
          <div class="gauge-scale">
            <span>${it.min.toFixed(1)}V</span>
            <span>${it.warnBelow ? `告警 ${it.warnBelow.toFixed(2)}V` : `正常 ${it.okLo.toFixed(2)}–${it.okHi.toFixed(2)}V`}</span>
            <span>${it.max.toFixed(1)}V</span>
          </div>
        </div>
      `;
    });
    wrap.innerHTML = rows.length ? rows.join("") : '<div class="muted">等待电压采样...</div>';
  }

  function renderRaplBars(rapl) {
    const wrap = $("rapl-bars");
    const ceiling = Math.max(6.0, (rapl.package_w || 0) * 1.25);
    const items = [
      { key: "package_w", label: "PKG 封装", cls: "pkg" },
      { key: "core_w", label: "Core 核心", cls: "core" },
      { key: "uncore_w", label: "iGPU 核显", cls: "uncore" },
      { key: "dram_w", label: "DRAM 内存", cls: "dram" },
    ];
    const rows = items.filter((it) => rapl[it.key] != null).map((it) => {
      const val = rapl[it.key];
      const pct = Math.max(2, Math.min(100, (val / ceiling) * 100));
      return `
        <div class="pbar-row">
          <span class="pbar-label">${it.label}</span>
          <div class="pbar-track"><div class="pbar-fill ${it.cls}" style="width:${pct.toFixed(1)}%"></div></div>
          <span class="pbar-val">${val.toFixed(2)} W</span>
        </div>
      `;
    });
    wrap.innerHTML = rows.length ? rows.join("") : '<div class="muted">等待功耗采样...</div>';
  }

  function setFanRotorSpeed(bladesId, rpmId, rpm) {
    const el = $(bladesId);
    const text = $(rpmId);
    if (!el || !text) return;
    if (rpm == null) {
      el.classList.add("stopped");
      el.style.animationDuration = "";
      text.textContent = "— RPM";
      return;
    }
    text.textContent = `${rpm} RPM`;
    if (rpm <= 0) {
      el.classList.add("stopped");
      el.style.animationDuration = "";
    } else {
      el.classList.remove("stopped");
      // Map ~200..2500 RPM to smooth visual spin duration ~2.4s..0.28s
      const dur = Math.max(0.28, Math.min(2.4, 520 / rpm));
      el.style.animationDuration = `${dur.toFixed(2)}s`;
    }
  }

  function renderCurveChart() {
    const svg = $("curve-svg");
    if (!state.draftConfig) return;
    const W = 760, H = 260;
    const pad = { l: 44, r: 20, t: 18, b: 32 };
    const iw = W - pad.l - pad.r;
    const ih = H - pad.t - pad.b;

    const minT = 20, maxT = 90;
    const sx = (t) => pad.l + ((Math.max(minT, Math.min(maxT, t)) - minT) / (maxT - minT)) * iw;
    const sy = (p) => pad.t + ih - (Math.max(0, Math.min(255, p)) / 255) * ih;

    let out = `
      <defs>
        <linearGradient id="gradHdd" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#f97316" stop-opacity="0.22"/>
          <stop offset="100%" stop-color="#f97316" stop-opacity="0.0"/>
        </linearGradient>
        <linearGradient id="gradCpu" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#0ea5e9" stop-opacity="0.22"/>
          <stop offset="100%" stop-color="#0ea5e9" stop-opacity="0.0"/>
        </linearGradient>
      </defs>
    `;

    for (let p = 0; p <= 255; p += 51) {
      const y = sy(p).toFixed(1);
      out += `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="var(--svg-grid)" stroke-width="1"/>`;
      out += `<text x="${pad.l - 7}" y="${+y + 4}" text-anchor="end" fill="var(--svg-axis)" font-size="11" font-family="monospace">${p}</text>`;
    }
    for (let t = 20; t <= 90; t += 10) {
      const x = sx(t).toFixed(1);
      out += `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="var(--svg-grid)" stroke-width="1"/>`;
      out += `<text x="${x}" y="${H - 10}" text-anchor="middle" fill="var(--svg-axis)" font-size="11" font-family="monospace">${t}°C</text>`;
    }

    const fan = state.draftConfig.fan;
    const yMin = sy(fan.min_pwm).toFixed(1);
    const yFb = sy(fan.fallback_pwm).toFixed(1);
    out += `<line x1="${pad.l}" y1="${yMin}" x2="${W - pad.r}" y2="${yMin}" stroke="#94a3b8" stroke-dasharray="4 4" stroke-opacity="0.7"/>`;
    out += `<text x="${W - pad.r - 4}" y="${+yMin - 4}" text-anchor="end" fill="var(--svg-axis)" font-size="10">min ${fan.min_pwm}</text>`;
    out += `<line x1="${pad.l}" y1="${yFb}" x2="${W - pad.r}" y2="${yFb}" stroke="#f59e0b" stroke-dasharray="4 4" stroke-opacity="0.7"/>`;
    out += `<text x="${W - pad.r - 4}" y="${+yFb - 4}" text-anchor="end" fill="#f59e0b" font-size="10">fallback ${fan.fallback_pwm}</text>`;

    const drawCurve = (pts, color, fillId) => {
      const sorted = [...pts].sort((a, b) => a[0] - b[0]);
      const full = [[minT, sorted[0][1]], ...sorted, [maxT, sorted[sorted.length - 1][1]]];
      const d = full.map((p, i) => `${i === 0 ? "M" : "L"}${sx(p[0]).toFixed(1)},${sy(p[1]).toFixed(1)}`).join(" ");
      const area = `${d} L${sx(maxT).toFixed(1)},${sy(0).toFixed(1)} L${sx(minT).toFixed(1)},${sy(0).toFixed(1)} Z`;
      out += `<path d="${area}" fill="url(#${fillId})"/>`;
      out += `<path d="${d}" fill="none" stroke="${color}" stroke-width="2.5" stroke-linejoin="round"/>`;
      sorted.forEach((p) => {
        out += `<circle cx="${sx(p[0]).toFixed(1)}" cy="${sy(p[1]).toFixed(1)}" r="3.8" fill="var(--svg-dot-bg)" stroke="${color}" stroke-width="2"/>`;
      });
    };

    drawCurve(fan.hdd_curve, "#f97316", "gradHdd");
    drawCurve(fan.cpu_curve, "#0ea5e9", "gradCpu");

    const st = (state.latest && state.latest.status) || {};
    let pHdd = 0, pCpu = 0;
    if (st.hdd_max_c != null) {
      pHdd = evalCurve(st.hdd_max_c, fan.hdd_curve);
      const x = sx(st.hdd_max_c).toFixed(1);
      const y = sy(Math.max(fan.min_pwm, pHdd)).toFixed(1);
      out += `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="#f97316" stroke-opacity="0.45" stroke-dasharray="3 3"/>`;
      out += `<circle cx="${x}" cy="${y}" r="5.5" fill="#f97316"/>`;
    }
    if (st.cpu_avg_c != null) {
      pCpu = evalCurve(st.cpu_avg_c, fan.cpu_curve);
      const x = sx(st.cpu_avg_c).toFixed(1);
      const y = sy(Math.max(fan.min_pwm, pCpu)).toFixed(1);
      out += `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="#0ea5e9" stroke-opacity="0.45" stroke-dasharray="3 3"/>`;
      out += `<circle cx="${x}" cy="${y}" r="5.5" fill="#0ea5e9"/>`;
    }
    out += `<line id="curve-hover-line" x1="0" y1="${pad.t}" x2="0" y2="${H - pad.b}" stroke="var(--svg-hover)" stroke-width="1" stroke-dasharray="2 3" visibility="hidden"/>`;
    svg.innerHTML = out;

    const targetEl = $("curve-live-target");
    if (st.it87_conflict) targetEl.textContent = "已让权给内核 it87 模块（曲线预览仅供参考）";
    else if (st.fan_boost_active) targetEl.textContent = "临时全速吹风中：PWM 255";
    else if (st.fan_sensor_fallback) targetEl.textContent = `传感器异常兜底：PWM ${fan.fallback_pwm}`;
    else if (st.hdd_max_c != null || st.cpu_avg_c != null) {
      const eff = Math.max(fan.min_pwm, pHdd, pCpu);
      let driver = "最低转速";
      if (pHdd >= pCpu && pHdd >= fan.min_pwm && st.hdd_max_c != null) driver = `HDD ${st.hdd_max_c}°C`;
      else if (pCpu >= pHdd && pCpu >= fan.min_pwm && st.cpu_avg_c != null) driver = `CPU ${st.cpu_avg_c}°C`;
      targetEl.textContent = eff === 0
        ? "当前曲线目标：0 RPM（低温停转）"
        : `当前曲线目标：PWM ${eff}（${Math.round((eff / 255) * 100)}%，由 ${driver} 主导）`;
    } else {
      targetEl.textContent = "移动鼠标至图表可查看任意温度对应的 PWM";
    }
  }

  function renderTrendChart() {
    const svg = $("trend-svg");
    const empty = $("trend-empty");
    const hist = ((state.latest && state.latest.status && state.latest.status.history) || []);
    if (!hist.length) {
      svg.innerHTML = "";
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");
    $("history-meta").textContent = `最近 ${hist.length} 点（${hist[0].t} → ${hist[hist.length - 1].t}）`;

    const W = 640, H = 220;
    const pad = { l: 38, r: 40, t: 16, b: 28 };
    const iw = W - pad.l - pad.r;
    const ih = H - pad.t - pad.b;

    const temps = [];
    hist.forEach((p) => {
      if (p.cpu != null) temps.push(p.cpu);
      if (p.hdd != null) temps.push(p.hdd);
    });
    const tMin = temps.length ? Math.floor(Math.min(...temps) - 4) : 20;
    const tMax = temps.length ? Math.ceil(Math.max(...temps) + 4) : 70;
    const tSpan = Math.max(10, tMax - tMin);

    const sx = (i) => hist.length <= 1 ? pad.l + iw / 2 : pad.l + (i / (hist.length - 1)) * iw;
    const syT = (v) => pad.t + ih - ((v - tMin) / tSpan) * ih;
    const syP = (v) => pad.t + ih - (Math.max(0, Math.min(255, v)) / 255) * ih;

    let out = "";
    for (let k = 0; k <= 4; k++) {
      const y = (pad.t + (ih * k) / 4).toFixed(1);
      const tLabel = Math.round(tMax - (tSpan * k) / 4);
      const pLabel = Math.round(255 - (255 * k) / 4);
      out += `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="var(--svg-grid)"/>`;
      out += `<text x="${pad.l - 6}" y="${+y + 4}" text-anchor="end" fill="var(--svg-axis)" font-size="10" font-family="monospace">${tLabel}°</text>`;
      out += `<text x="${W - pad.r + 6}" y="${+y + 4}" text-anchor="start" fill="#8b5cf6" font-size="10" font-family="monospace">${pLabel}</text>`;
    }

    const linePath = (key, yFn, color, dashed = false) => {
      let d = "";
      let open = false;
      hist.forEach((pt, i) => {
        const v = pt[key];
        if (v == null) { open = false; return; }
        d += `${open ? "L" : "M"}${sx(i).toFixed(1)},${yFn(v).toFixed(1)} `;
        open = true;
      });
      if (d) {
        out += `<path d="${d}" fill="none" stroke="${color}" stroke-width="${dashed ? 1.8 : 2.2}" ${dashed ? 'stroke-dasharray="4 3"' : ""} stroke-linejoin="round"/>`;
      }
    };

    linePath("pwm", syP, "#8b5cf6", true);
    linePath("hdd", syT, "#f97316", false);
    linePath("cpu", syT, "#0ea5e9", false);

    const idxs = hist.length > 2 ? [0, Math.floor(hist.length / 2), hist.length - 1] : [0];
    idxs.forEach((i) => {
      out += `<text x="${sx(i).toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="var(--svg-axis)" font-size="10" font-family="monospace">${escapeHtml(hist[i].t.slice(0, 5))}</text>`;
    });
    out += `<line id="trend-hover-line" x1="0" y1="${pad.t}" x2="0" y2="${H - pad.b}" stroke="var(--svg-hover)" stroke-width="1" stroke-dasharray="2 3" visibility="hidden"/>`;
    svg.innerHTML = out;
  }

  function renderBayDrawer(st) {
    const drawer = $("bay-drawer");
    const slot = state.selectedSlot;
    if (!slot) {
      drawer.classList.add("hidden");
      drawer.innerHTML = "";
      return;
    }
    const diskStates = st.disk_states || {};
    const disksMeta = st.disks || {};
    const ds = diskStates[String(slot)] || "absent";
    const dm = disksMeta[String(slot)] || { slot, state: ds };
    const locSlot = st.locate_slot || null;
    const isEmpty = ds === "absent";
    const sizeText = dm.size_gb != null ? (dm.size_gb >= 1000 ? `${(dm.size_gb / 1000).toFixed(2)} TB` : `${dm.size_gb} GB`) : "未安装硬盘";
    const typeText = isEmpty ? "空槽" : (dm.is_hdd ? "HDD" : "SSD");
    const tempText = ds === "sleep" ? "休眠中" : (dm.temp_c != null ? `${dm.temp_c}°C` : "—");
    const btnText = locSlot === slot ? "停止定位" : (isEmpty ? "测试橙灯 10s" : "定位闪烁 10s");
    const btnCls = locSlot === slot ? "btn btn-xs btn-warning" : "btn btn-xs btn-secondary";

    drawer.classList.remove("hidden");
    drawer.innerHTML = `
      <div class="drawer-fields">
        <strong>DISK${slot}</strong>
        <span class="muted">${SLOT_HINT[slot]}</span>
        <span class="drawer-sep">|</span>
        <span>${typeText}</span>
        <span class="drawer-sep">|</span>
        <span class="mono">${sizeText}</span>
        ${isEmpty ? "" : `
          <span class="drawer-sep">|</span>
          <span class="mono">${tempText}</span>
          <span class="drawer-sep">|</span>
          <span class="mono">${dm.dev ? `/dev/${escapeHtml(dm.dev)}` : "—"}</span>
          <span class="drawer-sep">|</span>
          <span>${escapeHtml(dm.model || "—")}</span>
        `}
      </div>
      <div class="drawer-actions">
        <button class="${btnCls}" id="drawer-locate-btn" ${!st.executor_active ? "disabled" : ""}>${btnText}</button>
        <button class="btn btn-xs btn-ghost" id="drawer-close-btn" title="收起详情">×</button>
      </div>
    `;
    $("drawer-locate-btn").addEventListener("click", () => {
      if (locSlot === slot) sendAction({ action: "locate_disk", slot: null }, `已停止定位 DISK${slot}`);
      else sendAction({ action: "locate_disk", slot, seconds: 10 }, isEmpty ? `正在测试 DISK${slot} 橙灯（10s）` : `正在定位闪烁 DISK${slot}（10s）`);
    });
    $("drawer-close-btn").addEventListener("click", () => {
      state.selectedSlot = null;
      renderBayDrawer(st);
      document.querySelectorAll(".bay-slot").forEach((c) => c.classList.remove("selected"));
    });
  }

  function renderStatus() {
    const data = state.latest;
    if (!data) return;
    const st = data.status || {};
    const cfg = data.config || {};

    $("install-cmd").textContent = data.install_cmd || "";
    $("uninstall-cmd").textContent = data.uninstall_cmd || "";
    $("footer-info").textContent = `联想 X1 硬件助手 v${data.app_version || "1.6.0"} · GeminiLake + IT8613E · 零外部依赖`;
    const gwText = data.gateway_mode ? "统一网关 app.sock" : "本地回环";
    $("footer-priv").textContent = data.api_dropped_priv
      ? `${gwText} · API 已降权 (${data.api_user || "nobody"})`
      : `${gwText} · API (${data.api_user || "user"})`;

    // Topbar pill & global banner
    const pill = $("exec-pill");
    const pillText = $("exec-pill-text");
    const deployPill = $("deploy-state-pill");
    const banner = $("global-banner");

    if (st.hardware_supported === false) {
      pill.className = "status-pill pill-danger";
      pillText.textContent = "硬件不兼容";
      deployPill.className = "status-pill pill-danger";
      deployPill.textContent = "硬件不匹配";
      banner.className = "banner banner-danger";
      $("banner-title").textContent = "检测到非联想 X1 硬件，已安全拒绝接管";
      $("banner-desc").textContent = (st.hardware_reasons || []).join("；") || "仅适用于 IT8613E + INT3453:00 平台。";
      banner.classList.remove("hidden");
    } else if (!data.executor_installed || !st.executor_active) {
      pill.className = "status-pill pill-warn";
      pillText.textContent = data.executor_installed ? "执行器启动中" : "执行器未就绪";
      deployPill.className = "status-pill pill-warn";
      deployPill.textContent = data.executor_installed ? "未上报状态" : "未就绪";
      banner.className = "banner";
      $("banner-title").textContent = data.executor_installed ? "等待执行器上报实时状态" : "硬件执行器尚未启动";
      $("banner-desc").textContent = "若刚完成安装请稍候几秒；否则请前往「内存与系统 → 高级运维与排错」检查日志。";
      banner.classList.remove("hidden");
    } else if (data.executor_outdated) {
      pill.className = "status-pill pill-warn";
      pillText.textContent = `需更新 (v${data.executor_version || "?"})`;
      deployPill.className = "status-pill pill-warn";
      deployPill.textContent = `旧版 v${data.executor_version || "?"}`;
      banner.className = "banner";
      $("banner-title").textContent = "检测到执行器版本落后于界面";
      $("banner-desc").textContent = `当前执行器 v${data.executor_version || "?"}，建议在应用中心升级至 v${data.app_version}。`;
      banner.classList.remove("hidden");
    } else if (st.it87_conflict) {
      pill.className = "status-pill pill-warn";
      pillText.textContent = `运行中 · it87 让权`;
      deployPill.className = "status-pill pill-warn";
      deployPill.textContent = `v${data.executor_version}（已让权）`;
      banner.className = "banner";
      $("banner-title").textContent = "检测到内核 it87 模块已加载";
      $("banner-desc").textContent = "为避免端口冲突，已自动停用 EC 风扇直控；前面板指示灯与按键功能仍正常。";
      banner.classList.remove("hidden");
    } else {
      pill.className = "status-pill pill-ok";
      pillText.textContent = `运行中 · v${data.executor_version}`;
      deployPill.className = "status-pill pill-ok";
      deployPill.textContent = `自动托管 · v${data.executor_version}`;
      banner.classList.add("hidden");
    }

    // LED states & active tests
    const ledsOn = !!st.leds_enabled;
    const keepAlerts = !!(cfg.night_mode && cfg.night_mode.keep_alerts);
    const locSlot = st.locate_slot || null;
    const brPreview = !!st.breath_preview_active;
    const ltTarget = st.led_test_target || null;
    const ltRem = st.led_test_remaining_sec || 0;

    $("act-stop-locate").classList.toggle("hidden", !locSlot);
    $("act-stop-ledtest").classList.toggle("hidden", !ltTarget);
    $("btn-ledtest-stop").classList.toggle("hidden", !ltTarget);
    if (ltTarget) $("btn-ledtest-stop").textContent = `停止自检 (${ltRem}s)`;
    document.querySelectorAll("button[data-ledtest]").forEach((b) => {
      b.classList.toggle("active-test", b.dataset.ledtest === ltTarget);
    });

    const boostTxt = st.fan_boost_active ? "停止全速" : "风扇全速 30s";
    $("act-fan-boost").textContent = boostTxt;
    $("act-fan-boost-tab").textContent = boostTxt;

    const statusLed = $("led-status");
    const statusDot = $("dot-status");
    const statusSub = $("led-status-sub");
    const alMode = st.status_alert_mode || null;
    const alReason = st.status_alert_reason || "";
    const keepAl = !!(cfg.night_mode && cfg.night_mode.keep_alerts);
    const showAlNight = keepAl && alMode && alMode !== "white_blink" && alReason !== "CMOS 电池偏低";
    let statusCls = "off";
    if (ltTarget === "status_breath" || brPreview) {
      statusCls = "breath";
      statusSub.textContent = ltTarget ? "自检呼吸" : "预览呼吸";
    } else if (ltTarget === "status_blink") {
      statusCls = "white blink-fast";
      statusSub.textContent = "自检闪烁";
    } else if (ltTarget === "status_orange" || ltTarget === "all_orange") {
      statusCls = "orange";
      statusSub.textContent = "自检橙灯";
    } else if (ltTarget === "status_white" || ltTarget === "all_white") {
      statusCls = "white";
      statusSub.textContent = "自检白灯";
    } else if (ltTarget) {
      statusCls = "off";
      statusSub.textContent = "熄灭";
    } else if (alMode === "white_blink") {
      statusCls = "white blink-slow";
      statusSub.textContent = st.poweroff_countdown_sec ? `关机 ${st.poweroff_countdown_sec}s` : "关机倒计时";
    } else if (alMode === "orange_fast" && (ledsOn || showAlNight)) {
      statusCls = "orange blink-fast";
      statusSub.textContent = alReason || "严重告警";
    } else if (alMode === "orange_slow" && (ledsOn || showAlNight)) {
      statusCls = "orange blink-slow";
      statusSub.textContent = alReason || "阵列降级";
    } else if (alMode === "orange_on" && (ledsOn || showAlNight)) {
      statusCls = "orange";
      statusSub.textContent = alReason || "提示";
    } else if (ledsOn && st.status_led_mode === "breath") {
      statusCls = "breath";
      statusSub.textContent = "呼吸中";
    } else if (ledsOn && st.status_led_mode === "on") {
      statusCls = "white";
      statusSub.textContent = "正常";
    } else {
      statusCls = "off";
      statusSub.textContent = st.executor_active ? (ledsOn ? "熄灭" : "夜间/关") : "—";
    }
    statusLed.className = `hw-led ${statusCls}`;
    if (statusDot) statusDot.className = `led-dot-mini ${statusCls}`;

    const lanLed = $("led-lan");
    const lanDot = $("dot-lan");
    const lanSub = $("led-lan-sub");
    const jwSt = st.journal_watch || {};
    const fnSt = st.fnos_events || {};
    const activeAlerts = st.active_alerts || [];
    const hasLatched = !!st.has_latched_alerts;

    // Unified top alert banner (visible on every tab whenever any alert is active/latched)
    const ab = $("active-alert-banner");
    if (activeAlerts.length > 0) {
      const top = activeAlerts[0];
      const more = activeAlerts.length > 1 ? `（共 ${activeAlerts.length} 项活动/锁存告警）` : "";
      const suffix = top.latched ? " · 锁存待确认" : (top.remaining_sec ? ` · 剩余 ${top.remaining_sec}s` : "");
      ab.className = top.severity === "critical" ? "banner banner-danger" : "banner";
      $("active-alert-title").textContent = `${top.label}${suffix}${more}`;
      $("active-alert-desc").textContent = `${top.time || ""} · ${top.msg || ""}`;
      $("btn-alert-clear-top").classList.toggle("hidden", !hasLatched);
      ab.classList.remove("hidden");
    } else {
      ab.classList.add("hidden");
    }

    $("btn-jw-clear").classList.toggle("hidden", !hasLatched);
    if (jwSt.active) {
      $("jw-state-pill").className = "status-pill pill-ok";
      $("jw-state-pill").textContent = `journald 监听中 (${jwSt.matched_count || 0})`;
    } else {
      $("jw-state-pill").className = "status-pill pill-muted";
      $("jw-state-pill").textContent = (cfg.journal_watch && cfg.journal_watch.enabled === false) ? "journald 已禁用" : "journald 待启动";
    }
    if (fnSt.available && fnSt.schema_ok) {
      $("fn-state-pill").className = "status-pill pill-ok";
      $("fn-state-pill").textContent = `飞牛日志 监听中 (${fnSt.matched_count || 0})`;
    } else {
      $("fn-state-pill").className = "status-pill pill-muted";
      $("fn-state-pill").textContent = `飞牛日志 ${fnSt.status_msg || "不可用"}`;
    }
    const totalMatches = (jwSt.matched_count || 0) + (fnSt.matched_count || 0);
    $("jw-summary-meta").textContent = `累计捕获 ${totalMatches} 条（journald ${jwSt.matched_count || 0} / 飞牛 ${fnSt.matched_count || 0}）`;
    const jwList = $("jw-recent-list");
    const recAll = (st.recent_alerts || jwSt.recent_matches || []).slice().reverse();
    const srcLabel = (s) => s === "fnos_events" ? "飞牛日志" : (s === "journald" ? "journald" : "硬件");
    jwList.innerHTML = recAll.length ? recAll.map((m) => `
      <li>
        <span class="event-time">${escapeHtml(m.time || "")} · [${srcLabel(m.source)}] ${escapeHtml(m.label || "")}</span>
        <span>${escapeHtml(m.msg || "")}</span>
      </li>
    `).join("") : '<li class="event-empty">暂无匹配的日志或飞牛事件告警</li>';

    let lanCls = "off";
    if (ltTarget === "lan_white" || ltTarget === "all_white") {
      lanCls = "white";
      lanSub.textContent = "自检白";
    } else if (ltTarget === "lan_blue" || ltTarget === "all_orange") {
      lanCls = "blue";
      lanSub.textContent = "自检蓝";
    } else if (ltTarget) {
      lanCls = "off";
      lanSub.textContent = "熄灭";
    } else if (!st.executor_active) {
      lanCls = "off";
      lanSub.textContent = "—";
    } else if (jwSt.ssh_alert_active && (ledsOn || keepAlerts)) {
      lanCls = "blue blink-slow";
      lanSub.textContent = "安全告警";
    } else if (st.lan_ok) {
      lanCls = ledsOn ? "white" : "off";
      const spTxt = st.lan_speed_mbps ? ` · ${st.lan_speed_mbps}M` : "";
      lanSub.textContent = (ledsOn ? "已连接" : "已连接(灭)") + spTxt;
    } else if (ledsOn || keepAlerts) {
      lanCls = "blue blink-slow";
      lanSub.textContent = "断开";
    } else {
      lanCls = "off";
      lanSub.textContent = "断开(灭)";
    }
    lanLed.className = `hw-led ${lanCls}`;
    if (lanDot) lanDot.className = `led-dot-mini ${lanCls}`;

    // 5-Bay Photorealistic Hotspots + 5 Real Front-Panel Disk LEDs
    const sb = cfg.standby || {};
    const hbPeriod = sb.disk_heartbeat_period_sec || 2.5;
    const hbOn = sb.disk_heartbeat_on_sec || 2.0;
    const diskStates = st.disk_states || {};
    const disksMeta = st.disks || {};
    state.sleepingLedSlots = [];
    let installedCount = 0;

    for (let slot = 1; slot <= 5; slot++) {
      const ds = diskStates[String(slot)] || "absent";
      const dm = disksMeta[String(slot)] || { slot, state: ds };
      const isEmpty = ds === "absent";
      if (!isEmpty) installedCount++;
      let ledCls = "off";
      let statText = "空槽";
      let statMod = "muted-stat";
      let capText = "";

      if (ltTarget === `disk${slot}_white` || ltTarget === "all_white") {
        ledCls = isEmpty ? "off" : "white";
      } else if (ltTarget === `disk${slot}_orange` || ltTarget === "all_orange") {
        ledCls = "orange";
      } else if (!ltTarget && locSlot === slot) {
        ledCls = "orange blink-fast";
      } else if (!ltTarget && st.executor_active) {
        if (ds === "warn") ledCls = (ledsOn || keepAlerts) ? "orange blink-slow" : "off";
        else if (ds === "sleep") {
          if (ledsOn) {
            state.sleepingLedSlots.push(slot);
            ledCls = ((Date.now() / 1000) % hbPeriod) < hbOn ? "white" : "off";
          }
        } else if (ds === "ok") ledCls = ledsOn ? "white" : "off";
      }

      if (!isEmpty) {
        capText = dm.size_gb != null ? (dm.size_gb >= 1000 ? `${(dm.size_gb / 1000).toFixed(1)} TB` : `${dm.size_gb} GB`) : "";
        if (locSlot === slot) { statText = "定位中"; statMod = "warn-stat"; }
        else if (ds === "warn") { statText = "告警"; statMod = "warn-stat"; }
        else if (ds === "sleep") { statText = "休眠"; statMod = "sleep-stat"; }
        else if (dm.temp_c != null) { statText = `${dm.temp_c}°C`; statMod = ""; }
        else { statText = "在线"; statMod = "muted-stat"; }
      } else if (locSlot === slot) {
        statText = "测试橙灯";
        statMod = "warn-stat";
      }

      const ledEl = $(`led-disk-${slot}`);
      if (ledEl) ledEl.className = `hw-led ${ledCls}`;

      const bayBtn = document.querySelector(`.bay-slot[data-slot="${slot}"]`);
      if (bayBtn) {
        bayBtn.className = "bay-slot "
          + (isEmpty ? "empty" : "present")
          + (state.selectedSlot === slot ? " selected" : "")
          + (locSlot === slot ? " locating" : "")
          + (!isEmpty && ds === "warn" ? " warn" : "");
        bayBtn.title = isEmpty ? `DISK${slot} 空槽（点击可测试橙灯）` : `DISK${slot} ${dm.model || ""} · 点击查看详情与定位`;
        bayBtn.innerHTML = `<span class="bay-slot-stat ${statMod}">${escapeHtml(statText)}</span>${capText ? `<span class="bay-slot-cap">${escapeHtml(capText)}</span>` : ""}`;
      }
    }
    const sumEl = $("chassis-disk-summary");
    if (sumEl) sumEl.textContent = `已装 ${installedCount} / 5 盘`;
    renderBayDrawer(st);

    $("panel-mode-desc").textContent = st.executor_active
      ? `灯光 ${ledsOn ? "开启" : "关闭"} · 夜间 ${st.in_night_schedule ? "是" : "否"}${ltTarget ? ` · 自检中: ${ltTarget} (${ltRem}s)` : " · 点击任意盘位展开详情与定位；白灯仅已插盘槽位可亮"}`
      : "未检测到运行中的硬件执行器";

    // KPIs
    $("kpi-cpu").textContent = st.cpu_c != null ? `${st.cpu_c}°C` : "—";
    const freqTxt = st.cpu_freq_mhz != null ? ` · ${st.cpu_freq_mhz} MHz` : "";
    $("kpi-cpu-sub").textContent = (st.cpu_avg_c != null ? `滑动平均 ${st.cpu_avg_c}°C` : "实时采样") + freqTxt;

    if (st.all_hdds_asleep) {
      $("kpi-hdd").textContent = "休眠";
      $("kpi-hdd-sub").textContent = "所有机械盘均处于 standby";
    } else if (st.hdd_max_c != null) {
      $("kpi-hdd").textContent = `${st.hdd_max_c}°C`;
      $("kpi-hdd-sub").textContent = `休眠盘 ${(st.sleeping_disks || []).length} 块（零唤醒）`;
    } else {
      $("kpi-hdd").textContent = "—";
      $("kpi-hdd-sub").textContent = "等待 drivetemp 传感器";
    }

    const pwm = st.fan_pwm;
    const pct = pwm != null ? Math.round((pwm / 255) * 100) : 0;
    $("kpi-fan").textContent = pwm != null ? `${pwm} / 255` : "—";
    $("kpi-fan-bar").style.width = `${pct}%`;
    $("fan-hero-bar").style.width = `${pct}%`;
    $("fan-pwm-label").textContent = pwm != null ? `PWM ${pwm} (${pct}%)` : "—";
    const rpms = st.fan_rpms || [];
    $("kpi-fan-sub").textContent = rpms.length >= 2
      ? `左 ${rpms[0]} / 右 ${rpms[1]} RPM`
      : (rpms.length ? `RPM: ${rpms.join(" / ")}` : (st.it87_conflict ? "已让权给 it87" : "暂无转速读数"));
    setFanRotorSpeed("fan-blades-left", "fan-rpm-left", rpms.length >= 1 ? rpms[0] : null);
    setFanRotorSpeed("fan-blades-right", "fan-rpm-right", rpms.length >= 2 ? rpms[1] : null);

    const modeParts = [];
    if (!st.executor_active) modeParts.push("未接管");
    else if (st.in_night_schedule && !ledsOn) modeParts.push("夜间熄灯");
    else if (!ledsOn) modeParts.push("手动熄灯");
    else if (st.all_hdds_asleep) modeParts.push("全盘休眠呼吸");
    else modeParts.push("日间常亮");
    const rapl = st.rapl || {};
    $("kpi-mode").textContent = rapl.package_w != null ? `${modeParts[0]} · ${rapl.package_w.toFixed(1)}W` : modeParts.join(" · ");
    $("kpi-mode-sub").textContent = st.updated_at ? `更新于 ${st.updated_at.replace("T", " ")}` : "暂无上报";

    // Voltage Gauges & RAPL Power Bars & Standby Hint
    renderVoltageGauges(st.voltages || {});
    renderRaplBars(rapl);
    renderDetailedSensors(st.detailed_sensors || {});
    renderEnergyCard(st.energy || {});
    const sd = st.standby_diag || {};
    if (sd.hdd_idle_sec != null) {
      const idleMin = Math.floor(sd.hdd_idle_sec / 60);
      const thr = sd.disk_idle_min != null ? ` / 阈值 ${sd.disk_idle_min}分` : "";
      $("hdd-idle-badge").textContent = `HDD 静默 ${idleMin}分${thr}`;
    } else {
      $("hdd-idle-badge").textContent = "HDD 静默 —";
    }
    const wakeList = (sd.wake_events || []).slice().reverse();
    $("wake-count-pill").textContent = `${wakeList.length} 次记录`;
    $("wake-events-list").innerHTML = wakeList.length ? wakeList.map((w) => {
      const procs = (w.top_procs || []).map((p) => `${escapeHtml(p.name)} (${p.write_kb}K写/${p.read_kb}K读)`).join(" · ") || "内核 / 页缓存 / 硬件唤醒";
      const slotTxt = w.slot ? `D${w.slot} ` : "";
      const rwTxt = w.rw_kb > 0 ? ` · I/O ${w.rw_kb} KB` : "";
      return `<li><span class="event-time">${escapeHtml(w.time || "")} · ${slotTxt}/dev/${escapeHtml(w.dev || "")}${rwTxt}</span><span>疑似进程：${procs}</span></li>`;
    }).join("") : '<li class="event-empty">暂无机械盘唤醒记录（持续保持休眠或静默）</li>';

    // Fan flags & calibration panel
    const flags = [];
    if (st.it87_conflict) flags.push('<span class="status-pill pill-warn">it87 已加载，风扇控制已让权</span>');
    if (st.fan_sensor_fallback) flags.push('<span class="status-pill pill-danger">传感器异常，安全兜底转速</span>');
    if (st.fan_stall_boost) flags.push('<span class="status-pill pill-danger">风扇停转告警，正在强制拉升</span>');
    if (st.fan_boost_active) flags.push('<span class="status-pill pill-info">临时全速吹风中 (PWM 255)</span>');
    if (st.fan_manual_active) flags.push('<span class="status-pill pill-info">手动定速模式</span>');
    if (!flags.length && st.executor_active) {
      flags.push(st.fan_control_active
        ? '<span class="status-pill pill-ok">EC 风扇温控运行中</span>'
        : '<span class="status-pill pill-muted">风扇温控已关闭</span>');
    }
    $("fan-flags").innerHTML = flags.join("");
    renderFanCalibration(st.fan_calibration || {});

    // Power & WOL Tab (with 1000M/100M link speed)
    const rtc = st.rtc || {};
    $("rtc-irq-pill").className = rtc.alarm_irq ? "status-pill pill-ok" : "status-pill pill-muted";
    $("rtc-irq-pill").textContent = rtc.alarm_irq ? "已挂唤醒闹钟" : "未挂闹钟";
    $("rtc-meta-grid").innerHTML = `
      <div class="hw-meta-item"><span>当前 RTC (UTC)</span><strong>${escapeHtml(rtc.rtc_utc || "—")}</strong></div>
      <div class="hw-meta-item"><span>RTC 电池状态</span><strong>${escapeHtml(rtc.batt_status || "—")}</strong></div>
      <div class="hw-meta-item"><span>已挂闹钟 (UTC)</span><strong>${rtc.alarm_irq ? escapeHtml(`${rtc.alrm_date} ${rtc.alrm_time}`) : "无"}</strong></div>
      <div class="hw-meta-item"><span>下次计划开机</span><strong>${escapeHtml(st.next_wake_at || "—")}</strong></div>
    `;
    const wols = st.wol || [];
    $("wol-tbody").innerHTML = wols.length ? wols.map((w) => {
      let linkHtml = '<span class="status-pill pill-muted">未插线</span>';
      if (w.carrier) {
        const sp = w.speed_mbps;
        const slow = sp && sp < 1000;
        const spTxt = sp ? ` · ${sp}M` : "";
        linkHtml = `<span class="status-pill ${slow ? "pill-warn" : "pill-ok"}">已连接${spTxt}</span>`;
      }
      return `
      <tr>
        <td class="mono"><strong>${escapeHtml(w.iface)}</strong></td>
        <td class="mono"><span class="mac-copy" data-mac="${escapeHtml(w.mac)}" title="点击复制 MAC">${escapeHtml(w.mac || "—")}</span></td>
        <td>${linkHtml}</td>
        <td class="mono">${escapeHtml(w.wol || "—")}</td>
        <td class="mono">${escapeHtml(w.wakeup || "—")}</td>
      </tr>`;
    }).join("") : '<tr><td colspan="5" class="muted">暂无有线网口信息</td></tr>';
    renderBootMenu(st.boot_menu || {});

    // System Tab
    const dmi = st.dmi || {};
    $("btn-hw-info").textContent = st.power_dev ? `电源: ${st.power_dev} · Reset GPIO${st.reset_gpio ?? "—"}` : "等待检测";
    const mkBadge = (ok, label, clsOk = "pill-ok", clsNo = "pill-warn") =>
      `<span class="status-pill ${ok ? clsOk : clsNo}"><span class="dot"></span>${escapeHtml(label)}</span>`;
    $("sys-env-badges").innerHTML = [
      mkBadge(data.gateway_mode, data.gateway_mode ? "统一网关 app.sock" : "本地回环", "pill-info", "pill-muted"),
      mkBadge(data.api_dropped_priv, `API 降权: ${data.api_user || "nobody"}`),
      mkBadge(!!dmi.product_name, dmi.product_name ? `${dmi.product_name} · BIOS ${dmi.bios_version || "?"}` : "DMI 未知"),
      mkBadge(st.chip_id === "0x8613", st.chip_id ? `SuperIO ${st.chip_id}` : "SuperIO 未知"),
      mkBadge(st.gpio_base0 != null, st.gpio_base0 != null ? `GPIO base ${st.gpio_base0}` : "GPIO 缺失"),
      mkBadge(!!st.pcspkr_dev, st.pcspkr_dev ? `蜂鸣器 ${st.pcspkr_dev}` : "蜂鸣器不可用"),
      mkBadge(st.drivetemp_loaded, st.drivetemp_loaded ? "drivetemp" : "缺 drivetemp"),
      mkBadge(st.has_hdparm, st.has_hdparm ? "hdparm" : "缺 hdparm"),
      mkBadge(st.has_nmcli, st.has_nmcli ? "nmcli" : "缺 nmcli"),
      mkBadge(st.has_ethtool, st.has_ethtool ? "ethtool" : "缺 ethtool"),
      mkBadge(jwSt.active, jwSt.active ? "journald 监听中" : "journald 未启", "pill-ok", "pill-muted"),
      mkBadge(fnSt.available && fnSt.schema_ok, (fnSt.available && fnSt.schema_ok) ? "飞牛日志 只读监听" : "飞牛日志 已跳过", "pill-ok", "pill-muted"),
    ].join("");
    $("hw-meta-grid").innerHTML = `
      <div class="hw-meta-item"><span>执行器运行时长</span><strong>${formatUptime(st.uptime_sec)}</strong></div>
      <div class="hw-meta-item"><span>启动时间</span><strong>${escapeHtml((st.started_at || "—").replace("T", " "))}</strong></div>
      <div class="hw-meta-item"><span>接入模式</span><strong>${data.gateway_mode ? "Unix Socket 网关" : "HTTP 127.0.0.1"}</strong></div>
      <div class="hw-meta-item"><span>API 身份</span><strong>${escapeHtml(data.api_user || "—")} (uid ${data.api_uid ?? "?"})</strong></div>
      <div class="hw-meta-item"><span>状态源</span><strong>${escapeHtml(data.status_source || "无")}</strong></div>
      <div class="hw-meta-item"><span>数据目录</span><strong>${escapeHtml(data.data_dir || "—")}</strong></div>
      <div class="hw-meta-item"><span>电源按键节点</span><strong>${escapeHtml(st.power_dev || "—")}</strong></div>
      <div class="hw-meta-item"><span>Reset GPIO</span><strong>${st.reset_gpio != null ? `gpio${st.reset_gpio}` : "—"}</strong></div>
    `;

    // Events
    const evList = $("event-list");
    const evs = (st.events || []).slice().reverse();
    evList.innerHTML = evs.length ? evs.map((e) => `
      <li>
        <span class="event-time">${escapeHtml(e.time || "")}</span>
        <span>${escapeHtml(e.msg || "")}</span>
      </li>
    `).join("") : '<li class="event-empty">暂无事件记录</li>';

    renderZramCard(st);

    if (state.activeTab === "overview") renderTrendChart();
    if (state.activeTab === "fan") renderCurveChart();
  }

  function fmtMb(mb) {
    if (mb == null || Number.isNaN(Number(mb))) return "—";
    const v = Number(mb);
    if (v >= 1024) return `${(v / 1024).toFixed(2)} GiB`;
    if (v === 0) return "0 B";
    return `${v.toFixed(v < 10 ? 1 : 0)} MiB`;
  }

  function renderDetailedSensors(ds) {
    const wrap = $("detail-sensors");
    const items = [];
    (ds.cores || []).forEach((c) => {
      items.push({
        label: `CPU Core ${c.id}`,
        sub: c.freq_mhz != null ? `${c.freq_mhz} MHz` : "频率 —",
        val: c.temp_c != null ? `${c.temp_c.toFixed(1)}°C` : "—",
      });
    });
    const g = ds.gpu || {};
    if (g.temp_c != null || g.cur_mhz != null) {
      const subParts = [];
      if (g.cur_mhz != null) subParts.push(`${g.cur_mhz} MHz`);
      if (g.max_mhz != null) subParts.push(`峰值 ${g.max_mhz}`);
      items.push({
        label: "iGPU 核显 (i915)",
        sub: subParts.join(" / ") || "频率 —",
        val: g.temp_c != null ? `${g.temp_c.toFixed(1)}°C` : "—",
      });
    }
    if (ds.board_c != null) {
      items.push({
        label: "主板 (acpitz)",
        sub: "ACPI 热区",
        val: `${ds.board_c.toFixed(1)}°C`,
      });
    }
    wrap.innerHTML = items.length ? items.map((it) => `
      <div class="ds-item">
        <div>
          <div class="ds-label">${escapeHtml(it.label)}</div>
          <div class="ds-sub">${escapeHtml(it.sub)}</div>
        </div>
        <div class="ds-val">${escapeHtml(it.val)}</div>
      </div>
    `).join("") : '<div class="muted">等待细化传感器采样...</div>';
  }

  function renderEnergyCard(en) {
    if (!en || en.est_now_w == null) return;
    $("en-sleep-pct").textContent = en.hdd_sleep_pct != null ? `${en.hdd_sleep_pct.toFixed(1)}%` : "无 HDD";
    $("en-now-w").textContent = `${Number(en.est_now_w).toFixed(1)} W`;
    $("en-pkg-wh").textContent = `${Number(en.pkg_wh || 0).toFixed(3)} Wh`;
    $("en-month-cost").textContent = `¥${Number(en.est_month_cost || 0).toFixed(1)} / 月`;
    const mins = Math.max(0, Math.round((en.tracked_sec || 0) / 60));
    $("energy-since-badge").textContent = mins >= 60 ? `已统计 ${(mins / 60).toFixed(1)} 小时` : `已统计 ${mins} 分钟`;
  }

  function renderFanCalibration(cal) {
    const box = $("fan-cal-box");
    const results = cal.results || [];
    const active = !!cal.active;
    const calBtn = $("act-fan-calibrate");
    calBtn.disabled = active;
    calBtn.textContent = active ? `标定中 (${cal.step || 0}/${cal.total || 8})` : "PWM–RPM 一键标定";

    if (!active && !results.length && !cal.msg) {
      box.classList.add("hidden");
      return;
    }
    box.classList.remove("hidden");
    $("fan-cal-title").textContent = active
      ? `正在标定 (${cal.step || 0}/${cal.total || 8} · 当前 PWM ${cal.current_pwm ?? "—"})`
      : "PWM–RPM 实机标定结果";
    $("fan-cal-msg").textContent = cal.msg || "";
    $("btn-fan-cal-stop").classList.toggle("hidden", !active);
    const recBtn = $("btn-apply-cal-rec");
    recBtn.classList.toggle("hidden", active || cal.recommended_min_pwm == null);
    if (cal.recommended_min_pwm != null) {
      recBtn.dataset.rec = String(cal.recommended_min_pwm);
      recBtn.textContent = `套用推荐下限 (PWM ${cal.recommended_min_pwm})`;
    }
    $("fan-cal-results").innerHTML = results.map((r) => {
      const isRec = cal.recommended_min_pwm != null && r.pwm === cal.min_spin_pwm;
      const cls = isRec ? "cal-chip rec" : (r.spinning ? "cal-chip" : "cal-chip stopped");
      const rpmTxt = r.left_rpm != null && r.right_rpm != null ? `${r.left_rpm}/${r.right_rpm}` : `${r.max_rpm || 0}`;
      return `<span class="${cls}">PWM ${r.pwm} → ${rpmTxt} RPM</span>`;
    }).join("");
  }

  function renderBootMenu(bm) {
    const card = $("dual-boot-card");
    const entries = bm.entries || [];
    if (!bm.multi_os || entries.length < 2) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");
    const nextEntry = entries.find((e) => e.next);
    const pill = $("boot-next-pill");
    if (nextEntry) {
      pill.className = "status-pill pill-warn";
      pill.textContent = `下次启动: ${nextEntry.label} (${nextEntry.num})`;
      $("btn-boot-clear").classList.remove("hidden");
    } else {
      pill.className = "status-pill pill-muted";
      pill.textContent = "保持默认启动顺序";
      $("btn-boot-clear").classList.add("hidden");
    }
    $("boot-entries-tbody").innerHTML = entries.map((e) => `
      <tr>
        <td class="mono">Boot${escapeHtml(e.num)}</td>
        <td><strong>${escapeHtml(e.label)}</strong></td>
        <td class="mono" style="font-size:11px;">${escapeHtml(e.efi_path || "—")}</td>
        <td>
          ${e.current ? '<span class="status-pill pill-ok">当前系统</span>' : ""}
          ${e.next ? '<span class="status-pill pill-warn">下次启动</span>' : (!e.current ? '<span class="muted">可切换</span>' : "")}
        </td>
        <td class="text-right">
          ${e.current ? '<span class="muted">—</span>' : `
            <button type="button" class="btn btn-xs btn-secondary" data-boot-num="${escapeHtml(e.num)}" data-boot-label="${escapeHtml(e.label)}" data-boot-reboot="0">仅设下次</button>
            <button type="button" class="btn btn-xs btn-primary" data-boot-num="${escapeHtml(e.num)}" data-boot-label="${escapeHtml(e.label)}" data-boot-reboot="1">重启进入</button>
          `}
        </td>
      </tr>
    `).join("");
    const msgEl = $("boot-msg");
    msgEl.textContent = bm.last_msg || "";
    msgEl.className = `zram-msg ${bm.last_ok === false ? "err" : (bm.last_msg ? "ok" : "muted")}`;
  }

  function renderZramCard(st) {
    const z = st.zram;
    const pill = $("zram-state-pill");
    if (!z || !z.mem) {
      pill.className = "status-pill pill-muted";
      pill.textContent = "等待采样";
      return;
    }

    const mem = z.mem || {};
    const mm = z.mm_stat || null;
    const busy = !!z.busy;
    if (busy) {
      pill.className = "status-pill pill-info";
      pill.textContent = "zram 后台应用中...";
    } else if (z.active) {
      pill.className = "status-pill pill-ok";
      pill.textContent = `zram0 运行中 · ${z.algo || "lz4"} · ${fmtMb(z.disksize_mb)}`;
    } else if (z.present) {
      pill.className = "status-pill pill-warn";
      pill.textContent = "zram0 未启用";
    } else {
      pill.className = "status-pill pill-muted";
      pill.textContent = "未加载 zram 模块";
    }

    const applyBtn = $("btn-zram-apply");
    const swBtn = $("btn-zram-swappiness");
    applyBtn.disabled = busy;
    swBtn.disabled = busy;
    applyBtn.textContent = busy ? "后台应用中..." : "应用 zram 设置";

    $("zram-mem-avail").textContent = fmtMb(mem.avail_mb);
    $("zram-mem-sub").textContent = `总计 ${fmtMb(mem.total_mb)} · 缓存 ${fmtMb(mem.cached_mb)}`;

    if (mm && mm.ratio > 0) {
      $("zram-ratio").textContent = `${mm.ratio.toFixed(2)} : 1`;
      $("zram-ratio-sub").textContent = `原始 ${fmtMb(mm.orig_mb)} → 实占 ${fmtMb(mm.mem_used_mb)}`;
    } else {
      $("zram-ratio").textContent = z.active ? "待压缩" : "—";
      $("zram-ratio-sub").textContent = z.active ? `峰值 ${fmtMb(mm ? mm.mem_used_max_mb : 0)}` : "zram0 未激活";
    }

    $("zram-saved").textContent = mm ? fmtMb(mm.saved_mb) : "—";
    $("zram-saved-sub").textContent = mm ? `same_pages ${mm.same_pages || 0} · 峰值 ${fmtMb(mm.mem_used_max_mb)}` : "—";

    const dsUsed = Number(z.disk_swap_used_mb || 0);
    const dsEl = $("zram-disk-swap");
    dsEl.textContent = fmtMb(dsUsed);
    dsEl.className = `zram-kpi-val ${dsUsed === 0 ? "ok" : "warn"}`;
    $("zram-disk-swap-sub").textContent = dsUsed === 0 ? "完全命中内存压缩，零写盘" : "部分冷页已溢写 SSD";

    const swaps = z.swaps || [];
    $("zram-swap-bars").innerHTML = swaps.length ? swaps.map((s) => {
      const pct = s.size_mb > 0 ? Math.min(100, (s.used_mb / s.size_mb) * 100) : 0;
      const cls = s.is_zram ? "zswap-fill" : "zswap-fill disk";
      return `
        <div class="zswap-row">
          <span class="zswap-label">${escapeHtml(s.path)} (p=${s.prio})</span>
          <div class="zswap-track"><div class="${cls}" style="width:${pct.toFixed(1)}%"></div></div>
          <span class="zswap-val">${fmtMb(s.used_mb)} / ${fmtMb(s.size_mb)}</span>
        </div>`;
    }).join("") : '<div class="muted">当前无活动 Swap 设备</div>';

    const chip = (txt, cls = "pill-muted") => `<span class="status-pill ${cls}">${escapeHtml(txt)}</span>`;
    $("zram-chips").innerHTML = [
      chip(`swappiness ${z.swappiness ?? "—"}`, "pill-info"),
      chip(`page-cluster ${z.page_cluster ?? "—"}`),
      chip(`PSI avg10 ${Number(z.psi_some_avg10 || 0).toFixed(2)}`, (z.psi_some_avg10 || 0) > 1 ? "pill-warn" : "pill-ok"),
      chip(`oom_kill ${z.oom_kill ?? 0}`, (z.oom_kill || 0) > 0 ? "pill-danger" : "pill-ok"),
      chip(z.zswap_enabled ? "zswap: 开 (警告: 双压缩)" : "zswap: 关 (推荐)", z.zswap_enabled ? "pill-warn" : "pill-ok"),
      chip(z.service_enabled ? "开机自启: 开" : "开机自启: 关", z.service_enabled ? "pill-ok" : "pill-muted"),
    ].join("");

    // Populate algo dropdown preserving selection
    const algoSel = $("zram-algo");
    const algos = Array.isArray(z.available_algos) && z.available_algos.length ? z.available_algos : ["lz4"];
    const curSelVal = algoSel.value;
    const targetOptsKey = algos.join(",");
    if (algoSel.dataset.opts !== targetOptsKey) {
      algoSel.innerHTML = algos.map((a) => `<option value="${escapeHtml(a)}">${escapeHtml(a)}</option>`).join("");
      algoSel.dataset.opts = targetOptsKey;
      if (state.zramFormDirty && algos.includes(curSelVal)) algoSel.value = curSelVal;
    }

    // Sync controls only when user hasn't started editing
    if (!state.zramFormDirty || !state.zramFormInit) {
      $("zram-enabled").checked = !!z.active;
      $("zram-size-mb").value = z.configured_size_mb || 1024;
      const desiredAlgo = z.configured_algo || z.algo || algos[0];
      if (algos.includes(desiredAlgo)) algoSel.value = desiredAlgo;
      $("zram-swappiness").value = z.swappiness != null ? z.swappiness : 100;
      state.zramFormInit = true;
    }

    const msgEl = $("zram-msg");
    if (busy) {
      msgEl.textContent = z.last_msg || "正在后台安全应用 zram 设置（不阻塞灯控与风扇）...";
      msgEl.className = "zram-msg muted";
    } else if (z.last_msg) {
      msgEl.textContent = z.last_msg;
      msgEl.className = `zram-msg ${z.last_ok === false ? "err" : "ok"}`;
    } else if (z.safety_msg) {
      msgEl.textContent = z.safety_msg;
      msgEl.className = `zram-msg ${z.safety_ok ? "muted" : "err"}`;
    }

    const procs = z.top_swap || [];
    $("zram-procs-summary").textContent = `进程 Swap 占用排行（Top ${procs.length || 10}）`;
    $("zram-top-tbody").innerHTML = procs.length ? procs.map((p) => `
      <tr>
        <td class="mono">${p.pid}</td>
        <td class="mono"><strong>${escapeHtml(p.name)}</strong></td>
        <td class="mono">${fmtMb(p.swap_mb)}</td>
        <td>
          <div class="zproc-bar-wrap">
            <div class="zproc-bar-track"><div class="zproc-bar-fill" style="width:${Math.min(100, p.share_pct || 0).toFixed(1)}%"></div></div>
            <span class="zproc-pct">${Number(p.share_pct || 0).toFixed(1)}%</span>
          </div>
        </td>
      </tr>
    `).join("") : '<tr><td colspan="4" class="muted">当前无进程占用 Swap</td></tr>';
  }

  async function refreshState(forceResetDraft = false) {
    try {
      const data = await apiGet("state");
      state.latest = data;
      if (!state.draftConfig || forceResetDraft) {
        state.draftConfig = deepClone(data.config);
        setDirty(false);
        syncDraftToForm();
      }
      renderStatus();
    } catch (err) {
      const pill = $("exec-pill");
      pill.className = "status-pill pill-danger";
      $("exec-pill-text").textContent = "后端不可达";
      console.error("state fetch failed:", err);
    }
  }

  async function saveConfig() {
    readFormIntoDraft();
    try {
      const res = await apiPost("config", state.draftConfig);
      state.draftConfig = deepClone(res.config);
      if (state.latest) state.latest.config = deepClone(res.config);
      setDirty(false);
      syncDraftToForm();
      toast("配置已保存，执行器约 2 秒内自动热生效", "ok");
    } catch (err) {
      toast(`保存失败: ${err.message}`, "err");
    }
  }

  async function sendAction(payload, msg) {
    try {
      await apiPost("action", payload);
      if (msg) toast(msg, "ok");
      setTimeout(() => refreshState(false), 650);
    } catch (err) {
      toast(`操作失败: ${err.message}`, "err");
    }
  }

  function bindEvents() {
    const curTheme = document.documentElement.getAttribute("data-theme") || "auto";
    $("btn-theme").textContent = THEME_LABEL[curTheme] || "自动";
    $("btn-theme").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") || "auto";
      const next = THEME_CYCLE[(THEME_CYCLE.indexOf(cur) + 1) % THEME_CYCLE.length];
      applyTheme(next);
      toast(`界面主题已切换为「${THEME_LABEL[next]}」`);
    });

    document.querySelectorAll(".tab").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));
    $("banner-action").addEventListener("click", () => switchTab("system"));

    $("btn-refresh").addEventListener("click", () => refreshState(false));
    $("btn-save-top").addEventListener("click", saveConfig);
    $("btn-save-bar").addEventListener("click", saveConfig);
    $("btn-discard").addEventListener("click", () => {
      if (state.latest) {
        state.draftConfig = deepClone(state.latest.config);
        setDirty(false);
        syncDraftToForm();
        toast("已放弃未保存更改");
      }
    });

    const toggleBoost = () => {
      const active = !!(state.latest && state.latest.status && state.latest.status.fan_boost_active);
      if (active) sendAction({ action: "fan_boost_stop" }, "已停止临时全速");
      else sendAction({ action: "fan_boost", seconds: 30 }, "已触发风扇临时全速 30 秒");
    };
    $("act-toggle-leds").addEventListener("click", () => sendAction({ action: "toggle_leds" }, "已发送切灯指令"));
    $("chassis-pwr").addEventListener("click", () => sendAction({ action: "toggle_leds" }, "已发送切灯指令"));
    $("act-test-breath").addEventListener("click", () => sendAction({ action: "test_breath", seconds: 6 }, "已触发 6 秒呼吸灯预览"));
    $("act-stop-locate").addEventListener("click", () => sendAction({ action: "locate_disk", slot: null }, "已停止定位闪烁"));
    $("act-stop-ledtest").addEventListener("click", () => sendAction({ action: "led_test", target: "stop" }, "已停止指示灯自检"));
    $("btn-ledtest-stop").addEventListener("click", () => sendAction({ action: "led_test", target: "stop" }, "已停止指示灯自检"));
    $("btn-alert-goto").addEventListener("click", () => switchTab("alerts"));
    $("btn-alert-clear-top").addEventListener("click", () => sendAction({ action: "clear_all_alerts" }, "已确认并清除所有锁存告警"));
    $("btn-jw-clear").addEventListener("click", () => sendAction({ action: "clear_all_alerts" }, "已确认并清除所有锁存告警"));
    document.querySelectorAll("button[data-jwtest]").forEach((btn) => {
      btn.addEventListener("click", () => sendAction({ action: "test_journal_alert", category: btn.dataset.jwtest }, `已触发「${btn.textContent}」演练 (10s)`));
    });
    document.querySelectorAll("button[data-fntest]").forEach((btn) => {
      btn.addEventListener("click", () => sendAction({ action: "test_fnos_alert", category: btn.dataset.fntest }, `已触发飞牛事件演练 (10s)`));
    });
    $("act-fan-boost").addEventListener("click", toggleBoost);
    $("act-fan-boost-tab").addEventListener("click", toggleBoost);
    $("act-fan-calibrate").addEventListener("click", () => {
      if (!window.confirm("即将执行约 25 秒的 PWM–RPM 扫描（100→0），期间会短暂停转风扇，结束后自动恢复温控。确定开始？")) return;
      sendAction({ action: "fan_calibrate" }, "已开始 PWM–RPM 实机标定");
    });
    $("btn-fan-cal-stop").addEventListener("click", () => sendAction({ action: "fan_calibrate_stop" }, "正在取消标定..."));
    $("btn-apply-cal-rec").addEventListener("click", () => {
      const rec = parseInt($("btn-apply-cal-rec").dataset.rec, 10);
      if (!rec || !state.draftConfig) return;
      $("fan-min-pwm").value = rec;
      state.draftConfig.fan.min_pwm = rec;
      setDirty(true);
      readFormIntoDraft();
      toast(`已填入推荐下限 PWM ${rec}，请点击「保存」生效`, "ok");
    });

    document.querySelectorAll("#fan-mode-seg .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll("#fan-mode-seg .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
        setDirty(true);
        readFormIntoDraft();
      });
    });
    const syncManualPwm = (src, dst) => {
      $(src).addEventListener("input", () => {
        $(dst).value = $(src).value;
        setDirty(true);
        readFormIntoDraft();
      });
    };
    syncManualPwm("fan-manual-range", "fan-manual-pwm");
    syncManualPwm("fan-manual-pwm", "fan-manual-range");

    $("btn-boot-clear").addEventListener("click", () => sendAction({ action: "clear_bootnext" }, "已发送清除 BootNext 指令"));
    $("boot-entries-tbody").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-boot-num]");
      if (!btn) return;
      const num = btn.dataset.bootNum;
      const label = btn.dataset.bootLabel;
      const doReboot = btn.dataset.bootReboot === "1";
      if (doReboot && !window.confirm(`确定设定下次启动为「${label}」(Boot${num}) 并立即重启 NAS？`)) return;
      sendAction({ action: "set_bootnext", boot_num: num, reboot: doReboot }, doReboot ? `正在重启进入 ${label}...` : `已设定下次启动 ${label}`);
    });

    // 5-Bay click -> toggle drawer
    $("x1-bays").addEventListener("click", (e) => {
      const card = e.target.closest(".bay-slot");
      if (!card) return;
      const slot = parseInt(card.dataset.slot, 10);
      state.selectedSlot = (state.selectedSlot === slot) ? null : slot;
      document.querySelectorAll(".bay-slot").forEach((c) => c.classList.toggle("selected", parseInt(c.dataset.slot, 10) === state.selectedSlot));
      renderBayDrawer((state.latest && state.latest.status) || {});
    });

    // LED self-test duration & matrix
    document.querySelectorAll("#led-test-dur .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ledTestDuration = parseInt(btn.dataset.dur, 10) || 5;
        document.querySelectorAll("#led-test-dur .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      });
    });
    document.querySelectorAll("button[data-ledtest]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.ledtest;
        const sec = state.ledTestDuration;
        sendAction({ action: "led_test", target, seconds: sec }, `自检「${btn.textContent}」(${sec}s)`);
      });
    });

    // Generic dirty tracking on inputs
    const watchIds = [
      "nm-enabled", "nm-start", "nm-end", "nm-keep-alerts",
      "sb-enabled", "sb-all-breath", "sb-poll",
      "al-enabled", "al-hold-mode", "al-sec-lan", "al-countdown", "al-vbat",
      "fan-enabled", "fan-allow-zero", "fan-min-pwm", "fan-fallback-pwm", "fan-hyst", "fan-samples", "fan-poll",
      "pe-base-w", "pe-awake-w", "pe-sleep-w", "pe-price",
      "ps-enabled", "ps-off-time", "ps-wake-time",
      "bz-overheat", "bz-cpu-c", "bz-hdd-c", "bz-quiet-night", "bz-crit-night", "bz-raid", "bz-reset", "bz-locate", "bz-poweroff", "bz-startup",
      "jw-enabled", "jw-storage", "jw-oom", "jw-svc", "jw-ssh", "jw-beep", "jw-ssh-beep", "jw-ssh-thr",
      "fn-enabled", "fn-storage", "fn-app", "fn-login", "fn-cpu", "fn-beep", "fn-login-thr", "fn-poll",
      "btn-pwr-short", "btn-pwr-debounce", "btn-pwr-long", "btn-pwr-dbl-act", "btn-pwr-dbl-win", "btn-rst-long",
    ];
    watchIds.forEach((id) => {
      $(id).addEventListener("input", () => { setDirty(true); readFormIntoDraft(); });
      $(id).addEventListener("change", () => {
        setDirty(true);
        readFormIntoDraft();
        if (id === "fan-allow-zero") { renderCurveTable("hdd"); renderCurveTable("cpu"); }
      });
    });

    document.querySelectorAll("#ps-weekdays .wd-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const activeCount = document.querySelectorAll("#ps-weekdays .wd-btn.active").length;
        if (btn.classList.contains("active") && activeCount <= 1) {
          toast("至少保留一天生效", "err");
          return;
        }
        btn.classList.toggle("active");
        setDirty(true);
        readFormIntoDraft();
      });
    });

    $("act-test-wakealarm").addEventListener("click", () => sendAction({ action: "test_wakealarm" }, "已发送测试 +120s 闹钟指令"));
    $("act-arm-next-wake").addEventListener("click", () => sendAction({ action: "arm_next_wakealarm" }, "已发送挂载下次开机闹钟指令"));
    $("act-clear-wakealarm").addEventListener("click", () => sendAction({ action: "clear_wakealarm" }, "已清除 wakealarm 闹钟"));
    $("act-poweroff-now").addEventListener("click", () => {
      if (!window.confirm("确定立即安全关机？（若已启用定时开关机，会自动挂载下次唤醒时间）")) return;
      sendAction({ action: "poweroff_now", arm_next: true }, "正在安全关机...");
    });

    document.querySelectorAll("button[data-beep]").forEach((btn) => {
      btn.addEventListener("click", () => sendAction({ action: "beep", preset: btn.dataset.beep }, `已触发试响：${btn.textContent}`));
    });
    $("bz-freq-range").addEventListener("input", () => {
      $("bz-freq-val").textContent = `${$("bz-freq-range").value} Hz`;
    });
    $("btn-beep-custom").addEventListener("click", () => {
      const f = parseInt($("bz-freq-range").value, 10) || 1200;
      sendAction({ action: "beep", freq_hz: f, duration_ms: 180 }, `已触发自定义试响：${f} Hz`);
    });

    $("wol-tbody").addEventListener("click", (e) => {
      const macEl = e.target.closest(".mac-copy");
      if (macEl && macEl.dataset.mac) copyText(macEl.dataset.mac, `已复制 MAC: ${macEl.dataset.mac}`);
    });

    const syncHb = (srcId, dstId) => {
      $(srcId).addEventListener("input", () => {
        $(dstId).value = $(srcId).value;
        const p = Math.max(0.5, parseFloat($("sb-period").value) || 2.5);
        if (parseFloat($("sb-on").value) >= p) {
          const capped = Math.max(0.1, +(p - 0.1).toFixed(1));
          $("sb-on").value = capped;
          $("sb-on-range").value = capped;
        }
        updateHeartbeatPreview();
        setDirty(true);
        readFormIntoDraft();
      });
    };
    syncHb("sb-period-range", "sb-period");
    syncHb("sb-period", "sb-period-range");
    syncHb("sb-on-range", "sb-on");
    syncHb("sb-on", "sb-on-range");

    document.querySelectorAll("button[data-hb]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const [p, on] = btn.dataset.hb.split(",").map(Number);
        $("sb-period").value = p;
        $("sb-period-range").value = p;
        $("sb-on").value = on;
        $("sb-on-range").value = on;
        updateHeartbeatPreview();
        setDirty(true);
        readFormIntoDraft();
      });
    });

    document.querySelectorAll("button[data-fan-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = FAN_PRESETS[btn.dataset.fanPreset];
        if (!p || !state.draftConfig) return;
        state.draftConfig.fan.allow_zero_rpm = !!p.allow_zero_rpm;
        state.draftConfig.fan.min_pwm = p.min_pwm;
        state.draftConfig.fan.fallback_pwm = p.fallback_pwm;
        state.draftConfig.fan.hysteresis_c = p.hysteresis_c;
        state.draftConfig.fan.hdd_curve = deepClone(p.hdd_curve);
        state.draftConfig.fan.cpu_curve = deepClone(p.cpu_curve);
        setDirty(true);
        syncDraftToForm();
        toast(`已套用「${btn.textContent}」预设，请点击保存生效`);
      });
    });

    ["hdd", "cpu"].forEach((kind) => {
      $(`add-${kind}-point`).addEventListener("click", () => {
        const pts = state.draftConfig.fan[`${kind}_curve`];
        if (pts.length >= 12) { toast("每条曲线最多 12 个节点", "err"); return; }
        const last = pts[pts.length - 1];
        pts.push([Math.min(100, last[0] + 4), Math.min(255, last[1] + 20)]);
        setDirty(true);
        renderCurveTable(kind);
        renderCurveChart();
      });

      $(`${kind}-curve-tbody`).addEventListener("input", (e) => {
        const inp = e.target;
        if (!inp.matches("input[data-kind]")) return;
        const idx = parseInt(inp.dataset.idx, 10);
        const col = parseInt(inp.dataset.col, 10);
        const val = col === 0
          ? clampNum(inp.value, 0, 100, 40)
          : clampNum(inp.value, state.draftConfig.fan.allow_zero_rpm ? 0 : MIN_NONZERO_PWM, 255, 100);
        state.draftConfig.fan[`${kind}_curve`][idx][col] = Math.round(val);
        if (col === 1) inp.closest("tr").children[2].textContent = `${Math.round((val / 255) * 100)}%`;
        setDirty(true);
        renderCurveChart();
      });

      $(`${kind}-curve-tbody`).addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-del-kind]");
        if (!btn) return;
        const idx = parseInt(btn.dataset.delIdx, 10);
        const pts = state.draftConfig.fan[`${kind}_curve`];
        if (pts.length <= 2) return;
        pts.splice(idx, 1);
        setDirty(true);
        renderCurveTable(kind);
        renderCurveChart();
      });
    });

    $("copy-log-cmd").addEventListener("click", () => copyText($("log-cmd").textContent, "日志查看命令已复制"));
    $("copy-install-cmd").addEventListener("click", () => copyText($("install-cmd").textContent, "修复命令已复制"));
    $("copy-uninstall-cmd").addEventListener("click", () => copyText($("uninstall-cmd").textContent, "卸载命令已复制"));

    // zram management controls (independent instant actions, not tied to global config dirty bar)
    ["zram-enabled", "zram-size-mb", "zram-algo", "zram-swappiness"].forEach((id) => {
      $(id).addEventListener("input", () => { state.zramFormDirty = true; });
      $(id).addEventListener("change", () => { state.zramFormDirty = true; });
    });
    document.querySelectorAll("button[data-zram-size]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("zram-size-mb").value = btn.dataset.zramSize;
        state.zramFormDirty = true;
      });
    });
    $("btn-zram-swappiness").addEventListener("click", async () => {
      const sw = Math.round(clampNum($("zram-swappiness").value, 0, 200, 100));
      $("zram-swappiness").value = sw;
      state.zramFormDirty = false;
      await sendAction({ action: "zram_set_swappiness", swappiness: sw }, `已发送 swappiness=${sw} 应用指令`);
    });
    $("btn-zram-apply").addEventListener("click", async () => {
      const z = (state.latest && state.latest.status && state.latest.status.zram) || {};
      const enabled = $("zram-enabled").checked;
      const sizeMb = Math.round(clampNum($("zram-size-mb").value, 256, 4096, 1024));
      const algo = $("zram-algo").value || "lz4";
      const sw = Math.round(clampNum($("zram-swappiness").value, 0, 200, 100));
      $("zram-size-mb").value = sizeMb;
      $("zram-swappiness").value = sw;

      const curSize = Math.round(Number(z.disksize_mb || 0));
      const needsSwapoff = !!z.active && (!enabled || sizeMb !== curSize || algo !== z.algo);
      if (needsSwapoff) {
        const margin = z.safety_margin_mb || 128;
        const tip = enabled
          ? `将临时 swapoff 并重建 zram0 为 ${sizeMb} MiB / ${algo}（需物理可用内存 > 已用 + ${margin} MiB）。确定继续？`
          : `将停用并取消开机自启 zram0（需物理可用内存 > 已用 + ${margin} MiB）。确定继续？`;
        if (!window.confirm(tip)) return;
      }
      state.zramFormDirty = false;
      await sendAction({ action: "zram_apply", enabled, size_mb: sizeMb, algo, swappiness: sw }, "已提交 zram 配置，请等待执行器安全应用...");
      setTimeout(() => refreshState(false), 2200);
    });

    // Interactive SVG tooltips
    const trendWrap = $("trend-chart-wrap");
    const trendTip = $("trend-tooltip");
    trendWrap.addEventListener("mousemove", (e) => {
      const hist = (state.latest && state.latest.status && state.latest.status.history) || [];
      if (!hist.length) return;
      const rect = trendWrap.getBoundingClientRect();
      const xView = ((e.clientX - rect.left) / rect.width) * 640;
      const padL = 38, padR = 40, iw = 640 - padL - padR;
      const ratio = Math.max(0, Math.min(1, (xView - padL) / iw));
      const idx = hist.length <= 1 ? 0 : Math.round(ratio * (hist.length - 1));
      const pt = hist[idx];
      const lineX = hist.length <= 1 ? padL + iw / 2 : padL + (idx / (hist.length - 1)) * iw;
      const hl = $("trend-hover-line");
      if (hl) { hl.setAttribute("x1", lineX.toFixed(1)); hl.setAttribute("x2", lineX.toFixed(1)); hl.setAttribute("visibility", "visible"); }
      trendTip.textContent = `${pt.t}  CPU ${pt.cpu ?? "—"}°C  HDD ${pt.hdd ?? "—"}°C  PWM ${pt.pwm ?? "—"}  RPM ${pt.rpm ?? "—"}`;
      trendTip.classList.remove("hidden");
      const tipLeft = (e.clientX - rect.left) > rect.width * 0.55 ? 10 : Math.min(rect.width - 260, (e.clientX - rect.left) + 12);
      trendTip.style.left = `${Math.max(8, tipLeft)}px`;
    });
    trendWrap.addEventListener("mouseleave", () => {
      trendTip.classList.add("hidden");
      const hl = $("trend-hover-line");
      if (hl) hl.setAttribute("visibility", "hidden");
    });

    const curveWrap = $("curve-chart-wrap");
    const curveTip = $("curve-tooltip");
    curveWrap.addEventListener("mousemove", (e) => {
      if (!state.draftConfig) return;
      const rect = curveWrap.getBoundingClientRect();
      const xView = ((e.clientX - rect.left) / rect.width) * 760;
      const padL = 44, padR = 20, iw = 760 - padL - padR;
      const ratio = Math.max(0, Math.min(1, (xView - padL) / iw));
      const temp = Math.round(20 + ratio * 70);
      const fan = state.draftConfig.fan;
      const pH = evalCurve(temp, fan.hdd_curve);
      const pC = evalCurve(temp, fan.cpu_curve);
      const eff = Math.max(fan.min_pwm, pH, pC);
      const lineX = padL + ratio * iw;
      const hl = $("curve-hover-line");
      if (hl) { hl.setAttribute("x1", lineX.toFixed(1)); hl.setAttribute("x2", lineX.toFixed(1)); hl.setAttribute("visibility", "visible"); }
      curveTip.textContent = `${temp}°C  HDD→${pH}  CPU→${pC}  生效 ${eff} (${Math.round((eff / 255) * 100)}%)`;
      curveTip.classList.remove("hidden");
      const tipLeft = (e.clientX - rect.left) > rect.width * 0.55 ? 10 : Math.min(rect.width - 265, (e.clientX - rect.left) + 12);
      curveTip.style.left = `${Math.max(8, tipLeft)}px`;
    });
    curveWrap.addEventListener("mouseleave", () => {
      curveTip.classList.add("hidden");
      const hl = $("curve-hover-line");
      if (hl) hl.setAttribute("visibility", "hidden");
    });

    // Export / Import / Reset
    $("btn-export-cfg").addEventListener("click", () => {
      readFormIntoDraft();
      const blob = new Blob([JSON.stringify(state.draftConfig, null, 2) + "\n"], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "lenovo-x1-hw-config.json";
      a.click();
      URL.revokeObjectURL(url);
      toast("已导出配置文件", "ok");
    });

    $("file-import-cfg").addEventListener("change", async (e) => {
      const file = e.target.files && e.target.files[0];
      e.target.value = "";
      if (!file) return;
      try {
        const obj = JSON.parse(await file.text());
        const res = await apiPost("config", obj);
        state.draftConfig = deepClone(res.config);
        if (state.latest) state.latest.config = deepClone(res.config);
        setDirty(false);
        syncDraftToForm();
        toast("配置导入成功并已保存", "ok");
      } catch (err) {
        toast(`导入失败: ${err.message}`, "err");
      }
    });

    $("btn-reset-defaults").addEventListener("click", async () => {
      if (!window.confirm("确定恢复所有默认配置并立即保存？")) return;
      try {
        const res = await apiPost("reset-defaults", {});
        state.draftConfig = deepClone(res.config);
        if (state.latest) state.latest.config = deepClone(res.config);
        setDirty(false);
        syncDraftToForm();
        toast("已恢复默认配置", "ok");
      } catch (err) {
        toast(`恢复失败: ${err.message}`, "err");
      }
    });
  }

  bindEvents();
  refreshState(true);
  state.pollTimer = setInterval(() => refreshState(false), 3000);
  state.chassisHbTimer = setInterval(() => {
    if (!state.sleepingLedSlots.length || !state.latest) return;
    const st = state.latest.status || {};
    if (st.led_test_target) return;
    const sb = (state.latest.config && state.latest.config.standby) || {};
    const period = Math.max(0.5, sb.disk_heartbeat_period_sec || 2.5);
    const onSec = Math.max(0.1, Math.min(period - 0.1, sb.disk_heartbeat_on_sec || 2.0));
    const lit = ((Date.now() / 1000) % period) < onSec;
    state.sleepingLedSlots.forEach((slot) => {
      const led = $(`led-disk-${slot}`);
      if (led) led.className = lit ? "hw-led white" : "hw-led off";
    });
  }, 100);
})();
