const MIN_ACTIVE_POWER_W = 15;
const MAX_HEAT_PUMP_POWER_AGE_MS = 6 * 60 * 1000;
const FLOW_KINDS = ["solar", "grid", "battery", "house", "car", "heat-pump"];
let hasFlowLayout = false;

const energyCells = document.querySelectorAll(".energy-table [data-energy-field]");

let latestViessmann;
let hasPowerReadings = false;
let hasEnergyTotals = false;
let nextDataPoll = 0;
let lastHandledDataPoll = 0;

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
    setEnergyStatus(data.history_stale || data.stale);
}

function updateCar(wattpilot, polestar) {
    const wattpilotConfigured = Boolean(wattpilot?.configured);
    const wattpilotConnected = wattpilotConfigured && wattpilot.connected;
    const wattpilotPower = numberFromPower(wattpilot?.power_w);
    const charging = wattpilotConnected && wattpilot.status === "Charging"
        && wattpilotPower >= MIN_ACTIVE_POWER_W;
    document.getElementById("wattpilot-energy-card").hidden = !wattpilotConfigured;
    if (wattpilotConfigured) {
        setText("wattpilot-mode", wattpilotConnected ? wattpilot.mode || "" : "");
        setText("wattpilot-status", wattpilotConnected
            ? wattpilot.status || "Connected" : "Wattpilot unavailable");
        setText("wattpilot-energy-today", formatEnergy(wattpilot.energy_today_kwh));
        setText("wattpilot-energy-7d", formatEnergy(wattpilot.energy_7d_kwh));
    }

    const polestarConfigured = Boolean(polestar?.configured);
    document.getElementById("polestar-card").hidden = !polestarConfigured;
    if (polestarConfigured) {
        const soc = polestar.connected ? optionalNumber(polestar.soc) : null;
        const range = polestar.connected ? optionalNumber(polestar.range_km) : null;
        document.getElementById("polestar-card-soc").hidden = soc === null;
        document.getElementById("polestar-card-range").hidden = range === null;
        if (soc !== null) setText("polestar-card-soc", `${soc.toFixed(0)}%`);
        if (range !== null) setText("polestar-card-range", `${range.toFixed(0)} km range`);

        let status = "Polestar data unavailable";
        if (polestar.verification_required) {
            status = "Sign in at polestar.com and complete verification. The dashboard retries hourly.";
        } else if (polestar.connected) {
            status = polestar.charging_status || "Connected";
        }
        setText("polestar-card-status", status);
    }
    return charging ? wattpilotPower : 0;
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
    document.getElementById("viessmann-water").hidden = waterTemp === null;
    document.getElementById("viessmann-water-stale").hidden = connected || waterTemp === null;
    if (waterTemp !== null) setText("viessmann-water", `${waterTemp.toFixed(1)} °C`);

    const [state, label] = heatPumpActivity(viessmann);
    activity.dataset.state = state;
    setText("viessmann-activity", label);

    const message = viessmann.message === "Connected" ? "" : viessmann.message;
    const statusText = message || (viessmann.authorization_required
        ? "Connect Viessmann to restore readings"
        : connected ? "" : "Viessmann data unavailable");
    setText("viessmann-status", statusText);
    document.getElementById("viessmann-connect").hidden = !viessmann.authorization_required;
}

function updateDeviceNotice(message) {
    const anyDevice = ["viessmann-card", "battery-device-card", "polestar-card", "wattpilot-energy-card"]
        .some((id) => !document.getElementById(id).hidden);
    document.getElementById("devices-empty").hidden = anyDevice;
    if (!anyDevice) setText("devices-empty", message);
}

