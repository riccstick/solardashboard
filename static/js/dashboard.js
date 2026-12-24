const MIN_ACTIVE_POWER_W = 15;
const dashboardVersion = document.body.dataset.dashboardVersion;
const controlHeaders = { "X-Dashboard-Config": dashboardVersion };
const modeButtons = new Map(Array.from(document.querySelectorAll("#wattpilot-toggle button"),
    button => [button.value, button]));
const vehicleLabel = document.getElementById("polestar-card").dataset.label || "Vehicle";
const chargerLabel = document.getElementById("wattpilot-energy-card").dataset.label || "Charger";
const heatingLabel = document.getElementById("viessmann-card").dataset.label || "Heating";
const PREHEAT_DELAY_MS = 5000;
const PREHEAT_MAX_LAG_MS = 1000;
const PREHEAT_REQUEST_TIMEOUT_MS = 40000;
const PREHEAT_ACTIVE_MESSAGES = {
    starting: "Preheat starting…",
    running: "Preheat running",
    stopping: "Stopping preheat…",
    stop_unconfirmed: `Stop not confirmed · check the ${vehicleLabel} app`,
    unconfirmed: `Preheat unconfirmed · check the ${vehicleLabel} app`,
};
const FLOW_KINDS = ["solar", "grid", "battery", "house", "car"];
const FLOW_CARD_GAP = 8;
let hasFlowLayout = false;

const energyCells = document.querySelectorAll(".energy-table [data-energy-field]");
const chargeLimitButtons = document.querySelectorAll("#polestar-limit button");
const toggleShortcuts = new Map();

let latestViessmann;
let hasPowerReadings = false;
let hasEnergyTotals = false;
let nextDataPoll = 0;
let lastHandledDataPoll = 0;
let latestWattpilot;
let wattpilotInFlight = false;
let wattpilotRefreshAfter = 0;
let wattpilotModeError = null;
let chargeLimitInFlight = false;
let chargeLimitRefreshAfter = 0;
let chargeLimitError = null;
let reportedLimit = null;
let preheatReady = false;
let preheatStopAllowed = false;
let preheatRunId = null;
let preheatVerificationRequired = false;
let preheatInFlight = null;
let preheatServerPending = false;
let preheatChecking = null;
let preheatCountdown = null;
let preheatState = null;
let preheatReplyMessage = "";
let preheatInstanceId = null;
const retiredPreheatInstances = new Set();
let lastPreheatRevision = 0;
let preheatRecoveryPoll = 0;

function setText(id, value) {
    const element = document.getElementById(id);
    if (element.textContent !== value) element.textContent = value;
}

function optionalNumber(value) {
    if (value === null || value === undefined || value === "") return null;
    const result = Number(value);
    return Number.isFinite(result) ? result : null;
}

function numberFromPower(value) {
    if (typeof value === "number") return Number.isFinite(value) ? value : 0;
    if (typeof value !== "string") return 0;

    const parsed = Number.parseFloat(value);
    if (!Number.isFinite(parsed)) return 0;
    return /kW/i.test(value) ? parsed * 1000 : parsed;
}

function powerFromData(data, key) {
    return numberFromPower(data[`${key}_w`] ?? data[key]);
}

function formatDisplayPower(power) {
    const magnitude = Math.abs(power);
    if (magnitude < MIN_ACTIVE_POWER_W) return "0 W";
    if (magnitude >= 1000) return `${(magnitude / 1000).toFixed(2)} kW`;
    return `${Math.round(magnitude)} W`;
}

function formatEnergy(value) {
    const energy = optionalNumber(value);
    return energy === null ? "-- kWh" : `${energy.toFixed(2)} kWh`;
}

function setEnergyStatus(stale) {
    setText("energy-totals-status", !stale ? ""
        : hasEnergyTotals ? "Showing last available totals" : "Energy history unavailable");
}

function renderEnergyTotals(data) {
    hasEnergyTotals = false;
    for (const cell of energyCells) {
        const { energyPeriod, energyField, energyDigits } = cell.dataset;
        const number = optionalNumber(data[energyPeriod]?.[energyField]);
        if (number !== null) hasEnergyTotals = true;
        const text = number === null ? "—" : number.toFixed(Number(energyDigits));
        if (cell.textContent !== text) cell.textContent = text;
    }
    if (data.history_paused && !data.stale && !data.history_stale) {
        setText("energy-totals-status", "Recording paused · incomplete power readings");
    } else {
        setEnergyStatus(data.history_stale || data.stale);
    }
}

