// XSS-safe renderers for Grid cards, Data Table, Kanban board, and Job Detail modal
import {
  state,
  escapeHtml,
  sanitizeUrl,
  extractDomain,
  formatDate,
  getAgeDays,
  getCategoryInfo,
  showToast,
} from "./state.js";
import { apiFetch } from "./api.js";
import { calculateMatchScore, playCyberSound } from "./toolkit.js";

function buildFreshnessTag(j) {
  if (j.freshness_bucket === "1h") {
    return '<span class="badge badge-fresh-1h" title="Discovered within 1 hour">&lt; 1h</span>';
  }
  if (j.freshness_bucket === "24h") {
    return '<span class="badge badge-fresh-24h" title="Discovered within 24 hours">Today</span>';
  }
  if (j.freshness_bucket === "week") {
    return '<span class="badge badge-fresh-week" title="Discovered within 7 days">&lt; 7d</span>';
  }
  const ageDays = getAgeDays(j.discovered_at || j.posted_date);
  const label = ageDays <= 0 ? "Today" : ageDays === 1 ? "Yesterday" : `${ageDays}d ago`;
  return `<span class="badge badge-freshness">${escapeHtml(label)}</span>`;
}

function buildExpBadge(j) {
  if (j.min_exp_years === null || j.min_exp_years === undefined) return "";
  if (j.min_exp_years === 0) {
    return '<span class="badge badge-exp badge-exp-zero" title="0 Years Required - Fresher Friendly">0 YOE</span>';
  }
  return `<span class="badge badge-exp" title="Minimum ${escapeHtml(j.min_exp_years)} Year(s)">≤ ${escapeHtml(j.min_exp_years)}y</span>`;
}

