const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const test = require("node:test");
const { runInNewContext } = require("node:vm");

const script = readFileSync(resolve(__dirname, "../static/js/dashboard.js"), "utf8");
const template = readFileSync(resolve(__dirname, "../templates/index.html"), "utf8");
const initialPreheatVersion = { preheat_instance_id: "server-1", preheat_revision: 1 };

const waterCycle = {
    configured: true,
    connected: true,
    hot_water_charging: true,
    outside_temp_c: 3,
};

function dashboard({ modes = ["Eco", "Standard"], limits = [50, 60, 70, 80, 90, 100] } = {}) {
    function element() {
        return {
            dataset: {},
            attributes: {},
            style: {},
            hidden: true,
            textWrites: 0,
            text: "",
            setAttribute(name, value) { this.attributes[name] = String(value); },
            getAttribute(name) { return this.attributes[name] ?? null; },
            get textContent() { return this.text; },
            set textContent(value) { this.text = value; this.textWrites++; },
        };
    }
    const nodes = new Map(Array.from(template.matchAll(/\bid="([^"]+)"/g), ([, id]) => [id, element()]));
    const board = nodes.get("power-diagram");
    board.dataset.live = "false";
    board.dataset.carActive = "false";
    const svg = nodes.get("diagram-flow");
    svg.viewBox = { baseVal: { width: 760, height: 760 } };
    let boardWidth = 380;
    let boardHeight = 380;
    svg.getBoundingClientRect = () => ({ left: 10, top: 20, width: boardWidth, height: boardHeight });
    const box = (x, y, width, height = width) => ({
        left: 10 + boardWidth * x - width / 2, top: 20 + boardHeight * y - height / 2, width, height,
    });
    const clamp = (min, size, max) => Math.min(max, Math.max(min, size));
    const compactCharging = () => boardWidth <= 460 && board.dataset.carActive === "true";
    const tileHeights = { solar: 66, grid: 66, battery: 66, house: 66, car: 66 };
    const hubSize = () => clamp(28, boardWidth * 0.06, 44);
    const bottomRowHeight = () => Math.max(tileHeights.grid, tileHeights.battery);
    const middleCenter = () => (tileHeights.car + boardHeight - bottomRowHeight()) / (2 * boardHeight);
    nodes.get("flow-hub").getBoundingClientRect = () =>
        box(0.5, compactCharging() ? middleCenter() : 0.44, hubSize());
    for (const [kind, x, y] of [
        ["solar", 0.20, 0.24], ["grid", 0.20, 0.64],
        ["battery", 0.80, 0.64], ["house", 0.80, 0.24], ["car", 0.5, 0],
    ]) {
        nodes.set(`track-${kind}`, element());
        nodes.set(`track-${kind}-reverse`, element());
        nodes.set(`flow-dot-shape-${kind}`, element());
        nodes.get(`power-${kind}`).getBoundingClientRect = () => {
            let top = kind === "car" ? tileHeights[kind] / (2 * boardHeight) : y;
            const left = boardWidth < 360 && !compactCharging() && x !== 0.5 ? (x < 0.5 ? 0.22 : 0.78) : x;
            if (compactCharging() && kind !== "car") {
                top = y === 0.24 ? middleCenter() : 1 - bottomRowHeight() / (2 * boardHeight);
            } else if (boardWidth <= 380 && y === 0.64) {
                top = boardWidth <= 260 ? 0.82 : 0.72;
            }
            return box(left, top, clamp(Math.min(100, boardWidth * 0.38), boardWidth * 0.30 - 8, 198),
                tileHeights[kind]);
        };
    }
    nodes.get("polestar-card").dataset.label = "Polestar";
    nodes.get("polestar-card").dataset.verification = "Sign in at polestar.com and complete verification.";
    nodes.get("viessmann-card").dataset.label = "Viessmann";
    nodes.get("viessmann-connect").setAttribute("href", "/viessmann/connect");
    nodes.get("wattpilot-energy-card").dataset.label = "Wattpilot";
    const limitButtons = limits.map(level => ({ ...element(), value: String(level) }));
    const modeButtons = modes.map(value => {
        const button = { ...element(), value };
        nodes.set(`wattpilot-${value.toLowerCase()}`, button);
        return button;
    });
    for (const [group, buttons] of [
        ["polestar-limit", limitButtons],
        ["wattpilot-toggle", modeButtons],
    ]) {
        for (const button of buttons) {
            button.disabled = true;
            button.closest = selector => selector === "[hidden]" && nodes.get(group).hidden ? nodes.get(group) : null;
            button.addEventListener = (name, handler) => {
                assert.equal(name, "click");
                button.click = handler;
            };
        }
    }
    const energyCells = new Map();
    const energyFields = ["solar_generated_kwh", "energy_used_kwh", "energy_imported_kwh",
        "energy_exported_kwh", "direct_solar_kwh", "self_sufficiency_pct"];
    for (const energyPeriod of ["rolling_24h", "rolling_7d", "rolling_30d"]) {
        for (const energyField of energyFields) {
            energyCells.set(`${energyPeriod}:${energyField}`, {
                dataset: { energyPeriod, energyField, energyDigits: energyField.endsWith("_pct") ? "1" : "2" },
                textContent: "—",
            });
        }
    }
    const requests = [];
    const timers = new Map();
    let clock = 0;
    let wallOffset = 0;
    const wallStart = Date.now();
    let nextTimer = 0;
    const context = {
        AbortController,
        window: {
            location: { reload() { this.reloaded = true; } },
            addEventListener() {},
            setTimeout(run, delay) {
                const id = ++nextTimer;
                timers.set(id, { at: clock + delay, run });
                return id;
            },
            clearTimeout(id) { timers.delete(id); },
        },
        performance: { now: () => clock },
        Date: class extends Date { static now() { return wallStart + clock + wallOffset; } },
        document: {
            body: { dataset: { dashboardVersion: "current" } },
            getElementById: (id) => nodes.get(id),
            querySelectorAll: (selector) => {
                if (selector === "#polestar-limit button") return limitButtons;
                if (selector === "#wattpilot-toggle button") return modeButtons;
                assert.equal(selector, ".energy-table [data-energy-field]");
                return [...energyCells.values()];
            },
        },
        console: { error() {} },
        fetch: (url, options) => new Promise((resolve, reject) => {
            const signal = options?.signal;
            signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
            requests.push({ url, options, resolve, reject });
        }),
    };
    runInNewContext(script, context);
    context.bindDeviceToggles();
    const replyData = (index, data) => requests[index].resolve({
        ok: true, json: async () => data,
    });
    return {
        poll: context.updateData,
        location: context.window.location,
        showNightScenario: context.showNightScenario,
        resize(width, height = width) {
            boardWidth = width;
            boardHeight = height;
            context.layoutFlowDiagram();
        },
        resizeTile(kind, height) {
            tileHeights[kind] = height;
            context.layoutFlowDiagram();
        },
        updateHeatPump: context.updateViessmann,
        switchMode: context.switchWattpilotMode,
        setLimit: context.setChargeLimit,
        limitButtons,
        limitButton: level => limitButtons.find(button => Number(button.value) === level),
        preheat: context.queuePolestarPreheat,
        clickPreheat: context.togglePolestarPreheat,
        setHidden(hidden) {
            context.document.hidden = hidden;
            context.cancelPreheatIfHidden();
        },
        jumpWallTime(ms) { wallOffset += ms; },
        pressKey(key, event = {}) {
            let prevented = false;
            context.handleDashboardShortcut({
                key, ...event, preventDefault() { prevented = true; },
            });
            return prevented;
        },
        advanceTime(ms) {
            const end = clock + ms;
            let pending;
            while (timers.size) {
                const [id, timer] = [...timers.entries()].sort((a, b) => a[1].at - b[1].at)[0];
                if (timer.at > end) break;
                clock = timer.at;
                timers.delete(id);
                pending = timer.run() ?? pending;
            }
            clock = end;
            return pending;
        },
        requests,
        node: (id) => nodes.get(id),
        energy: (period, field) => energyCells.get(`${period}:${field}`).textContent,
        reject: (index) => requests[index].reject(new Error("Network unavailable")),
        // A solar outage must not prevent the Viessmann card from updating.
        reply: (index, viessmann) => replyData(index, { error: "Inverter unavailable", viessmann }),
        replyData,
    };
}

test("changed settings reload the dashboard and cancel queued commands", async () => {
    const ui = dashboard();
    const older = ui.poll();
    const current = ui.poll();
    ui.replyData(1, { dashboard_version: "current", vehicle: {
        configured: true, connected: true, preheat_allowed: true, ...initialPreheatVersion,
    } });
    await current;
    ui.replyData(0, { dashboard_version: "old" });
    await older;
    assert.ok(!ui.location.reloaded);
    assert.ok(ui.preheat());
    const changed = ui.poll();
    ui.replyData(2, { dashboard_version: "new" });
    await changed;
    assert.ok(ui.location.reloaded);
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 3);
});

test("missing solar pauses totals without hiding measured load; zero restores recording", async () => {
    const ui = dashboard();
    const poll = ui.poll();
    ui.replyData(0, { p_pv_w: null, p_load_w: -800, history_paused: true });
    await poll;
    assert.equal(ui.node("p_pv").textContent, "— W");
    assert.equal(ui.node("p_load").textContent, "800 W");
    assert.match(ui.node("energy-totals-status").textContent, /Recording paused/);
    const next = ui.poll();
    ui.replyData(1, { p_pv_w: 0, p_load_w: -800 });
    await next;
    assert.equal(ui.node("p_pv").textContent, "0 W");
    assert.equal(ui.node("energy-totals-status").textContent, "");
});