function renderWattpilotMode() {
    const connected = latestWattpilot?.connected;
    const mode = connected ? latestWattpilot.mode : null;
    const pending = wattpilotInFlight || latestWattpilot?.mode_pending;
    const showLabel = connected && !modeButtons.has(mode);
    const toggle = document.getElementById("wattpilot-toggle");
    toggle.hidden = !modeButtons.size || Boolean(showLabel);
    toggle.title = connected && !latestWattpilot.mode_allowed ? "Mode changes require the local dashboard" : "";
    document.getElementById("wattpilot-mode-label").hidden = !showLabel;
    setText("wattpilot-mode-label", mode || "Unknown");
    const canSwitch = connected && latestWattpilot.mode_allowed && !showLabel && !pending;
    for (const [option, button] of modeButtons) {
        button.title = toggle.title || (button.shortcut ? `Keyboard shortcut: ${button.shortcut}` : option);
        button.setAttribute("aria-pressed", mode === option);
        button.disabled = !canSwitch || mode === option;
    }
    setText("wattpilot-mode-status", !connected ? "" : pending ? "Switching…" : wattpilotModeError?.message ?? "");
}

async function switchWattpilotMode(mode) {
    if (!modeButtons.has(mode) || modeButtons.get(mode).disabled) return;
    wattpilotInFlight = true;
    wattpilotModeError = null;
    renderWattpilotMode();
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 10000);
    try {
        const response = await fetch("/charger/mode", {
            method: "POST",
            headers: { ...controlHeaders, "Content-Type": "application/json" },
            body: JSON.stringify({ mode }),
            signal: controller.signal,
        });
        // A conflict is transient. The next poll reports pending changes or a read-only mode.
        // A 503 means nothing was sent. Live telemetry already shows charger availability.
        if (!response.ok && response.status !== 409 && response.status !== 503) {
            const message = (await response.json()).message || "Mode not confirmed";
            wattpilotModeError = { target: mode, message };
        }
    } catch {
        wattpilotModeError = { target: mode, message: "Mode not confirmed" };
    } finally {
        window.clearTimeout(timer);
        // Only a poll started after the command can re-enable the toggle.
        wattpilotRefreshAfter = nextDataPoll;
        updateData();
    }
}

function updateWattpilot(wattpilot, poll) {
    const wattpilotConfigured = Boolean(wattpilot?.configured);
    const wattpilotConnected = wattpilotConfigured && wattpilot.connected;
    const wattpilotPower = numberFromPower(wattpilot?.power_w);
    const charging = wattpilotConnected && wattpilot.status === "Charging"
        && wattpilotPower >= MIN_ACTIVE_POWER_W;
    document.getElementById("wattpilot-energy-card").hidden = !wattpilotConfigured;
    if (poll > wattpilotRefreshAfter) {
        if (wattpilotConnected && wattpilot.mode === wattpilotModeError?.target) {
            wattpilotModeError = null;
        }
        if (wattpilotRefreshAfter) {
            wattpilotInFlight = false;
            wattpilotRefreshAfter = 0;
        }
        latestWattpilot = wattpilotConfigured ? wattpilot : null;
        renderWattpilotMode();
    }
    if (wattpilotConfigured) {
        setText("wattpilot-status", wattpilotConnected
            ? wattpilot.status || "Connected" : `${chargerLabel} unavailable`);
        setText("wattpilot-energy-today", formatEnergy(wattpilot.energy_today_kwh));
        setText("wattpilot-energy-7d", formatEnergy(wattpilot.energy_7d_kwh));
    }
    return charging ? wattpilotPower : 0;
}

function disableChargeLimitButtons() {
    for (const button of chargeLimitButtons) button.disabled = true;
}

function updateChargeLimit(polestar, poll) {
    if (poll <= chargeLimitRefreshAfter) return;
    const level = polestar?.connected ? polestar.charge_limit : null;
    const valid = Number.isInteger(level) && level > 0 && level <= 100;
    const requested = polestar?.charge_limit_requested;
    if (valid && (level === chargeLimitError?.target || level !== reportedLimit)) chargeLimitError = null;
    reportedLimit = valid ? level : null;
    document.getElementById("polestar-limit").hidden = !polestar?.connected || !chargeLimitButtons.length;
    const disabled = !valid || !polestar.charge_limit_allowed || polestar.verification_required
        || polestar.charge_limit_pending || chargeLimitInFlight;
    let matched = false;
    for (const button of chargeLimitButtons) {
        const active = Number(button.value) === reportedLimit;
        button.setAttribute("aria-pressed", String(active));
        button.disabled = disabled || active;
        if (active) matched = true;
    }
    // Display out-of-range car settings (e.g. 85%) without offering them as choices.
    setText("polestar-limit-other", !polestar?.connected || matched || (!valid && !chargeLimitButtons.length)
        ? "" : valid ? `Limit ${level}%` : "Limit —");
    const message = chargeLimitInFlight ? "Setting limit…"
        : polestar?.charge_limit_pending ? `Waiting for ${requested}%…`
        : chargeLimitError?.message ?? (requested ? `${requested}% not confirmed` : "");
    setText("polestar-limit-status", polestar?.connected ? message : "");
}

