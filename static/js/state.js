// Shared reactive application state and strict XSS-safe helpers
export const DEFAULT_SKILLS = [
  "linux", "python", "wireshark", "nmap", "burp suite", "splunk",
  "owasp", "tcp/ip", "siem", "soc", "kali linux", "iso 27001",
  "incident response", "git",
];

export const state = {
  page: 1,
  pageSize: 24,
  totalPages: 1,
  totalJobs: 0,
  nextCursor: null,
  cursorHistory: [],
  search: "",
  type: "",
  domain: "",
  source: "",
  seniority: "",
  company_category: "",
  min_salary_lpa: "",
  freshness: "",
  max_exp: "",
  sort: "newest",
  location_scope: "all",
  remote: null,
  viewMode: localStorage.getItem("viewMode") || "grid",
  lastTimestamp: new Date().toISOString(),
  appliedIds: new Set(),
  charts: {},
  ws: null,
  wsReady: false,
  pendingNewJobs: 0,
  userSkills: JSON.parse(localStorage.getItem("userSkills") || JSON.stringify(DEFAULT_SKILLS)),
  jobCache: {},
  kanbanStages: JSON.parse(localStorage.getItem("kanbanStages") || "{}"),
  currentJobForPitch: null,
  currentPitchTab: "linkedin",
  subscriptions: [],
  trendsData: null,
  csrfToken: sessionStorage.getItem("csrfToken") || "",
  authToken: sessionStorage.getItem("authToken") || "",
};

export function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function sanitizeUrl(url) {
  if (!url) return "#";
  try {
    const u = new URL(String(url).trim(), window.location.origin);
    if (u.protocol === "http:" || u.protocol === "https:") {
      return u.href;
    }
  } catch {
    return "#";
  }
  return "#";
}

export function extractDomain(url) {
  try {
    const u = new URL(url);
    if (u.protocol !== "http:" && u.protocol !== "https:") return null;
    return u.hostname.replace(/^www\./, "");
  } catch {
    return null;
  }
}

export function showToast(msg, duration = 2500) {
  const t = document.getElementById("toast");
  if (!t) return;
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(t._hideTimer);
  t._hideTimer = setTimeout(() => t.classList.add("hidden"), duration);
}

export function copyLink(url) {
  const safe = sanitizeUrl(url);
  if (!safe || safe === "#") {
    showToast("No valid link to copy", 2000);
    return;
  }
  navigator.clipboard.writeText(safe)
    .then(() => showToast("Link copied to clipboard"))
    .catch(() => showToast("Could not copy link"));
}

export function formatDate(iso) {
  if (!iso) return "";
  try {
    const d = new Date(iso);
    const diff = Math.floor((Date.now() - d.getTime()) / 1000);
    if (diff < 60) return "just now";
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  } catch {
    return String(iso).substring(0, 10);
  }
}

export function getAgeDays(dateStr) {
  if (!dateStr) return 0;
  try {
    const d = new Date(dateStr);
    return Math.max(0, Math.floor((Date.now() - d.getTime()) / (1000 * 60 * 60 * 24)));
  } catch {
    return 0;
  }
}

export function getCategoryInfo(cat) {
  const map = {
    vendor: { label: "Vendor", cls: "badge-cat-vendor" },
    mssp: { label: "MSSP", cls: "badge-cat-mssp" },
    consulting: { label: "Consulting", cls: "badge-cat-consulting" },
    indian_it: { label: "Indian IT", cls: "badge-cat-indian-it" },
    government: { label: "Govt", cls: "badge-cat-govt" },
    other: { label: "Enterprise", cls: "badge-cat-other" },
  };
  return map[cat] || { label: cat || "Enterprise", cls: "badge-cat-other" };
}