test("an older failed poll cannot clear newer live readings", async () => {
    const ui = dashboard();
    const older = ui.poll();
    const newer = ui.poll();
    ui.reply(1, waterCycle);
    await newer;
    ui.reject(0);
    await older;
    assert.equal(ui.node("viessmann-activity").textContent, "Hot-water cycle active");
    assert.equal(ui.node("outside-temperature").hidden, false);
});

test("an older successful poll cannot overwrite newer readings", async () => {
    const ui = dashboard();
    const older = ui.poll();
    const newer = ui.poll();
    ui.reply(1, waterCycle);
    await newer;
    ui.reply(0, { ...waterCycle, hot_water_charging: false, compressor_active: false });
    await older;
    assert.equal(ui.node("viessmann-activity").textContent, "Hot-water cycle active");
});

test("the latest network failure still marks retained readings as stale", async () => {
    const ui = dashboard();
    const live = ui.poll();
    ui.reply(0, { ...waterCycle, hot_water_temp_c: 46.5 });
    await live;
    assert.equal(ui.node("viessmann-water-stale").hidden, true);
    const failed = ui.poll();
    ui.reject(1);
    await failed;
    assert.equal(ui.node("outside-temperature").hidden, true);
    assert.equal(ui.node("viessmann-activity").textContent, "Activity unavailable");
    assert.equal(ui.node("viessmann-water").textContent, "46.5 °C");
    assert.equal(ui.node("viessmann-water-stale").hidden, false);
});

test("pump states distinguish known compressor-off from missing activity", () => {
    const ui = dashboard();
    ui.updateHeatPump({ ...waterCycle, hot_water_charging: false, compressor_active: false });
    assert.equal(ui.node("viessmann-activity").textContent, "Compressor off");
    ui.updateHeatPump({ ...waterCycle, hot_water_charging: false, compressor_active: null });
    assert.equal(ui.node("viessmann-activity").textContent, "Activity unavailable");
});

test("hot-water target shares the temperature readout and disappears when disconnected", () => {
    const ui = dashboard();
    const nextWindow = { weekday: "Tue", start: "2099-12-01T22:00:00+01:00", end: "2099-12-02T00:00:00+01:00" };
    const reading = { ...waterCycle, hot_water_temp_c: 47.2, hot_water_target_c: 50, hot_water_next_window: nextWindow };
    const value = ui.node("viessmann-water");
    ui.updateHeatPump(reading);
    assert.equal(value.hidden, false);
    assert.equal(value.textContent, "47.2/50 °C");
    assert.equal(ui.node("viessmann-window").textContent, "Next window Tue 22:00–24:00");

    ui.updateHeatPump({ ...reading, hot_water_next_window: { ...nextWindow, start: "2020-12-01T22:00:00+01:00" } });
    assert.equal(ui.node("viessmann-window").hidden, true);

    ui.updateHeatPump({ ...reading, connected: false });
    assert.equal(value.textContent, "47.2 °C");
    assert.equal(ui.node("viessmann-water-stale").hidden, false);
    assert.equal(ui.node("viessmann-window").hidden, true);

    ui.updateHeatPump({ ...reading, hot_water_temp_c: null });
    assert.equal(value.hidden, false);
    assert.equal(value.textContent, "50 °C target");

    ui.updateHeatPump(waterCycle);
    assert.equal(value.hidden, true);
});

test("fetch timestamps do not change the live reconnect message", () => {
    const ui = dashboard();
    const expired = {
        configured: true,
        connected: false,
        authorization_required: true,
        message: "Viessmann authorization expired. Please reconnect.",
        updated_at: "2026-12-04T10:00:00Z",
    };
    ui.updateHeatPump(expired);
    const status = ui.node("viessmann-status");
    assert.equal(status.textContent, expired.message);
    assert.equal(ui.node("viessmann-connect").hidden, false);
    ui.updateHeatPump({ ...expired, updated_at: "2026-12-04T10:05:00Z" });
    assert.equal(status.textWrites, 1);
    assert.equal(ui.node("viessmann-fetched"), undefined);
});

test("unknown house load stays blank while solar and car power remain visible", async () => {
    const ui = dashboard();
    const poll = ui.poll();
    ui.replyData(0, {
        p_pv_w: 4500, p_load_w: null, load_available: false,
        charger: { configured: true, connected: true, power_w: 3500, status: "Charging" },
    });
    await poll;
    assert.equal(ui.node("p_load").textContent, "— W");
    assert.equal(ui.node("p_pv").textContent, "4.50 kW");
    assert.equal(ui.node("p_car").textContent, "3.50 kW");
});

test("read-only devices display telemetry without command buttons or shortcuts", async () => {
    const ui = dashboard({ modes: [], limits: [] });
    const poll = ui.poll();
    ui.replyData(0, {
        vehicle: { configured: true, connected: true, soc: 51 },
        charger: { configured: true, connected: true, mode: "Automatic" },
        heating: waterCycle,
    });
    await poll;
    assert.equal(ui.node("polestar-card-soc").textContent, "51%");
    assert.equal(ui.node("viessmann-activity").textContent, "Hot-water cycle active");
    assert.equal(ui.node("wattpilot-mode-label").textContent, "Automatic");
    for (const id of ["polestar-limit", "polestar-preheat-button", "wattpilot-toggle"]) {
        assert.equal(ui.node(id).hidden, true);
    }
    for (const key of ["5", "H", "E", "S"]) assert.equal(ui.pressKey(key), false);
    assert.equal(ui.requests.length, 1);
});

test("the tiles show grid and battery direction and count car charging once", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, {
        p_pv_w: 4200, p_load_w: -4300, p_grid_w: 1100, p_batt_w: -1000,
        soc: 72, temp: 24.6, grid_available: true, viessmann: waterCycle,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 3500 },
    });
    await first;
    assert.equal(ui.node("p_load").textContent, "800 W");
    assert.equal(ui.node("p_car").textContent, "3.50 kW");
    assert.equal(ui.node("power-car").hidden, false);
    assert.equal(ui.node("grid-direction").textContent, "Grid import");
    assert.equal(ui.node("battery-direction").textContent, "Battery charging");
    assert.equal(ui.node("p_batt").textContent, "1.00 kW");

    const second = ui.poll();
    ui.replyData(1, { p_grid_w: -1600, p_batt_w: 500, grid_available: true, soc: 7 });
    await second;
    assert.equal(ui.node("power-car").hidden, true);
    assert.equal(ui.node("grid-direction").textContent, "Grid export");
    assert.equal(ui.node("battery-direction").textContent, "Battery discharging");
    assert.equal(ui.node("p_batt").textContent, "500 W");

    const third = ui.poll();
    ui.replyData(2, { grid_available: false, p_grid_w: 0 });
    await third;
    assert.equal(ui.node("power-grid").dataset.available, "false");
    assert.equal(ui.node("power-battery").dataset.available, "false");
    assert.equal(ui.node("grid-direction").textContent, "Grid meter offline");
    assert.equal(ui.node("battery-device-card").hidden, true);
});

test("idle battery shows zero watts with storage details and no active flow", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, { p_batt_w: 230, soc: 0, temp: 24.6 });
    await first;
    assert.equal(ui.node("track-battery").dataset.direction, "in");

    const idle = ui.poll();
    ui.replyData(1, { p_batt_w: 0, soc: 0, temp: 24.6, storage_stale: true });
    await idle;
    assert.equal(ui.node("power-battery").dataset.available, "true");
    assert.equal(ui.node("battery-direction").textContent, "Battery idle");
    assert.equal(ui.node("p_batt").textContent, "0 W");
    assert.equal(ui.node("battery-device-card").hidden, false);
    assert.equal(ui.node("battery-device-soc").textContent, "0%");
    assert.equal(ui.node("battery-device-temp-value").textContent, "24.6 °C");
    assert.equal(ui.node("battery-device-stale").hidden, false);
    assert.equal(ui.node("track-battery").dataset.direction, "off");
});

test("unavailable battery power keeps charge and temperature without showing idle", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, { p_batt_w: 0, battery_power_available: false, soc: 71, temp: 24.6 });
    await first;
    assert.equal(ui.node("power-battery").dataset.available, "true");
    assert.equal(ui.node("battery-direction").textContent, "Battery power unavailable");
    assert.equal(ui.node("p_batt").textContent, "— W");
    assert.equal(ui.node("battery-device-card").hidden, false);
    assert.equal(ui.node("battery-device-soc").textContent, "71%");
    assert.equal(ui.node("battery-device-temp-value").textContent, "24.6 °C");
    assert.equal(ui.node("track-battery").dataset.direction, "off");
});

