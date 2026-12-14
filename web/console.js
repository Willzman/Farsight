/* Farsight console (admin only): GM/playerbot commands, the "why" explainer, DEV tools, command log.
   The backend decides what is allowed (allowlist on STABLE, dev tools on DEV only); this page only
   shows it. Every value from the server is escaped before it goes into the page. */
"use strict";

const $ = (id) => document.getElementById(id);
const view = $("view");
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const enc = encodeURIComponent;
const when = (ms) => ms ? new Date(ms).toLocaleString() : "–";
const S = { realm: localStorage.getItem("farsight.console.realm") || "dev", history: [], me: null };

async function api(path, opts = {}) {
  const init = { credentials: "same-origin", method: opts.method || "GET", headers: {} };
  if (opts.body) { init.body = JSON.stringify(opts.body); init.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, init);
  if (r.status === 401) { location.href = "/login?next=" + enc("/console" + location.hash); throw new Error("signed out"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
const fail = (e) => `<div class="card"><b class="bad">Error</b><p>${esc(e.message)}</p></div>`;

// ---------------- commands ----------------
async function cmdPage() {
  const a = await api(`/api/${S.realm}/commands/allowed`);
  const stable = !a.any_command;
  view.innerHTML = `<h1>Commands <span class="muted small">${esc(S.realm)}</span></h1>
    ${stable ? `<p class="warn">STABLE: only the allowlist below runs; everything else is refused by the backend.</p>
      <div class="chips">${a.allowed.map((r) => `<button class="chip" data-fill="${esc(r.syntax)}" title="${esc(r.help)}">${esc(r.syntax)}${r.confirm ? " ⚠" : ""}</button>`).join("")}</div>`
      : `<p class="muted">DEV: any GM or playerbot command (RA as the configured GM account). Everything is logged.</p>
      <div class="chips">${["server info", "event activelist", "lookup item ", "lookup creature ", "character level ", "send items ", "revive ", "gm list"].map((c) => `<button class="chip" data-fill="${esc(c)}">${esc(c)}</button>`).join("")}</div>`}
    ${a.enabled ? "" : `<p class="bad">Commands are off for this realm (no ra_port in config).</p>`}
    <form id="cf" class="cmdrow"><input id="cin" autocomplete="off" spellcheck="false" placeholder=".server info"><button>Run</button></form>
    <div id="hist">${S.history.filter((h) => h.realm === S.realm).map(entry).join("")}</div>`;
  for (const b of view.querySelectorAll("[data-fill]")) b.onclick = () => { $("cin").value = b.dataset.fill.replace(/<[^>]+>|\[[^\]]+\]/g, "").trim() + " "; $("cin").focus(); };
  let hi = -1;
  $("cin").onkeydown = (e) => {
    const past = S.history.filter((h) => h.realm === S.realm);
    if (e.key === "ArrowUp" && past.length) { hi = Math.min(past.length - 1, hi + 1); $("cin").value = past[hi].command; e.preventDefault(); }
    if (e.key === "ArrowDown") { hi = Math.max(-1, hi - 1); $("cin").value = hi >= 0 ? past[hi].command : ""; e.preventDefault(); }
  };
  $("cf").onsubmit = async (e) => {
    e.preventDefault();
    const c = $("cin").value.trim();
    if (!c) return;
    await runCmd(c, false);
    $("cin").value = ""; hi = -1;
  };
  $("cin").focus();
}

async function runCmd(c, confirm) {
  let r;
  try { r = await api(`/api/${S.realm}/command`, { method: "POST", body: { command: c, confirm } }); }
  catch (err) { r = { realm: S.realm, command: c, ok: false, error: err.message }; }
  if (r.needs_confirm && !confirm) {
    if (window.confirm(`${S.realm.toUpperCase()}: run "${r.command}"?\n\n${r.message}`)) return runCmd(c, true);
    r.error = "cancelled";
  }
  S.history.unshift({ ...r, realm: S.realm, at: Date.now() });
  S.history = S.history.slice(0, 50);
  const h = $("hist");
  if (h) h.innerHTML = S.history.filter((x) => x.realm === S.realm).map(entry).join("");
}

function entry(h) {
  const status = h.ok ? `<span class="good">ok</span>` : h.refused ? `<span class="bad">refused</span>` : `<span class="bad">error</span>`;
  return `<div class="entry"><div class="meta">${status} · <code>${esc(h.command)}</code> · ${when(h.at || h.t)}${h.ms != null ? ` · ${h.ms} ms` : ""}</div>
    ${h.error ? `<div class="bad">${esc(h.error)}</div>` : ""}${h.output ? `<div class="out">${esc(h.output)}</div>` : h.ok ? `<div class="muted small">(no output)</div>` : ""}</div>`;
}

// ---------------- why ----------------
async function whyPage(qs) {
  const p = Object.fromEntries(qs);
  view.innerHTML = `<h1>Why <span class="muted small">${esc(S.realm)}</span></h1>
    <div class="grid2">
      <div class="card"><h3>Quest</h3><form id="wq" class="inline"><input name="quest" type="number" placeholder="quest id" value="${esc(p.quest || "")}" required>
        <input name="char" placeholder="character (optional)" value="${esc(p.char || "")}"><button>Explain</button></form></div>
      <div class="card"><h3>NPC</h3><form id="wn" class="inline"><input name="npc" type="number" placeholder="creature entry" value="${esc(p.npc || "")}">
        <span class="muted">or</span><input name="spawn" type="number" placeholder="spawn guid" value="${esc(p.spawn || "")}"><button>Explain</button></form></div>
    </div><div id="wout"></div>`;
  const go = (o) => { location.hash = "#/why?" + new URLSearchParams(Object.entries(o).filter(([, v]) => v)); };
  $("wq").onsubmit = (e) => { e.preventDefault(); go(Object.fromEntries(new FormData(e.target))); };
  $("wn").onsubmit = (e) => { e.preventDefault(); go(Object.fromEntries(new FormData(e.target))); };
  const out = $("wout");
  try {
    if (p.quest) out.innerHTML = whyQuest(await api(`/api/${S.realm}/why/quest/${enc(p.quest)}${p.char ? "?char=" + enc(p.char) : ""}`));
    else if (p.spawn) out.innerHTML = whyNpc(await api(`/api/${S.realm}/why/spawn/${enc(p.spawn)}`));
    else if (p.npc) out.innerHTML = whyNpc(await api(`/api/${S.realm}/why/npc/${enc(p.npc)}`));
  } catch (e) { out.innerHTML = fail(e); }
}

function whyQuest(d) {
  const q = d.quest;
  const spawns = (g) => g.spawns.length ? g.spawns.map((s) => `map ${s.map} phase ${s.phase} (${s.x}, ${s.y}, ${s.z})`).join("<br>") : `<span class="bad">no spawns</span>`;
  return `<div class="card"><h2>${esc(q.title || "Quest " + q.id)} <span class="muted small">${q.id}</span></h2>
    <p class="${/^can take it/.test(d.verdict) ? "good" : "warn"}"><b>${esc(d.verdict)}</b></p>
    ${d.checks ? `<table class="kv">${d.checks.map((c) => `<tr><td>${c.ok === true ? "✔" : c.ok === false ? "✘" : "?"} ${esc(c.check)}</td><td class="${c.ok === false && !c.note ? "bad" : ""}">${esc(c.detail)}${c.note ? ` <span class="muted">(${esc(c.note)})</span>` : ""}</td></tr>`).join("")}</table>` : ""}
    ${d.data_problems?.length ? `<h3>Data problems</h3><ul>${d.data_problems.map((x) => `<li class="bad">${esc(x)}</li>`).join("")}</ul>` : ""}
    <h3>Quest</h3><table class="kv">
      <tr><td>Level</td><td>${esc(q.min_level)}${q.max_level ? "–" + esc(q.max_level) : "+"} (quest level ${esc(q.level)})</td></tr>
      <tr><td>Races / classes</td><td>${esc([].concat(q.required_races).join(", "))} / ${esc([].concat(q.required_classes).join(", "))}</td></tr>
      <tr><td>Previous quests</td><td>${q.prev_quests.map((x) => `<a href="#/why?quest=${x.id}">${x.id}</a> ${esc(x.title)} (${esc(x.needs)})`).join("<br>") || "none"}</td></tr>
      <tr><td>Exclusive group / next / chain</td><td>${esc(q.exclusive_group)} / ${esc(q.next_quest)} / ${esc(q.next_in_chain)}</td></tr>
      <tr><td>Type</td><td>${[q.daily && "daily", q.weekly && "weekly", q.repeatable && "repeatable"].filter(Boolean).join(", ") || "once"}</td></tr></table>
    <h3>Started by</h3><table class="kv">${d.givers.map((g) => `<tr><td>${esc(g.kind)} <a href="#/why?npc=${g.id}">${g.id}</a> ${esc(g.name)}${g.kind === "creature" && !g.questgiver_flag ? ` <span class="bad">(no questgiver flag)</span>` : ""}</td><td>${spawns(g)}</td></tr>`).join("") || `<tr><td class="bad">nothing</td></tr>`}</table>
    <h3>Ended by</h3><table class="kv">${d.enders.map((g) => `<tr><td>${esc(g.kind)} <a href="#/why?npc=${g.id}">${g.id}</a> ${esc(g.name)}</td><td>${spawns(g)}</td></tr>`).join("") || `<tr><td class="bad">nothing</td></tr>`}</table>
    ${d.conditions.length ? `<h3>Conditions</h3><table class="kv">${d.conditions.map((c) => `<tr><td>${c.source_type === 19 ? "accept" : "show mark"} · group ${c.else_group}</td><td>${c.negative ? "NOT " : ""}${esc(c.type_name)} ${esc(c.values.join(", "))} ${c.comment ? `<span class="muted">${esc(c.comment)}</span>` : ""}</td></tr>`).join("")}</table>` : ""}
  </div>`;
}

function whyNpc(d) {
  const row = (k, v) => `<tr><td>${esc(k)}</td><td>${v}</td></tr>`;
  return `<div class="card"><h2>${esc(d.name)} ${d.subname ? `&lt;${esc(d.subname)}&gt;` : ""} <span class="muted small">${d.entry}</span></h2>
    ${d.problems.length ? `<ul>${d.problems.map((x) => `<li class="bad">${esc(x)}</li>`).join("")}</ul>` : `<p class="good">No data problems found.</p>`}
    <table class="kv">${row("AI", `${esc(d.ai.kind)}${d.ai.ScriptName ? ` (${esc(d.ai.ScriptName)})` : ""}`)}
      ${row("Level / faction", `${esc(d.level.join("–"))} / ${esc(d.faction.join(", "))}`)}
      ${row("NPC flags", esc(d.npcflags.join(", ") || "none") + ` <span class="muted">(${d.npcflag})</span>`)}
      ${row("Rank / type / health mod", `${d.rank} / ${d.type} / ${d.health_mod}`)}
      ${row("Spells", esc(d.spell_slots.join(", ") || "none"))}
      ${d.spawn ? row("This spawn", `map ${d.spawn.map} phase ${d.spawn.phase} (${d.spawn.x}, ${d.spawn.y}, ${d.spawn.z}), respawn ${d.spawn.spawntimesecs}s, movement ${d.spawn.movement}${d.spawn.path ? `, path ${d.spawn.path.path_id} (${d.spawn.path.points} points)` : ""}`) : ""}
      ${row("Spawns", `${d.spawns.count}${d.spawns.first.length ? "<br>" + d.spawns.first.slice(0, 8).map((s) => `<a href="#/why?spawn=${s.guid}">${s.guid}</a>: map ${s.map} phase ${s.phase} (${s.x}, ${s.y}) respawn ${s.respawn_s}s`).join("<br>") : ""}`)}
      ${row("Quests", `starts ${d.quests.starts.map((q) => `<a href="#/why?quest=${q.id}">${q.id}</a> ${esc(q.title)}`).join(", ") || "none"}<br>ends ${d.quests.ends.map((q) => `<a href="#/why?quest=${q.id}">${q.id}</a> ${esc(q.title)}`).join(", ") || "none"}`)}
      ${row("Gossip", d.gossip.menu ? `menu ${d.gossip.menu}: ${d.gossip.options.map((o) => esc(o.OptionText || "(option " + o.OptionID + ")")).join("; ") || "no options"}` : "none")}
      ${row("Vendor", d.vendor.length ? d.vendor.slice(0, 20).map((v) => esc(v.name || v.item)).join(", ") + (d.vendor.length > 20 ? "…" : "") : "none")}
      ${row("Loot", d.loot.items.length ? d.loot.items.slice(0, 15).map((l) => `${esc(l.name || (l.reference ? "reference " + l.item : l.item))} ${l.chance}%`).join(", ") : "none")}
    </table>
    ${d.smart_scripts.length ? `<h3>SmartAI (${d.smart_scripts.length})</h3><table class="kv">${d.smart_scripts.map((s) => `<tr><td>${s.id}${s.link ? "→" + s.link : ""} ${esc(s.event)}</td><td>${esc(s.action)} ${esc(s.action_params.filter((x) => x).join(", "))} <span class="muted">${esc(s.comment || "")}</span></td></tr>`).join("")}</table>` : ""}
    ${d.conditions.length ? `<h3>Conditions</h3><table class="kv">${d.conditions.map((c) => `<tr><td>source ${c.source_type}</td><td>${c.negative ? "NOT " : ""}${esc(c.type_name)} ${esc(c.values.join(", "))} <span class="muted">${esc(c.comment || "")}</span></td></tr>`).join("")}</table>` : ""}
  </div>`;
}

// ---------------- dev tools ----------------
async function devPage() {
  if (S.realm !== "dev") { view.innerHTML = `<h1>Dev tools</h1><p class="warn">Dev tools work on the DEV realm only. Switch the realm at the top.</p>`; return; }
  view.innerHTML = `<h1>Dev tools <span class="muted small">dev</span></h1><div class="grid2">
    <div class="card"><h3>Characters DB snapshots</h3><p class="muted small">Save the DEV characters DB; restoring stops the DEV worldserver, replaces every character, and starts it again (the current state is saved first).</p>
      <form id="snapF" class="inline"><input name="name" placeholder="name (a-z 0-9 - _)" pattern="[a-z0-9][a-z0-9_-]{0,39}" required><input name="note" placeholder="note"><button>Save</button></form>
      <div id="snaps" class="muted">Loading…</div></div>
    <div class="card"><h3>Test character</h3><p class="muted small">An existing DEV character: set its level, mail it a gear set (best Pawn score for its spec at that item level) and gold. To create one with its gear equipped in game: <code>farsight testchar NAME --race R --class C</code>.</p>
      <form id="tcF" class="inline"><input name="name" placeholder="character" required><input name="level" type="number" min="1" max="90" placeholder="level">
        <input name="ilvl" type="number" min="1" max="600" placeholder="gear ilvl"><input name="spec" type="number" placeholder="spec id"><input name="gold" type="number" min="0" placeholder="gold"><button>Prepare</button></form>
      <div id="tcOut"></div></div>
    <div class="card"><h3>Game events</h3><div id="evs" class="muted">Loading…</div></div>
    <div class="card"><h3>Revive</h3><form id="revF" class="inline"><input name="name" placeholder="character" required><button>Revive</button></form><div id="revOut"></div>
      <p class="muted small">Cooldown, instance lockout and respawn resets run through Farsight's GM character in game: <code>farsight reset cooldowns|lockouts|respawn</code>.</p></div>
  </div>`;
  const loadSnaps = async () => {
    try {
      const d = await api("/api/dev/snapshots");
      $("snaps").innerHTML = d.snapshots.length ? `<table class="kv">${d.snapshots.map((s) => `<tr><td><b>${esc(s.name)}</b>${s.auto ? " <span class='muted'>(auto)</span>" : ""}<br><span class="muted small">${new Date(s.created * 1000).toLocaleString()} · ${s.characters} chars · ${(s.size / 1048576).toFixed(1)} MB · ${esc(s.by)}</span>${s.note ? `<br>${esc(s.note)}` : ""}</td>
        <td><button data-restore="${esc(s.name)}">Restore</button> <button data-del="${esc(s.name)}">Delete</button></td></tr>`).join("")}</table>` : "No snapshots yet.";
      for (const b of $("snaps").querySelectorAll("[data-restore]")) b.onclick = async () => {
        if (!confirm(`Restore "${b.dataset.restore}"?\n\nThis stops the DEV worldserver, replaces every DEV character, and starts it again. The current state is saved first.`)) return;
        b.disabled = true; b.textContent = "Restoring…";
        try { const r = await api(`/api/dev/snapshots/${enc(b.dataset.restore)}/restore`, { method: "POST", body: { confirm: true } }); alert(r.steps.join("\n")); }
        catch (e) { alert(e.message); }
        loadSnaps();
      };
      for (const b of $("snaps").querySelectorAll("[data-del]")) b.onclick = async () => {
        if (!confirm(`Delete snapshot "${b.dataset.del}"?`)) return;
        try { await api(`/api/dev/snapshots/${enc(b.dataset.del)}`, { method: "DELETE" }); } catch (e) { alert(e.message); }
        loadSnaps();
      };
    } catch (e) { $("snaps").innerHTML = fail(e); }
  };
  $("snapF").onsubmit = async (e) => {
    e.preventDefault();
    const b = Object.fromEntries(new FormData(e.target));
    try { await api("/api/dev/snapshots", { method: "POST", body: b }); e.target.reset(); } catch (err) { alert(err.message); }
    loadSnaps();
  };
  $("tcF").onsubmit = async (e) => {
    e.preventDefault();
    const b = Object.fromEntries([...new FormData(e.target)].filter(([, v]) => v !== ""));
    if (!confirm(`Prepare ${b.name} on DEV? This sends GM commands (level, mail, gold).`)) return;
    $("tcOut").innerHTML = `<p class="muted">Working…</p>`;
    try {
      const r = await api("/api/dev/testchar", { method: "POST", body: b });
      $("tcOut").innerHTML = `<p class="${r.ok ? "good" : "bad"}">${r.ok ? "Done" : "Some steps failed"} · ${esc(r.note)}</p>` +
        (r.gear ? `<table class="kv">${Object.entries(r.gear.items).map(([s, v]) => `<tr><td>${esc(s)}</td><td>${v ? `${esc(v.name)} <span class="muted">${v.item_level}</span>` : `<span class="bad">nothing found</span>`}</td></tr>`).join("")}</table>` : "") +
        r.steps.map((s) => `<div class="out">${esc(s.command)}\n${esc(s.output || s.error || "")}</div>`).join("");
    } catch (err) { $("tcOut").innerHTML = fail(err); }
  };
  $("revF").onsubmit = async (e) => {
    e.preventDefault();
    try { const r = await api(`/api/dev/revive/${enc(new FormData(e.target).get("name"))}`, { method: "POST" }); $("revOut").innerHTML = entry({ ...r, at: Date.now() }); }
    catch (err) { $("revOut").innerHTML = fail(err); }
  };
  const loadEvents = async () => {
    try {
      const d = await api("/api/dev/game-events");
      const list = d.events.filter((x) => x.name).sort((a, b) => (b.active - a.active) || (a.id - b.id));
      $("evs").innerHTML = `<input id="evq" placeholder="filter…"><table class="kv" id="evt">${list.map((x) => `<tr data-n="${esc(x.name.toLowerCase())}"><td>${x.id} ${esc(x.name)}</td><td>${x.active ? `<span class="good">active</span> <button data-ev="${x.id}" data-act="stop">Stop</button>` : `<button data-ev="${x.id}" data-act="start">Start</button>`}</td></tr>`).join("")}</table>`;
      $("evq").oninput = () => { const f = $("evq").value.toLowerCase(); for (const tr of $("evt").rows) tr.hidden = f && !tr.dataset.n.includes(f); };
      for (const b of $("evs").querySelectorAll("[data-ev]")) b.onclick = async () => {
        try { const r = await api(`/api/dev/game-events/${b.dataset.ev}/${b.dataset.act}`, { method: "POST" }); if (!r.ok) alert(r.error || r.output); } catch (e) { alert(e.message); }
        loadEvents();
      };
    } catch (e) { $("evs").innerHTML = fail(e); }
  };
  loadSnaps(); loadEvents();
}

// ---------------- data checks (Phase 6) ----------------
const SEV = { error: "bad", warn: "warn", info: "muted" };
const cellVal = (v) => v && typeof v === "object" ? esc(JSON.stringify(v)) : esc(v);
const mapLink = (m, x, y) => `<a href="/map?realm=${enc(S.realm)}&map=${m}&x=${Math.round(x)}&y=${Math.round(y)}&zoom=7" target="_blank">map</a>`;

function sampleTable(rows) {
  if (!rows || !rows.length) return `<p class="muted">No rows.</p>`;
  const keys = [...new Set(rows.flatMap((r) => Object.keys(r)))];
  return `<div class="scroll"><table class="grid"><tr>${keys.map((k) => `<th>${esc(k)}</th>`).join("")}</tr>
    ${rows.map((r) => `<tr class="${r.live === false ? "muted" : ""}">${keys.map((k) => `<td>${cellVal(r[k])}</td>`).join("")}</tr>`).join("")}</table></div>`;
}

async function dataPage() {
  view.innerHTML = `<h1>Data checks <span class="muted small">${esc(S.realm)}</span></h1>
    <p class="muted">The world DB checked against the client's own files (display ids, spells, maps, factions, items,
      quest POIs, area triggers), plus duplicate spawns and spawn density. Read-only. <b>Live</b> = rows that matter in
      game now (the creature or object is spawned, the quest can be started).</p>
    <div class="card"><div class="row"><h2>Cross-checks</h2><span class="spacer"></span><button id="dcRun">Run checks now</button></div><div id="dc"><p class="muted">Loading…</p></div></div>
    <div class="card"><div class="row"><h2>Duplicate &amp; stacked spawns</h2><span class="spacer"></span>
      <select id="stKind"><option>creature</option><option>gameobject</option></select>
      <input id="stMap" placeholder="map id (all)" size="10"><button id="stGo">Find</button></div><div id="st"></div></div>
    <div class="card"><div class="row"><h2>Spawn density</h2><span class="spacer"></span>
      <input id="dnZone" placeholder="zone name or area id (empty: every map)" size="30">
      <select id="dnKind"><option>creature</option><option>gameobject</option></select>
      <input id="dnCell" value="50" size="4" title="cell size in yards"><button id="dnGo">Show</button></div><div id="dn"></div></div>`;
  const showReport = (rep) => {
    const ch = (rep.changes || {}).by_check || {};
    $("dc").innerHTML = `<p>Last run ${when(rep.t)} by ${esc(rep.by || "?")} in ${rep.seconds} s ·
        <span class="bad">${rep.totals.error} errors</span> (${rep.totals_live ? rep.totals_live.error : "?"} live) ·
        <span class="warn">${rep.totals.warn} warnings</span> · ${rep.totals.info} info
        ${rep.changes ? ` · changes since ${when(rep.changes.since)}: ${Object.entries(ch).map(([k, v]) => `${esc(k)} ${v > 0 ? "+" : ""}${v}`).join(", ") || "none"}` : ""}</p>
      <table class="grid"><tr><th></th><th>Check</th><th>Rows</th><th>Live</th><th>Change</th><th>Where</th></tr>
      ${rep.checks.map((c) => `<tr class="${c.count ? "" : "muted"}"><td class="${SEV[c.severity]}">${esc(c.severity)}</td>
        <td>${c.count ? `<a href="#" data-check="${esc(c.id)}">${esc(c.title)}</a>` : esc(c.title)}<div class="muted small">${esc(c.id)} · ${esc(c.why)}</div></td>
        <td>${c.count}</td><td>${c.live ?? ""}</td><td>${ch[c.id] ? (ch[c.id] > 0 ? "+" : "") + ch[c.id] : ""}</td><td class="small">${esc(c.table)}</td></tr>
        <tr hidden id="cx-${esc(c.id)}"><td></td><td colspan="5"></td></tr>`).join("")}</table>`;
    for (const a of $("dc").querySelectorAll("[data-check]")) a.onclick = async (e) => {
      e.preventDefault();
      const row = $("cx-" + a.dataset.check);
      if (!row.hidden) { row.hidden = true; return; }
      row.hidden = false; row.cells[1].innerHTML = `<p class="muted">Loading…</p>`;
      try {
        const c = await api(`/api/${S.realm}/datacheck?check=${enc(a.dataset.check)}`);
        row.cells[1].innerHTML = (c.patterns ? `<p><b>Most common</b>: ${c.patterns.slice(0, 10).map((p) => `${esc(p.what)} (${p.count})`).join(" · ")}</p>` : "")
          + `<p class="muted small">First ${c.samples.length} of ${c.count} (live first) · CLI: <code>farsight datacheck --realm ${esc(S.realm)} --check ${esc(c.id)}</code></p>` + sampleTable(c.samples);
      } catch (err) { row.cells[1].innerHTML = fail(err); }
    };
  };
  const load = async () => {
    try { showReport(await api(`/api/${S.realm}/datacheck?samples=0`)); }
    catch (e) { $("dc").innerHTML = `<p class="muted">${esc(e.message)}</p>`; }
  };
  $("dcRun").onclick = async () => {
    $("dcRun").disabled = true; $("dc").innerHTML = `<p class="muted">Running (about 15 s)…</p>`;
    try { showReport(await api(`/api/${S.realm}/datacheck/run?samples=0`, { method: "POST" })); }
    catch (e) { $("dc").innerHTML = fail(e); }
    $("dcRun").disabled = false;
  };
  $("stGo").onclick = async () => {
    $("st").innerHTML = `<p class="muted">Scanning…</p>`;
    const m = $("stMap").value.trim();
    try {
      const d = await api(`/api/${S.realm}/spawns/stacked?kind=${$("stKind").value}${m ? "&map=" + enc(m) : ""}&limit=100`);
      const du = d.duplicates;
      const grp = (g) => `<tr class="${g.all_pooled_or_event || g.all_triggers ? "muted" : ""}"><td>${g.count}</td>
        <td>${esc(g.spawns[0].name)} <span class="muted">${[...new Set(g.spawns.map((s) => s.entry))].slice(0, 4).join(", ")}</span></td>
        <td>${esc(g.zone || "")} <span class="muted small">map ${g.map} (${g.x}, ${g.y}, ${g.z}) phase ${g.phase}</span> ${mapLink(g.map, g.x, g.y)}</td>
        <td class="small">${g.all_triggers ? "triggers " : ""}${g.all_pooled_or_event ? "pool/holiday " : ""}</td>
        <td class="small">${g.spawns.slice(0, 5).map((s) => s.guid).join(", ")}${g.count > 5 ? "…" : ""}</td></tr>`;
      $("st").innerHTML = `<p>${d.spawns_checked} spawns checked · <b>${du.real_groups}</b> duplicate groups that matter
          (<b>${du.extra_spawns}</b> extra spawns) · ${du.trigger_groups} of invisible triggers · ${du.pool_or_event_groups} pool/holiday ·
          ${d.stacked.groups} spots with different creatures stacked within ${d.stack_radius} yd</p>
        <h3>Duplicates (same entry within ${d.radius} yd)</h3>
        <table class="grid"><tr><th>×</th><th>What</th><th>Where</th><th></th><th>Spawn guids</th></tr>${du.list.slice(0, 100).map(grp).join("")}</table>
        <h3>Stacked (different entries)</h3>
        <table class="grid"><tr><th>×</th><th>What</th><th>Where</th><th></th><th>Spawn guids</th></tr>${d.stacked.list.slice(0, 50).map(grp).join("")}</table>`;
    } catch (e) { $("st").innerHTML = fail(e); }
  };
  $("dnGo").onclick = async () => {
    $("dn").innerHTML = `<p class="muted">Counting…</p>`;
    const z = $("dnZone").value.trim(), kind = $("dnKind").value, cell = +$("dnCell").value || 50;
    try {
      if (!z) {
        const d = await api(`/api/${S.realm}/density/hotspots?kind=${kind}&cell=${cell}&limit=50`);
        $("dn").innerHTML = `<p>${d.hotspots} cells with at least ${d.min_count} normal spawns per ${d.cell} yards (no triggers, holiday or pool spawns).</p>
          <table class="grid"><tr><th>Normal</th><th>All</th><th>Where</th><th>Mostly</th></tr>${d.list.map((c) => `<tr><td>${c.normal}</td><td>${c.count}</td>
            <td>${esc(c.zone || "")} <span class="muted small">map ${c.map} ${esc(c.map_type || "")} (${c.x}, ${c.y})</span> ${mapLink(c.map, c.x, c.y)}</td>
            <td>${c.top.map((t) => `${esc(t.name)} ×${t.count}`).join(", ")}</td></tr>`).join("")}</table>`;
        return;
      }
      const d = await api(`/api/${S.realm}/density?zone=${enc(z)}&kind=${kind}&cell=${cell}&top=40&grid=none`);
      $("dn").innerHTML = `<p><b>${esc(d.zone ? d.zone.name : d.map_name)}</b> · ${d.spawns} spawns in ${d.cells} cells of ${d.cell} yd ·
          median ${d.median} normal per cell · flagged at ${d.threshold} · <b>${d.flagged}</b> flagged</p>
        <table class="grid"><tr><th>Normal</th><th>All</th><th>Triggers</th><th>Holiday</th><th>Pool</th><th>Where</th><th>Mostly</th></tr>
        ${d.top.map((c) => `<tr class="${c.flagged ? "" : "muted"}"><td>${c.flagged ? `<b class="bad">${c.normal}</b>` : c.normal}</td><td>${c.count}</td>
          <td>${c.triggers}</td><td>${c.event}</td><td>${c.pooled}</td><td>(${c.x}, ${c.y}) ${mapLink(d.map, c.x, c.y)}</td>
          <td>${c.top.map((t) => `${esc(t.name)} ×${t.count}`).join(", ")}</td></tr>`).join("")}</table>`;
    } catch (e) { $("dn").innerHTML = fail(e); }
  };
  load();
}

// ---------------- log ----------------
async function logPage() {
  const d = await api(`/api/commands/log?realm=${enc(S.realm)}&limit=100`);
  view.innerHTML = `<h1>Command log <span class="muted small">${esc(S.realm)}</span></h1>
    ${d.commands.map((c) => `<div class="entry"><div class="meta">${c.ok ? `<span class="good">ok</span>` : c.refused ? `<span class="bad">refused</span>` : c.needs_confirm ? `<span class="warn">asked to confirm</span>` : `<span class="bad">error</span>`}
      · <code>${esc(c.command)}</code> · ${esc(c.actor)} · ${esc(c.source)} · ${when(c.t)}</div>${c.error ? `<div class="bad">${esc(c.error)}</div>` : ""}${c.output ? `<div class="out">${esc(c.output)}</div>` : ""}</div>`).join("") || `<p class="muted">Nothing yet.</p>`}`;
}

// ---------------- tests (Phase 8) ----------------
const ST = { pass: "good", fail: "bad", error: "bad", running: "warn", queued: "muted" };
const badge = (s) => `<span class="${ST[s] || ""}">${esc(s)}</span>`;
const rev = (r) => r ? `<code>${esc(String(r).slice(0, 10))}</code>` : "–";

async function testsPage(qs) {
  const tab = qs.get("tab") || "runs";
  const tabs = [["runs", "Runs"], ["sweeps", "Sweeps"], ["builds", "Builds"], ["coverage", "Coverage"], ["issues", "Known issues"], ["feedback", "Player feedback"]];
  const head = `<h1>Tests <span class="muted small">DEV realm</span></h1><div class="chips">${tabs.map(([k, n]) =>
    `<a class="chip" ${k === tab ? 'style="border-color:var(--accent)"' : ""} href="#/tests?tab=${k}">${n}</a>`).join("")}</div>`;
  view.innerHTML = head + `<div id="tv" class="muted">Loading…</div>`;
  const tv = $("tv");
  if (qs.get("run")) return runView(tv, +qs.get("run"));
  if (tab === "runs") {
    const [sc, rs] = await Promise.all([api("/api/tests/scenarios"), api("/api/tests/runs?limit=60" + (qs.get("sweep") ? "&sweep=" + enc(qs.get("sweep")) : ""))]);
    tv.innerHTML = `<div class="grid2"><div class="card"><h3>Scenarios</h3><table class="grid">${sc.scenarios.map((s) => s.error
      ? `<tr><td>${esc(s.file)}</td><td class="bad">${esc(s.error)}</td><td></td></tr>`
      : `<tr><td><b>${esc(s.name)}</b><div class="muted small">${esc(s.description)}</div></td><td class="small">${s.tags.map(esc).join(", ")}</td>
         <td><button data-run="${esc(s.name)}">Run</button></td></tr>`).join("")}</table></div>
      <div class="card"><h3>Recent runs ${rs.current ? `<span class="warn small">running: ${esc(rs.current.scenario)} step ${esc(rs.current.step)}</span>` : ""}</h3>
      <div class="scroll"><table class="grid"><tr><th>#</th><th>scenario</th><th>result</th><th>build</th><th>when</th></tr>${rs.runs.map((r) =>
        `<tr><td><a href="#/tests?run=${r.id}">${r.id}</a></td><td>${esc(r.scenario)}${r.sweep ? ` <span class="muted small">sweep ${r.sweep}</span>` : ""}</td>
         <td>${badge(r.status)}${r.error ? `<div class="small muted">${esc(r.error).slice(0, 140)}</div>` : ""}</td><td>${rev(r.rev)}</td><td class="small">${when(r.t_start)}</td></tr>`).join("")}</table></div></div></div>`;
    for (const b of tv.querySelectorAll("[data-run]")) b.onclick = async () => {
      b.disabled = true;
      try { const r = await api(`/api/dev/tests/run`, { method: "POST", body: { scenario: b.dataset.run } }); location.hash = `#/tests?run=${r.run}`; }
      catch (e) { alert(e.message); b.disabled = false; }
    };
  } else if (tab === "sweeps") {
    const d = await api("/api/tests/sweeps");
    tv.innerHTML = `<div class="card"><p class="small muted">Nightly: ${d.schedule.time ? esc(d.schedule.time) : "off"}; baseline snapshot: ${esc(d.schedule.baseline || "none")}${d.schedule.tags.length ? "; tags " + d.schedule.tags.map(esc).join(", ") : ""}. Start one with <code>farsight test sweep --confirm</code>.</p>
      <table class="grid"><tr><th>#</th><th>status</th><th>build</th><th>results</th><th>started</th><th>notes</th></tr>${d.sweeps.map((s) =>
      `<tr><td><a href="#/tests?tab=runs&sweep=${s.id}">${s.id}</a></td><td>${badge(s.status)}</td><td>${rev(s.rev)}</td><td>${s.summary ? Object.entries(s.summary).map(([k, v]) => `${badge(k)} ${v}`).join(" · ") : "–"}</td>
       <td class="small">${when(s.t_start)}</td><td class="small muted">${(s.notes || []).map(esc).join("; ")}</td></tr>`).join("")}</table></div>`;
  } else if (tab === "builds") {
    const d = await api("/api/tests/builds");
    tv.innerHTML = `<div class="card"><form id="cmpF" class="inline"><input name="a" placeholder="older build" required><input name="b" placeholder="newer build" required><button>Compare</button></form><div id="cmpOut"></div>
      <table class="grid"><tr><th>build</th><th>branch</th><th>runs</th><th>pass</th><th>fail</th><th>error</th><th>last run</th></tr>${d.builds.map((b) =>
      `<tr><td>${rev(b.rev)}</td><td>${esc(b.branch)}</td><td>${b.runs}</td><td class="good">${b.pass}</td><td class="bad">${b.fail}</td><td class="bad">${b.error}</td><td class="small">${when(b.last_t)}</td></tr>`).join("")}</table></div>`;
    if (d.builds.length > 1) { const f = $("cmpF"); f.a.value = d.builds[1].rev.slice(0, 10); f.b.value = d.builds[0].rev.slice(0, 10); }
    $("cmpF").onsubmit = async (e) => {
      e.preventDefault();
      const f = new FormData(e.target);
      try {
        const c = await api(`/api/tests/compare?a=${enc(f.get("a"))}&b=${enc(f.get("b"))}`);
        $("cmpOut").innerHTML = `<p>${c.changed.length} changed, ${c.unchanged} unchanged.</p><table class="grid">${c.changed.map((x) =>
          `<tr><td>${esc(x.scenario)}</td><td class="${x.kind === "fixed" ? "good" : x.kind === "regressed" ? "bad" : "warn"}">${esc(x.kind)}</td><td>${badge(x.a)} → ${badge(x.b)}</td></tr>`).join("")}</table>
          <h3>Commits</h3><div class="out">${Array.isArray(c.commits) ? c.commits.map(esc).join("\n") || "none" : esc(c.commits.error)}</div>`;
      } catch (err) { $("cmpOut").innerHTML = fail(err); }
    };
  } else if (tab === "coverage") {
    const d = await api("/api/tests/coverage");
    tv.innerHTML = Object.entries(d.kinds).map(([k, v]) => `<div class="card"><h3>${esc(k)} <span class="muted small">${v.passing} of ${v.count} passing</span></h3>
      <table class="grid"><tr><th>id</th><th>last result</th><th>build</th><th>runs</th><th>when</th></tr>${v.items.map((r) =>
      `<tr><td>${r.ref}</td><td>${badge(r.last_status)}</td><td>${rev(r.last_rev)}</td><td>${r.runs}</td><td class="small">${when(r.last_t)}</td></tr>`).join("")}</table></div>`).join("") || `<p class="muted">No coverage yet: scenarios list what they cover under "covers".</p>`;
  } else if (tab === "issues") {
    const d = await api("/api/tests/issues?status=all");
    const gh = d.github.repo ? `GitHub: ${esc(d.github.repo)} (${d.github.token ? "token set" : "<span class='bad'>no token</span>"}), opened after ${d.github.min_failures} failures, label ${esc(d.github.label)}` : "GitHub: off";
    tv.innerHTML = `<div class="card"><p class="small muted">${gh}</p><table class="grid"><tr><th>#</th><th>status</th><th>title</th><th>count</th><th>builds</th><th>GitHub</th></tr>${d.issues.map((i) =>
      `<tr><td>${i.id}</td><td>${esc(i.status)}</td><td>${esc(i.title)}${i.github_error ? `<div class="bad small">${esc(i.github_error)}</div>` : ""}</td><td>${i.count}</td>
       <td class="small">${rev(i.first_rev)} → ${rev(i.last_rev)}</td><td>${i.github ? `<a href="https://github.com/${esc(d.github.repo)}/issues/${i.github}" target="_blank" rel="noopener">#${i.github}</a>` : "–"}</td></tr>`).join("")}</table></div>`;
  } else if (tab === "feedback") {
    const d = await api("/api/feedback?days=30");
    const tbl = (rows, cols) => `<div class="scroll"><table class="grid"><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr>${rows.map((r) =>
      `<tr>${cols.map((c) => `<td class="small">${/_at$|_seen$/.test(c) && r[c] ? when(r[c] * 1000) : esc(r[c])}</td>`).join("")}</tr>`).join("")}</table></div>`;
    const shots = (r) => (r.screenshots || []).map((a) => `<a href="/api/feedback/screenshots/${a.id}" target="_blank" rel="noopener"><img class="shot" loading="lazy" src="/api/feedback/screenshots/${a.id}" alt="${esc(a.file_name)}"></a>`).join("");
    const logs = (g) => (g.crashes || []).map((c) => `<button class="chip" data-crash="${c.id}">${when(c.crashed_at * 1000)}</button>`).join(" ");
    tv.innerHTML = `<div class="card"><h3>Bug reports (30 days)</h3><div class="scroll"><table class="grid"><tr><th>id</th><th>realm</th><th>sent</th><th>character</th><th>category</th><th>description</th><th>status</th><th>GitHub</th><th>screenshots</th></tr>${d.bug_reports.map((r) =>
      `<tr><td>${r.id}</td><td>${esc(r.realm)}</td><td class="small">${when(r.created_at * 1000)}</td><td>${esc(r.character_name)}</td><td>${esc(r.category)}</td><td class="small">${esc(r.description)}</td><td>${esc(r.status)}</td><td>${r.github_issue ? "#" + r.github_issue : "–"}</td><td>${shots(r)}</td></tr>`).join("")}</table></div></div>
      <div class="card"><h3>Crash groups</h3><div class="scroll"><table class="grid"><tr><th>id</th><th>title</th><th>build</th><th>last seen</th><th>count</th><th>accounts</th><th>GitHub</th><th>logs</th></tr>${d.crash_groups.map((g) =>
      `<tr><td>${g.id}</td><td class="small">${esc(g.title)}</td><td>${esc(g.build)}</td><td class="small">${when(g.last_seen * 1000)}</td><td>${g.occurrences}</td><td>${g.accounts}</td><td>${g.github_issue ? "#" + g.github_issue : "–"}</td><td>${logs(g)}</td></tr>`).join("")}</table></div>
      <div id="crashlog"></div></div>
      <div class="card"><h3>Lua error groups (30 days)</h3>${tbl(d.lua_error_groups, ["id", "message", "file", "line", "last_seen", "occurrences", "accounts", "github_issue"])}</div>`;
    tv.querySelectorAll("[data-crash]").forEach((b) => b.onclick = async () => {
      const box = tv.querySelector("#crashlog");
      try {
        const c = await api(`/api/feedback/crashes/${b.dataset.crash}`);
        box.innerHTML = `<h3>Crash ${c.id}: ${esc(c.file_name)}</h3><p class="small muted">${esc(c.title)} · build ${esc(c.build)} · ${c.size} bytes${c.truncated ? " (first 200 KB)" : ""}</p><div class="out">${esc(c.text)}</div>`;
      } catch (e) { box.innerHTML = fail(e); }
    });
  }
}

async function runView(tv, id) {
  const r = await api(`/api/tests/runs/${id}`);
  const c = r.combat;
  tv.innerHTML = `<div class="card"><h3>Run ${r.id}: ${esc(r.scenario)} ${badge(r.status)}</h3>
    <p class="small muted">build ${rev(r.rev)} (${esc(r.branch)}) · ${when(r.t_start)} · ${r.seconds ?? "…"} s · by ${esc(r.actor)}${r.issue ? ` · known issue ${r.issue}` : ""}</p>
    ${r.error ? `<p class="bad">${esc(r.error)}</p>` : ""}
    <table class="grid"><tr><th>#</th><th>step</th><th>ok</th><th>ms</th><th>result</th></tr>${r.steps.map((s) =>
      `<tr><td>${s.i}</td><td>${esc(s.do)}</td><td>${s.ok ? "<span class='good'>ok</span>" : "<span class='bad'>no</span>"}</td><td>${s.ms}</td>
       <td class="small">${s.error ? `<span class="bad">${esc(s.error)}</span> ` : ""}<code>${esc(JSON.stringify(s.result ?? "")).slice(0, 300)}</code></td></tr>`).join("")}</table>
    ${r.logs.length ? `<h3>Realm errors during the run</h3><div class="out">${r.logs.map(esc).join("\n")}</div>` : ""}
    ${c && c.characters ? `<h3>Combat</h3>${c.characters.map((a) => `<p><b>${esc(a.name)}</b>: ${a.dps ?? "–"} DPS, ${a.hps ?? "–"} HPS, ${a.damage_taken} taken, crit ${a.crit_pct ?? "–"}%, deaths ${a.deaths}</p>
      <table class="grid"><tr><th>spell</th><th>kind</th><th>hits</th><th>crit %</th><th>amount</th><th>share</th></tr>${a.spells.map((s) =>
      `<tr><td>${esc(s.name)}${s.pet ? " (pet)" : ""}</td><td>${esc(s.kind)}</td><td>${s.hits}</td><td>${s.crit_pct ?? "–"}</td><td>${s.amount}</td><td>${s.share_pct ?? "–"}%</td></tr>`).join("")}</table>`).join("")}` : ""}
  </div>`;
  if (r.status === "running" || r.status === "queued") setTimeout(() => { if (location.hash.includes(`run=${id}`)) runView(tv, id); }, 2000);
}

// ---------------- router ----------------
async function route() {
  const [path, query] = location.hash.slice(1).split("?");
  const qs = new URLSearchParams(query || "");
  const page = (path || "/").split("/")[1] || "";
  for (const a of document.querySelectorAll("[data-nav]")) a.classList.toggle("on", a.dataset.nav === (page || "cmd"));
  try {
    if (page === "why") await whyPage(qs);
    else if (page === "dev") await devPage();
    else if (page === "log") await logPage();
    else if (page === "data") await dataPage();
    else if (page === "tests") await testsPage(qs);
    else await cmdPage();
  } catch (e) { view.innerHTML = fail(e); }
}

(async function init() {
  const me = await api("/api/me");
  if (me.role !== "admin") { location.href = "/armory"; return; }
  S.me = me;
  if (!me.realms.includes(S.realm)) S.realm = me.realms[0];
  const rs = $("realmSel");
  rs.innerHTML = me.realms.map((r) => `<option ${r === S.realm ? "selected" : ""}>${esc(r)}</option>`).join("");
  rs.onchange = () => { S.realm = rs.value; localStorage.setItem("farsight.console.realm", S.realm); route(); };
  addEventListener("hashchange", route);
  route();
})();
