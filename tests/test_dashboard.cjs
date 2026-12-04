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
            textWrites: 0,
            text: "",
            get textContent() { return this.text; },
            set textContent(value) { this.text = value; this.textWrites++; },
        },
    ]));
    const requests = [];
    const context = {
        window: { addEventListener() {} },
        document: { getElementById: (id) => nodes.get(id) },
        console: { error() {} },
        fetch: () => new Promise((resolve, reject) => requests.push({ resolve, reject })),
    };
    runInNewContext(script, context);
    return {
        poll: context.updateData,
        updateHeatPump: context.updateViessmann,
        node: (id) => nodes.get(id),
        reject: (index) => requests[index].reject(new Error("Network unavailable")),
        reply: (index, viessmann) => requests[index].resolve({
            ok: true,
            // A solar outage must not prevent the Viessmann card from updating.
            json: async () => ({ error: "Inverter unavailable", viessmann }),
        }),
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
    const timestamp = ui.node("viessmann-fetched").textContent;
    assert.equal(status.textContent, expired.message);
    assert.equal(ui.node("viessmann-connect").hidden, false);
    ui.updateHeatPump({ ...expired, updated_at: "2026-12-04T10:05:00Z" });
    assert.equal(status.textWrites, 1);
    assert.notEqual(ui.node("viessmann-fetched").textContent, timestamp);
});
