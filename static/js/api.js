// Authenticated API client with automatic unlock prompt & cursor pagination support
import { state, showToast } from "./state.js";

let _pendingAuthResolve = null;

export function openAuthModal() {
  const modal = document.getElementById("auth-modal-overlay");
  if (modal) {
    modal.classList.remove("hidden");
    const inp = document.getElementById("auth-token-input");
    if (inp) setTimeout(() => inp.focus(), 50);
  }
}

export function closeAuthModal() {
  const modal = document.getElementById("auth-modal-overlay");
  if (modal) modal.classList.add("hidden");
  if (_pendingAuthResolve) {
    _pendingAuthResolve(false);
    _pendingAuthResolve = null;
  }
}

export async function submitAuthLogin(e) {
  if (e) e.preventDefault();
  const inp = document.getElementById("auth-token-input");
  const token = (inp ? inp.value : "").trim();
  if (!token) {
    showToast("Enter the server Auth Key printed in terminal", 3000);
    return;
  }
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
    if (!res.ok) {
      showToast("Invalid Auth Key", 3000);
      return;
    }
    const data = await res.json();
    state.csrfToken = data.csrf_token || "";
    state.authToken = token;
    sessionStorage.setItem("csrfToken", state.csrfToken);
    sessionStorage.setItem("authToken", token);
    if (inp) inp.value = "";
    const modal = document.getElementById("auth-modal-overlay");
    if (modal) modal.classList.add("hidden");
    showToast("Control plane unlocked");
    if (_pendingAuthResolve) {
      _pendingAuthResolve(true);
      _pendingAuthResolve = null;
    }
  } catch {
    showToast("Auth connection failed", 3000);
  }
}

function promptForAuth() {
  return new Promise((resolve) => {
    _pendingAuthResolve = resolve;
    openAuthModal();
  });
}

export async function apiFetch(url, options = {}) {
  const opts = { ...options };
  const headers = new Headers(opts.headers || {});
  if (state.csrfToken) headers.set("X-CSRF-Token", state.csrfToken);
  if (state.authToken) headers.set("Authorization", `Bearer ${state.authToken}`);
  opts.headers = headers;
  opts.credentials = "same-origin";

  let res = await fetch(url, opts);
  if (res.status === 401) {
    const unlocked = await promptForAuth();
    if (!unlocked) return res;
    const retryHeaders = new Headers(opts.headers || {});
    if (state.csrfToken) retryHeaders.set("X-CSRF-Token", state.csrfToken);
    if (state.authToken) retryHeaders.set("Authorization", `Bearer ${state.authToken}`);
    opts.headers = retryHeaders;
    res = await fetch(url, opts);
  }
  return res;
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
  if (state.remote !== null) params.set("remote", state.remote ? "1" : "0");
  if (state.userSkills && state.userSkills.length) {
    params.set("skills", state.userSkills.join(","));
  }
  if (cursor) params.set("cursor", cursor);
  params.set("page", String(state.page));
  params.set("page_size", String(state.pageSize));
  return params;
}

export async function exportCSV() {
  const params = buildJobQueryParams();
  try {
    const res = await apiFetch(`/api/export/csv?${params}`);
    if (!res.ok) {
      showToast("Unlock control plane to export CSV", 3000);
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
