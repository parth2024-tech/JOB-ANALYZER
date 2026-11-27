// Pure ES-module entrypoint with delegated event listeners (zero inline handlers or window globals)
import {
  state,
  escapeHtml,
  sanitizeUrl,
  showToast,
  copyLink,
  formatDate,
} from "./state.js";
import {
  apiFetch,
  buildJobQueryParams,
  exportCSV,
  fetchProfile,
  muteCompanyApi,
  triageJob,
} from "./api.js";
import { connectWebSocket, registerWsHandlers, pollNewJobs, dismissBanner } from "./ws.js";
import { renderCharts } from "./charts.js";
import { renderJobCards, renderJobTable, renderKanban, changeJobStage, openJobModal } from "./render.js";
import {
  toggleProfileModal,
  toggleQuickSkill,
  saveUserSkills,
  resetUserSkills,
  handleResumeDrop,
  handleResumeFileSelect,
  openPitchGenerator,
  closePitchModal,
  switchPitchTab,
  copyPitchText,
  copyNotionTable,
  toggleInterviewModal,
  switchInterviewTab,
  playCyberSound,
  toggleSound,
  toggleSubscriptionsModal,
  loadSubscriptions,
  handleCreateSubscription,
  toggleSubscriptionActive,
  deleteSubscription,
  toggleTrendsModal,
  loadTrends,
} from "./toolkit.js";

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  const btn = document.getElementById("theme-toggle");
  if (btn) {
    btn.innerHTML = theme === "dark"
      ? '<svg class="icon-svg" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path></svg>'
      : '<svg class="icon-svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="5"></circle></svg>';
  }
  localStorage.setItem("theme", theme);
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme");
  applyTheme(current === "dark" ? "light" : "dark");
}

function syncUrlParams() {
  const p = new URLSearchParams();
  if (state.search) p.set("q", state.search);
  if (state.type) p.set("type", state.type);
  if (state.domain) p.set("domain", state.domain);
  if (state.source) p.set("source", state.source);
  if (state.seniority) p.set("seniority", state.seniority);
  if (state.freshness) p.set("freshness", state.freshness);
  if (state.max_exp !== "") p.set("max_exp", state.max_exp);
  if (state.sort !== "newest") p.set("sort", state.sort);
  if (state.location_scope !== "all") p.set("scope", state.location_scope);
  if (state.triage_view !== "inbox") p.set("view", state.triage_view);
  if (state.remote !== null) p.set("remote", state.remote ? "1" : "0");
  if (state.page > 1) p.set("page", String(state.page));
  const qs = p.toString();
  history.replaceState(null, "", qs ? `?${qs}` : location.pathname);
}

function readUrlParams() {
  const p = new URLSearchParams(location.search);
  if (p.get("q")) state.search = p.get("q");
  if (p.get("type")) state.type = p.get("type");
  if (p.get("domain")) state.domain = p.get("domain");
  if (p.get("source")) state.source = p.get("source");
  if (p.get("seniority")) state.seniority = p.get("seniority");
  if (p.get("freshness")) state.freshness = p.get("freshness");
  if (p.get("max_exp") !== null) state.max_exp = p.get("max_exp");
  if (p.get("sort")) state.sort = p.get("sort");
  if (p.get("scope")) state.location_scope = p.get("scope");
  if (p.get("view")) state.triage_view = p.get("view");
  if (p.get("remote")) state.remote = p.get("remote") === "1";
  if (p.get("page")) state.page = Math.max(1, parseInt(p.get("page"), 10));
  if (state.search && document.getElementById("search-input")) document.getElementById("search-input").value = state.search;
  if (state.sort && document.getElementById("sort-select")) document.getElementById("sort-select").value = state.sort;
}

function setViewMode(mode, save = true) {
  state.viewMode = mode;
  if (save) localStorage.setItem("viewMode", mode);
  document.getElementById("view-grid-btn")?.classList.toggle("active", mode === "grid");
  document.getElementById("view-table-btn")?.classList.toggle("active", mode === "table");
  document.getElementById("view-kanban-btn")?.classList.toggle("active", mode === "kanban");
  document.getElementById("job-grid")?.classList.toggle("hidden", mode !== "grid");
  document.getElementById("job-table-container")?.classList.toggle("hidden", mode !== "table");
  document.getElementById("job-kanban-container")?.classList.toggle("hidden", mode !== "kanban");
  if (mode === "kanban") {
    hydrateApplicationsAndRenderKanban();
  }
}