async function setChargeLimit(button) {
    const level = Number(button.value);
    if (button.disabled || level === reportedLimit) return;
    chargeLimitInFlight = true;
    chargeLimitError = null;
    disableChargeLimitButtons();
    setText("polestar-limit-status", "Setting limit…");
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 35000);
    try {
        const response = await fetch("/vehicle/charge-limit", {
            method: "POST",
            headers: { ...controlHeaders, "Content-Type": "application/json" },
            body: JSON.stringify({ level }),
            signal: controller.signal,
        });
        if (!response.ok) {
            chargeLimitError = { target: level, message: (await response.json()).message || "Limit not confirmed" };
        }
    } catch {
        chargeLimitError = { target: level, message: "Limit not confirmed" };
    } finally {
        window.clearTimeout(timer);
        chargeLimitInFlight = false;
        chargeLimitRefreshAfter = nextDataPoll;
        updateData();
    }
}

function updatePolestar(polestar, poll) {
    const polestarConfigured = Boolean(polestar?.configured);
    document.getElementById("polestar-card").hidden = !polestarConfigured;
    if (polestarConfigured) {
        const soc = polestar.connected ? optionalNumber(polestar.soc) : null;
        const range = polestar.connected ? optionalNumber(polestar.range_km) : null;
        document.getElementById("polestar-readout").hidden = soc === null && range === null;
        document.getElementById("polestar-card-soc").hidden = soc === null;
        document.getElementById("polestar-card-range").hidden = range === null;
        if (soc !== null) setText("polestar-card-soc", `${soc.toFixed(0)}%`);
        if (range !== null) setText("polestar-card-range", `${range.toFixed(0)} km`);

        let status = `${vehicleLabel} data unavailable`;
        if (polestar.verification_required) {
            status = document.getElementById("polestar-card").dataset.verification;
        } else if (polestar.connected) {
            status = polestar.charging_status || "Connected";
        }
        setText("polestar-card-status", status);
    }
    updateChargeLimit(polestar, poll);
    updatePreheatControl(polestar, poll);
}

function updatePreheatControl(polestar, poll) {
    const allowed = Boolean(polestar?.configured && polestar.preheat_allowed);
    const versioned = hasPreheatVersion(polestar);
    if (versioned && !applyPreheatSnapshot(polestar, poll, true)) return;
    preheatReady = allowed && versioned;
    preheatStopAllowed = polestar?.stop_preheat_allowed === true;
    document.getElementById("polestar-preheat-button").hidden = !allowed;
    refreshPreheatControl();
}

function refreshPreheatControl() {
    if (preheatCountdown && !countdownStillValid(preheatCountdown)) cancelPolestarPreheat();
    else renderPreheatButton();
}

function countdownStillValid(countdown) {
    return canPreheat() && countdown.runId === preheatRunId;
}

function canStopPreheat() {
    return preheatStopAllowed && preheatState === "running" && Boolean(preheatRunId);
}

function preheatBusy() {
    return Object.hasOwn(PREHEAT_ACTIVE_MESSAGES, preheatState);
}

function canPreheat() {
    return preheatReady && !preheatVerificationRequired && !preheatInFlight
        && !preheatServerPending && !preheatChecking && (!preheatBusy() || canStopPreheat());
}

function hasPreheatVersion(snapshot) {
    return typeof snapshot?.preheat_instance_id === "string" && snapshot.preheat_instance_id.length > 0
        && Number.isSafeInteger(snapshot.preheat_revision) && snapshot.preheat_revision > 0;
}

function applyPreheatSnapshot(snapshot, poll, allowInstanceChange = false) {
    if (!hasPreheatVersion(snapshot)) return false;
    const { preheat_instance_id: instanceId, preheat_revision: revision } = snapshot;
    if (instanceId !== preheatInstanceId) {
        // Only a current poll can establish a new server instance.
        if (!allowInstanceChange || retiredPreheatInstances.has(instanceId)) return false;
        if (preheatInstanceId !== null) {
            retiredPreheatInstances.add(preheatInstanceId);
            cancelPolestarPreheat();
        }
        preheatInstanceId = instanceId;
        lastPreheatRevision = 0;
        preheatReplyMessage = "";
    }
    if (revision <= lastPreheatRevision) return false;
    lastPreheatRevision = revision;
    preheatVerificationRequired = snapshot.verification_required === true;

    const pending = snapshot.preheat_pending === true;
    // A fresh HTTP response can still contain the idle reading from before dispatch.
    const reconcile = preheatChecking && poll > preheatRecoveryPoll && snapshot.preheat_pending === false;
    const state = snapshot.preheat_state ?? (reconcile ? "unknown" : null);
    const runId = state === "running" && typeof snapshot.preheat_run_id === "string"
        ? snapshot.preheat_run_id : null;
    if (state !== preheatState || pending !== preheatServerPending || runId !== preheatRunId) {
        preheatReplyMessage = "";
    }
    preheatState = state;
    preheatRunId = runId;
    preheatServerPending = pending;
    if (reconcile) preheatChecking = null;
    return true;
}

