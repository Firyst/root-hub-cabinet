const statistics = document.querySelector("[data-statistics-url]");
const statusLine = statistics.querySelector("[data-statistics-status]");
const periods = [...statistics.querySelectorAll("[data-period]")];
const charts = [...statistics.querySelectorAll("[data-chart]")];
const series = {
    cpu: ["cpu"],
    ram: ["ram"],
    disk: ["diskread", "diskwrite"],
    diskspace: ["diskspace"],
    network: ["netin", "netout"],
};
const colours = ["#79e5da", "#f4ca86"];
const number = new Intl.NumberFormat("ru", { notation: "compact", maximumFractionDigits: 1 });
let points = [];
let period = "hour";
let request;

function drawChart(canvas) {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width || !height) {
        return;
    }
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const context = canvas.getContext("2d");
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    context.font = "11px sans-serif";
    const keys = series[canvas.dataset.chart];
    const values = points.flatMap(point => keys.map(key => point[key])).filter(Number.isFinite);

    if (!values.length) {
        if (!statusLine.textContent) {
            context.fillStyle = "#c1d2d1";
            context.textAlign = "center";
            context.fillText("Нет данных", width / 2, height / 2);
        }
        return;
    }

    const max = keys.length === 1 ? 100 : Math.max(1, ...values);
    const left = 34;
    const right = width - 7;
    const top = 10;
    const bottom = height - 23;
    const start = points[0].time;
    const end = points[points.length - 1].time;
    const range = Math.max(1, end - start);

    context.strokeStyle = "#233637";
    context.fillStyle = "#a8bfbe";
    context.textAlign = "right";
    for (const fraction of [0, 0.5, 1]) {
        const y = bottom - fraction * (bottom - top);
        context.beginPath();
        context.moveTo(left, y);
        context.lineTo(right, y);
        context.stroke();
        context.fillText(number.format(fraction * max), left - 6, y + 4);
    }

    const time = new Intl.DateTimeFormat("ru", period === "week"
        ? { day: "numeric", month: "short" }
        : { hour: "2-digit", minute: "2-digit" });
    const ticks = width < 225 ? [0, 1] : [0, 0.5, 1];
    for (const fraction of ticks) {
        context.textAlign = fraction === 0 ? "left" : fraction === 1 ? "right" : "center";
        context.fillText(time.format(new Date((start + fraction * range) * 1000)),
            left + fraction * (right - left), height - 5);
    }

    keys.forEach((key, index) => {
        context.strokeStyle = colours[index];
        context.lineWidth = 1.7;
        context.beginPath();
        let drawing = false;
        for (const point of points) {
            if (!Number.isFinite(point[key])) {
                drawing = false;
                continue;
            }
            const x = left + (point.time - start) / range * (right - left);
            const y = bottom - point[key] / max * (bottom - top);
            if (drawing) {
                context.lineTo(x, y);
            } else {
                context.moveTo(x, y);
                context.lineTo(x + 0.6, y);
            }
            drawing = true;
        }
        context.stroke();
    });
}

function drawCharts() {
    charts.forEach(drawChart);
}

async function loadPeriod(selected, refresh = false) {
    request?.abort();
    const current = new AbortController();
    request = current;
    period = selected;
    if (!refresh) {
        points = [];
        statusLine.textContent = "Загружаем статистику…";
        periods.forEach(button => button.setAttribute("aria-pressed", button.dataset.period === selected));
        drawCharts();
    }

    try {
        const url = new URL(statistics.dataset.statisticsUrl, location.href);
        url.searchParams.set("period", selected);
        const response = await fetch(url, { signal: current.signal, redirect: "error" });
        if (!response.ok) {
            throw new Error("Statistics unavailable");
        }
        const data = await response.json();
        if (current.signal.aborted) {
            return;
        }
        points = data.points;
        statusLine.textContent = data.stale ? "Показаны последние сохранённые данные." : "";
        drawCharts();
    } catch {
        if (!current.signal.aborted) {
            statusLine.textContent = "Не удалось загрузить статистику Proxmox.";
        }
    }
}

periods.forEach(button => button.addEventListener("click", () => loadPeriod(button.dataset.period)));
new ResizeObserver(drawCharts).observe(statistics);
loadPeriod(period);

if (statistics.hasAttribute("data-auto-refresh")) {
    window.setInterval(() => {
        if (document.visibilityState === "visible") {
            loadPeriod(period, true);
        }
    }, 60000);
}
