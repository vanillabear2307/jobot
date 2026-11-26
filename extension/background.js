/* JobBot MV3 Service Worker: daemon fetch proxy, session-persisted runner loop, heartbeat & magic links */
const DAEMON_BASE = "http://127.0.0.1:8000";

chrome.action.onClicked.addListener(async (tab) => {
  if (tab && tab.windowId) {
    await chrome.sidePanel.open({ windowId: tab.windowId });
  }
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("jobbot_heartbeat", { periodInMinutes: 1 });
  chrome.alarms.create("jobbot_runner_tick", { periodInMinutes: 1 });
});

async function getExtToken() {
  const data = await chrome.storage.local.get(["extensionToken"]);
  return data.extensionToken || "";
}

async function daemonFetch(path, options = {}) {
  const token = await getExtToken();
  const headers = Object.assign({}, options.headers || {}, {
    "X-Extension-Token": token,
  });
  if (options.body && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }
  const resp = await fetch(`${DAEMON_BASE}${path}`, Object.assign({}, options, { headers }));
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`Daemon ${resp.status}: ${text}`);
  }
  return resp.json();
}

async function getSessionState() {
  const s = await chrome.storage.session.get(["running", "aborted", "activeJobsByTab"]);
  return {
    running: Boolean(s.running),
    aborted: Boolean(s.aborted),
    activeJobsByTab: s.activeJobsByTab || {},
  };
}

async function setActiveJobForTab(tabId, jobMeta) {
  const s = await getSessionState();
  s.activeJobsByTab[String(tabId)] = jobMeta;
  await chrome.storage.session.set({ activeJobsByTab: s.activeJobsByTab });
}

async function removeActiveJobForTab(tabId) {
  const s = await getSessionState();
  if (s.activeJobsByTab[String(tabId)]) {
    delete s.activeJobsByTab[String(tabId)];
    await chrome.storage.session.set({ activeJobsByTab: s.activeJobsByTab });
  }
}

async function hasOpenTabForJob(jobId) {
  if (!jobId) return false;
  const s = await getSessionState();
  let changed = false;
  let found = false;
  for (const [tidStr, meta] of Object.entries(s.activeJobsByTab)) {
    if (!meta || meta.id !== jobId) continue;
    try {
      await chrome.tabs.get(Number(tidStr));
      found = true;
    } catch (_err) {
      delete s.activeJobsByTab[tidStr];
      changed = true;
    }
  }
  if (changed) {
    await chrome.storage.session.set({ activeJobsByTab: s.activeJobsByTab });
  }
  return found;
}

chrome.tabs.onRemoved.addListener((tabId) => {
  removeActiveJobForTab(tabId).catch(() => {});
});

chrome.tabs.onCreated.addListener(async (tab) => {
  if (!tab.openerTabId) return;
  const s = await getSessionState();
  const parentJob = s.activeJobsByTab[String(tab.openerTabId)];
  if (parentJob) {
    await setActiveJobForTab(tab.id, parentJob);
  }
});