function preheatStatusMessage() {
    if (preheatChecking === "stop") return "Stop not confirmed · checking status…";
    if (canStopPreheat()) {
        if (preheatInFlight === "stop" || preheatServerPending) return "Requesting stop…";
        if (preheatReplyMessage) return preheatReplyMessage;
    }
    if (preheatBusy()) return PREHEAT_ACTIVE_MESSAGES[preheatState];
    if (preheatChecking) return "Preheat not confirmed · checking status…";
    if (preheatInFlight || preheatServerPending) return "Requesting preheat…";
    if (preheatCountdown) return "";
    return preheatReplyMessage || (preheatState === "unknown" ? "Preheat status unavailable" : "");
}

function renderPreheatButton() {
    const id = "polestar-preheat-button";
    const button = document.getElementById(id);
    const label = canStopPreheat() || ["stopping", "stop_unconfirmed"].includes(preheatState) ? "Stop" : "Preheat";
    setText(id, preheatCountdown ? `Cancel · ${preheatCountdown.seconds}s` : label);
    button.disabled = !canPreheat();
    button.setAttribute("aria-keyshortcuts", preheatCountdown ? "Escape" : "H");
    button.title = preheatCountdown ? "Keyboard shortcut: Esc" : "Keyboard shortcut: H";
    setText("polestar-preheat-status", preheatStatusMessage());
}

function cancelPolestarPreheat() {
    if (!preheatCountdown) return false;
    window.clearTimeout(preheatCountdown.timer);
    preheatCountdown = null;
    renderPreheatButton();
    setText("polestar-preheat-announcement", "");
    return true;
}

function queuePolestarPreheat() {
    if (!canPreheat() || preheatCountdown || document.hidden) return false;
    const countdown = {
        runId: preheatRunId,
        deadline: performance.now() + PREHEAT_DELAY_MS,
        expiresAt: Date.now() + PREHEAT_DELAY_MS + PREHEAT_MAX_LAG_MS,
        timer: null,
    };
    preheatCountdown = countdown;
    preheatReplyMessage = "";
    setText("polestar-preheat-announcement", countdown.runId
        ? "Stop preheat in five seconds. Press Esc to cancel."
        : "Preheat in five seconds. Press Esc to cancel.");

    function tick() {
        if (preheatCountdown !== countdown) return;
        const remaining = countdown.deadline - performance.now();
        if (!countdownStillValid(countdown)
            || document.hidden || Date.now() > countdown.expiresAt || remaining < -PREHEAT_MAX_LAG_MS) {
            cancelPolestarPreheat();
            return;
        }
        if (remaining <= 0) {
            preheatCountdown = null;
            return requestPolestarPreheat(countdown.runId);
        }
        countdown.seconds = Math.ceil(remaining / 1000);
        renderPreheatButton();
        countdown.timer = window.setTimeout(tick, remaining - (countdown.seconds - 1) * 1000);
    }

    tick();
    return true;
}

function bindDeviceToggles() {
    function bind(button, key, action) {
        button.addEventListener("click", action);
        if (!key || key === "H" || toggleShortcuts.has(key)) return;
        button.shortcut = key;
        button.setAttribute("aria-keyshortcuts", key);
        toggleShortcuts.set(key, button);
    }

    for (const button of chargeLimitButtons) {
        const key = button.value === "100" ? "0" : /^[1-9]0$/.test(button.value) ? button.value[0] : null;
        bind(button, key, () => setChargeLimit(button));
        button.title = (key ? `Keyboard shortcut: ${key} · ` : "") + document.getElementById("polestar-limit").title;
    }
    for (const [mode, button] of modeButtons) {
        bind(button, mode[0].toUpperCase(), () => switchWattpilotMode(mode));
    }
}

function handleDashboardShortcut(event) {
    if (event.defaultPrevented || event.repeat || event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.target?.isContentEditable
        || event.target?.closest?.("input, textarea, select, [role='textbox'], [role='combobox']")) return;

    if (event.key === "Escape") {
        if (!event.shiftKey && cancelPolestarPreheat()) event.preventDefault();
    } else if (/^h$/i.test(event.key)) {
        if (queuePolestarPreheat()) event.preventDefault();
    } else {
        const button = toggleShortcuts.get(event.key.toUpperCase());
        if (!button || document.hidden || button.disabled || button.closest("[hidden]")) return;
        event.preventDefault();
        button.click();
    }
}

function cancelPreheatIfHidden() {
    if (document.hidden) cancelPolestarPreheat();
}

function togglePolestarPreheat() {
    if (!cancelPolestarPreheat()) queuePolestarPreheat();
}