function markCarReadingsStale() {
    for (const [card, status] of [
        ["wattpilot-energy-card", "wattpilot-status"],
        ["polestar-card", "polestar-card-status"],
    ]) {
        if (!document.getElementById(card).hidden) {
            setText(status, "Last readings · live status unavailable");
        }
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

function pathsBetweenBoxes(from, to) {
    const dx = to.x - from.x;
    const dy = to.y - from.y;
    const distance = Math.hypot(dx, dy);
    if (!distance) return null;
    const ux = dx / distance;
    const uy = dy / distance;
    // Keep each line clear of both tiles.
    const trim = (box) => Math.min(box.halfWidth / Math.abs(ux), box.halfHeight / Math.abs(uy)) + 8;
    const startTrim = trim(from);
    const endTrim = trim(to);
    if (distance <= startTrim + endTrim) return null;
    const start = `${(from.x + ux * startTrim).toFixed(1)} ${(from.y + uy * startTrim).toFixed(1)}`;
    const end = `${(to.x - ux * endTrim).toFixed(1)} ${(to.y - uy * endTrim).toFixed(1)}`;
    return { forward: `M ${start} L ${end}`, reverse: `M ${end} L ${start}` };
}

function layoutFlowDiagram() {
    const board = document.getElementById("power-diagram");
    const svg = document.getElementById("diagram-flow");
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    // Match the board's aspect ratio so paths use the same scale on both axes.
    const width = svg.viewBox.baseVal.width;
    const scale = width / rect.width;
    const viewBox = `0 0 ${width} ${rect.height * scale}`;
    if (svg.getAttribute("viewBox") !== viewBox) svg.setAttribute("viewBox", viewBox);
    const hub = nodeBoxInSvg(document.getElementById("flow-hub"), rect, scale);
    for (const kind of FLOW_KINDS) {
        const track = document.getElementById(`track-${kind}`);
        const node = document.getElementById(`power-${kind}`);
        // The visible tracks run from each device toward the hub.
        const hidden = (kind === "car" && board.dataset.carActive !== "true")
            || (kind === "heat-pump" && board.dataset.heatPumpVisible !== "true");
        const paths = hidden ? null
            : pathsBetweenBoxes(nodeBoxInSvg(node, rect, scale), hub);
        const forward = paths?.forward ?? "";
        const reverse = paths?.reverse ?? "";
        const reverseTrack = document.getElementById(`track-${kind}-reverse`);
        if (track.getAttribute("d") !== forward) track.setAttribute("d", forward);
        if (reverseTrack.getAttribute("d") !== reverse) reverseTrack.setAttribute("d", reverse);
    }
    hasFlowLayout = true;
}

function updateFlowDiagram(inwardPower, heatPumpActive) {
    const board = document.getElementById("power-diagram");
    const carActive = String(Math.abs(inwardPower.car) >= MIN_ACTIVE_POWER_W);
    const heatPumpVisible = String(heatPumpActive);
    const needsLayout = !hasFlowLayout || board.dataset.carActive !== carActive
        || board.dataset.heatPumpVisible !== heatPumpVisible;
    board.dataset.carActive = carActive;
    board.dataset.heatPumpVisible = heatPumpVisible;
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

function getHeatPumpFlow(data, remainingLoad) {
    const reading = data.viessmann;
    const power = reading?.power_w;
    const age = Date.now() - Date.parse(reading?.updated_at);
    if (!reading?.configured || !reading.connected || !(age >= -30_000 && age <= MAX_HEAT_PUMP_POWER_AGE_MS)) {
        return { active: false, power: null };
    }
    const measured = Number.isFinite(power) && power >= 0;
    const running = reading.compressor_active === true || reading.hot_water_charging === true;
    // Use watts as an activity signal only when compressor status is unknown.
    const runningOnPower = typeof reading.compressor_active !== "boolean" && measured && power >= MIN_ACTIVE_POWER_W;
    if (!running && !runningOnPower) {
        return { active: false, power: null };
    }
    if (!measured) {
        return { active: true, power: null, note: "No recent electrical power reading from Viessmann" };
    }
    // The cloud reading and site meter update at different rates. Do not split
    // the load when the reading cannot fit inside the current site total.
    if (data.stale || data.load_derived || power > remainingLoad) {
        return { active: true, power: null, note: "Heat pump reading cannot be split from the current site load" };
    }
    return { active: true, power, note: "Last Viessmann cloud sample; load split is approximate" };
}

function updatePowerReadings(data, carPower) {
    const houseAndCarPower = Math.abs(powerFromData(data, "p_load"));
    // The inverter's total load already includes the Wattpilot. Display the
    // remainder in House so charging power is represented only once.
    const remainingLoad = Math.max(0, houseAndCarPower - (carPower ?? 0));
    const heatPump = getHeatPumpFlow(data, remainingLoad);
    const heatPumpTile = document.getElementById("power-heat-pump");
    heatPumpTile.hidden = !heatPump.active;
    heatPumpTile.dataset.available = String(heatPump.power !== null);
    heatPumpTile.title = heatPump.note ?? "";
    setText("p_heat_pump", heatPump.power === null ? "— W" : formatDisplayPower(heatPump.power));
    const housePower = remainingLoad - (heatPump.power ?? 0);
    const solarPower = Math.abs(powerFromData(data, "p_pv"));
    setText("p_pv", formatDisplayPower(solarPower));
    setText("house-power-label", carPower === null ? "Total load" : "House");
    setText("p_load", formatDisplayPower(housePower));
    document.getElementById("power-car").hidden = (carPower ?? 0) < MIN_ACTIVE_POWER_W;
    setText("p_car", carPower === null ? "— W" : formatDisplayPower(carPower));

    // Fronius: positive P_Grid is import; negative is export.
    const gridPower = powerFromData(data, "p_grid");
    const gridAvailable = data.grid_available !== false;
    document.getElementById("power-grid").dataset.available = String(gridAvailable);
    setText("p_grid", gridAvailable ? formatDisplayPower(gridPower) : "— W");
    setText("grid-direction", !gridAvailable ? "Grid meter offline"
        : Math.abs(gridPower) < MIN_ACTIVE_POWER_W ? "Grid idle"
        : gridPower > 0 ? "Grid import" : "Grid export");

    // This inverter reports positive P_Akku while discharging and negative
    // P_Akku while charging.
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
        "heat-pump": -(heatPump.power ?? 0),
    }, heatPump.active);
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
        if (poll < lastHandledDataPoll) return;
        lastHandledDataPoll = poll;
        receivedData = true;
        latestViessmann = data.viessmann;
        updateViessmann(latestViessmann);
        if (data.error) {
            setFlowLive(false);
            setBatteryReadingsStale(true);
            setEnergyStatus(true);
            setText("power-status", hasPowerReadings
                ? "Inverter unavailable · showing last readings" : "Inverter unavailable");
            markCarReadingsStale();
            updateDeviceNotice("Device readings unavailable");
            return;
        }

        document.getElementById("simulation-badge").hidden = !data.simulation;
        setText("simulation-badge", data.simulation_scenario || "Simulation");
        const carPower = updateCar(data.wattpilot, data.polestar);
        if (!data.stale || !hasPowerReadings) {
            // Fronius may be stale while device telemetry is still arriving.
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
    const observer = new ResizeObserver(layoutFlowDiagram);
    for (const id of ["power-diagram", "flow-hub", ...FLOW_KINDS.map((kind) => `power-${kind}`)]) {
        observer.observe(document.getElementById(id), { box: "border-box" });
    }
    updateClock();
    updateData();
    window.setInterval(updateClock, 1000);
    window.setInterval(updateData, 2000);
});
