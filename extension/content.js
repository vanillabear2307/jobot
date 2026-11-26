/* JobBot Content Script: Shadow DOM + cross-origin frame support, 4-state router, combobox/date/repeater support, email OTP */
(() => {
  if (window.__jobbotInjected) return;
  window.__jobbotInjected = true;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function deepQueryAll(selector, root = document) {
    const results = [];
    const stack = [root];
    while (stack.length > 0) {
      const node = stack.pop();
      if (!node || !node.querySelectorAll) continue;
      results.push(...node.querySelectorAll(selector));
      for (const el of node.querySelectorAll("*")) {
        if (el.shadowRoot) stack.push(el.shadowRoot);
      }
    }
    return results;
  }

  function setNativeValue(el, value) {
    const proto = el.tagName === "TEXTAREA"
      ? HTMLTextAreaElement.prototype
      : el.tagName === "SELECT"
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype;
    const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
    if (descriptor && descriptor.set) descriptor.set.call(el, value);
    else el.value = value;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
  }

  function detectCaptchaOrSms() {
    const captchaEl = deepQueryAll(
      'iframe[src*="recaptcha" i], iframe[src*="hcaptcha" i], iframe[src*="turnstile" i], .g-recaptcha, .h-captcha, .cf-turnstile'
    ).find((el) => isElementVisible(el));
    if (captchaEl) {
      return "CAPTCHA detected";
    }
    const bodyText = document.body?.innerText || "";
    if (/sms\s*(otp|code|verification)|phone\s*(number\s*)?verification|verify\s+your\s+phone|text\s+message\s+code/i.test(bodyText)) {
      return "Phone/SMS verification gate detected";
    }
    return null;
  }

  async function fillSearchableCombobox(el, value) {
    if (!value) return false;
    el.focus();
    el.click();
    if (el.tagName === "INPUT") {
      setNativeValue(el, value);
    }
    await sleep(450);

    const options = deepQueryAll('[role="option"], [data-automation-id="promptOption"], li[role="option"]');
    const lowered = value.trim().toLowerCase();
    const match =
      options.find((o) => (o.innerText || "").trim().toLowerCase() === lowered) ||
      options.find((o) => (o.innerText || "").trim().toLowerCase().includes(lowered));
    if (match) {
      match.click();
      return true;
    }
    return false;
  }

  function fillDateInput(el, value) {
    if (!value) return;
    if (el.type === "date") {
      // Normalize YYYY-MM or YYYY-MM-DD
      const normalized = /^\d{4}-\d{2}$/.test(value) ? `${value}-01` : value;
      setNativeValue(el, normalized);
      return;
    }
    setNativeValue(el, value);
  }

  function isElementVisible(el) {
    if (!el) return false;
    if (el.tagName === "INPUT" && el.type === "file") return true;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 || rect.height > 0;
  }

  function isSearchOrChromeInput(el) {
    if (!el) return true;
    if (el.type === "search" || el.getAttribute("role") === "searchbox") return true;
    if (el.closest('header, nav, footer, [role="search"], [role="navigation"], [id*="cookie" i], [class*="cookie" i]')) {
      return true;
    }
    const sig = `${el.name || ""} ${el.id || ""} ${el.placeholder || ""} ${el.getAttribute("aria-label") || ""}`.toLowerCase();
    if (/^\s*(search|q|query|keyword|filter|language|locale)\b/.test(sig)) return true;
    return false;
  }

  function resolveAriaLabelledBy(el) {
    const ids = (el?.getAttribute("aria-labelledby") || "").trim().split(/\s+/).filter(Boolean);
    if (ids.length === 0) return "";
    return ids
      .map((id) => document.getElementById(id)?.innerText?.trim() || "")
      .filter(Boolean)
      .join(" ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function extractQuestionLabel(el, fallbackKey) {
    const labelEl = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
    const labelledBy = resolveAriaLabelledBy(el);
    const qContainer = el.closest('[data-automation-id="questionItem"], [role="listitem"]');
    const qHeading = qContainer?.querySelector('[role="heading"], h1, h2, h3, [data-automation-id="questionTitle"]')?.innerText?.trim();
    const raw = (
      labelledBy ||
      labelEl?.innerText ||
      el.getAttribute("aria-label") ||
      qHeading ||
      el.placeholder ||
      el.getAttribute("data-automation-id") ||
      fallbackKey
    ).replace(/\s+/g, " ").trim();
    // If placeholder/automation-id is generic (e.g. MS Forms "Enter your answer" / "textInput"), prefer qHeading
    if (qHeading && /^(enter your answer|textinput|single line text)$/i.test(raw)) {
      return qHeading.replace(/\s+/g, " ").trim();
    }
    return raw;
  }

  function extractFormFields() {
    const fields = [];
    const seenEls = new Set();
    const usedKeys = new Set();
    const uniqueKey = (rawKey, idx) => {
      let base = (rawKey || "").trim();
      if (!base || /^(textinput|questionitem|choiceitem)$/i.test(base)) {
        base = `field_${idx}`;
      }
      let k = base;
      let n = 1;
      while (usedKeys.has(k)) {
        k = `${base}_${idx}_${n++}`;
      }
      usedKeys.add(k);
      return k;
    };

    // 1. Radio groups (Microsoft Forms [role="radiogroup"], native input[type="radio"] groups)
    deepQueryAll('[role="radiogroup"]').forEach((group, idx) => {
      if (!isElementVisible(group) || isSearchOrChromeInput(group)) return;
      const radios = Array.from(group.querySelectorAll('[role="radio"], input[type="radio"]'));
      if (radios.length === 0) return;
      radios.forEach((r) => seenEls.add(r));
      const key = group.id || group.getAttribute("data-automation-id") || `rg_${idx}`;
      const label = extractQuestionLabel(group, key);
      const options = radios
        .map((r) => {
          const lbl = r.closest("label");
          return (
            r.getAttribute("data-value") ||
            r.getAttribute("aria-label") ||
            (r.tagName === "INPUT" && r.value && r.value !== "on" ? r.value : "") ||
            lbl?.innerText ||
            r.innerText ||
            ""
          ).replace(/\s+/g, " ").trim();
        })
        .filter(Boolean);
      fields.push({
        key,
        label,
        field_type: "radio",
        required: group.getAttribute("aria-required") === "true" || /required|\*/i.test(label),
        options,
        _el: group,
        _radios: radios,
      });
    });

    // Native input[type="radio"] not already inside a [role="radiogroup"]
    const nativeRadioGroups = new Map();
    deepQueryAll('input[type="radio"]').forEach((r) => {
      if (seenEls.has(r) || !isElementVisible(r) || isSearchOrChromeInput(r)) return;
      const gName = r.name || "radio_default";
      if (!nativeRadioGroups.has(gName)) nativeRadioGroups.set(gName, []);
      nativeRadioGroups.get(gName).push(r);
      seenEls.add(r);
    });
    for (const [gName, radios] of nativeRadioGroups.entries()) {
      const label = extractQuestionLabel(radios[0], gName);
      const options = radios
        .map((r) => (r.closest("label")?.innerText || r.getAttribute("aria-label") || r.value || "").replace(/\s+/g, " ").trim())
        .filter(Boolean);
      fields.push({
        key: gName,
        label,
        field_type: "radio",
        required: radios.some((r) => r.required || r.getAttribute("aria-required") === "true"),
        options,
        _el: radios[0],
        _radios: radios,
      });
    }

    // 2. Standard inputs, selects, textareas, and date inputs (excluding radio already grouped)
    const inputs = deepQueryAll("input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=radio]), textarea, select");
    inputs.forEach((el, idx) => {
      if (seenEls.has(el) || !isElementVisible(el) || isSearchOrChromeInput(el)) return;
      seenEls.add(el);
      const key = uniqueKey(el.name || el.id || el.getAttribute("data-automation-id"), idx);
      const label = extractQuestionLabel(el, key);
      const options = el.tagName === "SELECT"
        ? Array.from(el.options).map((o) => o.text.trim()).filter(Boolean)
        : [];
      const isCombo = el.getAttribute("role") === "combobox" || el.getAttribute("aria-haspopup") === "listbox";
      fields.push({
        key,
        label,
        field_type: isCombo ? "combobox" : (el.type || el.tagName.toLowerCase()),
        required: el.required || el.getAttribute("aria-required") === "true" || /required|\*/i.test(label),
        options,
        _el: el,
        _isCombo: isCombo,
      });
    });

    // 3. Non-input ARIA combobox buttons (Workday / Oracle / custom dropdowns)
    deepQueryAll('button[aria-haspopup="listbox"], [role="combobox"]:not(input)').forEach((el, idx) => {
      if (seenEls.has(el) || !isElementVisible(el) || isSearchOrChromeInput(el)) return;
      const key = el.id || el.getAttribute("data-automation-id") || `combo_${idx}`;
      const label = extractQuestionLabel(el, key);
      fields.push({
        key,
        label,
        field_type: "combobox",
        required: el.getAttribute("aria-required") === "true",
        options: [],
        _el: el,
        _isCombo: true,
      });
    });

    // 4. Google Forms ARIA listitem widgets
    deepQueryAll('[role="listitem"]').forEach((item, idx) => {
      const heading = item.querySelector('[role="heading"]')?.innerText?.trim();
      if (!heading) return;
      const radios = Array.from(item.querySelectorAll('[role="radio"], [role="checkbox"]'));
      if (radios.some((r) => seenEls.has(r))) return;
      const options = radios
        .map((r) =>
          (
            r.getAttribute("data-value") ||
            r.getAttribute("aria-label") ||
            r.closest("label")?.innerText ||
            r.innerText ||
            ""
          ).replace(/\s+/g, " ").trim()
        )
        .filter(Boolean);
      const textInput = item.querySelector("input[type=text], input[type=email], textarea");
      if (textInput && seenEls.has(textInput)) return;
      if (radios.length > 0 || textInput) {
        radios.forEach((r) => seenEls.add(r));
        fields.push({
          key: uniqueKey(`gf_${idx}`, idx),
          label: heading,
          field_type: radios.length > 0 ? "radio" : "text",
          required: heading.includes("*"),
          options,
          _el: textInput || item,
          _radios: radios,
        });
      }
    });

    // 5. Standalone ARIA checkboxes (e.g. Google Forms "Record <email> as the email to be included")
    deepQueryAll('[role="checkbox"]').forEach((cb, idx) => {
      if (seenEls.has(cb) || !isElementVisible(cb) || isSearchOrChromeInput(cb)) return;
      seenEls.add(cb);
      const cbText = (
        cb.getAttribute("data-value") ||
        cb.getAttribute("aria-label") ||
        cb.closest("label")?.innerText ||
        cb.innerText ||
        ""
      ).replace(/\s+/g, " ").trim();
      const key = uniqueKey(cb.id || cb.getAttribute("data-automation-id") || `cb_${idx}`, idx);
      const label = cbText || extractQuestionLabel(cb, key);
      fields.push({
        key,
        label,
        field_type: "checkbox",
        required: cb.getAttribute("aria-required") === "true" || /record .*email to be included/i.test(label),
        options: cbText ? [cbText] : [],
        _el: cb,
        _radios: [cb],
      });
    });
    return fields;
  }

  async function daemonProxy(path, options = {}) {
    return new Promise((resolve, reject) => {
      chrome.runtime.sendMessage({ type: "DAEMON_FETCH", path, options }, (resp) => {
        if (!resp || !resp.ok) reject(new Error(resp?.error || "Proxy failed"));
        else resolve(resp.data);
      });
    });
  }

  function attachResumePdf(fileInput, b64, filename) {
    if (!fileInput || !b64) return false;
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const file = new File([bytes], filename || "resume.pdf", { type: "application/pdf" });
    const dt = new DataTransfer();
    dt.items.add(file);
    fileInput.files = dt.files;
    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    return fileInput.files.length > 0;
  }

  function fillSplitOrSingleOtp(code) {
    const splitBoxes = deepQueryAll('input[maxlength="1"]');
    if (splitBoxes.length >= 4) {
      try {
        const dt = new DataTransfer();
        dt.setData("text/plain", code);
        splitBoxes[0].dispatchEvent(new ClipboardEvent("paste", { clipboardData: dt, bubbles: true }));
      } catch (_err) {
        /* fallback to per-box native setter */
      }
      splitBoxes.forEach((box, idx) => {
        if (idx < code.length) setNativeValue(box, code[idx]);
      });
      return true;
    }
    const single = deepQueryAll('input[name*="otp" i], input[name*="code" i], input[autocomplete="one-time-code"], input[type="text"], input[type="number"]')[0];
    if (single) {
      setNativeValue(single, code);
      return true;
    }
    return false;
  }

  async function handleEmailOtpFlow(host, email, sinceTs) {
    for (let attempt = 0; attempt < 12; attempt++) {
      await sleep(5000);
      const otpRes = await daemonProxy("/ext/auth/otp", {
        method: "POST",
        body: JSON.stringify({ host, email, since_ts: sinceTs }),
      });
      if (!otpRes.found) continue;
      if (otpRes.magic_link) {
        chrome.runtime.sendMessage({ type: "VERIFY_MAGIC_LINK", url: otpRes.magic_link });
        return true;
      }
      if (otpRes.otp_code) {
        fillSplitOrSingleOtp(otpRes.otp_code);
        const verifyBtn = deepQueryAll('button[type="submit"], button').find((b) =>
          /verify|confirm|submit|continue/i.test((b.innerText || "").trim())
        );
        if (verifyBtn) verifyBtn.click();
        return true;
      }
    }
    return false;
  }

  function armConfirmationObserver(jobId, answers) {
    let settled = false;
    const done = async (confirmed, evidence) => {
      if (settled) return;
      settled = true;
      observer.disconnect();
      if (confirmed) {
        await daemonProxy("/ext/applications/confirm", {
          method: "POST",
          body: JSON.stringify({ job_id: jobId, confirmation_evidence: evidence, answers_snapshot: answers }),
        });
      } else {
        await daemonProxy(`/ext/jobs/${jobId}/state`, {
          method: "POST",
          body: JSON.stringify({ form_state: "UNCONFIRMED", gate_reason: "Confirmation timeout (20s)" }),
        });
      }
    };

    const observer = new MutationObserver(() => {
      const txt = (document.body?.innerText || "").toLowerCase();
      if (/thank you|application (submitted|received)|your response has been recorded/i.test(txt)) {
        done(true, "Confirmation text observed in DOM");
      }
    });
    if (document.body) {
      observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    }
    setTimeout(() => done(false, ""), 20000);
  }

  let runningStep = false;
  let lastPageSig = "";
  let samePageAttempts = 0;

  function normText(el) {
    return (el?.innerText || el?.getAttribute("aria-label") || el?.value || "").replace(/\s+/g, " ").trim();
  }

  function scheduleNextStep(job, delayMs = 1500) {
    setTimeout(() => {
      runStateMachine(job).catch((err) => console.warn("JobBot SPA step error:", err));
    }, delayMs);
  }

  async function decidePageActionFallback(job) {
    const clickableEls = deepQueryAll("a, button, [role=button], [data-identifier]").filter(
      (el) => isElementVisible(el) && normText(el).length > 0
    );
    const clickables = clickableEls.slice(0, 40).map((el, idx) => ({
      index: idx,
      tag: el.tagName.toLowerCase(),
      text: normText(el).slice(0, 80),
    }));
    if (clickables.length === 0) return false;
    const dec = await daemonProxy("/ext/page/decide", {
      method: "POST",
      body: JSON.stringify({
        url: location.href,
        page_text: (document.body?.innerText || "").slice(0, 2000),
        clickables,
      }),
    });
    if (dec.action === "CLICK" && dec.target_index !== null && clickableEls[dec.target_index]) {
      clickableEls[dec.target_index].click();
      scheduleNextStep(job, 1800);
      return true;
    }
    if (dec.action === "HUMAN_GATE" && job.id) {
      chrome.runtime.sendMessage({ type: "CAPTURE_AND_GATE", jobId: job.id, reason: dec.reason || "LLM gated page" });
      return true;
    }
    return false;
  }

  async function runStateMachine(job) {
    if (runningStep) return;
    runningStep = true;
    try {
      await _runStateMachineInner(job);
    } finally {
      runningStep = false;
    }
  }

  async function _runStateMachineInner(job) {
    const pageSig = `${location.href}|${(document.body?.innerText || "").slice(0, 300)}`;
    if (pageSig === lastPageSig) {
      samePageAttempts += 1;
      if (samePageAttempts > 3) {
        console.warn("JobBot: max retries reached on unchanged page", location.href);
        return;
      }
    } else {
      lastPageSig = pageSig;
      samePageAttempts = 0;
    }

    // 1. LANDING: wait briefly for SPA (Oracle/Workday) to render, then check for Apply CTA
    let fields = extractFormFields();
    if (window !== window.top) {
      const hasAuthOrAction =
        deepQueryAll('input[type="password"], [data-identifier]').length > 0 ||
        deepQueryAll("a, button, [role=button]").some((b) =>
          /\b(apply|continue with google|sign in with google)\b/i.test(normText(b))
        );
      if (fields.length === 0 && !hasAuthOrAction) return;
    }

    if (fields.length === 0) {
      for (let w = 0; w < 10; w++) {
        const applyBtn = deepQueryAll("a, button, [role=button]").find((b) =>
          isElementVisible(b) &&
          /^(apply|apply now|apply manually|apply for (this )?job|apply on company site|start application|i'm interested)$/i.test(normText(b))
        );
        if (applyBtn) {
          applyBtn.click();
          scheduleNextStep(job, 1800);
          return;
        }
        await sleep(500);
        fields = extractFormFields();
        if (fields.length > 0) break;
      }
    }

    // 2. AUTH_WALL: Google account picker / consent + "Continue with Google" + email/password + OTP
    if (location.hostname === "accounts.google.com") {
      const acct = deepQueryAll("[data-identifier]")[0];
      if (acct) {
        acct.click();
        scheduleNextStep(job, 1800);
        return;
      }
      const consentBtn = deepQueryAll("button, [role=button]").find((b) =>
        /^(continue|allow)$/i.test(normText(b))
      );
      if (consentBtn) {
        consentBtn.click();
        scheduleNextStep(job, 1800);
        return;
      }
    }

    const googleBtn = deepQueryAll("a, button, [role=button]").find((b) =>
      isElementVisible(b) && /\b(continue|sign\s*in|log\s*in|login)\s+with\s+google\b/i.test(normText(b))
    );
    if (googleBtn) {
      googleBtn.click();
      scheduleNextStep(job, 1800);
      return;
    }

    const pwdInput = deepQueryAll('input[type="password"]').find((el) => isElementVisible(el));
    if (pwdInput) {
      const host = location.hostname;
      const auth = await daemonProxy("/ext/auth/resolve", {
        method: "POST",
        body: JSON.stringify({ host, mode: "LOGIN_OR_SIGNUP" }),
      });
      const emailInput = deepQueryAll('input[type="email"], input[name*="email" i]').find((el) => isElementVisible(el));
      if (emailInput) setNativeValue(emailInput, auth.email);
      setNativeValue(pwdInput, auth.password);
      const confirmPwd = deepQueryAll('input[type="password"]').filter((el) => isElementVisible(el))[1];
      if (confirmPwd) setNativeValue(confirmPwd, auth.password);

      const sinceTs = Date.now() / 1000;
      await chrome.storage.session.set({ otpSinceTs: sinceTs });

      const authBtn = deepQueryAll('button[type="submit"], input[type="submit"], button').find((b) =>
        isElementVisible(b) && /create account|sign up|register|sign in|log in|continue|send code/i.test(normText(b))
      );
      if (authBtn) {
        authBtn.click();
        await handleEmailOtpFlow(host, auth.email, sinceTs);
        scheduleNextStep(job, 1800);
      }
      return;
    }

    // Check if page is currently an email OTP step (without password field)
    if (/verification\s*code|enter\s*(the\s*)?otp|check\s*your\s*email/i.test(document.body?.innerText || "")) {
      const s = await chrome.storage.session.get(["otpSinceTs"]);
      const host = location.hostname;
      const auth = await daemonProxy("/ext/auth/resolve", {
        method: "POST",
        body: JSON.stringify({ host, mode: "LOGIN_OR_SIGNUP" }),
      });
      await handleEmailOtpFlow(host, auth.email, s.otpSinceTs || (Date.now() / 1000 - 30));
      scheduleNextStep(job, 1800);
      return;
    }

    // 3. FORM_STEP: expand dynamic Experience/Education repeaters if present and empty
    const addBtn = deepQueryAll("button").find((b) =>
      isElementVisible(b) && /^add(\s+(another|work experience|experience|education))?$/i.test(normText(b))
    );
    if (addBtn && fields.length < 3) {
      addBtn.click();
      await sleep(400);
      fields = extractFormFields();
    }

    if (fields.length === 0) {
      await decidePageActionFallback(job);
      return;
    }
    const payloadFields = fields.map(({ _el, _radios, _isCombo, ...rest }) => rest);
    const resolved = await daemonProxy("/ext/autofill/resolve", {
      method: "POST",
      body: JSON.stringify({
        url: location.href,
        role_hint: job.role_hint || null,
        job_id: job.id || null,
        fields: payloadFields,
      }),
    });

    for (const f of fields) {
      const ans = resolved.answers[f.key];
      if (!ans) continue;
      if (f._radios && f._radios.length > 0) {
        const want = ans.trim().toLowerCase();
        const getRadioText = (r) =>
          (
            r.getAttribute("data-value") ||
            r.getAttribute("aria-label") ||
            (r.tagName === "INPUT" && r.value && r.value !== "on" ? r.value : "") ||
            r.closest("label")?.innerText ||
            r.innerText ||
            ""
          ).replace(/\s+/g, " ").trim().toLowerCase();
        let target =
          f._radios.find((r) => getRadioText(r) === want) ||
          f._radios.find((r) => getRadioText(r).includes(want) || want.includes(getRadioText(r)));
        if (
          !target &&
          f._radios.length === 1 &&
          f._radios[0].getAttribute("role") === "checkbox" &&
          (/^(true|yes|i agree|agree|checked|1)$/i.test(want) ||
            (want.includes("@") && getRadioText(f._radios[0]).includes("email")))
        ) {
          target = f._radios[0];
        }
        if (target && target.getAttribute("aria-checked") !== "true") {
          target.click();
        }
      } else if (f._isCombo && f._el) {
        await fillSearchableCombobox(f._el, ans);
      } else if (f._el && f._el.type === "checkbox") {
        const shouldCheck = /^(true|yes|i agree|agree|checked|1)$/i.test(ans.trim());
        if (Boolean(f._el.checked) !== shouldCheck) f._el.click();
      } else if (f._el && f._el.type === "date") {
        fillDateInput(f._el, ans);
      } else if (f._el && f._el.type !== "file") {
        setNativeValue(f._el, ans);
      }
    }

    const fileInput = deepQueryAll('input[type="file"]')[0];
    let resumeOk = !fileInput;
    let fileGateReason = "";
    if (fileInput && resolved.resume_b64) {
      resumeOk = attachResumePdf(fileInput, resolved.resume_b64, resolved.resume_name);
      if (!resumeOk) fileGateReason = "Resume attachment failed";
    } else if (!fileInput) {
      const addFileBtn = deepQueryAll("button, [role=button]").find((b) =>
        isElementVisible(b) && /^(add file|upload resume|attach resume|upload cv)$/i.test(normText(b))
      );
      if (addFileBtn) {
        resumeOk = false;
        fileGateReason = "Manual file upload required (no <input type='file'>; Google Picker / custom uploader)";
      }
    }

    const gate = detectCaptchaOrSms();
    if (gate) {
      if (resolved.job_id) {
        chrome.runtime.sendMessage({
          type: "CAPTURE_AND_GATE",
          jobId: resolved.job_id,
          reason: gate,
          keepTabOpen: Boolean(job.interactive),
        });
      }
      return;
    }

    if ((resolved.gates && resolved.gates.length > 0) || !resumeOk) {
      const reason = fileGateReason || `Gated fields: ${resolved.gates.join(", ")}`;
      chrome.runtime.sendMessage({
        type: "CAPTURE_AND_GATE",
        jobId: resolved.job_id,
        reason,
        keepTabOpen: Boolean(job.interactive),
      });
      return;
    }

    const nextBtn = deepQueryAll("button, [role=button]").find((b) =>
      isElementVisible(b) && /^(next|save and continue|save & continue|continue|review|proceed)$/i.test(normText(b))
    );
    if (nextBtn) {
      nextBtn.click();
      scheduleNextStep(job, 1800);
      return;
    }

    const submitBtn = deepQueryAll('button[type="submit"], input[type="submit"], button, [role=button]').find((b) =>
      isElementVisible(b) && /\b(submit|apply)\b/i.test(normText(b))
    );
    if (submitBtn) {
      if (job.auto_submit_forms) {
        await daemonProxy(`/ext/jobs/${resolved.job_id}/state`, {
          method: "POST",
          body: JSON.stringify({ form_state: "SUBMITTING" }),
        });
        submitBtn.click();
        armConfirmationObserver(resolved.job_id, resolved.answers);
      } else if (resolved.job_id) {
        chrome.runtime.sendMessage({
          type: "CAPTURE_AND_GATE",
          jobId: resolved.job_id,
          reason: "Ready to submit (AUTO_SUBMIT_FORMS is false)",
        });
      }
      return;
    }

    // Fallback: if fields were filled (e.g. email-only login or custom step) but no standard Next/Submit matched
    await decidePageActionFallback(job);
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg.type === "JOBBOT_RUN_STEP") {
      runStateMachine(msg.job || {}).catch((err) => console.warn("JobBot step error:", err));
    }
  });
})();
