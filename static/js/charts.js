// Chart.js visualizations for HUD analytics and Market Trends
import { state } from "./state.js";

function renderDoughnutChart(id, labels, data, colors) {
  const ctx = document.getElementById(id);
  if (!ctx || typeof Chart === "undefined") return;
  if (state.charts[id]) state.charts[id].destroy();
  state.charts[id] = new Chart(ctx, {
    type: "doughnut",
    data: { labels, datasets: [{ data, backgroundColor: colors, borderWidth: 0 }] },
    options: {
      responsive: true,
      plugins: { legend: { position: "bottom", labels: { font: { size: 11 }, padding: 8 } } },
      cutout: "65%",
    },
  });
}

function renderBarChart(id, labels, data, gridColor, color = "rgba(0,212,136,0.6)") {
  const ctx = document.getElementById(id);
  if (!ctx || typeof Chart === "undefined") return;
  if (state.charts[id]) state.charts[id].destroy();
  state.charts[id] = new Chart(ctx, {
    type: "bar",
    data: { labels, datasets: [{ data, backgroundColor: color, borderRadius: 4 }] },
    options: {
      responsive: true,
      plugins: { legend: { display: false } },
      scales: {
        x: { ticks: { font: { size: 9 } }, grid: { color: gridColor } },
        y: { grid: { color: gridColor } },
      },
    },
  });
}

function renderLineChart(id, labels, data, gridColor) {
  const ctx = document.getElementById(id);
  if (!ctx || typeof Chart === "undefined") return;
  if (state.charts[id]) state.charts[id].destroy();
  state.charts[id] = new Chart(ctx, {
    type: "line",
    data: {
      labels,
      datasets: [{
        data,
        borderColor: "#00d488",
        backgroundColor: "rgba(0,212,136,0.1)",
        fill: true,
        tension: 0.4,
        pointRadius: 3,
      }],
    },
    options: {
      responsive: true,
      plugins: { legend: { display: false } },
      scales: {
        x: { ticks: { font: { size: 9 }, maxTicksLimit: 8 }, grid: { color: gridColor } },
        y: { grid: { color: gridColor } },
      },
    },
  });
}

export function renderCharts(s) {
  const isDark = document.documentElement.getAttribute("data-theme") === "dark";
  const textColor = isDark ? "#94a3b8" : "#475569";
  const gridColor = isDark ? "rgba(255,255,255,0.05)" : "rgba(0,0,0,0.05)";
  if (typeof Chart !== "undefined") Chart.defaults.color = textColor;

  const typeData = s.by_type || {};
  renderDoughnutChart("chart-type", Object.keys(typeData), Object.values(typeData), ["#00d488", "#3b82f6", "#a855f7", "#f59e0b"]);

  const topDomains = s.top_domains || {};
  renderBarChart("chart-domain", Object.keys(topDomains).slice(0, 8), Object.values(topDomains).slice(0, 8), gridColor);

  const history = s.job_history || [];
  renderLineChart("chart-timeline", history.map((h) => h.day), history.map((h) => h.count), gridColor);

  const seniorityData = s.by_seniority || {};
  const seniorityColors = {
    internship: "#00d488",
    fresher: "#10b981",
    junior: "#22c55e",
    associate: "#06b6d4",
    mid: "#3b82f6",
    senior: "#f59e0b",
    lead: "#f97316",
    manager: "#ef4444",
  };
  renderDoughnutChart(
    "chart-seniority",
    Object.keys(seniorityData),
    Object.values(seniorityData),
    Object.keys(seniorityData).map((k) => seniorityColors[k] || "#94a3b8"),
  );

  const catData = s.by_company_category || {};
  if (Object.keys(catData).length && document.getElementById("chart-category")) {
    renderDoughnutChart(
      "chart-category",
      Object.keys(catData),
      Object.values(catData),
      ["#3b82f6", "#00d488", "#f59e0b", "#ec4899", "#14b8a6", "#64748b"],
    );
  }
}

export function renderTrendsCharts(data) {
  if (typeof Chart === "undefined") return;
  const isDark = document.documentElement.getAttribute("data-theme") !== "light";
  const gridColor = isDark ? "rgba(255,255,255,0.05)" : "rgba(0,0,0,0.05)";

  const topComps = data.top_companies || [];
  const compCtx = document.getElementById("chart-trends-companies");
  if (compCtx && topComps.length) {
    if (state.charts["chart-trends-companies"]) state.charts["chart-trends-companies"].destroy();
    state.charts["chart-trends-companies"] = new Chart(compCtx, {
      type: "bar",
      data: {
        labels: topComps.map((c) => c.company),
        datasets: [{ data: topComps.map((c) => c.count), backgroundColor: "rgba(0, 212, 136, 0.75)", borderRadius: 4 }],
      },
      options: {
        indexAxis: "y",
        responsive: true,
        plugins: { legend: { display: false } },
        scales: {
          x: { grid: { color: gridColor }, ticks: { font: { size: 9 } } },
          y: { grid: { display: false }, ticks: { font: { size: 9 } } },
        },
      },
    });
  }

  const topRoles = data.top_roles || [];
  const roleCtx = document.getElementById("chart-trends-roles");
  if (roleCtx && topRoles.length) {
    if (state.charts["chart-trends-roles"]) state.charts["chart-trends-roles"].destroy();
    const colors = ["#00d488", "#3b82f6", "#a855f7", "#f59e0b", "#ec4899", "#14b8a6", "#6366f1", "#eab308", "#84cc16", "#06b6d4"];
    state.charts["chart-trends-roles"] = new Chart(roleCtx, {
      type: "doughnut",
      data: {
        labels: topRoles.map((r) => r.role),
        datasets: [{ data: topRoles.map((r) => r.count), backgroundColor: colors.slice(0, topRoles.length), borderWidth: 0 }],
      },
      options: {
        responsive: true,
        plugins: { legend: { position: "right", labels: { font: { size: 10 }, boxWidth: 10, padding: 6 } } },
        cutout: "60%",
      },
    });
  }
}
