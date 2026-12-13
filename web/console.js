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
    <div class="card"><h3>Test character</h3><p class="muted small">An existing DEV character: set its level, mail it a gear set (best Pawn score for its spec at that item level) and gold. Creating characters comes with the headless client.</p>
      <form id="tcF" class="inline"><input name="name" placeholder="character" required><input name="level" type="number" min="1" max="90" placeholder="level">
        <input name="ilvl" type="number" min="1" max="600" placeholder="gear ilvl"><input name="spec" type="number" placeholder="spec id"><input name="gold" type="number" min="0" placeholder="gold"><button>Prepare</button></form>
      <div id="tcOut"></div></div>
    <div class="card"><h3>Game events</h3><div id="evs" class="muted">Loading…</div></div>
    <div class="card"><h3>Revive</h3><form id="revF" class="inline"><input name="name" placeholder="character" required><button>Revive</button></form><div id="revOut"></div>
      <p class="muted small">Cooldown, instance lockout and respawn resets need a player selected in game, so the console can't do them; they need a small DEV-only server module (not built yet).</p></div>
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

// ---------------- log ----------------
async function logPage() {
  const d = await api(`/api/commands/log?realm=${enc(S.realm)}&limit=100`);
  view.innerHTML = `<h1>Command log <span class="muted small">${esc(S.realm)}</span></h1>
    ${d.commands.map((c) => `<div class="entry"><div class="meta">${c.ok ? `<span class="good">ok</span>` : c.refused ? `<span class="bad">refused</span>` : c.needs_confirm ? `<span class="warn">asked to confirm</span>` : `<span class="bad">error</span>`}
      · <code>${esc(c.command)}</code> · ${esc(c.actor)} · ${esc(c.source)} · ${when(c.t)}</div>${c.error ? `<div class="bad">${esc(c.error)}</div>` : ""}${c.output ? `<div class="out">${esc(c.output)}</div>` : ""}</div>`).join("") || `<p class="muted">Nothing yet.</p>`}`;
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
