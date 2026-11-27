// Candidate toolkit: Weighted Matcher, Role-Aware Pitch Generator, Interview Prep, Watchlists, Trends, Audio
import { state, DEFAULT_SKILLS, escapeHtml, sanitizeUrl, showToast } from "./state.js";
import { apiFetch, saveProfile } from "./api.js";
import { renderTrendsCharts } from "./charts.js";

const CONCEPT_SYNONYMS = {
  vapt: ["vapt", "penetration testing", "pentesting", "pentest", "offensive security", "ethical hacking", "vulnerability assessment"],
  appsec: ["appsec", "application security", "burp suite", "burp", "dast", "sast", "owasp", "api security"],
  soc: ["soc", "security operations", "blue team", "siem", "splunk", "elastic", "soar", "log analysis"],
  dfir: ["dfir", "incident response", "forensics", "threat hunting", "malware analysis", "edr", "xdr"],
  cloud: ["cloud security", "aws", "azure", "gcp", "kubernetes", "k8s", "docker", "devsecops"],
  network: ["network security", "wireshark", "nmap", "tcp/ip", "firewall", "kali linux"],
  iam: ["iam", "identity", "oauth", "saml", "active directory", "okta", "zero trust"],
  grc: ["grc", "compliance", "iso 27001", "soc 2", "risk", "audit"],
};

export function calculateMatchScore(job) {
  if (typeof job.match_score === "number") {
    return {
      score: job.match_score,
      matched: job.matched_skills || [],
      missing: job.missing_skills || [],
    };
  }
  const skills = state.userSkills || [];
  if (!skills.length) return { score: 50, matched: [], missing: [] };
  const text = `${job.title || ""} ${job.description || ""} ${(job.domain_tags || []).join(" ")} ${(job.skills_required || []).join(" ")}`.toLowerCase();

  const userConcepts = new Set();
  const matched = [];
  skills.forEach((s) => {
    const sLow = s.toLowerCase().trim();
    if (!sLow) return;
    if (text.includes(sLow)) matched.push(sLow);
    for (const [concept, aliases] of Object.entries(CONCEPT_SYNONYMS)) {
      if (aliases.some((a) => sLow.includes(a) || a.includes(sLow))) {
        userConcepts.add(concept);
      }
    }
  });

  const jobConcepts = new Set();
  const missing = [];
  for (const [concept, aliases] of Object.entries(CONCEPT_SYNONYMS)) {
    const hit = aliases.find((a) => text.includes(a));
    if (hit) {
      jobConcepts.add(concept);
      if (!userConcepts.has(concept)) missing.push(hit);
    }
  }

  const coverage = jobConcepts.size > 0
    ? [...jobConcepts].filter((c) => userConcepts.has(c)).length / jobConcepts.size
    : (matched.length > 0 ? 0.65 : 0.3);

  let score = 38 + coverage * 48;
  if (job.job_type === "internship" || job.seniority_level === "internship") score += 9;
  if (job.is_india) score += 4;
  return {
    score: Math.max(15, Math.min(99, Math.round(score))),
    matched: [...new Set(matched)].slice(0, 6),
    missing: [...new Set(missing)].slice(0, 5),
  };
}

// ===== PROFILE & RESUME MATCHER MODAL =====
export function toggleProfileModal() {
  const modal = document.getElementById("profile-modal-overlay");
  if (!modal) return;
  const isHidden = modal.classList.contains("hidden");
  modal.classList.toggle("hidden", !isHidden);
  if (isHidden) {
    const inp = document.getElementById("user-skills-input");
    if (inp) inp.value = (state.userSkills || []).join(", ");
    const mutedInp = document.getElementById("muted-companies-input");
    if (mutedInp) mutedInp.value = (state.mutedCompanies || []).join(", ");
    renderQuickSkillsChips();
  }
}