test("each poll fills the 24-hour, week and month totals side by side", async () => {
    const ui = dashboard();
    const day = {
        solar_generated_kwh: 19.4, energy_used_kwh: 21.8, energy_imported_kwh: 5.6,
        energy_exported_kwh: 3.2, direct_solar_kwh: 11.2, self_sufficiency_pct: 74.3,
    };
    const week = {
        solar_generated_kwh: 86.7, energy_used_kwh: 124.2, energy_imported_kwh: 48.1,
        energy_exported_kwh: 10.6, direct_solar_kwh: 57.8, self_sufficiency_pct: null,
    };
    const month = {
        solar_generated_kwh: 391.2, energy_used_kwh: 431.9, energy_imported_kwh: 162.8,
        energy_exported_kwh: 103.2, direct_solar_kwh: 209.4, self_sufficiency_pct: 62.3,
    };
    const first = ui.poll();
    ui.replyData(0, { rolling_24h: day, rolling_7d: week, rolling_30d: month });
    await first;
    assert.equal(ui.energy("rolling_24h", "solar_generated_kwh"), "19.40");
    assert.equal(ui.energy("rolling_24h", "self_sufficiency_pct"), "74.3");
    assert.equal(ui.energy("rolling_7d", "solar_generated_kwh"), "86.70");
    assert.equal(ui.energy("rolling_7d", "self_sufficiency_pct"), "—");
    assert.equal(ui.energy("rolling_30d", "solar_generated_kwh"), "391.20");
    assert.equal(ui.energy("rolling_30d", "self_sufficiency_pct"), "62.3");
    assert.equal(ui.energy("rolling_30d", "energy_used_kwh"), "431.90");
    assert.equal(ui.energy("rolling_30d", "energy_imported_kwh"), "162.80");
    assert.equal(ui.energy("rolling_30d", "energy_exported_kwh"), "103.20");
    assert.equal(ui.energy("rolling_30d", "direct_solar_kwh"), "209.40");

    const next = ui.poll();
    ui.replyData(1, { rolling_24h: day, rolling_7d: { ...week, solar_generated_kwh: 90 }, rolling_30d: null });
    await next;
    assert.equal(ui.energy("rolling_24h", "solar_generated_kwh"), "19.40");
    assert.equal(ui.energy("rolling_7d", "solar_generated_kwh"), "90.00");
    assert.equal(ui.energy("rolling_30d", "solar_generated_kwh"), "—");
});

test("history failures label cached totals and recovery clears the label", async () => {
    const ui = dashboard();
    const status = ui.node("energy-totals-status");
    const empty = { rolling_24h: null, rolling_7d: null, rolling_30d: null };
    const unavailable = ui.poll();
    ui.replyData(0, { ...empty, history_stale: true });
    await unavailable;
    assert.equal(ui.energy("rolling_30d", "solar_generated_kwh"), "—");
    assert.equal(status.textContent, "Energy history unavailable");

    const recorded = { ...empty, rolling_30d: { solar_generated_kwh: 0 } };
    const fresh = ui.poll();
    ui.replyData(1, recorded);
    await fresh;
    assert.equal(ui.energy("rolling_30d", "solar_generated_kwh"), "0.00");
    assert.equal(status.textContent, "");

    const cached = ui.poll();
    ui.replyData(2, { ...recorded, history_stale: true });
    await cached;
    assert.equal(ui.energy("rolling_30d", "solar_generated_kwh"), "0.00");
    assert.equal(ui.node("power-status").textContent, "");
    assert.equal(status.textContent, "Showing last available totals");

    const offline = ui.poll();
    ui.reject(3);
    await offline;
    assert.equal(ui.energy("rolling_30d", "solar_generated_kwh"), "0.00");
    assert.equal(status.textContent, "Showing last available totals");

    const recovered = ui.poll();
    ui.replyData(4, empty);
    await recovered;
    assert.equal(ui.energy("rolling_30d", "solar_generated_kwh"), "—");
    assert.equal(status.textContent, "");
});

test("optional device cards preserve unavailable readings and verification prompts", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, { polestar: { configured: true, connected: true, soc: 0, range_km: null } });
    await first;
    assert.equal(ui.node("wattpilot-energy-card").hidden, true);
    assert.equal(ui.node("battery-device-card").hidden, true);
    assert.equal(ui.node("polestar-card").hidden, false);
    assert.equal(ui.node("polestar-readout").hidden, false);
    assert.equal(ui.node("polestar-card-soc").textContent, "0%");
    assert.equal(ui.node("polestar-card-range").hidden, true);
    assert.equal(ui.node("devices-empty").hidden, true);

    const second = ui.poll();
    ui.replyData(1, { polestar: { configured: true, connected: false, verification_required: true } });
    await second;
    assert.equal(ui.node("polestar-readout").hidden, true);
    assert.equal(ui.node("polestar-card-soc").hidden, true);
    assert.match(ui.node("polestar-card-status").textContent, /Sign in at polestar\.com/);
});

test("Polestar charge and range share the readout without hiding a range-only reading", async () => {
    const ui = dashboard();
    const polestar = { configured: true, connected: true, soc: 62, range_km: 280, charging_status: "Ready" };
    const readout = ui.node("polestar-readout");
    const charge = ui.node("polestar-card-soc");
    const range = ui.node("polestar-card-range");
    const both = ui.poll();
    ui.replyData(0, { polestar });
    await both;
    assert.equal(readout.hidden, false);
    assert.equal(charge.hidden, false);
    assert.equal(charge.textContent, "62%");
    assert.equal(range.hidden, false);
    assert.equal(range.textContent, "280 km");
    assert.equal(ui.node("polestar-card-status").textContent, "Ready");

    const rangeOnly = ui.poll();
    ui.replyData(1, { polestar: { ...polestar, soc: null, range_km: 0 } });
    await rangeOnly;
    assert.equal(readout.hidden, false);
    assert.equal(charge.hidden, true);
    assert.equal(range.hidden, false);
    assert.equal(range.textContent, "0 km");
});

test("Polestar limit waits for reported SOC target and keeps actual charge separate", async () => {
    const ui = dashboard();
    const current = ui.limitButton(80);
    const full = ui.limitButton(100);
    const status = ui.node("polestar-limit-status");
    const car = { configured: true, connected: true, soc: 57, charge_limit: 80, charge_limit_allowed: true };
    const start = ui.poll();
    ui.replyData(0, { polestar: car });
    await start;
    assert.equal(ui.node("polestar-limit").hidden, false);
    assert.equal(current.getAttribute("aria-pressed"), "true");
    assert.equal(current.disabled, true);
    assert.equal(full.disabled, false);
    const change = ui.setLimit(full);
    assert.ok(ui.limitButtons.every(button => button.disabled));
    assert.equal(current.getAttribute("aria-pressed"), "true");
    assert.equal(ui.requests[1].url, "/vehicle/charge-limit");
    assert.equal(ui.requests[1].options.method, "POST");
    assert.deepEqual(JSON.parse(ui.requests[1].options.body), { level: 100 });
    ui.replyData(1, {});
    await change;
    ui.replyData(2, { polestar: { ...car, charge_limit_pending: true, charge_limit_requested: 100 } });
    await new Promise(setImmediate);
    assert.ok(ui.limitButtons.every(button => button.disabled));
    assert.equal(current.getAttribute("aria-pressed"), "true");
    assert.equal(full.getAttribute("aria-pressed"), "false");
    assert.match(status.textContent, /100%/);
    const fresh = ui.poll();
    ui.replyData(3, { polestar: { ...car, charge_limit: 100 } });
    await fresh;
    assert.equal(current.disabled, false);
    assert.equal(current.getAttribute("aria-pressed"), "false");
    assert.equal(full.getAttribute("aria-pressed"), "true");
    assert.equal(ui.node("polestar-limit-other").textContent, "");
    assert.equal(status.textContent, "");
    assert.equal(ui.node("polestar-card-soc").textContent, "57%");
});

test("Polestar displays a new command error over an expired limit request", async () => {
    const ui = dashboard();
    const car = {
        configured: true, connected: true, charge_limit: 80, charge_limit_allowed: true,
        charge_limit_requested: 100, charge_limit_pending: false,
    };
    const start = ui.poll();
    ui.replyData(0, { polestar: car });
    await start;
    const status = ui.node("polestar-limit-status");
    assert.equal(status.textContent, "100% not confirmed");
    const change = ui.setLimit(ui.limitButton(70));
    ui.requests[1].resolve({ ok: false, json: async () => ({ message: "Polestar is busy." }) });
    await change;
    ui.replyData(2, { polestar: car });
    await new Promise(setImmediate);
    assert.equal(status.textContent, "Polestar is busy.");
});

test("Polestar shows nonselectable limits and blocks remote and stale changes", async () => {
    const ui = dashboard();
    const car = { configured: true, connected: true, charge_limit: 85 };
    const remote = ui.poll();
    ui.replyData(0, { polestar: car });
    await remote;
    assert.ok(ui.limitButtons.every(button => button.disabled && button.getAttribute("aria-pressed") === "false"));
    assert.equal(ui.node("polestar-limit-other").textContent, "Limit 85%");
    const local = ui.poll();
    ui.replyData(1, { polestar: { ...car, charge_limit_allowed: true } });
    await local;
    assert.ok(ui.limitButtons.every(button => !button.disabled));
    const lost = ui.poll();
    ui.reject(2);
    await lost;
    assert.ok(ui.limitButtons.every(button => button.disabled));
    await ui.setLimit(ui.limitButton(90));
    assert.equal(ui.requests.length, 3);
});

