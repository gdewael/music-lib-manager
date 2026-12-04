"use strict";
/* Music map: every song is a black dot at its UMAP position (computed from the genre
   classifier's penultimate-layer embedding); the top genres are soft colour blobs behind
   them. Plain canvas 2D, no dependencies; one full redraw per animation frame, only when
   something changed. */
(() => {
  const { api, esc, toast, openTrack } = window.mlm;
  const wrap = document.querySelector("#tab-map .map-wrap");
  const canvas = document.getElementById("map-canvas");
  const ctx = canvas.getContext("2d");
  const tip = document.getElementById("map-tooltip");
  const popup = document.getElementById("map-popup");
  const empty = document.getElementById("map-empty");
  const legendList = document.getElementById("legend-list");

  let M = null;               // map data
  let N = 0, X, Y, LC;        // count, coords (Float32Array), lowercase search strings
  let W = 0, H = 0, dpr = 1;  // canvas CSS size
  let view = { k: 1, ox: 0, oy: 0 }, kFit = 1;
  let hover = -1, selected = -1;
  let focus = -1, pinned = -1; // legend: hovered genre / clicked genre
  const bgCache = new Map();  // genre index (-1 = all) → canvas
  let index = null;           // spatial hash
  let loadedAt = null, needsDraw = false, fitted = false;

  /* --------------------------------------------------------------- loading */
  async function load() {
    let data;
    try {
      const r = await fetch("/api/map", { cache: "no-cache" });
      if (r.status === 404) { showEmpty(); return; }
      if (!r.ok) throw new Error(r.statusText);
      data = await r.json();
    } catch (e) { showEmpty("Could not load the map: " + e.message); return; }
    M = data; N = M.n; loadedAt = M.generated_at;
    X = Float32Array.from(M.tracks.x); Y = Float32Array.from(M.tracks.y);
    LC = M.tracks.artist.map((a, i) => `${a} ${M.tracks.title[i]} ${M.tracks.file[i]}`.toLowerCase());
    M.grid.decoded = M.grid.layers.map((b64) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0)));
    bgCache.clear(); buildIndex(); renderLegend();
    selected = hover = -1; popup.hidden = true;
    empty.hidden = N > 0;
    if (!N) showEmpty();
    if (!fitted || !W) { fit(); fitted = W > 0; }
    updateMeta(); requestDraw();
  }

  let lastMapStatus = null;
  function showEmpty(msg) {
    empty.hidden = false;
    const s = lastMapStatus;
    empty.innerHTML = msg ? esc(msg) : s?.running
      ? "Computing the music map…<br><span class='muted'>The first run takes a couple of minutes on a small CPU. Later runs are much faster.</span>"
      : s?.error ? "The map computation failed:<br><code>" + esc(s.error) + "</code>"
      : "No songs analysed yet. The map appears once the pipeline has stored embeddings (Essentia step).";
  }

  function updateMeta() {
    const s = lastMapStatus, el = document.getElementById("map-meta");
    if (s?.running) el.textContent = "Recomputing…";
    else if (M) {
      let extra = "";
      if (s?.stale && s.next_refresh_at) {
        const h = (s.next_refresh_at - Date.now() / 1000) / 3600;
        extra = h <= 0.2 ? " · library changed, refreshing soon" : ` · library changed, refresh in ${h < 36 ? Math.round(h) + " h" : Math.round(h / 24) + " d"}`;
      }
      el.textContent = `${N.toLocaleString()} songs · ${agoTxt(M.generated_at)}${extra}`;
    }
    document.getElementById("map-recompute").disabled = !!s?.running;
  }
  const agoTxt = (ts) => { const m = (Date.now() / 1000 - ts) / 60; return m < 2 ? "just updated" : m < 90 ? `updated ${Math.round(m)} min ago` : m < 2160 ? `updated ${Math.round(m / 60)} h ago` : `updated ${Math.round(m / 1440)} d ago`; };

  window.mlmMap = {
    onStatus(s) {
      const was = lastMapStatus; lastMapStatus = s;
      if (s.exists && s.generated_at && loadedAt && s.generated_at !== loadedAt && !s.running) load();
      else if (!M && s.exists && !s.running && (!was || was.running)) load();
      if (!M) showEmpty();
      updateMeta();
    },
  };
  document.getElementById("map-recompute").onclick = async () => {
    try { lastMapStatus = await api("/api/map/recompute", { method: "POST" }); updateMeta(); toast("Recomputing the map in the background…"); }
    catch (e) { toast(e.message, true); }
  };

  /* --------------------------------------------------------------- legend */
  function renderLegend() {
    document.getElementById("legend-n").textContent = `${N.toLocaleString()} songs`;
    legendList.innerHTML = M.legend.map((g, i) =>
      `<li data-g="${i}" title="${esc(g.name)}"><span class="sw" style="background:${g.color}"></span><span class="nm">${esc(g.name)}</span><span class="ct">${g.count}</span></li>`
    ).join("") + (M.other_count ? `<li class="other"><span class="sw" style="background:#fff;border:1px solid #bbb"></span><span class="nm">Other genres</span><span class="ct">${M.other_count}</span></li>` : "");
  }
  function legendState() {
    const f = activeGenre();
    legendList.querySelectorAll("li[data-g]").forEach((li) => {
      const g = +li.dataset.g;
      li.classList.toggle("on", g === pinned);
      li.classList.toggle("dim", f >= 0 && g !== f);
    });
  }
  const activeGenre = () => (focus >= 0 ? focus : pinned);
  const legendBox = document.getElementById("legend"), legendBtn = document.getElementById("legend-toggle");
  const setLegend = (collapsed) => {
    legendBox.classList.toggle("collapsed", collapsed); legendBtn.textContent = collapsed ? "Show" : "Hide";
    try { localStorage.setItem("mlm.legendCollapsed", collapsed ? "1" : ""); } catch { /* private mode */ }
  };
  setLegend((() => { try { return !!localStorage.getItem("mlm.legendCollapsed"); } catch { return false; } })());
  legendBtn.onclick = () => setLegend(!legendBox.classList.contains("collapsed"));
  legendList.addEventListener("mouseover", (e) => { const li = e.target.closest("li[data-g]"); const g = li ? +li.dataset.g : -1; if (g !== focus) { focus = g; legendState(); requestDraw(); } });
  legendList.addEventListener("mouseleave", () => { focus = -1; legendState(); requestDraw(); });
  legendList.addEventListener("click", (e) => { const li = e.target.closest("li[data-g]"); if (!li) return; const g = +li.dataset.g; pinned = pinned === g ? -1 : g; focus = -1; legendState(); requestDraw(); });

  /* ------------------------------------------------------------ geometry */
  const sx = (x) => view.ox + x * view.k;
  const sy = (y) => view.oy + y * view.k;
  const wx = (px) => (px - view.ox) / view.k;
  const wy = (py) => (py - view.oy) / view.k;

  function fit() {
    if (!M || !W) return;
    const [x0, y0, x1, y1] = M.grid.extent;
    const legendW = W > 760 ? 270 : 0;
    const availW = W - legendW - 20, availH = H - 20;
    kFit = Math.min(availW / (x1 - x0), availH / (y1 - y0));
    view.k = kFit;
    view.ox = 10 + (availW - (x1 - x0) * kFit) / 2 - x0 * kFit;
    view.oy = 10 + (availH - (y1 - y0) * kFit) / 2 - y0 * kFit;
    requestDraw();
  }

  function resize() {
    const r = wrap.getBoundingClientRect();
    if (!r.width) return;
    const prevW = W, prevH = H;
    dpr = window.devicePixelRatio || 1; W = r.width; H = r.height;
    canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
    if (!fitted && M) { fit(); fitted = true; }
    else if (prevW) { view.ox += (W - prevW) / 2; view.oy += (H - prevH) / 2; }
    requestDraw();
  }
  new ResizeObserver(resize).observe(wrap);

  /* ------------------------------------------------------- spatial index */
  function buildIndex() {
    const [x0, y0, x1, y1] = M.grid.extent, G = 96;
    const cell = (x1 - x0) / G;
    const cells = new Map();
    for (let i = 0; i < N; i++) {
      const key = Math.floor((X[i] - x0) / cell) * 4096 + Math.floor((Y[i] - y0) / cell);
      let a = cells.get(key); if (!a) cells.set(key, (a = [])); a.push(i);
    }
    index = { x0, y0, cell, cells };
  }
  function nearest(px, py, maxPx) {
    if (!index) return -1;
    const x = wx(px), y = wy(py), r = maxPx / view.k;
    const { x0, y0, cell, cells } = index;
    const cx0 = Math.floor((x - r - x0) / cell), cx1 = Math.floor((x + r - x0) / cell);
    const cy0 = Math.floor((y - r - y0) / cell), cy1 = Math.floor((y + r - y0) / cell);
    let best = -1, bd = r * r;
    const g = activeGenre();
    for (let cx = cx0; cx <= cx1; cx++) for (let cy = cy0; cy <= cy1; cy++) {
      const a = cells.get(cx * 4096 + cy); if (!a) continue;
      for (const i of a) {
        if (g >= 0 && M.tracks.g[i] !== g) continue;
        const d = (X[i] - x) ** 2 + (Y[i] - y) ** 2;
        if (d < bd) { bd = d; best = i; }
      }
    }
    return best;
  }

  /* ---------------------------------------------------- background blobs */
  function hexRgb(h) { const n = parseInt(h.slice(1), 16); return [n >> 16, (n >> 8) & 255, n & 255]; }
  function background(only) {
    if (bgCache.has(only)) return bgCache.get(only);
    const G = M.grid.size, layers = M.grid.decoded, cols = M.legend.map((g) => hexRgb(g.color));
    const small = document.createElement("canvas"); small.width = small.height = G;
    const sctx = small.getContext("2d"), img = sctx.createImageData(G, G), px = img.data;
    const MAXA = only >= 0 ? 0.75 : 0.6;
    for (let p = 0; p < G * G; p++) {
      let r = 0, gg = 0, b = 0, wsum = 0, dmax = 0;
      for (let k = 0; k < layers.length; k++) {
        if (only >= 0 && k !== only) continue;
        const d = layers[k][p] / 255; if (d <= 0.02) continue;
        const w = d * d; // sharper ownership where blobs overlap
        r += cols[k][0] * w; gg += cols[k][1] * w; b += cols[k][2] * w; wsum += w;
        if (d > dmax) dmax = d;
      }
      if (!wsum) continue;
      const o = p * 4;
      px[o] = r / wsum; px[o + 1] = gg / wsum; px[o + 2] = b / wsum;
      const t = Math.min(1, dmax / 0.85);
      px[o + 3] = 255 * MAXA * t * t * (3 - 2 * t); // smoothstep → soft edges
    }
    sctx.putImageData(img, 0, 0);
    // Upscale once with a blur for a soft, gradient look (filter unsupported → plain smoothing).
    const big = document.createElement("canvas"); big.width = big.height = G * 4;
    const bctx = big.getContext("2d");
    bctx.imageSmoothingEnabled = true; bctx.imageSmoothingQuality = "high";
    if ("filter" in bctx) bctx.filter = "blur(6px)";
    bctx.drawImage(small, 0, 0, big.width, big.height);
    bgCache.set(only, big);
    return big;
  }

  /* ----------------------------------------------------------------- draw */
  function requestDraw() { if (!needsDraw) { needsDraw = true; requestAnimationFrame(draw); } }
  function draw() {
    needsDraw = false;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    if (!M || !N) return;
    const g = activeGenre();
    const [x0, y0, x1, y1] = M.grid.extent;

    // blobs
    ctx.imageSmoothingEnabled = true; ctx.imageSmoothingQuality = "high";
    ctx.drawImage(background(g), sx(x0), sy(y0), (x1 - x0) * view.k, (y1 - y0) * view.k);

    // dots: black; when a genre is isolated, the others fade back
    const zoom = view.k / kFit;
    const r = Math.max(1.5, Math.min(5.5, 1.7 * Math.pow(zoom, 0.45)));
    const vis = (i) => { const px = sx(X[i]), py = sy(Y[i]); return px > -10 && px < W + 10 && py > -10 && py < H + 10; };
    const gi = M.tracks.g;
    if (g >= 0) {
      ctx.fillStyle = "rgba(0,0,0,0.12)"; ctx.beginPath();
      for (let i = 0; i < N; i++) if (gi[i] !== g && vis(i)) { ctx.moveTo(sx(X[i]) + r * 0.8, sy(Y[i])); ctx.arc(sx(X[i]), sy(Y[i]), r * 0.8, 0, 6.283); }
      ctx.fill();
    }
    ctx.fillStyle = "rgba(17,17,17,0.82)"; ctx.beginPath();
    for (let i = 0; i < N; i++) if ((g < 0 || gi[i] === g) && vis(i)) { ctx.moveTo(sx(X[i]) + r, sy(Y[i])); ctx.arc(sx(X[i]), sy(Y[i]), r, 0, 6.283); }
    ctx.fill();

    // selected song: lines to its sound-alike neighbours
    if (selected >= 0) {
      const nn = M.tracks.nn[selected] || [];
      ctx.strokeStyle = "rgba(17,17,17,0.35)"; ctx.lineWidth = 1; ctx.beginPath();
      for (const j of nn.slice(0, 6)) { ctx.moveTo(sx(X[selected]), sy(Y[selected])); ctx.lineTo(sx(X[j]), sy(Y[j])); }
      ctx.stroke();
      for (const j of nn.slice(0, 6)) ring(j, r + 2, "rgba(17,17,17,.55)", 1.2);
      ring(selected, r + 4, "#fff", 4); ring(selected, r + 4, "#111", 2);
    }
    if (hover >= 0 && hover !== selected) { ring(hover, r + 3, "#fff", 3.5); ring(hover, r + 3, "#111", 1.8); }

    drawLabels(g);
    if (!popup.hidden && selected >= 0) placePopup();
  }
  function ring(i, rad, color, lw) {
    ctx.strokeStyle = color; ctx.lineWidth = lw; ctx.beginPath();
    ctx.arc(sx(X[i]), sy(Y[i]), rad, 0, 6.283); ctx.stroke();
  }

  // Direct labels at each genre's densest spot (identity isn't carried by colour alone).
  function drawLabels(g) {
    ctx.font = "600 11.5px system-ui, -apple-system, Segoe UI, sans-serif";
    ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.lineJoin = "round";
    const boxes = [];
    const order = M.legend.map((_, i) => i).filter((i) => g < 0 || i === g);
    for (const i of order) {
      const L = M.legend[i];
      const name = L.name.includes(" - ") ? L.name.split(" - ").slice(1).join(" - ") : L.name;
      const px = sx(L.peak[0]), py = sy(L.peak[1]);
      const w = ctx.measureText(name).width + 10, h = 18;
      const b = [px - w / 2, py - h / 2, px + w / 2, py + h / 2];
      if (b[2] < 0 || b[0] > W || b[3] < 0 || b[1] > H) continue;
      if (boxes.some((o) => !(b[2] < o[0] || b[0] > o[2] || b[3] < o[1] || b[1] > o[3]))) continue;
      boxes.push(b);
      ctx.strokeStyle = "rgba(255,255,255,.92)"; ctx.lineWidth = 4; ctx.strokeText(name, px, py);
      ctx.fillStyle = "#1b1b1b"; ctx.fillText(name, px, py);
    }
  }

  /* ---------------------------------------------------------- interaction */
  const pointers = new Map();
  let drag = null, pinch = null, moved = false;

  canvas.addEventListener("pointerdown", (e) => {
    canvas.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, { x: e.offsetX, y: e.offsetY });
    moved = false;
    if (pointers.size === 1) drag = { x: e.offsetX, y: e.offsetY, ox: view.ox, oy: view.oy };
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinch = { d: Math.hypot(a.x - b.x, a.y - b.y), k: view.k, cx: (a.x + b.x) / 2, cy: (a.y + b.y) / 2, ox: view.ox, oy: view.oy };
      drag = null;
    }
  });
  canvas.addEventListener("pointermove", (e) => {
    if (pointers.has(e.pointerId)) pointers.set(e.pointerId, { x: e.offsetX, y: e.offsetY });
    if (pinch && pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      const k = clampK(pinch.k * Math.hypot(a.x - b.x, a.y - b.y) / pinch.d);
      const wxc = (pinch.cx - pinch.ox) / pinch.k, wyc = (pinch.cy - pinch.oy) / pinch.k;
      const cx = (a.x + b.x) / 2, cy = (a.y + b.y) / 2;
      view.k = k; view.ox = cx - wxc * k; view.oy = cy - wyc * k; moved = true; requestDraw(); return;
    }
    if (drag) {
      const dx = e.offsetX - drag.x, dy = e.offsetY - drag.y;
      if (moved || Math.hypot(dx, dy) > 4) {
        moved = true; canvas.classList.add("dragging"); tip.hidden = true;
        view.ox = drag.ox + dx; view.oy = drag.oy + dy; requestDraw();
      }
      return;
    }
    const i = nearest(e.offsetX, e.offsetY, 9);
    if (i !== hover) {
      hover = i; requestDraw();
      canvas.classList.toggle("pointing", i >= 0);
      if (i >= 0) { tip.textContent = `${M.tracks.artist[i]} — ${M.tracks.title[i] || M.tracks.file[i]}`; tip.hidden = false; }
      else tip.hidden = true;
    }
    if (i >= 0) { tip.style.left = e.offsetX + "px"; tip.style.top = e.offsetY + "px"; }
  });
  const endPointer = (e) => {
    const wasClick = drag && !moved && pointers.size === 1;
    pointers.delete(e.pointerId);
    if (pointers.size < 2) pinch = null;
    if (pointers.size === 0) { drag = null; canvas.classList.remove("dragging"); }
    if (wasClick && e.type === "pointerup") {
      const i = nearest(e.offsetX, e.offsetY, e.pointerType === "touch" ? 18 : 9);
      if (i >= 0) select(i); else closePopup();
    }
  };
  canvas.addEventListener("pointerup", endPointer);
  canvas.addEventListener("pointercancel", endPointer);
  canvas.addEventListener("pointerleave", () => { if (!drag && hover >= 0) { hover = -1; tip.hidden = true; requestDraw(); } });
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    const delta = e.deltaMode === 1 ? e.deltaY * 33 : e.deltaY;
    zoomAt(e.offsetX, e.offsetY, Math.exp(-delta * 0.0016));
  }, { passive: false });
  canvas.addEventListener("dblclick", (e) => zoomAt(e.offsetX, e.offsetY, 2, true));

  const clampK = (k) => Math.max(kFit * 0.4, Math.min(kFit * 250, k));
  function zoomAt(px, py, f, animate = false) {
    const k = clampK(view.k * f);
    const target = { k, ox: px - (px - view.ox) * (k / view.k), oy: py - (py - view.oy) * (k / view.k) };
    animate ? animateTo(target) : (Object.assign(view, target), requestDraw());
  }
  let anim = null;
  function animateTo(target, ms = 380) {
    const from = { ...view }, t0 = performance.now();
    cancelAnimationFrame(anim);
    const step = (now) => {
      const t = Math.min(1, (now - t0) / ms), e = 1 - Math.pow(1 - t, 3);
      // interpolate in log-zoom for a natural feel; keep the world→screen mapping coherent
      const k = from.k * Math.pow(target.k / from.k, e);
      const cxw = lerp((W / 2 - from.ox) / from.k, (W / 2 - target.ox) / target.k, e);
      const cyw = lerp((H / 2 - from.oy) / from.k, (H / 2 - target.oy) / target.k, e);
      view.k = k; view.ox = W / 2 - cxw * k; view.oy = H / 2 - cyw * k;
      requestDraw();
      if (t < 1) anim = requestAnimationFrame(step);
    };
    anim = requestAnimationFrame(step);
  }
  const lerp = (a, b, t) => a + (b - a) * t;
  function flyTo(i) {
    const k = Math.max(view.k, kFit * 6);
    animateTo({ k, ox: W / 2 - X[i] * k, oy: H / 2 - Y[i] * k });
  }
  document.getElementById("zoom-in").onclick = () => zoomAt(W / 2, H / 2, 1.8, true);
  document.getElementById("zoom-out").onclick = () => zoomAt(W / 2, H / 2, 1 / 1.8, true);
  document.getElementById("zoom-reset").onclick = () => {
    const prev = { ...view }; fit(); const t = { ...view }; Object.assign(view, prev); animateTo(t);
  };
  document.addEventListener("keydown", (e) => {
    if (document.getElementById("tab-map").hidden || e.target.matches("input, textarea")) return;
    if (e.key === "Escape") closePopup();
    if (e.key === "+" || e.key === "=") zoomAt(W / 2, H / 2, 1.5, true);
    if (e.key === "-") zoomAt(W / 2, H / 2, 1 / 1.5, true);
  });

  /* ---------------------------------------------------------------- popup */
  function select(i) {
    selected = i; hover = -1; tip.hidden = true;
    const t = M.tracks, id = t.id[i];
    const genres = (t.genres[i] || "").split(";").map((s) => s.trim()).filter(Boolean);
    const chip = (name) => {
      const L = M.legend.find((l) => l.name === name);
      return `<span class="chip">${L ? `<i style="background:${L.color}"></i>` : ""}${esc(name)}</span>`;
    };
    const nn = (t.nn[i] || []).slice(0, 6);
    popup.innerHTML = `
      <button class="close" title="Close">×</button>
      <div class="ph">
        ${id ? `<img src="/api/tracks/${id}/cover" alt="" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'nocover'}))">` : `<div class="nocover"></div>`}
        <div><div class="t">${esc(t.title[i] || t.file[i])}</div><div class="a">${esc(t.artist[i])}</div></div>
      </div>
      <div class="pb">
        ${id ? `<audio controls preload="none" src="/api/tracks/${id}/audio"></audio>` : ""}
        <div class="chips">${genres.map(chip).join("") || '<span class="muted">No genre tag</span>'}</div>
        ${t.mood[i] ? `<div class="mood">Mood: ${esc(t.mood[i])}</div>` : ""}
        ${nn.length ? `<h5>Sounds like</h5><ol>${nn.map((j) => `<li data-j="${j}">${esc(t.artist[j])} — ${esc(t.title[j] || t.file[j])}</li>`).join("")}</ol>` : ""}
      </div>
      <div class="pf">
        <button class="link" data-act="zoom">Zoom here</button>
        ${id ? `<button class="link" data-act="lib">Fix / replace audio…</button>` : ""}
      </div>`;
    popup.hidden = false;
    placePopup(); requestDraw();
  }
  function closePopup() {
    if (popup.hidden && selected < 0) return;
    const au = popup.querySelector("audio"); if (au) au.pause();
    popup.hidden = true; selected = -1; requestDraw();
  }
  function placePopup() {
    if (selected < 0) return;
    const px = sx(X[selected]), py = sy(Y[selected]);
    const pw = popup.offsetWidth || 330, ph = popup.offsetHeight || 300;
    let left = px + 18, top = py - ph / 2;
    const rightLimit = W - (W > 760 ? 280 : 14);
    if (left + pw > rightLimit) left = px - pw - 18;
    left = Math.max(14, Math.min(left, W - pw - 14));
    top = Math.max(60, Math.min(top, H - ph - 14));
    popup.style.left = left + "px"; popup.style.top = top + "px";
  }
  popup.addEventListener("click", (e) => {
    if (e.target.closest(".close")) return closePopup();
    const li = e.target.closest("li[data-j]");
    if (li) { const j = +li.dataset.j; select(j); flyTo(j); return; }
    const act = e.target.closest("[data-act]")?.dataset.act;
    if (act === "zoom") flyTo(selected);
    if (act === "lib") openTrack(M.tracks.id[selected]);
  });
  popup.addEventListener("pointerdown", (e) => e.stopPropagation());

  /* --------------------------------------------------------------- search */
  const sIn = document.getElementById("map-search"), sOut = document.getElementById("map-search-results");
  let results = [], active = 0;
  sIn.addEventListener("input", () => {
    const q = sIn.value.trim().toLowerCase();
    if (!M || q.length < 2) { sOut.hidden = true; return; }
    const words = q.split(/\s+/);
    results = [];
    for (let i = 0; i < N && results.length < 12; i++) if (words.every((w) => LC[i].includes(w))) results.push(i);
    active = 0; renderResults();
  });
  function renderResults() {
    sOut.hidden = false;
    sOut.innerHTML = results.length ? results.map((i, n) => `<li data-i="${i}" class="${n === active ? "active" : ""}">${esc(M.tracks.title[i] || M.tracks.file[i])} <span class="muted">· ${esc(M.tracks.artist[i])}</span></li>`).join("")
      : `<li class="muted">No match</li>`;
  }
  sIn.addEventListener("keydown", (e) => {
    if (sOut.hidden || !results.length) return;
    if (e.key === "ArrowDown") { active = (active + 1) % results.length; renderResults(); e.preventDefault(); }
    if (e.key === "ArrowUp") { active = (active - 1 + results.length) % results.length; renderResults(); e.preventDefault(); }
    if (e.key === "Enter") { pick(results[active]); e.preventDefault(); }
    if (e.key === "Escape") sOut.hidden = true;
  });
  sOut.addEventListener("mousedown", (e) => { const li = e.target.closest("li[data-i]"); if (li) pick(+li.dataset.i); });
  sIn.addEventListener("blur", () => setTimeout(() => (sOut.hidden = true), 150));
  function pick(i) { sOut.hidden = true; sIn.blur(); pinned = -1; focus = -1; legendState(); flyTo(i); setTimeout(() => select(i), 400); }

  tabLoaders.map = () => { if (!M) load(); resize(); };
})();
