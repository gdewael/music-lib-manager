"use strict";
/* mlm web UI — tabs, status, config editor, library manager. The map lives in map.js. */

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, opts = {}) {
  const init = { ...opts, headers: { ...(opts.headers || {}) } };
  if (opts.json !== undefined) {
    init.body = JSON.stringify(opts.json);
    init.headers["Content-Type"] = "application/json";
  }
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch { /* empty body */ }
  if (!r.ok) {
    const msg = data?.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))
      : data?.errors ? data.errors.join("\n") : `${r.status} ${r.statusText}`;
    const e = new Error(msg); e.data = data; e.status = r.status; throw e;
  }
  return data;
}

let toastTimer;
function toast(msg, isErr = false) {
  const t = $("#toast");
  t.textContent = msg; t.className = "toast" + (isErr ? " err" : ""); t.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.hidden = true), isErr ? 6000 : 3000);
}

const fmtDate = (iso) => iso ? new Date(iso).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "";
function ago(ts) {
  if (!ts) return "";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 90) return "just now";
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 129600) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
}

/* ------------------------------------------------------------------ tabs */
const tabLoaders = {};
function showTab(name) {
  if (!["map", "library", "config"].includes(name)) name = "map";
  document.querySelectorAll(".tabs button").forEach((b) => b.setAttribute("aria-selected", b.dataset.tab === name));
  document.querySelectorAll(".tab-panel").forEach((p) => (p.hidden = p.id !== `tab-${name}`));
  if (location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
  if (document.getElementById("track-dialog").open) document.getElementById("track-dialog").close();
  tabLoaders[name]?.();
}
document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
window.addEventListener("hashchange", () => showTab(location.hash.slice(1)));

/* ------------------------------------------------------------ status/info */
async function loadInfo() {
  try {
    const info = await api("/api/info");
    const url = info.navidrome_url || `${location.protocol}//${location.hostname}:${info.navidrome_port}`;
    $("#navidrome-link").href = url;
  } catch (e) { /* auth prompt etc. */ }
}

let lastStatus = null;
async function pollStatus() {
  try {
    const s = await api("/api/status");
    lastStatus = s;
    const pill = $("#worker-pill");
    const w = s.worker;
    let cls = "ok", label;
    if (w.state === "offline" || w.state === "unknown" || w.state === "stopped") { cls = "bad"; label = w.state === "unknown" ? "Worker: no heartbeat yet" : "Worker offline"; }
    else if (w.state !== "running") { cls = "warn"; label = `Worker ${w.state}…`; }
    else if (w.busy) {
      cls = "busy";
      const q = s.queue.queued + s.queue.downloading + s.queue.processing;
      label = s.jobs_pending ? `Working · ${s.jobs_pending} manual job(s)` : `Working · ${q} in queue`;
    } else label = "Worker idle";
    pill.className = "worker " + cls;
    $(".label", pill).textContent = label;
    pill.title = [
      `State: ${w.state}`, w.since ? `Up since ${new Date(w.since * 1000).toLocaleString()}` : "",
      s.current ? `Now: ${s.current.status} ${s.current.title || s.current.url}` : "",
      `Queue: ${s.queue.queued} queued, ${s.queue.error} failed`, `Library: ${s.tracks} tracks`,
    ].filter(Boolean).join("\n");
    window.mlmMap?.onStatus?.(s.map);
    if (!$("#tab-library").hidden && (s.jobs_pending || jobsVisibleActive)) loadJobs();
  } catch (e) {
    $("#worker-pill").className = "worker bad";
    $("#worker-pill .label").textContent = "UI server unreachable";
  }
}

/* ---------------------------------------------------------------- config */
const cfgText = $("#cfg-text"), cfgGutter = $("#cfg-gutter"), cfgStatus = $("#cfg-status");
let cfgLoaded = null;
function cfgGutterUpdate() {
  const n = cfgText.value.split("\n").length;
  let s = ""; for (let i = 1; i <= n; i++) s += i + "\n";
  cfgGutter.textContent = s;
  cfgGutter.scrollTop = cfgText.scrollTop;
}
cfgText.addEventListener("input", () => { cfgGutterUpdate(); setCfgStatus(cfgText.value !== cfgLoaded ? "Unsaved changes" : "", ""); });
cfgText.addEventListener("scroll", () => (cfgGutter.scrollTop = cfgText.scrollTop));
cfgText.addEventListener("keydown", (e) => {
  if (e.key === "Tab") { // YAML: tab key inserts two spaces
    e.preventDefault();
    const { selectionStart: a, selectionEnd: b } = cfgText;
    cfgText.setRangeText("  ", a, b, "end"); cfgGutterUpdate();
  } else if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); saveCfg(false); }
});
function setCfgStatus(msg, cls) { cfgStatus.textContent = msg; cfgStatus.className = "cfg-status " + (cls || ""); }
async function loadCfg(force = false) {
  if (!force && cfgLoaded !== null && cfgText.value !== cfgLoaded) return; // don't clobber edits
  try {
    const c = await api("/api/config");
    cfgLoaded = c.text; cfgText.value = c.text; $("#cfg-path").textContent = c.path;
    cfgGutterUpdate(); setCfgStatus("", "");
  } catch (e) { setCfgStatus("Could not load config: " + e.message, "err"); }
}
async function validateCfg() {
  const r = await api("/api/config/validate", { method: "POST", json: { text: cfgText.value } });
  if (r.ok) setCfgStatus("✓ Valid", "ok"); else setCfgStatus(r.errors.join("\n"), "err");
  return r.ok;
}
async function saveCfg(restart) {
  try {
    await api("/api/config", { method: "PUT", json: { text: cfgText.value, restart } });
    cfgLoaded = cfgText.value;
    setCfgStatus(restart ? "✓ Saved. Worker restart requested; it restarts once the current track is done." : "✓ Saved. Restart the worker to apply.", "ok");
    if (restart) setTimeout(pollStatus, 800);
  } catch (e) { setCfgStatus(e.message, "err"); }
}
$("#cfg-validate").onclick = validateCfg;
$("#cfg-save").onclick = () => saveCfg(false);
$("#cfg-save-restart").onclick = () => saveCfg(true);
$("#cfg-reload").onclick = () => { if (cfgText.value === cfgLoaded || confirm("Discard your unsaved changes?")) loadCfg(true); };
$("#worker-restart").onclick = async () => {
  if (!confirm("Restart the mlm worker? It finishes the current track first.")) return;
  await api("/api/worker/restart", { method: "POST" }); toast("Restart requested"); setTimeout(pollStatus, 800);
};
window.addEventListener("beforeunload", (e) => { if (cfgLoaded !== null && cfgText.value !== cfgLoaded) e.preventDefault(); });
tabLoaders.config = () => loadCfg();

