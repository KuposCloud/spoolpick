/* Spoolpick card: your printer's trays as spools, with what needs you.
 * Loaded automatically by the Spoolpick integration. Add it with:  type: custom:spoolpick-card
 */
const SP_VERSION = "0.2.4";
const LINES = /^(PLA-CF|PETG-CF|PLA|PETG|ABS|ASA|TPU|PC|PA)(?:\s+(Basic|Matte|Silk\+|Silk|Galaxy|Translucent|Tough\+|Tough|Metal|Marble|Sparkle|Wood|Glow|Lite|HF|Pure|Palette|Aero|Dynamic))?\s+(.+)$/;
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const NEEDS = ["pick", "missing", "assigned", "unknown"];

function lum(hex) {
  const h = (hex || "888888").padEnd(6, "8");
  const [r, g, b] = [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16) / 255);
  return 0.299 * r + 0.587 * g + 0.114 * b;
}

/* A spool seen face-on; the outer ring shows how much is left. */
function spool(hex, pct, { empty = false, size = 64 } = {}) {
  const R = 46, C = 2 * Math.PI * R;
  const p = Math.max(0, Math.min(1, pct ?? 0));
  const ring = p <= 0.03 ? "var(--error-color,#db4437)" : p <= 0.15 ? "var(--warning-color,#ffa600)" : "var(--sp-ring,var(--success-color,#43a047))";
  const line = lum(hex) < 0.35 ? "rgba(255,255,255,.10)" : "rgba(0,0,0,.13)";
  const fil = empty ? "" : `
    <circle cx="50" cy="50" r="37" fill="#${esc(hex || "888888")}"/>
    ${[33, 29.5, 26, 22.5].map((r) => `<circle cx="50" cy="50" r="${r}" fill="none" stroke="${line}" stroke-width="1"/>`).join("")}
    <circle cx="50" cy="50" r="37" fill="url(#spsh)"/>`;
  return `<svg width="${size}" height="${size}" viewBox="0 0 100 100" aria-hidden="true">
    <defs><linearGradient id="spsh" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".16"/><stop offset="1" stop-color="#000" stop-opacity=".18"/></linearGradient></defs>
    <circle cx="50" cy="50" r="${R}" fill="none" stroke="var(--divider-color,#4446)" stroke-width="5"/>
    ${empty ? "" : `<circle cx="50" cy="50" r="${R}" fill="none" stroke="${ring}" stroke-width="5" stroke-linecap="round"
      stroke-dasharray="${(C * p).toFixed(1)} ${C.toFixed(1)}" transform="rotate(-90 50 50)"/>`}
    <circle cx="50" cy="50" r="41" fill="${empty ? "none" : "#3b3f45"}" ${empty ? 'stroke="var(--divider-color,#4446)" stroke-dasharray="4 4"' : ""}/>
    ${fil}
    ${empty ? "" : `<circle cx="50" cy="50" r="16" fill="#d3d7dc"/><circle cx="50" cy="50" r="16" fill="none" stroke="#0002"/>
    <circle cx="50" cy="50" r="5.5" fill="var(--card-background-color,#1c1c1c)"/>`}
  </svg>`;
}

function split(cur) {
  if (!cur) return { top: "", sub: "" };
  const m = (cur.name || "").match(LINES);
  if (m && (!cur.vendor || cur.vendor === "Bambu Lab")) return { top: m[3], sub: m[1] + (m[2] ? " " + m[2] : "") };
  return { top: cur.name, sub: [cur.vendor && cur.vendor !== "Bambu Lab" ? cur.vendor : "", cur.material].filter(Boolean).join(" ") };
}

function group(label) {
  let m;
  if ((m = label.match(/^AMS (\d+) Tray (\d+)$/))) return { g: `AMS ${m[1]}`, s: m[2] };
  if ((m = label.match(/^AMS HT(?: (\d+))? Tray \d+$/))) return { g: "AMS HT", s: `HT ${m[1] || 1}` };
  if ((m = label.match(/^External Spool(?: (\d+))?$/))) return { g: "External", s: `Ext ${m[1] || 1}` };
  return { g: "Other", s: label };
}