async function requestPolestarPreheat(runId) {
    const stop = Boolean(runId);
    setText("polestar-preheat-announcement", "");
    preheatInFlight = stop ? "stop" : "start";
    renderPreheatButton();
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), PREHEAT_REQUEST_TIMEOUT_MS);
    try {
        const response = await fetch(stop ? "/vehicle/preheat/stop" : "/vehicle/preheat", {
            headers: stop ? { ...controlHeaders, "X-Preheat-Run": runId } : controlHeaders,
            method: "POST", cache: "no-store", mode: "same-origin", redirect: "error",
            signal: controller.signal,
        });
        const result = await response.json();
        if (typeof result.message !== "string" || !result.message) throw new Error("Missing preheat status");
        const hasSnapshot = Object.hasOwn(result, "preheat_state");
        if (hasSnapshot && result.preheat_instance_id !== preheatInstanceId
            && !retiredPreheatInstances.has(result.preheat_instance_id)) {
            throw new Error("Preheat server changed; refresh status");
        }
        // An older /data response must not re-enable a newly started run.
        // The same server order also stops a delayed POST from undoing a newer poll.
        const current = !hasSnapshot || applyPreheatSnapshot(result);
        if (current && !preheatServerPending && (stop ? canStopPreheat() : !preheatBusy())) {
            preheatReplyMessage = result.message;
        }
    } catch {
        // A missing reply does not tell us whether the command reached the car.
        preheatChecking = preheatInFlight;
        preheatRecoveryPoll = nextDataPoll;
    } finally {
        window.clearTimeout(timeout);
        preheatInFlight = null;
        renderPreheatButton();
        if (preheatChecking) void updateData();
    }
}

function heatPumpActivity(viessmann) {
    if (viessmann.connected) {
        if (viessmann.hot_water_charging === true) return ["water", "Hot-water cycle active"];
        if (viessmann.hot_water_charging === false) {
            if (viessmann.compressor_active === true) return ["heating", "Likely heating the house"];
            if (viessmann.compressor_active === false) return ["off", "Compressor off"];
        }
        if (viessmann.compressor_active === true) return ["running", "Compressor running · mode unknown"];
    }
    return ["unknown", "Activity unavailable"];
}

function updateViessmann(viessmann) {
    const outside = document.getElementById("outside-temperature");
    const card = document.getElementById("viessmann-card");
    const activity = document.getElementById("viessmann-activity");

    const configured = Boolean(viessmann?.configured);
    const connected = configured && viessmann.connected;
    const outsideTemp = connected ? optionalNumber(viessmann.outside_temp_c) : null;
    outside.hidden = outsideTemp === null;
    if (outsideTemp !== null) setText("outside-temperature-value", `${outsideTemp.toFixed(1)} °C`);
    card.hidden = !configured;
    if (!configured) return;

    const waterTemp = optionalNumber(viessmann.hot_water_temp_c);
    const target = connected ? optionalNumber(viessmann.hot_water_target_c) : null;
    const actualText = waterTemp?.toFixed(1).replace(/\.0$/, "");
    const targetText = target?.toFixed(1).replace(/\.0$/, "");
    document.getElementById("viessmann-water").hidden = waterTemp === null && target === null;
    document.getElementById("viessmann-water-stale").hidden = connected || waterTemp === null;
    if (waterTemp !== null) {
        setText("viessmann-water", target === null ? `${actualText} °C` : `${actualText}/${targetText} °C`);
    } else if (target !== null) {
        setText("viessmann-water", `${targetText} °C target`);
    }

    const nextWindow = connected ? viessmann.hot_water_next_window : null;
    const showWindow = Boolean(nextWindow && Date.parse(nextWindow.start) > Date.now());
    document.getElementById("viessmann-window").hidden = !showWindow;
    if (showWindow) {
        const nextDay = nextWindow.start.slice(0, 10) !== nextWindow.end.slice(0, 10);
        const end = nextWindow.end.slice(11, 16);
        const endLabel = nextDay ? (end === "00:00" ? "24:00" : `${end} next day`) : end;
        setText("viessmann-window", `Next window ${nextWindow.weekday} ${nextWindow.start.slice(11, 16)}–${endLabel}`);
    }

    const [state, label] = heatPumpActivity(viessmann);
    activity.dataset.state = state;
    setText("viessmann-activity", label);

    const message = viessmann.message === "Connected" ? "" : viessmann.message;
    const statusText = message || (viessmann.authorization_required
        ? `Connect ${heatingLabel} to restore readings`
        : connected ? "" : `${heatingLabel} data unavailable`);
    setText("viessmann-status", statusText);
    const connect = document.getElementById("viessmann-connect");
    connect.hidden = !viessmann.authorization_required || !connect.getAttribute("href");
}

function updateDeviceNotice(message) {
    const anyDevice = ["viessmann-card", "battery-device-card", "polestar-card", "wattpilot-energy-card"]
        .some((id) => !document.getElementById(id).hidden);
    document.getElementById("devices-empty").hidden = anyDevice;
    if (!anyDevice) setText("devices-empty", message);
}

function markCarReadingsStale({ polestar, wattpilot } = {}) {
    const stale = "Last readings · live status unavailable";
    if (!wattpilot) {
        latestWattpilot = null;
        renderWattpilotMode();
        if (!document.getElementById("wattpilot-energy-card").hidden) setText("wattpilot-status", stale);
    }
    if (!polestar) {
        disableChargeLimitButtons();
        setText("polestar-limit-status", "");
        updatePreheatControl(null);
        if (!document.getElementById("polestar-card").hidden) setText("polestar-card-status", stale);
    }
}

function setFlowLive(live) {
    document.getElementById("power-diagram").dataset.live = String(live);
}