export function renderJobCards(jobs) {
  const grid = document.getElementById("job-grid");
  if (!grid) return;

  grid.innerHTML = jobs.map((j) => {
    const routes = j.application_routes || {};
    const directUrl = sanitizeUrl(routes.direct_url || j.apply_url || "#");
    const seniority = escapeHtml(j.seniority_level || "junior");
    const catInfo = getCategoryInfo(j.company_category);
    const seniorityLabel = {
      internship: "Internship",
      fresher: "Entry-Level",
      junior: "Junior",
      associate: "Associate",
      mid: "Junior",
    }[j.seniority_level] || escapeHtml(j.seniority_level || "Junior");

    const skills = (j.skills_required || []).slice(0, 4);
    const tags = (j.domain_tags || []).slice(0, 4);
    const isApplied = j.applied || state.appliedIds.has(j.id);
    const domain = extractDomain(directUrl);
    const rawLogo = j.logo_url || (domain ? `https://logo.clearbit.com/${domain}` : "");
    const logoSrc = rawLogo ? sanitizeUrl(rawLogo) : "";
    const companyMonogram = escapeHtml(j.company ? j.company.substring(0, 2).toUpperCase() : "CS");
    const safeId = escapeHtml(j.id);

    const match = calculateMatchScore(j);
    const scoreBadge = match.score >= 75 ? "badge-match-high" : match.score >= 55 ? "badge-match-mid" : "badge-match-low";

    return `<div class="job-card ${j.is_target_match ? "target-match" : ""} ${isApplied ? "applied-job" : ""}" onclick="openJobModal('${safeId}')">
      <div class="card-top">
        <div class="company-logo">
          ${logoSrc && logoSrc !== "#" ? `<img src="${escapeHtml(logoSrc)}" onerror="this.style.display='none';this.parentElement.innerHTML='<span class=\\'logo-monogram\\'>${companyMonogram}</span>'" alt="${escapeHtml(j.company)}" />` : `<span class="logo-monogram">${companyMonogram}</span>`}
        </div>
        <div class="card-title-block">
          <div class="card-title">${escapeHtml(j.title)}</div>
          <div class="card-company">${escapeHtml(j.company)}</div>
        </div>
      </div>

      <div class="card-meta">
        ${j.is_subscribed_match ? '<span class="badge badge-watchlist-match" title="Watchlist subscription match">Watchlist Match</span>' : ""}
        ${buildFreshnessTag(j)}
        ${buildExpBadge(j)}
        ${j.is_in_office_india ? '<span class="badge" style="background: rgba(16, 185, 129, 0.2); color: #10b981; border: 1px solid rgba(16, 185, 129, 0.4);">In-Office India</span>' : ""}
        ${j.stipend_inr_monthly ? `<span class="badge" style="background: rgba(245, 158, 11, 0.2); color: #f59e0b; border: 1px solid rgba(245, 158, 11, 0.4);">₹${Math.round(j.stipend_inr_monthly).toLocaleString("en-IN")}/mo</span>` : ""}
        ${j.ats_provider ? `<span class="badge" style="background: rgba(99, 102, 241, 0.2); color: #818cf8; border: 1px solid rgba(99, 102, 241, 0.4);">${escapeHtml(j.ats_provider)}</span>` : ""}
        <span class="badge badge-type">${j.job_type === "internship" ? "Internship" : "Job"}</span>
        <span class="badge ${scoreBadge}" title="Weighted security taxonomy match">${match.score}% Match</span>
        <span class="badge badge-seniority-${seniority}">${seniorityLabel}</span>
        <span class="badge ${escapeHtml(catInfo.cls)}">${escapeHtml(catInfo.label)}</span>
        ${j.salary_display ? `<span class="badge badge-salary">${escapeHtml(j.salary_display)}</span>` : ""}
        ${j.remote ? '<span class="badge badge-remote">Remote</span>' : ""}
        ${isApplied ? '<span class="badge badge-applied">Applied</span>' : ""}
      </div>

      <div class="card-location">
        <svg class="icon-svg" viewBox="0 0 24 24"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path><circle cx="12" cy="10" r="3"></circle></svg>
        <span>${escapeHtml(j.location || "Remote")}</span>
        ${j.salary_display ? ` &nbsp;•&nbsp; <span class="salary-text">${escapeHtml(j.salary_display)}</span>` : ""}
      </div>

      ${tags.length ? `<div class="domain-tags">${tags.map((t) => `<span class="domain-tag">${escapeHtml(t)}</span>`).join("")}</div>` : ""}
      ${skills.length ? `<div class="skills-tags">${skills.map((s) => `<span class="skill-tag">${escapeHtml(s)}</span>`).join("")}</div>` : ""}

      <div class="card-actions" onclick="event.stopPropagation()">
        <a class="btn-card apply" href="${escapeHtml(directUrl)}" target="_blank" rel="noopener noreferrer">
          <svg class="icon-svg" viewBox="0 0 24 24"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path><polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line></svg>
          <span>Apply</span>
        </a>
        <button class="btn-card" onclick="openPitchGenerator('${safeId}')">
          <svg class="icon-svg" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon></svg>
          <span>Pitch</span>
        </button>
        <button class="btn-card" onclick="openSubscribeForJobById('${safeId}')">
          <svg class="icon-svg" viewBox="0 0 24 24"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"></path><path d="M13.73 21a2 2 0 0 1-3.46 0"></path></svg>
          <span>Track</span>
        </button>
        <button class="btn-card" onclick="openRecruiterSearchById('${safeId}')">
          <svg class="icon-svg" viewBox="0 0 24 24"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"></path><circle cx="9" cy="7" r="4"></circle><path d="M23 21v-2a4 4 0 0 0-3-3.87"></path><path d="M16 3.13a4 4 0 0 1 0 7.75"></path></svg>
          <span>Recruiter</span>
        </button>
        <button class="btn-card ${isApplied ? "mark-applied done" : "mark-applied"}"
          onclick="${isApplied ? `unmarkApplied('${safeId}', this)` : `markApplied('${safeId}', this)`}">
          ${isApplied ? "Applied" : "Mark"}
        </button>
        <button class="btn-card" onclick="copyLinkById('${safeId}')" title="Copy direct link">
          <svg class="icon-svg" viewBox="0 0 24 24"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
        </button>
      </div>
    </div>`;
  }).join("");
}

