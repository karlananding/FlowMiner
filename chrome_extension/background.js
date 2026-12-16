// FlowMiner Local Bridge - MV3 service worker.
// Sends tab activations, navigations and content-script events to the local
// FlowMiner daemon. Only ever talks to http://127.0.0.1:18923. If the daemon
// is not running, events are dropped silently (no popups, no retries storm).
//
// Auth: every request carries X-FlowMiner-Token. The token lives in config.js,
// which the daemon writes from data/auth_token.txt on startup (git-ignored).

try {
  importScripts("config.js");
} catch (_e) {
  // config.js missing: start the FlowMiner daemon once, then reload the extension.
}
const TOKEN = self.FLOWMINER_TOKEN || "";

const ENDPOINT = "http://127.0.0.1:18923/event";
const FLUSH_MS = 1500;
const MAX_QUEUE = 500;

let queue = [];
let timer = null;

function isTrackable(url) {
  return typeof url === "string" && /^https?:\/\//.test(url);
}

function enqueue(event) {
  if (!isTrackable(event.url)) return;
  event.timestamp = Date.now();
  queue.push(event);
  if (queue.length > MAX_QUEUE) queue = queue.slice(-MAX_QUEUE);
  if (!timer) timer = setTimeout(flush, FLUSH_MS);
}

async function flush() {
  timer = null;
  if (!queue.length) return;
  const batch = queue;
  queue = [];
  if (!TOKEN) return; // not configured yet: never send unauthenticated
  try {
    await fetch(ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-FlowMiner-Token": TOKEN },
      body: JSON.stringify({ events: batch }),
    });
  } catch (_e) {
    // Daemon offline or paused for a game: drop silently.
  }
}

chrome.tabs.onActivated.addListener(async ({ tabId }) => {
  try {
    const tab = await chrome.tabs.get(tabId);
    enqueue({ event_type: "CHROME_TAB_ACTIVATED", url: tab.url, title: tab.title, tab_id: tabId });
  } catch (_e) { /* tab closed */ }
});

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (info.status === "complete" && tab.active) {
    enqueue({ event_type: "CHROME_NAVIGATE", url: tab.url, title: tab.title, tab_id: tabId });
  }
});

chrome.windows.onFocusChanged.addListener(async (windowId) => {
  if (windowId === chrome.windows.WINDOW_ID_NONE) return;
  try {
    const [tab] = await chrome.tabs.query({ active: true, windowId });
    if (tab) enqueue({ event_type: "CHROME_TAB_ACTIVATED", url: tab.url, title: tab.title, tab_id: tab.id });
  } catch (_e) { /* ignore */ }
});

// Events from content.js (clicks, copies, form submits).
chrome.runtime.onMessage.addListener((msg, sender) => {
  if (!msg || msg.__flowminer !== true || !sender.tab) return;
  const { __flowminer, ...event } = msg;
  event.url = sender.tab.url;
  event.title = sender.tab.title;
  event.tab_id = sender.tab.id;
  enqueue(event);
});
