const SVG_NS = "http://www.w3.org/2000/svg";
const MIN_ACTIVE_POWER_W = 15;
const FLOW_LEG_DURATION_SECONDS = 1.8;
const FLOW_CYCLE_DURATION_SECONDS = FLOW_LEG_DURATION_SECONDS * 2;

const FLOW_CONFIG = {
    pv: { node: "#pv .circle", track: "track-pv", layer: "flow-pv" },
    house: { node: "#house .circle", track: "track-house", layer: "flow-house" },
    battery: { node: "#battery .circle", track: "track-battery", layer: "flow-battery" },
    grid: { node: "#grid .circle", track: "track-grid", layer: "flow-grid" },
    car: { node: "#car .circle", track: "track-car", layer: "flow-car" },
};

const flowState = new Map();
let flowPaths = {};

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
    const energy = Number(value);
    return `${Number.isFinite(energy) ? energy.toFixed(2) : "0.00"} kWh`;
}

function formatPercentage(value) {
    const percentage = Number(value);
    return Number.isFinite(percentage) ? `${percentage.toFixed(1)} %` : "-- %";
}

function setPeriodValues(period24h, period7d) {
    if (!period24h || !period7d) return;
    const values = [
        ["energy-used", "energy_used_kwh", formatEnergy],
        ["energy-exported", "energy_exported_kwh", formatEnergy],
        ["energy-imported", "energy_imported_kwh", formatEnergy],
        ["solar-generated", "solar_generated_kwh", formatEnergy],
        ["direct-solar", "direct_solar_kwh", formatEnergy],
        ["self-sufficiency", "self_sufficiency_pct", formatPercentage],
    ];
    values.forEach(([id, key, formatter]) => {
        document.getElementById(`${id}-today`).textContent = formatter(period24h[key]);
        document.getElementById(`${id}-7d`).textContent = `7 days: ${formatter(period7d[key])}`;
    });
}

function updateCar(wattpilot, polestar) {
    const wattpilotConfigured = Boolean(wattpilot?.configured);
    const polestarConfigured = Boolean(polestar?.configured);
    const configured = wattpilotConfigured || polestarConfigured;
    const charging = wattpilotConfigured && wattpilot.connected && wattpilot.status === "Charging"
        && numberFromPower(wattpilot.power_w) >= MIN_ACTIVE_POWER_W;
    const carNode = document.getElementById("car");
    const carTrack = document.getElementById("track-car");
    const energyCard = document.getElementById("wattpilot-energy-card");
    const diagram = document.querySelector(".diagram-board");

    const layoutChanged = diagram?.classList.contains("has-car") !== charging;
    diagram?.classList.toggle("has-car", charging);
    carNode?.classList.toggle("is-visible", charging);
    carTrack?.classList.toggle("is-visible", charging);
    if (layoutChanged) calculateFlowPaths();
    if (energyCard) energyCard.hidden = !configured;
    if (!configured) return { charging: false, power: 0 };

    if (wattpilotConfigured) {
        document.getElementById("wattpilot-energy-today").textContent =
            formatEnergy(wattpilot.energy_today_kwh);
        document.getElementById("wattpilot-energy-7d").textContent =
            `7 days: ${formatEnergy(wattpilot.energy_7d_kwh)}`;
    }
    const polestarCard = document.getElementById("polestar-card");
    const soc = Number(polestar?.soc);
    const range = Number(polestar?.range_km);
    if (polestarCard) {
        polestarCard.hidden = !polestarConfigured;
        document.getElementById("polestar-card-soc").textContent =
            polestar?.connected && Number.isFinite(soc) ? `${soc.toFixed(0)} %` : "-- %";
        document.getElementById("polestar-card-range").textContent =
            `Range: ${polestar?.connected && Number.isFinite(range) ? range.toFixed(0) : "--"} km`;
        let status = "Polestar data unavailable";
        if (polestar?.verification_required) {
            status = "Sign in at polestar.com and complete verification. The dashboard retries hourly.";
        } else if (polestar?.connected) {
            status = `Status: ${polestar.charging_status || "Connected"}`;
        }
        document.getElementById("polestar-card-status").textContent = status;
    }
    document.getElementById("polestar-soc").textContent = Number.isFinite(soc)
        ? `${soc.toFixed(0)}%`
        : "--%";
    const power = charging ? numberFromPower(wattpilot.power_w) : 0;
    document.getElementById("p_car").textContent = formatDisplayPower(power);
    return { charging, power };
}