/* --------------------------------------------------------------- library */
const lib = { q: "", page: 1, sort: "added", total: 0, per: 50 };
let libTimer, jobsVisibleActive = false;
const jobPill = (j) => j ? `<span class="pill ${j.status}" title="${esc(j.message || "")}">${{ pending: "replace queued", running: "replacing…", done: "replaced", error: "replace failed" }[j.status] || j.status}</span>` : "";

async function loadLibrary() {
  const p = new URLSearchParams({ q: lib.q, page: lib.page, sort: lib.sort, per_page: lib.per });
  const r = await api("/api/tracks?" + p);
  lib.total = r.total;
  const pages = Math.max(1, Math.ceil(r.total / lib.per));
  $("#lib-count").textContent = `${r.total.toLocaleString()} track${r.total === 1 ? "" : "s"}`;
  $("#lib-page").textContent = `Page ${lib.page} of ${pages}`;
  $("#lib-prev").disabled = lib.page <= 1; $("#lib-next").disabled = lib.page >= pages;
  $("#lib-rows").innerHTML = r.items.map((t) => `
    <tr class="clickable" data-id="${t.id}">
      <td>${esc(t.artist)}</td>
      <td class="title">${esc(t.title)} ${jobPill(t.job?.status === "done" ? null : t.job)}</td>
      <td class="genre hide-sm" title="${esc(t.genre)}">${esc((t.genre || "").split(";")[0])}</td>
      <td class="small hide-sm">${esc(t.source || "")}</td>
      <td class="small hide-sm">${fmtDate(t.added_at)}</td>
      <td><button class="btn small">Open</button></td>
    </tr>`).join("") || `<tr><td colspan="6" class="muted">No tracks match.</td></tr>`;
}
$("#lib-rows").addEventListener("click", (e) => { const tr = e.target.closest("tr[data-id]"); if (tr) openTrack(+tr.dataset.id); });
$("#lib-search").addEventListener("input", (e) => { clearTimeout(libTimer); libTimer = setTimeout(() => { lib.q = e.target.value; lib.page = 1; loadLibrary(); }, 250); });
$("#lib-sort").onchange = (e) => { lib.sort = e.target.value; lib.page = 1; loadLibrary(); };
$("#lib-prev").onclick = () => { lib.page--; loadLibrary(); };
$("#lib-next").onclick = () => { lib.page++; loadLibrary(); };