const ago = (t) => {
  const s = Date.now() / 1000 - t;
  return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 129600 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} d ago`;
};

class SpoolpickCard extends HTMLElement {
  setConfig(config) {
    this._config = { entity: "sensor.spoolpick_status", ...config };
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.shadowRoot.innerHTML = `<style>${CSS}</style><ha-card><div id="main"></div></ha-card><div id="dlg"></div><div id="toast"></div>`;
      this.shadowRoot.addEventListener("click", (e) => this._click(e));
      this.shadowRoot.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && e.target.dataset.enter) this._run(e.target.dataset.enter, e.target);
      });
      this.shadowRoot.addEventListener("input", (e) => { if (e.target.id === "flt") this._renderCands(); });
    }
  }

  static getStubConfig() { return { entity: "sensor.spoolpick_status" }; }
  getCardSize() { return 8; }

  set hass(hass) {
    this._hass = hass;
    if (!hass.states[this._config.entity]) {
      const found = Object.keys(hass.states).find((e) => /^sensor\..*spoolpick_status$/.test(e));
      if (found) this._config = { ...this._config, entity: found };
    }
    const st = hass.states[this._config.entity];
    const key = st ? st.last_updated + "|" + JSON.stringify(st.attributes) : "none";
    if (key === this._key) return;
    this._key = key;
    this._st = st;
    this._renderMain();
    this._deepLink();
    if (this._dlg && this._dlg.tray) {             // keep an open tray dialog's header current
      const t = this._tray(this._dlg.tray);
      if (t) { this._dlg.t = t; this._renderDlgHead(); }
    }
  }

  /* A notification opens the dashboard with ?tray=<tray sensor> (or ?tray=post): show that tray's popup
     (or the "Check these" list) once, then forget it so a refresh doesn't reopen it. */
  _deepLink() {
    const want = new URLSearchParams(window.location.search).get("tray");
    if (!want || want === this._linked) return;
    this._linked = want;
    const clean = () => {
      const u = new URL(window.location.href);
      u.searchParams.delete("tray");
      history.replaceState(history.state, "", u.pathname + u.search + u.hash);
    };
    if (want === "post") {
      const sec = [...this.shadowRoot.querySelectorAll(".sec")].find((x) => x.textContent.startsWith("Check"));
      if (sec) sec.scrollIntoView({ behavior: "smooth", block: "start" });
      clean();
      return;
    }
    if (this._tray(want)) { this._open(want); clean(); }
  }

  get _a() { return (this._st && this._st.attributes) || {}; }
  _tray(id) { return (this._a.trays || []).find((t) => t.id === id); }

  /* ---------- main card ---------- */
  _renderMain() {
    const root = this.shadowRoot.getElementById("main");
    if (!this._st) {
      root.innerHTML = `<div class="pad dim">Spoolpick sensor <b>${esc(this._config.entity)}</b> not found. Is the Spoolpick integration set up?</div>`;
      return;
    }
    const a = this._a;
    const trays = a.trays || [];
    const groups = {};
    for (const t of trays) { const { g, s } = group(t.label); (groups[g] = groups[g] || []).push({ ...t, short: s }); }
    const needs = this._st.state | 0;
    const pr = a.print || {};
    const printing = ["running", "pause", "prepare"].includes(pr.status);
    const open = (a.checks || []).filter((x) => !x.done);

    let h = `<div class="head">
      <div><div class="title">${esc(this._config.title || a.printer || "Printer")}</div>
        <div class="dim small">${a.dry_run ? "Test mode · " : ""}${trays.filter((t) => t.status !== "empty").length} rolls loaded</div></div>
      <div class="chips">
        ${needs ? `<span class="chip warn pulse">${needs} need${needs === 1 ? "s" : ""} you</span>` : `<span class="chip ok">All linked</span>`}
        <button class="chip btn" data-act="add">+ Add roll</button>
      </div></div>`;

    if (printing) {
      const p = Math.max(0, Math.min(100, parseFloat(pr.progress) || 0));
      h += `<div class="print"><div class="row"><span class="ell">${pr.status === "pause" ? "Paused: " : "Printing "}<b>${esc(pr.task)}</b></span>
        <span class="dim small">${esc(pr.weight)} g · ${p}%</span></div><div class="bar"><i style="width:${p}%"></i></div></div>`;
    }

    h += `<div class="groups">` + Object.entries(groups).map(([g, list]) => `
      <div class="group"><div class="gl">${esc(g)}</div><div class="trays">
      ${list.map((t) => {
        const c = t.current;
        const empty = t.status === "empty";
        const pct = c && c.initial ? c.remaining / c.initial : 0;
        const { top, sub } = split(c);
        const cls = [NEEDS.includes(t.status) ? "need" : "", c && c.remaining <= 100 && !empty ? "low" : "", empty ? "empty" : ""].join(" ");
        return `<button class="tray ${cls}" data-act="tray" data-id="${esc(t.id)}" title="${esc(t.label)}">
          <div class="sp">${spool(c ? c.colour : t.colour, pct, { empty })}${NEEDS.includes(t.status) ? `<span class="dot"></span>` : ""}</div>
          <div class="nm">${empty ? "Empty" : esc(top || t.name || "?")}</div>
          <div class="sub">${empty ? "&nbsp;" : esc(sub || t.material || "")}</div>
          <div class="g">${c ? `${c.remaining} g${c.estimate ? "*" : ""}` : empty ? "" : t.status === "unknown" ? "which roll?" : "not linked"}</div>
          <div class="sl">${esc(t.short)}</div></button>`;
      }).join("")}</div></div>`).join("") + `</div>`;

    if (open.length) {
      h += `<div class="sec">Check these</div>` + open.map((x) => this._check(x)).join("");
    }
    if ((a.low || []).length) {
      h += `<div class="sec">Running low</div><div class="lows">` + a.low.map((c) =>
        `<span class="lowc">${spool(c.colour, c.initial ? c.remaining / c.initial : 0, { size: 18 })} ${esc(split(c).top || c.name)} · ${c.remaining} g</span>`).join("") + `</div>`;
    }
    const acts = a.actions || [];
    if (acts.length) {
      h += `<details class="recent"><summary>Recent</summary>` + acts.slice(0, 8).map((x) => `
        <div class="act"><div class="${x.undone ? "undone" : ""}">${esc(x.text)}<div class="dim small">${ago(x.t)}</div></div>
        ${x.undone ? "" : `<button class="lnk" data-act="undo" data-id="${x.id}">Undo</button>`}</div>`).join("") + `</details>`;
    }
    root.innerHTML = h;
  }

  _check(x) {
    const c = x.spool;
    if (x.kind === "untracked") {
      return `<div class="check"><div><b>${esc(x.task)}</b>: ${x.grams} g wasn't charged to any spool. Which roll was it?</div>
        <div class="opts">${(x.spools || []).map((s) => `<button class="opt" data-act="charge" data-check="${x.id}" data-spool="${s.id}">
          ${spool(s.colour, s.initial ? s.remaining / s.initial : 0, { size: 26 })}<span>${esc(s.name)}<br><span class="dim small">${s.remaining} g</span></span></button>`).join("")}</div>
        <button class="lnk" data-act="dismiss" data-check="${x.id}">Skip</button></div>`;
    }
    if (x.kind === "archived") {
      return `<div class="check info">${spool(c.colour, 0, { size: 26 })}<div><b>${esc(c.name)}</b> ran out during ${esc(x.task)} and was archived.</div>
        <button class="lnk" data-act="undo" data-id="${x.action}">Undo</button></div>`;
    }
    const q = x.kind === "removed_low" ? `came out of ${esc(x.task)} with about ${c.remaining} g left. Finished with it?`
      : `was taken out during ${esc(x.task)} with ${c.remaining} g still on record. Did it run out?`;
    return `<div class="check">${spool(c.colour, c.initial ? c.remaining / c.initial : 0, { size: 26 })}<div><b>${esc(c.name)}</b> ${q}</div>
      <div class="btns"><button class="pri" data-act="archive" data-check="${x.id}" data-spool="${c.id}">Archive it</button>
      <button class="sec" data-act="dismiss" data-check="${x.id}">Keep it</button></div></div>`;
  }

  /* ---------- clicks ---------- */
  _click(e) {
    const el = e.target.closest("[data-act]");
    if (!el) { if (e.target.id === "back") this._close(); return; }
    this._run(el.dataset.act, el);
  }

  async _run(act, el) {
    const d = el.dataset;
    const n = (v) => parseInt(v, 10);
    try {
      if (act === "tray") return this._open(d.id);
      if (act === "add") return this._openAdd();
      if (act === "close") return this._close();
      if (act === "cands") return this._loadCands();
      el.classList.add("busy");
      if (act === "undo") return this._done(await this._svc("undo", { action_id: n(d.id) }), false);
      if (act === "charge") return this._done(await this._svc("charge", { check_id: n(d.check), spool_id: n(d.spool) }));
      if (act === "dismiss") return this._done(await this._svc("dismiss", { check_id: n(d.check) }), false);
      if (act === "archive") {
        const data = { spool_id: n(d.spool) };
        if (d.check) data.check_id = n(d.check);
        return this._done(await this._svc("archive", data), true, true);
      }
      if (act === "link") return this._done(await this._svc("link", { tray: this._dlg.tray, spool_id: n(d.spool) }), true, true);
      if (act === "net" || act === "gross") {
        const v = parseFloat(this._q(act === "net" ? "#net" : "#gross").value);
        if (isNaN(v)) { el.classList.remove("busy"); return this._toast("Type a number first", true); }
        return this._done(await this._svc("weigh", { spool_id: n(d.spool), [act === "net" ? "grams_left" : "scale_reading"]: v }), true, true);
      }
      if (act === "est") return this._done(await this._svc("weigh", { spool_id: n(d.spool), use_estimate_tray: this._dlg.tray }), true, true);
      if (act === "search") return this._search(el);
      if (act === "adddb") return this._done(await this._svc("add_roll", { tray: this._dlg.tray || "", external_id: d.ext }), true, true);
      if (act === "addman") {
        const g = (k) => this._q(`#m-${k}`).value.trim();
        const data = { tray: this._dlg.tray || "", name: g("name"), vendor: g("vendor"), material: g("mat"), colour: g("col").replace("#", "") };
        if (g("w")) data.weight = parseFloat(g("w"));
        if (g("sw")) data.spool_weight = parseFloat(g("sw"));
        if (!data.name || !data.material) { el.classList.remove("busy"); return this._toast("Name and material are needed", true); }
        return this._done(await this._svc("add_roll", data), true, true);
      }
    } catch (err) {
      el.classList && el.classList.remove("busy");
      this._toast((err && (err.message || err.error)) || String(err), true);
    }
  }

  async _svc(service, data, response = true) {
    const msg = { type: "call_service", domain: "spoolpick", service, service_data: data };
    if (response) msg.return_response = true;
    const r = await this._hass.callWS(msg);
    return (r && r.response) || {};
  }

  _done(res, undoable = true, close = false) {
    this._toast("✓ " + (res.message || "Saved"), false, undoable ? res.action : null);
    if (close) this._close();
  }

  _toast(msg, bad = false, action = null) {
    const t = this.shadowRoot.getElementById("toast");
    t.className = "show" + (bad ? " bad" : "");
    t.innerHTML = `<span>${esc(msg)}</span>${action ? `<button class="lnk" data-act="undo" data-id="${action}">Undo</button>` : ""}`;
    clearTimeout(this._tt);
    this._tt = setTimeout(() => (t.className = ""), action ? 9000 : 4500);
  }

  _q(sel) { return this.shadowRoot.getElementById("dlg").querySelector(sel); }

  /* ---------- tray dialog ---------- */
  _open(id) {
    const t = this._tray(id);
    if (!t) return;
    this._dlg = { tray: id, t };
    const c = t.current;
    const need = NEEDS.includes(t.status);
    let body = `<div id="dh"></div>`;
    if (t.status === "unknown") {
      body += `<p class="dim">The printer hasn't identified this roll (rolls swapped in mid-print aren't read). Pick it below so its usage is tracked. Setting it on the printer later is fine too.</p>`;
    }
    if (t.status !== "empty") {
      body += `<div class="sec">${need ? (t.status === "assigned" ? "Is it still the same roll?" : "Which spool is this?") : "Spool"}</div>
        <div id="cands">${need ? `<div class="dim">Loading…</div>` : `<button class="sec full" data-act="cands">Change spool</button>`}</div>`;
    }
    if (c) {
      body += `<div class="sec">Weight</div>
        <div class="row2"><input id="net" inputmode="decimal" placeholder="Grams of filament left" data-enter="net" data-spool="${c.id}">
          <button class="pri" data-act="net" data-spool="${c.id}">Save</button></div>
        <div class="row2"><input id="gross" inputmode="decimal" placeholder="Scale reading, spool included" data-enter="gross" data-spool="${c.id}">
          <button class="pri" data-act="gross" data-spool="${c.id}">Save</button></div>
        ${t.remain != null ? `<button class="sec full" data-act="est" data-spool="${c.id}">Use the AMS estimate (${t.remain}%)</button>` : ""}
        <button class="sec full warnt" data-act="archive" data-spool="${c.id}">It's empty: archive it</button>`;
    }
    if (t.status !== "empty") body += this._addBlock("Not in Spoolman? Add it");
    this._showDlg(body);
    this._renderDlgHead();
    if (need) this._loadCands();
  }

  _openAdd() {
    this._dlg = { tray: "" };
    this._showDlg(`<div class="dh"><div><div class="title">Add a roll</div><div class="dim small">Goes into Spoolman without being put in a printer.</div></div>
      <button class="x" data-act="close">✕</button></div>${this._addBlock("", true)}`);
  }

  _addBlock(title, openNow = false) {
    return `<details class="addb" ${openNow ? "open" : ""}>${title ? `<summary>${esc(title)}</summary>` : ""}
      <div class="row2"><input id="q" placeholder="Search SpoolmanDB: brand, colour…" data-enter="search"><button class="sec" data-act="search">Search</button></div>
      <div id="res"></div>
      <details><summary>Not in the database? Enter it by hand</summary>
        <div class="grid">
          <input id="m-name" placeholder="Name"><input id="m-vendor" placeholder="Brand">
          <input id="m-mat" placeholder="Material"><input id="m-col" placeholder="Colour hex, e.g. FF6A13">
          <input id="m-w" inputmode="decimal" placeholder="Net weight g (1000)"><input id="m-sw" inputmode="decimal" placeholder="Empty spool g">
        </div><button class="pri full" data-act="addman">Add${this._dlg && this._dlg.tray ? " and link" : ""}</button>
      </details></details>`;
  }

  _renderDlgHead() {
    const head = this._q && this.shadowRoot.getElementById("dlg").querySelector("#dh");
    if (!head || !this._dlg || !this._dlg.t) return;
    const t = this._dlg.t, c = t.current;
    const { top, sub } = split(c);
    const status = { linked: "Linked", pick: "Pick the spool", missing: "Not in Spoolman", assigned: "Same roll?", unknown: "Which roll?", empty: "Empty" }[t.status] || t.status;
    head.innerHTML = `<div class="dh">${spool(c ? c.colour : t.colour, c && c.initial ? c.remaining / c.initial : 0, { size: 84, empty: t.status === "empty" })}
      <div class="grow"><div class="dim small">${esc(t.label)} · ${esc(status)}</div>
        <div class="title">${esc(c ? top : t.name || "Empty")}</div>
        <div class="dim">${esc(c ? sub : t.material || "")}</div>
        ${c ? `<div class="big">${c.remaining} g <span class="dim small">of ${c.initial} g${c.estimate ? " · estimate" : ""} · ID ${c.id}</span></div>`
            : t.status !== "empty" ? `<div class="dim small">Printer reports: ${esc(t.name || "?")}</div>` : ""}
      </div><button class="x" data-act="close">✕</button></div>`;
  }

  async _loadCands() {
    const box = this._q("#cands");
    if (!box) return;
    box.innerHTML = `<div class="dim">Loading…</div>`;
    try {
      const r = await this._svc("candidates", { tray: this._dlg.tray });
      const t = this._dlg.t, cur = r.current;
      let h = "";
      if ((t.status === "assigned" || t.status === "unknown") && cur) {
        h += `<button class="pri full" data-act="link" data-spool="${cur.id}">Yes, still ${esc(cur.vendor && cur.vendor !== "Bambu Lab" ? cur.vendor + " " : "")}${esc(cur.name)}</button>
          <div class="dim small" style="margin:10px 0 2px">Or pick the roll you loaded:</div>`;
      }
      const all = r.candidates || [];
      this._dlg.cands = all;
      if (all.length > 8) h += `<input id="flt" class="flt" placeholder="Filter ${all.length} rolls: colour, brand, material…" autocomplete="off">`;
      h += `<div id="clist"></div>`;
      if (!all.length) h += `<div class="dim">Nothing in Spoolman matches. Add it below.</div>`;
      box.innerHTML = h;
      this._renderCands();
    } catch (err) {
      box.innerHTML = `<div class="bad">${esc(err.message || err)}</div>`;
    }
  }

  _renderCands() {
    const box = this._q("#clist");
    if (!box || !this._dlg) return;
    const words = ((this._q("#flt") || {}).value || "").toLowerCase().split(/\s+/).filter(Boolean);
    const hay = (s) => [s.name, s.vendor, s.material, s.location, "id " + s.id].join(" ").toLowerCase();
    const all = this._dlg.cands || [];
    const hits = all.filter((s) => words.every((w) => hay(s).includes(w)));
    const shown = hits;
    const row = (s) => `<button class="opt" data-act="link" data-spool="${s.id}">
          ${spool(s.colour, s.initial ? s.remaining / s.initial : 0, { size: 30 })}
          <span class="grow">${esc(s.name)}<br><span class="dim small">${esc([s.vendor, s.location].filter(Boolean).join(" · "))} · ID ${s.id}</span></span>
          <span class="g">${s.remaining} g</span></button>`;
    let h = "", likely = !words.length && shown.some((s) => s.likely);
    if (likely) h += `<div class="dim small" style="margin:8px 0 2px">Most likely (like the roll that was here)</div>`;
    shown.forEach((s, i) => {
      if (likely && !s.likely && (i === 0 || shown[i - 1].likely)) h += `<div class="dim small" style="margin:10px 0 2px">Everything else</div>`;
      h += row(s);
    });
    if (words.length && !hits.length) h += `<div class="dim">No roll matches "${esc(words.join(" "))}". Not in Spoolman? Add it below.</div>`;
    box.innerHTML = h;
  }

  async _search(el) {
    const box = this._q("#res");
    box.innerHTML = `<div class="dim">Searching…</div>`;
    try {
      const r = await this._svc("search", { tray: this._dlg.tray || "", query: this._q("#q").value });
      const res = r.results || [];
      box.innerHTML = res.length ? res.map((x) => `<button class="opt" data-act="adddb" data-ext="${esc(x.id)}">
          ${spool(x.colour, 1, { size: 30 })}<span class="grow">${esc(x.name)}<br><span class="dim small">${esc(x.vendor)} · ${esc(x.material)}</span></span>
          <span class="g">${x.weight ? Math.round(x.weight) + " g" : ""}<br><span class="small">${this._dlg.tray ? "Add + link" : "Add"}</span></span></button>`).join("")
        : `<div class="dim">No matches. Try other words, or enter it by hand.</div>`;
    } catch (err) {
      box.innerHTML = `<div class="bad">${esc(err.message || err)}</div>`;
    } finally { el.classList && el.classList.remove("busy"); }
  }

  _showDlg(body) {
    this.shadowRoot.getElementById("dlg").innerHTML = `<div id="back"><div class="dlg">${body}</div></div>`;
  }

  _close() {
    this._dlg = null;
    this.shadowRoot.getElementById("dlg").innerHTML = "";
  }
}

