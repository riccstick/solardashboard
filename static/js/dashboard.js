const MIN_ACTIVE_POWER_W = 15;

const MINI_FLOW_HUB = [120, 69];
const MINI_FLOW_LAYOUTS = {
    idle: { solar: [59, 28], house: [181, 28], grid: [59, 103], battery: [181, 103], car: [120, 24] },
    charging: { solar: [37, 58], house: [203, 58], grid: [69, 109], battery: [171, 109], car: [120, 24] },
};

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
    setText("viessmann-water-label", !connected && waterTemp !== null
        ? "Hot water · last reading" : "Hot water");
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
    const anyDevice = ["viessmann-card", "polestar-card", "wattpilot-energy-card"]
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

function showDirectionalReading(kind, side, label, power) {
    const row = document.getElementById(`power-${kind}`);
    row.hidden = !side;
    if (!side) return;
    const lane = document.getElementById(`power-${side}`);
    if (row.parentElement !== lane) {
        const battery = document.getElementById("power-battery");
        if (kind === "grid" && battery.parentElement === lane) lane.insertBefore(row, battery);
        else lane.append(row);
    }
    setText(`${kind}-direction`, label);
    setText(kind === "grid" ? "p_grid" : "p_batt", power === null ? "— W" : formatDisplayPower(power));
}

function setMiniFlowLive(live) {
    const map = document.getElementById("mini-flow");
    if (map.dataset.live === String(live)) return;
    map.dataset.live = String(live);
    if (live) map.unpauseAnimations?.();
    else map.pauseAnimations?.();
}

function layoutMiniFlow(carActive) {
    const [hubX, hubY] = MINI_FLOW_HUB;
    const layout = MINI_FLOW_LAYOUTS[carActive ? "charging" : "idle"];
    for (const [kind, [x, y]] of Object.entries(layout)) {
        document.getElementById(`mini-flow-${kind}-node`).setAttribute("transform", `translate(${x} ${y})`);

        // Keep arrowheads clear of the circles at both ends of each spoke.
        const dx = hubX - x;
        const dy = hubY - y;
        const trim = 13 / Math.hypot(dx, dy);
        const start = `${(x + dx * trim).toFixed(1)} ${(y + dy * trim).toFixed(1)}`;
        const end = `${(hubX - dx * trim).toFixed(1)} ${(hubY - dy * trim).toFixed(1)}`;
        document.getElementById(`mini-flow-${kind}`).setAttribute("d", `M${start} L${end}`);
    }
}

function updateMiniFlow({ solar, grid, battery, house, car }) {
    const map = document.getElementById("mini-flow");
    const carActive = car >= MIN_ACTIVE_POWER_W;
    if (map.dataset.carActive !== String(carActive)) {
        layoutMiniFlow(carActive);
        map.dataset.carActive = String(carActive);
    }

    const inwardPower = { solar, grid, battery, house: -house, car: -car };
    for (const [kind, power] of Object.entries(inwardPower)) {
        const path = document.getElementById(`mini-flow-${kind}`);
        const direction = Math.abs(power) < MIN_ACTIVE_POWER_W ? "off" : power > 0 ? "in" : "out";
        if (path.dataset.direction === direction) continue;
        // The SVG paths are all drawn from each device toward the hub.
        path.dataset.direction = direction;
        const arrow = `url(#mini-flow-${kind}-arrow)`;
        path.setAttribute("marker-end", direction === "in" ? arrow : "none");
        path.setAttribute("marker-start", direction === "out" ? arrow : "none");
    }
}

function updatePowerReadings(data, carPower) {
    const houseAndCarPower = Math.abs(powerFromData(data, "p_load"));
    // The inverter's total load already includes the Wattpilot. Display the
    // remainder in House so charging power is represented only once.
    const housePower = Math.max(0, houseAndCarPower - (carPower ?? 0));
    const solarPower = Math.abs(powerFromData(data, "p_pv"));
    setText("p_pv", formatDisplayPower(solarPower));
    setText("house-power-label", carPower === null ? "Total load" : "House");
    setText("mini-flow-house-label", carPower === null ? "Load" : "House");
    setText("p_load", formatDisplayPower(housePower));
    document.getElementById("power-car").hidden = (carPower ?? 0) < MIN_ACTIVE_POWER_W;
    setText("p_car", carPower === null ? "— W" : formatDisplayPower(carPower));

    // Fronius: positive P_Grid is import; negative is export.
    const gridPower = powerFromData(data, "p_grid");
    const gridAvailable = data.grid_available !== false;
    const gridActive = gridAvailable && Math.abs(gridPower) >= MIN_ACTIVE_POWER_W;
    showDirectionalReading("grid", gridActive ? (gridPower > 0 ? "inputs" : "outputs") : null,
        gridPower > 0 ? "Grid import" : "Grid export", gridPower);
    document.getElementById("grid-state").hidden = gridActive;
    if (!gridActive) setText("grid-state", gridAvailable ? "Grid idle" : "Grid meter offline");

    // This inverter reports positive P_Akku while discharging and negative
    // P_Akku while charging.
    const batteryPower = data.battery_power_available === false ? null : powerFromData(data, "p_batt");
    const batteryActive = batteryPower !== null && Math.abs(batteryPower) >= MIN_ACTIVE_POWER_W;
    const soc = optionalNumber(data.soc);
    const temp = optionalNumber(data.temp);
    const hasBatteryDetails = soc !== null || temp !== null;
    const batterySide = batteryActive && batteryPower > 0 ? "inputs"
        : batteryActive || hasBatteryDetails ? "outputs" : null;
    const batteryLabel = batteryPower === null ? "Battery power unavailable"
        : !batteryActive ? "Battery idle"
        : batteryPower > 0 ? "Battery discharging" : "Battery charging";
    showDirectionalReading("battery", batterySide, batteryLabel, batteryPower);
    updateMiniFlow({
        solar: solarPower, grid: gridAvailable ? gridPower : 0, battery: batteryPower ?? 0,
        house: housePower, car: carPower ?? 0,
    });

    document.getElementById("battery-reading").hidden = !hasBatteryDetails;
    document.getElementById("soc").hidden = soc === null;
    if (soc !== null) setText("soc", `${Math.max(0, Math.min(100, soc)).toFixed(1).replace(/\.0$/, "")}%`);
    document.getElementById("battery-temp").hidden = temp === null;
    if (temp !== null) setText("battery-temp", `${soc === null ? "" : " · "}${temp.toFixed(1)} °C`);
    document.getElementById("battery-stale").hidden = !data.storage_stale;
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
            setMiniFlowLive(false);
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
        setMiniFlowLive(!data.stale);
        setText("power-status", data.stale ? "Showing last readings" : "");
        updateDeviceNotice("No devices configured");
        renderEnergyTotals(data);
    } catch (error) {
        if (poll < lastHandledDataPoll) return;
        lastHandledDataPoll = poll;
        if (!receivedData) {
            setMiniFlowLive(false);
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
    updateClock();
    updateData();
    window.setInterval(updateClock, 1000);
    window.setInterval(updateData, 2000);
});