function setBatteryReadingsStale(stale) {
    document.getElementById("battery-device-stale").hidden =
        !stale || document.getElementById("battery-device-card").hidden;
}

function nodeBoxInSvg(element, svgRect, scale) {
    const rect = element.getBoundingClientRect();
    return {
        x: (rect.left + rect.width / 2 - svgRect.left) * scale,
        y: (rect.top + rect.height / 2 - svgRect.top) * scale,
        halfWidth: rect.width * scale / 2,
        halfHeight: rect.height * scale / 2,
    };
}

function trimFlowSegment(from, to, fromBox, toBox) {
    const dx = to.x - from.x;
    const dy = to.y - from.y;
    const distance = Math.hypot(dx, dy);
    if (!distance) return null;
    const ux = dx / distance;
    const uy = dy / distance;
    // Keep each line clear of both tiles.
    const trim = (box) => box
        ? Math.min(box.halfWidth / Math.abs(ux), box.halfHeight / Math.abs(uy)) + FLOW_CARD_GAP : 0;
    const startTrim = trim(fromBox);
    const endTrim = trim(toBox);
    if (distance <= startTrim + endTrim) return null;
    return [
        { x: from.x + ux * startTrim, y: from.y + uy * startTrim },
        { x: to.x - ux * endTrim, y: to.y - uy * endTrim },
    ];
}

function flowSegmentCrossesBox([from, to], box, padding = 0) {
    let enter = 0;
    let leave = 1;
    for (const [axis, halfSize] of [["x", box.halfWidth], ["y", box.halfHeight]]) {
        const low = box[axis] - halfSize - padding;
        const high = box[axis] + halfSize + padding;
        const delta = to[axis] - from[axis];
        if (!delta) {
            if (from[axis] <= low || from[axis] >= high) return false;
        } else {
            const first = (low - from[axis]) / delta;
            const last = (high - from[axis]) / delta;
            enter = Math.max(enter, Math.min(first, last));
            leave = Math.min(leave, Math.max(first, last));
            if (enter >= leave) return false;
        }
    }
    return true;
}

function flowDetour(from, to, obstacles, width, height, blocked) {
    // The shortest clear route can turn at any padded corner inside the board.
    const points = [from, to];
    for (const box of obstacles) {
        for (const dx of [-1, 1]) {
            for (const dy of [-1, 1]) {
                const x = box.x + dx * (box.halfWidth + FLOW_CARD_GAP);
                const y = box.y + dy * (box.halfHeight + FLOW_CARD_GAP);
                if (x >= 0 && x <= width && y >= 0 && y <= height) points.push({ x, y });
            }
        }
    }

    const lengths = points.map((_, index) => index === 0 ? 0 : Infinity);
    const routes = [[]];
    const visited = new Set();
    while (true) {
        const next = lengths.reduce((best, length, index) =>
            !visited.has(index) && length < (lengths[best] ?? Infinity) ? index : best, -1);
        if (next === -1) return null;
        if (next === 1) return routes[next];
        visited.add(next);
        for (const [index, point] of points.entries()) {
            if (visited.has(index)) continue;
            const segment = trimFlowSegment(points[next], point, next === 0 ? from : null, index === 1 ? to : null);
            if (!segment || blocked(segment)
                || (next !== 0 && flowSegmentCrossesBox(segment, from))
                || (index !== 1 && flowSegmentCrossesBox(segment, to))) continue;
            const [start, end] = segment;
            const length = lengths[next] + Math.hypot(end.x - start.x, end.y - start.y);
            if (length >= lengths[index]) continue;
            lengths[index] = length;
            routes[index] = next === 0 ? segment : [...routes[next], end];
        }
    }
}

function pathsBetweenBoxes(from, to, obstacles, width, height) {
    // Leave room for SVG coordinate rounding at the detour corners.
    const blocked = (segment) => obstacles.some((box) => flowSegmentCrossesBox(segment, box, FLOW_CARD_GAP - 0.1));
    const direct = trimFlowSegment(from, to, from, to);
    const route = direct && !blocked(direct) ? direct : flowDetour(from, to, obstacles, width, height, blocked);
    if (!route) return null;
    const path = (points) => points.map(({ x, y }, i) => `${i ? "L" : "M"} ${x.toFixed(1)} ${y.toFixed(1)}`).join(" ");
    return { forward: path(route), reverse: path([...route].reverse()) };
}

