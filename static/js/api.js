// Zero-friction local API client with profile, triage, and SQL cursor pagination support
import { state, showToast } from "./state.js";

export async function apiFetch(url, options = {}) {
  const opts = { ...options, credentials: "same-origin" };
  return fetch(url, opts);
}

export function buildJobQueryParams(cursor = null) {
  const params = new URLSearchParams();
  if (state.search) params.set("search", state.search);
  if (state.type) params.set("type", state.type);
  if (state.domain) params.set("domain", state.domain);
  if (state.source) params.set("source", state.source);
  if (state.seniority) params.set("seniority", state.seniority);
  if (state.company_category) params.set("company_category", state.company_category);
  if (state.min_salary_lpa) params.set("min_salary_lpa", state.min_salary_lpa);
  if (state.freshness) params.set("freshness", state.freshness);
  if (state.max_exp !== undefined && state.max_exp !== "") params.set("max_exp", state.max_exp);
  if (state.sort) params.set("sort", state.sort);
  if (state.location_scope) params.set("location_scope", state.location_scope);
  if (state.triage_view) params.set("triage_view", state.triage_view);
  if (state.remote !== null) params.set("remote", state.remote ? "1" : "0");
  if (state.userSkills && state.userSkills.length) {
    params.set("skills", state.userSkills.join(","));
  }
  if (cursor) params.set("cursor", cursor);
  params.set("page", String(state.page));
  params.set("page_size", String(state.pageSize));
  return params;
}

export async function fetchProfile() {
  const res = await apiFetch("/api/profile");
  if (!res.ok) return null;
  return res.json();
}

export async function saveProfile({ skills, muted_companies, prefer_internship }) {
  const res = await apiFetch("/api/profile", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ skills, muted_companies, prefer_internship }),
  });
  if (!res.ok) return null;
  return res.json();
}

export async function triageJob(jobId, action, snoozeDays = 7) {
  const res = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}/triage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, snooze_days: snoozeDays }),
  });
  return res.ok ? res.json() : null;
}

export async function muteCompanyApi(company) {
  const res = await apiFetch("/api/companies/mute", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ company }),
  });
  return res.ok ? res.json() : null;
}

export async function exportCSV() {
  const params = buildJobQueryParams();
  try {
    const res = await apiFetch(`/api/export/csv?${params}`);
    if (!res.ok) {
      showToast("CSV export failed", 3000);
      return;
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "cybersec_jobs.csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast("Exported filtered CSV");
  } catch {
    showToast("CSV export failed", 3000);
  }
}