test("A start-only provider stays disabled until the car reports idle", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const status = ui.node("polestar-preheat-status");
    const readings = { configured: true, connected: true, preheat_state: "idle", ...initialPreheatVersion };
    const remote = ui.poll();
    ui.replyData(0, { polestar: readings });
    await remote;
    assert.equal(button.hidden, true);
    ui.preheat();
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 1);

    const local = ui.poll();
    ui.replyData(1, { polestar: { ...readings, preheat_allowed: true, preheat_revision: 2 } });
    await local;
    assert.equal(button.hidden, false);
    assert.equal(button.disabled, false);
    ui.clickPreheat();
    assert.equal(button.disabled, false);
    assert.equal(button.textContent, "Cancel · 5s");
    ui.preheat();
    ui.advanceTime(4999);
    assert.equal(button.textContent, "Cancel · 1s");
    assert.equal(ui.requests.length, 2);

    const sending = ui.advanceTime(1);
    assert.equal(ui.requests[2].url, "/vehicle/preheat");
    assert.equal(ui.requests[2].options.method, "POST");
    assert.equal(ui.requests[2].options.headers["X-Dashboard-Config"], "current");
    assert.equal(button.disabled, true);
    assert.equal(button.textContent, "Preheat");
    ui.preheat();
    assert.equal(ui.requests.length, 3);
    const delayedIdle = ui.poll();
    ui.replyData(2, {
        ...initialPreheatVersion, message: "Preheat requested.", preheat_state: "starting", preheat_revision: 4,
    });
    await sending;
    assert.equal(status.textContent, "Preheat starting…");
    assert.equal(button.disabled, true);

    ui.replyData(3, { polestar: { ...readings, preheat_allowed: true, preheat_revision: 3 } });
    await delayedIdle;
    assert.equal(button.disabled, true);

    for (const [index, state, message] of [
        [4, "running", "Preheat running"],
        [5, "unconfirmed", "Preheat unconfirmed · check the Polestar app"],
    ]) {
        const poll = ui.poll();
        ui.replyData(index, {
            polestar: { ...readings, preheat_allowed: true, preheat_state: state, preheat_revision: index + 1 },
        });
        await poll;
        assert.equal(button.disabled, true);
        assert.equal(status.textContent, message);
        assert.equal(ui.pressKey("H"), false);
    }

    const finished = ui.poll();
    ui.replyData(6, { polestar: { ...readings, preheat_allowed: true, preheat_revision: 7 } });
    await finished;
    assert.equal(status.textContent, "");
    assert.equal(button.textContent, "Preheat");
    assert.equal(button.disabled, false);
});

test("Stop uses the same cancellable five seconds and waits for idle", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const status = ui.node("polestar-preheat-status");
    const running = {
        ...initialPreheatVersion, configured: true, connected: true, preheat_allowed: true,
        stop_preheat_allowed: true, preheat_state: "running", preheat_run_id: "run-A",
    };
    const initial = ui.poll();
    ui.replyData(0, { vehicle: running });
    await initial;
    assert.equal(button.textContent, "Stop");
    assert.equal(button.disabled, false);
    ui.clickPreheat();
    assert.equal(button.textContent, "Cancel · 5s");
    ui.advanceTime(2000);
    ui.clickPreheat();
    assert.equal(button.textContent, "Stop");
    assert.equal(ui.pressKey("H"), true);
    assert.equal(ui.pressKey("Escape"), true);
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 1);
    assert.equal(ui.pressKey("h"), true);
    ui.advanceTime(4999);
    assert.equal(button.textContent, "Cancel · 1s");
    assert.equal(ui.requests.length, 1);
    const sending = ui.advanceTime(1);
    assert.equal(ui.requests[1].url, "/vehicle/preheat/stop");
    assert.equal(ui.requests[1].options.headers["X-Preheat-Run"], "run-A");
    assert.equal(ui.requests[1].options.method, "POST");
    assert.equal(ui.requests[1].options.headers["X-Dashboard-Config"], "current");
    assert.equal(button.disabled, true);
    assert.equal(ui.pressKey("H"), false);
    const latePoll = ui.poll();
    ui.replyData(1, { ...running, preheat_state: "stopping", preheat_revision: 3, message: "Stopping" });
    await sending;
    ui.replyData(2, { vehicle: { ...running, preheat_revision: 2 } });
    await latePoll;
    assert.equal(status.textContent, "Stopping preheat…");
    assert.equal(button.disabled, true);
    const idle = ui.poll();
    ui.replyData(3, { vehicle: { ...running, preheat_state: "idle", preheat_revision: 4 } });
    await idle;
    assert.equal(button.textContent, "Preheat");
    assert.equal(button.disabled, false);
    assert.equal(status.textContent, "");
});

test("A different running session cancels Stop and requires a fresh countdown", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const running = {
        ...initialPreheatVersion, configured: true, connected: true, preheat_allowed: true,
        stop_preheat_allowed: true, preheat_state: "running", preheat_run_id: "run-A",
    };
    const initial = ui.poll();
    ui.replyData(0, { vehicle: running });
    await initial;
    ui.clickPreheat();
    ui.advanceTime(2000);
    const changed = ui.poll();
    ui.replyData(1, { vehicle: { ...running, preheat_run_id: "run-B", preheat_revision: 2 } });
    await changed;
    assert.equal(button.textContent, "Stop");
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 2);

    ui.clickPreheat();
    const sending = ui.advanceTime(5000);
    assert.equal(ui.requests[2].options.headers["X-Preheat-Run"], "run-B");
    ui.replyData(2, {
        ...initialPreheatVersion, preheat_revision: 3, preheat_state: "stop_unconfirmed",
        message: "Stop not confirmed.",
    });
    await sending;
    assert.match(ui.node("polestar-preheat-status").textContent, /Stop not confirmed/);
    assert.equal(button.disabled, true);
});

test("A queued stop never starts climate when the car goes idle", async () => {
    const ui = dashboard();
    const running = {
        ...initialPreheatVersion, configured: true, connected: true, preheat_allowed: true,
        stop_preheat_allowed: true, preheat_state: "running", preheat_run_id: "run-A",
    };
    const initial = ui.poll();
    ui.replyData(0, { vehicle: running });
    await initial;
    ui.clickPreheat();
    const idle = ui.poll();
    ui.replyData(1, { vehicle: { ...running, preheat_state: "idle", preheat_revision: 2 } });
    await idle;
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 2);
    assert.equal(ui.node("polestar-preheat-button").textContent, "Preheat");
});

test("Parking climate started elsewhere cancels a queued preheat", async () => {
    const ui = dashboard();
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", ...initialPreheatVersion,
    };
    const local = ui.poll();
    ui.replyData(0, { polestar });
    await local;
    ui.clickPreheat();

    const active = ui.poll();
    ui.replyData(1, {
        error: "Fronius unavailable",
        polestar: { ...polestar, stop_preheat_allowed: true, preheat_state: "running",
            preheat_run_id: "run-A", preheat_revision: 2 },
    });
    await active;
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 2);
    assert.equal(ui.node("polestar-preheat-button").disabled, false);
    assert.equal(ui.node("polestar-preheat-button").textContent, "Stop");
    assert.equal(ui.node("polestar-preheat-announcement").textContent, "");
    assert.equal(ui.node("polestar-preheat-status").textContent, "Preheat running");
});

test("A lost preheat acknowledgment keeps the button and shortcut locked", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", ...initialPreheatVersion,
    };
    const local = ui.poll();
    ui.replyData(0, { polestar });
    await local;
    ui.clickPreheat();
    const sending = ui.advanceTime(5000);
    ui.requests[1].resolve({
        ok: false, status: 504, json: async () => ({
            ...initialPreheatVersion,
            message: "Preheat not confirmed. Check the Polestar app before retrying.",
            preheat_state: "unconfirmed", preheat_revision: 2,
        }),
    });
    await sending;
    assert.equal(button.disabled, true);
    assert.equal(ui.pressKey("H"), false);
    assert.match(ui.node("polestar-preheat-status").textContent, /Preheat unconfirmed/);

    const finished = ui.poll();
    ui.replyData(2, { polestar: { ...polestar, preheat_revision: 3 } });
    await finished;
    assert.equal(button.disabled, false);
    assert.equal(ui.node("polestar-preheat-status").textContent, "");
});

test("A stalled preheat POST stays locked until the server settles it", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const status = ui.node("polestar-preheat-status");
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", preheat_pending: false,
        ...initialPreheatVersion,
    };
    const initial = ui.poll();
    ui.replyData(0, { polestar });
    await initial;

    ui.clickPreheat();
    const sending = ui.advanceTime(5000);
    const oldPoll = ui.poll();
    ui.advanceTime(39999);
    assert.equal(ui.requests[1].options.signal.aborted, false);
    ui.advanceTime(1);
    await sending;
    assert.equal(ui.requests[1].options.signal.aborted, true);
    assert.equal(ui.requests[3].url, "/data");
    assert.match(status.textContent, /checking status/);

    ui.replyData(2, { polestar: { ...polestar, preheat_revision: 2 } });
    await oldPoll;
    assert.equal(button.disabled, true);
    assert.equal(ui.pressKey("H"), false);
    ui.replyData(3, { polestar: { ...polestar, preheat_pending: true, preheat_revision: 3 } });
    await new Promise(setImmediate);
    assert.equal(button.disabled, true);
    assert.equal(ui.pressKey("H"), false);
    assert.match(status.textContent, /checking status/);

    const accepted = ui.poll();
    ui.replyData(4, { polestar: { ...polestar, preheat_state: "starting", preheat_revision: 4 } });
    await accepted;
    assert.equal(button.disabled, true);
    assert.equal(status.textContent, "Preheat starting…");

    const finished = ui.poll();
    ui.replyData(5, { polestar: { ...polestar, preheat_revision: 5 } });
    await finished;
    assert.equal(button.disabled, false);
    assert.equal(status.textContent, "");
    assert.equal(ui.requests.filter((request) => request.options.method === "POST").length, 1);
});