chrome.tabs.onUpdated.addListener(async (tabId, changeInfo, tab) => {
  if (changeInfo.status !== "complete") return;
  const s = await getSessionState();
  const jobMeta = s.activeJobsByTab[String(tabId)];
  if (!jobMeta) return;

  const url = tab.url || "";
  if (!/^https?:\/\//i.test(url)) return;
  if (/\/(formResponse|thanks|confirmation|application-submitted)/i.test(url)) {
    try {
      const shot = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "png" });
      await daemonFetch("/ext/evidence", {
        method: "POST",
        body: JSON.stringify({ job_id: jobMeta.id, attempt: "confirm", image_b64: shot }),
      });
      await daemonFetch("/ext/applications/confirm", {
        method: "POST",
        body: JSON.stringify({
          job_id: jobMeta.id,
          confirmation_evidence: `URL matched: ${url}`,
          answers_snapshot: jobMeta.answers || {},
        }),
      });
    } catch (_err) {
      /* ignore */
    }
    return;
  }

  try {
    await chrome.scripting.executeScript({
      target: { tabId, allFrames: true },
      files: ["content.js"],
    });
    await chrome.tabs.sendMessage(tabId, { type: "JOBBOT_RUN_STEP", job: jobMeta });
  } catch (_err) {
    /* tab may not allow scripting yet */
  }
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "jobbot_heartbeat") {
    try {
      await daemonFetch("/ext/heartbeat", { method: "POST", body: JSON.stringify({}) });
    } catch (_err) {
      /* daemon may be offline */
    }
    return;
  }

  if (alarm.name === "jobbot_runner_tick") {
    const s = await getSessionState();
    if (!s.running || s.aborted) return;
    try {
      const next = await daemonFetch("/ext/jobs/next");
      if (!next || !next.job) return;
      if (await hasOpenTabForJob(next.job.id)) return;
      const tab = await chrome.tabs.create({ url: next.job.canonical_url, active: true });
      await setActiveJobForTab(tab.id, next.job);
    } catch (_err) {
      /* ignore tick error */
    }
  }
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    if (msg.type === "DAEMON_FETCH") {
      const data = await daemonFetch(msg.path, msg.options || {});
      sendResponse({ ok: true, data });
      return;
    }
    if (msg.type === "CAPTURE_AND_GATE") {
      const tab = sender.tab;
      let shot = null;
      if (tab && tab.windowId) {
        shot = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "png" });
      }
      if (shot) {
        await daemonFetch("/ext/evidence", {
          method: "POST",
          body: JSON.stringify({ job_id: msg.jobId, attempt: "gate", image_b64: shot }),
        });
      }
      await daemonFetch(`/ext/jobs/${msg.jobId}/state`, {
        method: "POST",
        body: JSON.stringify({ form_state: "HUMAN_GATE", gate_reason: msg.reason }),
      });
      if (tab && tab.id && !msg.keepTabOpen) {
        await chrome.tabs.remove(tab.id);
      }
      sendResponse({ ok: true });
      return;
    }
    if (msg.type === "VERIFY_MAGIC_LINK") {
      const magicTab = await chrome.tabs.create({ url: msg.url, active: false });
      const waitLoad = new Promise((resolve) => {
        const listener = (tid, info) => {
          if (tid === magicTab.id && info.status === "complete") {
            chrome.tabs.onUpdated.removeListener(listener);
            resolve();
          }
        };
        chrome.tabs.onUpdated.addListener(listener);
      });
      await waitLoad;
      await chrome.tabs.remove(magicTab.id);
      if (sender.tab && sender.tab.id) {
        await chrome.tabs.reload(sender.tab.id);
      }
      sendResponse({ ok: true });
      return;
    }
    if (msg.type === "START_QUEUE") {
      await chrome.storage.session.set({ running: true, aborted: false });
      const next = await daemonFetch("/ext/jobs/next");
      if (next && next.job) {
        const openTabs = await chrome.tabs.query({});
        const existingTab = openTabs.find((t) => t.url && t.url.startsWith(next.job.canonical_url));
        if (existingTab && existingTab.id) {
          await setActiveJobForTab(existingTab.id, next.job);
          await chrome.tabs.update(existingTab.id, { active: true });
          await chrome.scripting.executeScript({ target: { tabId: existingTab.id, allFrames: true }, files: ["content.js"] });
          await chrome.tabs.sendMessage(existingTab.id, { type: "JOBBOT_RUN_STEP", job: next.job });
        } else if (!(await hasOpenTabForJob(next.job.id))) {
          const tab = await chrome.tabs.create({ url: next.job.canonical_url, active: true });
          await setActiveJobForTab(tab.id, next.job);
        }
      }
      sendResponse({ ok: true });
      return;
    }
    if (msg.type === "STOP_QUEUE") {
      await chrome.storage.session.set({ running: false, aborted: true });
      sendResponse({ ok: true });
      return;
    }
    if (msg.type === "INGEST_AND_FILL") {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (!tab || !tab.id) {
        sendResponse({ ok: false, error: "No active tab" });
        return;
      }
      const jobMeta = {
        id: msg.jobId || null,
        canonical_url: tab.url,
        role_hint: msg.roleHint || null,
        auto_submit_forms: false,
        interactive: true,
      };
      await setActiveJobForTab(tab.id, jobMeta);
      await chrome.scripting.executeScript({ target: { tabId: tab.id, allFrames: true }, files: ["content.js"] });
      await chrome.tabs.sendMessage(tab.id, { type: "JOBBOT_RUN_STEP", job: jobMeta });
      sendResponse({ ok: true });
      return;
    }
    sendResponse({ ok: false, error: "Unknown message type" });
  })().catch((err) => sendResponse({ ok: false, error: String(err) }));
  return true;
});