function layoutFlowDiagram() {
    const board = document.getElementById("power-diagram");
    const svg = document.getElementById("diagram-flow");
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    // Match the board's aspect ratio so paths use the same scale on both axes.
    const width = svg.viewBox.baseVal.width;
    const scale = width / rect.width;
    const height = rect.height * scale;
    const viewBox = `0 0 ${width} ${height}`;
    if (svg.getAttribute("viewBox") !== viewBox) svg.setAttribute("viewBox", viewBox);
    const hub = nodeBoxInSvg(document.getElementById("flow-hub"), rect, scale);
    const visibleKinds = FLOW_KINDS.filter((kind) => kind !== "car" || board.dataset.carActive === "true");
    const boxes = new Map(visibleKinds.map((kind) =>
        [kind, nodeBoxInSvg(document.getElementById(`power-${kind}`), rect, scale)]));
    for (const kind of FLOW_KINDS) {
        const track = document.getElementById(`track-${kind}`);
        // The visible tracks run from each device toward the hub.
        const node = boxes.get(kind);
        const paths = node ? pathsBetweenBoxes(node, hub, [...boxes.values()].filter((box) => box !== node), width, height)
            : null;
        const forward = paths?.forward ?? "";
        const reverse = paths?.reverse ?? "";
        const reverseTrack = document.getElementById(`track-${kind}-reverse`);
        if (track.getAttribute("d") !== forward) track.setAttribute("d", forward);
        if (reverseTrack.getAttribute("d") !== reverse) reverseTrack.setAttribute("d", reverse);
    }
    hasFlowLayout = true;
}

function updateFlowDiagram(inwardPower) {
    const board = document.getElementById("power-diagram");
    const carActive = String(Math.abs(inwardPower.car) >= MIN_ACTIVE_POWER_W);
    const needsLayout = !hasFlowLayout || board.dataset.carActive !== carActive;
    board.dataset.carActive = carActive;
    if (needsLayout) layoutFlowDiagram();
    for (const kind of FLOW_KINDS) {
        const track = document.getElementById(`track-${kind}`);
        const power = inwardPower[kind];
        const direction = Math.abs(power) < MIN_ACTIVE_POWER_W ? "off" : power > 0 ? "in" : "out";
        if (track.dataset.direction !== direction) track.dataset.direction = direction;
        if (direction === "off") continue;
        // Square-root scaling makes stronger flows visible without overwhelming the diagram.
        const scale = Math.max(1.2, Math.min(2.5, Math.sqrt(Math.abs(power) / 2000)));
        const shape = document.getElementById(`flow-dot-shape-${kind}`);
        const transform = `scale(${scale})`;
        if (shape.getAttribute("transform") !== transform) shape.setAttribute("transform", transform);
    }
}

function updatePowerReadings(data, carPower) {
    const loadAvailable = data.load_available !== false && data.p_load_w !== null;
    const houseAndCarPower = Math.abs(powerFromData(data, "p_load"));
    // The site's total load already includes the charger. Display the
    // remainder in House so charging power is represented only once.
    const housePower = loadAvailable ? Math.max(0, houseAndCarPower - (carPower ?? 0)) : 0;
    const solarAvailable = data.solar_available !== false && data.p_pv_w !== null;
    const solarPower = solarAvailable ? Math.abs(powerFromData(data, "p_pv")) : 0;
    document.getElementById("power-solar").dataset.available = String(solarAvailable);
    setText("p_pv", solarAvailable ? formatDisplayPower(solarPower) : "— W");
    setText("house-power-label", carPower === null ? "Total load" : "House");
    document.getElementById("power-house").dataset.available = String(loadAvailable);
    setText("p_load", loadAvailable ? formatDisplayPower(housePower) : "— W");
    document.getElementById("power-car").hidden = (carPower ?? 0) < MIN_ACTIVE_POWER_W;
    setText("p_car", carPower === null ? "— W" : formatDisplayPower(carPower));

    // Positive grid power is import; negative is export.
    const gridPower = powerFromData(data, "p_grid");
    const gridAvailable = data.grid_available !== false;
    document.getElementById("power-grid").dataset.available = String(gridAvailable);
    setText("p_grid", gridAvailable ? formatDisplayPower(gridPower) : "— W");
    setText("grid-direction", !gridAvailable ? "Grid meter offline"
        : Math.abs(gridPower) < MIN_ACTIVE_POWER_W ? "Grid idle"
        : gridPower > 0 ? "Grid import" : "Grid export");

    // Positive battery power is discharge; negative is charge.
    const batteryPower = data.battery_power_available === false ? null : powerFromData(data, "p_batt");
    const batteryActive = batteryPower !== null && Math.abs(batteryPower) >= MIN_ACTIVE_POWER_W;
    const soc = optionalNumber(data.soc);
    const temp = optionalNumber(data.temp);
    const hasBatteryDetails = soc !== null || temp !== null;
    const hasBatteryPower = batteryPower !== null
        && (batteryActive || hasBatteryDetails || data.battery_power_available === true);
    document.getElementById("power-battery").dataset.available = String(hasBatteryPower || hasBatteryDetails);
    setText("p_batt", hasBatteryPower ? formatDisplayPower(batteryPower) : "— W");
    setText("battery-direction", !hasBatteryPower ? (hasBatteryDetails ? "Battery power unavailable" : "Battery")
        : !batteryActive ? "Battery idle" : batteryPower > 0 ? "Battery discharging" : "Battery charging");

    document.getElementById("battery-device-card").hidden = !hasBatteryDetails;
    document.getElementById("battery-device-soc").hidden = soc === null;
    if (soc !== null) {
        const charge = Math.max(0, Math.min(100, soc));
        setText("battery-device-soc", `${charge.toFixed(1).replace(/\.0$/, "")}%`);
    }
    document.getElementById("battery-device-temp").hidden = temp === null;
    if (temp !== null) setText("battery-device-temp-value", `${temp.toFixed(1)} °C`);

    updateFlowDiagram({
        solar: solarPower, grid: gridAvailable ? gridPower : 0, battery: batteryPower ?? 0,
        house: -housePower, car: -(carPower ?? 0),
    });
}