test("A command pending on the server cancels a countdown in another tab", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", preheat_pending: false,
        ...initialPreheatVersion,
    };
    const initial = ui.poll();
    ui.replyData(0, { polestar });
    await initial;
    ui.clickPreheat();

    const pending = ui.poll();
    ui.replyData(1, { polestar: { ...polestar, preheat_pending: true, preheat_revision: 2 } });
    await pending;
    ui.advanceTime(5000);
    assert.equal(button.disabled, true);
    assert.equal(button.textContent, "Preheat");
    assert.equal(ui.requests.length, 2);
});

test("A delayed POST cannot clear a newer pending snapshot", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const status = ui.node("polestar-preheat-status");
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", preheat_pending: false,
        ...initialPreheatVersion,
    };
    const initial = ui.poll();
    ui.replyData(0, { polestar: { ...polestar, preheat_revision: 1 } });
    await initial;
    ui.clickPreheat();
    const sending = ui.advanceTime(5000);
    const earlierPoll = ui.poll();
    const laterPoll = ui.poll();

    ui.replyData(3, { polestar: { ...polestar, preheat_pending: true, preheat_revision: 3 } });
    await laterPoll;
    ui.replyData(1, {
        ...initialPreheatVersion,
        message: "Cannot verify cabin climate status.", preheat_state: "idle", preheat_pending: false,
        preheat_revision: 2,
    });
    await sending;
    assert.equal(button.disabled, true);
    assert.equal(ui.pressKey("H"), false);
    assert.equal(status.textContent, "Requesting preheat…");

    // This poll was sent earlier but the server took its snapshot later.
    ui.replyData(2, { polestar: { ...polestar, preheat_revision: 4 } });
    await earlierPoll;
    assert.equal(button.disabled, false);
    assert.equal(status.textContent, "");
});

test("A restart accepts a lower revision and ignores late replies from the retired server", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const status = ui.node("polestar-preheat-status");
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", preheat_pending: false,
        ...initialPreheatVersion,
    };
    const initial = ui.poll();
    ui.replyData(0, { polestar: { ...polestar, preheat_revision: 100 } });
    await initial;
    ui.clickPreheat();
    const sending = ui.advanceTime(5000);
    const running = ui.poll();
    ui.replyData(2, { polestar: { ...polestar, preheat_state: "running", preheat_revision: 101 } });
    await running;
    assert.equal(status.textContent, "Preheat running");

    const restarted = ui.poll();
    const delayed = ui.poll();
    ui.replyData(3, { polestar: { ...polestar, preheat_instance_id: "server-2" } });
    await restarted;
    ui.replyData(4, { polestar: { ...polestar, preheat_state: "running", preheat_revision: 102 } });
    await delayed;
    assert.equal(status.textContent, "Requesting preheat…");

    ui.replyData(1, {
        ...initialPreheatVersion, message: "Preheat requested.", preheat_state: "starting", preheat_revision: 103,
    });
    await sending;
    assert.equal(button.disabled, false);
    assert.equal(status.textContent, "");
});

test("A POST from an unseen server instance requires a poll before unlocking Preheat", async () => {
    const ui = dashboard();
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", preheat_pending: false,
        ...initialPreheatVersion,
    };
    const initial = ui.poll();
    ui.replyData(0, { polestar });
    await initial;
    ui.clickPreheat();
    const sending = ui.advanceTime(5000);
    ui.replyData(1, {
        message: "Preheat requested.", preheat_state: "starting", preheat_instance_id: "server-2", preheat_revision: 1,
    });
    await sending;
    assert.equal(ui.pressKey("H"), false);
    assert.equal(ui.requests[2].url, "/data");
    ui.replyData(2, { polestar: {
        ...polestar, preheat_state: "starting", preheat_instance_id: "server-2", preheat_revision: 2,
    } });
    await new Promise(setImmediate);
    assert.equal(ui.node("polestar-preheat-button").disabled, true);
    assert.equal(ui.node("polestar-preheat-status").textContent, "Preheat starting…");
});

test("POST applies the verification lock even if its revision supersedes a pending poll", async () => {
    const ui = dashboard();
    const button = ui.node("polestar-preheat-button");
    const polestar = {
        configured: true, connected: true, preheat_allowed: true, preheat_state: "idle", preheat_pending: false,
        ...initialPreheatVersion,
    };
    const initial = ui.poll();
    ui.replyData(0, { polestar });
    await initial;
    ui.clickPreheat();
    const sending = ui.advanceTime(5000);
    const delayed = ui.poll();
    ui.replyData(1, {
        ...initialPreheatVersion, message: "Complete verification at polestar.com first.",
        preheat_state: "idle", preheat_pending: false, verification_required: true, preheat_revision: 3,
    });
    await sending;
    assert.equal(button.disabled, true);
    assert.equal(ui.pressKey("H"), false);
    ui.replyData(2, { polestar: { ...polestar, verification_required: true, preheat_revision: 2 } });
    await delayed;
    assert.equal(button.disabled, true);
    const verified = ui.poll();
    ui.replyData(3, { polestar: { ...polestar, verification_required: false, preheat_revision: 4 } });
    await verified;
    assert.equal(button.disabled, false);
});

test("cancel or required verification stops preheat without a cancellation message", async () => {
    const ui = dashboard();
    const polestar = { configured: true, connected: true, preheat_allowed: true, ...initialPreheatVersion };
    const local = ui.poll();
    ui.replyData(0, { polestar });
    await local;

    ui.clickPreheat();
    ui.advanceTime(4999);
    ui.clickPreheat();
    ui.advanceTime(10000);
    assert.equal(ui.requests.length, 1);
    assert.equal(ui.node("polestar-preheat-status").textContent, "");
    assert.equal(ui.node("polestar-preheat-button").disabled, false);
    assert.equal(ui.node("polestar-preheat-button").textContent, "Preheat");

    ui.preheat();
    const verification = ui.poll();
    ui.replyData(1, {
        polestar: { ...polestar, connected: false, verification_required: true, preheat_revision: 2 },
    });
    await verification;
    ui.advanceTime(10000);
    assert.equal(ui.requests.length, 2);
    assert.equal(ui.node("polestar-preheat-status").textContent, "");
    assert.equal(ui.node("polestar-preheat-button").disabled, true);
});

test("H uses the five-second preheat countdown and Esc cancels it", async () => {
    const ui = dashboard();
    const polestar = { configured: true, connected: true, ...initialPreheatVersion };
    const remote = ui.poll();
    ui.replyData(0, { polestar });
    await remote;
    assert.equal(ui.pressKey("h"), false);
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 1);

    const local = ui.poll();
    ui.replyData(1, { polestar: { ...polestar, preheat_allowed: true, preheat_revision: 2 } });
    await local;
    for (const event of [
        { repeat: true }, { ctrlKey: true }, { altKey: true }, { metaKey: true }, { isComposing: true },
        { defaultPrevented: true }, { target: { isContentEditable: true } },
        { target: { closest: (selector) => selector.includes("input") ? {} : null } },
    ]) {
        assert.equal(ui.pressKey("h", event), false);
    }
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 2);

    assert.equal(ui.pressKey("H"), true);
    assert.equal(ui.node("polestar-preheat-button").textContent, "Cancel · 5s");
    const announcement = ui.node("polestar-preheat-announcement");
    assert.equal(announcement.textContent, "Preheat in five seconds. Press Esc to cancel.");
    ui.advanceTime(4999);
    assert.equal(ui.requests.length, 2);
    assert.equal(ui.pressKey("Escape"), true);
    assert.equal(announcement.textContent, "");
    assert.equal(ui.node("polestar-preheat-status").textContent, "");
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 2);
    assert.equal(ui.pressKey("Escape"), false);

    assert.equal(ui.pressKey("h"), true);
    const sending = ui.advanceTime(5000);
    assert.equal(announcement.textContent, "");
    assert.equal(ui.requests[2].url, "/vehicle/preheat");
    assert.equal(ui.requests[2].options.method, "POST");
    ui.replyData(2, { message: "Cabin preheating started." });
    await sending;
    assert.equal(ui.node("polestar-preheat-status").textContent, "Cabin preheating started.");
});

test("Fronius outage polls preserve a countdown when Polestar is available", async () => {
    const ui = dashboard();
    const readings = {
        error: "Fronius unavailable",
        polestar: { configured: true, connected: true, preheat_allowed: true, ...initialPreheatVersion },
    };
    const first = ui.poll();
    ui.replyData(0, readings);
    await first;
    ui.preheat();

    ui.advanceTime(2000);
    const second = ui.poll();
    ui.replyData(1, readings);
    await second;
    assert.equal(ui.node("polestar-preheat-button").textContent, "Cancel · 3s");
    const sending = ui.advanceTime(3000);
    assert.equal(ui.requests[2].url, "/vehicle/preheat");
    ui.replyData(2, { message: "Cabin preheating started." });
    await sending;
});