async function hydrateApplicationsAndRenderKanban() {
  try {
    const res = await fetch("/api/applications");
    if (res.ok) {
      const data = await res.json();
      (data.items || []).forEach((appJob) => {
        state.jobCache[appJob.id] = { ...state.jobCache[appJob.id], ...appJob, applied: true };
        state.appliedIds.add(appJob.id);
        const mapped = appJob.app_status === "wishlist" ? "saved" : (appJob.app_status || "applied");
        state.kanbanStages[appJob.id] = mapped;
      });
    }
  } catch {}
  if (!document.querySelector(".kanban-card.dragging")) {
    renderKanban(Object.values(state.jobCache));
  }
}

function updatePagination() {
  const info = `Page ${state.page} of ${state.totalPages}`;
  ["page-info", "page-info-b"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.textContent = info;
  });
  ["prev-btn", "prev-btn-b"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = state.page <= 1;
  });
  ["next-btn", "next-btn-b"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = state.page >= state.totalPages;
  });
}

async function loadJobs(cursor = null) {
  const grid = document.getElementById("job-grid");
  const tbody = document.getElementById("job-table-body");
  if (grid) grid.innerHTML = '<div class="loading-text" style="grid-column:1/-1">Loading cybersecurity opportunities...</div>';
  if (tbody) tbody.innerHTML = "";

  const params = buildJobQueryParams(cursor);
  try {
    const res = await fetch(`/api/jobs?${params}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    state.totalPages = data.total_pages || 1;
    state.totalJobs = data.total || 0;
    state.nextCursor = data.next_cursor || null;
    state.appliedIds = new Set((data.items || []).filter((j) => j.applied).map((j) => j.id));
    (data.items || []).forEach((j) => {
      state.jobCache[j.id] = j;
      if (j.app_status) {
        state.kanbanStages[j.id] = j.app_status === "wishlist" ? "saved" : j.app_status;
      }
    });

    const rc = document.getElementById("results-count");
    if (rc) rc.textContent = `Showing ${data.items.length} of ${data.total.toLocaleString()} results`;

    if (!data.items.length) {
      if (grid) grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1"><h3>No opportunities found</h3><p>Try adjusting your filters.</p></div>';
    } else {
      renderJobCards(data.items);
      renderJobTable(data.items);
      if (state.viewMode === "kanban") renderKanban(Object.values(state.jobCache));
    }
    updatePagination();
    state.lastTimestamp = new Date().toISOString();
  } catch (e) {
    if (grid) grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1"><h3>Failed to load opportunities</h3><p>${escapeHtml(e.message)}</p></div>`;
  }
}

async function loadStats() {
  try {
    const res = await fetch("/api/stats");
    const s = await res.json();
    const setVal = (id, val) => {
      const el = document.getElementById(id);
      if (el) el.textContent = val;
    };
    setVal("kpi-total", (s.total || 0).toLocaleString());
    setVal("kpi-target", (s.target_count || 0).toLocaleString());
    setVal("kpi-internships", (s.internships || 0).toLocaleString());
    setVal("kpi-freshers", (s.freshers_count || 0).toLocaleString());
    setVal("kpi-india", (s.india_count || 0).toLocaleString());
    setVal("kpi-globe", (s.global_count || s.global_remote_intern_count || 0).toLocaleString());
    setVal("kpi-in-office-india", (s.in_office_india_internships || 0).toLocaleString());
    setVal("kpi-applied", (s.applied_count || 0).toLocaleString());
    renderCharts(s);
  } catch {}
}

async function loadDomains() {
  try {
    const res = await fetch("/api/domains");
    const data = await res.json();
    const sel = document.getElementById("domain-select");
    if (!sel) return;
    const current = sel.value;
    sel.innerHTML = '<option value="">All Domains</option>'
      + (data.domains || []).slice(0, 30).map((d) => `<option value="${escapeHtml(d.tag)}">${escapeHtml(d.tag)} (${d.count})</option>`).join("");
    sel.value = current;
  } catch {}
}

async function loadSources() {
  try {
    const [srcRes, histRes] = await Promise.all([fetch("/api/sources"), fetch("/api/scrape/history")]);
    const srcData = await srcRes.json();
    const histData = await histRes.json();
    const srcSel = document.getElementById("source-select");
    const sources = srcData.sources || [];
    if (srcSel) {
      const cur = srcSel.value;
      srcSel.innerHTML = '<option value="">All Sources</option>'
        + sources.map((s) => `<option value="${escapeHtml(s.source)}">${escapeHtml(s.source)} (${s.count})</option>`).join("");
      srcSel.value = cur;
    }
    const content = document.getElementById("sources-content");
    if (content) {
      content.innerHTML = sources.length
        ? sources.map((s) => `
          <div class="source-item">
            <div class="source-name">${escapeHtml(s.source)}</div>
            <div class="source-meta"><span>${Number(s.count)} jobs</span><span class="source-status">● Operational</span></div>
            <div style="font-size:0.7rem;color:var(--text-muted)">Last: ${formatDate(s.last_seen)}</div>
          </div>`).join("")
        : '<p style="color:var(--text-muted)">No sources loaded yet.</p>';
    }
    const histEl = document.getElementById("scrape-history-list");
    const history = (histData.history || []).slice(0, 30);
    if (histEl) {
      histEl.innerHTML = history.length
        ? history.map((h) => `<div class="history-item"><span class="h-source">${escapeHtml(h.source)}</span><span class="h-new">+${Number(h.new_jobs)}</span><span class="h-time">${formatDate(h.run_at)}</span></div>`).join("")
        : '<p style="color:var(--text-muted)">No scrape runs yet.</p>';
    }
  } catch {}
}

async function syncServerProfile() {
  try {
    const prof = await fetchProfile();
    if (prof && Array.isArray(prof.skills) && prof.skills.length) {
      state.userSkills = prof.skills;
      state.mutedCompanies = prof.muted_companies || [];
      state.preferInternship = prof.prefer_internship !== false;
      localStorage.setItem("userSkills", JSON.stringify(state.userSkills));
    }
  } catch {}
}

function applyFilters() {
  state.domain = document.getElementById("domain-select")?.value || "";
  state.source = document.getElementById("source-select")?.value || "";
  state.sort = document.getElementById("sort-select")?.value || "newest";
  state.min_salary_lpa = document.getElementById("salary-select")?.value || "";
  state.cursorHistory = [];
  syncUrlParams();
  loadJobs();
}

function setFilter(key, value, el, groupId) {
  state[key] = value;
  state.page = 1;
  state.cursorHistory = [];
  if (el && groupId) {
    document.querySelectorAll(`#${groupId} .pill`).forEach((b) => b.classList.remove("active"));
    el.classList.add("active");
  }
  applyFilters();
}

function clearFilters() {
  state.search = "";
  state.type = "";
  state.domain = "";
  state.source = "";
  state.seniority = "";
  state.freshness = "";
  state.max_exp = "";
  state.sort = "newest";
  state.location_scope = "all";
  state.triage_view = "inbox";
  state.remote = null;
  state.company_category = "";
  state.min_salary_lpa = "";
  state.page = 1;
  state.cursorHistory = [];
  if (document.getElementById("search-input")) document.getElementById("search-input").value = "";
  if (document.getElementById("domain-select")) document.getElementById("domain-select").value = "";
  if (document.getElementById("source-select")) document.getElementById("source-select").value = "";
  if (document.getElementById("sort-select")) document.getElementById("sort-select").value = "newest";
  if (document.getElementById("salary-select")) document.getElementById("salary-select").value = "";
  const rem = document.getElementById("remote-toggle");
  if (rem) { rem.textContent = "Any"; rem.classList.remove("active"); }
  document.querySelectorAll(".tab-pills .pill").forEach((p) => {
    const def = p.dataset.val === "" || p.dataset.val === "all" || p.dataset.val === "inbox";
    p.classList.toggle("active", def);
  });
  syncUrlParams();
  loadJobs();
}

function toggleRemoteFilter() {
  state.remote = state.remote === null ? true : state.remote === true ? false : null;
  const btn = document.getElementById("remote-toggle");
  if (btn) {
    btn.textContent = state.remote === null ? "Any" : state.remote ? "Remote Only" : "Onsite Only";
    btn.classList.toggle("active", state.remote !== null);
  }
  state.page = 1;
  applyFilters();
}

function changePage(delta) {
  const newPage = state.page + delta;
  if (newPage < 1 || newPage > state.totalPages) return;
  let cursor = null;
  if (delta > 0 && state.nextCursor) {
    state.cursorHistory.push(state.nextCursor);
    cursor = state.nextCursor;
  } else if (delta < 0 && state.cursorHistory.length > 1) {
    state.cursorHistory.pop();
    cursor = state.cursorHistory[state.cursorHistory.length - 1];
  } else {
    state.cursorHistory = [];
  }
  state.page = newPage;
  syncUrlParams();
  loadJobs(cursor);
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function setupSearch() {
  const input = document.getElementById("search-input");
  const dropdown = document.getElementById("autocomplete-dropdown");
  if (!input) return;
  let timer = null;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      state.search = input.value.trim();
      state.page = 1;
      applyFilters();
      if (state.search.length < 2 || !dropdown) {
        dropdown?.classList.add("hidden");
        return;
      }
      try {
        const res = await fetch(`/api/search/suggestions?q=${encodeURIComponent(state.search)}`);
        const data = await res.json();
        const items = [
          ...(data.titles || []).slice(0, 5).map((t) => ({ label: t, type: "Title" })),
          ...(data.companies || []).slice(0, 4).map((c) => ({ label: c, type: "Company" })),
        ];
        if (!items.length) { dropdown.classList.add("hidden"); return; }
        dropdown.innerHTML = items.map((i) => `<div class="autocomplete-item" data-action="pick-autocomplete" data-val="${escapeHtml(i.label)}">${escapeHtml(i.label)} <span class="ac-type">${escapeHtml(i.type)}</span></div>`).join("");
        dropdown.classList.remove("hidden");
      } catch {
        dropdown.classList.add("hidden");
      }
    }, 300);
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".search-wrapper")) dropdown?.classList.add("hidden");
  });
}