export function renderJobTable(jobs) {
  const tbody = document.getElementById("job-table-body");
  if (!tbody) return;

  tbody.innerHTML = jobs.map((j) => {
    const routes = j.application_routes || {};
    const directUrl = sanitizeUrl(routes.direct_url || j.apply_url || "#");
    const seniority = escapeHtml(j.seniority_level || "mid");
    const tags = (j.domain_tags || []).slice(0, 3).map((t) => `<span class="domain-tag">${escapeHtml(t)}</span>`).join("");
    const isApplied = j.applied || state.appliedIds.has(j.id);
    const match = calculateMatchScore(j);
    const scoreBadge = match.score >= 75 ? "badge-match-high" : match.score >= 55 ? "badge-match-mid" : "badge-match-low";
    const safeId = escapeHtml(j.id);

    return `<tr onclick="openJobModal('${safeId}')">
      <td class="td-title" data-label="Title">
        ${escapeHtml(j.title)}
        ${j.is_subscribed_match ? '<span class="badge badge-watchlist-match" style="font-size:0.68rem;padding:1px 6px;margin-left:4px">Watchlist</span>' : ""}
        <span class="badge ${scoreBadge}" style="font-size:0.68rem;padding:1px 6px;margin-left:4px">${match.score}%</span>
      </td>
      <td data-label="Company">${escapeHtml(j.company)}</td>
      <td class="td-location" data-label="Location">${escapeHtml(j.location || "Remote")}</td>
      <td data-label="Type"><span class="badge badge-type">${escapeHtml(j.job_type || "full-time")}</span></td>
      <td data-label="Level"><span class="badge badge-seniority-${seniority}">${seniority}</span></td>
      <td data-label="Tags"><div style="display:flex;flex-wrap:wrap;gap:3px;">${tags}</div></td>
      <td data-label="Apply" onclick="event.stopPropagation()">
        <div style="display:flex;gap:4px;align-items:center">
          <a class="btn-card apply" href="${escapeHtml(directUrl)}" target="_blank" rel="noopener noreferrer" style="display:inline-flex;padding:4px 10px;font-size:0.75rem">Apply</a>
          <button class="btn-sm" onclick="openPitchGenerator('${safeId}')">Pitch</button>
          <button class="btn-sm" onclick="openSubscribeForJobById('${safeId}')">Track</button>
        </div>
      </td>
      <td data-label="Applied?" onclick="event.stopPropagation()">
        ${isApplied
          ? `<button class="btn-sm mark-applied done" onclick="unmarkApplied('${safeId}', this)">Applied</button>`
          : `<button class="btn-sm mark-applied" onclick="markApplied('${safeId}', this)">Mark</button>`}
      </td>
    </tr>`;
  }).join("");
}

export function renderKanban(jobs) {
  const stages = ["saved", "applied", "interviewing", "offer", "rejected"];
  const cols = {};
  stages.forEach((s) => {
    cols[s] = document.getElementById(`kb-col-${s}`);
    if (cols[s]) cols[s].innerHTML = "";
  });

  const counts = { saved: 0, applied: 0, interviewing: 0, offer: 0, rejected: 0 };

  jobs.forEach((j) => {
    let stage = state.kanbanStages[j.id] || ((j.applied || state.appliedIds.has(j.id)) ? "applied" : "saved");
    if (counts[stage] === undefined) stage = "saved";
    counts[stage]++;

    const match = calculateMatchScore(j);
    const scoreBadge = match.score >= 75 ? "badge-match-high" : match.score >= 55 ? "badge-match-mid" : "badge-match-low";
    const safeId = escapeHtml(j.id);
    const directUrl = sanitizeUrl(j.apply_url || "#");

    const card = document.createElement("div");
    card.className = "kanban-card";
    card.setAttribute("draggable", "true");
    card.id = `kcard-${j.id}`;
    card.ondragstart = (e) => {
      e.dataTransfer.setData("text/plain", j.id);
      card.classList.add("dragging");
      playCyberSound("click");
    };
    card.ondragend = () => card.classList.remove("dragging");

    card.innerHTML = `
      <div class="kanban-card-title">${escapeHtml(j.title)}</div>
      <div class="kanban-card-company">${escapeHtml(j.company)} • ${escapeHtml(j.location || "Remote")}</div>
      <div style="display:flex;gap:4px;flex-wrap:wrap;margin-bottom:6px">
        <span class="badge ${scoreBadge}">${match.score}%</span>
        <span class="badge badge-type">${j.job_type === "internship" ? "Intern" : "Job"}</span>
      </div>
      <div class="kanban-card-controls">
        <select class="kanban-stage-select" onchange="changeJobStage('${safeId}', this.value)">
          <option value="saved" ${stage === "saved" ? "selected" : ""}>Saved</option>
          <option value="applied" ${stage === "applied" ? "selected" : ""}>Applied</option>
          <option value="interviewing" ${stage === "interviewing" ? "selected" : ""}>Interview</option>
          <option value="offer" ${stage === "offer" ? "selected" : ""}>Offer</option>
          <option value="rejected" ${stage === "rejected" ? "selected" : ""}>Archived</option>
        </select>
        <div style="display:flex;gap:4px">
          <button class="btn-sm" onclick="openPitchGenerator('${safeId}')">Pitch</button>
          <a class="btn-sm" href="${escapeHtml(directUrl)}" target="_blank" rel="noopener noreferrer">Apply</a>
        </div>
      </div>`;
    if (cols[stage]) cols[stage].appendChild(card);
  });

  stages.forEach((s) => {
    const el = document.getElementById(`kb-count-${s}`);
    if (el) el.textContent = String(counts[s]);
    if (cols[s] && !cols[s].children.length) {
      cols[s].innerHTML = '<div style="text-align:center;padding:24px;color:var(--text-muted);font-size:0.75rem">No opportunities in this stage</div>';
    }
  });
}

