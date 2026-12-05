const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { resolve } = require("node:path");
const test = require("node:test");
const { runInNewContext } = require("node:vm");

const script = readFileSync(resolve(__dirname, "../static/js/dashboard.js"), "utf8");
const template = readFileSync(resolve(__dirname, "../templates/index.html"), "utf8");

const waterCycle = {
    configured: true,
    connected: true,
    hot_water_charging: true,
    outside_temp_c: 3,
};

function dashboard() {
    const nodes = new Map(Array.from(template.matchAll(/\bid="([^"]+)"/g), ([, id]) => [
        id, {
            dataset: {},
            attributes: {},
            hidden: true,
            textWrites: 0,
            text: "",
            children: [],
            setAttribute(name, value) { this.attributes[name] = value; },
            append(child) { this.insertBefore(child, null); },
            insertBefore(child, sibling) {
                if (child.parentElement) {
                    const siblings = child.parentElement.children;
                    siblings.splice(siblings.indexOf(child), 1);
                }
                this.children.splice(sibling ? this.children.indexOf(sibling) : this.children.length, 0, child);
                child.parentElement = this;
            },
            get textContent() { return this.text; },
            set textContent(value) { this.text = value; this.textWrites++; },
        },
    ]));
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
    const context = {
        window: { addEventListener() {} },
        document: {
            getElementById: (id) => nodes.get(id),
            querySelectorAll: (selector) => {
                assert.equal(selector, ".energy-table [data-energy-field]");
                return [...energyCells.values()];
            },
        },
        console: { error() {} },
        fetch: () => new Promise((resolve, reject) => requests.push({ resolve, reject })),
    };
    runInNewContext(script, context);
    const map = nodes.get("mini-flow");
    map.dataset.live = "false";
    map.animationTransitions = [];
    map.pauseAnimations = () => map.animationTransitions.push("pause");
    map.unpauseAnimations = () => map.animationTransitions.push("unpause");
    nodes.get("power-inputs").append(nodes.get("power-grid"));
    nodes.get("power-outputs").append(nodes.get("power-car"));
    nodes.get("power-outputs").append(nodes.get("power-battery"));
    const replyData = (index, data) => requests[index].resolve({
        ok: true, json: async () => data,
    });
    return {
        poll: context.updateData,
        updateHeatPump: context.updateViessmann,
        node: (id) => nodes.get(id),
        energy: (period, field) => energyCells.get(`${period}:${field}`).textContent,
        reject: (index) => requests[index].reject(new Error("Network unavailable")),
        // A solar outage must not prevent the Viessmann card from updating.
        reply: (index, viessmann) => replyData(index, { error: "Inverter unavailable", viessmann }),
        replyData,
    };
}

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
    const failed = ui.poll();
    ui.reject(1);
    await failed;
    assert.equal(ui.node("outside-temperature").hidden, true);
    assert.equal(ui.node("viessmann-activity").textContent, "Activity unavailable");
    assert.equal(ui.node("viessmann-water-label").textContent, "Hot water · last reading");
});

