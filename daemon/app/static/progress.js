(() => {
  const { apiFetch, el } = window.JobBot;

  let appliedState = {
    sort: "applied_at",
    dir: "desc",
    followup_due: false,
    items: [],
    selectedCell: null,
    contextAppId: null,
  };

  function initTabs() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
        btn.classList.add("active");
        const target = document.getElementById(`tab-${btn.dataset.tab}`);
        if (target) target.classList.add("active");
        if (btn.dataset.tab === "applied") loadApplied();
        else loadPipeline();
      });
    });
  }

  async function loadPipeline() {
    const summary = await apiFetch("/api/progress/summary");
    const cards = document.getElementById("summary-cards");
    if (cards) {
      cards.replaceChildren();
      const metrics = [
        ["Discovered", summary.discovered],
        ["Matched", summary.matched],
        ["Ready", summary.ready],
        ["Submitted", summary.submitted],
        ["Confirmed", summary.confirmed],
        ["Awaiting Approval", summary.awaiting_approval],
        ["Follow-ups Due", summary.followups_due],
        ["Failed", summary.failed],
      ];
      for (const [label, val] of metrics) {
        const c = el("div", { class: "card" });
        c.appendChild(el("div", { class: "card-label" }, label));
        c.appendChild(el("div", { class: "card-val mono" }, val));
        cards.appendChild(c);
      }
    }

    const status = document.getElementById("pipe-filter-status")?.value || "";
    const source = document.getElementById("pipe-filter-source")?.value || "";
    const q = document.getElementById("pipe-search")?.value || "";
    const params = new URLSearchParams({ status, source, q });
    const data = await apiFetch(`/api/progress/jobs?${params.toString()}`);

    const attnPanel = document.getElementById("needs-attention-panel");
    const attnList = document.getElementById("needs-attention-list");
    if (attnPanel && attnList) {
      attnList.replaceChildren();
      if (data.needs_attention.length === 0) {
        attnPanel.classList.add("hidden");
      } else {
        attnPanel.classList.remove("hidden");
        for (const j of data.needs_attention) {
          const item = el("div", { class: "attention-item" });
          const info = el("div");
          info.appendChild(el("strong", {}, `${j.company || "Unknown"} — ${j.role_title || "Role"}`));
          info.appendChild(el("div", { class: "muted mono" }, `${j.form_state}: ${j.gate_reason || "Needs attention"}`));
          item.appendChild(info);

          const actions = el("div", { class: "toolbar-inline" });
          const openBtn = el("button", { class: "btn btn-secondary", type: "button" }, "Open in JobBot Chrome");
          openBtn.addEventListener("click", async () => {
            const res = await apiFetch(`/api/jobs/${j.id}/open-in-jobbot`, { method: "POST" });
            window.open(res.url, "_blank", "noopener");
          });
          const retryBtn = el("button", { class: "btn btn-primary", type: "button" }, "Retry");
          retryBtn.addEventListener("click", async () => {
            const isUnconfirmed = j.form_state === "UNCONFIRMED";
            if (isUnconfirmed && !confirm("This job is UNCONFIRMED and may have already submitted. Retry anyway?")) {
              return;
            }
            await apiFetch(`/api/jobs/${j.id}/retry?confirm_unconfirmed=${isUnconfirmed}`, { method: "POST" });
            await loadPipeline();
          });
          const skipBtn = el("button", { class: "btn btn-danger", type: "button" }, "Skip");
          skipBtn.addEventListener("click", async () => {
            await apiFetch(`/api/jobs/${j.id}/skip`, { method: "POST" });
            await loadPipeline();
          });
          actions.append(openBtn, retryBtn, skipBtn);
          item.appendChild(actions);
          attnList.appendChild(item);
        }
      }
    }

    const tbody = document.getElementById("pipeline-tbody");
    if (tbody) {
      tbody.replaceChildren();
      for (const j of data.jobs) {
        const tr = el("tr");
        tr.append(
          el("td", { class: "mono" }, j.id),
          el("td", {}, j.company || "-"),
          el("td", {}, j.role_title || "-"),
          el("td", { class: "mono" }, j.source),
          el("td", { class: "mono" }, j.faiss_score !== null ? Number(j.faiss_score).toFixed(2) : "-"),
          el("td", { class: "mono" }, j.action_type),
          el("td", { class: "mono" }, j.status),
          el("td", { class: "mono" }, j.form_state),
          el("td", { class: "mono" }, (j.updated_at || "").slice(0, 16))
        );
        tbody.appendChild(tr);
      }
    }
  }

  function buildAppliedQueryParams() {
    return new URLSearchParams({
      sort: appliedState.sort,
      dir: appliedState.dir,
      status: document.getElementById("app-filter-status")?.value || "",
      type: document.getElementById("app-filter-type")?.value || "",
      source: document.getElementById("app-filter-source")?.value || "",
      reply: document.getElementById("app-filter-reply")?.value || "",
      q: document.getElementById("app-search")?.value || "",
      followup_due: appliedState.followup_due ? "true" : "false",
    });
  }

  async function loadApplied() {
    const params = buildAppliedQueryParams();
    const csvLink = document.getElementById("btn-export-csv");
    const xlsxLink = document.getElementById("btn-export-xlsx");
    if (csvLink) csvLink.href = `/api/applied/export.csv?${params.toString()}`;
    if (xlsxLink) xlsxLink.href = `/api/applied/export.xlsx?${params.toString()}`;

    const data = await apiFetch(`/api/applied?${params.toString()}`);
    appliedState.items = data.items;
    const dueBadge = document.getElementById("due-count-badge");
    if (dueBadge) dueBadge.textContent = String(data.due_count);

    const tbody = document.getElementById("applied-tbody");
    if (!tbody) return;
    tbody.replaceChildren();

    const statusCounts = {};
    for (const it of data.items) {
      statusCounts[it.status] = (statusCounts[it.status] || 0) + 1;
      const tr = el("tr");
      if (it.followup_due) tr.classList.add("row-due");
      if (["INTERVIEW", "OFFER"].includes(it.reply_status)) tr.classList.add("row-highlight");
      if (["REJECTED", "GHOSTED"].includes(it.reply_status)) tr.classList.add("row-dim");

      tr.addEventListener("contextmenu", (ev) => {
        ev.preventDefault();
        appliedState.contextAppId = it.id;
        const menu = document.getElementById("row-context-menu");
        if (menu) {
          menu.style.left = `${ev.clientX}px`;
          menu.style.top = `${ev.clientY}px`;
          menu.classList.remove("hidden");
        }
      });

      const resumeTd = el("td");
      if (it.resume_filename) {
        resumeTd.appendChild(el("a", { href: `/resume/${it.id}.pdf`, target: "_blank" }, it.resume_filename));
      } else {
        resumeTd.textContent = "PDF removed";
      }

      const linkTd = el("td");
      linkTd.appendChild(el("a", { href: it.canonical_url, target: "_blank", rel: "noopener" }, "Open"));

      const replyTd = el("td");
      const replySel = el("select");
      for (const opt of ["NONE", "ACK", "REPLIED", "INTERVIEW", "OFFER", "REJECTED", "GHOSTED"]) {
        const o = el("option", { value: opt }, opt);
        if (opt === it.reply_status) o.selected = true;
        replySel.appendChild(o);
      }
      replySel.addEventListener("change", async () => {
        await apiFetch(`/api/applied/${it.id}/reply`, {
          method: "PATCH",
          body: JSON.stringify({ reply_status: replySel.value }),
        });
        await loadApplied();
      });
      replyTd.appendChild(replySel);

      const notesTd = el("td", { title: "Double-click to edit notes" }, it.notes || "");
      notesTd.addEventListener("dblclick", () => {
        const inp = el("input", { value: it.notes || "" });
        notesTd.replaceChildren(inp);
        inp.focus();
        const save = async () => {
          await apiFetch(`/api/applied/${it.id}/notes`, {
            method: "PATCH",
            body: JSON.stringify({ notes: inp.value }),
          });
          await loadApplied();
        };
        inp.addEventListener("keydown", (e) => {
          if (e.key === "Enter") save();
          if (e.key === "Escape") loadApplied();
        });
        inp.addEventListener("blur", save);
      });

      const fuText = it.followup_due
        ? "Due"
        : it.followup_snooze_until
          ? `Snoozed`
          : it.followup_count > 0
            ? `Sent #${it.followup_count}`
            : "-";

      tr.append(
        el("td", { class: "col-freeze-1 mono" }, it.id),
        el("td", { class: "mono" }, it.applied_at.slice(0, 10)),
        el("td", { class: "col-freeze-2" }, it.company),
        el("td", { class: "col-freeze-3" }, it.role_title),
        el("td", { class: "mono" }, it.source),
        el("td", { class: "mono" }, it.action_type),
        el("td", {}, el("span", { class: `badge badge-${it.status}` }, it.status)),
        el("td", { class: "mono" }, it.days_since),
        replyTd,
        el("td", {}, it.followup_due ? el("span", { class: "badge badge-DUE" }, "Due") : fuText),
        el("td", { class: "mono" }, it.faiss_score !== null ? Math.round(it.faiss_score * 100) : "-"),
        resumeTd,
        el("td", { class: "mono" }, (it.projects_used || []).join(", ")),
        el("td", {}, it.recruiter_email || "-"),
        linkTd,
        el("td", { class: "mono" }, it.confirmation_evidence || "-"),
        notesTd
      );
      tbody.appendChild(tr);
    }

    const footer = document.getElementById("applied-footer");
    if (footer) {
      const summaryParts = Object.entries(statusCounts).map(([k, v]) => `${k}: ${v}`);
      footer.textContent = `Total: ${data.total} | ${summaryParts.join(" | ")}`;
    }
  }

  function initAppliedGridInteractions() {
    document.querySelectorAll("#applied-grid thead th[data-sort]").forEach((th) => {
      th.addEventListener("click", () => {
        const col = th.dataset.sort;
        if (appliedState.sort === col) {
          appliedState.dir = appliedState.dir === "asc" ? "desc" : "asc";
        } else {
          appliedState.sort = col;
          appliedState.dir = "desc";
        }
        loadApplied();
      });
    });

    const dueBtn = document.getElementById("btn-due-filter");
    if (dueBtn) {
      dueBtn.addEventListener("click", () => {
        appliedState.followup_due = !appliedState.followup_due;
        dueBtn.classList.toggle("btn-primary", appliedState.followup_due);
        loadApplied();
      });
    }

    for (const id of ["app-filter-status", "app-filter-type", "app-filter-source", "app-filter-reply", "app-search"]) {
      const node = document.getElementById(id);
      if (node) node.addEventListener("input", loadApplied);
    }

    const menu = document.getElementById("row-context-menu");
    if (menu) {
      document.addEventListener("click", () => menu.classList.add("hidden"));
      menu.querySelectorAll("button").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const id = appliedState.contextAppId;
          if (!id) return;
          const act = btn.dataset.action;
          if (act === "snooze3") await apiFetch(`/api/applied/${id}/snooze`, { method: "POST", body: JSON.stringify({ days: 3 }) });
          else if (act === "snooze7") await apiFetch(`/api/applied/${id}/snooze`, { method: "POST", body: JSON.stringify({ days: 7 }) });
          else if (act === "mark-replied") await apiFetch(`/api/applied/${id}/reply`, { method: "PATCH", body: JSON.stringify({ reply_status: "REPLIED" }) });
          else if (act === "mark-rejected") await apiFetch(`/api/applied/${id}/reply`, { method: "PATCH", body: JSON.stringify({ reply_status: "REJECTED" }) });
          else if (act === "draft-followup") {
            try {
              await apiFetch(`/api/applied/${id}/followup-draft`, { method: "POST" });
              alert("Follow-up draft queued in /dashboard/emails.");
            } catch (e) {
              alert(e.message);
            }
          } else if (act === "delete") {
            if (!confirm("Delete this application and unlink its PDF? This also erases dedupe memory.")) return;
            await apiFetch(`/api/applied/${id}`, { method: "DELETE" });
          }
          await loadApplied();
        });
      });
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    initTabs();
    initAppliedGridInteractions();
    for (const id of ["pipe-filter-status", "pipe-filter-source", "pipe-search"]) {
      const node = document.getElementById(id);
      if (node) node.addEventListener("input", loadPipeline);
    }
    loadPipeline();
    window.addEventListener("jobbot:refresh", loadPipeline);
    setInterval(() => {
      if (document.getElementById("tab-pipeline")?.classList.contains("active")) {
        loadPipeline();
      }
    }, 8000);
  });
})();