test("battery poll failures do not disable Preheat or cancel its countdown", async () => {
    const ui = dashboard();
    const polestar = {
        configured: true, connected: false, preheat_allowed: true, error: "Polestar battery poll timed out.",
        ...initialPreheatVersion,
    };
    const first = ui.poll();
    ui.replyData(0, { polestar });
    await first;
    const button = ui.node("polestar-preheat-button");
    assert.equal(button.disabled, false);
    assert.equal(ui.node("polestar-card-status").textContent, "Polestar data unavailable");
    ui.clickPreheat();

    ui.advanceTime(2000);
    const second = ui.poll();
    ui.replyData(1, { polestar });
    await second;
    assert.equal(button.textContent, "Cancel · 3s");

    const sending = ui.advanceTime(3000);
    assert.equal(ui.requests[2].url, "/vehicle/preheat");
    ui.replyData(2, { message: "Preheat requested. Check the Polestar app for confirmation." });
    await sending;
    assert.equal(button.textContent, "Preheat");
});

test("a hidden dashboard or a late countdown never sends preheat", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, {
        polestar: { configured: true, connected: true, preheat_allowed: true, ...initialPreheatVersion },
    });
    await first;
    ui.preheat();
    ui.advanceTime(2000);
    ui.setHidden(true);
    ui.setHidden(false);
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 1);
    assert.equal(ui.node("polestar-preheat-button").textContent, "Preheat");

    ui.preheat();
    ui.jumpWallTime(300000);
    ui.advanceTime(5000);
    assert.equal(ui.requests.length, 1);
    assert.equal(ui.node("polestar-preheat-status").textContent, "");
    assert.equal(ui.node("polestar-preheat-button").textContent, "Preheat");
});

test("the Home battery card shows available readings and marks cached values", async () => {
    const ui = dashboard();
    const card = ui.node("battery-device-card");
    const charge = ui.node("battery-device-soc");
    const temperature = ui.node("battery-device-temp");
    const tempValue = ui.node("battery-device-temp-value");
    const stale = ui.node("battery-device-stale");

    const first = ui.poll();
    ui.replyData(0, { soc: 0, temp: 24.6 });
    await first;
    assert.equal(card.hidden, false);
    assert.equal(ui.node("devices-empty").hidden, true);
    assert.equal(charge.hidden, false);
    assert.equal(charge.textContent, "0%");
    assert.equal(temperature.hidden, false);
    assert.equal(tempValue.textContent, "24.6 °C");
    assert.equal(stale.hidden, true);

    const cache = ui.poll();
    ui.replyData(1, { soc: 0, temp: 24.6, storage_stale: true });
    await cache;
    assert.equal(stale.hidden, false);

    const partial = ui.poll();
    ui.replyData(2, { temp: 25.2 });
    await partial;
    assert.equal(card.hidden, false);
    assert.equal(charge.hidden, true);
    assert.equal(tempValue.textContent, "25.2 °C");
    assert.equal(stale.hidden, true);

    const inverterUnavailable = ui.poll();
    ui.replyData(3, { stale: true, temp: 25.2 });
    await inverterUnavailable;
    assert.equal(stale.hidden, false);
    assert.equal(tempValue.textContent, "25.2 °C");

    const fresh = ui.poll();
    ui.replyData(4, { soc: 73 });
    await fresh;
    assert.equal(temperature.hidden, true);
    assert.equal(charge.textContent, "73%");
    assert.equal(stale.hidden, true);

    const offline = ui.poll();
    ui.reject(5);
    await offline;
    assert.equal(card.hidden, false);
    assert.equal(charge.textContent, "73%");
    assert.equal(stale.hidden, false);

    const noDetails = ui.poll();
    ui.replyData(6, {});
    await noDetails;
    assert.equal(card.hidden, true);
    assert.equal(stale.hidden, true);
    assert.equal(ui.node("devices-empty").hidden, false);
});

test("inverter and network outages mark retained car readings as stale", async () => {
    const ui = dashboard();
    const live = {
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 2400 },
        polestar: { configured: true, connected: true, charging_status: "Charging", soc: 51 },
    };
    const deviceStatuses = () => ["wattpilot-status", "polestar-card-status"]
        .map((id) => ui.node(id).textContent);

    const fresh = ui.poll();
    ui.replyData(0, live);
    await fresh;
    assert.deepEqual(deviceStatuses(), ["Charging", "Charging"]);

    const inverterOutage = ui.poll();
    ui.reply(1, waterCycle);
    await inverterOutage;
    assert.deepEqual(deviceStatuses(), Array(2).fill("Last readings · live status unavailable"));
    assert.equal(ui.node("polestar-card-soc").textContent, "51%");
    assert.equal(ui.node("viessmann-activity").textContent, "Hot-water cycle active");

    const recovered = ui.poll();
    ui.replyData(2, live);
    await recovered;
    assert.deepEqual(deviceStatuses(), ["Charging", "Charging"]);

    const networkOutage = ui.poll();
    ui.reject(3);
    await networkOutage;
    assert.deepEqual(deviceStatuses(), Array(2).fill("Last readings · live status unavailable"));
});

const ecoCharger = { configured: true, connected: true, mode: "Eco", mode_allowed: true };

test("night examples stay separate from the live preview and never send commands", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, {
        night_preview: { time: "00:30", action: "Hold home battery", reason: "Car charging." },
        night_recording: "Last sample: 2026-12-19 00:30 (site time).",
    });
    await first;
    assert.equal(ui.node("night-preview").hidden, false);
    assert.equal(ui.node("night-recording").hidden, false);
    assert.equal(ui.node("night-recording").textContent, "Last sample: 2026-12-19 00:30 (site time).");
    ui.node("night-scenario").value = "Normal operation";
    ui.showNightScenario();
    assert.equal(ui.node("night-result").textContent, "Normal operation");
    assert.equal(ui.node("night-decision").textContent, "00:30 · Hold home battery");
    assert.equal(ui.requests.length, 1);
    const lost = ui.poll();
    ui.reject(1);
    await lost;
    assert.equal(ui.node("night-preview").hidden, true);
});

test("5–9 and 0 select the corresponding Polestar charge limit once", async () => {
    for (const [key, level] of [["5", 50], ["6", 60], ["7", 70], ["8", 80], ["9", 90], ["0", 100]]) {
        const ui = dashboard();
        const live = ui.poll();
        ui.replyData(0, { polestar: {
            configured: true, connected: true, charge_limit: 85, charge_limit_allowed: true,
        } });
        await live;
        assert.equal(ui.limitButton(level).getAttribute("aria-keyshortcuts"), key);
        assert.equal(ui.pressKey(key), true);
        assert.equal(ui.pressKey("5"), false);
        assert.equal(ui.requests.length, 2);
        assert.equal(ui.requests[1].url, "/vehicle/charge-limit");
        assert.deepEqual(JSON.parse(ui.requests[1].options.body), { level });
    }
});

test("E and S switch Wattpilot modes through the enabled button", async () => {
    for (const [key, mode, current] of [["e", "Eco", "Standard"], ["S", "Standard", "Eco"]]) {
        const ui = dashboard();
        const live = ui.poll();
        ui.replyData(0, { wattpilot: { ...ecoCharger, mode: current } });
        await live;
        assert.equal(ui.pressKey(current[0]), false);
        assert.equal(ui.pressKey(key), true);
        assert.equal(ui.pressKey(key), false);
        assert.equal(ui.requests.length, 2);
        assert.equal(ui.requests[1].url, "/charger/mode");
        assert.deepEqual(JSON.parse(ui.requests[1].options.body), { mode });
    }
});

test("toggle shortcuts ignore typing, modified keys, hidden controls and stale readings", async () => {
    const ui = dashboard();
    const live = ui.poll();
    ui.replyData(0, {
        wattpilot: ecoCharger,
        polestar: { configured: true, connected: true, charge_limit: 80, charge_limit_allowed: true },
    });
    await live;
    for (const key of ["8", "1", "4", "%", "Enter"]) assert.equal(ui.pressKey(key), false);
    for (const event of [
        { ctrlKey: true }, { metaKey: true }, { altKey: true }, { repeat: true }, { isComposing: true },
        { defaultPrevented: true }, { target: { isContentEditable: true } }, { target: { closest: () => ({}) } },
    ]) {
        assert.equal(ui.pressKey("s", event), false);
        assert.equal(ui.pressKey("0", event), false);
    }
    ui.setHidden(true);
    assert.equal(ui.pressKey("s"), false);
    ui.setHidden(false);
    ui.node("polestar-limit").hidden = true;
    assert.equal(ui.pressKey("0"), false);
    ui.node("polestar-limit").hidden = false;
    const lost = ui.poll();
    ui.reject(1);
    await lost;
    assert.equal(ui.pressKey("s"), false);
    assert.equal(ui.pressKey("0"), false);
    assert.equal(ui.requests.length, 2);
});