function optionalNumber(value) {
    if (value === null || value === undefined || value === "") return null;
    const result = Number(value);
    return Number.isFinite(result) ? result : null;
}

function updateViessmann(viessmann) {
    const card = document.getElementById("viessmann-card");
    const history = document.getElementById("viessmann-history");
    const configured = Boolean(viessmann?.configured);
    card.hidden = !configured;
    history.hidden = !configured;
    if (!configured) return;

    const temperature = (value) => {
        const number = optionalNumber(value);
        return number === null ? "--" : `${number.toFixed(1)} °C`;
    };
    const activity = (value) => value === true ? "On" : value === false ? "Off" : "--";
    const power = optionalNumber(viessmann.power_w);
    const energy = optionalNumber(viessmann.energy_today_kwh);
    document.getElementById("viessmann-model").textContent = viessmann.model || "Viessmann heating";
    document.getElementById("viessmann-water").textContent =
        `Hot water: ${temperature(viessmann.hot_water_temp_c)}`;
    document.getElementById("viessmann-temperatures").textContent =
        `Supply: ${temperature(viessmann.supply_temp_c)} · Outside: ${temperature(viessmann.outside_temp_c)}`;
    const powerText = power === null
        ? "Electrical power: not reported"
        : `Electrical power: ${formatDisplayPower(power)}`;
    document.getElementById("viessmann-power").textContent =
        `${powerText}${energy === null ? "" : ` · Today: ${energy.toFixed(2)} kWh`}`;
    const heatingToday = optionalNumber(viessmann.heating_today_kwh);
    const waterToday = optionalNumber(viessmann.hot_water_today_kwh);
    const heatingWeek = optionalNumber(viessmann.compressor_heating_week_kwh);
    const waterWeek = optionalNumber(viessmann.compressor_hot_water_week_kwh);
    const formatKwh = (value) => value === null ? "--" : `${value.toFixed(2)} kWh`;
    const breakdown = document.getElementById("viessmann-energy-breakdown");
    breakdown.hidden = heatingToday === null && waterToday === null;
    breakdown.textContent = `Today · Heating: ${formatKwh(heatingToday)} · Hot water: ${formatKwh(waterToday)}`;
    const week = document.getElementById("viessmann-compressor-week");
    week.hidden = heatingWeek === null && waterWeek === null;
    week.textContent = `Compressor 0 this week · Heating: ${formatKwh(heatingWeek)} · Hot water: ${formatKwh(waterWeek)}`;
    document.getElementById("viessmann-operation").textContent =
        `Compressor: ${activity(viessmann.compressor_active)} · Hot water: ${activity(viessmann.hot_water_charging)}`;
    let status = viessmann.message || "Viessmann data unavailable";
    if (viessmann.updated_at) {
        const updated = new Date(viessmann.updated_at);
        if (!Number.isNaN(updated.getTime())) {
            status += ` · Fetched ${updated.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
        }
    }
    document.getElementById("viessmann-status").textContent = status;
    document.getElementById("viessmann-connect").hidden = !viessmann.authorization_required;
}

function formatSiteHour(value) {
    const date = new Date(`${value.slice(0, 19)}Z`);
    if (Number.isNaN(date.getTime())) return "--";
    const label = date.toLocaleString([], {
        timeZone: "UTC", weekday: "short", hour: "2-digit", minute: "2-digit",
    });
    const offset = value.slice(19);
    return offset ? `${label} UTC${offset}` : label;
}

async function updateViessmannHistory() {
    const details = document.getElementById("viessmann-history-details");
    if (!details.open) return;
    const rows = document.getElementById("viessmann-history-rows");
    try {
        const response = await fetch("/history/viessmann", { cache: "no-store" });
        if (!response.ok) throw new Error("History unavailable");
        const data = await response.json();
        const weekly = document.getElementById("viessmann-history-period").value === "week";
        const fragment = document.createDocumentFragment();
        const energy = (value) => {
            const number = optionalNumber(value);
            return number === null ? "--" : `${number.toFixed(2)} kWh`;
        };
        const samples = (active, count) => count > 0 ? `${active} / ${count}` : "--";
        (weekly ? data.hourly_profile : data.hours).forEach((hour) => {
            const power = optionalNumber(hour.average_power_w);
            const values = [
                weekly ? hour.hour : formatSiteHour(hour.hour),
                weekly && hour.paired_hours
                    ? `${energy(hour.solar_kwh)} (${hour.paired_hours} h)` : energy(hour.solar_kwh),
                energy(hour.exported_kwh),
                power === null ? "--" : formatDisplayPower(power),
                samples(hour.compressor_active_samples, hour.compressor_samples),
                samples(hour.hot_water_active_samples, hour.hot_water_samples),
            ];
            const row = document.createElement("tr");
            values.forEach((value) => {
                const cell = document.createElement("td");
                cell.textContent = value;
                row.appendChild(cell);
            });
            fragment.appendChild(row);
        });
        rows.replaceChildren(fragment);
    } catch (error) {
        console.error("Could not update heat pump history:", error);
    }
}

function cometScaleForPower(power) {
    // Use 2 kW as the normal size. Square-root scaling makes the difference
    // visible without allowing high-power flows to overwhelm the diagram.
    return Math.max(1.2, Math.min(2.5, Math.sqrt(Math.abs(power) / 2000)));
}

function applyCometScale(comet, scale) {
    const outerTail = comet.querySelector(".flow-comet__tail--outer");
    const innerTail = comet.querySelector(".flow-comet__tail--inner");
    const head = comet.querySelector(".flow-comet__head");
    outerTail?.setAttribute("cx", `${-15 * scale}`);
    outerTail?.setAttribute("rx", `${18 * scale}`);
    outerTail?.setAttribute("ry", `${4 * scale}`);
    innerTail?.setAttribute("cx", `${-9 * scale}`);
    innerTail?.setAttribute("rx", `${13 * scale}`);
    innerTail?.setAttribute("ry", `${5 * scale}`);
    head?.setAttribute("r", `${6 * scale}`);
}

function reversePath(path) {
    const points = path.match(/-?\d+(?:\.\d+)?/g);
    if (!points || points.length !== 4) return path;
    return `M ${points[2]} ${points[3]} L ${points[0]} ${points[1]}`;
}

function elementCircleInSvg(element, svgRect, scaleX, scaleY) {
    const rect = element.getBoundingClientRect();
    return {
        x: (rect.left + rect.width / 2 - svgRect.left) * scaleX,
        y: (rect.top + rect.height / 2 - svgRect.top) * scaleY,
        radius: (Math.min(rect.width * scaleX, rect.height * scaleY) / 2) + 8,
    };
}

function pathBetweenCircles(from, to) {
    const dx = to.x - from.x;
    const dy = to.y - from.y;
    const distance = Math.hypot(dx, dy) || 1;
    const ux = dx / distance;
    const uy = dy / distance;
    const start = { x: from.x + ux * from.radius, y: from.y + uy * from.radius };
    const end = { x: to.x - ux * to.radius, y: to.y - uy * to.radius };
    return `M ${start.x.toFixed(1)} ${start.y.toFixed(1)} L ${end.x.toFixed(1)} ${end.y.toFixed(1)}`;
}

function calculateFlowPaths() {
    const svg = document.querySelector(".diagram-flow");
    const hubElement = document.querySelector(".hub-outer");
    if (!svg || !hubElement) return;

    const svgRect = svg.getBoundingClientRect();
    if (!svgRect.width || !svgRect.height) return;

    const viewBox = svg.viewBox.baseVal;
    const scaleX = viewBox.width / svgRect.width;
    const scaleY = viewBox.height / svgRect.height;
    const hub = elementCircleInSvg(hubElement, svgRect, scaleX, scaleY);

    Object.entries(FLOW_CONFIG).forEach(([name, config]) => {
        const nodeElement = document.querySelector(config.node);
        if (!nodeElement) return;
        const node = elementCircleInSvg(nodeElement, svgRect, scaleX, scaleY);
        flowPaths[name] = pathBetweenCircles(node, hub);
        document.getElementById(config.track)?.setAttribute("d", flowPaths[name]);
    });

    // Force active animations to adopt paths recalculated after a resize.
    flowState.clear();
}

function createAnimatedComet(layer, path, colorClass, scale, stage) {
    layer.replaceChildren();
    const isInbound = stage === "inbound";
    const comet = document.createElementNS(SVG_NS, "g");
    comet.setAttribute("class", `flow-comet ${colorClass}`);

    const outerTail = document.createElementNS(SVG_NS, "ellipse");
    outerTail.setAttribute("class", "flow-comet__tail flow-comet__tail--outer");

    const innerTail = document.createElementNS(SVG_NS, "ellipse");
    innerTail.setAttribute("class", "flow-comet__tail flow-comet__tail--inner");

    const head = document.createElementNS(SVG_NS, "circle");
    head.setAttribute("class", "flow-comet__head");

    const motion = document.createElementNS(SVG_NS, "animateMotion");
    motion.setAttribute("dur", `${FLOW_CYCLE_DURATION_SECONDS}s`);
    motion.setAttribute("repeatCount", "indefinite");
    motion.setAttribute("begin", "0s");
    motion.setAttribute("path", path);
    motion.setAttribute("calcMode", "linear");
    motion.setAttribute("keyPoints", isInbound ? "0;1;1" : "0;0;1");
    motion.setAttribute("keyTimes", "0;0.5;1");
    motion.setAttribute("rotate", "auto");

    const visibility = document.createElementNS(SVG_NS, "animate");
    visibility.setAttribute("attributeName", "opacity");
    visibility.setAttribute("dur", `${FLOW_CYCLE_DURATION_SECONDS}s`);
    visibility.setAttribute("repeatCount", "indefinite");
    visibility.setAttribute("begin", "0s");
    visibility.setAttribute("calcMode", "discrete");
    visibility.setAttribute("values", isInbound ? "1;0;1" : "0;1;0");
    visibility.setAttribute("keyTimes", "0;0.5;1");

    comet.appendChild(outerTail);
    comet.appendChild(innerTail);
    comet.appendChild(head);
    applyCometScale(comet, scale);
    comet.appendChild(motion);
    comet.appendChild(visibility);
    layer.appendChild(comet);
}

function setFlow(name, active, direction, colorClass, power) {
    const config = FLOW_CONFIG[name];
    const layer = document.getElementById(config.layer);
    const basePath = flowPaths[name];
    if (!layer || !basePath) return;

    const scale = cometScaleForPower(power);
    const path = direction === "to-node" ? reversePath(basePath) : basePath;
    const stage = direction === "to-hub" ? "inbound" : "outbound";
    const signature = active ? `${path}|${colorClass}|${stage}` : "off";
    if (flowState.get(name) === signature) {
        const comet = layer.querySelector(".flow-comet");
        if (comet) applyCometScale(comet, scale);
        return;
    }

    flowState.set(name, signature);
    if (!active) layer.replaceChildren();
    else createAnimatedComet(layer, path, colorClass, scale, stage);
}

function updateClock() {
    const now = new Date();
    document.getElementById("clock-time").textContent = now.toLocaleTimeString([], {
        hour: "2-digit", minute: "2-digit", second: "2-digit",
    });
    document.getElementById("clock-date").textContent = now.toLocaleDateString([], {
        weekday: "long", year: "numeric", month: "long", day: "numeric",
    });
}

async function updateData() {
    try {
        const response = await fetch("/data", { cache: "no-store" });
        if (!response.ok) throw new Error(`Data request failed (${response.status})`);
        const data = await response.json();
        updateViessmann(data.viessmann);
        if (data.error) throw new Error(data.error);
        const simulationBadge = document.getElementById("simulation-badge");
        if (simulationBadge) {
            simulationBadge.hidden = !data.simulation;
            simulationBadge.textContent = data.simulation_scenario || "Simulation";
        }

        const pvPower = powerFromData(data, "p_pv");
        const totalLoadPower = Math.abs(powerFromData(data, "p_load"));
        const gridPower = powerFromData(data, "p_grid");
        const batteryPower = powerFromData(data, "p_batt");
        const gridAvailable = data.grid_available !== false;
        const carCharging = updateCar(data.wattpilot, data.polestar);
        // The inverter's total load already includes the Wattpilot. Display the
        // remainder in Home so charging power is represented only once.
        const housePower = Math.max(0, totalLoadPower - carCharging.power);

        document.getElementById("p_pv").textContent = formatDisplayPower(pvPower);
        document.getElementById("p_load").textContent = formatDisplayPower(housePower);
        document.getElementById("p_grid").textContent = gridAvailable
            ? formatDisplayPower(gridPower)
            : "Offline";
        document.getElementById("p_batt").textContent = formatDisplayPower(batteryPower);
        const gridCircle = document.querySelector("#grid .circle");
        const gridCaption = document.querySelector("#grid .node-caption");
        gridCircle?.classList.toggle("is-offline", !gridAvailable);
        gridCaption?.classList.toggle("is-offline", !gridAvailable);
        if (gridCaption) gridCaption.textContent = gridAvailable ? "Grid" : "Grid meter offline";

        const soc = Math.max(0, Math.min(100, numberFromPower(data.soc)));
        document.getElementById("soc").textContent = `${soc.toFixed(1).replace(".0", "")}%`;
        document.getElementById("batteryFill").style.height = `${soc}%`;

        const temperature = data.temp === null || data.temp === "" ? Number.NaN : Number(data.temp);
        document.getElementById("battery-temp").textContent = Number.isFinite(temperature)
            ? `${temperature.toFixed(1)} °C`
            : "-- °C";
        setPeriodValues(data.rolling_24h, data.rolling_7d);

        const active = (power) => Math.abs(power) >= MIN_ACTIVE_POWER_W;
        setFlow("pv", active(pvPower), "to-hub", "flow-dot--pv", pvPower);
        setFlow("house", active(housePower), "to-node", "flow-dot--house", housePower);

        // This inverter reports positive P_Akku while discharging and negative
        // P_Akku while charging.
        setFlow("battery", active(batteryPower), batteryPower > 0 ? "to-hub" : "to-node",
            batteryPower > 0 ? "flow-dot--battery-discharge" : "flow-dot--battery-charge", batteryPower);

        // Fronius: positive P_Grid is import; negative is export.
        setFlow("grid", gridAvailable && active(gridPower), gridPower > 0 ? "to-hub" : "to-node",
            gridPower > 0 ? "flow-dot--grid-import" : "flow-dot--grid-export", gridPower);
        setFlow("car", carCharging.charging, "to-node", "flow-dot--car", carCharging.power);
    } catch (error) {
        console.error("Could not update dashboard:", error);
    }
}

window.addEventListener("DOMContentLoaded", () => {
    calculateFlowPaths();
    updateClock();
    updateData();
    window.setInterval(updateClock, 1000);
    window.setInterval(updateData, 2000);
    window.setInterval(updateViessmannHistory, 60000);
    document.getElementById("viessmann-history-details").addEventListener("toggle", updateViessmannHistory);
    document.getElementById("viessmann-history-period").addEventListener("change", updateViessmannHistory);

    let resizeTimer;
    window.addEventListener("resize", () => {
        window.clearTimeout(resizeTimer);
        resizeTimer = window.setTimeout(() => {
            calculateFlowPaths();
            updateData();
        }, 120);
    });
});