async function markApplied(jobId, btn) {
  const res = await apiFetch(`/api/applications/${encodeURIComponent(jobId)}/apply`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status: "applied" }),
  });
  if (!res.ok) { showToast("Could not mark as applied", 3000); return; }
  state.appliedIds.add(jobId);
  if (state.jobCache[jobId]) state.jobCache[jobId].applied = true;
  if (btn) { btn.textContent = "Applied"; btn.classList.add("done"); btn.dataset.action = "unmark-applied"; }
  showToast("Marked as applied");
  loadStats();
}

async function unmarkApplied(jobId, btn) {
  const res = await apiFetch(`/api/applications/${encodeURIComponent(jobId)}`, { method: "DELETE" });
  if (!res.ok) return;
  state.appliedIds.delete(jobId);
  if (state.jobCache[jobId]) state.jobCache[jobId].applied = false;
  if (btn) { btn.textContent = "Mark"; btn.classList.remove("done"); btn.dataset.action = "mark-applied"; }
  showToast("Removed from applied list");
  loadStats();
}

async function showAppliedJobs() {
  const panel = document.getElementById("applied-panel");
  const overlay = document.getElementById("applied-overlay");
  panel?.classList.remove("hidden");
  overlay?.classList.remove("hidden");
  const list = document.getElementById("applied-list");
  if (list) list.innerHTML = '<div class="loading-text">Loading...</div>';

  const res = await apiFetch("/api/applications");
  if (!res.ok) {
    if (list) list.innerHTML = '<div class="empty-state"><h3>Failed to load applications</h3></div>';
    return;
  }
  const data = await res.json();
  const items = data.items || [];
  if (!items.length) {
    if (list) list.innerHTML = '<div class="empty-state"><h3>No applications yet</h3></div>';
    return;
  }
  if (list) {
    list.innerHTML = items.map((j) => {
      const safeUrl = sanitizeUrl((j.application_routes || {}).direct_url || j.apply_url || "#");
      const safeId = escapeHtml(j.id);
      return `<div class="applied-item">
        <div class="applied-item-title">${escapeHtml(j.title)}</div>
        <div class="applied-item-company">${escapeHtml(j.company)} • ${escapeHtml(j.location || "")}</div>
        <div style="font-size:0.72rem;color:var(--text-muted);margin-bottom:8px">Applied: ${formatDate(j.applied_at)}</div>
        <div class="applied-item-actions">
          <a class="btn-sm" href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">Apply Again</a>
          <button class="btn-sm danger" data-action="remove-applied-item" data-job-id="${safeId}">Remove</button>
        </div>
      </div>`;
    }).join("");
  }
}

