/* Farsight Armory: characters, guilds, Auction House, calendar, talent calculator, realm status.
   Plain JS, hash routes. Every value from the server is escaped before it goes into the page. */
"use strict";

const $ = (id) => document.getElementById(id);
const view = $("view");
const S = { me: null, realm: "stable", items: {}, compare: null };

const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const enc = encodeURIComponent;
const QUAL = { poor: 0, common: 1, uncommon: 2, rare: 3, epic: 4, legendary: 5, artifact: 6, heirloom: 7 };
const qcls = (q) => "q" + (typeof q === "number" ? q : (QUAL[q] ?? 1));
const icon = (name, cls = "") => `<img class="ic ${cls}" loading="lazy" alt="" src="/icons/${enc(name || "inv_misc_questionmark")}.webp">`;
const when = (unix) => unix ? new Date(unix * 1000).toLocaleString() : "–";
const day = (unix) => unix ? new Date(unix * 1000).toLocaleDateString() : "–";
const ago = (unix) => {
  if (!unix) return "–";
  const s = Date.now() / 1000 - unix;
  if (s < 3600) return Math.max(1, Math.round(s / 60)) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago";
  return Math.round(s / 86400) + " days ago";
};
const dur = (s) => { const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600); return d ? `${d}d ${h}h` : `${h}h ${Math.floor((s % 3600) / 60)}m`; };
function money(c) {
  if (c == null) return "–";
  const g = Math.floor(c / 10000), s = Math.floor((c % 10000) / 100), cu = c % 100;
  return `<span class="money">${g ? `<span class="g">${g.toLocaleString()}g</span> ` : ""}${g || s ? `<span class="s">${s}s</span> ` : ""}<span class="c">${cu}c</span></span>`;
}
const charLink = (realm, c) => `<a class="c${c.class_id || ""}" href="#/char/${enc(realm)}/${enc(c.name)}">${esc(c.name)}</a>`;