const CSS = `
:host{--sp-gap:10px}
ha-card{display:block;overflow:hidden;color:var(--primary-text-color)}
.pad{padding:16px}.dim{color:var(--secondary-text-color)}.small{font-size:12px}.grow{flex:1;min-width:0}.ell{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bad{color:var(--error-color,#db4437)}
.head{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;padding:16px 16px 6px}
.title{font-size:20px;font-weight:600;line-height:1.2}
.chips{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end}
.chip{font-size:12.5px;font-weight:600;padding:5px 10px;border-radius:999px;background:var(--secondary-background-color);color:var(--primary-text-color);border:0;font-family:inherit}
.chip.ok{color:var(--success-color,#43a047)}.chip.warn{background:var(--warning-color,#ffa600);color:#000}
.chip.btn{cursor:pointer}
.pulse{animation:pulse 1.8s ease-in-out infinite}@keyframes pulse{50%{opacity:.55}}
.print{margin:4px 16px 4px;padding:10px 12px;border-radius:12px;background:var(--secondary-background-color)}
.print .row{display:flex;justify-content:space-between;gap:8px;font-size:13.5px}
.bar{height:6px;border-radius:3px;background:var(--divider-color);margin-top:8px;overflow:hidden}.bar i{display:block;height:100%;background:var(--primary-color)}
.groups{display:flex;flex-wrap:wrap;gap:6px 18px;padding:6px 12px 10px}
.group{flex:1 1 330px;min-width:0}
.gl{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--secondary-text-color);padding:6px 4px}
.trays{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:2px}
.tray{all:unset;box-sizing:border-box;cursor:pointer;min-width:0;color:var(--primary-text-color);padding:8px 3px 6px;border-radius:14px;text-align:center;position:relative;transition:background .15s}
.tray:hover{background:var(--secondary-background-color)}
.tray .sp{position:relative;display:inline-block;width:min(64px,100%);transition:transform .15s}.tray .sp svg{width:100%;height:auto;display:block}.tray:hover .sp{transform:scale(1.05)}
.tray .nm{font-size:12.5px;font-weight:600;line-height:1.2;margin-top:4px;min-height:2.4em;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word}
.tray .sub,.tray .sl{font-size:11px;color:var(--secondary-text-color);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tray .g{font-size:12px;font-variant-numeric:tabular-nums;margin-top:1px}
.tray .sl{margin-top:2px;opacity:.75}
.tray.low .g{color:var(--warning-color,#ffa600);font-weight:700}
.tray.empty{opacity:.55}
.tray.need{background:color-mix(in srgb,var(--warning-color,#ffa600) 14%,transparent)}
.dot{position:absolute;top:2px;right:2px;width:11px;height:11px;border-radius:50%;background:var(--warning-color,#ffa600);box-shadow:0 0 0 2px var(--card-background-color);animation:pulse 1.4s infinite}
.sec{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--secondary-text-color);padding:12px 16px 4px}
.dlg .sec{padding:16px 0 6px}
.check{margin:4px 16px 8px;padding:10px 12px;border-radius:12px;background:var(--secondary-background-color);display:flex;flex-wrap:wrap;gap:8px 10px;align-items:center;font-size:13.5px}
.check>div:not(.opts):not(.btns){flex:1;min-width:180px}
.check.info{opacity:.9}
.opts{display:flex;flex-direction:column;gap:6px;width:100%}.btns{display:flex;gap:8px}
.lows{display:flex;flex-wrap:wrap;gap:6px;padding:0 16px 8px}
.lowc{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;padding:4px 10px 4px 5px;border-radius:999px;background:color-mix(in srgb,var(--warning-color,#ffa600) 16%,transparent)}
.recent{padding:4px 16px 12px}.recent summary{cursor:pointer;color:var(--secondary-text-color);font-size:13px;padding:6px 0}
.act{display:flex;justify-content:space-between;gap:10px;padding:7px 0;border-top:1px solid var(--divider-color);font-size:13px}
.undone{text-decoration:line-through;opacity:.5}
button.pri,button.sec,button.opt,button.lnk,button.x{font-family:inherit;cursor:pointer;border:0}
button.pri{background:var(--primary-color);color:var(--text-primary-color,#fff);padding:10px 14px;border-radius:10px;font-weight:600;font-size:14px}
button.sec{background:var(--secondary-background-color);color:var(--primary-text-color);padding:10px 14px;border-radius:10px;font-weight:600;font-size:14px}
.dlg button.sec{background:color-mix(in srgb,var(--primary-text-color) 8%,transparent)}
button.full{width:100%;margin-top:8px}
button.warnt{color:var(--warning-color,#ffa600)}
button.lnk{background:none;color:var(--primary-color);font-weight:600;padding:4px 6px;font-size:13px}
button.opt{display:flex;align-items:center;gap:10px;width:100%;text-align:left;padding:8px 10px;border-radius:10px;background:color-mix(in srgb,var(--primary-text-color) 6%,transparent);color:var(--primary-text-color);font-size:14px;margin-top:6px}
button.opt:hover{background:color-mix(in srgb,var(--primary-color) 16%,transparent)}
button.opt .g{font-size:13px;color:var(--secondary-text-color);text-align:right;font-variant-numeric:tabular-nums}
.busy{opacity:.45;pointer-events:none}
#back{position:fixed;inset:0;z-index:9;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center;padding:12px}
.dlg{background:var(--card-background-color,#1c1c1c);color:var(--primary-text-color);border-radius:20px;width:min(460px,100%);max-height:calc(100vh - 24px);overflow:auto;padding:18px;box-shadow:0 20px 50px rgba(0,0,0,.5)}
.dh{display:flex;gap:14px;align-items:center}
.big{font-size:22px;font-weight:700;font-variant-numeric:tabular-nums;margin-top:4px}
button.x{background:none;color:var(--secondary-text-color);font-size:18px;align-self:flex-start;padding:4px 8px}
.row2{display:flex;gap:8px;margin-top:8px}
.flt{width:100%;box-sizing:border-box;margin:6px 0 4px}
input{flex:1;min-width:0;font:inherit;font-size:14px;padding:10px 11px;border-radius:10px;border:1px solid var(--divider-color);background:var(--secondary-background-color);color:var(--primary-text-color)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}
.addb{margin-top:14px}.addb summary,.addb details summary{cursor:pointer;color:var(--primary-color);font-weight:600;font-size:14px;padding:6px 0}
#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%) translateY(20px);opacity:0;pointer-events:none;z-index:10;transition:all .2s;
  background:var(--card-background-color,#222);color:var(--primary-text-color);border-left:4px solid var(--success-color,#43a047);padding:10px 14px;border-radius:12px;
  box-shadow:0 8px 24px rgba(0,0,0,.4);display:flex;gap:10px;align-items:center;font-size:14px;max-width:90vw}
#toast.show{opacity:1;transform:translateX(-50%);pointer-events:auto}
#toast.bad{border-left-color:var(--error-color,#db4437)}
`;

