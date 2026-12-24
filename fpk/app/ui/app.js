(() => {
  "use strict";

  const FAN_PRESETS = {
    zero: {
      allow_zero_rpm: true,
      min_pwm: 0,
      fallback_pwm: 100,
      hysteresis_c: 3.0,
      hdd_curve: [[34, 0], [38, 65], [44, 100], [50, 150], [55, 200], [58, 255]],
      cpu_curve: [[48, 0], [54, 65], [60, 110], [68, 150], [76, 200], [82, 255]],
    },
    quiet: {
      allow_zero_rpm: false,
      min_pwm: 60,
      fallback_pwm: 100,
      hysteresis_c: 2.5,
      hdd_curve: [[34, 60], [45, 95], [48, 120], [52, 160], [56, 210], [60, 255]],
      cpu_curve: [[48, 60], [58, 95], [64, 120], [72, 160], [78, 210], [84, 255]],
    },
    balanced: {
      allow_zero_rpm: false,
      min_pwm: 65,
      fallback_pwm: 100,
      hysteresis_c: 2.0,
      hdd_curve: [[32, 65], [44, 100], [45, 110], [50, 150], [55, 200], [58, 255]],
      cpu_curve: [[45, 65], [54, 100], [55, 110], [65, 150], [75, 200], [82, 255]],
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

  const state = {
    latest: null,
    draftConfig: null,
    dirty: false,
    pollTimer: null,
    hbPreviewTimer: null,
    chassisHbTimer: null,
    sleepingLedSlots: [],
    activeTab: "overview",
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
    }, 3000);
  }

  async function apiGet(path) {
    const res = await fetch(`./api/${path}`, { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function apiPost(path, body) {
    const res = await fetch(`./api/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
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
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === name);
    });
    document.querySelectorAll(".tab-panel").forEach((sec) => {
      sec.classList.toggle("active", sec.id === `tab-${name}`);
    });
    if (name === "fan") renderCurveChart();
    if (name === "overview") renderTrendChart();
  }

  function copyText(text, okMsg = "已复制到剪贴板") {
    if (!text) return;
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(
        () => toast(okMsg, "ok"),
        () => fallbackCopy(text, okMsg)
      );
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

  function updateHeartbeatPreview() {
    const period = Math.max(0.5, Math.min(10, parseFloat($("sb-period").value) || 2.5));
    let onSec = Math.max(0.1, Math.min(period - 0.1, parseFloat($("sb-on").value) || 2.0));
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
    $("fan-min-label").textContent = cfg.fan.allow_zero_rpm ? "最低 PWM (0 或 50–255)" : "最低 PWM (50–255)";
    $("fan-min-pwm").value = cfg.fan.min_pwm;
    $("fan-fallback-pwm").value = cfg.fan.fallback_pwm;
    $("fan-hyst").value = cfg.fan.hysteresis_c;
    $("fan-samples").value = cfg.fan.cpu_avg_samples;
    $("fan-poll").value = cfg.fan.poll_interval_sec;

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

    const bz = cfg.buzzer || { overheat_enabled: false, cpu_alarm_c: 88, hdd_alarm_c: 55, startup_beep: false };
    $("bz-overheat").checked = !!bz.overheat_enabled;
    $("bz-cpu-c").value = bz.cpu_alarm_c ?? 88;
    $("bz-hdd-c").value = bz.hdd_alarm_c ?? 55;
    $("bz-startup").checked = !!bz.startup_beep;

    $("btn-pwr-short").value = cfg.buttons.power_short_max_sec;
    $("btn-pwr-debounce").value = cfg.buttons.power_debounce_sec;
    $("btn-pwr-long").value = cfg.buttons.power_long_sec;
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
    $("fan-min-label").textContent = cfg.fan.allow_zero_rpm ? "最低 PWM (0 或 50–255)" : "最低 PWM (50–255)";
    const rawMin = Math.round(clampNum($("fan-min-pwm").value, 0, 255, 65));
    cfg.fan.min_pwm = (cfg.fan.allow_zero_rpm && rawMin < 50) ? 0 : Math.max(50, Math.min(255, rawMin));
    cfg.fan.fallback_pwm = Math.round(clampNum($("fan-fallback-pwm").value, 80, 255, 100));
    cfg.fan.hysteresis_c = clampNum($("fan-hyst").value, 0, 10, 2.0);
    cfg.fan.cpu_avg_samples = Math.round(clampNum($("fan-samples").value, 1, 10, 3));
    cfg.fan.poll_interval_sec = clampNum($("fan-poll").value, 3, 60, 10);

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

    cfg.buzzer = cfg.buzzer || {};
    cfg.buzzer.overheat_enabled = $("bz-overheat").checked;
    cfg.buzzer.cpu_alarm_c = Math.round(clampNum($("bz-cpu-c").value, 60, 98, 88));
    cfg.buzzer.hdd_alarm_c = Math.round(clampNum($("bz-hdd-c").value, 40, 70, 55));
    cfg.buzzer.startup_beep = $("bz-startup").checked;

    cfg.buttons.power_short_max_sec = clampNum($("btn-pwr-short").value, 0.3, 2.0, 1.5);
    cfg.buttons.power_debounce_sec = clampNum($("btn-pwr-debounce").value, 0.5, 5.0, 1.8);
    cfg.buttons.power_long_sec = clampNum($("btn-pwr-long").value, 1.8, 3.5, 2.5);
    cfg.buttons.reset_long_sec = clampNum($("btn-rst-long").value, 2.0, 15.0, 5.0);

    updateNightBadge();
    renderCurveChart();
  }

  function clampNum(v, lo, hi, fallback) {
    const n = parseFloat(v);
    if (Number.isNaN(n)) return fallback;
    return Math.max(lo, Math.min(hi, n));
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
    const minP = state.draftConfig.fan.allow_zero_rpm ? 0 : 50;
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

  function renderCurveChart() {
    const svg = $("curve-svg");
    if (!state.draftConfig) return;
    const W = 760, H = 280;
    const pad = { l: 48, r: 22, t: 20, b: 36 };
    const iw = W - pad.l - pad.r;
    const ih = H - pad.t - pad.b;

    const minT = 20, maxT = 90;
    const sx = (t) => pad.l + ((Math.max(minT, Math.min(maxT, t)) - minT) / (maxT - minT)) * iw;
    const sy = (p) => pad.t + ih - (Math.max(0, Math.min(255, p)) / 255) * ih;

    let out = "";
    // grid lines
    for (let p = 0; p <= 255; p += 51) {
      const y = sy(p).toFixed(1);
      out += `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="rgba(148,163,184,0.12)" stroke-width="1"/>`;
      out += `<text x="${pad.l - 8}" y="${+y + 4}" text-anchor="end" fill="#64748b" font-size="11" font-family="monospace">${p}</text>`;
    }
    for (let t = 20; t <= 90; t += 10) {
      const x = sx(t).toFixed(1);
      out += `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="rgba(148,163,184,0.08)" stroke-width="1"/>`;
      out += `<text x="${x}" y="${H - 12}" text-anchor="middle" fill="#64748b" font-size="11" font-family="monospace">${t}°C</text>`;
    }

    const fan = state.draftConfig.fan;
    // min & fallback lines
    const yMin = sy(fan.min_pwm).toFixed(1);
    const yFb = sy(fan.fallback_pwm).toFixed(1);
    out += `<line x1="${pad.l}" y1="${yMin}" x2="${W - pad.r}" y2="${yMin}" stroke="rgba(148,163,184,0.4)" stroke-dasharray="4 4"/>`;
    out += `<text x="${W - pad.r - 4}" y="${+yMin - 4}" text-anchor="end" fill="#94a3b8" font-size="10">min ${fan.min_pwm}</text>`;
    out += `<line x1="${pad.l}" y1="${yFb}" x2="${W - pad.r}" y2="${yFb}" stroke="rgba(245,158,11,0.4)" stroke-dasharray="4 4"/>`;
    out += `<text x="${W - pad.r - 4}" y="${+yFb - 4}" text-anchor="end" fill="#fbbf24" font-size="10">fallback ${fan.fallback_pwm}</text>`;

    const drawLine = (pts, color) => {
      const sorted = [...pts].sort((a, b) => a[0] - b[0]);
      const full = [[minT, sorted[0][1]], ...sorted, [maxT, sorted[sorted.length - 1][1]]];
      const d = full.map((p, i) => `${i === 0 ? "M" : "L"}${sx(p[0]).toFixed(1)},${sy(p[1]).toFixed(1)}`).join(" ");
      out += `<path d="${d}" fill="none" stroke="${color}" stroke-width="2.5" stroke-linejoin="round"/>`;
      sorted.forEach((p) => {
        out += `<circle cx="${sx(p[0]).toFixed(1)}" cy="${sy(p[1]).toFixed(1)}" r="4" fill="#0e1520" stroke="${color}" stroke-width="2"/>`;
      });
    };

    drawLine(fan.hdd_curve, "#fb923c");
    drawLine(fan.cpu_curve, "#38bdf8");

    // Live markers & readout
    const st = (state.latest && state.latest.status) || {};
    let pHdd = 0, pCpu = 0;
    if (st.hdd_max_c != null) {
      pHdd = evalCurve(st.hdd_max_c, fan.hdd_curve);
      const x = sx(st.hdd_max_c).toFixed(1);
      const y = sy(Math.max(fan.min_pwm, pHdd)).toFixed(1);
      out += `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="rgba(251,146,60,0.45)" stroke-dasharray="3 3"/>`;
      out += `<circle cx="${x}" cy="${y}" r="5.5" fill="#fb923c"/>`;
    }
    if (st.cpu_avg_c != null) {
      pCpu = evalCurve(st.cpu_avg_c, fan.cpu_curve);
      const x = sx(st.cpu_avg_c).toFixed(1);
      const y = sy(Math.max(fan.min_pwm, pCpu)).toFixed(1);
      out += `<line x1="${x}" y1="${pad.t}" x2="${x}" y2="${H - pad.b}" stroke="rgba(56,189,248,0.45)" stroke-dasharray="3 3"/>`;
      out += `<circle cx="${x}" cy="${y}" r="5.5" fill="#38bdf8"/>`;
    }
    out += `<line id="curve-hover-line" x1="0" y1="${pad.t}" x2="0" y2="${H - pad.b}" stroke="rgba(226,232,240,0.35)" stroke-width="1" stroke-dasharray="2 3" visibility="hidden"/>`;
    svg.innerHTML = out;

    const targetEl = $("curve-live-target");
    if (st.it87_conflict) targetEl.textContent = "已让权给内核 it87 模块（曲线预览仅供参考）";
    else if (st.fan_boost_active) targetEl.textContent = "临时全速吹风中：PWM 255";
    else if (st.fan_sensor_fallback) targetEl.textContent = `传感器异常兜底：PWM ${fan.fallback_pwm}`;
    else if (st.hdd_max_c != null || st.cpu_avg_c != null) {
      const eff = Math.max(fan.min_pwm, pHdd, pCpu);
      let driver = `最低转速`;
      if (pHdd >= pCpu && pHdd >= fan.min_pwm && st.hdd_max_c != null) driver = `HDD ${st.hdd_max_c}°C`;
      else if (pCpu >= pHdd && pCpu >= fan.min_pwm && st.cpu_avg_c != null) driver = `CPU ${st.cpu_avg_c}°C`;
      targetEl.textContent = `当前曲线目标：PWM ${eff}（${Math.round((eff / 255) * 100)}%，由 ${driver} 主导）`;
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
    $("history-meta").textContent = `最近 ${hist.length} 个采样点（${hist[0].t} → ${hist[hist.length - 1].t}）`;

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
      out += `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="rgba(148,163,184,0.1)"/>`;
      out += `<text x="${pad.l - 6}" y="${+y + 4}" text-anchor="end" fill="#64748b" font-size="10" font-family="monospace">${tLabel}°</text>`;
      out += `<text x="${W - pad.r + 6}" y="${+y + 4}" text-anchor="start" fill="#7c6f9f" font-size="10" font-family="monospace">${pLabel}</text>`;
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

    linePath("pwm", syP, "#a78bfa", true);
    linePath("hdd", syT, "#fb923c", false);
    linePath("cpu", syT, "#38bdf8", false);

    // x-axis start/mid/end
    const idxs = hist.length > 2 ? [0, Math.floor(hist.length / 2), hist.length - 1] : [0];
    idxs.forEach((i) => {
      out += `<text x="${sx(i).toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="#64748b" font-size="10" font-family="monospace">${escapeHtml(hist[i].t.slice(0, 5))}</text>`;
    });
    out += `<line id="trend-hover-line" x1="0" y1="${pad.t}" x2="0" y2="${H - pad.b}" stroke="rgba(226,232,240,0.35)" stroke-width="1" stroke-dasharray="2 3" visibility="hidden"/>`;

    svg.innerHTML = out;
  }

  function renderStatus() {
    const data = state.latest;
    if (!data) return;
    const st = data.status || {};
    const cfg = data.config || {};

    $("app-version").textContent = `v${data.app_version || "1.1.0"}`;
    $("install-cmd").textContent = data.install_cmd || "";
    $("uninstall-cmd").textContent = data.uninstall_cmd || "";
    $("footer-info").textContent = `联想 X1 硬件助手 v${data.app_version || "1.1.0"} · 仅适配 GeminiLake + IT8613E · 零外部依赖`;
    $("footer-priv").textContent = data.api_dropped_priv
      ? `Web API 已降权 (${data.api_user || "nobody"}) · 仅监听 127.0.0.1`
      : `Web API (${data.api_user || "user"}) · 仅监听 127.0.0.1`;

    // Executor pill & banner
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
      $("banner-desc").textContent = "若刚完成安装请稍候几秒；否则请前往「按键与系统 → 高级运维与排错」检查服务日志或重新修复。";
      banner.classList.remove("hidden");
    } else if (data.executor_outdated) {
      pill.className = "status-pill pill-warn";
      pillText.textContent = `需更新 (v${data.executor_version || "?"})`;
      deployPill.className = "status-pill pill-warn";
      deployPill.textContent = `旧版 v${data.executor_version || "?"}`;
      banner.className = "banner";
      $("banner-title").textContent = "检测到执行器版本落后于界面";
      $("banner-desc").textContent = `当前执行器 v${data.executor_version || "?"}，建议在应用中心重新覆盖升级至 v${data.app_version}（或在高级运维中执行修复命令）。`;
      banner.classList.remove("hidden");
    } else if (st.it87_conflict) {
      pill.className = "status-pill pill-warn";
      pillText.textContent = `运行中 · it87 让权`;
      deployPill.className = "status-pill pill-warn";
      deployPill.textContent = `v${data.executor_version}（风扇已让权）`;
      banner.className = "banner";
      $("banner-title").textContent = "检测到内核 it87 模块已加载";
      $("banner-desc").textContent = "为避免端口冲突，已自动停用 EC 风扇直控；前面板指示灯与按键功能仍正常工作。";
      banner.classList.remove("hidden");
    } else {
      pill.className = "status-pill pill-ok";
      pillText.textContent = `运行中 · v${data.executor_version}`;
      deployPill.className = "status-pill pill-ok";
      deployPill.textContent = `自动托管 · v${data.executor_version}`;
      banner.classList.add("hidden");
    }

    // Apply heartbeat CSS vars
    const sb = cfg.standby || {};
    const hbPeriod = sb.disk_heartbeat_period_sec || 2.5;
    const hbOn = sb.disk_heartbeat_on_sec || 2.0;
    document.documentElement.style.setProperty("--hb-period", `${hbPeriod}s`);
    document.documentElement.style.setProperty("--hb-pct", `${Math.min(95, Math.max(5, Math.round((hbOn / hbPeriod) * 100)))}%`);

    // Front Panel LEDs
    const ledsOn = !!st.leds_enabled;
    const keepAlerts = !!(cfg.night_mode && cfg.night_mode.keep_alerts);
    const locSlot = st.locate_slot || null;
    const brPreview = !!st.breath_preview_active;

    $("act-stop-locate").classList.toggle("hidden", !locSlot);
    $("act-fan-boost").textContent = st.fan_boost_active ? "停止全速" : "风扇全速 30s";

    // STATUS LED
    const statusLed = $("led-status");
    const statusSub = $("led-status-sub");
    if (brPreview || (ledsOn && st.status_led_mode === "breath")) {
      statusLed.className = "led-bulb breath";
      statusSub.textContent = brPreview ? "预览呼吸" : "呼吸中";
    } else if (ledsOn && st.status_led_mode === "on") {
      statusLed.className = "led-bulb white";
      statusSub.textContent = "正常";
    } else {
      statusLed.className = "led-bulb off";
      statusSub.textContent = st.executor_active ? (ledsOn ? "熄灭" : "夜间/关") : "—";
    }

    // LAN LED
    const lanLed = $("led-lan");
    const lanSub = $("led-lan-sub");
    if (!st.executor_active) {
      lanLed.className = "led-bulb off";
      lanSub.textContent = "—";
    } else if (st.lan_ok) {
      lanLed.className = ledsOn ? "led-bulb white" : "led-bulb off";
      lanSub.textContent = ledsOn ? "已连接" : "已连接(灭)";
    } else if (ledsOn || keepAlerts) {
      lanLed.className = "led-bulb blue blink-slow";
      lanSub.textContent = "断开";
    } else {
      lanLed.className = "led-bulb off";
      lanSub.textContent = "断开(灭)";
    }

    // Disk LEDs & Table
    const diskStates = st.disk_states || {};
    const disksMeta = st.disks || {};
    const tbody = $("disk-tbody");
    tbody.innerHTML = "";
    state.sleepingLedSlots = [];

    for (let slot = 1; slot <= 5; slot++) {
      const ds = diskStates[String(slot)] || "absent";
      const dm = disksMeta[String(slot)] || { slot, state: ds };
      const led = $(`led-disk-${slot}`);
      const sub = $(`led-disk-sub-${slot}`);

      if (locSlot === slot) {
        led.className = "led-bulb orange blink-fast";
        sub.textContent = "定位中";
      } else if (!st.executor_active) {
        led.className = "led-bulb off";
        sub.textContent = "—";
      } else if (ds === "warn") {
        led.className = (ledsOn || keepAlerts) ? "led-bulb orange blink-slow" : "led-bulb off";
        sub.textContent = "告警";
      } else if (ds === "sleep") {
        if (ledsOn) {
          state.sleepingLedSlots.push(slot);
          const phase = (Date.now() / 1000) % hbPeriod;
          led.className = phase < hbOn ? "led-bulb white" : "led-bulb off";
        } else {
          led.className = "led-bulb off";
        }
        sub.textContent = ledsOn ? "休眠" : "休眠(灭)";
      } else if (ds === "ok") {
        led.className = ledsOn ? "led-bulb white" : "led-bulb off";
        sub.textContent = dm.dev || "在线";
      } else {
        led.className = "led-bulb off";
        sub.textContent = "空槽";
      }

      const tr = document.createElement("tr");
      let badge = '<span class="status-pill pill-muted">空槽</span>';
      if (locSlot === slot) badge = '<span class="status-pill pill-warn">定位闪烁</span>';
      else if (ds === "ok") badge = '<span class="status-pill pill-ok">在线</span>';
      else if (ds === "sleep") badge = '<span class="status-pill pill-info">休眠中</span>';
      else if (ds === "warn") badge = '<span class="status-pill pill-danger">告警/无分区</span>';

      const sizeText = dm.size_gb != null ? (dm.size_gb >= 1000 ? `${(dm.size_gb / 1000).toFixed(2)} TB` : `${dm.size_gb} GB`) : "—";
      const typeText = ds === "absent" ? "—" : (dm.is_hdd ? "HDD" : "SSD");
      const tempText = ds === "sleep" ? "休眠" : (dm.temp_c != null ? `${dm.temp_c}°C` : "—");
      const btnText = locSlot === slot ? "停止定位" : "定位 10s";
      const btnCls = locSlot === slot ? "btn btn-xs btn-warning" : "btn btn-xs btn-secondary";

      tr.innerHTML = `
        <td><strong>DISK${slot}</strong><div class="muted">${SLOT_HINT[slot]}</div></td>
        <td class="mono">${dm.dev ? `/dev/${escapeHtml(dm.dev)}` : "—"}</td>
        <td>${escapeHtml(dm.model || "—")}</td>
        <td class="mono">${sizeText}</td>
        <td>${typeText}</td>
        <td class="mono">${tempText}</td>
        <td>${badge}</td>
        <td class="text-right"><button class="${btnCls}" data-locate="${slot}" ${!st.executor_active ? "disabled" : ""}>${btnText}</button></td>
      `;
      tbody.appendChild(tr);
    }

    // KPIs
    $("kpi-cpu").textContent = st.cpu_c != null ? `${st.cpu_c}°C` : "—";
    const freqTxt = st.cpu_freq_mhz != null ? ` · ${st.cpu_freq_mhz} MHz` : "";
    $("kpi-cpu-sub").textContent = (st.cpu_avg_c != null ? `滑动平均 ${st.cpu_avg_c}°C` : "实时采样") + freqTxt;

    if (st.all_hdds_asleep) {
      $("kpi-hdd").textContent = "休眠";
      $("kpi-hdd-sub").textContent = "所有机械盘均处于 standby";
    } else if (st.hdd_max_c != null) {
      $("kpi-hdd").textContent = `${st.hdd_max_c}°C`;
      $("kpi-hdd-sub").textContent = `休眠盘: ${(st.sleeping_disks || []).length} 块（不唤醒）`;
    } else {
      $("kpi-hdd").textContent = "—";
      $("kpi-hdd-sub").textContent = "等待 drivetemp 传感器";
    }

    const pwm = st.fan_pwm;
    $("kpi-fan").textContent = pwm != null ? `${pwm} / 255` : "—";
    $("kpi-fan-bar").style.width = pwm != null ? `${Math.round((pwm / 255) * 100)}%` : "0%";
    const rpms = st.fan_rpms || [];
    $("kpi-fan-sub").textContent = rpms.length >= 2
      ? `左 ${rpms[0]} / 右 ${rpms[1]} RPM`
      : (rpms.length ? `RPM: ${rpms.join(" / ")}` : (st.it87_conflict ? "已让权给 it87 内核模块" : "暂无转速读数"));

    // Mode summary + Package Power
    const modeParts = [];
    if (!st.executor_active) modeParts.push("未接管");
    else if (st.in_night_schedule && !ledsOn) modeParts.push("夜间熄灯");
    else if (!ledsOn) modeParts.push("手动熄灯");
    else if (st.all_hdds_asleep) modeParts.push("全盘休眠呼吸");
    else modeParts.push("日间常亮");

    const rapl = st.rapl || {};
    $("kpi-mode").textContent = rapl.package_w != null ? `${modeParts[0]} · ${rapl.package_w.toFixed(1)}W` : modeParts.join(" · ");
    $("kpi-mode-sub").textContent = st.updated_at ? `更新于 ${st.updated_at.replace("T", " ")}` : "暂无上报";

    // Extended Sensor & Standby Diagnostic Strip
    const v = st.voltages || {};
    const sd = st.standby_diag || {};
    const chips = [];
    const chip = (label, val, cls = "") => `<div class="sensor-chip ${cls}"><span>${label}</span><strong>${val}</strong></div>`;
    if (v.avcc3_v != null) chips.push(chip("AVCC3", `${v.avcc3_v.toFixed(2)}V`));
    if (v.vsb3_v != null) chips.push(chip("3VSB", `${v.vsb3_v.toFixed(2)}V`));
    if (v.vbat_v != null) chips.push(chip("CMOS 电池", `${v.vbat_v.toFixed(2)}V${v.vbat_low ? " 偏低" : ""}`, v.vbat_low ? "danger" : ""));
    if (rapl.core_w != null) chips.push(chip("核心功耗", `${rapl.core_w.toFixed(2)}W`));
    if (rapl.uncore_w != null) chips.push(chip("核显", `${rapl.uncore_w.toFixed(2)}W`));
    if (rapl.dram_w != null) chips.push(chip("内存", `${rapl.dram_w.toFixed(2)}W`));
    if (sd.hdd_idle_sec != null) {
      const idleMin = Math.floor(sd.hdd_idle_sec / 60);
      const thr = sd.disk_idle_min != null ? ` / 阈值 ${sd.disk_idle_min}分` : "";
      chips.push(chip("HDD 静默", `${idleMin}分${thr}`, st.all_hdds_asleep ? "" : (sd.xunlei_running ? "warn" : "")));
    }
    $("sensor-strip").innerHTML = chips.join("") || '<span class="muted">等待传感器采样...</span>';
    $("xunlei-warning").classList.toggle("hidden", !sd.xunlei_running);

    // Power & WOL Tab
    const rtc = st.rtc || {};
    $("rtc-irq-pill").className = rtc.alarm_irq ? "status-pill pill-ok" : "status-pill pill-muted";
    $("rtc-irq-pill").textContent = rtc.alarm_irq ? "已挂唤醒闹钟" : "未挂闹钟";
    $("rtc-meta-grid").innerHTML = `
      <div class="hw-meta-item"><span>当前 RTC (UTC)</span><strong>${escapeHtml(rtc.rtc_utc || "—")}</strong></div>
      <div class="hw-meta-item"><span>RTC 电池状态</span><strong>${escapeHtml(rtc.batt_status || "—")}</strong></div>
      <div class="hw-meta-item"><span>已挂闹钟 (UTC)</span><strong>${rtc.alarm_irq ? escapeHtml(`${rtc.alrm_date} ${rtc.alrm_time}`) : "无"}</strong></div>
      <div class="hw-meta-item"><span>下次计划开机</span><strong>${escapeHtml(st.next_wake_at || "—")}</strong></div>
    `;

    const wolBody = $("wol-tbody");
    const wols = st.wol || [];
    wolBody.innerHTML = wols.length ? wols.map((w) => `
      <tr>
        <td class="mono"><strong>${escapeHtml(w.iface)}</strong></td>
        <td class="mono"><span class="mac-copy" data-mac="${escapeHtml(w.mac)}" title="点击复制 MAC">${escapeHtml(w.mac || "—")}</span></td>
        <td>${w.carrier ? '<span class="status-pill pill-ok">已连接</span>' : '<span class="status-pill pill-muted">未插线</span>'}</td>
        <td class="mono">${escapeHtml(w.wol || "—")}</td>
        <td class="mono">${escapeHtml(w.wakeup || "—")}</td>
      </tr>
    `).join("") : '<tr><td colspan="5" class="muted">暂无有线网口信息</td></tr>';
    $("panel-mode-desc").textContent = st.executor_active
      ? `当前灯光: ${ledsOn ? "开启" : "关闭"} · 夜间时段: ${st.in_night_schedule ? "是" : "否"} · 点击任意盘位灯珠可快速定位闪烁 10 秒`
      : "未检测到运行中的硬件执行器，部署后此处将实时同步前面板物理灯状态";

    // Fan flags
    const flags = [];
    if (st.it87_conflict) flags.push('<span class="status-pill pill-warn">检测到 it87 内核模块，风扇控制已自动让权</span>');
    if (st.fan_sensor_fallback) flags.push('<span class="status-pill pill-danger">温度传感器异常，已切入安全兜底转速</span>');
    if (st.fan_stall_boost) flags.push('<span class="status-pill pill-danger">风扇停转告警，正在强制拉升转速</span>');
    if (st.fan_boost_active) flags.push('<span class="status-pill pill-info">临时全速吹风中 (PWM 255)</span>');
    if (!flags.length && st.executor_active) {
      flags.push(st.fan_control_active
        ? '<span class="status-pill pill-ok">EC 风扇温控正常运行</span>'
        : '<span class="status-pill pill-muted">风扇温控已关闭</span>');
    }
    $("fan-flags").innerHTML = flags.join("");

    // Hardware meta & environment badges
    const dmi = st.dmi || {};
    $("btn-hw-info").textContent = st.power_dev ? `电源: ${st.power_dev} · Reset GPIO${st.reset_gpio ?? "—"}` : "等待检测";
    const mkBadge = (ok, label, clsOk = "pill-ok", clsNo = "pill-warn") =>
      `<span class="status-pill ${ok ? clsOk : clsNo}"><span class="dot"></span>${escapeHtml(label)}</span>`;
    $("sys-env-badges").innerHTML = [
      mkBadge(data.managed_mode, "安装即用（免 SSH）", "pill-info", "pill-muted"),
      mkBadge(data.api_dropped_priv, `API 降权: ${data.api_user || "nobody"}`, "pill-ok", "pill-warn"),
      mkBadge(!!dmi.product_name, dmi.product_name ? `${dmi.product_name} · BIOS ${dmi.bios_version || "?"}` : "DMI 未知"),
      mkBadge(st.chip_id === "0x8613", st.chip_id ? `SuperIO ${st.chip_id}` : "SuperIO 未知"),
      mkBadge(st.gpio_base0 != null, st.gpio_base0 != null ? `GPIO base ${st.gpio_base0}` : "GPIO 缺失"),
      mkBadge(!!st.pcspkr_dev, st.pcspkr_dev ? `蜂鸣器 ${st.pcspkr_dev}` : "蜂鸣器未加载"),
      mkBadge(st.drivetemp_loaded, st.drivetemp_loaded ? "drivetemp 已加载" : "drivetemp 未加载"),
      mkBadge(st.has_hdparm, st.has_hdparm ? "hdparm 可用" : "hdparm 缺失"),
      mkBadge(st.has_nmcli, st.has_nmcli ? "nmcli 可用" : "nmcli 缺失"),
      mkBadge(st.has_ethtool, st.has_ethtool ? "ethtool 可用" : "ethtool 缺失"),
    ].join("");
    $("hw-meta-grid").innerHTML = `
      <div class="hw-meta-item"><span>执行器运行时长</span><strong>${formatUptime(st.uptime_sec)}</strong></div>
      <div class="hw-meta-item"><span>启动时间</span><strong>${escapeHtml((st.started_at || "—").replace("T", " "))}</strong></div>
      <div class="hw-meta-item"><span>状态源</span><strong>${escapeHtml(data.status_source || "无")}</strong></div>
      <div class="hw-meta-item"><span>数据目录</span><strong>${escapeHtml(data.data_dir || "—")}</strong></div>
      <div class="hw-meta-item"><span>电源按键节点</span><strong>${escapeHtml(st.power_dev || "—")}</strong></div>
      <div class="hw-meta-item"><span>Reset GPIO 编号</span><strong>${st.reset_gpio != null ? `gpio${st.reset_gpio}` : "—"}</strong></div>
    `;

    // Events
    const evList = $("event-list");
    const evs = (st.events || []).slice().reverse();
    if (!evs.length) {
      evList.innerHTML = '<li class="event-empty">暂无事件记录</li>';
    } else {
      evList.innerHTML = evs.map((e) => `
        <li>
          <span class="event-time">${escapeHtml(e.time || "")}</span>
          <span>${escapeHtml(e.msg || "")}</span>
        </li>
      `).join("");
    }

    if (state.activeTab === "overview") renderTrendChart();
    if (state.activeTab === "fan") renderCurveChart();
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
      setTimeout(() => refreshState(false), 700);
    } catch (err) {
      toast(`操作失败: ${err.message}`, "err");
    }
  }

  function bindEvents() {
    // Tabs
    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
    $("banner-action").addEventListener("click", () => switchTab("system"));

    // Header & Save bar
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

    // Quick actions
    $("act-toggle-leds").addEventListener("click", () => sendAction({ action: "toggle_leds" }, "已发送切灯指令"));
    $("chassis-pwr").addEventListener("click", () => sendAction({ action: "toggle_leds" }, "已发送切灯指令"));
    $("act-test-breath").addEventListener("click", () => sendAction({ action: "test_breath", seconds: 6 }, "已触发 6 秒呼吸灯预览"));
    $("act-stop-locate").addEventListener("click", () => sendAction({ action: "locate_disk", slot: null }, "已停止定位闪烁"));
    $("act-fan-boost").addEventListener("click", () => {
      const active = !!(state.latest && state.latest.status && state.latest.status.fan_boost_active);
      if (active) sendAction({ action: "fan_boost_stop" }, "已停止临时全速");
      else sendAction({ action: "fan_boost", seconds: 30 }, "已触发风扇临时全速 30 秒");
    });

    // Clickable chassis disk LEDs
    document.querySelectorAll(".led-item.clickable").forEach((el) => {
      el.addEventListener("click", () => {
        const slot = parseInt(el.dataset.slot, 10);
        const curLoc = state.latest && state.latest.status && state.latest.status.locate_slot;
        if (curLoc === slot) sendAction({ action: "locate_disk", slot: null }, `已停止定位 DISK${slot}`);
        else sendAction({ action: "locate_disk", slot, seconds: 10 }, `正在定位闪烁 DISK${slot}（10s）`);
      });
    });

    // Disk table locate button delegation
    $("disk-tbody").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-locate]");
      if (!btn) return;
      const slot = parseInt(btn.dataset.locate, 10);
      const curLoc = state.latest && state.latest.status && state.latest.status.locate_slot;
      if (curLoc === slot) sendAction({ action: "locate_disk", slot: null }, `已停止定位 DISK${slot}`);
      else sendAction({ action: "locate_disk", slot, seconds: 10 }, `正在定位闪烁 DISK${slot}（10s）`);
    });

    // Generic dirty tracking on inputs
    const watchIds = [
      "nm-enabled", "nm-start", "nm-end", "nm-keep-alerts",
      "sb-enabled", "sb-all-breath", "sb-poll",
      "fan-enabled", "fan-allow-zero", "fan-min-pwm", "fan-fallback-pwm", "fan-hyst", "fan-samples", "fan-poll",
      "ps-enabled", "ps-off-time", "ps-wake-time",
      "bz-overheat", "bz-cpu-c", "bz-hdd-c", "bz-startup",
      "btn-pwr-short", "btn-pwr-debounce", "btn-pwr-long", "btn-rst-long",
    ];
    watchIds.forEach((id) => {
      $(id).addEventListener("input", () => { setDirty(true); readFormIntoDraft(); });
      $(id).addEventListener("change", () => {
        setDirty(true);
        readFormIntoDraft();
        if (id === "fan-allow-zero") { renderCurveTable("hdd"); renderCurveTable("cpu"); }
      });
    });

    // Weekday toggle buttons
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

    // Power & Buzzer actions
    $("act-test-wakealarm").addEventListener("click", () => sendAction({ action: "test_wakealarm" }, "已发送测试 +120s 闹钟指令"));
    $("act-arm-next-wake").addEventListener("click", () => sendAction({ action: "arm_next_wakealarm" }, "已发送挂载下次开机闹钟指令"));
    $("act-clear-wakealarm").addEventListener("click", () => sendAction({ action: "clear_wakealarm" }, "已清除 wakealarm 闹钟"));
    $("act-poweroff-now").addEventListener("click", () => {
      if (!window.confirm("确定立即安全关机？（若已启用定时开关机，会自动挂载下次唤醒时间）")) return;
      sendAction({ action: "poweroff_now", arm_next: true }, "正在安全关机...");
    });
    document.querySelectorAll("button[data-beep]").forEach((btn) => {
      btn.addEventListener("click", () => sendAction({ action: "beep", preset: btn.dataset.beep }, `已触发蜂鸣器试响：${btn.textContent}`));
    });
    $("wol-tbody").addEventListener("click", (e) => {
      const macEl = e.target.closest(".mac-copy");
      if (macEl && macEl.dataset.mac) copyText(macEl.dataset.mac, `已复制 MAC: ${macEl.dataset.mac}`);
    });

    // Heartbeat sliders sync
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

    // Heartbeat presets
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

    // Fan presets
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

    // Curve tables add/edit/delete
    ["hdd", "cpu"].forEach((kind) => {
      $(`add-${kind}-point`).addEventListener("click", () => {
        const pts = state.draftConfig.fan[`${kind}_curve`];
        if (pts.length >= 12) {
          toast("每条曲线最多 12 个节点", "err");
          return;
        }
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
          : clampNum(inp.value, state.draftConfig.fan.allow_zero_rpm ? 0 : 50, 255, 100);
        state.draftConfig.fan[`${kind}_curve`][idx][col] = Math.round(val);
        if (col === 1) {
          inp.closest("tr").children[2].textContent = `${Math.round((val / 255) * 100)}%`;
        }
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

    // Copy maintenance commands
    $("copy-log-cmd").addEventListener("click", () => copyText($("log-cmd").textContent, "日志查看命令已复制"));
    $("copy-install-cmd").addEventListener("click", () => copyText($("install-cmd").textContent, "修复命令已复制"));
    $("copy-uninstall-cmd").addEventListener("click", () => copyText($("uninstall-cmd").textContent, "卸载命令已复制"));

    // Interactive SVG tooltips
    const bindChartTooltips = () => {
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
        const tipLeft = (e.clientX - rect.left) > rect.width * 0.55 ? 12 : Math.min(rect.width - 260, (e.clientX - rect.left) + 12);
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
        const padL = 48, padR = 22, iw = 760 - padL - padR;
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
        const tipLeft = (e.clientX - rect.left) > rect.width * 0.55 ? 12 : Math.min(rect.width - 270, (e.clientX - rect.left) + 12);
        curveTip.style.left = `${Math.max(8, tipLeft)}px`;
      });
      curveWrap.addEventListener("mouseleave", () => {
        curveTip.classList.add("hidden");
        const hl = $("curve-hover-line");
        if (hl) hl.setAttribute("visibility", "hidden");
      });
    };
    bindChartTooltips();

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
        const text = await file.text();
        const obj = JSON.parse(text);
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
    const sb = (state.latest.config && state.latest.config.standby) || {};
    const period = Math.max(0.5, sb.disk_heartbeat_period_sec || 2.5);
    const onSec = Math.max(0.1, Math.min(period - 0.1, sb.disk_heartbeat_on_sec || 2.0));
    const lit = ((Date.now() / 1000) % period) < onSec;
    state.sleepingLedSlots.forEach((slot) => {
      const led = $(`led-disk-${slot}`);
      if (led) led.className = lit ? "led-bulb white" : "led-bulb off";
    });
  }, 100);
})();
