// Real-time WebSocket subscriber with exponential backoff reconnect
import { state, showToast } from "./state.js";

let _onNewJobsCallback = null;
let _onStatsRefreshCallback = null;
let _pingInterval = null;
let _reconnectDelayMs = 1500;
let _reconnectTimer = null;

export function registerWsHandlers(onNewJobs, onStatsRefresh) {
  _onNewJobsCallback = onNewJobs;
  _onStatsRefreshCallback = onStatsRefresh;
}

export function showNewJobsBanner(count) {
  state.pendingNewJobs = count;
  const banner = document.getElementById("ws-banner");
  const txt = document.getElementById("ws-banner-text");
  if (txt) txt.textContent = `${count} new cybersecurity job${count !== 1 ? "s" : ""} discovered`;
  if (banner) banner.classList.remove("hidden");
}

export function dismissBanner() {
  const banner = document.getElementById("ws-banner");
  if (banner) banner.classList.add("hidden");
}

export function connectWebSocket() {
  if (_pingInterval) clearInterval(_pingInterval);
  if (_reconnectTimer) clearTimeout(_reconnectTimer);

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${proto}//${location.host}/ws`;

  try {
    state.ws = new WebSocket(url);
  } catch {
    return;
  }

  state.ws.onopen = () => {
    state.wsReady = true;
    _reconnectDelayMs = 1500;
    _pingInterval = setInterval(() => {
      if (state.ws && state.ws.readyState === 1) state.ws.send("ping");
    }, 25000);
  };

  state.ws.onmessage = (evt) => {
    try {
      const msg = JSON.parse(evt.data);
      if (msg.event === "scrape_complete" && msg.data && msg.data.new_jobs > 0) {
        showNewJobsBanner(msg.data.new_jobs);
        if (_onStatsRefreshCallback) _onStatsRefreshCallback();
      } else if (msg.event === "watchlist_match" && msg.data) {
        showToast(`Watchlist Match: ${msg.data.title} @ ${msg.data.company}`, 4000);
      } else if (msg.event === "rescore_complete" && msg.data) {
        showToast(`Profile rescored (${msg.data.rescored || 0} jobs updated)`, 2500);
        if (_onNewJobsCallback) _onNewJobsCallback();
        if (_onStatsRefreshCallback) _onStatsRefreshCallback();
      } else if (msg.event === "scrape_started") {
        showToast("Scrape cycle started in background...", 3000);
      }
    } catch {
      // Ignore malformed frames
    }
  };

  state.ws.onclose = () => {
    state.wsReady = false;
    if (_pingInterval) clearInterval(_pingInterval);
    _reconnectTimer = setTimeout(connectWebSocket, _reconnectDelayMs);
    _reconnectDelayMs = Math.min(30000, _reconnectDelayMs * 2);
  };
}

export async function pollNewJobs() {
  try {
    const res = await fetch(`/api/jobs/new?since=${encodeURIComponent(state.lastTimestamp)}`);
    const data = await res.json();
    if (data.count > 0) {
      showNewJobsBanner(data.count);
      if (_onStatsRefreshCallback) _onStatsRefreshCallback();
    }
  } catch {
    // Ignore transient network drops
  }
}
