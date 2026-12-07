"use strict";

const byId = id => document.getElementById(id);
const state = {runs: [], workloads: [], latest: null, selected: null, refreshTimer: null};
let refreshing = false;
let selectionVersion = 0;
let lastNotice = "";
const displayStatus = {
  done: "Completed", done_with_findings: "Findings", running: "Running", failed: "Failed",
  planned: "Planned", ingested: "Ingested", queued: "Queued", interrupted: "Interrupted"
};
const countFormat = new Intl.NumberFormat();
const dateFormat = new Intl.DateTimeFormat(undefined, {month: "short", day: "numeric", year: "numeric"});

function node(tag, cls, value) {
  const item = document.createElement(tag);
  if (cls) item.className = cls;
  if (value !== undefined) item.textContent = value;
  return item;
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-RP-Request": "1"},
    body: JSON.stringify(body)
  };
  const response = await fetch(path, {cache: "no-store", ...options});
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function titleOf(run) {
  return run.question?.trim() || `Research run ${run.id.slice(0, 8)}`;
}

function modeLabel(run) {
  if (run.mode === "dry-run") return "Dry run";
  return {local: "Local LLM", astra: "GPT-Astra"}[run.provider] || "Live";
}

function dateOf(value) {
  if (!value) return "—";
  const iso = value.includes("T") ? value : value.replace(" ", "T") + "Z";
  const date = new Date(iso);
  return Number.isNaN(date.valueOf()) ? value : dateFormat.format(date);
}

function badge(run) {
  const style = {done: "", running: " active", done_with_findings: " warn", failed: " warn"};
  return node("span", "status-chip" + (style[run.status] ?? " neutral"),
    displayStatus[run.status] || run.status);
}

function renderHistory() {
  const body = byId("history-body");
  const query = byId("run-search").value.trim().toLowerCase();
  const filter = byId("run-filter").value;
  const rows = state.runs.filter(r => (filter === "all" || r.mode === filter) &&
    (titleOf(r) + " " + r.id).toLowerCase().includes(query));
  body.replaceChildren();
  for (const run of rows) {
    const tr = node("tr");
    const title = node("td");
    const button = node("button", "run-link", titleOf(run));
    button.type = "button";
    button.title = titleOf(run);
    button.addEventListener("click", () => openDetail(run.id));
    title.append(button, node("span", "subtext", `${run.id.slice(0, 8)} · ${run.documents} source${run.documents === 1 ? "" : "s"}`));
    const mode = node("td");
    mode.append(node("span", "mode-chip", modeLabel(run)));
    const status = node("td");
    status.append(badge(run));
    tr.append(title, mode, status, node("td", "run-date", dateOf(run.started_at)));
    body.append(tr);
  }
  if (!rows.length) {
    const tr = node("tr");
    const td = node("td", "empty-state", state.runs.length ? "No runs match these filters." : "Start a run to build your research history.");
    td.colSpan = 4;
    tr.append(td);
    body.append(tr);
  }
}

function citation(row) {
  const article = node("article", "evidence-card");
  const source = row.source_id.split("/").pop();
  article.append(node("blockquote", "", row.text), node("small", "", `${source} · p. ${row.page}`));
  return article;
}