async function triggerScrape() {
  const btn = document.getElementById("scrape-feeds-btn");
  if (btn) btn.disabled = true;
  try {
    const res = await apiFetch("/api/scrape", { method: "POST" });
    const data = await res.json();
    showToast(data.status === "initiated" ? "Scrape cycle started in background" : (data.message || data.error), 4000);
  } catch {
    showToast("Scrape trigger failed", 3000);
  } finally {
    setTimeout(() => { if (btn) btn.disabled = false; }, 8000);
  }
}

function toggleSourcesDrawer() {
  const d = document.getElementById("sources-drawer");
  const o = document.getElementById("sources-overlay");
  const willShow = d?.classList.contains("hidden");
  d?.classList.toggle("hidden");
  o?.classList.toggle("hidden");
  if (willShow) loadSources();
}

function openRecruiterSearch(jobId) {
  const j = state.jobCache[jobId];
  if (!j) return;
  const q = `${j.company} ("technical recruiter" OR "cybersecurity recruiter" OR "talent acquisition")`;
  window.open(`https://www.linkedin.com/search/results/people/?keywords=${encodeURIComponent(q)}`, "_blank", "noopener,noreferrer");
}

function addFollowUpCalendar(jobId) {
  const j = state.jobCache[jobId];
  if (!j) return;
  const d = new Date();
  d.setDate(d.getDate() + 5);
  const ds = d.toISOString().replace(/-|:|\.\d+/g, "").slice(0, 8);
  const title = encodeURIComponent(`Follow Up: ${j.title} @ ${j.company}`);
  const details = encodeURIComponent(`Apply link: ${sanitizeUrl(j.apply_url || "")}`);
  window.open(`https://calendar.google.com/calendar/render?action=TEMPLATE&text=${title}&details=${details}&dates=${ds}T100000Z/${ds}T103000Z`, "_blank", "noopener,noreferrer");
}