test("Wattpilot switches once and only highlights the reported mode", async () => {
    const ui = dashboard();
    const eco = ui.node("wattpilot-eco");
    const standard = ui.node("wattpilot-standard");
    const live = ui.poll();
    ui.replyData(0, { wattpilot: ecoCharger });
    await live;
    assert.equal(eco.getAttribute("aria-pressed"), "true");
    assert.equal(eco.disabled, true);
    assert.equal(standard.disabled, false);
    await ui.switchMode("Eco");
    const change = ui.switchMode("Standard");
    await ui.switchMode("Standard");
    assert.equal(ui.requests.length, 2);
    assert.equal(ui.requests[1].url, "/charger/mode");
    assert.equal(ui.requests[1].options.method, "POST");
    assert.deepEqual(JSON.parse(ui.requests[1].options.body), { mode: "Standard" });
    assert.equal(standard.getAttribute("aria-pressed"), "false");
    assert.equal(standard.disabled, true);
    const delayed = ui.poll();
    ui.replyData(1, {});
    await change;
    ui.replyData(2, { wattpilot: ecoCharger });
    await delayed;
    assert.equal(standard.disabled, true);
    assert.equal(ui.requests[3].url, "/data");
    ui.replyData(3, { wattpilot: { ...ecoCharger, mode: "Standard" } });
    await new Promise(setImmediate);
    assert.equal(standard.getAttribute("aria-pressed"), "true");
    assert.equal(eco.disabled, false);
    assert.equal(ui.node("wattpilot-mode-status").textContent, "");
});

test("Wattpilot cannot change unavailable, read-only, pending or Next trip readings", async () => {
    const ui = dashboard();
    for (const state of [
        { connected: false }, { mode_allowed: false }, { mode_pending: true }, { mode: "Next trip" },
    ]) {
        const poll = ui.poll();
        ui.replyData(ui.requests.length - 1, { wattpilot: { ...ecoCharger, ...state } });
        await poll;
        assert.equal(ui.node("wattpilot-standard").disabled, true);
        assert.equal(ui.node("wattpilot-eco").disabled, true);
        assert.equal(ui.pressKey("s"), false);
        if (state.mode_allowed === false) {
            assert.match(ui.node("wattpilot-standard").title, /local dashboard/);
        }
        await ui.switchMode("Standard");
    }
    assert.equal(ui.node("wattpilot-toggle").hidden, true);
    assert.equal(ui.node("wattpilot-mode-label").textContent, "Next trip");
    const live = ui.poll();
    ui.replyData(4, { wattpilot: ecoCharger });
    await live;
    const lost = ui.poll();
    ui.reject(5);
    await lost;
    assert.equal(ui.node("wattpilot-standard").disabled, true);
    assert.equal(ui.node("wattpilot-eco").getAttribute("aria-pressed"), "false");
    await ui.switchMode("Standard");
    assert.equal(ui.requests.length, 6);
});

test("a Wattpilot conflict ends when the other request finishes without changing mode", async () => {
    const ui = dashboard();
    const live = ui.poll();
    ui.replyData(0, { wattpilot: ecoCharger });
    await live;
    const change = ui.switchMode("Standard");
    ui.requests[1].resolve({
        ok: false, status: 409, json: async () => ({ message: "Mode change already in progress." }),
    });
    await change;
    ui.replyData(2, { wattpilot: { ...ecoCharger, mode_pending: true } });
    await new Promise(setImmediate);
    assert.equal(ui.node("wattpilot-mode-status").textContent, "Switching…");
    assert.equal(ui.node("wattpilot-standard").disabled, true);
    const settled = ui.poll();
    ui.replyData(3, { wattpilot: { ...ecoCharger, mode_pending: false } });
    await settled;
    assert.equal(ui.node("wattpilot-mode-status").textContent, "");
    assert.equal(ui.node("wattpilot-standard").disabled, false);
});

test("a Wattpilot 503 clears on reconnect even when the mode stays unchanged", async () => {
    const ui = dashboard();
    const live = ui.poll();
    ui.replyData(0, { wattpilot: ecoCharger });
    await live;
    const change = ui.switchMode("Standard");
    ui.requests[1].resolve({
        ok: false, status: 503, json: async () => ({ message: "Wattpilot unavailable." }),
    });
    await change;
    ui.replyData(2, { wattpilot: { ...ecoCharger, connected: false } });
    await new Promise(setImmediate);
    assert.equal(ui.node("wattpilot-status").textContent, "Wattpilot unavailable");
    assert.equal(ui.node("wattpilot-standard").disabled, true);
    const reconnected = ui.poll();
    ui.replyData(3, { wattpilot: { ...ecoCharger, status: "Ready" } });
    await reconnected;
    assert.equal(ui.node("wattpilot-status").textContent, "Ready");
    assert.equal(ui.node("wattpilot-mode-status").textContent, "");
    assert.equal(ui.node("wattpilot-standard").disabled, false);
});

test("an unconfirmed Wattpilot change survives outages until a live reading matches", async () => {
    const ui = dashboard();
    const live = ui.poll();
    ui.replyData(0, { wattpilot: ecoCharger });
    await live;
    const change = ui.switchMode("Standard");
    ui.reject(1);
    await change;
    ui.reject(2);
    await new Promise(setImmediate);
    assert.equal(ui.node("wattpilot-standard").disabled, true);
    const disconnected = ui.poll();
    ui.replyData(3, { wattpilot: { ...ecoCharger, connected: false, mode: "Standard" } });
    await disconnected;
    const reconnected = ui.poll();
    ui.replyData(4, { wattpilot: ecoCharger });
    await reconnected;
    assert.equal(ui.node("wattpilot-mode-status").textContent, "Mode not confirmed");
    assert.equal(ui.node("wattpilot-standard").disabled, false);
    const confirmed = ui.poll();
    ui.replyData(5, { wattpilot: { ...ecoCharger, mode: "Standard" } });
    await confirmed;
    assert.equal(ui.node("wattpilot-mode-status").textContent, "");
    assert.equal(ui.requests.filter((request) => request.options.method === "POST").length, 1);
});

test("a lost Wattpilot reply triggers a read, not a second write", async () => {
    const ui = dashboard();
    const live = ui.poll();
    ui.replyData(0, { wattpilot: ecoCharger });
    await live;
    const change = ui.switchMode("Standard");
    ui.advanceTime(10000);
    await change;
    assert.equal(ui.requests[2].url, "/data");
    ui.replyData(2, { wattpilot: ecoCharger });
    await new Promise(setImmediate);
    assert.equal(ui.node("wattpilot-mode-status").textContent, "Mode not confirmed");
    assert.equal(ui.node("wattpilot-eco").getAttribute("aria-pressed"), "true");
    assert.equal(ui.node("wattpilot-standard").disabled, false);
    const late = ui.poll();
    ui.replyData(3, { wattpilot: { ...ecoCharger, mode: "Standard" } });
    await late;
    assert.equal(ui.node("wattpilot-mode-status").textContent, "");
});

test("live Wattpilot feedback survives a solar outage and a lost mode reply", async () => {
    const ui = dashboard();
    const fresh = ui.poll();
    ui.replyData(0, { error: "Inverter unavailable", wattpilot: ecoCharger });
    await fresh;
    assert.equal(ui.node("wattpilot-standard").disabled, false);
    const change = ui.switchMode("Standard");
    const feedback = ui.poll();
    const data = { error: "Inverter unavailable", wattpilot: { ...ecoCharger, mode: "Standard" } };
    ui.replyData(2, data);
    await feedback;
    ui.reject(1);
    await change;
    ui.replyData(3, data);
    await new Promise(setImmediate);
    assert.equal(ui.node("wattpilot-mode-status").textContent, "");
    assert.equal(ui.node("wattpilot-standard").getAttribute("aria-pressed"), "true");
    assert.equal(ui.node("wattpilot-eco").disabled, false);
    assert.equal(ui.requests.filter((request) => request.options.method === "POST").length, 1);
});

test("stale Fronius totals never get mixed with new Wattpilot power", async () => {
    const ui = dashboard();
    const readings = { p_pv_w: 1000, p_load_w: -4300, p_grid_w: 3300, p_batt_w: 0, soc: 72, temp: 24.6 };
    const charging = { configured: true, connected: true, status: "Charging", power_w: 3500 };

    const initial = ui.poll();
    ui.replyData(0, { ...readings, stale: true, wattpilot: charging });
    await initial;
    assert.equal(ui.node("p_pv").textContent, "1.00 kW");
    assert.equal(ui.node("p_load").textContent, "4.30 kW");
    assert.equal(ui.node("house-power-label").textContent, "Total load");
    assert.equal(ui.node("power-car").hidden, true);
    assert.equal(ui.node("power-status").textContent, "Showing last readings");
    assert.equal(ui.node("wattpilot-status").textContent, "Charging");
    assert.equal(ui.node("power-battery").dataset.available, "true");
    assert.equal(ui.node("battery-device-soc").textContent, "72%");
    assert.equal(ui.node("battery-device-temp-value").textContent, "24.6 °C");
    assert.equal(ui.node("power-diagram").dataset.live, "false");

    const fresh = ui.poll();
    ui.replyData(1, { ...readings, wattpilot: charging });
    await fresh;
    assert.equal(ui.node("p_load").textContent, "800 W");
    assert.equal(ui.node("house-power-label").textContent, "House");
    assert.equal(ui.node("p_car").textContent, "3.50 kW");

    const stopped = { ...charging, status: "Ready", power_w: 0 };
    const stale = ui.poll();
    ui.replyData(2, { ...readings, stale: true, wattpilot: stopped });
    await stale;
    assert.equal(ui.node("p_load").textContent, "800 W");
    assert.equal(ui.node("power-car").hidden, false);
    assert.equal(ui.node("power-status").textContent, "Showing last readings");
    assert.equal(ui.node("wattpilot-status").textContent, "Ready");

    const recovered = ui.poll();
    ui.replyData(3, { ...readings, p_load_w: -900, wattpilot: stopped });
    await recovered;
    assert.equal(ui.node("p_load").textContent, "900 W");
    assert.equal(ui.node("power-car").hidden, true);
    assert.equal(ui.node("power-status").textContent, "");
});