export function renderQuickSkillsChips() {
  const container = document.getElementById("quick-skills-chips");
  if (!container) return;
  const popular = [
    "Linux", "Python", "Wireshark", "Burp Suite", "Nmap", "Splunk",
    "OWASP Top 10", "TCP/IP", "SIEM", "SOC", "Kali Linux", "ISO 27001",
    "Incident Response", "Git", "Cloud Security", "AWS", "Bash", "Docker",
    "Network Security", "Vulnerability Management", "Cryptography",
  ];
  container.innerHTML = popular.map((s) => {
    const selected = (state.userSkills || []).some((us) => us.toLowerCase() === s.toLowerCase());
    return `<span class="quick-chip ${selected ? "selected" : ""}" data-action="toggle-quick-skill" data-skill="${escapeHtml(s)}">${escapeHtml(s)}</span>`;
  }).join("");
}

export function toggleQuickSkill(skill) {
  const sLow = skill.toLowerCase();
  const exists = state.userSkills.some((us) => us.toLowerCase() === sLow);
  state.userSkills = exists
    ? state.userSkills.filter((us) => us.toLowerCase() !== sLow)
    : [...state.userSkills, sLow];
  const inp = document.getElementById("user-skills-input");
  if (inp) inp.value = state.userSkills.join(", ");
  renderQuickSkillsChips();
}

export async function saveUserSkills(reloadFn) {
  const inp = document.getElementById("user-skills-input");
  const mutedInp = document.getElementById("muted-companies-input");
  const parsed = (inp ? inp.value : "").split(/[,\n]+/).map((s) => s.trim().toLowerCase()).filter(Boolean);
  const parsedMuted = (mutedInp ? mutedInp.value : "").split(/[,\n]+/).map((s) => s.trim().toLowerCase()).filter(Boolean);

  state.userSkills = [...new Set(parsed)];
  state.mutedCompanies = [...new Set(parsedMuted)];
  localStorage.setItem("userSkills", JSON.stringify(state.userSkills));
  toggleProfileModal();
  showToast("Saving profile & queuing background rescore...");

  const res = await saveProfile({
    skills: state.userSkills,
    muted_companies: state.mutedCompanies,
    prefer_internship: state.preferInternship,
  });
  if (res && typeof res.rescored === "number") {
    showToast(`Profile saved (${res.rescored} jobs rescored)`);
  }
  if (reloadFn) reloadFn();
}

export function resetUserSkills() {
  state.userSkills = [...DEFAULT_SKILLS];
  localStorage.setItem("userSkills", JSON.stringify(state.userSkills));
  const inp = document.getElementById("user-skills-input");
  if (inp) inp.value = state.userSkills.join(", ");
  renderQuickSkillsChips();
  showToast("Skills reset to default cyber baseline.");
}

export function handleResumeDrop(e) {
  e.preventDefault();
  const dropzone = document.getElementById("resume-dropzone");
  if (dropzone) dropzone.classList.remove("dragover");
  const file = e.dataTransfer?.files?.[0];
  if (file) parseResumeFile(file);
}

export function handleResumeFileSelect(e) {
  const file = e.target?.files?.[0];
  if (file) parseResumeFile(file);
}

function parseResumeFile(file) {
  showToast(`Parsing ${file.name}...`);
  const reader = new FileReader();
  reader.onload = (evt) => extractAndApplySkillsFromText(String(evt.target?.result || ""));
  reader.readAsText(file);
}

function extractAndApplySkillsFromText(text) {
  const textLow = text.toLowerCase();
  const dictionary = [
    "linux", "python", "wireshark", "nmap", "burp suite", "splunk", "owasp",
    "tcp/ip", "siem", "soc", "kali linux", "iso 27001", "incident response", "git",
    "cloud security", "aws", "azure", "docker", "kubernetes", "sql", "cryptography",
    "reverse engineering", "malware", "vulnerability management", "mitre", "yara",
    "bash", "powershell", "firewall", "edr", "xdr", "identity", "iam", "zero trust",
    "network security", "active directory", "nessus", "metasploit", "snort", "suricata",
  ];
  const detected = dictionary.filter((skill) => textLow.includes(skill));
  if (!detected.length) {
    showToast("No direct cybersecurity keywords identified in document", 3000);
    return;
  }
  state.userSkills = [...new Set([...state.userSkills, ...detected])];
  localStorage.setItem("userSkills", JSON.stringify(state.userSkills));
  const inp = document.getElementById("user-skills-input");
  if (inp) inp.value = state.userSkills.join(", ");
  renderQuickSkillsChips();
  playCyberSound("pitch");
  showToast(`Extracted ${detected.length} skills from resume`, 3000);
}