function setupDelegatedEvents() {
  // Handle logo fallback cleanly without inline onerror
  document.addEventListener("error", (e) => {
    const img = e.target;
    if (img && img.tagName === "IMG" && img.dataset.monogram && img.parentElement) {
      const span = document.createElement("span");
      span.className = "logo-monogram";
      span.textContent = img.dataset.monogram;
      img.parentElement.replaceChildren(span);
    }
  }, true);

  // Backdrop clicks on modals
  document.addEventListener("click", async (e) => {
    const target = e.target;

    const backdropAction = target.dataset?.backdropClose;
    if (backdropAction && target.classList.contains("modal-overlay")) {
      target.classList.add("hidden");
      return;
    }

    if (target.closest("[data-stop-propagation]")) {
      const actionElInside = target.closest("[data-action]");
      if (!actionElInside) return;
    }

    const el = target.closest("[data-action]");
    if (!el) return;
    const action = el.dataset.action;

    if (el.tagName === "SELECT") return; // handled in 'change' listener

    switch (action) {
      case "refresh-banner": dismissBanner(); state.page = 1; loadJobs(); loadStats(); break;
      case "dismiss-banner": dismissBanner(); break;
      case "set-view": setViewMode(el.dataset.mode || "grid"); break;
      case "toggle-subscriptions": toggleSubscriptionsModal(); break;
      case "toggle-trends": toggleTrendsModal(); break;
      case "toggle-profile": toggleProfileModal(); break;
      case "toggle-interview": toggleInterviewModal(); break;
      case "export-csv": exportCSV(); break;
      case "toggle-sound": toggleSound(); break;
      case "toggle-theme": toggleTheme(); break;
      case "toggle-sources": toggleSourcesDrawer(); break;
      case "toggle-shortcuts": document.getElementById("shortcuts-modal")?.classList.toggle("hidden"); break;
      case "toggle-privacy": document.getElementById("privacy-modal-overlay")?.classList.toggle("hidden"); break;
      case "toggle-terms": document.getElementById("terms-modal-overlay")?.classList.toggle("hidden"); break;
      case "close-job-modal": document.getElementById("job-modal-overlay")?.classList.add("hidden"); break;
      case "close-pitch-modal": closePitchModal(); break;
      case "hide-applied":
        document.getElementById("applied-panel")?.classList.add("hidden");
        document.getElementById("applied-overlay")?.classList.add("hidden");
        break;
      case "set-filter": setFilter(el.dataset.key, el.dataset.val ?? "", el, el.dataset.group); break;
      case "toggle-remote": toggleRemoteFilter(); break;
      case "trigger-scrape": triggerScrape(); break;
      case "copy-notion": copyNotionTable(); break;
      case "show-applied": showAppliedJobs(); break;
      case "clear-filters": clearFilters(); break;
      case "change-page": changePage(parseInt(el.dataset.delta || "1", 10)); break;
      case "open-job": openJobModal(el.dataset.jobId); break;
      case "open-pitch": openPitchGenerator(el.dataset.jobId); break;
      case "switch-pitch-tab": switchPitchTab(el.dataset.tab); break;
      case "copy-pitch": copyPitchText(); break;
      case "pitch-recruiter": if (state.currentJobForPitch) openRecruiterSearch(state.currentJobForPitch.id); break;
      case "pitch-gcal": if (state.currentJobForPitch) addFollowUpCalendar(state.currentJobForPitch.id); break;
      case "open-subscribe": {
        const j = state.jobCache[el.dataset.jobId];
        toggleSubscriptionsModal();
        if (j) {
          const ci = document.getElementById("sub-company-input");
          const ri = document.getElementById("sub-role-input");
          if (ci && j.company && j.company !== "Unknown") ci.value = j.company;
          if (ri && j.title) ri.value = j.title.replace(/\(.*?\)/g, "").trim();
        }
        break;
      }
      case "open-recruiter": openRecruiterSearch(el.dataset.jobId); break;
      case "open-research": {
        const j = state.jobCache[el.dataset.jobId];
        if (!j) break;
        if (el.dataset.kind === "levels") {
          const slug = j.company.toLowerCase().replace(/[^a-z0-9]/g, "-");
          window.open(`https://www.levels.fyi/companies/${encodeURIComponent(slug)}/salaries`, "_blank", "noopener,noreferrer");
        } else {
          window.open(`https://www.glassdoor.com/Search/results.htm?keyword=${encodeURIComponent(j.company)}`, "_blank", "noopener,noreferrer");
        }
        break;
      }
      case "gcal-followup": addFollowUpCalendar(el.dataset.jobId); break;
      case "copy-job-link": {
        const j = state.jobCache[el.dataset.jobId];
        if (j) copyLink((j.application_routes || {}).direct_url || j.apply_url || "");
        break;
      }
      case "mark-applied": await markApplied(el.dataset.jobId, el); break;
      case "unmark-applied": await unmarkApplied(el.dataset.jobId, el); break;
      case "remove-applied-item":
        await unmarkApplied(el.dataset.jobId, null);
        el.closest(".applied-item")?.remove();
        break;
      case "triage-dismiss":
        await triageJob(el.dataset.jobId, "dismiss");
        showToast("Job dismissed");
        document.getElementById("job-modal-overlay")?.classList.add("hidden");
        loadJobs();
        loadStats();
        break;
      case "triage-snooze":
        await triageJob(el.dataset.jobId, "snooze", 7);
        showToast("Snoozed for 7 days");
        loadJobs();
        loadStats();
        break;
      case "triage-restore":
        await triageJob(el.dataset.jobId, "restore");
        showToast("Restored to Inbox");
        loadJobs();
        loadStats();
        break;
      case "mute-company":
        if (el.dataset.company) {
          await muteCompanyApi(el.dataset.company);
          await syncServerProfile();
          showToast(`Muted ${el.dataset.company}`);
          document.getElementById("job-modal-overlay")?.classList.add("hidden");
          loadJobs();
          loadStats();
        }
        break;
      case "toggle-quick-skill": toggleQuickSkill(el.dataset.skill || ""); break;
      case "save-skills": await saveUserSkills(() => { loadJobs(); loadStats(); }); break;
      case "reset-skills": resetUserSkills(); break;
      case "switch-interview-tab": switchInterviewTab(el.dataset.tab || "soc"); break;
      case "reload-subscriptions": loadSubscriptions(); break;
      case "toggle-sub": toggleSubscriptionActive(Number(el.dataset.subId), () => loadJobs()); break;
      case "delete-sub": deleteSubscription(Number(el.dataset.subId), () => loadJobs()); break;
      case "load-trends": loadTrends(parseInt(el.dataset.days || "30", 10), el); break;
      case "filter-correlation":
        toggleTrendsModal();
        state.search = `${el.dataset.company || ""} ${el.dataset.role || ""}`.trim();
        if (document.getElementById("search-input")) document.getElementById("search-input").value = state.search;
        state.page = 1;
        applyFilters();
        break;
      case "pick-autocomplete": {
        const inp = document.getElementById("search-input");
        if (inp) inp.value = el.dataset.val || "";
        document.getElementById("autocomplete-dropdown")?.classList.add("hidden");
        state.search = el.dataset.val || "";
        state.page = 1;
        applyFilters();
        break;
      }
      default: break;
    }
  });

  // Delegated select changes
  document.addEventListener("change", (e) => {
    const el = e.target;
    if (el.dataset?.action === "apply-filters") {
      state.page = 1;
      applyFilters();
    } else if (el.dataset?.action === "kanban-stage") {
      changeJobStage(el.dataset.jobId, el.value);
      playCyberSound("apply");
    }
  });

  // Subscription form submit
  document.getElementById("subscription-form")?.addEventListener("submit", (e) => {
    handleCreateSubscription(e, () => loadJobs());
  });

  // Resume dropzone
  const dz = document.getElementById("resume-dropzone");
  const rfi = document.getElementById("resume-file-input");
  dz?.addEventListener("click", () => rfi?.click());
  dz?.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
  dz?.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz?.addEventListener("drop", handleResumeDrop);
  rfi?.addEventListener("change", handleResumeFileSelect);

  // Kanban drag-and-drop
  const kb = document.getElementById("kanban-board");
  let draggedJobId = "";
  kb?.addEventListener("dragstart", (e) => {
    const card = e.target.closest(".kanban-card");
    if (!card) return;
    draggedJobId = card.dataset.jobId || "";
    e.dataTransfer?.setData("text/plain", draggedJobId);
    if (e.dataTransfer) e.dataTransfer.effectAllowed = "move";
    card.classList.add("dragging");
    playCyberSound("click");
  });
  kb?.addEventListener("dragend", (e) => {
    draggedJobId = "";
    e.target.closest(".kanban-card")?.classList.remove("dragging");
  });
  kb?.addEventListener("dragenter", (e) => {
    const col = e.target.closest(".kanban-col-body");
    if (!col) return;
    e.preventDefault();
  });
  kb?.addEventListener("dragover", (e) => {
    const col = e.target.closest(".kanban-col-body");
    if (!col) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
    col.classList.add("drag-over");
  });
  kb?.addEventListener("dragleave", (e) => {
    const col = e.target.closest(".kanban-col-body");
    col?.classList.remove("drag-over");
  });
  kb?.addEventListener("drop", (e) => {
    const col = e.target.closest(".kanban-col-body");
    if (!col) return;
    e.preventDefault();
    col.classList.remove("drag-over");
    const jid = e.dataTransfer?.getData("text/plain") || draggedJobId;
    draggedJobId = "";
    const targetStage = col.dataset.stage;
    if (jid && targetStage) {
      changeJobStage(jid, targetStage);
      playCyberSound("apply");
    }
  });
}