customElements.get("spoolpick-card") || customElements.define("spoolpick-card", SpoolpickCard);
window.customCards = window.customCards || [];
if (!window.customCards.some((c) => c.type === "spoolpick-card")) {
  window.customCards.push({ type: "spoolpick-card", name: "Spoolpick", description: "Printer trays as spools, with what needs you.", preview: true });
}
console.info(`%c SPOOLPICK-CARD %c ${SP_VERSION} `, "background:#43a047;color:#fff;font-weight:700", "");

/* ================================================================
 * Printer card: the job, temperatures, fans, AMS climate, hotends.
 *   type: custom:spoolpick-printer-card
 *   printer: living_room_my_printer      # the ha-bambulab entity id part, auto-found if omitted
 * ================================================================ */
const PSTATUS = {
  running: ["Printing", "run"], prepare: ["Preparing", "run"], pause: ["Paused", "warn"], finish: ["Finished", "ok"],
  failed: ["Failed", "bad"], idle: ["Idle", "idle"], offline: ["Offline", "bad"], unknown: ["Unknown", "idle"],
};

function arc(val, target, max, label, opts = {}) {
  /* a 240° gauge; the target is a small tick, the value a coloured arc */
  const v = parseFloat(val), t = parseFloat(target);
  const r = 34, cx = 44, cy = 44, start = 150, sweep = 240;
  const pt = (deg) => { const a = (deg * Math.PI) / 180; return [cx + r * Math.cos(a), cy + r * Math.sin(a)]; };
  const path = (from, to) => { const [x1, y1] = pt(from), [x2, y2] = pt(to); return `M${x1.toFixed(1)} ${y1.toFixed(1)} A${r} ${r} 0 ${to - from > 180 ? 1 : 0} 1 ${x2.toFixed(1)} ${y2.toFixed(1)}`; };
  const f = isNaN(v) ? 0 : Math.max(0, Math.min(1, v / max));
  const hot = !isNaN(t) && t > 0 && v >= t - 3;
  const col = isNaN(t) || t <= 0 ? "var(--secondary-text-color)" : hot ? "var(--sp-hot,#ff7043)" : "var(--sp-heat,#ffb74d)";
  let tick = "";
  if (!isNaN(t) && t > 0) {
    const d = start + sweep * Math.min(1, t / max);
    const a = (d * Math.PI) / 180;
    tick = `<line x1="${(cx + (r - 7) * Math.cos(a)).toFixed(1)}" y1="${(cy + (r - 7) * Math.sin(a)).toFixed(1)}" x2="${(cx + (r + 5) * Math.cos(a)).toFixed(1)}" y2="${(cy + (r + 5) * Math.sin(a)).toFixed(1)}" stroke="var(--primary-text-color)" stroke-width="2.5" stroke-linecap="round"/>`;
  }
  return `<div class="gauge ${opts.active ? "active" : ""}">
    <svg viewBox="0 0 88 76" width="100%"><path d="${path(start, start + sweep)}" fill="none" stroke="var(--divider-color)" stroke-width="7" stroke-linecap="round"/>
      ${f > 0.005 ? `<path d="${path(start, start + sweep * f)}" fill="none" stroke="${col}" stroke-width="7" stroke-linecap="round"/>` : ""}${tick}
      <text x="44" y="46" text-anchor="middle" class="gv">${isNaN(v) ? "–" : Math.round(v)}°</text>
      <text x="44" y="61" text-anchor="middle" class="gt">${!isNaN(t) && t > 0 ? "→ " + Math.round(t) + "°" : "off"}</text></svg>
    <div class="gl2">${esc(label)}${opts.active ? ' <span class="act">active</span>' : ""}</div></div>`;
}