function distinctEvidence(detail) {
  const seen = new Set();
  return (detail?.evidence || []).filter(row => {
    const key = JSON.stringify([row.source_id, row.page, row.text]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function renderLatest() {
  const detail = state.latest;
  const evidence = distinctEvidence(detail);
  const list = byId("evidence-list");
  list.replaceChildren(...evidence.slice(0, 3).map(citation));
  if (detail?.corpus_notice) list.prepend(node("p", "corpus-notice", detail.corpus_notice));
  if (!evidence.length) list.append(node("p", "empty-state", "Verified quotations will appear here after a completed review."));
  byId("open-latest").disabled = !detail;
  byId("trace-caption").textContent = detail ? `Latest completed run · ${detail.id.slice(0, 8)}` : "No completed runs";
  drawProfile();
}

function drawProfile() {
  const canvas = byId("trace-chart");
  const width = canvas.clientWidth, height = canvas.clientHeight;
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.scale(ratio, ratio);
  const series = (state.latest?.variance || []).map(row => {
    const values = (row.attempts || []).filter(a => a.valid && Number.isFinite(a.recomputed)).map(a => a.recomputed);
    return {topic: row.topic || row.brief_id, values};
  }).filter(s => s.values.length);
  const legend = byId("trace-legend");
  legend.replaceChildren();
  if (!series.length) {
    ctx.fillStyle = "#b9cbd8";
    ctx.font = "14px system-ui";
    ctx.fillText("Awaiting verified attempts", 18, height / 2);
    canvas.setAttribute("aria-label", "No verified replication data yet.");
    return;
  }
  const names = series.map(s => s.topic);
  const max = Math.max(1, ...series.map(s => Math.max(...s.values)));
  const step = Math.max(1, Math.ceil(max / 4));
  const top = Math.ceil(max / step) * step;
  const left = 29, right = 24, upper = 20, bottom = height - 31;
  const plotWidth = width - left - right;
  const x = i => left + (i + 0.5) * plotWidth / series.length;
  const y = v => bottom - (bottom - upper) * v / top;
  ctx.font = "12px ui-monospace, monospace";
  ctx.lineWidth = 1;
  for (let v = 0; v <= top; v += step) {
    const line = y(v);
    ctx.strokeStyle = "rgba(160,192,208,0.18)";
    ctx.setLineDash([3, 5]);
    ctx.beginPath(); ctx.moveTo(left, line); ctx.lineTo(width - right, line); ctx.stroke();
    ctx.fillStyle = "#a4bacb"; ctx.textAlign = "right"; ctx.fillText(String(v), left - 9, line + 4);
  }
  ctx.setLineDash([]);
  const mean = series.map(s => s.values.reduce((a, b) => a + b, 0) / s.values.length);
  const bandWidth = Math.min(56, plotWidth / series.length / 2);
  const colors = ["#70decd", "#f0b184", "#a8a7f0", "#77bceb"];
  for (let i = 0; i < series.length; i++) {
    const p = x(i), line = y(mean[i]), color = colors[i % colors.length];
    const gradient = ctx.createLinearGradient(0, line, 0, bottom + 1);
    gradient.addColorStop(0, color + "9c"); gradient.addColorStop(1, color + "18");
    ctx.fillStyle = gradient;
    ctx.fillRect(p - bandWidth / 2, line, bandWidth, bottom - line);
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(p - bandWidth / 2, line); ctx.lineTo(p + bandWidth / 2, line); ctx.stroke();
    const vals = series[i].values;
    for (let j = 0; j < vals.length; j++) {
      const dx = (j + 0.5) * bandWidth / vals.length - bandWidth / 2;
      ctx.beginPath(); ctx.arc(p + dx, y(vals[j]), Math.min(3.2, bandWidth / vals.length / 2), 0, 2 * Math.PI);
      ctx.fillStyle = color; ctx.fill();
    }
    ctx.textAlign = "center"; ctx.fillStyle = "#ccdae4";
    const label = names[i].charAt(0).toUpperCase() + names[i].slice(1);
    ctx.fillText(label, p, height - 7, plotWidth / series.length - 4);
  }
  canvas.setAttribute("aria-label", series.map(s => `${s.topic}: ${s.values.join(", ")} verified citations per attempt`).join(". "));
  legend.append(node("span", "legend-item", "Bars · mean citations"), node("span", "legend-item", "Dots · individual attempts"));
}

function renderWorkloads(workloads) {
  const select = byId("workload");
  const previous = select.value;
  select.replaceChildren(...workloads.map(w => {
    const option = node("option", "", w.name); option.value = w.name; return option;
  }));
  const initial = workloads.find(w => w.name === previous) ||
    workloads.find(w => w.name === "literature-review.yaml") || workloads[0];
  if (initial) select.value = initial.name;
  byId("new-run").disabled = !initial;
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const data = await api("/api/workspace");
    const changed = JSON.stringify(data.runs) !== JSON.stringify(state.runs);
    state.runs = data.runs;
    if (JSON.stringify(state.workloads) !== JSON.stringify(data.workloads) || !byId("workload").options.length) {
      state.workloads = data.workloads;
      renderWorkloads(data.workloads);
    }
    byId("metric-runs").textContent = countFormat.format(data.runs.length);
    byId("metric-attempts").textContent = countFormat.format(data.runs.reduce((n, r) => n + r.attempts, 0));
    byId("metric-citations").textContent = countFormat.format(data.runs.reduce((n, r) => n + r.verified, 0));
    if (changed || !data.runs.length) renderHistory();
    const latest = data.runs.find(r => r.has_report && ["done", "done_with_findings"].includes(r.status));
    if (latest) state.latest = await api(`/api/runs/${latest.id}`);
    else state.latest = null;
    renderLatest();
    if (state.selected && byId("detail-dialog").open) {
      const id = state.selected;
      const selected = state.latest?.id === id ? state.latest : await api(`/api/runs/${id}`);
      if (state.selected === id) renderDetail(selected);
    }
    byId("connection-status").textContent = "Local workspace";
    byId("status-message").textContent = data.warnings?.length ? data.warnings.join(" · ") : lastNotice;
    byId("connection-status").parentElement.classList.remove("offline");
  } catch (error) {
    byId("connection-status").textContent = "Disconnected";
    byId("connection-status").parentElement.classList.add("offline");
    byId("status-message").textContent = error.message;
  } finally {
    refreshing = false;
    clearTimeout(state.refreshTimer);
    const busy = state.runs.some(r => ["running", "queued"].includes(r.status));
    state.refreshTimer = setTimeout(refresh, busy ? 1600 : 12000);
  }
}

function renderReferences(content, references) {
  content.append(node("h3", "detail-heading", "Reference coverage"));
  const count = references.entries;
  if (!references.bibliography_found) {
    content.append(node("p", "detail-note",
      "No reference list was found in the main document, so its cited works were not checked."));
    return;
  }
  content.append(node("p", "detail-note",
    `The main document cites ${count} works. ${references.matched} matched an uploaded file.`));
  if (references.missing.length) {
    content.append(node("p", "detail-note", `Cited but not uploaded (${references.missing.length}):`));
    const list = node("ul", "detail-note");
    list.append(...references.missing.map(row => node("li", "", `${row.key} ${row.text}`)));
    content.append(list);
  }
  if (references.unmatched_uploads.length) {
    content.append(node("p", "detail-note",
      `Uploaded but not matched to a cited work (${references.unmatched_uploads.length}): `
      + references.unmatched_uploads.map(source => source.split("/").pop()).join(", ")));
  }
}

function renderDetail(detail) {
  byId("detail-title").textContent = titleOf(detail);
  byId("detail-meta").textContent = `${detail.id.slice(0, 8)} · ${dateOf(detail.started_at)} · ${modeLabel(detail)} · ${displayStatus[detail.status] || detail.status}`;
  const content = byId("detail-content");
  const stats = node("div", "detail-stats");
  for (const [label, value] of [["Sources", detail.documents], ["Attempts", detail.attempts], ["Verified citations", detail.verified]]) {
    const stat = node("div", "detail-stat");
    stat.append(node("strong", "", value), node("small", "", label)); stats.append(stat);
  }
  content.replaceChildren(stats);
  if (detail.corpus_notice) content.append(node("p", "corpus-notice", detail.corpus_notice));
  if (detail.error) content.append(node("p", "detail-note", detail.error));
  if (detail.references) renderReferences(content, detail.references);
  if (detail.degraded_stages?.length) content.append(node("p", "detail-note", "Template fallback: " + detail.degraded_stages.join(", ")));
  const evidence = distinctEvidence(detail);
  content.append(node("h3", "detail-heading", "Verified evidence"));
  if (evidence.length) content.append(...evidence.map(citation));
  else content.append(node("p", "detail-note", detail.status === "running" ? "The run is processing. Progress updates automatically." : "No verified citations yet."));
  if (detail.limitations?.length) {
    content.append(node("h3", "detail-heading", "Limitations"));
    const list = node("ul", "detail-note");
    list.append(...detail.limitations.map(item => node("li", "", item))); content.append(list);
  }
  const download = byId("detail-download");
  download.hidden = !detail.has_report;
  if (detail.has_report) download.href = `/api/runs/${detail.id}/report`;
  else download.removeAttribute("href");
  byId("detail-resume").hidden = !(detail.can_resume ?? ["failed", "interrupted", "ingested", "planned"].includes(detail.status));
  byId("resume-credentials").hidden = byId("detail-resume").hidden || detail.mode !== "live" || detail.provider !== "astra";
  if (byId("resume-credentials").hidden) byId("resume-key").value = "";
}

async function openDetail(id) {
  const version = ++selectionVersion;
  const dialog = byId("detail-dialog");
  state.selected = id;
  byId("detail-title").textContent = "Run details";
  byId("detail-meta").textContent = "";
  byId("detail-content").textContent = "Loading run…";
  byId("detail-download").hidden = byId("detail-resume").hidden = true;
  byId("resume-credentials").hidden = true;
  byId("resume-key").value = "";
  if (!dialog.open) dialog.showModal();
  try {
    const detail = await api(`/api/runs/${id}`);
    if (version === selectionVersion) renderDetail(detail);
  } catch (error) {
    if (version === selectionVersion) byId("detail-content").textContent = error.message;
  }
}

function updateQuestionHint() {
  const workload = state.workloads.find(w => w.name === byId("workload").value);
  byId("question").placeholder = workload?.question || "Use the workload question";
  const limit = byId("astra-cap");
  limit.max = workload?.astra_cap || Number.MAX_SAFE_INTEGER;
  limit.value = Math.min(20000, Number(limit.max));
}

function updateProvider() {
  const live = byId("new-run-form").elements.mode.value === "live";
  const astra = live && byId("model-provider").value === "astra";
  byId("live-options").hidden = !live;
  byId("astra-options").hidden = !astra;
  for (const input of [byId("astra-key"), byId("astra-cap")]) {
    input.disabled = !astra;
    input.required = astra;
  }
  if (!astra) byId("astra-key").value = "";
}

function encodeFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error(`Could not read ${file.name}`));
    reader.onload = () => resolve({name: file.name, data: String(reader.result).split(",")[1]});
    reader.readAsDataURL(file);
  });
}

