(() => {
  const { apiFetch, el } = window.JobBot;
  const selectedIds = new Set();
  let currentDrafts = [];

  function updateCounter() {
    const approvable = currentDrafts.filter((d) => d.state === "AWAITING_APPROVAL");
    const counter = document.getElementById("email-selection-counter");
    if (counter) {
      counter.textContent = `${selectedIds.size} of ${approvable.length} selected`;
    }
  }

  async function loadDrafts() {
    const data = await apiFetch("/api/emails/pending");
    currentDrafts = data.drafts || [];
    const tbody = document.getElementById("emails-tbody");
    if (!tbody) return;
    tbody.replaceChildren();

    for (const d of currentDrafts) {
      const tr = el("tr");
      const cbTd = el("td");
      if (d.state === "AWAITING_APPROVAL") {
        const cb = el("input", { type: "checkbox" });
        cb.checked = selectedIds.has(d.id);
        cb.addEventListener("change", () => {
          if (cb.checked) selectedIds.add(d.id);
          else selectedIds.delete(d.id);
          updateCounter();
        });
        cbTd.appendChild(cb);
      }

      const subjectLabel = d.kind === "FOLLOWUP" ? `[Follow-up #${d.followup_no}] ${d.subject}` : d.subject;
      const pdfTd = el("td");
      if (d.attached_pdf) {
        pdfTd.appendChild(el("a", { href: `/resume/staged/${d.job_id}.pdf`, target: "_blank" }, "Preview PDF"));
      } else {
        pdfTd.textContent = "-";
      }

      const actionsTd = el("td");
      const expandBtn = el("button", { class: "btn btn-secondary", type: "button" }, "Edit / Body");
      actionsTd.appendChild(expandBtn);
      if (d.state === "SEND_FAILED") {
        const retryBtn = el("button", { class: "btn btn-primary", type: "button" }, "Retry");
        retryBtn.addEventListener("click", async () => {
          await apiFetch(`/api/emails/${d.id}/retry`, { method: "POST" });
          await loadDrafts();
        });
        actionsTd.appendChild(retryBtn);
      }

      tr.append(
        cbTd,
        el("td", {}, d.company || "-"),
        el("td", {}, d.role_title || "-"),
        el("td", { class: "mono" }, d.recruiter_email || "-"),
        el("td", {}, subjectLabel),
        el("td", { class: "mono" }, d.faiss_score !== null ? Number(d.faiss_score).toFixed(2) : "-"),
        pdfTd,
        el("td", { class: "mono" }, (d.queued_at || "").slice(0, 16)),
        el("td", { class: "mono" }, d.state),
        actionsTd
      );

      const detailTr = el("tr", { class: "hidden" });
      const detailTd = el("td", { colspan: "10" });
      const subjInput = el("input", { value: d.subject, style: "width:100%;margin-bottom:6px;" });
      const bodyArea = el("textarea", { rows: "6", style: "width:100%;margin-bottom:6px;" }, d.body);
      const saveBtn = el("button", { class: "btn btn-primary", type: "button" }, "Save Edits");
      saveBtn.disabled = d.state !== "AWAITING_APPROVAL";
      saveBtn.addEventListener("click", async () => {
        await apiFetch(`/api/emails/${d.id}`, {
          method: "PATCH",
          body: JSON.stringify({ subject: subjInput.value, body: bodyArea.value }),
        });
        await loadDrafts();
      });
      detailTd.append(subjInput, bodyArea, saveBtn);
      detailTr.appendChild(detailTd);

      expandBtn.addEventListener("click", () => detailTr.classList.toggle("hidden"));
      tbody.append(tr, detailTr);
    }
    updateCounter();
  }

  document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("btn-select-all")?.addEventListener("click", () => {
      for (const d of currentDrafts) {
        if (d.state === "AWAITING_APPROVAL") selectedIds.add(d.id);
      }
      loadDrafts();
    });
    document.getElementById("btn-deselect-all")?.addEventListener("click", () => {
      selectedIds.clear();
      loadDrafts();
    });
    document.getElementById("btn-send-selected")?.addEventListener("click", async () => {
      const ids = Array.from(selectedIds);
      if (ids.length === 0) return;
      if (!confirm(`Approve and queue ${ids.length} email(s) for sending?`)) return;
      await apiFetch("/api/emails/approve", { method: "POST", body: JSON.stringify({ draft_ids: ids }) });
      selectedIds.clear();
      await loadDrafts();
    });
    document.getElementById("btn-reject-selected")?.addEventListener("click", async () => {
      const ids = Array.from(selectedIds);
      if (ids.length === 0) return;
      await apiFetch("/api/emails/reject", { method: "POST", body: JSON.stringify({ draft_ids: ids }) });
      selectedIds.clear();
      await loadDrafts();
    });
    loadDrafts();
  });
})();