const hm = (hours) => {
  const h = parseFloat(hours);
  if (isNaN(h)) return "–";
  const m = Math.round(h * 60);
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} m` : `${m} min`;
};

class SpoolpickPrinterCard extends HTMLElement {
  setConfig(config) {
    this._config = { ...config };
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
      this.shadowRoot.innerHTML = `<style>${PCSS}</style><ha-card><div id="m"></div></ha-card>`;
      this.shadowRoot.addEventListener("click", (e) => {
        const el = e.target.closest("[data-act]");
        if (!el || !this._hass) return;
        if (el.dataset.act === "light") this._hass.callService("light", "toggle", { entity_id: el.dataset.id });
        if (el.dataset.act === "more") this.dispatchEvent(new CustomEvent("hass-more-info", { bubbles: true, composed: true, detail: { entityId: el.dataset.id } }));
      });
    }
  }
  static getStubConfig() { return {}; }
  getCardSize() { return 7; }

  set hass(hass) {
    this._hass = hass;
    if (!this._config.printer) {
      const e = Object.keys(hass.states).find((k) => /^sensor\..+_print_status$/.test(k) && hass.states[k.replace("_print_status", "_print_progress")]);
      if (e) this._config.printer = e.slice(7, -"_print_status".length);
    }
    const P = this._config.printer;
    const ids = Object.keys(hass.states).filter((k) => P && k.includes("." + P + "_"));
    const key = ids.map((k) => hass.states[k].last_updated).join("|");
    if (key === this._key) return;
    this._key = key;
    this._render();
  }

  _s(domain, suffix) { return this._hass.states[`${domain}.${this._config.printer}_${suffix}`]; }
  _v(suffix, domain = "sensor") { const s = this._s(domain, suffix); return s ? s.state : undefined; }

  _render() {
    const m = this.shadowRoot.getElementById("m");
    if (!this._config.printer) { m.innerHTML = `<div class="pad dim">No ha-bambulab printer found.</div>`; return; }
    const v = (k) => this._v(k), bs = (k) => this._v(k, "binary_sensor");
    const status = v("print_status") || "unknown";
    const [stLabel, stCls] = PSTATUS[status] || [status, "idle"];
    const online = bs("online") === "on";
    const printing = ["running", "prepare", "pause"].includes(status);
    const prog = Math.max(0, Math.min(100, parseFloat(v("print_progress")) || 0));
    const cover = this._s("image", "cover_image");
    const pic = cover && cover.attributes.entity_picture;
    const light = this._s("light", "chamber_light");
    const end = v("end_time") ? new Date(v("end_time")) : null;
    const endTxt = end && !isNaN(end) ? end.toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" }) : "";
    const hms = this._s("binary_sensor", "hms_errors");
    const hmsOn = hms && hms.state === "on";
    const errs = hmsOn ? Object.entries(hms.attributes).filter(([k]) => /-Error$/.test(k)).map(([, x]) => x) : [];
    const name = v("printer_name") || this._config.printer;
    const active = v("active_nozzle");

    let h = `<div class="top">
      <div class="nm"><span class="on ${online ? "y" : "n"}"></span>${esc(name)}</div>
      <div class="chips">
        <span class="chip st-${stCls}">${esc(stLabel)}</span>
        ${v("speed_profile") ? `<span class="chip">${esc(v("speed_profile"))}</span>` : ""}
        ${light ? `<button class="chip lb ${light.state === "on" ? "lit" : ""}" data-act="light" data-id="${light.entity_id}" title="Chamber light">
          <svg viewBox="0 0 24 24" width="15" height="15"><path fill="currentColor" d="M12 2a7 7 0 0 0-4 12.74V17a1 1 0 0 0 1 1h6a1 1 0 0 0 1-1v-2.26A7 7 0 0 0 12 2M9 21a1 1 0 0 0 1 1h4a1 1 0 0 0 1-1v-1H9z"/></svg></button>` : ""}
      </div></div>`;

    if (errs.length) h += `<div class="err">${errs.map((e) => `<div>⚠ ${esc(e)}</div>`).join("")}</div>`;

    h += `<div class="job">
      <div class="cover" data-act="more" data-id="${cover ? cover.entity_id : ""}">${pic ? `<img src="${esc(pic)}" alt="">` : `<div class="noimg">No job</div>`}
        ${printing ? `<div class="pct">${prog}%</div>` : ""}</div>
      <div class="jt">
        <div class="task">${esc(printing || status === "finish" ? v("task_name") : "Nothing printing")}</div>
        <div class="pbar ${status === "pause" ? "paused" : ""}"><i style="width:${printing || status === "finish" ? (status === "finish" ? 100 : prog) : 0}%"></i></div>
        <div class="stats">
          ${printing ? `<div><b>${hm(v("remaining_time"))}</b><span>left</span></div>
          <div><b>${esc(endTxt) || "–"}</b><span>done</span></div>
          <div><b>${esc(v("current_layer"))}<small> / ${esc(v("total_layer_count"))}</small></b><span>layer</span></div>` : ""}
          <div><b>${Math.round(parseFloat(v("print_weight")) || 0)} g</b><span>filament</span></div>
          <div><b>${(parseFloat(v("print_length")) || 0).toFixed(1)} m</b><span>length</span></div>
        </div>
        <div class="dim small">${esc((v("current_stage") || "").replace(/_/g, " "))}${v("print_bed_type") ? " · " + esc(v("print_bed_type").replace(/_/g, " ")) : ""}</div>
      </div></div>`;

    h += `<div class="gauges">
      ${arc(v("left_nozzle_temperature"), v("left_nozzle_target_temperature"), 320, "Left nozzle", { active: active === "left" })}
      ${arc(v("right_nozzle_temperature"), v("right_nozzle_target_temperature"), 320, "Right nozzle", { active: active === "right" })}
      ${arc(v("bed_temperature"), v("bed_target_temperature"), 120, "Bed")}
      ${arc(v("chamber_temperature"), v("chamber_target_temperature"), 65, "Chamber")}
    </div>`;

    const fans = [["Part", "cooling_fan_speed"], ["Aux", "aux_fan_speed"], ["Chamber", "chamber_fan_speed"], ["Heatbreak", "heatbreak_fan_speed"]]
      .filter(([, k]) => v(k) !== undefined);
    h += `<div class="row3">` + fans.map(([n, k]) => {
      const p = parseFloat(v(k)) || 0;
      return `<div class="fan"><svg class="${p > 0 ? "spin" : ""}" style="animation-duration:${p > 0 ? (2.4 - p / 55).toFixed(2) : 0}s" viewBox="0 0 24 24" width="22" height="22"><path fill="currentColor" d="M12 11a1 1 0 1 0 0 2 1 1 0 0 0 0-2m.5-9C17 2 17.1 5.57 14.73 6.75c-.99.49-1.43 1.54-1.62 2.47.48.2.9.51 1.22.91 3.7-2 7.67-1.21 7.67 2.37 0 4.5-3.57 4.6-4.75 2.23-.5-.99-1.56-1.43-2.49-1.62-.2.48-.51.89-.91 1.23 1.99 3.69 1.2 7.66-2.38 7.66-4.5 0-4.6-3.58-2.23-4.76.98-.49 1.42-1.53 1.62-2.45-.49-.2-.92-.52-1.24-.92C5.92 15.84 2 15.06 2 11.5 2 7 5.56 6.89 6.74 9.26c.5.99 1.55 1.42 2.48 1.61.19-.48.51-.9.91-1.22C8.15 5.96 8.93 2 12.5 2"/></svg>
        <div><b>${p}%</b><span>${n}</span></div></div>`;
    }).join("") + `</div>`;

    const ams = [["AMS 1", "ams_1"], ["AMS 2", "ams_2"], ["AMS HT", "ams_ht"], ["AMS HT 2", "ams_ht2"]].filter(([, k]) => v(k + "_humidity") !== undefined);
    if (ams.length) {
      h += `<div class="sec">AMS climate</div><div class="ams">` + ams.map(([n, k]) => {
        const hum = parseFloat(v(k + "_humidity"));
        const drying = this._v(k + "_drying", "binary_sensor") === "on";
        const cls = hum >= 50 ? "wet" : hum >= 40 ? "meh" : "dry";
        return `<div class="am ${cls}" data-act="more" data-id="sensor.${this._config.printer}_${k}_humidity">
          <div class="an">${esc(n)}${drying ? ' <span class="drying">drying ' + esc(hm(v(k + "_remaining_drying_time"))) + "</span>" : ""}</div>
          <div class="hum"><svg viewBox="0 0 24 24" width="16" height="16"><path fill="currentColor" d="M12 3.25s-6 6.75-6 10.75a6 6 0 0 0 12 0c0-4-6-10.75-6-10.75"/></svg>${isNaN(hum) ? "–" : hum + "%"}</div>
          <div class="dim small">${esc(v(k + "_temperature"))}° · ${esc((v(k + "_status") || "").replace(/_/g, " "))}</div></div>`;
      }).join("") + `</div>`;
    }

    const ends = [1, 2, 3, 4, 5, 6].filter((i) => v(`hotendrack_hotend_${i}`) !== undefined);
    if (ends.length) {
      h += `<div class="sec">Hotend rack</div><div class="ends">` + ends.map((i) => {
        const st = v(`hotendrack_hotend_${i}`);
        return `<div class="he ${st === "mounted" ? "mnt" : st === "docked" ? "" : "gone"}"><div class="hn">${i}</div>
          <div class="small">${esc(st)}</div><div class="dim small">${Math.round(parseFloat(v(`hotendrack_hotend_${i}_used_time`)) || 0)} h</div></div>`;
      }).join("") + `</div>`;
    }

    const wifi = parseFloat(v("wi_fi_signal"));
    h += `<div class="foot">
      <span>Door ${bs("door") === "on" ? "<b class='w'>open</b>" : "closed"}</span>
      <span>Top ${bs("top_cover") === "on" ? "<b class='w'>open</b>" : "closed"}</span>
      <span>${esc(v("nozzle_size"))} mm ${esc((v("nozzle_type") || "").replace(/_/g, " "))}</span>
      ${!isNaN(wifi) ? `<span>Wi-Fi ${wifi} dBm</span>` : ""}
      <span>${online ? "online" : "<b class='w'>offline</b>"}</span></div>`;
    m.innerHTML = h;
  }
}

const PCSS = `
ha-card{display:block;overflow:hidden;color:var(--primary-text-color);padding-bottom:4px}
.pad{padding:16px}.dim{color:var(--secondary-text-color)}.small{font-size:12px}
.top{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:16px 16px 8px}
.nm{font-size:20px;font-weight:600;display:flex;align-items:center;gap:9px}
.on{width:10px;height:10px;border-radius:50%}.on.y{background:var(--success-color,#43a047);box-shadow:0 0 0 4px color-mix(in srgb,var(--success-color,#43a047) 25%,transparent)}.on.n{background:var(--error-color,#db4437)}
.chips{display:flex;gap:6px;align-items:center}
.chip{font:inherit;font-size:12.5px;font-weight:600;padding:5px 10px;border-radius:999px;background:var(--secondary-background-color);color:var(--primary-text-color);border:0;text-transform:capitalize}
.st-run{background:color-mix(in srgb,var(--primary-color) 22%,transparent);color:var(--primary-color)}
.st-warn{background:var(--warning-color,#ffa600);color:#000}.st-ok{color:var(--success-color,#43a047)}.st-bad{background:var(--error-color,#db4437);color:#fff}
.lb{cursor:pointer;display:inline-flex;padding:5px 8px}.lb.lit{background:#ffd54f;color:#000;box-shadow:0 0 12px #ffd54f88}
.err{margin:0 16px 8px;padding:10px 12px;border-radius:12px;background:color-mix(in srgb,var(--error-color,#db4437) 18%,transparent);font-size:13.5px}
.job{display:flex;gap:16px;padding:6px 16px 10px;align-items:center}
.cover{position:relative;width:132px;height:132px;flex:none;border-radius:18px;overflow:hidden;cursor:pointer;
  background:radial-gradient(circle at 30% 20%,color-mix(in srgb,var(--primary-color) 25%,transparent),var(--secondary-background-color) 70%)}
.cover img{width:100%;height:100%;object-fit:contain}
.noimg{display:flex;height:100%;align-items:center;justify-content:center;color:var(--secondary-text-color);font-size:13px}
.pct{position:absolute;right:8px;bottom:8px;font-size:13px;font-weight:700;padding:3px 8px;border-radius:999px;background:rgba(0,0,0,.65);color:#fff}
.jt{flex:1;min-width:0}
.task{font-size:16px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pbar{height:10px;border-radius:5px;background:var(--divider-color);margin:10px 0 12px;overflow:hidden}
.pbar i{display:block;height:100%;border-radius:5px;background:linear-gradient(90deg,var(--primary-color),color-mix(in srgb,var(--primary-color) 55%,#7cf));
  background-size:200% 100%;animation:flow 3s linear infinite}
.pbar.paused i{background:var(--warning-color,#ffa600);animation:none}
@keyframes flow{to{background-position:-200% 0}}
.stats{display:flex;flex-wrap:wrap;gap:6px 18px;margin-bottom:6px}
.stats div{display:flex;flex-direction:column}.stats b{font-size:16px;font-variant-numeric:tabular-nums}.stats small{font-weight:400;color:var(--secondary-text-color)}
.stats span{font-size:11px;color:var(--secondary-text-color);text-transform:uppercase;letter-spacing:.06em}
.gauges{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;padding:4px 12px}
.gauge{text-align:center;padding:6px 2px 8px;border-radius:14px;background:var(--secondary-background-color)}.gauge svg{max-width:128px;display:block;margin:0 auto}
.gauge.active{box-shadow:inset 0 0 0 2px color-mix(in srgb,var(--sp-hot,#ff7043) 60%,transparent)}
.gv{font-size:19px;font-weight:700;fill:var(--primary-text-color)}.gt{font-size:10.5px;fill:var(--secondary-text-color)}
.gl2{font-size:12px;color:var(--secondary-text-color);margin-top:-4px}.act{color:var(--sp-hot,#ff7043);font-weight:700}
.row3{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;padding:8px 12px 2px}
.fan{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:14px;background:var(--secondary-background-color)}
.fan div{display:flex;flex-direction:column}.fan b{font-size:14px}.fan span{font-size:11px;color:var(--secondary-text-color)}
.spin{animation:spin 1s linear infinite;color:var(--primary-color)}@keyframes spin{to{transform:rotate(360deg)}}
.sec{font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--secondary-text-color);padding:14px 16px 6px}
.ams{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;padding:0 12px}
.am{padding:9px 11px;border-radius:14px;background:var(--secondary-background-color);cursor:pointer}
.an{font-size:12.5px;font-weight:600}.drying{font-size:11px;color:var(--warning-color,#ffa600)}
.hum{display:flex;align-items:center;gap:4px;font-size:20px;font-weight:700;margin:2px 0}
.am.dry .hum{color:var(--success-color,#43a047)}.am.meh .hum{color:var(--primary-text-color)}.am.wet .hum{color:var(--warning-color,#ffa600)}
.ends{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:6px;padding:0 12px}
.he{text-align:center;padding:8px 2px;border-radius:14px;background:var(--secondary-background-color)}.he .small:not(.dim){text-transform:capitalize}
.he .hn{width:26px;height:26px;margin:0 auto 4px;border-radius:50%;display:grid;place-items:center;font-weight:700;font-size:13px;background:var(--divider-color)}
.he.mnt{box-shadow:inset 0 0 0 2px var(--primary-color)}.he.mnt .hn{background:var(--primary-color);color:var(--text-primary-color,#fff)}
.he.gone{opacity:.5}
.foot{display:flex;flex-wrap:wrap;gap:6px 16px;padding:14px 16px 12px;font-size:12px;color:var(--secondary-text-color)}
.w{color:var(--warning-color,#ffa600)}
@media (max-width:520px){.gauges,.row3,.ams{grid-template-columns:repeat(2,minmax(0,1fr))}.ends{grid-template-columns:repeat(3,minmax(0,1fr))}.cover{width:104px;height:104px}}
`;

customElements.get("spoolpick-printer-card") || customElements.define("spoolpick-printer-card", SpoolpickPrinterCard);
if (!window.customCards.some((c) => c.type === "spoolpick-printer-card")) {
  window.customCards.push({ type: "spoolpick-printer-card", name: "Spoolpick printer", description: "The job, temperatures, fans, AMS climate and hotends of a Bambu printer." });
}