// ===== ROLE-AWARE OUTREACH & PITCH GENERATOR =====
export async function openPitchGenerator(jobId) {
  let job = state.jobCache[jobId];
  if (!job || (job.description || "").length < 150) {
    try {
      const r = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (r.ok) {
        job = await r.json();
        state.jobCache[jobId] = job;
      }
    } catch {}
  }
  if (!job) return;
  state.currentJobForPitch = job;
  initPitchModal(job);
}

function initPitchModal(job) {
  state.currentPitchTab = "linkedin";
  document.getElementById("pitch-modal-title").textContent = `Outreach: ${job.company}`;
  document.getElementById("pitch-modal-sub").textContent = `${job.title} • ${job.location || "Remote"}`;
  document.querySelectorAll("#pitch-tabs .pill").forEach((p) => p.classList.remove("active"));
  document.getElementById("ptab-linkedin")?.classList.add("active");
  renderPitchContent();
  document.getElementById("pitch-modal-overlay")?.classList.remove("hidden");
}

export function closePitchModal() {
  document.getElementById("pitch-modal-overlay")?.classList.add("hidden");
}

export function switchPitchTab(tab) {
  state.currentPitchTab = tab;
  document.querySelectorAll("#pitch-tabs .pill").forEach((p) => p.classList.remove("active"));
  document.getElementById(`ptab-${tab}`)?.classList.add("active");
  renderPitchContent();
}

function renderPitchContent() {
  const j = state.currentJobForPitch;
  if (!j) return;
  const textarea = document.getElementById("pitch-output");
  if (!textarea) return;
  const match = calculateMatchScore(j);
  const matchedStr = (match.matched.length ? match.matched : state.userSkills || []).slice(0, 4).join(", ");
  const focusGaps = match.missing.length ? ` (actively upskilling in ${match.missing.slice(0, 2).join(", ")})` : "";
  const domainFocus = (j.domain_tags || []).slice(0, 2).join(" & ") || "cybersecurity operations";
  const isIntern = j.job_type === "internship" || j.seniority_level === "internship";

  if (state.currentPitchTab === "linkedin") {
    textarea.value = `Hi! Saw ${j.company}'s ${j.title} opening (${j.location || "Remote"}). With hands-on practice in ${matchedStr || "network defense and SIEM"} focused on ${domainFocus}, I'd love to connect and share my practical security work.`;
  } else if (state.currentPitchTab === "email") {
    textarea.value = `Subject: ${isIntern ? "Security Intern Application" : "Application"}: ${j.title} — [Your Name]

Hi ${j.company} Security Team,

I am applying for the ${j.title} role (${j.location || "Remote"}) at ${j.company}.

My practical baseline aligned with your ${domainFocus} focus:
- Hands-on experience with ${matchedStr || "Linux, Wireshark, and log analysis"}${focusGaps}
- Structured lab reports covering OWASP Top 10 and MITRE ATT&CK workflows
- Ready to start technical assessments immediately

Portfolio / GitHub: [Your Link]
Best regards,
[Your Name] | [Phone]`;
  } else {
    textarea.value = `Dear ${j.company} Hiring Manager,

I am writing to express strong interest in the ${j.title} role. Through focused security labs and automation tooling, I have built hands-on capability in ${matchedStr || "SIEM triage, vulnerability scanning, and Linux hardening"}${focusGaps}.

I welcome the opportunity to contribute directly to ${j.company}'s ${domainFocus} initiatives.

Sincerely,
[Your Name]`;
  }
}