function updateNightPreview(preview, recording) {
    document.getElementById("night-preview").hidden = !preview;
    if (!preview) return;
    setText("night-decision", `${preview.time} · ${preview.action}`);
    setText("night-reason", preview.reason);
    document.getElementById("night-recording").hidden = !recording;
    if (recording) setText("night-recording", recording);
}

function showNightScenario() {
    setText("night-result", document.getElementById("night-scenario").value);
}

function updateClock() {
    const now = new Date();
    setText("clock-time", now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }));
    setText("clock-date", now.toLocaleDateString([], {
        weekday: "long", year: "numeric", month: "long", day: "numeric",
    }));
}

async function updateData() {
    const poll = ++nextDataPoll;
    let receivedData = false;
    try {
        const response = await fetch("/data", { cache: "no-store" });
        if (!response.ok) throw new Error(`Data request failed (${response.status})`);
        const data = await response.json();
        if (data.dashboard_version && data.dashboard_version !== dashboardVersion) {
            if (poll < lastHandledDataPoll) return;
            lastHandledDataPoll = poll;
            markCarReadingsStale();
            window.location.reload();
            return;
        }
        const vehicle = data.vehicle ?? data.polestar;
        const charger = data.charger ?? data.wattpilot;
        if (poll < lastHandledDataPoll) {
            if (applyPreheatSnapshot(vehicle, poll)) refreshPreheatControl();
            return;
        }
        lastHandledDataPoll = poll;
        receivedData = true;
        updateNightPreview(data.night_preview, data.night_recording);
        latestViessmann = data.heating ?? data.viessmann;
        updateViessmann(latestViessmann);
        if (data.error) {
            setFlowLive(false);
            setBatteryReadingsStale(true);
            setEnergyStatus(true);
            setText("power-status", hasPowerReadings
                ? "Inverter unavailable · showing last readings" : "Inverter unavailable");
            markCarReadingsStale({ polestar: vehicle, wattpilot: charger });
            if (vehicle) updatePolestar(vehicle, poll);
            if (charger) updateWattpilot(charger, poll);
            updateDeviceNotice("Device readings unavailable");
            return;
        }

        document.getElementById("simulation-badge").hidden = !data.simulation;
        setText("simulation-badge", data.simulation_scenario || "Simulation");
        updatePolestar(vehicle, poll);
        const carPower = updateWattpilot(charger, poll);
        if (!data.stale || !hasPowerReadings) {
            // The inverter may be stale while device telemetry is still arriving.
            updatePowerReadings(data, data.stale ? null : carPower);
            hasPowerReadings = true;
        }
        setFlowLive(!data.stale);
        setBatteryReadingsStale(data.stale || data.storage_stale);
        setText("power-status", data.stale ? "Showing last readings" : "");
        updateDeviceNotice("No devices configured");
        renderEnergyTotals(data);
    } catch (error) {
        if (poll < lastHandledDataPoll) return;
        lastHandledDataPoll = poll;
        if (!receivedData) {
            updateNightPreview(null);
            setFlowLive(false);
            setBatteryReadingsStale(true);
            setEnergyStatus(true);
            setText("power-status", hasPowerReadings
                ? "Dashboard connection unavailable · showing last readings"
                : "Dashboard connection unavailable");
            markCarReadingsStale();
            if (latestViessmann?.configured) {
                updateViessmann({
                    ...latestViessmann, connected: false, message: "Dashboard connection unavailable",
                });
            }
            updateDeviceNotice("Device readings unavailable");
        }
        console.error("Could not update dashboard:", error);
    }
}

window.addEventListener("DOMContentLoaded", () => {
    bindDeviceToggles();
    document.getElementById("night-scenario").addEventListener("change", showNightScenario);
    showNightScenario();
    document.getElementById("polestar-preheat-button").addEventListener("click", togglePolestarPreheat);
    document.addEventListener("keydown", handleDashboardShortcut);
    document.addEventListener("visibilitychange", cancelPreheatIfHidden);
    window.addEventListener("pagehide", () => cancelPolestarPreheat());
    const observer = new ResizeObserver(layoutFlowDiagram);
    for (const id of ["power-diagram", "flow-hub", ...FLOW_KINDS.map((kind) => `power-${kind}`)]) {
        observer.observe(document.getElementById(id), { box: "border-box" });
    }
    updateClock();
    updateData();
    window.setInterval(updateClock, 1000);
    window.setInterval(updateData, 2000);
});