test("dots follow flow direction while tracks stay free of arrowheads", async () => {
    const ui = dashboard();
    const board = ui.node("power-diagram");
    const path = (kind) => ui.node(`track-${kind}`);
    const kinds = ["solar", "grid", "battery", "house", "car"];
    const directions = () => kinds.map((kind) => path(kind).dataset.direction);
    const imports = {
        p_pv_w: 4200, p_load_w: -4300, p_grid_w: 1100, p_batt_w: -1000,
        grid_available: true,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 3500 },
    };

    const first = ui.poll();
    ui.replyData(0, imports);
    await first;
    assert.deepEqual(directions(), ["in", "in", "out", "out", "out"]);
    for (const kind of kinds) {
        assert.ok(path(kind).getAttribute("d"));
        const [, fromX, fromY, , toX, toY] = path(kind).getAttribute("d").split(" ");
        assert.equal(path(`${kind}-reverse`).getAttribute("d"), `M ${toX} ${toY} L ${fromX} ${fromY}`);
        assert.equal(path(kind).getAttribute("marker-start"), null);
        assert.equal(path(kind).getAttribute("marker-end"), null);
    }
    assert.equal(board.dataset.carActive, "true");
    assert.equal(board.dataset.live, "true");

    const exports = {
        p_pv_w: 4200, p_load_w: -1700, p_grid_w: -3000, p_batt_w: 500,
        grid_available: true,
    };
    const stale = ui.poll();
    ui.replyData(1, { ...exports, stale: true });
    await stale;
    assert.deepEqual(directions(), ["in", "in", "out", "out", "out"]);
    assert.equal(board.dataset.live, "false");

    const fresh = ui.poll();
    ui.replyData(2, exports);
    await fresh;
    assert.deepEqual(directions(), ["in", "out", "in", "out", "off"]);
    assert.equal(path("car").getAttribute("d"), "");
    assert.equal(board.dataset.carActive, "false");
    assert.equal(board.dataset.live, "true");

    const meterOffline = ui.poll();
    ui.replyData(3, { ...exports, grid_available: false });
    await meterOffline;
    assert.equal(path("grid").dataset.direction, "off");
    assert.ok(path("grid").getAttribute("d"));

    const serverOffline = ui.poll();
    ui.reject(4);
    await serverOffline;
    assert.equal(board.dataset.live, "false");
});

test("dot and tail size grows with power magnitude without changing the track", async () => {
    const ui = dashboard();
    const shape = ui.node("flow-dot-shape-grid");
    const track = ui.node("track-grid");
    const reading = { p_pv_w: 4200, p_load_w: -1700, p_batt_w: 500 };
    for (const [index, watts, scale] of [[0, 100, 1.2], [1, -8000, 2], [2, 30000, 2.5]]) {
        const previousPath = track.getAttribute("d");
        const poll = ui.poll();
        ui.replyData(index, { ...reading, p_grid_w: watts });
        await poll;
        assert.equal(shape.getAttribute("transform"), `scale(${scale})`);
        if (previousPath) assert.equal(track.getAttribute("d"), previousPath);
    }
});

test("heat pump watts stay in House while activity stays in Devices", async () => {
    const ui = dashboard();
    const reading = {
        p_pv_w: 4200, p_load_w: -4300,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 2500 },
    };
    const pump = { ...waterCycle, power_w: 800, updated_at: new Date().toISOString() };
    const active = ui.poll();
    ui.replyData(0, { ...reading, viessmann: pump });
    await active;
    assert.equal(ui.node("p_car").textContent, "2.50 kW");
    assert.equal(ui.node("p_load").textContent, "1.80 kW");
    assert.equal(ui.node("power-heat-pump"), undefined);
    assert.equal(ui.node("track-heat-pump"), undefined);
    assert.equal(ui.node("viessmann-card").hidden, false);
    assert.equal(ui.node("viessmann-activity").textContent, "Hot-water cycle active");
});

test("resizing repositions the lines; charging leaves the other tiles in place on wide boards", async () => {
    const ui = dashboard();
    const kinds = ["solar", "house", "grid", "battery", "car"];
    const spokes = () => kinds.map((kind) => ui.node(`track-${kind}`).attributes.d);
    const meters = { p_pv_w: 4200, p_load_w: -1700, p_grid_w: -3000, p_batt_w: 500 };

    const idle = ui.poll();
    ui.replyData(0, meters);
    await idle;
    const idleSpokes = spokes();
    assert.equal(idleSpokes[4], "");

    const reversed = ui.poll();
    ui.replyData(1, { ...meters, p_grid_w: 3000, p_batt_w: -500 });
    await reversed;
    assert.equal(ui.node("grid-direction").textContent, "Grid import");
    assert.equal(ui.node("battery-direction").textContent, "Battery charging");
    assert.deepEqual(spokes(), idleSpokes);

    ui.resize(480, 360);
    assert.equal(ui.node("diagram-flow").getAttribute("viewBox"), "0 0 760 570");
    const resizedSpokes = spokes();
    assert.notEqual(resizedSpokes[0], idleSpokes[0]);
    const [solarX, solarY, hubX, hubY] = resizedSpokes[0].match(/[\d.]+/g).map(Number);
    const scale = 760 / 480;
    const solarCenter = [0.20 * 760, 0.24 * 570];
    const slope = (0.44 * 570 - solarCenter[1]) / (380 - solarCenter[0]);
    const horizontalGap = 8 / Math.hypot(1, slope);
    assert.ok(Math.abs(solarY - (solarCenter[1] + 33 * scale + horizontalGap * slope)) < 0.1);
    assert.ok(Math.abs(hubX - (380 - 14.4 * scale - horizontalGap)) < 0.1);
    assert.ok(Math.abs((hubY - solarY) / (hubX - solarX) - slope) < 0.001);

    const charging = ui.poll();
    ui.replyData(2, {
        ...meters, p_load_w: -5200,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 3500 },
    });
    await charging;
    const chargingSpokes = spokes();
    assert.deepEqual(chargingSpokes.slice(0, 4), resizedSpokes.slice(0, 4));
    assert.match(chargingSpokes[4], /^M 380\.0 [\d.]+ L 380\.0 [\d.]+$/);
    const [, carEndY, , hubEndY] = chargingSpokes[4].match(/[\d.]+/g).map(Number);
    assert.ok(carEndY < hubEndY);

    const stale = ui.poll();
    ui.replyData(3, { ...meters, stale: true });
    await stale;
    assert.deepEqual(spokes(), chargingSpokes);

    const stopped = ui.poll();
    ui.replyData(4, meters);
    await stopped;
    assert.deepEqual(spokes(), resizedSpokes);

    ui.resize(380);
    assert.equal(ui.node("diagram-flow").getAttribute("viewBox"), "0 0 760 760");
    assert.deepEqual(spokes(), idleSpokes);
});

test("the top charging tile shifts tracks to make room on a narrow board", async () => {
    const ui = dashboard();
    ui.resize(274, 270);
    const kinds = ["solar", "house", "grid", "battery", "car"];
    const spokes = () => kinds.map((kind) => ui.node(`track-${kind}`).getAttribute("d"));
    const idle = ui.poll();
    ui.replyData(0, { p_load_w: -800 });
    await idle;
    const idleSpokes = spokes();
    assert.equal(idleSpokes[4], "");

    const charging = ui.poll();
    ui.replyData(1, {
        p_load_w: -4300,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 3500 },
    });
    await charging;
    const chargingSpokes = spokes();
    assert.ok(chargingSpokes.every(Boolean));
    assert.notEqual(chargingSpokes[0], idleSpokes[0]);
    assert.notEqual(chargingSpokes[1], idleSpokes[1]);
    assert.notDeepEqual(chargingSpokes.slice(2, 4), idleSpokes.slice(2, 4));

    const stopped = ui.poll();
    ui.replyData(2, { p_load_w: -800 });
    await stopped;
    assert.deepEqual(spokes(), idleSpokes);
});

test("all five flow tracks render for different board sizes", async () => {
    const ui = dashboard();
    const charging = ui.poll();
    ui.replyData(0, {
        p_load_w: -4300,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 3500 },
    });
    await charging;

    for (const [width, height] of [[245, 270], [274, 270], [350, 270], [381, 270], [560, 330], [760, 330]]) {
        ui.resize(width, height);
        for (const kind of ["solar", "house", "grid", "battery", "car"]) {
            assert.ok(ui.node(`track-${kind}`).getAttribute("d"), `${kind} track missing at ${width}px`);
        }
    }
});

test("flow clears the battery tile when its label makes it taller on a narrow board", async () => {
    const ui = dashboard();
    ui.resize(274, 270);
    const first = ui.poll();
    ui.replyData(0, { p_pv_w: 4200, p_load_w: -1700, p_grid_w: -3000, p_batt_w: 500 });
    await first;
    const path = (kind) => ui.node(`track-${kind}`).getAttribute("d");
    const solar = path("solar");
    const battery = path("battery");
    assert.ok(solar && battery && path("house") && path("grid"));

    ui.resizeTile("battery", 100);
    assert.equal(path("solar"), solar);
    assert.notEqual(path("battery"), battery);
    assert.ok(path("battery"));
});