export function copyPitchText() {
  const textarea = document.getElementById("pitch-output");
  if (!textarea) return;
  navigator.clipboard.writeText(textarea.value)
    .then(() => showToast("Pitch copied to clipboard"))
    .catch(() => showToast("Clipboard access denied"));
}

export function copyNotionTable() {
  const jobs = Object.values(state.jobCache);
  if (!jobs.length) {
    showToast("No opportunities currently loaded", 2500);
    return;
  }
  let md = "| Opportunity | Company | Location | Type | Match | Status | Apply Link |\n| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n";
  jobs.slice(0, 50).forEach((j) => {
    const stage = state.kanbanStages[j.id] || (j.applied ? "Applied" : "Wishlist");
    const match = calculateMatchScore(j);
    md += `| ${j.title} | ${j.company} | ${j.location || "Remote"} | ${j.job_type} | ${match.score}% | ${stage} | [Direct Apply](${sanitizeUrl(j.apply_url || "")}) |\n`;
  });
  navigator.clipboard.writeText(md)
    .then(() => showToast("Copied Markdown table to clipboard (50 rows)"))
    .catch(() => showToast("Clipboard write permission denied", 2500));
}

// ===== INTERVIEW PREP =====
const INTERVIEW_DATA = {
  soc: [
    { q: "What is the difference between Windows Event ID 4624 and 4625?", a: "4624 indicates a successful logon; 4625 indicates a failed logon attempt. Watch for Logon Type 3 (Network) and Type 10 (RDP).", tip: "Highlight brute-force correlation (4625 burst followed by 4624)." },
    { q: "Explain the Incident Response Lifecycle (PICERL).", a: "1. Preparation 2. Identification 3. Containment 4. Eradication 5. Recovery 6. Lessons Learned.", tip: "Containment happens before Eradication so attackers don't detect cleanup and pivot." },
    { q: "How do you triage a suspicious phishing email?", a: "Verify SPF/DKIM/DMARC headers, defang URLs, inspect attachments in an isolated sandbox, and hunt recipients in SIEM.", tip: "Never click live links on host systems." },
  ],
  pentest: [
    { q: "How do you prevent SQL Injection?", a: "Use parameterized queries (prepared statements) with bound parameters instead of string concatenation.", tip: "Clarify that ORMs can still suffer SQLi when raw queries are used." },
    { q: "Explain Stored, Reflected, and DOM XSS defenses.", a: "Strict output encoding/textContent rendering, strict Content Security Policy (CSP), and HttpOnly cookies.", tip: "Never insert untrusted HTML via innerHTML." },
  ],
  cloud: [
    { q: "Principle of Least Privilege in AWS IAM?", a: "Grant minimal permissions via scoped IAM Roles, avoid wildcard actions/resources, and use Permission Boundaries.", tip: "Mention IAM Access Analyzer." },
    { q: "Security Group vs Network ACL?", a: "Security Groups are stateful at the ENI/instance level (allow rules only); NACLs are stateless at the subnet level (allow + deny).", tip: "Statefulness is the critical distinction." },
  ],
  grc: [
    { q: "ISO 27001 vs SOC 2 Type II?", a: "ISO 27001 certifies an ISMS framework; SOC 2 Type II attests operating effectiveness of AICPA Trust Services Criteria over time.", tip: "Certification vs Attestation." },
  ],
  network: [
    { q: "Essential Linux triage commands?", a: "ss -tulnp (sockets), ps auxf (process tree), journalctl -xe (logs), crontab -l (persistence).", tip: "Verify binary integrity via package manager checksums." },
  ],
};

export function toggleInterviewModal() {
  const modal = document.getElementById("interview-modal-overlay");
  if (!modal) return;
  const isHidden = modal.classList.contains("hidden");
  modal.classList.toggle("hidden", !isHidden);
  if (isHidden) switchInterviewTab("soc");
}