function setupKeyboard() {
  document.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") {
      if (e.key === "Escape") { e.target.blur(); state.search = ""; applyFilters(); }
      return;
    }
    if (e.key === "/") { e.preventDefault(); document.getElementById("search-input")?.focus(); }
    else if (e.key === "g" || e.key === "G") setViewMode("grid");
    else if (e.key === "t" || e.key === "T") setViewMode("table");
    else if (e.key === "k" || e.key === "K") setViewMode("kanban");
    else if (e.key === "r" || e.key === "R") { loadJobs(); loadStats(); }
    else if (e.key === "?") document.getElementById("shortcuts-modal")?.classList.toggle("hidden");
    else if (e.key === "Escape") {
      document.querySelectorAll(".modal-overlay").forEach((m) => m.classList.add("hidden"));
    }
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  applyTheme(localStorage.getItem("theme") || "dark");
  readUrlParams();
  setupDelegatedEvents();
  setupSearch();
  setupKeyboard();
  await syncServerProfile();
  setViewMode(state.viewMode, false);
  registerWsHandlers(() => loadJobs(), () => loadStats());
  loadJobs();
  loadStats();
  loadDomains();
  loadSources();
  loadSubscriptions();
  connectWebSocket();
  setInterval(pollNewJobs, 60000);
});