byId("new-run").addEventListener("click", () => {
  byId("new-run-error").textContent = "";
  updateQuestionHint();
  updateProvider();
  byId("new-run-dialog").showModal();
});
byId("workload").addEventListener("change", updateQuestionHint);
byId("model-provider").addEventListener("change", updateProvider);
for (const radio of byId("new-run-form").elements.mode) radio.addEventListener("change", updateProvider);
byId("new-run-dialog").addEventListener("close", () => { byId("astra-key").value = ""; });
byId("new-run-form").addEventListener("submit", async event => {
  event.preventDefault();
  const submit = byId("start-run");
  if (submit.disabled) return;
  submit.disabled = true;
  const previous = submit.textContent;
  submit.textContent = "Starting…";
  byId("new-run-error").textContent = "";
  try {
    const main = byId("main-file").files[0];
    const files = [...byId("corpus-files").files];
    const total = files.reduce((sum, f) => sum + f.size, 0) + (main?.size || 0);
    if (files.length + (main ? 1 : 0) > 40 || total > 100 * 1024 * 1024)
      throw new Error("Choose up to 40 files totalling 100 MB or less.");
    const payload = {workload: byId("workload").value, question: byId("question").value.trim(),
      mode: new FormData(event.target).get("mode")};
    if (payload.mode === "live") {
      payload.provider = byId("model-provider").value;
      if (payload.provider === "astra") {
        payload.api_key = byId("astra-key").value.trim();
        payload.monthly_token_budget = byId("astra-cap").valueAsNumber;
      }
    }
    if (main) payload.main_file = await encodeFile(main);
    if (files.length) payload.files = await Promise.all(files.map(encodeFile));
    const run = await api("/api/runs", payload);
    byId("new-run-dialog").close(); event.target.reset();
    lastNotice = `Run ${run.id.slice(0, 8)} started.`;
    byId("status-message").textContent = lastNotice;
    setTimeout(() => {
      if (byId("status-message").textContent === lastNotice) byId("status-message").textContent = "";
      lastNotice = "";
    }, 5500);
    await openDetail(run.id); await refresh();
  } catch (error) { byId("new-run-error").textContent = error.message; }
  finally { submit.disabled = false; submit.textContent = previous; }
});
byId("detail-resume").addEventListener("click", async event => {
  const btn = event.currentTarget; btn.disabled = true;
  try {
    const credentials = {};
    if (!byId("resume-credentials").hidden) {
      if (!byId("resume-key").reportValidity()) return;
      credentials.api_key = byId("resume-key").value.trim();
    }
    await api(`/api/runs/${state.selected}/resume`, credentials);
    byId("resume-key").value = "";
    await refresh();
  } catch (error) { byId("detail-content").prepend(node("p", "detail-note", error.message)); }
  finally { btn.disabled = false; }
});
byId("open-latest").addEventListener("click", () => { if (state.latest) openDetail(state.latest.id); });
byId("run-search").addEventListener("input", renderHistory);
byId("run-filter").addEventListener("change", renderHistory);
byId("detail-dialog").addEventListener("close", () => {
  byId("resume-key").value = "";
  state.selected = null; selectionVersion++;
});
for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => byId(button.dataset.close).close());
}
new ResizeObserver(drawProfile).observe(byId("trace-chart"));
refresh();