export function switchInterviewTab(tab) {
  document.querySelectorAll("#interview-tabs .pill").forEach((p) => p.classList.remove("active"));
  document.getElementById(`itab-${tab}`)?.classList.add("active");
  const container = document.getElementById("interview-content");
  if (!container) return;
  const items = INTERVIEW_DATA[tab] || [];
  container.innerHTML = items.map((item, idx) => `
    <div class="cheat-item">
      <div class="cheat-q">Q${idx + 1}. ${escapeHtml(item.q)}</div>
      <div class="cheat-a">${escapeHtml(item.a)}</div>
      ${item.tip ? `<div class="cheat-tip"><strong>Pro Tip:</strong> ${escapeHtml(item.tip)}</div>` : ""}
    </div>`).join("");
}

// ===== WEB AUDIO FEEDBACK =====
let _audioCtx = null;
export function playCyberSound(type = "click") {
  if (localStorage.getItem("soundEnabled") === "false") return;
  try {
    if (!_audioCtx && (window.AudioContext || window.webkitAudioContext)) {
      _audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    }
    if (!_audioCtx) return;
    if (_audioCtx.state === "suspended") _audioCtx.resume();
    const osc = _audioCtx.createOscillator();
    const gain = _audioCtx.createGain();
    osc.connect(gain);
    gain.connect(_audioCtx.destination);
    const now = _audioCtx.currentTime;
    osc.type = type === "apply" ? "triangle" : "sine";
    osc.frequency.setValueAtTime(type === "apply" ? 440 : 880, now);
    osc.frequency.exponentialRampToValueAtTime(type === "apply" ? 880 : 440, now + 0.08);
    gain.gain.setValueAtTime(0.08, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + 0.08);
    osc.start(now);
    osc.stop(now + 0.08);
  } catch {}
}

export function toggleSound() {
  const next = localStorage.getItem("soundEnabled") === "false";
  localStorage.setItem("soundEnabled", next ? "true" : "false");
  showToast(next ? "Audio Feedback Enabled" : "Audio Feedback Muted");
}

// ===== WATCHLIST SUBSCRIPTIONS =====
export function toggleSubscriptionsModal() {
  const overlay = document.getElementById("subscriptions-modal-overlay");
  if (!overlay) return;
  const isHidden = overlay.classList.contains("hidden");
  overlay.classList.toggle("hidden", !isHidden);
  if (isHidden) loadSubscriptions();
}

export async function loadSubscriptions() {
  const listEl = document.getElementById("subscriptions-list");
  const countEl = document.getElementById("subscriptions-count");
  const navCountEl = document.getElementById("nav-subs-count");

  try {
    const res = await fetch("/api/subscriptions");
    if (!res.ok) throw new Error("Failed to load subscriptions");
    const data = await res.json();
    state.subscriptions = data.subscriptions || [];
    const activeCount = state.subscriptions.filter((s) => s.active).length;
    if (countEl) countEl.textContent = String(state.subscriptions.length);
    if (navCountEl) {
      navCountEl.textContent = String(activeCount);
      navCountEl.classList.toggle("hidden", activeCount === 0);
    }
    if (!listEl) return;
    if (!state.subscriptions.length) {
      listEl.innerHTML = '<div class="empty-state" style="padding:20px 0;"><p>No watchlists configured yet.</p></div>';
      return;
    }
    listEl.innerHTML = state.subscriptions.map((sub) => {
      const comp = sub.company || "*";
      const role = sub.role || "*";
      const qStr = encodeURIComponent(`${comp === "*" ? "" : comp} ${role === "*" ? "" : role} cybersecurity`.trim());
      return `
        <div class="subscription-card ${sub.active ? "" : "inactive"}">
          <div class="sub-info">
            <div class="sub-title-row">
              <span class="sub-company-tag">${escapeHtml(comp)}</span>
              <span class="sub-role-tag">${escapeHtml(role)}</span>
              <span class="sub-matches-badge">${sub.match_count || 0} live matches</span>
            </div>
          </div>
          <div class="sub-card-actions">
            <a href="https://www.google.com/search?q=${qStr}+jobs" target="_blank" rel="noopener noreferrer" class="btn-ext-search">Google</a>
            <a href="https://www.linkedin.com/jobs/search/?keywords=${qStr}" target="_blank" rel="noopener noreferrer" class="btn-ext-search">LinkedIn</a>
            <button class="btn-toggle-sub ${sub.active ? "active" : ""}" data-action="toggle-sub" data-sub-id="${Number(sub.id)}">${sub.active ? "Active" : "Paused"}</button>
            <button class="btn-sm" style="color:var(--danger)" data-action="delete-sub" data-sub-id="${Number(sub.id)}">Delete</button>
          </div>
        </div>`;
    }).join("");
  } catch (err) {
    if (listEl) listEl.innerHTML = `<p style="color:var(--danger)">${escapeHtml(err.message)}</p>`;
  }
}

