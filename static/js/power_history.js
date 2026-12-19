const historyRows = JSON.parse(document.getElementById("history-data").textContent);
const last = historyRows.length - 1;
let selected = historyRows.findLastIndex(row => Object.keys(row).length > 1);

function svgNode(parent, tag, attributes, text) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
    if (text !== undefined) node.textContent = text;
    parent.append(node);
    return node;
}

function powerScale(values) {
    const low = Math.min(0, ...values);
    const high = Math.max(0, ...values);
    const step = [0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50].find(n => n * 6 >= high - low)
        ?? Math.ceil((high - low) / 6);
    return { min: Math.floor(low / step), max: Math.ceil(high / step) || (low ? 0 : 1), step };
}

function createChart(id, definitions) {
    const panel = document.getElementById(id);
    const svg = panel.querySelector("svg");
    const time = panel.querySelector("time");
    const series = [];
    for (const [key, name, color] of definitions) {
        const values = historyRows.map(row => {
            const value = row[key];
            if (!Number.isFinite(value)) return null;
            return key === "export" ? -value : value;
        });
        if (!values.some(Number.isFinite)) continue;
        const button = document.createElement("button");
        button.type = "button";
        button.className = "device-button " + color;
        button.setAttribute("aria-pressed", "true");
        const output = document.createElement("span");
        button.append(name, output);
        panel.querySelector(".legend").append(button);
        const item = { key, name, color, values, output, visible: true };
        series.push(item);
        button.addEventListener("click", () => {
            item.visible = !item.visible;
            button.setAttribute("aria-pressed", String(item.visible));
            draw();
        });
    }
    if (!series.length) {
        svg.remove();
        time.remove();
        panel.querySelector(".empty").hidden = false;
        return null;
    }

    const left = 38;
    let width, x, y, cursor;

    function inspect() {
        const stamp = historyRows[selected].time;
        const label = stamp.slice(0, 10) + " · " + stamp.slice(11, 16) + " UTC" + stamp.slice(19);
        time.dateTime = stamp;
        time.textContent = label;
        cursor.setAttribute("x1", x(selected));
        cursor.setAttribute("x2", x(selected));
        const readings = [];
        for (const item of series) {
            const value = item.values[selected];
            const text = value === null ? "—" : value.toFixed(id === "power" ? 2 : 1).replace(/^-0\.00$/, "0.00");
            item.output.textContent = text;
            if (!item.visible) continue;
            readings.push(item.name + " " + text);
            item.dot.setAttribute("visibility", value === null ? "hidden" : "visible");
            if (value !== null) {
                item.dot.setAttribute("cx", x(selected));
                item.dot.setAttribute("cy", y(value));
            }
        }
        svg.setAttribute("aria-valuenow", selected);
        svg.setAttribute("aria-valuetext", [label, ...readings].join(", "));
    }

    function draw() {
        svg.replaceChildren();
        const active = series.filter(item => item.visible);
        const { min, max, step } = id === "soc" ? { min: 0, max: 4, step: 25 }
            : powerScale(active.flatMap(item => item.values).filter(Number.isFinite));
        width = Math.max(1, svg.clientWidth - left - 21);
        const bottom = svg.clientHeight - 26;
        x = i => left + i / last * width;
        y = value => 12 + (max - value / step) / (max - min) * (bottom - 12);
        for (let i = min; i <= max; i++) {
            const top = y(i * step);
            svgNode(svg, "line", { x1: left, x2: x(last), y1: top, y2: top, class: i ? "" : "zero" });
            svgNode(svg, "text", { x: left - 8, y: top + 4, "text-anchor": "end" }, Number((i * step).toFixed(1)));
        }
        const ticks = width > 650 ? 8 : width > 280 ? 4 : 2;
        for (let tick = 0; tick <= ticks; tick++) {
            const index = Math.min(last, tick * historyRows.length / ticks);
            const pos = x(index);
            svgNode(svg, "line", { x1: pos, x2: pos, y1: 12, y2: bottom });
            svgNode(svg, "text", { x: pos, y: bottom + 19, "text-anchor": "middle" },
                historyRows[index].time.slice(11, 16));
        }
        for (const item of active) {
            // Polestar normally reports every ten minutes. Do not bridge longer outages.
            const maxGap = item.key === "car_soc" ? 3 : 1;
            let previous = -Infinity;
            let path = "";
            item.values.forEach((value, i) => {
                if (value === null) return;
                const start = i - previous > maxGap;
                path += (start ? "M" : "L") + x(i).toFixed(2) + " " + y(value).toFixed(2);
                if (start) path += "h0.01"; // Show a single isolated reading as a round point.
                previous = i;
            });
            svgNode(svg, "path", { class: item.color, d: path });
        }
        cursor = svgNode(svg, "line", { class: "cursor", y1: 12, y2: bottom });
        for (const item of active) item.dot = svgNode(svg, "circle", { class: item.color, r: 4 });
        inspect();
    }

    function point(event) {
        const pos = event.clientX - svg.getBoundingClientRect().left - left;
        selectInterval(Math.round(pos / width * last));
    }
    svg.addEventListener("pointermove", point);
    svg.addEventListener("pointerdown", point);
    svg.addEventListener("keydown", event => {
        const keys = { ArrowLeft: selected - 1, ArrowRight: selected + 1,
            ArrowDown: selected - 1, ArrowUp: selected + 1, Home: 0, End: last };
        if (!Object.hasOwn(keys, event.key)) return;
        event.preventDefault();
        selectInterval(keys[event.key]);
    });
    draw();
    new ResizeObserver(draw).observe(svg);
    return inspect;
}

const inspectors = [
    createChart("power", [
        ["solar", "Solar", "solar-reading"],
        ["load", "Total load", "house-reading"],
        ["import", "Grid import", "grid-reading"],
        ["export", "Grid export", "export-reading"],
        ["battery", "Battery", "battery-reading"],
        ["car", "Car charging", "car-reading"],
    ]),
    createChart("soc", [
        ["home_soc", "Home battery", "battery-reading"],
        ["car_soc", "Polestar", "car-reading"],
    ]),
].filter(Boolean);

function selectInterval(index) {
    selected = Math.min(last, Math.max(0, index));
    for (const inspect of inspectors) inspect();
}