export async function changeJobStage(jobId, newStage) {
  const prevStage = state.kanbanStages[jobId] || "saved";
  // Optimistic update
  state.kanbanStages[jobId] = newStage;
  localStorage.setItem("kanbanStages", JSON.stringify(state.kanbanStages));
  if (state.viewMode === "kanban") renderKanban(Object.values(state.jobCache));

  const backendStage = newStage === "saved" ? "wishlist" : newStage;
  try {
    const res = await apiFetch(`/api/applications/${encodeURIComponent(jobId)}/apply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: backendStage }),
    });
    if (!res.ok) throw new Error("Failed to sync Kanban stage");
    if (newStage === "applied") state.appliedIds.add(jobId);
    showToast(`Stage updated to ${newStage.toUpperCase()}`);
  } catch {
    // Rollback optimistic change on failure
    state.kanbanStages[jobId] = prevStage;
    localStorage.setItem("kanbanStages", JSON.stringify(state.kanbanStages));
    if (state.viewMode === "kanban") renderKanban(Object.values(state.jobCache));
    showToast("Could not persist stage — rolled back", 3000);
  }
}

export async function openJobModal(jobId) {
  const overlay = document.getElementById("job-modal-overlay");
  const body = document.getElementById("modal-body");
  if (!overlay || !body) return;
  overlay.classList.remove("hidden");
  body.innerHTML = '<div class="loading-text">Loading details...</div>';
  document.getElementById("modal-title").textContent = "Loading...";
  document.getElementById("modal-company").textContent = "";

  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (!res.ok) throw new Error("Job not found");
    const j = await res.json();
    state.jobCache[j.id] = j;
    const routes = j.application_routes || {};
    const directUrl = sanitizeUrl(routes.direct_url || j.apply_url || "#");
    const linkedInUrl = sanitizeUrl(routes.linkedin_jobs_url || "#");
    const isApplied = j.applied || state.appliedIds.has(j.id);
    const skills = j.skills_required || [];
    const tags = j.domain_tags || [];
    const seniority = escapeHtml(j.seniority_level || "mid");
    const seniorityLabel = {
      internship: "Internship",
      fresher: "Entry-Level",
      junior: "Junior",
      associate: "Associate",
      mid: "Junior",
      senior: "Experienced",
    }[j.seniority_level] || seniority;

    const match = calculateMatchScore(j);
    const scoreBadge = match.score >= 75 ? "badge-match-high" : match.score >= 55 ? "badge-match-mid" : "badge-match-low";
    const safeId = escapeHtml(j.id);

    document.getElementById("modal-title").textContent = j.title;
    document.getElementById("modal-company").textContent = `${j.company} • ${j.location} • ${seniorityLabel}`;

    body.innerHTML = `
      <div class="job-detail-section">
        <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px;align-items:center">
          ${j.is_subscribed_match ? '<span class="badge badge-watchlist-match">Watchlist Match</span>' : ""}
          <span class="badge ${scoreBadge}">${match.score}% Match</span>
          <span class="badge badge-type">${j.job_type === "internship" ? "Internship" : "Job"}</span>
          <span class="badge badge-seniority-${seniority}">${seniorityLabel}</span>
          ${j.remote ? '<span class="badge badge-remote">Remote</span>' : ""}
          ${j.target_badge ? `<span class="badge badge-target">${escapeHtml(j.target_badge)}</span>` : ""}
          ${isApplied ? '<span class="badge badge-applied">Applied</span>' : ""}
        </div>
        ${tags.length ? `<div class="domain-tags" style="margin-bottom:8px">${tags.map((t) => `<span class="domain-tag">${escapeHtml(t)}</span>`).join("")}</div>` : ""}
        ${skills.length ? `<div class="skills-tags">${skills.slice(0, 10).map((s) => `<span class="skill-tag">${escapeHtml(s)}</span>`).join("")}</div>` : ""}
      </div>

      <div class="job-detail-section matched-tags-section">
        <h4 style="margin-bottom:6px">Resume &amp; Keyword Compatibility</h4>
        <div style="margin-bottom:6px">
          <span style="font-size:0.75rem;color:var(--text-muted)">Matched Skills:</span>
          ${match.matched.length ? match.matched.map((m) => `<span class="tag-pill-match">${escapeHtml(m)}</span>`).join("") : '<span style="font-size:0.75rem;color:var(--text-muted)"> None matched yet</span>'}
        </div>
        <div>
          <span style="font-size:0.75rem;color:var(--text-muted)">Missing Keywords to Add:</span>
          ${match.missing.length ? match.missing.map((m) => `<span class="tag-pill-missing">+ ${escapeHtml(m)}</span>`).join("") : '<span style="font-size:0.75rem;color:var(--text-muted)"> All key cyber terms present</span>'}
        </div>
      </div>

      <div class="job-detail-section">
        <h4>Application &amp; Networking Hub</h4>
        <div class="apply-hub">
          <a class="apply-btn primary" href="${escapeHtml(directUrl)}" target="_blank" rel="noopener noreferrer">Direct Apply</a>
          <button class="apply-btn" onclick="openPitchGenerator('${safeId}')">Instant Pitch &amp; Cover Letter</button>
          <button class="apply-btn" onclick="openSubscribeForJobById('${safeId}')">Watchlist Company &amp; Role</button>
          <button class="apply-btn" onclick="openRecruiterSearchById('${safeId}')">Find Recruiters on LinkedIn</button>
          <button class="apply-btn" onclick="openCompanyResearchById('${safeId}', 'levels')">Levels.fyi Salaries</button>
          <button class="apply-btn" onclick="openCompanyResearchById('${safeId}', 'glassdoor')">Glassdoor Reviews</button>
          <a class="apply-btn" href="${escapeHtml(linkedInUrl)}" target="_blank" rel="noopener noreferrer">LinkedIn Job Search</a>
        </div>
      </div>

      <div class="job-detail-section">
        <h4>Description</h4>
        <div class="job-description">${escapeHtml(j.description || "No description available.")}</div>
      </div>

      <div class="job-detail-section" style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn-action ${isApplied ? "btn-primary" : ""}" id="modal-apply-btn"
          onclick="${isApplied ? `unmarkApplied('${safeId}', this)` : `markApplied('${safeId}', this)`}">
          ${isApplied ? "Already Applied" : "Mark as Applied"}
        </button>
        <button class="btn-action" onclick="addFollowUpCalendarForJob('${safeId}')">Add 5d Follow-Up to G-Cal</button>
        <button class="btn-action" onclick="copyLinkById('${safeId}')">Copy Link</button>
        <span style="font-size:0.75rem;color:var(--text-muted);align-self:center">Source: ${escapeHtml(j.source || "")} • ${formatDate(j.discovered_at)}</span>
      </div>`;
  } catch (e) {
    body.innerHTML = `<div class="empty-state"><h3>Error loading job</h3><p>${escapeHtml(e.message)}</p></div>`;
  }
}