export async function handleCreateSubscription(e, reloadJobsFn) {
  e.preventDefault();
  const company = (document.getElementById("sub-company-input")?.value || "").trim();
  const role = (document.getElementById("sub-role-input")?.value || "").trim();
  const notify_telegram = document.getElementById("sub-telegram-check")?.checked ?? true;
  if (!company && !role) {
    showToast("Specify a target company or role keyword", 3000);
    return;
  }
  const res = await apiFetch("/api/subscriptions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ company, role, notify_telegram }),
  });
  if (!res.ok) {
    showToast("Could not create watchlist", 3000);
    return;
  }
  showToast("Watchlist subscription added");
  if (document.getElementById("sub-company-input")) document.getElementById("sub-company-input").value = "";
  if (document.getElementById("sub-role-input")) document.getElementById("sub-role-input").value = "";
  await loadSubscriptions();
  if (reloadJobsFn) reloadJobsFn();
}

export async function toggleSubscriptionActive(subId, reloadJobsFn) {
  const res = await apiFetch(`/api/subscriptions/${Number(subId)}/toggle`, { method: "PATCH" });
  if (res.ok) {
    await loadSubscriptions();
    if (reloadJobsFn) reloadJobsFn();
  }
}

export async function deleteSubscription(subId, reloadJobsFn) {
  const res = await apiFetch(`/api/subscriptions/${Number(subId)}`, { method: "DELETE" });
  if (res.ok) {
    showToast("Watchlist deleted");
    await loadSubscriptions();
    if (reloadJobsFn) reloadJobsFn();
  }
}

// ===== TRENDS MODAL =====
export function toggleTrendsModal() {
  const overlay = document.getElementById("trends-modal-overlay");
  if (!overlay) return;
  const isHidden = overlay.classList.contains("hidden");
  overlay.classList.toggle("hidden", !isHidden);
  if (isHidden) loadTrends(30);
}

export async function loadTrends(days = 30, btnEl = null) {
  if (btnEl) {
    document.querySelectorAll("#trends-time-tabs .pill").forEach((p) => p.classList.remove("active"));
    btnEl.classList.add("active");
  }
  const tbody = document.getElementById("correlation-table-body");
  const kpiEl = document.getElementById("trends-total-tracked");
  try {
    const res = await fetch(`/api/trends/summary?days=${Number(days)}`);
    const data = await res.json();
    state.trendsData = data;
    if (kpiEl) kpiEl.textContent = `Tracked: ${(data.total_jobs || 0).toLocaleString()} jobs`;
    renderTrendsCharts(data);
    if (!tbody) return;
    const rows = data.correlation_matrix || [];
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="5" style="text-align:center;padding:20px;">No correlation data</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((row) => `
      <tr class="correlation-row" data-action="filter-correlation" data-company="${escapeHtml(row.company)}" data-role="${escapeHtml(row.role)}">
        <td style="font-weight:600;">${escapeHtml(row.company)}</td>
        <td><span class="sub-role-tag">${escapeHtml(row.role)}</span></td>
        <td><span class="correlation-freq-badge">${Number(row.count)} jobs</span></td>
        <td><span>${Number(row.percentage)}%</span></td>
        <td><button class="btn-sm">View Jobs</button></td>
      </tr>`).join("");
  } catch (err) {
    if (tbody) tbody.innerHTML = `<tr><td colspan="5">${escapeHtml(err.message)}</td></tr>`;
  }
}
