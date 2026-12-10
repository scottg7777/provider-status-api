/* Claim Status tab: batch Stedi 276/277 checks with root causes. Plain JS, no build step. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const money = (v) => (v == null || v === "" ? "—" : Number(v).toLocaleString("en-US", { style: "currency", currency: "USD" }));
  const st = { config: null, review: null, batch: null, poll: null, open: new Set(), rerunning: new Set(), filters: { problems: false, payer: "", bucket: "", category: "", q: "" } };

  const BUCKET_KIND = {
    paid: "good", finalized: "info", pending: "muted", acknowledged: "muted", partial: "warn", denied: "bad",
    info_requested: "warn", rejected: "bad", not_found: "bad", multiple: "warn", error: "bad", invalid: "muted",
  };
  const REVIEW_COLS = [
    ["payer_name", "Payer", 150], ["payer_id", "Payer ID", 80], ["billing_npi", "Billing NPI", 110], ["billing_tin", "TIN", 95],
    ["rendering_npi", "Rendering NPI", 110], ["member_id", "Member ID", 120], ["subscriber_first_name", "Sub first", 100],
    ["subscriber_last_name", "Sub last", 110], ["subscriber_dob", "Sub DOB", 105], ["subscriber_gender", "Sex", 44],
    ["patient_is_subscriber", "Self?", 50], ["patient_first_name", "Pt first", 100], ["patient_last_name", "Pt last", 110],
    ["patient_dob", "Pt DOB", 105], ["patient_gender", "Pt sex", 50], ["dos_from", "DOS from", 105], ["dos_to", "DOS to", 105],
    ["billed_amount", "Billed", 80], ["expected_amount", "Expected", 80], ["patient_account_number", "Acct #", 100],
    ["payer_claim_number", "Payer claim #", 120], ["cpt_codes", "CPT", 90],
    ["billing_provider_name", "Billing provider", 150], ["rendering_provider_name", "Rendering provider", 150],
  ];

  async function api(url, options) {
    const res = await fetch(url, options);
    const raw = await res.text();
    let data = null;
    try { data = raw ? JSON.parse(raw) : null; } catch { data = null; }
    if (!res.ok) {
      const d = data && (data.detail || data.message);
      throw new Error(Array.isArray(d) ? d.map((x) => x.msg || x).join("; ") : d || `Request failed (${res.status})`);
    }
    return data;
  }
  function status(msg, kind) {
    const el = $("cs-status");
    el.hidden = !msg;
    el.className = "status-line" + (kind ? " " + kind : "");
    el.textContent = msg || "";
  }
  const badge = (label, kind) => `<span class="badge badge-${kind || "muted"}">${esc(label)}</span>`;

  // ------------------------------------------------------------ config + upload
  async function loadConfig() {
    st.config = await api("/claim-status/config");
    $("cs-mock-banner").hidden = !st.config.mock;
    $("cs-demo").hidden = !st.config.mock;
    $("cs-demo-scan").hidden = !st.config.mock || !st.config.ocr_available;
    $("cs-mode").innerHTML = st.config.mock
      ? badge("Mock mode – synthetic responses, Stedi is never called", "warn")
      : st.config.stedi_configured ? badge("Live – Stedi connected", "good") : badge("Stedi API key not set", "bad");
    $("cs-ocr-note").textContent = st.config.ocr_available
      ? "CMS-1500 PDFs and scans/photos (PDF, PNG, JPG; several files at once) are read automatically – you confirm every claim before it is sent."
      : "CMS-1500 PDFs with a text layer only – OCR for scans isn't installed (macOS: brew install tesseract poppler).";
  }

  async function uploadFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    const scans = files.some((f) => /\.(pdf|png|jpe?g|tiff?|bmp|webp)$/i.test(f.name));
    status(scans ? `Reading ${files.length} file${files.length === 1 ? "" : "s"} (scans take a few seconds per page)…` : "Reading " + files[0].name + "…");
    const fd = new FormData();
    files.forEach((f) => fd.append("files", f));
    try {
      const parsed = await api("/claim-status/parse", { method: "POST", body: fd });
      if (!$("cs-name").value) $("cs-name").value = files.length === 1 ? files[0].name.replace(/\.[^.]+$/, "") : `${files.length} files`;
      showReview(parsed);
      const flagged = parsed.rows.filter((r) => gate(r) && unreviewed(r).length).length;
      let msg = `${parsed.count} claim(s) read – ${parsed.valid_count} ready, ${parsed.error_count} need fixes.`;
      if (parsed.ocr_count) msg += ` ${parsed.ocr_count} read from scans/PDFs: ${flagged} with fields to check. Confirm each row before sending.`;
      if (parsed.unmapped_columns && parsed.unmapped_columns.length) msg += ` Ignored columns: ${parsed.unmapped_columns.join(", ")}.`;
      status(msg, parsed.error_count || flagged ? "" : "is-ok");
    } catch (e) {
      status(e.message, "is-error");
    }
  }

  async function loadDemoScan() {
    const res = await fetch("/claim-status/demo-scan.pdf");
    if (!res.ok) { status("The synthetic scanned forms are only available in mock mode.", "is-error"); return; }
    const blob = await res.blob();
    $("cs-name").value = "Synthetic scanned forms";
    await uploadFiles([new File([blob], "demo-scanned-cms1500.pdf", { type: "application/pdf" })]);
  }

  async function loadDemo() {
    const res = await fetch("/claim-status/demo.csv");
    if (!res.ok) { status("Demo batch is only available in mock mode.", "is-error"); return; }
    const blob = await res.blob();
    $("cs-name").value = "Synthetic demo batch";
    await uploadFiles([new File([blob], "claim-status-demo.csv", { type: "text/csv" })]);
  }

  // ------------------------------------------------------------ review grid
  function showReview(parsed) {
    st.review = parsed;
    $("cs-review").hidden = false;
    renderReview();
  }

  // Per-field flags come from the scan reader (r.ocr) and/or from look-ups that filled a blank (r.autofill: payer ID, provider name, NPI).
  const fieldInfo = (r, key) => (r.ocr && r.ocr.fields && r.ocr.fields[key]) || (r.autofill && r.autofill.fields && r.autofill.fields[key]) || null;
  const reviewedKeys = (r) => (r.ocr ? r.ocr.reviewed : r.autofill && r.autofill.reviewed) || [];
  // Filled-in values gate sending; option-only entries (the value is still blank, e.g. several payers match) just show their choices.
  const flaggedKeys = (r) => (r.ocr ? r.ocr.flagged || [] : r.autofill ? Object.keys(r.autofill.fields || {}).filter((k) => r.autofill.fields[k].value) : []);
  const optionKeys = (r) => (r.ocr || !r.autofill ? [] : Object.keys(r.autofill.fields || {}).filter((k) => !r.autofill.fields[k].value && !reviewedKeys(r).includes(k)));
  const unreviewed = (r) => flaggedKeys(r).filter((k) => !reviewedKeys(r).includes(k));
  const needsConfirm = (r) => (r.ocr ? !r.ocr.confirmed : !!(r.autofill && flaggedKeys(r).length && !r.autofill.confirmed));
  const gate = (r) => r.ocr || r.autofill;

  function cellMeta(r, key) {
    const f = fieldInfo(r, key);
    if (!f) return { cls: "", title: "" };
    const reviewed = reviewedKeys(r).includes(key);
    const flagged = r.ocr ? f.flagged : true;
    if (flagged && !reviewed) {
      return { cls: f.confidence < 40 ? "cs-low cs-low-bad" : "cs-low", title: `Check this field (${f.confidence}% confidence)${f.reason ? ": " + f.reason : ""}` };
    }
    if (flagged && reviewed) return { cls: "cs-reviewed", title: "You edited this field" };
    return { cls: "", title: `Read from the form (${f.confidence}% confidence)` };
  }

  function renderReview() {
    const p = st.review;
    const onlyErrors = $("cs-review-errors").checked;
    const rows = p.rows.filter((r) => !onlyErrors || r.errors.length || unreviewed(r).length || needsConfirm(r));
    const notes = (p.notes || []).map((n) => `<div class="callout">${esc(n)}</div>`).join("");
    const hasOcr = p.rows.some((r) => gate(r));
    const head = REVIEW_COLS.map(([, label]) => `<th>${esc(label)}</th>`).join("");
    const body = rows.map((r) => {
      const idx = p.rows.indexOf(r);
      const cells = REVIEW_COLS.map(([key, , w]) => {
        const m = cellMeta(r, key);
        return `<td><input class="${m.cls}" data-idx="${idx}" data-key="${key}" value="${esc(r.data[key])}" style="width:${w}px" autocomplete="off" spellcheck="false"${m.title ? ` title="${esc(m.title)}"` : ""}></td>`;
      }).join("");
      const flags = unreviewed(r);
      const flagMsgs = flags.concat(optionKeys(r)).map((k) => {
        const f = fieldInfo(r, k) || {};
        const label = (REVIEW_COLS.find((c) => c[0] === k) || [k, k])[1];
        const alts = (f.alternates || []).length
          ? `<div class="cs-alts">Other options: <select data-alt-idx="${idx}" data-alt-key="${esc(k)}"><option value="">Switch to…</option>${f.alternates.map((a) => `<option value="${esc(a.id)}">${esc(a.name)}${a.name.includes(a.id) ? "" : " (" + esc(a.id) + ")"}</option>`).join("")}</select></div>`
          : "";
        return `<div class="cs-ocrflag">${esc(label)}: ${esc(f.reason || "low confidence")} (${f.confidence == null ? "?" : f.confidence}%)${alts}</div>`;
      }).join("");
      const msgs = r.errors.map((m) => `<div class="cs-err">${esc(m)}</div>`).join("") + (r.warnings || []).map((m) => `<div class="cs-warn">${esc(m)}</div>`).join("") + flagMsgs;
      const ok = !r.errors.length && !flags.length && !needsConfirm(r);
      let ocrCell = hasOcr ? "<td></td>" : "";
      if (gate(r)) {
        const where = r.ocr ? r.ocr.file + (r.ocr.page > 1 || r.ocr.extractor === "OCR" ? " · p" + r.ocr.page : "") : "Looked up";
        const confirmed = r.ocr ? r.ocr.confirmed : r.autofill.confirmed;
        const btn = confirmed
          ? `<button type="button" class="btn btn-ghost btn-sm cs-confirm is-on" data-confirm="${idx}">✓ Confirmed</button>`
          : `<button type="button" class="btn btn-primary btn-sm cs-confirm" data-confirm="${idx}">${flags.length ? `Confirm (${flags.length} flagged)` : "Confirm"}</button>`;
        ocrCell = `<td class="cs-ocrcell"><div class="muted small">${esc(where)}</div>${btn}</td>`;
      }
      const cls = r.errors.length ? "cs-row-bad" : flags.length ? "cs-row-flag" : "";
      const state = msgs || (ok ? badge("Ready", "good") : badge("Confirm to send", "warn"));
      return `<tr class="${cls}"><td>${r.row}<br><button type="button" class="cs-x" data-remove="${idx}" title="Remove this row">✕</button></td>${ocrCell}<td class="cs-msgs">${state}</td>${cells}</tr>`;
    }).join("");
    $("cs-review-body").innerHTML = notes + `<div class="table-wrap cs-review-wrap"><table class="cs-review-table"><thead><tr><th>#</th>${hasOcr ? "<th>Scan</th>" : ""}<th>Check</th>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
    const pending = p.rows.filter(needsConfirm).length;
    const valid = p.rows.filter((r) => !r.errors.length).length;
    $("cs-submit").textContent = `Check status of ${valid} claim${valid === 1 ? "" : "s"}`;
    $("cs-submit").disabled = !valid || pending > 0;
    $("cs-submit").title = pending ? `${pending} scanned row(s) still need confirmation (or remove them)` : "";
    $("cs-confirm-all").hidden = !hasOcr;
    $("cs-confirm-all").disabled = !p.rows.some((r) => needsConfirm(r) && !r.errors.length && !unreviewed(r).length);
    $("cs-review-count").textContent = `${p.rows.length} rows · ${valid} ready` + (pending ? ` · ${pending} awaiting your confirmation` : "") + ` · ${p.rows.length - valid} need fixes`;
    $("cs-review-body").querySelectorAll("input[data-key]").forEach((inp) => inp.addEventListener("change", () => {
      const r = st.review.rows[Number(inp.dataset.idx)];
      r.data[inp.dataset.key] = inp.value;
      markEdited(r, inp.dataset.key);
      st.review.dirty = true;
      renderReview();
    }));
    $("cs-review-body").querySelectorAll("select[data-alt-idx]").forEach((sel) => sel.addEventListener("change", () => {
      if (!sel.value) return;
      const r = st.review.rows[Number(sel.dataset.altIdx)];
      r.data[sel.dataset.altKey] = sel.value;
      markEdited(r, sel.dataset.altKey);
      st.review.dirty = true;
      renderReview();
    }));
    $("cs-review-body").querySelectorAll("button[data-confirm]").forEach((btn) => btn.addEventListener("click", () => {
      const r = st.review.rows[Number(btn.dataset.confirm)];
      if (r.ocr) r.ocr.confirmed = !r.ocr.confirmed;
      else if (r.autofill) r.autofill.confirmed = !r.autofill.confirmed;
      renderReview();
    }));
    $("cs-review-body").querySelectorAll("button[data-remove]").forEach((btn) => btn.addEventListener("click", () => {
      st.review.rows.splice(Number(btn.dataset.remove), 1);
      st.review.rows.forEach((r, i) => { r.row = i + 1; });
      st.review.count = st.review.rows.length;
      renderReview();
    }));
  }

  function markEdited(r, key) {
    if (r.ocr) {
      r.ocr.reviewed = Array.from(new Set([...(r.ocr.reviewed || []), key]));
      r.ocr.confirmed = false; // an edit needs a fresh confirmation
    } else if (r.autofill) {
      r.autofill.reviewed = Array.from(new Set([...(r.autofill.reviewed || []), key]));
      r.autofill.confirmed = false;
    }
  }

  function confirmAllClean() {
    let n = 0;
    st.review.rows.forEach((r) => {
      if (needsConfirm(r) && !r.errors.length && !unreviewed(r).length) { if (r.ocr) r.ocr.confirmed = true; else r.autofill.confirmed = true; n += 1; }
    });
    renderReview();
    status(`${n} row(s) with no flagged fields confirmed. Rows with flagged fields still need your check.`, "is-ok");
  }

  async function revalidate() {
    const res = await api("/claim-status/validate", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rows: st.review.rows }) });
    st.review.rows = res.rows;
    st.review.dirty = false;
    renderReview();
    return res;
  }

  async function submitBatch() {
    try {
      $("cs-submit").disabled = true;
      await revalidate();
      const valid = st.review.rows.filter((r) => !r.errors.length).length;
      if (!valid) { status("No rows are ready to send.", "is-error"); return; }
      const b = await api("/claim-status/batch", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name: $("cs-name").value, rows: st.review.rows }) });
      status(`Batch started – checking ${valid} claim(s).`, "is-ok");
      st.review = null;
      $("cs-review").hidden = true;
      $("cs-review-body").innerHTML = "";
      openBatch(b.id);
    } catch (e) {
      status(e.message, "is-error");
    } finally {
      $("cs-submit").disabled = false;
    }
  }

  // ------------------------------------------------------------ results
  async function openBatch(id) {
    clearTimeout(st.poll);
    try {
      const b = await api("/claim-status/batch/" + encodeURIComponent(id));
      st.batch = b;
      renderBatch();
      const url = new URL(window.location.href);
      url.searchParams.set("tab", "claims");
      url.searchParams.set("batch", id);
      history.replaceState(null, "", url);
      if (b.status === "running" || b.status === "queued") st.poll = setTimeout(() => openBatch(id), 1500);
      else loadHistory();
    } catch (e) {
      status(e.message, "is-error");
    }
  }


  const TIER_KIND = { 1: "bad", 2: "warn", 3: "info", 4: "muted", 5: "good" };
  const prioBadge = (p) => (p ? badge("#" + p.rank + " · " + p.label, TIER_KIND[p.tier]) : "");
  const dueCell = (p) => {
    if (!p || !p.due_by) return "—";
    const left = p.days_left;
    const txt = left < 0 ? "OVERDUE " + -left + " d" : left === 0 ? "today" : left + " d left";
    return `<span class="nowrap">${esc(p.due_by)}</span><div class="small ${left < 0 ? "cs-bad" : "muted"}">${esc(txt)}</div>`;
  };
  const statusKind = { done: "good", failed: "bad", none: "warn", skipped: "muted" };

  function actionListCard(rows) {
    const keep = new Set(rows.map((r) => r.row));
    const items = (st.batch.action_list || []).filter((a) => keep.has(a.row));
    const total = items.reduce((n, a) => n + (a.at_risk || 0), 0);
    const overdue = items.filter((a) => a.overdue).length;
    const lines = items.map((a) => `<tr class="cs-act-row" data-goto="${a.row}">
      <td class="nowrap">${badge("#" + a.rank + " · " + a.label, TIER_KIND[a.tier])}</td>
      <td>Row ${a.row} · ${esc(a.patient || "")}<div class="muted small">${esc(a.patient_account_number || "")} ${esc(a.payer || "")}</div></td>
      <td><strong>${esc(a.action || "")}</strong><div class="muted small">${esc(a.why || "")}</div>${(a.auto_done || []).map((t) => badge("Done: " + t, "good")).join(" ")}</td>
      <td class="small">${esc([a.who, a.where].filter(Boolean).join(" — "))}</td>
      <td>${dueCell(a)}</td>
      <td class="num">${money(a.at_risk)}</td>
    </tr>`).join("");
    const none = "<p class=\"muted\">Nothing needs action with the current filters.</p>";
    return `<div class="card cs-actionlist">
      <div class="card-head"><div><h2>Action list <span class="muted small">most urgent first</span></h2>
        <p class="muted">${items.length} claim(s) need action · ${money(total)} at risk${overdue ? " · " + overdue + " past deadline" : ""}. Click a line for the numbered steps.</p></div></div>
      ${items.length ? `<div class="table-wrap"><table class="cs-table cs-actions-table"><thead><tr><th>Priority</th><th>Claim</th><th>What to do</th><th>Who / where</th><th>Due by</th><th class="num">$ at risk</th></tr></thead><tbody>${lines}</tbody></table></div>` : none}
    </div>`;
  }

  function planBlocks(r) {
    const autoLabel = { done: "Done for you", failed: "Failed", none: "Not found", skipped: "Skipped" };
    const auto = (r.auto_actions || []).map((a) => `<li>${badge(autoLabel[a.status] || a.status, statusKind[a.status])} <strong>${esc(a.title)}</strong><div class="small">${esc(a.summary)}</div></li>`).join("");
    const steps = (r.steps || []).map((t) => `<li>${esc(t)}</li>`).join("");
    const corrRows = (r.corrections || []).map((c) => `<tr><td>${esc(c.box)}<div class="muted small">837P ${esc(c.loop)}</div></td><td>${esc(c.field)}</td><td>${esc(c.claim || "—")}</td><td><strong>${esc(c.payer)}</strong></td></tr>`).join("");
    const corr = corrRows ? `<h4>Corrections to key in (from ${esc(r.corrections[0].source)})</h4><table class="cs-lines"><thead><tr><th>Where</th><th>Field</th><th>On the claim</th><th>Payer has</th></tr></thead><tbody>${corrRows}</tbody></table>` : "";
    let era = "";
    if (r.era) {
      const eraLines = (r.era.lines || []).map((l) => `<tr><td>${esc(l.procedure || "")}</td><td class="num">${money(l.charged)}</td><td class="num">${money(l.paid)}</td><td>${esc((l.codes || []).join(", "))}</td><td>${esc((l.remarks || []).join(", "))}</td></tr>`).join("");
      era = `<h4>Remittance (835 ERA)</h4><ul>${(r.era.explanation || []).map((t) => `<li>${esc(t)}</li>`).join("")}</ul>${eraLines ? `<table class="cs-lines"><thead><tr><th>CPT</th><th class="num">Billed</th><th class="num">Paid</th><th>Adjustments</th><th>RARC</th></tr></thead><tbody>${eraLines}</tbody></table>` : ""}`;
    }
    const p = r.priority || {};
    const na = r.next_action || {};
    return `<div class="cs-plan">
      <h4>${prioBadge(p)} ${esc(na.headline || "")} ${rerunButton(r)}</h4>
      <p class="small muted">${esc([na.who, na.where].filter(Boolean).join(" — "))}${p.due_by ? " · due " + esc(p.due_by) + " (" + esc(p.due_basis || "") + ")" : ""}${p.at_risk ? " · " + money(p.at_risk) + " at risk (" + esc(p.at_risk_note || "") + ")" : ""}</p>
      ${auto ? `<h4>What the app already did</h4><ul class="cs-auto">${auto}</ul>` : ""}
      <h4>Do this</h4><ol class="cs-steps">${steps || "<li>Nothing to do.</li>"}</ol>
      ${corr}${era}
    </div>`;
  }

  function filtered() {
    const f = st.filters;
    const q = f.q.trim().toLowerCase();
    return (st.batch.results || []).filter((r) =>
      (!f.problems || r.problem) && (!f.payer || (r.payer_name || r.payer_id) === f.payer) && (!f.bucket || r.bucket === f.bucket) &&
      (!f.category || r.category === f.category) &&
      (!q || [r.patient_account_number, r.payer_claim_number, r.member_masked, r.patient_initials, r.check_number, r.root_cause].some((v) => String(v || "").toLowerCase().includes(q))));
  }

  function renderBatch() {
    const b = st.batch;
    const s = b.summary || { totals: { count: 0, problems: 0, billed: 0, paid: 0, open: 0 }, buckets: [], payers: [] };
    const t = s.totals;
    const running = b.status === "running" || b.status === "queued";
    const pct = b.progress && b.progress.total ? Math.round((100 * b.progress.done) / b.progress.total) : 100;
    const results = b.results || [];
    const opts = (vals, cur) => vals.map((v) => `<option value="${esc(v[0])}" ${v[0] === cur ? "selected" : ""}>${esc(v[1])}</option>`).join("");
    const payers = [...new Set(results.map((r) => r.payer_name || r.payer_id).filter(Boolean))].sort();
    const cats = [...new Set(results.map((r) => r.category).filter(Boolean))].sort();
    const bucketRows = s.buckets.map((x) => `<tr class="cs-bucket-row" data-bucket="${esc(x.bucket)}"><td>${badge(x.label, BUCKET_KIND[x.bucket])}</td><td class="num">${x.count}</td><td class="num">${x.problems}</td><td class="num">${money(x.billed)}</td><td class="num">${money(x.paid)}</td><td class="num">${money(x.open)}</td></tr>`).join("");
    const rows = filtered();
    const body = rows.map((r) => resultRow(r)).join("") || `<tr><td colspan="16" class="muted">No claims match these filters.</td></tr>`;
    $("cs-results").innerHTML = `
      <div class="card">
        <div class="card-head">
          <div>
            <h2>${esc(b.name || b.id)}</h2>
            <p class="muted">${esc(b.id)} · ${b.mode === "mock" ? badge("MOCK – synthetic", "warn") : badge("Live", "navy")} · ${esc(b.status)}${b.runs > 1 ? " · run " + b.runs : ""} · created ${esc(new Date(b.created_at).toLocaleString())}</p>
          </div>
          <div class="cs-actions">
            <a class="btn btn-ghost btn-sm" href="/claim-status/batch/${encodeURIComponent(b.id)}/export?format=xlsx">Export XLSX</a>
            <a class="btn btn-ghost btn-sm" href="/claim-status/batch/${encodeURIComponent(b.id)}/export?format=csv">Export CSV</a>
            <button type="button" class="btn btn-ghost btn-sm" id="cs-rerun" ${running ? "disabled" : ""}>Re-run unresolved</button>
            <button type="button" class="btn btn-ghost btn-sm cs-danger" id="cs-purge" ${running ? "disabled" : ""}>Purge batch</button>
          </div>
        </div>
        ${running ? `<div class="cs-progress"><div style="width:${pct}%"></div></div><p class="muted">Checked ${b.progress.done} of ${b.progress.total}…</p>` : ""}
        <div class="cs-overview"><div class="cs-kpis">
          <div class="kpi"><span class="label">Claims</span><span class="value">${t.count}</span></div>
          <div class="kpi"><span class="label">With problems</span><span class="value cs-bad">${t.problems}</span></div>
          <div class="kpi"><span class="label">Billed</span><span class="value">${money(t.billed)}</span></div>
          <div class="kpi"><span class="label">Paid</span><span class="value cs-good">${money(t.paid)}</span></div>
          <div class="kpi"><span class="label">Open / at risk</span><span class="value cs-warn">${money(t.open)}</span><span class="hint">billed − paid on unresolved claims</span></div>
        </div>
        <div class="table-wrap"><table class="cs-buckets"><thead><tr><th>Bucket</th><th class="num">Claims</th><th class="num">Problems</th><th class="num">Billed</th><th class="num">Paid</th><th class="num">Open</th></tr></thead><tbody>${bucketRows}</tbody></table></div></div>
      </div>
      ${actionListCard(rows)}
      <div class="card">
        <div class="filter-bar cs-filters">
          <label class="cs-check"><input type="checkbox" id="cs-f-problems" ${st.filters.problems ? "checked" : ""}> Problems only</label>
          <select id="cs-f-payer"><option value="">All payers</option>${opts(payers.map((p) => [p, p]), st.filters.payer)}</select>
          <select id="cs-f-bucket"><option value="">All buckets</option>${opts(s.buckets.map((x) => [x.bucket, x.label]), st.filters.bucket)}</select>
          <select id="cs-f-cat"><option value="">All categories</option>${opts(cats.map((c) => [c, c]), st.filters.category)}</select>
          <input id="cs-f-q" placeholder="Search account #, payer claim #, check #, root cause" value="${esc(st.filters.q)}">
          <span class="muted">${rows.length} of ${results.length}</span>
        </div>
        <div class="table-wrap"><table class="cs-table">
          <thead><tr><th>Priority</th><th></th><th>Payer</th><th>Patient</th><th>DOS</th><th>Acct #</th><th>Status</th><th>Effective</th><th class="num">Billed</th><th class="num">Paid</th><th>Paid date</th><th>Check/EFT #</th><th>Payer claim #</th><th>Root cause</th><th>Recommended action</th><th>Matched on</th></tr></thead>
          <tbody>${body}</tbody>
        </table></div>
      </div>`;
    bindResults();
  }

  function rowBusy(r) {
    return st.rerunning.has(r.row) || ((st.batch && st.batch.rerunning_rows) || []).includes(r.row);
  }

  function rerunButton(r) {
    const busy = rowBusy(r);
    const batchBusy = st.batch && (st.batch.status === "running" || st.batch.status === "queued");
    return `<button type="button" class="btn btn-ghost btn-sm cs-rerun-row" data-rerun-row="${r.row}" ${busy || batchBusy ? "disabled" : ""} aria-busy="${busy}">${
      busy ? '<span class="cs-spinner" aria-hidden="true"></span> Re-running…' : "Re-run this row"}</button>`;
  }

  async function rerunRow(row) {
    if (st.rerunning.has(row)) return;
    st.rerunning.add(row);
    renderBatch();
    const bid = st.batch.id;
    try {
      await api(`/claim-status/batch/${encodeURIComponent(bid)}/rows/${encodeURIComponent(row)}/rerun`, { method: "POST" });
      status(`Re-checking row ${row}…`, "is-ok");
      await pollRowRerun(bid, row);
    } catch (e) {
      st.rerunning.delete(row);
      status(e.message, "is-error");
      renderBatch();
    }
  }

  async function pollRowRerun(bid, row) {
    for (let i = 0; i < 120; i++) {
      await new Promise((res) => setTimeout(res, 1500));
      let b;
      try { b = await api("/claim-status/batch/" + encodeURIComponent(bid)); } catch (e) { continue; }
      if (!st.batch || st.batch.id !== bid) { st.rerunning.delete(row); return; }
      st.batch = b;
      if (!(b.rerunning_rows || []).includes(row)) {
        st.rerunning.delete(row);
        const r = (b.results || []).find((x) => x.row === row) || {};
        status(`Row ${row} re-checked: ${r.bucket_label || r.bucket || "updated"}.`, "is-ok");
        renderBatch();
        return;
      }
      renderBatch();
    }
    st.rerunning.delete(row);
    status(`Row ${row} is taking longer than expected. Refresh the batch to see the latest result.`, "is-ok");
    renderBatch();
  }

  function resultRow(r) {
    const catShort = (r.category_description || "").split(/-(?=[A-Z])| - /)[0];
    const plain = [catShort, r.status_description].filter(Boolean).join(" — ");
    const code = [r.category, r.status_code].filter(Boolean).join(" / ");
    const open = st.open.has(r.row);
    const flags = (r.flags || []).map((f) => `<span class="cs-flag" title="${esc(f.detail)}">${esc(f.label || f.code.replace(/_/g, " ").toLowerCase())}</span>`).join("");
    const main = `<tr class="cs-row ${r.problem ? "is-problem" : ""}" data-row="${r.row}" id="cs-r-${r.row}">
      <td>${prioBadge(r.priority)}<div class="muted small">row ${r.row}</div>${r.priority && r.priority.due_by ? "<div class=\"small\">due " + esc(r.priority.due_by) + "</div>" : ""}</td>
      <td>${r.problem ? badge("Problem", "bad") : badge("OK", "good")}<div>${badge(r.bucket_label || r.bucket, BUCKET_KIND[r.bucket])}</div></td>
      <td>${esc(r.payer_name || r.payer_id || "—")}<div class="muted small">${esc(r.payer_id || "")}</div></td>
      <td>${esc(r.patient_initials)} <span class="muted small">${esc(r.member_masked)}</span><div class="muted small">${esc(r.relationship || "")}</div></td>
      <td class="nowrap">${esc(r.dos_from || "")}${r.dos_to && r.dos_to !== r.dos_from ? "<br>" + esc(r.dos_to) : ""}</td>
      <td>${esc(r.patient_account_number || "—")}</td>
      <td class="cs-status-cell">${code ? `<strong>${esc(code)}</strong>${r.entity ? ` <span class="muted small">(${esc(r.entity)})</span>` : ""}<div class="small">${esc(plain)}</div>` : `<span class="small">${esc(r.status_description || "")}</span>`}</td>
      <td class="nowrap">${esc(r.effective_date || "—")}</td>
      <td class="num">${money(r.billed != null ? r.billed : r.billed_input)}</td>
      <td class="num">${money(r.paid)}</td>
      <td class="nowrap">${esc(r.paid_date || "—")}</td>
      <td>${esc(r.check_number || "—")}</td>
      <td>${esc(r.payer_claim_number || "—")}</td>
      <td class="cs-cause">${esc(r.root_cause || "")}<div>${flags}</div></td>
      <td class="cs-cause">${esc(r.recommended_action || "")}<div class="cs-row-actions">${rerunButton(r)}</div></td>
      <td class="small">${esc(r.matched_attempt || (r.attempts && r.attempts.length ? "no match" : "—"))}</td>
    </tr>`;
    return main + (open ? detailRow(r) : "");
  }

  function detailRow(r) {
    const actions = (r.actions || []).map((a) => `<li>${esc(a)}</li>`).join("");
    const flags = (r.flags || []).map((f) => `<li><strong>${esc(f.label || f.code)}</strong>${f.label ? "" : ": " + esc(f.detail)}</li>`).join("");
    const attempts = (r.attempts || []).map((a) => `<li>${esc(a.label)} → ${esc(a.outcome === "transient" ? "payer timed out" : a.outcome)}${a.categories && a.categories.length ? " (" + esc(a.categories.join(",")) + (a.status_codes && a.status_codes.length ? " / " + esc(a.status_codes.join(",")) : "") + ")" : ""}${a.http_status ? " HTTP " + esc(a.http_status) : ""}</li>`).join("");
    const lines = (r.service_lines || []).map((l) => {
      const s = (l.statuses || [])[0] || {};
      return `<tr><td>${esc(l.procedure || "")}${l.modifiers && l.modifiers.length ? "-" + esc(l.modifiers.join(",")) : ""}</td><td class="num">${money(l.billed)}</td><td class="num">${money(l.paid)}</td><td>${esc([s.category, s.status_code].filter(Boolean).join(" / "))}</td><td>${esc([s.category_description, s.status_description].filter(Boolean).join(" — "))}</td></tr>`;
    }).join("");
    const others = (r.other_claims || []).map((c) => `<li>${esc(c.payer_claim_number || "?")}: ${esc([c.category, c.status_code].filter(Boolean).join("/"))} ${esc(c.status_description || "")} – billed ${money(c.billed)}, paid ${money(c.paid)}</li>`).join("");
    const errs = (r.payer_errors || []).map((e) => `<li>${esc(e.code)} ${esc(e.value || e.description || "")} ${e.followup_action ? "– " + esc(e.followup_action) : ""}</li>`).join("");
    return `<tr class="cs-detail"><td></td><td colspan="15">${planBlocks(r)}<div class="cs-detail-grid">
      <div><h4>Rule-based notes</h4><ol>${actions || "<li>None</li>"}</ol></div>
      <div><h4>Flags</h4><ul>${flags || "<li>None</li>"}</ul><h4>Search attempts</h4><ul>${attempts || "<li>Not sent</li>"}</ul>${errs ? "<h4>Payer errors</h4><ul>" + errs + "</ul>" : ""}</div>
      <div>${lines ? `<h4>Service lines</h4><table class="cs-lines"><thead><tr><th>CPT</th><th class="num">Billed</th><th class="num">Paid</th><th>Status</th><th></th></tr></thead><tbody>${lines}</tbody></table>` : ""}${others ? "<h4>Other matching claims</h4><ul>" + others + "</ul>" : ""}
      ${r.check_issue_date ? `<p class="small">Check/EFT date: ${esc(r.check_issue_date)}</p>` : ""}${r.stedi_check_id ? `<p class="small muted">Stedi check ID: ${esc(r.stedi_check_id)}</p>` : ""}</div>
    </div></td></tr>`;
  }

  function bindResults() {
    const f = st.filters;
    $("cs-f-problems").addEventListener("change", (e) => { f.problems = e.target.checked; renderBatch(); });
    $("cs-f-payer").addEventListener("change", (e) => { f.payer = e.target.value; renderBatch(); });
    $("cs-f-bucket").addEventListener("change", (e) => { f.bucket = e.target.value; renderBatch(); });
    $("cs-f-cat").addEventListener("change", (e) => { f.category = e.target.value; renderBatch(); });
    $("cs-f-q").addEventListener("change", (e) => { f.q = e.target.value; renderBatch(); });
    document.querySelectorAll(".cs-bucket-row").forEach((tr) => tr.addEventListener("click", () => { f.bucket = f.bucket === tr.dataset.bucket ? "" : tr.dataset.bucket; renderBatch(); }));
    document.querySelectorAll(".cs-act-row").forEach((tr) => tr.addEventListener("click", () => {
      const n = Number(tr.dataset.goto);
      st.open.add(n);
      renderBatch();
      const el = document.getElementById("cs-r-" + n);
      if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    }));
    document.querySelectorAll(".cs-rerun-row").forEach((btn) => btn.addEventListener("click", (e) => {
      e.stopPropagation();
      rerunRow(Number(btn.dataset.rerunRow));
    }));
    document.querySelectorAll(".cs-row").forEach((tr) => tr.addEventListener("click", () => {
      const n = Number(tr.dataset.row);
      if (st.open.has(n)) st.open.delete(n); else st.open.add(n);
      renderBatch();
    }));
    $("cs-rerun").addEventListener("click", async () => {
      try {
        const res = await api(`/claim-status/batch/${encodeURIComponent(st.batch.id)}/rerun`, { method: "POST" });
        status(res.rerun_count ? `Re-running ${res.rerun_count} unresolved claim(s).` : res.message, "is-ok");
        openBatch(st.batch.id);
      } catch (e) { status(e.message, "is-error"); }
    });
    $("cs-purge").addEventListener("click", async () => {
      if (!confirm("Delete this batch and all its saved claim data from this computer? This can't be undone.")) return;
      try {
        await api(`/claim-status/batch/${encodeURIComponent(st.batch.id)}`, { method: "DELETE" });
        status("Batch purged.", "is-ok");
        st.batch = null;
        $("cs-results").innerHTML = "";
        const url = new URL(window.location.href);
        url.searchParams.delete("batch");
        history.replaceState(null, "", url);
        loadHistory();
      } catch (e) { status(e.message, "is-error"); }
    });
  }

  // ------------------------------------------------------------ history
  async function loadHistory() {
    try {
      const { batches } = await api("/claim-status/batches");
      $("cs-history").innerHTML = batches.length ? `<div class="table-wrap"><table><thead><tr><th>Batch</th><th>Created</th><th>Mode</th><th>Status</th><th class="num">Claims</th><th class="num">Problems</th><th class="num">Open</th><th></th></tr></thead><tbody>${
        batches.map((b) => `<tr><td>${esc(b.name)}<div class="muted small">${esc(b.id)}</div></td><td>${esc(new Date(b.created_at).toLocaleString())}</td><td>${b.mode === "mock" ? badge("mock", "warn") : badge("live", "navy")}</td><td>${esc(b.status)}</td><td class="num">${b.totals ? b.totals.count : "—"}</td><td class="num">${b.totals ? b.totals.problems : "—"}</td><td class="num">${b.totals ? money(b.totals.open) : "—"}</td><td><button type="button" class="btn btn-ghost btn-sm" data-open="${esc(b.id)}">Open</button></td></tr>`).join("")
      }</tbody></table></div>` : `<p class="muted">No saved batches yet.</p>`;
      document.querySelectorAll("[data-open]").forEach((btn) => btn.addEventListener("click", () => openBatch(btn.dataset.open)));
    } catch (e) {
      $("cs-history").innerHTML = `<p class="muted">${esc(e.message)}</p>`;
    }
  }

  async function init() {
    if (!$("panel-claims")) return;
    $("cs-file").addEventListener("change", (e) => { uploadFiles(e.target.files); e.target.value = ""; });
    $("cs-confirm-all").addEventListener("click", confirmAllClean);
    $("cs-demo").addEventListener("click", loadDemo);
    $("cs-demo-scan").addEventListener("click", loadDemoScan);
    $("cs-revalidate").addEventListener("click", () => revalidate().then((r) => status(`${r.valid_count} of ${r.count} rows ready.`, "is-ok")).catch((e) => status(e.message, "is-error")));
    $("cs-submit").addEventListener("click", submitBatch);
    $("cs-review-errors").addEventListener("change", renderReview);
    $("cs-cancel").addEventListener("click", () => { st.review = null; $("cs-review").hidden = true; status(""); });
    const drop = $("cs-drop");
    ["dragover", "dragenter"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("is-over"); }));
    ["dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("is-over"); }));
    drop.addEventListener("drop", (e) => uploadFiles(e.dataTransfer.files));
    try { await loadConfig(); } catch (e) { status(e.message, "is-error"); }
    loadHistory();
    const qs = new URLSearchParams(window.location.search);
    if (qs.get("tab") === "claims" && qs.get("batch")) {
      if (qs.get("problems") === "1") st.filters.problems = true;
      (qs.get("open") || "").split(",").filter(Boolean).forEach((n) => st.open.add(Number(n)));
      openBatch(qs.get("batch"));
    }
  }
  document.addEventListener("DOMContentLoaded", init);
})();
