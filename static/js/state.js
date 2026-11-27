// Shared reactive application state and XSS-safe helpers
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
  triage_view: "inbox",
  remote: null,
  viewMode: localStorage.getItem("viewMode") || "grid",
  lastTimestamp: new Date().toISOString(),
  appliedIds: new Set(),
  charts: {},
  ws: null,
  wsReady: false,
  pendingNewJobs: 0,
  userSkills: JSON.parse(localStorage.getItem("userSkills") || JSON.stringify(DEFAULT_SKILLS)),
  mutedCompanies: [],
  preferInternship: true,
  jobCache: {},
  kanbanStages: JSON.parse(localStorage.getItem("kanbanStages") || "{}"),
  currentJobForPitch: null,
  currentPitchTab: "linkedin",
  subscriptions: [],
  trendsData: null,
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
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
  } catch {
    return iso;
  }
}

export function getAgeDays(iso) {
  if (!iso) return 999;
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return 999;
    return Math.floor((Date.now() - d.getTime()) / 86400000);
  } catch {
    return 999;
  }
}

export function getCategoryInfo(cat) {
  const map = {
    vendor: { label: "Vendor", cls: "badge-cat-vendor" },
    mssp: { label: "MSSP / SOC", cls: "badge-cat-mssp" },
    consulting: { label: "Consulting", cls: "badge-cat-consulting" },
    indian_it: { label: "IT Services", cls: "badge-cat-it" },
    government: { label: "Government", cls: "badge-cat-gov" },
  };
  return map[cat] || { label: "Tech / Cyber", cls: "badge-cat-other" };
}