async function loadJobs() {
  const jobs = await api("/api/jobs");
  jobsVisibleActive = jobs.some((j) => j.status === "pending" || j.status === "running");
  $("#jobs-card").hidden = !jobs.length;
  $("#jobs-list").innerHTML = jobs.slice(0, 10).map((j) => `
    <li>
      <span class="pill ${j.status}">${j.status}</span>
      <span class="what"><strong>${j.kind === "replace" ? "Replace" : "Fetch"}</strong> ${esc(j.label || "")} <span class="muted">← <a href="${esc(j.url)}" target="_blank" rel="noopener">${esc(j.url)}</a></span></span>
      <span class="msg" title="${esc(j.message || "")}">${esc(j.message || "")}</span>
      ${j.status !== "running" ? `<button class="link" data-job="${j.id}">${j.status === "pending" ? "cancel" : "dismiss"}</button>` : ""}
    </li>`).join("");
  if (!jobsVisibleActive && window._jobsWereActive) loadLibrary(); // refresh pills once finished
  window._jobsWereActive = jobsVisibleActive;
}
$("#jobs-list").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-job]"); if (!b) return;
  try { await api(`/api/jobs/${b.dataset.job}`, { method: "DELETE" }); loadJobs(); loadLibrary(); } catch (err) { toast(err.message, true); }
});

async function loadFailed() {
  const rows = await api("/api/failed");
  $("#failed-count").textContent = rows.length;
  $("#failed-rows").innerHTML = rows.map((r) => `
    <tr data-id="${r.id}">
      <td><div class="title">${esc(r.title || "(untitled)")}</div><div class="muted small">${esc(r.uploader || "")} · ${esc(r.source)} · <a href="${esc(r.url)}" target="_blank" rel="noopener">source</a></div></td>
      <td class="err" title="${esc(r.error)}">${esc(r.error)}</td>
      <td><div class="row-actions">${r.job ? `<span class="pill ${r.job.status}">${r.job.status}</span>` :
        `<button class="btn small" data-act="retry">Retry</button><button class="btn small" data-act="ingest">Use URL…</button>`}</div></td>
    </tr>`).join("") || `<tr><td class="muted">Nothing failed 🎉</td></tr>`;
}
$("#failed-rows").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-act]"); if (!b) return;
  const id = b.closest("tr").dataset.id;
  try {
    if (b.dataset.act === "retry") { await api(`/api/failed/${id}/retry`, { method: "POST" }); toast("Re-queued; the worker picks it up on its next pass"); }
    else {
      const url = prompt("URL to fetch this track's audio from (YouTube, SoundCloud, Bandcamp…):"); if (!url) return;
      await api(`/api/failed/${id}/ingest`, { method: "POST", json: { url } }); toast("Queued for the worker"); loadJobs();
    }
    loadFailed();
  } catch (err) { toast(err.message, true); }
});

tabLoaders.library = () => { loadLibrary(); loadJobs(); loadFailed(); };

