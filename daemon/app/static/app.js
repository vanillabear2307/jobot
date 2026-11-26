(() => {
  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") : "";

  async function apiFetch(url, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    const method = (options.method || "GET").toUpperCase();
    if (["POST", "PUT", "PATCH", "DELETE"].includes(method)) {
      headers["X-CSRF-Token"] = csrfToken;
      if (options.body && !headers["Content-Type"]) {
        headers["Content-Type"] = "application/json";
      }
    }
    const resp = await fetch(url, Object.assign({}, options, { headers, credentials: "same-origin" }));
    if (!resp.ok) {
      let detail = resp.statusText;
      try {
        const data = await resp.json();
        if (data && data.detail) detail = data.detail;
      } catch (_err) {
        /* ignore */
      }
      throw new Error(detail || `HTTP ${resp.status}`);
    }
    return resp.json();
  }

  function el(tag, attrs = {}, text = null) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    if (text !== null && text !== undefined) node.textContent = String(text);
    return node;
  }

  async function refreshRunnerStatus() {
    try {
      const st = await apiFetch("/api/runner/status");
      const pill = document.getElementById("runner-status-pill");
      const caps = document.getElementById("runner-caps");
      const pauseBtn = document.getElementById("btn-toggle-pause");
      if (pill) {
        const pausedDomains = Object.keys(st.paused_domains || {}).length;
        pill.textContent = st.paused
          ? "Paused"
          : pausedDomains > 0
            ? `Running (${pausedDomains} domain paused)`
            : "Idle / Ready";
        pill.className = `pill ${st.paused ? "pill-paused" : "pill-idle"}`;
      }
      if (caps) {
        caps.textContent = `Forms: ${st.forms_today}/${st.daily_form_cap} | Emails: ${st.emails_today}/${st.daily_email_cap}`;
      }
      if (pauseBtn) {
        pauseBtn.textContent = st.paused ? "Resume" : "Pause";
        pauseBtn.dataset.paused = st.paused ? "1" : "0";
      }
    } catch (_err) {
      /* ignore polling error */
    }
  }

  function initGlobalControls() {
    const pauseBtn = document.getElementById("btn-toggle-pause");
    if (pauseBtn) {
      pauseBtn.addEventListener("click", async () => {
        const isPaused = pauseBtn.dataset.paused === "1";
        await apiFetch(isPaused ? "/api/automation/resume" : "/api/automation/pause", { method: "POST" });
        await refreshRunnerStatus();
      });
    }

    const scoutBtn = document.getElementById("btn-run-scout");
    if (scoutBtn) {
      scoutBtn.addEventListener("click", async () => {
        scoutBtn.disabled = true;
        scoutBtn.textContent = "Scouting...";
        try {
          await apiFetch("/api/scout/run", { method: "POST" });
          window.dispatchEvent(new CustomEvent("jobbot:refresh"));
        } catch (err) {
          alert(`Scout failed: ${err.message}`);
        } finally {
          scoutBtn.disabled = false;
          scoutBtn.textContent = "Run scout now";
        }
      });
    }

    const clearDbBtn = document.getElementById("btn-clear-db");
    if (clearDbBtn) {
      clearDbBtn.addEventListener("click", async () => {
        if (!confirm("Clear all jobs, applications, email drafts, and events from the database? (Settings and learned answer_cache are kept.)")) {
          return;
        }
        await apiFetch("/api/admin/clear-db", { method: "POST" });
        window.dispatchEvent(new CustomEvent("jobbot:refresh"));
        await refreshRunnerStatus();
      });
    }

    const drawer = document.getElementById("settings-drawer");
    const openBtn = document.getElementById("btn-open-settings");
    const closeBtn = document.getElementById("btn-close-settings");
    const saveBtn = document.getElementById("btn-save-settings");
    const form = document.getElementById("settings-form");
    const statusEl = document.getElementById("settings-status");

    if (openBtn && drawer && form) {
      openBtn.addEventListener("click", async () => {
        const settings = await apiFetch("/api/settings");
        form.replaceChildren();
        for (const [key, val] of Object.entries(settings)) {
          const row = el("div", { class: "setting-row" });
          row.appendChild(el("label", { for: `set_${key}` }, key));
          row.appendChild(el("input", { id: `set_${key}`, name: key, value: val }));
          form.appendChild(row);
        }
        statusEl.textContent = "";
        drawer.classList.remove("hidden");
      });
    }
    if (closeBtn && drawer) {
      closeBtn.addEventListener("click", () => drawer.classList.add("hidden"));
    }
    if (saveBtn && form) {
      saveBtn.addEventListener("click", async () => {
        const payload = {};
        for (const input of form.querySelectorAll("input")) {
          payload[input.name] = input.value;
        }
        try {
          await apiFetch("/api/settings", { method: "PUT", body: JSON.stringify(payload) });
          statusEl.textContent = "Saved.";
          await refreshRunnerStatus();
        } catch (err) {
          statusEl.textContent = `Error: ${err.message}`;
        }
      });
    }
  }

  window.JobBot = { apiFetch, el, refreshRunnerStatus };
  document.addEventListener("DOMContentLoaded", () => {
    initGlobalControls();
    refreshRunnerStatus();
    setInterval(refreshRunnerStatus, 8000);
  });
})();