test("pump states distinguish known compressor-off from missing activity", () => {
    const ui = dashboard();
    ui.updateHeatPump({ ...waterCycle, hot_water_charging: false, compressor_active: false });
    assert.equal(ui.node("viessmann-activity").textContent, "Compressor off");
    ui.updateHeatPump({ ...waterCycle, hot_water_charging: false, compressor_active: null });
    assert.equal(ui.node("viessmann-activity").textContent, "Activity unavailable");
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

test("live power moves grid and battery between lanes and counts charging once", async () => {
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
    assert.equal(ui.node("power-grid").parentElement, ui.node("power-inputs"));
    assert.equal(ui.node("grid-direction").textContent, "Grid import");
    assert.equal(ui.node("power-battery").parentElement, ui.node("power-outputs"));
    assert.equal(ui.node("battery-direction").textContent, "Battery charging");
    assert.equal(ui.node("battery-reading").hidden, false);
    assert.equal(ui.node("soc").textContent, "72%");
    assert.equal(ui.node("battery-temp").textContent, " · 24.6 °C");

    const second = ui.poll();
    ui.replyData(1, { p_grid_w: -1600, p_batt_w: 500, grid_available: true, soc: 7 });
    await second;
    assert.equal(ui.node("power-car").hidden, true);
    assert.equal(ui.node("power-grid").parentElement, ui.node("power-outputs"));
    assert.equal(ui.node("grid-direction").textContent, "Grid export");
    assert.equal(ui.node("power-battery").parentElement, ui.node("power-inputs"));
    assert.equal(ui.node("battery-direction").textContent, "Battery discharging");
    assert.equal(ui.node("battery-reading").hidden, false);
    assert.equal(ui.node("battery-temp").hidden, true);

    const third = ui.poll();
    ui.replyData(2, { grid_available: false, p_grid_w: 0 });
    await third;
    assert.equal(ui.node("power-grid").hidden, true);
    assert.equal(ui.node("power-battery").hidden, true);
    assert.equal(ui.node("grid-state").textContent, "Grid meter offline");
    assert.equal(ui.node("battery-reading").hidden, true);
});

test("idle battery shows zero watts with storage details and no active flow", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, { p_batt_w: 230, soc: 0, temp: 24.6 });
    await first;
    const battery = ui.node("power-battery");
    assert.equal(battery.parentElement, ui.node("power-inputs"));

    const idle = ui.poll();
    ui.replyData(1, { p_batt_w: 0, soc: 0, temp: 24.6, storage_stale: true });
    await idle;
    assert.equal(battery.parentElement, ui.node("power-outputs"));
    assert.equal(battery.hidden, false);
    assert.equal(ui.node("battery-direction").textContent, "Battery idle");
    assert.equal(ui.node("p_batt").textContent, "0 W");
    assert.equal(ui.node("battery-reading").hidden, false);
    assert.equal(ui.node("soc").textContent, "0%");
    assert.equal(ui.node("battery-temp").textContent, " · 24.6 °C");
    assert.equal(ui.node("battery-stale").hidden, false);
    assert.equal(ui.node("mini-flow-battery").dataset.direction, "off");
});