/* ----------------------------------------------------------- track dialog */
const dlg = $("#track-dialog");
async function openTrack(id) {
  let t;
  try { t = await api(`/api/tracks/${id}`); } catch (e) { toast(e.message, true); return; }
  const tags = t.tags || {};
  const artists = (tags.artists && tags.artists.length ? tags.artists : [t.artist]).join("; ");
  const busy = t.history.some((j) => j.status === "pending" || j.status === "running");
  const hist = t.history.length ? `<dt>History</dt><dd>${t.history.map((j) => `${jobPill(j)} <span class="muted">${fmtDate(j.created_at)}</span> ${esc(j.message || "")}`).join("<br>")}</dd>` : "";
  dlg.innerHTML = `
    <div class="dlg-head">
      <img src="/api/tracks/${t.id}/cover" alt="" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'nocover'}))">
      <div><h3>${esc(t.title)}</h3><div class="sub">${esc(t.artist)}</div></div>
    </div>
    <div class="dlg-body">
      <audio controls preload="none" src="/api/tracks/${t.id}/audio"></audio>
      <dl>
        <dt>File</dt><dd><code>${esc(t.rel)}</code></dd>
        <dt>Genre</dt><dd>${esc(tags.genre || t.genre || "—")}</dd>
        <dt>Mood</dt><dd>${esc(tags.mood || "—")}</dd>
        <dt>Source</dt><dd>${esc(t.source || "—")}${t.source_url ? ` · <a href="${esc(t.source_url)}" target="_blank" rel="noopener">original link</a>` : ""}</dd>
        <dt>Added</dt><dd>${fmtDate(t.added_at)}</dd>
        ${hist}
      </dl>

      <div class="dlg-section">
        <h4>Wrong audio? Replace from URL</h4>
        <p>The worker downloads this URL, runs genre/mood analysis, ReplayGain and cover art, then swaps the file in place. The path and tags stay the same, so Navidrome keeps the track (stars, play counts, playlists).</p>
        <form id="replace-form">
          <div class="form-row"><input type="url" name="url" required placeholder="https://www.youtube.com/watch?v=…" ${busy ? "disabled" : ""}></div>
          <div class="form-row">
            <label>Artist(s), separated by ;<input type="text" name="artists" value="${esc(artists)}" ${busy ? "disabled" : ""}></label>
            <label>Title<input type="text" name="title" value="${esc(tags.title || t.title)}" ${busy ? "disabled" : ""}></label>
          </div>
          <button class="btn primary" ${busy ? "disabled" : ""}>${busy ? "Replacement in progress…" : "Queue replacement"}</button>
        </form>
      </div>

      <div class="dlg-section">
        <h4>Edit tags only</h4>
        <p>Rewrites the tags in the file. The file name stays the same. Navidrome may treat a changed title as a new song.</p>
        <form id="tags-form">
          <div class="form-row">
            <label>Artist(s), separated by ;<input type="text" name="artists" value="${esc(artists)}" required></label>
            <label>Title<input type="text" name="title" value="${esc(tags.title || t.title)}" required></label>
          </div>
          <button class="btn" ${busy ? "disabled" : ""}>Save tags</button>
        </form>
      </div>
    </div>
    <div class="dlg-foot">
      <button class="btn danger" id="dlg-delete" ${busy ? "disabled" : ""}>Delete from library</button>
      <button class="btn" id="dlg-close" autofocus>Close</button>
    </div>`;
  const splitA = (s) => s.split(";").map((x) => x.trim()).filter(Boolean);
  $("#dlg-close", dlg).onclick = () => dlg.close();
  $("#replace-form", dlg).onsubmit = async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const a = f.get("artists"), ti = f.get("title");
    try {
      await api(`/api/tracks/${t.id}/replace`, { method: "POST", json: {
        url: f.get("url"),
        // only send overrides if the user actually changed them
        artists: a !== artists ? splitA(a) : null,
        title: ti !== (tags.title || t.title) ? ti : null,
      } });
      dlg.close(); toast("Replacement queued; the worker picks it up within a minute"); loadJobs(); loadLibrary();
    } catch (err) { toast(err.message, true); }
  };
  $("#tags-form", dlg).onsubmit = async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    try {
      await api(`/api/tracks/${t.id}`, { method: "PATCH", json: { artists: splitA(f.get("artists")), title: f.get("title") } });
      dlg.close(); toast("Tags saved"); loadLibrary();
    } catch (err) { toast(err.message, true); }
  };
  $("#dlg-delete", dlg).onclick = async () => {
    if (!confirm(`Delete “${t.artist} — ${t.title}” from disk, playlists and Navidrome?\n\nIt will NOT be downloaded again by its playlist (it stays marked as seen).`)) return;
    try { await api(`/api/tracks/${t.id}`, { method: "DELETE" }); dlg.close(); toast("Deleted"); loadLibrary(); }
    catch (err) { toast(err.message, true); }
  };
  dlg.addEventListener("close", () => { const au = $("audio", dlg); if (au) au.pause(); }, { once: true });
  dlg.showModal();
}
window.mlm = { openTrack, toast, api, esc, showTab };

/* ------------------------------------------------------------------ boot */
loadInfo();
pollStatus();
setInterval(pollStatus, 5000);
document.addEventListener("DOMContentLoaded", () => showTab(location.hash.slice(1) || "map"));