async function api(path) {
  const r = await fetch(path, { credentials: "same-origin" });
  if (r.status === 401) { location.href = "/login?next=" + enc("/armory" + location.hash); throw new Error("signed out"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
async function post(path, body) {
  const r = await fetch(path, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}) });
  if (r.status === 401) { location.href = "/login?next=" + enc("/armory" + location.hash); throw new Error("signed out"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || j.detail || r.statusText);
  return j;
}
function fail(e) { view.innerHTML = `<div class="card"><b>Couldn't load this.</b><p class="muted">${esc(e.message)}</p></div>`; }

// ---------------- tooltips ----------------
const tip = $("tip");
const SLOT_OF_INV = { 1: ["head"], 2: ["neck"], 3: ["shoulder"], 4: ["shirt"], 5: ["chest"], 20: ["chest"], 6: ["waist"], 7: ["legs"],
  8: ["feet"], 9: ["wrist"], 10: ["hands"], 11: ["finger1", "finger2"], 12: ["trinket1", "trinket2"], 16: ["back"],
  13: ["main_hand", "off_hand"], 17: ["main_hand"], 21: ["main_hand"], 14: ["off_hand"], 22: ["off_hand"], 23: ["off_hand"],
  15: ["main_hand"], 26: ["main_hand"], 19: ["tabard"] };

function itemTip(it, extra) {
  if (!it) return "";
  const lines = [`<div class="n ${qcls(it.quality)}">${esc(it.name || "Item " + it.id)}</div>`];
  if (it.item_level) lines.push(`<div class="y">Item Level ${it.item_level}</div>`);
  if (it.bonding) lines.push(`<div>${esc(it.bonding)}</div>`);
  if (it.unique) lines.push(`<div>Unique</div>`);
  if (it.slot || it.subclass_name) lines.push(`<div class="row" style="justify-content:space-between"><span>${esc(it.slot || "")}</span><span>${esc(it.class === 2 || it.class === 4 ? it.subclass_name || "" : "")}</span></div>`);
  if (it.speed) lines.push(`<div class="muted">Speed ${it.speed.toFixed(2)}</div>`);
  for (const s of it.stats || []) lines.push(`<div class="${s.primary ? "" : "g"}">+${s.value.toLocaleString()} ${esc(s.name)}</div>`);
  if (extra?.enchant) lines.push(`<div class="g">${esc(extra.enchant)}</div>`);
  for (const g of extra?.gems || []) lines.push(`<div>◆ ${esc(g)}</div>`);
  if (!extra?.gems?.length) for (const s of it.sockets || []) lines.push(`<div class="muted">◇ ${esc(s)} Socket</div>`);
  if (it.socket_bonus) lines.push(`<div class="muted">Socket Bonus: ${esc(it.socket_bonus)}</div>`);
  if (extra?.reforge) lines.push(`<div class="muted">Reforged (${esc(extra.reforge.from)} → ${esc(extra.reforge.to)})</div>`);
  if (it.durability) lines.push(`<div>Durability ${it.durability} / ${it.durability}</div>`);
  if (it.required_level > 1) lines.push(`<div>Requires Level ${it.required_level}</div>`);
  for (const sp of it.spells || []) if (sp.text) lines.push(`<div class="g">${esc({ use: "Use", equip: "Equip", chance_on_hit: "Chance on hit" }[sp.trigger] || "")}${sp.trigger ? ": " : ""}${esc(sp.text.replace(/\$\w+/g, "X"))}</div>`);
  if (it.set) lines.push(`<div class="y">${esc(it.set.name || "Item set")}</div>`);
  if (it.description) lines.push(`<div class="y">"${esc(it.description)}"</div>`);
  if (extra?.transmog) lines.push(`<div class="muted">Transmogrified to: ${esc(extra.transmog)}</div>`);
  if (it.sell_price) lines.push(`<div class="muted small">Sell Price: ${money(it.sell_price)}</div>`);
  if (extra?.compare) lines.push(compareBlock(it, extra));
  return lines.join("");
}

function compareBlock(it, extra) {
  const c = S.compare;
  if (!c || !SLOT_OF_INV[it.inventory_type]) return "";
  const pl = pawnLine(extra?.pawn, extra?.pawnInfo);
  const slots = SLOT_OF_INV[it.inventory_type];
  const eq = (c.gear || []).find((g) => slots.includes(g.slot));
  if (!eq) return `<div class="cmp"><div class="muted">${esc(c.name)} has nothing in that slot.</div>${pl}</div>`;
  const sum = (x) => Object.fromEntries((x.stats || []).map((s) => [s.name, s.value]));
  const a = sum(it), b = sum(eq.item);
  const names = [...new Set([...Object.keys(a), ...Object.keys(b)])];
  const diff = names.map((n) => [n, (a[n] || 0) - (b[n] || 0)]).filter((d) => d[1]);
  const il = (it.item_level || 0) - (eq.item.item_level || 0);
  return `<div class="cmp"><div class="muted small">Compared with ${esc(c.name)}'s ${esc(eq.item.name)}</div>` + pl +
    (il ? `<div class="${il > 0 ? "g" : "r"}">${il > 0 ? "+" : ""}${il} item level</div>` : "") +
    diff.map(([n, d]) => `<div class="${d > 0 ? "g" : "r"}">${d > 0 ? "+" : ""}${d.toLocaleString()} ${esc(n)}</div>`).join("") +
    (diff.length || il ? "" : `<div class="muted">No stat change</div>`) + `</div>`;
}

const tipData = new Map();
let tipSeq = 0;
function tipAttr(html) { const k = "t" + (++tipSeq); tipData.set(k, html); return `data-tip="${k}"`; }
function showTip(el, x, y) {
  const v = tipData.get(el.dataset.tip);
  const html = typeof v === "function" ? v() : v;   // functions: built on hover (comparison data may load later)
  if (!html) return;
  tip.innerHTML = html;
  tip.hidden = false;
  const w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = Math.max(4, Math.min(x + 14, innerWidth - w - 6)) + "px";
  tip.style.top = Math.max(4, Math.min(y + 14, innerHeight - h - 6)) + "px";
}
document.addEventListener("mousemove", (e) => {
  const el = e.target.closest("[data-tip]");
  if (el) showTip(el, e.clientX, e.clientY); else tip.hidden = true;
});
document.addEventListener("click", (e) => {   // touch: tap shows the tooltip, tap elsewhere hides it
  const el = e.target.closest("[data-tip]");
  if (el && matchMedia("(hover: none)").matches && !e.target.closest("a")) { showTip(el, e.clientX, e.clientY); e.preventDefault(); }
  else if (!el) tip.hidden = true;
});

// ---------------- routing ----------------
function route() {
  tip.hidden = true;
  tipData.clear();
  const [path, query] = location.hash.replace(/^#/, "").split("?");
  const parts = path.split("/").filter(Boolean).map(decodeURIComponent);
  const qs = new URLSearchParams(query || "");
  for (const a of document.querySelectorAll("nav a[data-nav]")) a.classList.toggle("on", a.dataset.nav === (parts[0] || "home") || (a.dataset.nav === "home" && ["char", "search"].includes(parts[0])));
  const go = {
    "": home, search: () => search(qs.get("q") || ""), char: () => character(parts[1], parts[2], parts[3] || "profile"),
    guilds: () => guilds(qs.get("q") || ""), guild: () => guild(parts[1], parts[2]), ah: () => ah(qs),
    calendar: calendar, remote: () => remote(qs), talents: () => talents(parts[1], qs), realms: realms,
  }[parts[0] || ""] || home;
  window.scrollTo(0, 0);
  Promise.resolve(go()).catch(fail);
}

// ---------------- home / search ----------------
async function home() {
  const realm = S.realm;
  const mine = S.me.characters[realm] || [];
  const rs = await api("/api/realms");
  view.innerHTML = `
    <h1>Armory</h1><p class="muted">${S.me.role === "admin" ? "Admin: you see every realm." : "Realm: Stable."}</p>
    ${S.me.account ? `<h2>Your characters</h2>${mine.length ? charTable(realm, mine) : `<p class="muted">No characters on this realm.</p>`}` : ""}
    <h2>Realms</h2><div class="grid">${rs.realms.map(realmCard).join("")}</div>`;
}

function charTable(realm, rows) {
  return `<table><tr><th>Name</th><th class="num">Level</th><th class="hide-sm">Race</th><th>Class</th><th class="hide-sm">Guild</th><th></th></tr>` +
    rows.map((c) => `<tr><td>${charLink(realm, c)}</td><td class="num">${c.level}</td><td class="hide-sm">${esc(c.race)}</td>
      <td class="c${c.class_id}">${esc(c.class)}</td><td class="hide-sm">${c.guild ? `<a href="#/guild/${enc(realm)}/${enc(c.guild)}">${esc(c.guild)}</a>` : ""}</td>
      <td>${c.online ? `<span class="badge on">online</span>` : ""} ${c.bot ? `<span class="badge bot">bot</span>` : ""}</td></tr>`).join("") + `</table>`;
}

function realmCard(r) {
  return `<div class="card"><div class="row" style="justify-content:space-between"><b>${esc(r.name)}</b>
    <span class="badge ${r.online ? "on" : ""}">${r.online ? "online" : r.online === false ? "offline" : "?"}</span></div>
    <div class="muted small">Players online: ${r.online_players}${r.online_bots != null ? ` · bots: ${r.online_bots}` : ""}</div>
    <div class="muted small">Characters: ${r.characters}${r.uptime_s ? ` · up ${dur(r.uptime_s)}` : ""}</div></div>`;
}

async function search(q) {
  $("searchBox").value = q;
  if (q.length < 2) { view.innerHTML = `<p class="muted">Type at least 2 letters.</p>`; return; }
  const r = await api(`/api/${S.realm}/characters?q=${enc(q)}`);
  view.innerHTML = `<h1>Characters matching “${esc(q)}”</h1>${r.count ? charTable(S.realm, r.characters) : `<p class="muted">None found.</p>`}`;
}

// ---------------- character ----------------
const TABS = [["profile", "Profile"], ["talents", "Talents"], ["achievements", "Achievements"], ["statistics", "Statistics"], ["reputation", "Reputation"],
  ["collections", "Collections"], ["progression", "Raids & dungeons"], ["activity", "Activity"]];

async function character(realm, name, tab) {
  S.realm = realm; $("realmSel").value = realm;
  const { character: c } = await api(`/api/${enc(realm)}/character/${enc(name)}`);
  const base = `#/char/${enc(realm)}/${enc(c.name)}`;
  const head = `<div class="row wrap">${c.spec ? icon(c.spec.icon, "big") : ""}<div>
      <h1 class="c${c.class_id}">${esc(c.title || c.name)}</h1>
      <div class="muted">Level ${c.level} ${esc(c.race)} ${c.spec ? esc(c.spec.name) + " " : ""}<span class="c${c.class_id}">${esc(c.class)}</span>
      ${c.guild ? ` · <a href="#/guild/${enc(realm)}/${enc(c.guild.name)}">&lt;${esc(c.guild.name)}&gt;</a> ${esc(c.guild.rank || "")}` : ""}
      ${c.online ? ` <span class="badge on">online</span>` : ` · last seen ${ago(c.last_seen)}`} ${c.bot ? `<span class="badge bot">bot</span>` : ""}</div>
      <div class="muted small">Item level ${c.item_level} · ${c.achievement_points} achievement points · ${esc(c.zone?.name || "")}${c.money != null ? " · " + money(c.money) : ""}</div>
    </div><span class="spacer"></span>${S.me.characters[realm]?.some((x) => x.name === c.name) || S.me.role === "admin"
      ? `<button id="cmpBtn" title="Compare Auction House items with this character's gear">${S.compare?.name === c.name ? "Comparing ✓" : "Compare AH items with this character"}</button>` : ""}</div>
    <div class="tabs">${TABS.map(([k, n]) => `<a class="${k === tab ? "on" : ""}" href="${base}/${k}">${n}</a>`).join("")}</div><div id="tab"></div>`;
  view.innerHTML = head;
  const cmp = $("cmpBtn");
  if (cmp) cmp.onclick = () => { S.compare = { name: c.name, realm, gear: c.gear, class_id: c.class_id, class: c.class, level: c.level }; localStorage.setItem("farsight.compare", JSON.stringify({ name: c.name, realm })); cmp.textContent = "Comparing ✓"; };
  const t = $("tab");
  if (tab === "profile") return profileTab(t, c);
  if (tab === "talents") return talentsTab(t, c);
  if (tab === "reputation") return repTab(t, c);
  const data = await api(`/api/${enc(realm)}/character/${enc(c.name)}/${tab === "achievements" ? "achievements?incomplete=1" : tab}`);
  ({ achievements: achTab, statistics: statTab, collections: collTab, progression: progTab, activity: actTab }[tab] || (() => {}))(t, data, realm);
}

function profileTab(t, c) {
  const left = ["head", "neck", "shoulder", "back", "chest", "shirt", "tabard", "wrist"];
  const right = ["hands", "waist", "legs", "feet", "finger1", "finger2", "trinket1", "trinket2"];
  const weap = ["main_hand", "off_hand"];
  const bySlot = Object.fromEntries(c.gear.map((g) => [g.slot, g]));
  const cell = (s) => {
    const g = bySlot[s];
    if (!g) return `<div class="slot"><span class="ic" style="background:#111"></span><span class="muted small">${s.replace("_", " ")}</span></div>`;
    const it = g.item;
    return `<div class="slot" ${tipAttr(itemTip(it, g))}>${icon(it.icon)}<div><div class="${qcls(it.quality)}">${esc(it.name)}</div>
      <div class="meta">${it.item_level || ""} ${g.enchant ? "· " + esc(g.enchant) : ""}${g.gems.length ? ` · ${g.gems.length} gem${g.gems.length > 1 ? "s" : ""}` : ""}</div></div></div>`;
  };
  const st = c.stats;
  const stats = st ? [["Health", st.maxhealth], ["Strength", st.strength], ["Agility", st.agility], ["Stamina", st.stamina],
    ["Intellect", st.intellect], ["Spirit", st.spirit], ["Armor", st.armor], ["Attack power", st.attackPower],
    ["Spell power", st.spellPower], ["Crit", st.critPct?.toFixed(2) + "%"], ["Mastery", st.mastery], ["Dodge", st.dodgePct?.toFixed(2) + "%"],
    ["Parry", st.parryPct?.toFixed(2) + "%"], ["PvP resilience", st.resilience]] : [];
  t.innerHTML = `<div class="grid" style="grid-template-columns: 2fr 1fr">
    <div class="card"><div class="gear"><div>${left.map(cell).join("")}</div><div>${right.map(cell).join("")}</div></div>
      <div class="gear" style="margin-top:6px">${weap.map(cell).join("")}</div></div>
    <div>
      <div class="card m3dcard"><div id="m3d" class="m3d"><p class="muted small">Loading the 3D model…</p></div>
        <div class="muted small">Drag to turn, scroll to zoom.</div></div>
      <div class="card" style="margin-top:12px"><b>Stats</b> <span class="muted small">(saved at last logout)</span>
        ${stats.length ? `<table>${stats.map(([k, v]) => `<tr><td>${k}</td><td class="num">${esc(typeof v === "number" ? v.toLocaleString() : v)}</td></tr>`).join("")}</table>` : `<p class="muted">Not saved yet.</p>`}</div>
      <div class="card" style="margin-top:12px"><b>Professions</b>
        ${c.professions.length ? `<table>${c.professions.map((p) => `<tr><td>${esc(p.name)} <span class="muted small">${p.kind}</span></td><td class="num">${p.value} / ${p.max}</td></tr>`).join("")}</table>` : `<p class="muted">None.</p>`}</div>
      <div class="card" style="margin-top:12px"><b>Other</b><table>
        <tr><td>Played</td><td class="num">${dur(c.played_s || 0)}</td></tr>
        <tr><td>Honorable kills</td><td class="num">${c.honorable_kills}</td></tr>
        <tr><td>Titles</td><td class="num">${c.titles_known}</td></tr>
        <tr><td>Achievements</td><td class="num">${c.achievements_earned}</td></tr></table></div>
    </div></div>`;
  if (innerWidth < 700) t.firstElementChild.style.gridTemplateColumns = "1fr";
  model3d(S.realm, c.name);
}

async function model3d(realm, name) {
  const el = $("m3d");
  if (!el) return;
  try {
    const rec = await api(`/api/${enc(realm)}/character/${enc(name)}/model`);
    if (!rec.model) {
      el.innerHTML = `<p class="muted small">The 3D model is not converted yet${S.me.role === "admin" ? " (run data/extract_models.py on the PC with the client)" : ""}.</p>`;
      return;
    }
    await window.Farsight3D.mount(el, rec);
    if (rec.missing.length && S.me.role === "admin")
      el.insertAdjacentHTML("beforeend", `<p class="muted small">${rec.missing.length} file(s) not converted yet: run data/extract_models.py.</p>`);
  } catch (e) {
    el.innerHTML = `<p class="muted small">No 3D model: ${esc(e.message)}</p>`;
  }
}

function talentsTab(t, c) {
  t.innerHTML = c.talent_groups.map((g) => `<div class="card" style="margin-bottom:12px">
    <b>${g.active ? "Active" : "Second"} specialization</b>${g.active && c.spec ? ` · ${esc(c.spec.name)}` : ""}
    <table>${g.talents.map((x) => `<tr><td class="muted">Level ${[15, 30, 45, 60, 75, 90][x.tier]}</td><td>${icon(x.icon, "sm")} ${esc(x.name)}</td></tr>`).join("") || `<tr><td class="muted">No talents chosen.</td></tr>`}</table>
    <b>Glyphs</b><table>${g.glyphs.map((x) => `<tr ${tipAttr(`<div class="n">${esc(x.name)}</div><div class="muted">${esc(x.type)} glyph</div><div class="y">${esc((x.description || "").replace(/\$\w+/g, "X"))}</div>`)}><td>${icon(x.icon, "sm")} ${esc(x.name)}</td><td class="muted">${x.type}</td></tr>`).join("") || `<tr><td class="muted">No glyphs.</td></tr>`}</table>
    <a href="#/talents/${c.class_id}?${talentQuery(c, g)}">Open in the talent calculator</a></div>`).join("");
}
function talentQuery(c, g) {
  const tiers = [0, 0, 0, 0, 0, 0];
  for (const x of g.talents) tiers[x.tier] = x.column + 1;
  return `s=${c.spec?.id || ""}&t=${tiers.join("")}&g=${g.glyphs.map((x) => x.id).join(".")}`;
}

function repTab(t, c) {
  const groups = {};
  for (const r of c.reputations) (groups[r.parent || "Other"] ||= []).push(r);
  t.innerHTML = Object.entries(groups).map(([p, rs]) => `<h2>${esc(p)}</h2><table>${rs.map((r) => `<tr><td style="width:45%">${esc(r.name)}${r.at_war ? ` <span class="badge">at war</span>` : ""}</td>
    <td><div class="bar ${r.rank}"><i style="width:${Math.min(100, 100 * r.value / r.max)}%"></i><span>${r.rank} ${r.value}/${r.max}</span></div></td></tr>`).join("")}</table>`).join("")
    || `<p class="muted">No reputations yet.</p>`;
}

function achTab(t, d) {
  const prog = (d.in_progress || []).slice(0, 100);
  t.innerHTML = `<p><b>${d.points}</b> points · ${d.earned_count} earned</p>
    ${prog.length ? `<h2>In progress</h2><table>${prog.map((a) => `<tr><td>${esc(a.name)} <span class="muted small">${a.points} pts</span></td>
      <td class="small">${a.criteria.slice(0, 4).map((x) => `${esc(x.description || "criteria " + x.criteria)}: <b>${x.counter.toLocaleString()}</b>${x.needed ? " / " + x.needed.toLocaleString() : ""}`).join("<br>")}</td></tr>`).join("")}</table>` : ""}
    <h2>Earned</h2><table>${d.earned.slice(0, 500).map((a) => `<tr><td>${icon(a.icon, "sm")} ${esc(a.name)}</td><td class="muted small hide-sm">${esc(a.category || "")}</td><td class="num">${a.points}</td><td class="num muted">${day(a.date)}</td></tr>`).join("")}</table>`;
}

function collTab(t, d) {
  t.innerHTML = `<p class="muted">${d.counts.mounts} mounts · ${d.counts.battle_pets} battle pets · ${d.counts.titles} titles</p>
    <h2>Mounts</h2><div class="grid">${d.mounts.map((m) => `<div class="row">${icon(m.icon, "sm")} ${esc(m.name)}</div>`).join("") || `<span class="muted">None.</span>`}</div>
    <h2>Battle pets</h2><table>${d.battle_pets.map((p) => `<tr><td>${icon(p.icon, "sm")} <span class="${qcls(p.quality)}">${esc(p.nickname || p.name || "Pet " + p.species)}</span>${p.nickname ? ` <span class="muted small">${esc(p.name || "")}</span>` : ""}</td><td class="num">level ${p.level}</td></tr>`).join("") || `<tr><td class="muted">None.</td></tr>`}</table>
    <h2>Titles</h2><div class="grid">${d.titles.map((x) => `<div>${esc(x)}</div>`).join("") || `<span class="muted">None.</span>`}</div>`;
}

function progTab(t, d) {
  t.innerHTML = d.lockouts.length ? `<table><tr><th>Instance</th><th>Difficulty</th><th>Bosses</th><th class="hide-sm">Resets</th></tr>${d.lockouts.map((l) => `<tr><td>${esc(l.name || l.map)}</td><td>${esc(l.difficulty)}</td>
      <td ${tipAttr(`<div class="n">${esc(l.name || "")}</div>${l.bosses_killed.map((b) => `<div class="g">✓ ${esc(b)}</div>`).join("")}${l.bosses_left.map((b) => `<div class="muted">○ ${esc(b)}</div>`).join("")}`)}>${l.bosses_killed.length} / ${l.bosses_total || "?"}</td>
      <td class="hide-sm muted">${when(l.resets)}</td></tr>`).join("")}</table>` : `<p class="muted">No current lockouts.</p>`;
}

function actTab(t, d) {
  const what = { achievement: "Earned", loot: "Looted", level: "", boss_kill: "Defeated", player_achievement: "Earned", item_looted: "Looted", item_crafted: "Crafted", item_purchased: "Bought" };
  t.innerHTML = d.activity.length ? `<table>${d.activity.map((a) => `<tr><td class="muted small">${when(a.t)}</td>
    <td>${a.icon ? icon(a.icon, "sm") + " " : ""}${esc(what[a.kind] ?? a.kind)} <span class="${a.quality ? qcls(a.quality) : ""}">${esc(a.text || "")}</span>${a.points ? ` <span class="muted small">${a.points} pts</span>` : ""}</td></tr>`).join("")}</table>`
    : `<p class="muted">Nothing yet.</p>`;
}

// ---------------- guilds ----------------
async function guilds(q) {
  const r = await api(`/api/${S.realm}/guilds?q=${enc(q)}`);
  view.innerHTML = `<h1>Guilds</h1><form id="gf" class="filters"><input id="gq" placeholder="Guild name…" value="${esc(q)}"><button>Search</button></form>
    <table><tr><th>Guild</th><th class="num">Level</th><th class="num">Members</th></tr>${r.guilds.map((g) => `<tr><td><a href="#/guild/${S.realm}/${enc(g.name)}">${esc(g.name)}</a></td><td class="num">${g.level}</td><td class="num">${g.members}</td></tr>`).join("") || `<tr><td class="muted">No guilds.</td></tr>`}</table>`;
  $("gf").onsubmit = (e) => { e.preventDefault(); location.hash = "#/guilds?q=" + enc($("gq").value); };
}

async function guild(realm, name) {
  const { guild: g } = await api(`/api/${enc(realm)}/guild/${enc(name)}`);
  view.innerHTML = `<h1>&lt;${esc(g.name)}&gt;</h1><p class="muted">Level ${g.level} · ${g.members} members · leader ${esc(g.leader || "?")} · founded ${day(g.created)}</p>
    ${g.motd ? `<div class="card"><b>Message of the day</b><div>${esc(g.motd)}</div></div>` : ""}
    <h2>News</h2>${g.news.length ? `<table>${g.news.slice(0, 40).map((n) => `<tr><td class="muted small">${when(n.t)}</td><td>${esc(n.character || "")} ${esc({ player_achievement: "earned", guild_achievement: "Guild earned", boss_kill: "defeated", item_looted: "looted", item_crafted: "crafted", item_purchased: "bought", guild_level: "", guild_created: "Guild created", event: "event" }[n.kind] ?? n.kind)} <span class="${n.quality ? qcls(n.quality) : ""}">${esc(n.text || "")}</span></td></tr>`).join("")}</table>` : `<p class="muted">No news yet.</p>`}
    <h2>Roster</h2><table><tr><th>Name</th><th class="num">Level</th><th>Class</th><th>Rank</th><th class="hide-sm">Guild reputation</th><th class="hide-sm">Last seen</th></tr>
    ${g.roster.map((m) => `<tr><td>${charLink(realm, m)} ${m.bot ? `<span class="badge bot">bot</span>` : ""}</td><td class="num">${m.level}</td><td class="c${m.class_id}">${esc(m.class)}</td><td>${esc(m.rank)}</td>
      <td class="hide-sm">${esc(m.guild_reputation.rank)}</td><td class="hide-sm muted">${m.online ? `<span class="badge on">online</span>` : ago(m.last_seen)}</td></tr>`).join("")}</table>
    <h2>Perks</h2><div class="grid">${g.perks.map((p) => `<div class="row" style="opacity:${p.unlocked ? 1 : .45}">${icon(p.icon, "sm")} ${esc(p.name)} <span class="muted small">level ${p.level}</span></div>`).join("")}</div>
    <h2>Guild achievements</h2>${g.achievements.length ? `<table>${g.achievements.map((a) => `<tr><td>${icon(a.icon, "sm")} ${esc(a.name)}</td><td class="num">${a.points}</td><td class="num muted">${day(a.date)}</td></tr>`).join("")}</table>` : `<p class="muted">None yet.</p>`}`;
}

// ---------------- Auction House ----------------
// Columns sort like the in-game browse: click a header, click again to reverse.
const AH_COLS = [["rarity", "Item", ""], ["count", "Qty", "num"], ["level", "Lvl", "num"], ["ilvl", "iLvl", "num hide-sm"],
  ["time", "Time Left", "hide-sm"], ["seller", "Seller", "hide-sm"], ["bid", "Current Bid", "num"], ["buyout", "Buyout", "num"],
  ["unit", "Per Item", "num hide-sm"]];
const DESC_FIRST = new Set(["rarity", "ilvl", "level"]);  // "upgrade" already sorts biggest first   // first click on these shows the highest first
function timeLeft(exp) {
  const s = exp - Date.now() / 1000;
  return s <= 0 ? "Ending" : s < 1800 ? "Short" : s < 7200 ? "Medium" : s < 43200 ? "Long" : "Very Long";
}
let itemClasses = null;
let pawnDefaults = null;
const pawnScores = new Map();   // item id -> pawn compare result for the current page
function pawnKey(spec) { return "farsight.pawn." + spec; }
function pawnCustom(spec) { try { return JSON.parse(localStorage.getItem(pawnKey(spec)) || "null"); } catch { return null; } }
function pawnLine(p, info) {
  if (!p || !info) return "";
  const pct = p.upgrade_pct == null ? "" : ` (${p.upgrade_pct > 0 ? "+" : ""}${p.upgrade_pct}%)`;
  return `<div class="${p.diff > 0 ? "g" : p.diff < 0 ? "r" : "muted"}">Pawn ${esc(info.spec_name || "")}: ${p.score} vs ${p.equipped} equipped${pct}</div>`;
}

function compareOptions() {
  const opts = [["", "Nobody"]];
  const seen = new Set();
  for (const [realm, list] of Object.entries(S.me.characters || {})) for (const c of list) {
    const k = realm + "/" + c.name; seen.add(k); opts.push([k, `${c.name} (${realm}, ${c.level} ${c.class})`]);
  }
  if (S.compare && !seen.has(S.compare.realm + "/" + S.compare.name)) opts.push([S.compare.realm + "/" + S.compare.name, `${S.compare.name} (${S.compare.realm})`]);
  opts.push(["?", "Other character…"]);
  return opts;
}

async function setCompare(realm, name) {
  if (!name) { S.compare = null; localStorage.removeItem("farsight.compare"); return; }
  const d = await api(`/api/${enc(realm)}/character/${enc(name)}`);
  const c = d.character;
  S.compare = { name: c.name, realm, gear: c.gear, class_id: c.class_id, class: c.class, level: c.level, spec_id: c.spec?.id };
  localStorage.setItem("farsight.compare", JSON.stringify({ name: c.name, realm }));
}

async function ah(qs) {
  const p = Object.fromEntries(qs);
  const off = +(p.offset || 0);
  const sort = p.sort || "unit", dir = p.dir || "asc";
  if (!itemClasses) itemClasses = (await api("/api/item-classes")).classes;
  if (S.comparePending) { await S.comparePending; S.comparePending = null; }
  if (S.compare && S.compare.class_id == null) await setCompare(S.compare.realm, S.compare.name).catch(() => {});
  const url = new URLSearchParams({ q: p.q || "", sort, dir, limit: 50, offset: off });
  for (const k of ["house", "quality", "item_class", "subclass", "min_level", "max_level"]) if (p[k]) url.set(k, p[k]);
  if (p.usable && S.compare) { url.set("usable_class", S.compare.class_id); url.set("usable_level", S.compare.level); }
  let specs = [];
  if (S.compare) {
    url.set("compare", S.compare.realm + "/" + S.compare.name);
    if (p.spec) url.set("spec", p.spec);
    if (p.upgrades) url.set("upgrades_only", 1);
    if (!pawnDefaults) pawnDefaults = await api("/api/pawn");
    specs = (await api(`/api/talents/${S.compare.class_id}`)).specs || [];
    const sid = +(p.spec || S.compare.spec_id || pawnDefaults.class_default_spec[S.compare.class_id]);
    const own = pawnCustom(sid);
    if (own) url.set("weights", Object.entries(own).filter(([, v]) => v).map(([k, v]) => `${k}:${v}`).join(","));
  } else if (sort === "upgrade") url.set("sort", "unit");
  const r = await api(`/api/${S.realm}/ah?${url}`);
  const info = r.pawn ? { ...r.pawn, spec_name: (specs.find((x) => x.id === r.pawn.spec) || {}).name } : null;
  pawnScores.clear();
  for (const a of r.auctions) if (a.pawn !== undefined) pawnScores.set(String(a.item), a.pawn);
  const opt = (v, n, cur) => `<option value="${esc(v)}" ${String(cur ?? "") === String(v) ? "selected" : ""}>${esc(n)}</option>`;
  const cls = itemClasses.find((c) => String(c.id) === String(p.item_class));
  const link = (changes) => { const u = new URLSearchParams(qs); for (const [k, v] of Object.entries(changes)) v === null ? u.delete(k) : u.set(k, v); return "#/ah?" + u; };
  const cols = info ? [...AH_COLS, ["upgrade", "Upgrade", "num"]] : AH_COLS;
  const upg = (pw) => !pw ? `<span class="muted">–</span>` : pw.upgrade_pct == null ? `<span class="${pw.diff > 0 ? "g" : "r"}">${pw.diff > 0 ? "new" : "–"}</span>` :
    `<span class="${pw.diff > 0 ? "g" : pw.diff < 0 ? "r" : "muted"}" title="${pw.score} vs ${pw.equipped} equipped">${pw.upgrade_pct > 0 ? "+" : ""}${pw.upgrade_pct}%</span>`;
  const head = cols.map(([k, n, c]) => {
    const on = sort === k;
    const next = on ? (dir === "asc" ? "desc" : "asc") : (DESC_FIRST.has(k) ? "desc" : "asc");
    return `<th class="${c} sortable${on ? " on" : ""}"><a href="${link({ sort: k, dir: next, offset: 0 })}">${n}${on ? ((dir === "asc") !== (k === "upgrade") ? " ▲" : " ▼") : ""}</a></th>`;
  }).join("");
  const cmpVal = S.compare ? S.compare.realm + "/" + S.compare.name : "";
  view.innerHTML = `<h1>Auction House</h1><p class="muted small">${esc(S.realm)} realm · ${r.houses.alliance} Alliance, ${r.houses.horde} Horde, ${r.houses.neutral} neutral auctions · updates every minute</p>
    <form id="af" class="filters">
      <input name="q" placeholder="Item name…" value="${esc(p.q || "")}">
      <select name="house">${opt("", "All houses", p.house)}${opt("alliance", "Alliance", p.house)}${opt("horde", "Horde", p.house)}${opt("neutral", "Neutral", p.house)}</select>
      <select name="item_class" id="afClass">${opt("", "All categories", p.item_class)}${itemClasses.map((c) => opt(c.id, c.name, p.item_class)).join("")}</select>
      ${cls && cls.subclasses.length > 1 ? `<select name="subclass">${opt("", "All " + cls.name.toLowerCase(), p.subclass)}${cls.subclasses.map((s) => opt(s.id, s.name, p.subclass)).join("")}</select>` : ""}
      <select name="quality">${opt("", "Any rarity", p.quality)}${["Poor", "Common", "Uncommon", "Rare", "Epic", "Legendary"].map((n, i) => opt(i, n + " and better", p.quality)).join("")}</select>
      <input name="min_level" type="number" min="0" max="90" placeholder="Lvl from" value="${esc(p.min_level || "")}">
      <input name="max_level" type="number" min="0" max="90" placeholder="Lvl to" value="${esc(p.max_level || "")}">
      ${S.compare ? `<label class="chk"><input type="checkbox" name="usable" value="1" ${p.usable ? "checked" : ""}> Usable by ${esc(S.compare.name)}</label>
        <label class="chk"><input type="checkbox" name="upgrades" value="1" ${p.upgrades ? "checked" : ""}> Upgrades only</label>
        <label class="chk" title="Pawn stat weights of this spec">Weights <select name="spec">${opt("", "Active spec", p.spec)}${specs.map((x) => opt(x.id, x.name, p.spec)).join("")}</select></label>
        <a href="#" id="pawnEdit" class="small">edit${info && info.custom_weights ? " (custom)" : ""}</a>` : ""}
      <input type="hidden" name="sort" value="${esc(sort)}"><input type="hidden" name="dir" value="${esc(dir)}">
      <button>Search</button>
      <span class="spacer"></span>
      <label class="chk" title="Item tooltips compare with this character's equipped item in the same slot">Compare to
        <select id="cmpSel">${compareOptions().map(([v, n]) => opt(v, n, cmpVal)).join("")}</select></label>
    </form>
    <table class="ah"><tr>${head}<th class="hide-sm">House</th></tr>
    ${r.auctions.map((a) => `<tr><td><span class="row" ${tipAttr("")} data-item="${a.item}">${icon(a.icon, "sm")} <a class="${qcls(a.quality_id)}" href="#" data-hist="${a.item}">${esc(a.name || "Item " + a.item)}</a></span></td>
      <td class="num">${a.count}</td><td class="num">${a.required_level || ""}</td><td class="num hide-sm">${a.item_level || ""}</td>
      <td class="hide-sm" title="${esc(when(a.expires))}">${timeLeft(a.expires)}</td>
      <td class="hide-sm">${esc(a.seller || "?")}${a.ahbot ? ` <span class="badge bot">AH bot</span>` : a.bot_seller ? ` <span class="badge bot">bot</span>` : ""}</td>
      <td class="num">${money(a.bid)}${a.has_bid ? ` <span class="muted small" title="someone has bid">●</span>` : ""}</td><td class="num">${a.buyout ? money(a.buyout) : "–"}</td>
      <td class="num hide-sm">${a.buyout ? money(Math.round(a.buyout / a.count)) : "–"}</td>${info ? `<td class="num">${upg(a.pawn)}</td>` : ""}<td class="hide-sm">${a.house}</td></tr>`).join("") || `<tr><td class="muted" colspan="10">No auctions match.</td></tr>`}</table>
    <div class="pager">${off > 0 ? `<a class="btn" href="${link({ offset: Math.max(0, off - 50) })}">‹ Previous</a>` : ""}<span class="muted">${r.total ? off + 1 : 0}–${Math.min(off + 50, r.total)} of ${r.total}</span>${off + 50 < r.total ? `<a class="btn" href="${link({ offset: off + 50 })}">Next ›</a>` : ""}</div>
    <div id="pawnBox"></div><div id="hist"></div>`;
  $("af").onsubmit = (e) => { e.preventDefault(); const u = new URLSearchParams(); for (const [k, v] of new FormData(e.target)) if (v !== "") u.set(k, v); location.hash = "#/ah?" + u; };
  $("afClass").onchange = () => { const sub = $("af").querySelector("[name=subclass]"); if (sub) sub.value = ""; $("af").requestSubmit(); };
  if ($("pawnEdit")) $("pawnEdit").onclick = (e) => { e.preventDefault(); pawnEditor(info); };
  $("cmpSel").onchange = async (e) => {
    let v = e.target.value;
    if (v === "?") {
      const n = prompt(`Character name on ${S.realm}:`);
      if (!n) { e.target.value = cmpVal; return; }
      v = S.realm + "/" + n.trim();
    }
    try { const [rlm, ...nm] = v.split("/"); await setCompare(rlm, nm.join("/")); } catch (err) { alert(err.message); }
    route();
  };
  const ids = [...new Set(r.auctions.map((a) => a.item))];
  if (ids.length) {
    const d = await api(`/api/${S.realm}/items?ids=${ids.join(",")}`);
    for (const el of view.querySelectorAll("[data-item]")) tipData.set(el.dataset.tip, () => itemTip(d.items[el.dataset.item], { compare: true, pawn: pawnScores.get(el.dataset.item), pawnInfo: info }));
  }
  for (const a of view.querySelectorAll("a[data-hist]")) a.onclick = (e) => { e.preventDefault(); history_(a.dataset.hist); };
}

function pawnEditor(info) {
  if (!info) return;
  const box = $("pawnBox");
  const w = info.weights;
  box.innerHTML = `<div class="card"><h3>Pawn weights: ${esc(info.spec_name || "spec " + info.spec)}</h3>
    <p class="muted small">Score = sum of stat × weight; each socket counts as the best plain gem (160 primary or 320 other stat). Enchants, reforges and worn gems are left out on both sides. These defaults are Farsight's rough MoP values; yours are saved in this browser for this spec.</p>
    <form id="pawnF" class="weights">${pawnDefaults.stats.map((k) => `<label>${esc(k)} <input name="${esc(k)}" type="number" step="0.05" min="0" max="10" value="${w[k] ?? ""}"></label>`).join("")}
    <div><button>Save</button> <button type="button" id="pawnReset">Back to defaults</button></div></form></div>`;
  $("pawnF").onsubmit = (e) => {
    e.preventDefault();
    const o = {};
    for (const [k, v] of new FormData(e.target)) if (v !== "" && +v) o[k] = +v;
    localStorage.setItem(pawnKey(info.spec), JSON.stringify(o));
    route();
  };
  $("pawnReset").onclick = () => { localStorage.removeItem(pawnKey(info.spec)); route(); };
  box.scrollIntoView({ behavior: "smooth" });
}

async function history_(item) {
  const r = await api(`/api/${S.realm}/ah/history/${item}?days=14`);
  const h = $("hist");
  if (!r.count) { h.innerHTML = `<div class="card" style="margin-top:12px"><b>${esc(r.item?.name || item)}</b><p class="muted">No price history yet (sampled every hour).</p></div>`; return; }
  const pts = r.history.filter((x) => x[3]);
  const max = Math.max(...pts.map((x) => x[4] || x[3])), min = Math.min(...pts.map((x) => x[3]));
  const t0 = r.history[0][0], t1 = r.history[r.history.length - 1][0] || t0 + 1;
  const W = 600, H = 120, X = (t) => ((t - t0) / Math.max(1, t1 - t0)) * W, Y = (v) => H - ((v - min) / Math.max(1, max - min)) * (H - 10) - 5;
  const line = (i, color) => `<polyline fill="none" stroke="${color}" stroke-width="2" points="${pts.map((x) => `${X(x[0]).toFixed(1)},${Y(x[i]).toFixed(1)}`).join(" ")}"/>`;
  const last = r.history[r.history.length - 1];
  h.innerHTML = `<div class="card" style="margin-top:12px"><b class="${qcls(r.item?.quality)}">${esc(r.item?.name || item)}</b>
    <span class="muted small">last 14 days · now ${last[2]} listed, cheapest ${money(last[3])}, median ${money(last[4])} each</span>
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:140px;background:#111317;border-radius:6px;margin-top:6px">${line(4, "#8ab4f8")}${line(3, "#d4a72c")}</svg>
    <div class="muted small"><span style="color:#d4a72c">■</span> cheapest · <span style="color:#8ab4f8">■</span> median (per item)</div></div>`;
  h.scrollIntoView({ behavior: "smooth" });
}

// ---------------- calendar ----------------
async function calendar() {
  const r = await api(`/api/${S.realm}/calendar`);
  view.innerHTML = `<h1>Calendar</h1><p class="muted small">${S.me.role === "admin" ? "All events on the realm." : "Events you created or are invited to."} To answer an invite, use the <a href="#/remote">Remote</a> page.</p>
    ${r.count ? r.events.map((e) => `<div class="card" style="margin-bottom:10px"><b>${esc(e.title)}</b> <span class="badge">${esc(e.type)}</span>
      <div class="muted">${when(e.time)} · by ${esc(e.creator || "?")}</div>${e.description ? `<p>${esc(e.description)}</p>` : ""}
      <table>${e.invites.map((i) => `<tr><td>${esc(i.name || "?")}${i.moderator ? ` <span class="badge">moderator</span>` : ""}</td><td class="muted">${esc(i.status)}</td></tr>`).join("")}</table></div>`).join("")
      : `<p class="muted">No upcoming events.</p>`}`;
}

// ---------------- remote (Phase 7c): AH, auction mail, guild chat, calendar RSVP on your own account ----------------
const R = { sid: null, since: 0, timer: null, items: {}, log: [] };
const NOTE = { outbid: "You were outbid", won: "You won", sold: "Sold", expired: "Expired", cancelled: "Cancelled",
  cancelled_to_bidder: "Auction cancelled", sale_pending: "Sale pending" };
async function itemNames(realm, ids) {
  const need = [...new Set(ids)].filter((i) => i && !R.items[i]);
  if (need.length) Object.assign(R.items, (await api(`/api/${realm}/items?ids=${need.join(",")}`)).items);
}
const iname = (id) => { const it = R.items[id]; return `<span class="${qcls(it?.quality)}">${esc(it?.name || "Item " + id)}</span>`; };

async function remote(qs) {
  clearInterval(R.timer);
  const realm = qs.get("realm") || S.realm;
  const st = await api(`/api/${realm}/remote`);
  const notes = await api(`/api/${realm}/me/notifications`).catch(() => ({ auction_mail: [] }));
  await itemNames(realm, notes.auction_mail.map((n) => n.item));
  const chars = (S.me.characters[realm] || []);
  R.sid = st.session ? st.session.id : null;
  const noteRows = notes.auction_mail.length ? `<table>${notes.auction_mail.map((n) => `<tr><td>${esc(NOTE[n.kind] || n.kind)}</td>
      <td>${iname(n.item)}${n.count > 1 ? " ×" + n.count : ""}</td><td>${n.money ? money(n.money) : ""}</td><td class="muted">${esc(n.character)}</td>
      <td class="muted small">${n.arrived ? ago(n.t / 1000) : "arrives " + when(n.t / 1000)}${n.read ? "" : ` <span class="badge on">new</span>`}</td></tr>`).join("")}</table>`
    : `<p class="muted">No auction house mail in the last 14 days.</p>`;
  let body;
  if (!st.enabled) body = `<div class="card"><b>Remote features are not turned on for this realm yet.</b></div>`;
  else if (!S.me.account) body = `<div class="card">Sign in with your game account to use remote features.</div>`;
  else if (!R.sid) body = `<div class="card"><h2>Log in remotely</h2>
      <p class="muted small">Use the Auction House, collect auction mail, talk in guild chat and answer calendar invites without the game.
      Your character stays where it is. Your password is used for this login only and is never stored.</p>
      <p class="y"><b>${esc(st.warning)}</b></p>
      <form id="rlogin" class="row" autocomplete="off">
        <select id="rchar">${chars.map((c) => `<option>${esc(c.name)}</option>`).join("")}</select>
        <input id="rpw" type="password" placeholder="Game password" autocomplete="current-password" required>
        <label class="small"><input id="rkick" type="checkbox"> log me out of the game if I'm playing</label>
        <button>Log in</button></form><p id="rmsg" class="muted"></p></div>`;
  else body = `<div class="card row"><b>${esc(st.session.character || "")}</b>
      <span class="badge on">remote</span><span class="spacer"></span><button id="rlogout">Log out</button></div>
    <div class="grid">
      <div class="card"><h2>Auction House</h2><form id="rsearch" class="row"><input id="rq" placeholder="Search items"><button>Search</button></form><div id="rah"></div></div>
      <div class="card"><h2>Sell</h2><div id="rbags" class="small"><button id="rbagsBtn">Show my bags</button></div></div>
      <div class="card"><h2>Mail</h2><div id="rmail"><button id="rmailBtn">Check mail</button></div></div>
      <div class="card"><h2>Guild chat</h2><div id="rchat" class="small" style="max-height:220px;overflow:auto"></div>
        <form id="rgchat" class="row"><input id="rgtext" maxlength="255" placeholder="Say to your guild" style="flex:1"><button>Send</button></form></div>
      <div class="card"><h2>Calendar</h2><div id="rcal"><button id="rcalBtn">Show invites</button></div></div>
    </div><p class="muted small">You're logged out automatically after 15 minutes without using this page.</p>`;
  view.innerHTML = `<h1>Remote</h1>${body}<h2>Auction notifications</h2><div class="card">${noteRows}</div>`;
  if (!R.sid && $("rlogin")) $("rlogin").onsubmit = async (e) => {
    e.preventDefault();
    const pw = $("rpw").value; $("rpw").value = "";
    $("rmsg").textContent = "Logging in…";
    try { await post(`/api/${realm}/remote/login`, { password: pw, character: $("rchar").value, kick: $("rkick").checked }); route(); }
    catch (err) { $("rmsg").textContent = err.message; }
  };
  if (R.sid) remoteWire(realm);
}

function remoteWire(realm) {
  const sid = R.sid, base = `/api/remote/${sid}`;
  const errBox = (el) => (err) => { el.innerHTML = `<p class="muted">${esc(err.message)}</p>`; };
  $("rlogout").onclick = async () => { await post(base + "/logout").catch(() => {}); R.sid = null; route(); };
  $("rsearch").onsubmit = async (e) => {
    e.preventDefault();
    const box = $("rah"); box.textContent = "Searching…";
    try {
      const r = await post(base + "/ah/search", { search: $("rq").value.trim() });
      await itemNames(realm, r.auctions.map((a) => a.item));
      box.innerHTML = r.auctions.length ? `<p class="muted small">${r.total} found</p><table>${r.auctions.map((a) => `<tr><td>${iname(a.item)}${a.count > 1 ? " ×" + a.count : ""}</td>
        <td>${money(a.bid || a.start_bid)}</td><td>${a.buyout ? money(a.buyout) : ""}</td><td class="muted small">${dur(a.time_left_s)}</td>
        <td><button data-bid="${a.id}" data-p="${a.bid ? a.bid + a.min_outbid : a.start_bid}">Bid</button>${a.buyout ? ` <button data-buy="${a.id}">Buy</button>` : ""}</td></tr>`).join("")}</table>`
        : `<p class="muted">Nothing found.</p>`;
      for (const b of box.querySelectorAll("button[data-buy],button[data-bid]")) b.onclick = () => ahSpend(base, b.dataset.buy ? { auction: +b.dataset.buy } : { auction: +b.dataset.bid, price: +b.dataset.p }, box);
    } catch (err) { errBox(box)(err); }
  };
  $("rbagsBtn").onclick = async () => {
    const box = $("rbags");
    try {
      const r = await api(base + "/bags");
      await itemNames(realm, r.items.map((i) => i.item));
      const sell = r.items.filter((i) => !i.soulbound);
      box.innerHTML = sell.length ? `<p class="muted">${esc(r.note)}</p><table>${sell.map((i) => `<tr><td>${iname(i.item)}${i.count > 1 ? " ×" + i.count : ""}</td>
        <td><button data-sell="${i.item_guid}" data-n="${i.count}">Sell…</button></td></tr>`).join("")}</table>` : `<p class="muted">Nothing to sell.</p>`;
      for (const b of box.querySelectorAll("button[data-sell]")) b.onclick = () => ahSell(base, +b.dataset.sell, +b.dataset.n, box);
    } catch (err) { errBox(box)(err); }
  };
  $("rmailBtn").onclick = async () => {
    const box = $("rmail");
    try {
      const r = await api(base + "/mail");
      await itemNames(realm, r.mails.flatMap((m) => m.items.map((i) => i.item)));
      box.innerHTML = r.mails.length ? `<table>${r.mails.map((m) => `<tr><td>${m.type === "auction" ? "Auction House" : "Mail"}</td>
        <td>${m.items.map((i) => iname(i.item) + (i.count > 1 ? " ×" + i.count : "")).join(", ")} ${m.money ? money(m.money) : ""}</td>
        <td>${m.type !== "auction" ? `<span class="muted small">at a mailbox</span>` : (m.money ? `<button data-mm="${m.id}" data-v="${m.money}">Take gold</button> ` : "")
          + (m.type === "auction" ? m.items.map((i) => `<button data-mi="${m.id}" data-g="${i.item_guid}">Take</button>`).join(" ") : "")}</td></tr>`).join("")}</table>`
        : `<p class="muted">No mail.</p>`;
      for (const b of box.querySelectorAll("button[data-mm],button[data-mi]")) b.onclick = async () => {
        try { await post(base + "/mail/take", b.dataset.mm ? { mail: +b.dataset.mm, money: +b.dataset.v } : { mail: +b.dataset.mi, item_guid: +b.dataset.g }); $("rmailBtn").onclick(); }
        catch (err) { alert(err.message); }
      };
    } catch (err) { errBox(box)(err); }
  };
  $("rgchat").onsubmit = async (e) => {
    e.preventDefault();
    const t = $("rgtext").value.trim(); if (!t) return;
    try { await post(base + "/guild", { text: t }); $("rgtext").value = ""; } catch (err) { alert(err.message); }
  };
  $("rcalBtn").onclick = async () => {
    const box = $("rcal");
    try {
      const r = await api(base + "/calendar");
      box.innerHTML = r.invites.length ? r.invites.map((i) => `<div style="margin-bottom:8px"><b>${esc(i.title)}</b> <span class="muted small">${when(i.eventtime)} · by ${esc(i.creator || "?")}</span>
        <div class="row small">You: <span class="badge">${esc(i.status)}</span>${i.locked ? ` <span class="muted">locked</span>` : ["accepted", "tentative", "declined"].map((s) => `<button data-inv="${i.invite}" data-s="${s}">${s[0].toUpperCase() + s.slice(1)}</button>`).join(" ")}</div></div>`).join("")
        : `<p class="muted">No invites for ${esc(r.character)}.</p>`;
      for (const b of box.querySelectorAll("button[data-inv]")) b.onclick = async () => {
        try { const x = await post(base + "/calendar/rsvp", { invite: +b.dataset.inv, status: b.dataset.s }); if (!x.ok) alert(x.error); $("rcalBtn").onclick(); }
        catch (err) { alert(err.message); }
      };
    } catch (err) { errBox(box)(err); }
  };
  R.since = 0;
  const poll = async () => {
    if (location.hash.split("?")[0] !== "#/remote" || R.sid !== sid) return clearInterval(R.timer);
    try {
      const r = await api(`${base}?since=${R.since}`);
      for (const ev of r.events) {
        R.since = Math.max(R.since, ev.t);
        if (ev.kind === "chat" && (ev.type === "guild" || ev.type === "officer")) R.log.push(`<div><b>[${esc(ev.sender || "?")}]</b> ${esc(ev.text)}</div>`);
        else if (ev.kind === "chat_sent" && ev.channel === "guild") R.log.push(`<div class="muted">You: ${esc(ev.text)}</div>`);
        else if (["ah_won", "ah_outbid", "ah_sold"].includes(ev.kind)) { await itemNames(realm, [ev.item]); R.log.push(`<div class="y">${{ ah_won: "You won", ah_outbid: "You were outbid on", ah_sold: "Sold:" }[ev.kind]} ${iname(ev.item)}</div>`); }
        else if (ev.kind === "disconnected") { R.sid = null; return route(); }
      }
      R.log = R.log.slice(-100);
      const c = $("rchat"); if (c) { c.innerHTML = R.log.join(""); c.scrollTop = c.scrollHeight; }
    } catch { R.sid = null; clearInterval(R.timer); route(); }
  };
  poll();
  R.timer = setInterval(poll, 5000);
}

async function ahSpend(base, body, box) {
  try {
    const p = await post(base + "/ah/bid", body);
    if (!confirm(`${p.kind === "buyout" ? "Buy out" : "Bid on"} this auction for ${Math.floor(p.price / 10000)}g ${Math.floor(p.price / 100) % 100}s ${p.price % 100}c?`)) return;
    const r = await post(base + "/ah/bid", { ...body, price: p.price, confirm: p.confirm });
    alert(r.ok ? (p.kind === "buyout" ? "Bought. It comes to your mailbox." : "Bid placed.") : "The auction house said: " + r.result);
    $("rsearch").requestSubmit();
  } catch (err) { alert(err.message); }
}

async function ahSell(base, guid, count, box) {
  const g = (q) => { const v = prompt(q); if (v === null) throw new Error("cancelled"); return Math.round(parseFloat(v || "0") * 10000); };
  try {
    const bid = g("Starting bid in gold (e.g. 0.5)"), buyout = g("Buyout in gold (empty for none)");
    const hours = +(prompt("Duration in hours: 12, 24 or 48", "24") || 24);
    const body = { item_guid: guid, count, bid, buyout, hours };
    const p = await post(base + "/ah/sell", body);
    if (!confirm(`Post this auction? The deposit is ${p.deposit != null ? Math.floor(p.deposit / 10000) + "g " + Math.floor(p.deposit / 100) % 100 + "s " + p.deposit % 100 + "c" : "taken by the auction house"}.`)) return;
    const r = await post(base + "/ah/sell", { ...body, confirm: p.confirm });
    alert(r.ok ? "Posted." : "The auction house said: " + r.result);
    $("rbagsBtn").onclick();
  } catch (err) { if (err.message !== "cancelled") alert(err.message); }
}

function statTab(t, d) {
  const isMoney = (n) => /gold|money|copper/i.test(n || "");
  t.innerHTML = d.count ? d.categories.map((g) => `<div class="card" style="margin-bottom:10px"><h2>${esc(g.category)}</h2><table>
    ${g.statistics.map((x) => `<tr><td>${esc(x.name)}${x.shown_as === "total" ? ` <span class="muted small">(total)</span>` : ""}</td><td class="num">${isMoney(x.name) ? money(x.value) : x.value.toLocaleString()}</td></tr>`).join("")}</table></div>`).join("")
    : `<p class="muted">No statistics recorded yet.</p>`;
}

// ---------------- talent calculator ----------------
const TIER_LEVELS = [15, 30, 45, 60, 75, 90];
async function talents(cls, qs) {
  if (!cls) {
    const r = await api("/api/talents");
    view.innerHTML = `<h1>Talent calculator</h1><div class="grid">${r.classes.map((c) => `<a class="card c${c.id}" href="#/talents/${c.id}">${esc(c.name)}</a>`).join("")}</div>`;
    return;
  }
  const d = await api(`/api/talents/${enc(cls)}`);
  const st = { spec: +(qs.get("s") || d.specs[0]?.id), tiers: (qs.get("t") || "000000").padEnd(6, "0").slice(0, 6).split("").map(Number),
    glyphs: new Set((qs.get("g") || "").split(".").filter(Boolean).map(Number)) };
  const draw = () => {
    const share = `#/talents/${cls}?s=${st.spec}&t=${st.tiers.join("")}&g=${[...st.glyphs].join(".")}`;
    history.replaceState(null, "", share);
    const major = d.glyphs.filter((g) => g.type === "major"), minor = d.glyphs.filter((g) => g.type === "minor");
    const specName = (id) => d.specs.find((s) => s.id === id)?.name || "";
    const off = (g) => g.specs && !g.specs.includes(st.spec);
    const gl = (list) => list.map((g) => `<div class="glyph ${st.glyphs.has(g.id) ? "on" : ""} ${off(g) ? "off" : ""}" data-g="${g.id}" ${tipAttr(`<div class="n">${esc(g.name)}</div>${g.specs ? `<div class="muted">${esc(g.specs.map(specName).join(", "))} only</div>` : ""}<div class="y">${esc((g.description || "").replace(/\$\w+/g, "X"))}</div>`)}>${icon(g.icon, "sm")} ${esc(g.name.replace(/^Glyph of (the )?/, ""))}</div>`).join("");
    view.innerHTML = `<h1 class="c${d.class.id}">${esc(d.class.name)} talents</h1>
      <div class="filters">${d.specs.map((s) => `<button class="${s.id === st.spec ? "on" : ""}" data-spec="${s.id}" style="${s.id === st.spec ? "border-color:var(--accent)" : ""}">${icon(s.icon, "sm")} ${esc(s.name)}</button>`).join("")}
        <span class="spacer"></span><button id="copy">Copy link</button><button id="reset">Reset</button></div>
      <div class="talents">${TIER_LEVELS.map((lvl, tier) => `<div class="tier">${lvl}</div>` + [0, 1, 2].map((col) => {
        const t = d.talents.find((x) => x.tier === tier && x.column === col);
        return t ? `<div class="tal ${st.tiers[tier] === col + 1 ? "on" : ""}" data-tier="${tier}" data-col="${col}" ${tipAttr(`<div class="n">${esc(t.name)}</div><div class="y">${esc((t.description || "").replace(/\$\w+/g, "X"))}</div>`)}>${icon(t.icon)}<span>${esc(t.name)}</span></div>` : `<div></div>`;
      }).join("")).join("")}</div>
      <h2>Major glyphs <span class="muted small">(${[...st.glyphs].filter((g) => major.some((x) => x.id === g)).length}/3)</span></h2><div class="glyphs">${gl(major)}</div>
      <h2>Minor glyphs <span class="muted small">(${[...st.glyphs].filter((g) => minor.some((x) => x.id === g)).length}/3)</span></h2><div class="glyphs">${gl(minor)}</div>`;
    for (const b of view.querySelectorAll("[data-spec]")) b.onclick = () => { st.spec = +b.dataset.spec; draw(); };
    for (const el of view.querySelectorAll(".tal")) el.onclick = () => { const tr = +el.dataset.tier, c = +el.dataset.col + 1; st.tiers[tr] = st.tiers[tr] === c ? 0 : c; draw(); };
    for (const el of view.querySelectorAll(".glyph")) el.onclick = () => {
      const id = +el.dataset.g, type = d.glyphs.find((g) => g.id === id).type;
      if (st.glyphs.has(id)) st.glyphs.delete(id);
      else if ([...st.glyphs].filter((g) => d.glyphs.find((x) => x.id === g)?.type === type).length < 3) st.glyphs.add(id);
      draw();
    };
    $("reset").onclick = () => { st.tiers = [0, 0, 0, 0, 0, 0]; st.glyphs.clear(); draw(); };
    $("copy").onclick = () => navigator.clipboard?.writeText(location.href).then(() => { $("copy").textContent = "Copied"; });
  };
  draw();
}

// ---------------- realms ----------------
async function realms() {
  const r = await api("/api/realms");
  view.innerHTML = `<h1>Realm status</h1><div class="grid">${r.realms.map(realmCard).join("")}</div>`;
}

// ---------------- start ----------------
(async function start() {
  try {
    S.me = await api("/api/me");
  } catch (e) { return fail(e); }
  const rs = $("realmSel");
  for (const r of S.me.realms) rs.add(new Option(r === "stable" ? "Stable" : r === "dev" ? "Development" : r, r));
  S.realm = S.me.realms.includes(localStorage.getItem("farsight.realm")) ? localStorage.getItem("farsight.realm") : S.me.realms.includes("stable") ? "stable" : S.me.realms[0];
  rs.value = S.realm;
  rs.hidden = S.me.realms.length < 2;
  rs.onchange = () => { S.realm = rs.value; localStorage.setItem("farsight.realm", S.realm); route(); };
  $("mapLink").hidden = !S.me.can_see_map;
  $("consoleLink").hidden = !S.me.can_see_map;
  $("searchForm").onsubmit = (e) => { e.preventDefault(); location.hash = "#/search?q=" + enc($("searchBox").value.trim()); };
  try {
    const c = JSON.parse(localStorage.getItem("farsight.compare") || "null");
    if (c && S.me.realms.includes(c.realm)) S.comparePending = setCompare(c.realm, c.name).catch(() => {});
  } catch { /* ignore */ }
  addEventListener("hashchange", route);
  route();
})();
