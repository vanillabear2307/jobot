(() => {
  let selectedRoleHint = null;

  function showStatus(msg, isError = false) {
    const el = document.getElementById("status-banner");
    if (!el) return;
    if (!msg) {
      el.classList.add("hidden");
      return;
    }
    el.textContent = msg;
    el.className = `banner ${isError ? "banner-error" : "banner-ok"}`;
  }

  function sendBg(msg) {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage(msg, (resp) => {
        if (chrome.runtime.lastError) {
          reject(new Error(chrome.runtime.lastError.message));
          return;
        }
        if (!resp || !resp.ok) reject(new Error(resp?.error || "Daemon/extension error"));
        else resolve(resp);
      });
    });
  }

  function daemonFetch(path, options = {}) {
    return sendBg({ type: "DAEMON_FETCH", path, options }).then((resp) => resp.data);
  }

  async function checkActiveTabApplied() {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const banner = document.getElementById("already-applied-banner");
    if (!tab || !tab.url || !banner) return;
    try {
      const res = await daemonFetch(`/ext/applications/check?url=${encodeURIComponent(tab.url)}`);
      if (res.already_applied) {
        banner.textContent = `Already Applied (${res.reason || "duplicate"})`;
        banner.classList.remove("hidden");
      } else {
        banner.classList.add("hidden");
      }
    } catch (_err) {
      banner.classList.add("hidden");
    }
  }

  async function refreshQueue() {
    const list = document.getElementById("queue-list");
    if (!list) return;
    try {
      const data = await daemonFetch("/ext/jobs/queue");
      list.replaceChildren();
      for (const j of data.jobs || []) {
        const div = document.createElement("div");
        div.className = "queue-item";
        const title = document.createElement("strong");
        title.textContent = `${j.company || "Unknown"} — ${j.role_title || "Role"}`;
        const meta = document.createElement("div");
        meta.textContent = `${j.status} / ${j.form_state}`;
        div.append(title, meta);
        list.appendChild(div);
      }
    } catch (err) {
      list.textContent = `Offline or invalid token: ${err.message}`;
    }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const stored = await chrome.storage.local.get(["extensionToken"]);
    const tokInput = document.getElementById("ext-token-input");
    if (tokInput && stored.extensionToken) tokInput.value = stored.extensionToken;

    document.getElementById("btn-save-token")?.addEventListener("click", async () => {
      const tok = tokInput.value.trim();
      if (!tok) {
        showStatus("Please paste EXTENSION_TOKEN first.", true);
        return;
      }
      await chrome.storage.local.set({ extensionToken: tok });
      try {
        await daemonFetch("/ext/ping");
        showStatus("Connected to daemon.", false);
        await refreshQueue();
        await checkActiveTabApplied();
      } catch (err) {
        showStatus(`Connection failed: ${err.message}`, true);
      }
    });

    document.querySelectorAll(".chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedRoleHint = btn.dataset.role || null;
        document.querySelectorAll(".chip").forEach((b) => b.classList.remove("primary"));
        btn.classList.add("primary");
      });
    });

    document.getElementById("btn-run-all")?.addEventListener("click", async () => {
      try {
        await daemonFetch("/ext/ping");
        await sendBg({ type: "START_QUEUE" });
        const existingDash = await chrome.tabs.query({ url: "http://127.0.0.1:8000/*" });
        if (existingDash.length === 0) {
          chrome.tabs.create({ url: "http://127.0.0.1:8000/dashboard/progress", active: false });
        }
        showStatus("Connected & queue runner started.", false);
        await refreshQueue();
      } catch (err) {
        showStatus(`Run failed: ${err.message}`, true);
      }
    });
    document.getElementById("btn-ingest-fill")?.addEventListener("click", async () => {
      try {
        await daemonFetch("/ext/ping");
        await sendBg({ type: "INGEST_AND_FILL", roleHint: selectedRoleHint });
        showStatus("Ingest & Fill started on active tab.", false);
      } catch (err) {
        showStatus(`Ingest & Fill failed: ${err.message}`, true);
      }
    });
    document.getElementById("btn-stop")?.addEventListener("click", async () => {
      try {
        await sendBg({ type: "STOP_QUEUE" });
        showStatus("Queue stopped.", false);
      } catch (err) {
        showStatus(`Stop failed: ${err.message}`, true);
      }
    });
    document.getElementById("btn-mark-applied")?.addEventListener("click", async () => {
      try {
        const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
        if (!tab || !tab.url) throw new Error("No active tab URL.");
        await daemonFetch("/ext/applications/mark-applied", {
          method: "POST",
          body: JSON.stringify({ url: tab.url, confirmation_evidence: "Marked manually in side panel" }),
        });
        showStatus("Marked as applied.", false);
        await checkActiveTabApplied();
        await refreshQueue();
      } catch (err) {
        showStatus(`Mark Applied failed: ${err.message}`, true);
      }
    });

    await refreshQueue();
    await checkActiveTabApplied();
  });
})();