test("unavailable battery power keeps charge and temperature without showing idle", async () => {
    const ui = dashboard();
    const first = ui.poll();
    ui.replyData(0, { p_batt_w: 0, battery_power_available: false, soc: 71, temp: 24.6 });
    await first;
    assert.equal(ui.node("power-battery").hidden, false);
    assert.equal(ui.node("battery-direction").textContent, "Battery power unavailable");
    assert.equal(ui.node("p_batt").textContent, "— W");
    assert.equal(ui.node("battery-reading").hidden, false);
    assert.equal(ui.node("soc").textContent, "71%");
    assert.equal(ui.node("battery-temp").textContent, " · 24.6 °C");
    assert.equal(ui.node("mini-flow-battery").dataset.direction, "off");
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
    assert.equal(ui.node("polestar-card").hidden, false);
    assert.equal(ui.node("polestar-card-soc").textContent, "0%");
    assert.equal(ui.node("polestar-card-range").hidden, true);
    assert.equal(ui.node("devices-empty").hidden, true);

    const second = ui.poll();
    ui.replyData(1, { polestar: { configured: true, connected: false, verification_required: true } });
    await second;
    assert.equal(ui.node("polestar-card-soc").hidden, true);
    assert.match(ui.node("polestar-card-status").textContent, /Sign in at polestar\.com/);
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
    assert.equal(ui.node("power-battery").hidden, false);
    assert.equal(ui.node("soc").textContent, "72%");
    assert.equal(ui.node("battery-temp").textContent, " · 24.6 °C");
    assert.equal(ui.node("mini-flow").dataset.live, "false");
    assert.deepEqual(ui.node("mini-flow").animationTransitions, []);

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

test("grid stays ahead of battery after reversing direction", async () => {
    const ui = dashboard();
    const grid = ui.node("power-grid");
    const battery = ui.node("power-battery");
    const both = { p_grid_w: 1200, p_batt_w: 500, grid_available: true };

    const first = ui.poll();
    ui.replyData(0, both);
    await first;
    assert.deepEqual(ui.node("power-inputs").children, [grid, battery]);

    const exporter = ui.poll();
    ui.replyData(1, { ...both, p_grid_w: -1200 });
    await exporter;
    assert.deepEqual(ui.node("power-inputs").children, [battery]);

    const importer = ui.poll();
    ui.replyData(2, both);
    await importer;
    assert.deepEqual(ui.node("power-inputs").children, [grid, battery]);
});

test("the compact map follows meter directions and pauses on stale readings", async () => {
    const ui = dashboard();
    const map = ui.node("mini-flow");
    const path = (kind) => ui.node(`mini-flow-${kind}`);
    const directions = () => ["solar", "grid", "battery", "house", "car"]
        .map((kind) => path(kind).dataset.direction);
    const imports = {
        p_pv_w: 4200, p_load_w: -4300, p_grid_w: 1100, p_batt_w: -1000,
        grid_available: true,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 3500 },
    };

    const first = ui.poll();
    ui.replyData(0, imports);
    await first;
    assert.deepEqual(directions(), ["in", "in", "out", "out", "out"]);
    assert.equal(path("grid").attributes["marker-end"], "url(#mini-flow-grid-arrow)");
    assert.equal(path("solar").attributes["marker-end"], "url(#mini-flow-solar-arrow)");
    assert.equal(path("battery").attributes["marker-start"], "url(#mini-flow-battery-arrow)");
    assert.equal(path("car").attributes["marker-start"], "url(#mini-flow-car-arrow)");
    assert.equal(map.dataset.carActive, "true");
    assert.equal(map.dataset.live, "true");

    const exports = {
        p_pv_w: 4200, p_load_w: -1700, p_grid_w: -3000, p_batt_w: 500,
        grid_available: true,
    };
    const stale = ui.poll();
    ui.replyData(1, { ...exports, stale: true });
    await stale;
    assert.deepEqual(directions(), ["in", "in", "out", "out", "out"]);
    assert.equal(map.dataset.live, "false");

    const reordered = ui.poll();
    ui.replyData(2, exports);
    await reordered;
    assert.deepEqual(directions(), ["in", "out", "in", "out", "off"]);
    assert.equal(path("grid").attributes["marker-start"], "url(#mini-flow-grid-arrow)");
    assert.equal(path("grid").attributes["marker-end"], "none");
    assert.equal(path("battery").attributes["marker-end"], "url(#mini-flow-battery-arrow)");
    assert.equal(map.dataset.carActive, "false");
    assert.equal(map.dataset.live, "true");

    const meterOffline = ui.poll();
    ui.replyData(3, { ...exports, grid_available: false });
    await meterOffline;
    assert.equal(path("grid").dataset.direction, "off");
    assert.equal(path("grid").attributes["marker-start"], "none");

    const serverOffline = ui.poll();
    ui.reject(4);
    await serverOffline;
    assert.equal(map.dataset.live, "false");
    assert.deepEqual(map.animationTransitions, ["unpause", "pause", "unpause", "pause"]);
});

test("the compact map keeps the original device positions when meter directions reverse", async () => {
    const ui = dashboard();
    const kinds = ["solar", "house", "grid", "battery", "car"];
    const positions = () => kinds.map((kind) => ui.node(`mini-flow-${kind}-node`).attributes.transform);
    const spokes = () => kinds.map((kind) => ui.node(`mini-flow-${kind}`).attributes.d);
    const meters = { p_pv_w: 4200, p_load_w: -1700, p_grid_w: -3000, p_batt_w: 500 };

    const idle = ui.poll();
    ui.replyData(0, meters);
    await idle;
    assert.deepEqual(positions(), ["translate(59 28)", "translate(181 28)", "translate(59 103)",
        "translate(181 103)", "translate(120 24)"]);
    const idlePositions = positions();
    const idleSpokes = spokes();

    const reversed = ui.poll();
    ui.replyData(1, { ...meters, p_grid_w: 3000, p_batt_w: -500 });
    await reversed;
    assert.equal(ui.node("mini-flow-grid").dataset.direction, "in");
    assert.equal(ui.node("mini-flow-battery").dataset.direction, "out");
    assert.deepEqual(positions(), idlePositions);
    assert.deepEqual(spokes(), idleSpokes);

    const charging = ui.poll();
    ui.replyData(2, {
        ...meters, p_load_w: -5200,
        wattpilot: { configured: true, connected: true, status: "Charging", power_w: 3500 },
    });
    await charging;
    const chargingPositions = ["translate(37 58)", "translate(203 58)", "translate(69 109)",
        "translate(171 109)", "translate(120 24)"];
    assert.deepEqual(positions(), chargingPositions);
    assert.notEqual(spokes()[0], idleSpokes[0]);
    assert.equal(spokes()[4], "M120.0 37.0 L120.0 56.0");

    const stale = ui.poll();
    ui.replyData(3, { ...meters, stale: true });
    await stale;
    assert.deepEqual(positions(), chargingPositions);

    const stopped = ui.poll();
    ui.replyData(4, meters);
    await stopped;
    assert.deepEqual(positions(), idlePositions);
    assert.deepEqual(spokes(), idleSpokes);
});
