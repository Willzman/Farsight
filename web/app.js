// Farsight live map. Plain JS + Leaflet; everything comes from the backend API (same origin, session cookie).
"use strict";

const ADT = 533.3333333;
const CLASS_COLORS = { "Warrior": "#C79C6E", "Paladin": "#F58CBA", "Hunter": "#ABD473", "Rogue": "#FFF569",
  "Priest": "#FFFFFF", "Death Knight": "#C41F3B", "Shaman": "#0070DE", "Mage": "#69CCF0", "Warlock": "#9482C9",
  "Monk": "#00FF96", "Druid": "#FF7D0A" };
const BAD_EVENTS = new Set(["death", "killed_by_creature", "crash", "server_exit", "feed_gap", "farsight_disabled"]);

// World X/Y <-> map coordinates (see backend/farsight/render.py for the tile scheme).
const toLatLng = (x, y) => L.latLng(-(32 - x / ADT) * 4, (32 - y / ADT) * 4);
const toWorld = (ll) => ({ x: (32 + ll.lat / 4) * ADT, y: (32 - ll.lng / 4) * ADT });

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtT = (t) => new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });

const params = new URLSearchParams(location.search);
const S = {
  realm: params.get("realm") || "dev",
  mapId: params.has("map") ? +params.get("map") : null,
  follow: params.get("char") || "",
  maps: [], mapsById: {},
  ws: null, wsRetry: 1000,
  players: {}, creatures: {}, lastSnap: null,
  selected: null,           // {kind:"player",name} | {kind:"creature",guid}
  trail: null, spawns: null, spawnHeat: null,
  events: [],
};

// ---------- map ----------
const map = L.map("map", { crs: L.CRS.Simple, minZoom: 0, maxZoom: 9, zoomSnap: 0.5, attributionControl: false,
  preferCanvas: true, worldCopyJump: false });
const canvas = L.canvas({ padding: 0.3 });
let tiles = null;
const gCreatures = L.layerGroup().addTo(map);
const gPlayers = L.layerGroup().addTo(map);
const gTargets = L.layerGroup().addTo(map);
const gTrail = L.layerGroup().addTo(map);
const gSpawnPts = L.layerGroup().addTo(map);
const gProblems = L.layerGroup().addTo(map);  // Phase 6: crowded cells + duplicate spawns
const gArt = L.layerGroup().addTo(map);     // world map art: zone pictures or dungeon floors

function setTiles(mapId) {
  if (tiles) map.removeLayer(tiles);
  const m = S.mapsById[mapId];
  tiles = L.tileLayer(`/tiles/${mapId}/{z}/{x}_{y}.webp`, { tileSize: 256, minZoom: 0, maxZoom: 9,
    maxNativeZoom: 6, noWrap: true, keepBuffer: 4, errorTileUrl: "" });
  tiles.addTo(map);
  tiles.bringToBack();
  if (m && m.tiles && m.tiles.count) {
    const t = m.tiles;
    const b = L.latLngBounds([-(t.y_max + 1) * 4, t.x_min * 4], [-t.y_min * 4, (t.x_max + 1) * 4]);
    map.setMaxBounds(b.pad(0.5));
    return b;
  }
  map.setMaxBounds(null);
  return null;
}

map.on("mousemove", (e) => {
  const w = toWorld(e.latlng);
  $("coords").textContent = `X ${w.x.toFixed(1)}  Y ${w.y.toFixed(1)}`;
});
map.on("moveend zoomend", () => { saveUrl(); if ($("lySpawnPts").checked) drawSpawnPoints(); updateLabels(); });

// ---------- API ----------
async function api(path) {
  const r = await fetch(path, { credentials: "same-origin" });
  if (r.status === 401) { location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search); throw new Error("signed out"); }
  if (!r.ok) throw new Error(`${path}: ${r.status}`);
  return r.json();
}

// ---------- top bar ----------
async function init() {
  const st = await api("/api/status");
  const realmSel = $("realm");
  for (const [k, r] of Object.entries(st.realms)) realmSel.add(new Option(`${r.name} (${k})`, k));
  realmSel.value = S.realm in st.realms ? S.realm : Object.keys(st.realms)[0];
  S.realm = realmSel.value;
  realmSel.onchange = () => { S.realm = realmSel.value; clearSelection(); connect(); refreshStatus(); drawProblems(); };

  const mp = await api("/api/maps");
  S.maps = mp.maps;
  const sel = $("mapSel");
  const groups = {};
  for (const m of S.maps) {
    S.mapsById[m.id] = m;
    const g = m.type === "world" ? "Continents & world" : (m.type || "other");
    (groups[g] ||= document.createElement("optgroup")).label = g;
    groups[g].appendChild(new Option(m.name, m.id));
  }
  for (const g of Object.values(groups)) sel.appendChild(g);
  if (!S.maps.length) sel.add(new Option("no map tiles yet", ""));
  sel.onchange = () => switchMap(+sel.value, true);
  $("zoneSel").onchange = (e) => { zoomToZone(+e.target.value); e.target.value = ""; };
  $("followSel").onchange = (e) => { S.follow = e.target.value; if (S.follow) select({ kind: "player", name: S.follow }); saveUrl(); };

  for (const id of ["lyPlayers", "lyCreatures", "lyLabels", "lyTargets"]) $(id).onchange = () => redraw();
  $("lySpawnHeat").onchange = () => toggleSpawns();
  $("lySpawnPts").onchange = () => toggleSpawns();
  $("lyProblems").onchange = () => drawProblems();
  $("lyWorldArt").onchange = () => drawArt();
  $("floorSel").onchange = () => drawArt(true);
  $("lyEvents").onchange = (e) => { $("eventsSec").hidden = !e.target.checked; };
  $("detClose").onclick = clearSelection;
  $("evFilter").oninput = renderEvents;
  $("alerts").onclick = (e) => { e.preventDefault(); showAlerts(); };

  const first = S.mapId ?? (S.maps.find((m) => m.id === 870) || S.maps[0] || {}).id ?? 870;
  switchMap(first, !params.has("zoom"));
  if (params.has("x") && params.has("y")) map.setView(toLatLng(+params.get("x"), +params.get("y")), +(params.get("zoom") || 5));
  else if (params.has("zoom")) map.setZoom(+params.get("zoom"));
  connect();
  refreshStatus();
  setInterval(refreshStatus, 30000);
  setInterval(updateAge, 1000);
}

function switchMap(mapId, fit) {
  S.mapId = mapId;
  $("mapSel").value = String(mapId);
  const b = setTiles(mapId);
  if (fit) { if (b) map.fitBounds(b); else map.setView([-128, 128], 2); }
  const zs = $("zoneSel");
  zs.length = 1;
  for (const z of (S.mapsById[mapId] || {}).zones || []) if (z.name) zs.add(new Option(z.name, z.zone));
  const floors = ((S.mapsById[mapId] || {}).worldmap || []).filter((w) => w.kind === "floor");
  const fs = $("floorSel");
  fs.length = 0;
  for (const f of floors) fs.add(new Option(`Floor ${f.floor}${f.area_name ? " · " + f.area_name : ""}`, f.file));
  fs.hidden = floors.length === 0;
  drawArt(fit);
  gCreatures.clearLayers(); gPlayers.clearLayers(); gTargets.clearLayers(); gSpawnPts.clearLayers();
  S.players = {}; S.creatures = {};
  if (S.spawnHeat) { map.removeLayer(S.spawnHeat); S.spawnHeat = null; }
  S.spawns = null;
  toggleSpawns();
  drawProblems();
  if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify({ map: mapId }));
  saveUrl();
}

function artBounds(w) { return L.latLngBounds(toLatLng(w.x_top, w.y_left), toLatLng(w.x_bottom, w.y_right)); }

function drawArt(fit) {
  gArt.clearLayers();
  const m = S.mapsById[S.mapId] || {};
  const wm = m.worldmap || [];
  const floors = wm.filter((w) => w.kind === "floor");
  const hasTiles = m.tiles && m.tiles.count;
  if (floors.length && (!hasTiles || ["dungeon", "raid", "scenario"].includes(m.type))) {   // instance: show the floor
    const f = floors.find((x) => x.file === $("floorSel").value) || floors[0];
    gArt.addLayer(L.imageOverlay(f.url, artBounds(f), { opacity: 1 }));
    if (fit) map.fitBounds(artBounds(f));
    return;
  }
  if ($("lyWorldArt").checked) for (const z of wm.filter((w) => w.kind === "zone"))
    gArt.addLayer(L.imageOverlay(z.url, artBounds(z), { opacity: 0.85 }).bindTooltip(z.area_name || z.dir));
}

function pickFloorFor(x, y) {
  const floors = ((S.mapsById[S.mapId] || {}).worldmap || []).filter((w) => w.kind === "floor");
  const f = floors.find((w) => x <= w.x_top && x >= w.x_bottom && y <= w.y_left && y >= w.y_right);
  if (f && $("floorSel").value !== f.file) { $("floorSel").value = f.file; drawArt(false); }
}

function zoomToZone(zoneId) {
  const z = ((S.mapsById[S.mapId] || {}).zones || []).find((z) => z.zone === zoneId);
  if (!z) return;
  map.fitBounds(L.latLngBounds(toLatLng(z.x_top, z.y_left), toLatLng(z.x_bottom, z.y_right)));
}

function saveUrl() {
  const c = map._loaded ? toWorld(map.getCenter()) : null;  // no view yet while the page starts
  const p = new URLSearchParams({ realm: S.realm });
  if (S.mapId != null) p.set("map", S.mapId);
  if (S.follow) p.set("char", S.follow);
  else if (c) { p.set("x", c.x.toFixed(0)); p.set("y", c.y.toFixed(0)); p.set("zoom", map.getZoom()); }
  history.replaceState(null, "", "/map?" + p.toString());
}

async function refreshStatus() {
  try {
    const st = await api("/api/status");
    const a = $("alerts");
    a.textContent = `alerts: ${st.alerts_open}`;
    a.className = "pill" + (st.alerts_open ? " crit" : "");
    S.status = st;
    updateAge();
  } catch (e) { /* shown by the feed pill */ }
}

async function showAlerts() {
  const d = await api("/api/alerts?all=1&limit=30");
  $("details").hidden = false;
  $("detTitle").textContent = "Alerts";
  $("detBody").innerHTML = d.alerts.length ? d.alerts.map((a) => `<p><b>${esc(a.severity)}</b> ${esc(a.realm || "")} ${esc(a.kind)}
    <span class="t">${fmtT(a.t)}</span><br>${esc(a.message)} ${a.resolved_t ? "(resolved)" : a.acked_t ? "(acknowledged)" : ""}
    ${a.details && a.details.backtrace ? `<details><summary>backtrace</summary><pre>${esc(a.details.backtrace)}</pre></details>` : ""}</p>`).join("")
    : "<p>No alerts.</p>";
  S.selected = null;
}

// ---------- live stream ----------
function connect() {
  if (S.ws) { S.ws.onclose = null; S.ws.close(); }
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/api/${S.realm}/stream?map=${S.mapId ?? ""}`);
  S.ws = ws;
  setFeed("connecting", "");
  ws.onopen = () => { S.wsRetry = 1000; };
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.kind === "snapshot") onSnapshot(d);
    else if (d.kind === "event") addEvents([d.event], true);
    else if (d.kind === "events") { S.events = []; addEvents(d.events, false); }
    if ("stale" in d) S.env = { stale: d.stale, age: d.data_age_s, at: Date.now() };
    updateAge();
  };
  ws.onclose = (e) => {
    if (e.code === 4401) { location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search); return; }
    setFeed("down", "feed connection lost, retrying…");
    setTimeout(connect, S.wsRetry);
    S.wsRetry = Math.min(S.wsRetry * 2, 15000);
  };
}

function setFeed(state, msg) {
  const f = $("feed");
  f.className = "pill " + state;
  f.textContent = state;
  const b = $("banner");
  b.hidden = !msg;
  b.textContent = msg || "";
  $("map").classList.toggle("stale", state !== "live");
}

function updateAge() {
  const env = S.env;
  const st = S.status && S.status.realms[S.realm];
  if (st && st.feed.status === "off") { setFeed("stale", `${st.name}: no live feed (${st.feed.error || "module not running"})`); return; }
  if (!env) return;
  const age = env.age == null ? null : env.age + (Date.now() - env.at) / 1000;
  if (env.stale || age == null || age > 5) {
    const why = st ? (st.worldserver.state !== "active" ? `worldserver ${st.worldserver.state}` :
      st.module && st.module.active === false ? `mod-farsight off: ${st.module.disabled_reason}` : `feed ${st.feed.status}`) : "feed stopped";
    setFeed("stale", `Data is stale${age != null ? ` (${age.toFixed(0)} s old)` : ""}: ${why}`);
  } else {
    setFeed("live", "");
    $("feed").textContent = `live · ${age.toFixed(0)} s`;
  }
}

// ---------- drawing ----------
function onSnapshot(d) {
  S.lastSnap = d;
  const fol = $("followSel");
  const names = d.players.map((p) => p.name).sort();
  const cur = fol.value || S.follow;
  fol.length = 1;
  for (const n of names) fol.add(new Option(n, n));
  fol.value = names.includes(cur) ? cur : "";
  redraw();
  if (S.follow) {
    const p = d.players.find((q) => q.name.toLowerCase() === S.follow.toLowerCase());
    if (p) {
      if (p.map !== S.mapId && S.mapsById[p.map]) switchMap(p.map, false);
      pickFloorFor(p.pos[0], p.pos[1]);
      map.panTo(toLatLng(p.pos[0], p.pos[1]), { animate: true, duration: 0.8 });
    }
  }
  if (S.selected) refreshDetails(false);
}

function redraw() {
  const d = S.lastSnap;
  gPlayers.clearLayers(); gCreatures.clearLayers(); gTargets.clearLayers();
  if (!d) return;
  const showP = $("lyPlayers").checked, showC = $("lyCreatures").checked;
  const byGuid = {};
  if (showC) for (const c of d.creatures) {
    const [guid, entry, name, x, y, z, hp, alive, combat, target] = c;
    byGuid[guid] = c;
    const m = L.circleMarker(toLatLng(x, y), { renderer: canvas, radius: 3.5, weight: 1, color: "#000",
      fillColor: !alive ? "#777" : combat ? "#ff4a3c" : "#ffa23c", fillOpacity: alive ? 0.95 : 0.5 });
    m.bindTooltip(`${esc(name || "entry " + entry)} · ${hp ?? "?"}%`, { direction: "top" });
    m.on("click", () => select({ kind: "creature", guid }));
    gCreatures.addLayer(m);
  }
  if (showP) for (const p of d.players) {
    if (p.map !== S.mapId) continue;
    const real = !p.bot;
    const m = L.circleMarker(toLatLng(p.pos[0], p.pos[1]), { renderer: canvas,
      radius: real ? 8 : 6, weight: real ? 3 : 2,
      color: p.combat ? "#ff3030" : real ? "#ffffff" : "#111",
      fillColor: p.life === "alive" ? (CLASS_COLORS[p.class] || "#fff") : "#666", fillOpacity: 1 });
    m.bindTooltip(esc(p.name) + (p.life !== "alive" ? " (dead)" : "") + (p.tester_bot ? " [tester]" : p.bot ? " [bot]" : p.gm ? " [GM]" : ""),
      { permanent: true, direction: "right", offset: [8, 0], className: "lbl" });
    m.on("click", () => select({ kind: "player", name: p.name }));
    gPlayers.addLayer(m);
    if ($("lyTargets").checked && p.target) {
      const tg = parseTarget(p.target);
      const c = tg && byGuid[tg];
      const tp = c ? toLatLng(c[3], c[4]) : null;
      const tpl = !c && tg ? d.players.find((q) => q.guid === tg) : null;
      const to = tp || (tpl && toLatLng(tpl.pos[0], tpl.pos[1]));
      if (to) gTargets.addLayer(L.polyline([toLatLng(p.pos[0], p.pos[1]), to], { renderer: canvas, color: "#ff5a5a", weight: 1.5, dashArray: "4 4" }));
    }
  }
  updateLabels();
}

function parseTarget(hex) {
  try { const v = BigInt(hex); return Number(v & 0xffffffffn); } catch { return null; }
}

function updateLabels() {
  const show = $("lyLabels").checked && map.getZoom() >= 3;
  gPlayers.eachLayer((m) => { const t = m.getTooltip(); if (t) { show ? m.openTooltip() : m.closeTooltip(); } });
}

// ---------- details ----------
function select(sel) { S.selected = sel; refreshDetails(true); }
function clearSelection() { S.selected = null; $("details").hidden = true; gTrail.clearLayers(); }

async function refreshDetails(full) {
  const sel = S.selected;
  if (!sel) return;
  $("details").hidden = false;
  if (sel.kind === "creature") {
    const c = (S.lastSnap?.creatures || []).find((x) => x[0] === sel.guid);
    $("detTitle").textContent = c ? (c[2] || `entry ${c[1]}`) : "creature (gone)";
    if (c) $("detBody").innerHTML = table([["entry", c[1]], ["spawn guid", c[0]], ["HP", `${c[6]}%`], ["alive", c[7]],
      ["in combat", c[8]], ["target", c[9] ?? "–"], ["position", `${c[3]}, ${c[4]}, ${c[5]}`]]);
    return;
  }
  if (!full) {  // live refresh from the snapshot, without another request
    const p = (S.lastSnap?.players || []).find((q) => q.name.toLowerCase() === sel.name.toLowerCase());
    if (p) { const el = $("liveRows"); if (el) el.innerHTML = liveRows(p); }
    return;
  }
  const d = await api(`/api/${S.realm}/players/${encodeURIComponent(sel.name)}?events=15`);
  const p = d.player;
  $("detTitle").textContent = `${p.name}${p.online ? "" : " (offline)"}`;
  const cli = `farsight player ${S.realm} ${p.name}`;
  $("detBody").innerHTML = `
    <table><tbody id="liveRows">${p.online ? liveRows(p) : table([["level", p.level], ["map", p.map], ["zone", p.zone],
      ["last position", `${(+p.x).toFixed(1)}, ${(+p.y).toFixed(1)}`]], true)}</tbody></table>
    <div class="btns">
      <select id="trailMin">${[5, 15, 60, 240, 1440].map((m) => `<option value="${m}"${m === 15 ? " selected" : ""}>${m < 60 ? m + " min" : m / 60 + " h"}</option>`).join("")}</select>
      <button id="trailBtn">Show trail</button>
      <button id="followBtn">${S.follow === p.name ? "Stop following" : "Follow"}</button>
      <button id="copyBtn" title="${esc(cli)}">Copy CLI</button>
    </div>
    ${p.quests && p.quests.length ? `<h4>Quests</h4><ul>${p.quests.map((q) => `<li>${esc(q.title || q.id)} <code>${q.id} · ${esc(q.status)}</code></li>`).join("")}</ul>` : ""}
    <h4>Recent events</h4><ul>${(d.recent_events || []).slice().reverse().map((e) => `<li>${fmtT(e.t)} ${esc(evText(e))}</li>`).join("") || "<li>none</li>"}</ul>`;
  $("trailBtn").onclick = () => showTrail(p.name, +$("trailMin").value);
  $("followBtn").onclick = () => { S.follow = S.follow === p.name ? "" : p.name; $("followSel").value = S.follow; saveUrl(); refreshDetails(true); };
  $("copyBtn").onclick = () => navigator.clipboard && navigator.clipboard.writeText(cli);
}

function liveRows(p) {
  return table([
    ["level / class", `${p.level} ${p.race} ${p.class}`],
    ["who", p.tester_bot ? "tester bot" : p.bot ? "bot" : p.gm ? "GM" : "player"],
    ["HP", `${p.hp_pct}%${p.life !== "alive" ? " (" + p.life + ")" : ""}`],
    ["power", p.power_pct != null ? `${p.power_pct}%` : "–"],
    ["combat", p.combat ? "yes" : "no"],
    ["target", p.target || "–"], ["casting", p.spell || "–"],
    ["where", `${p.zone_name || p.zone}${p.area_name && p.area_name !== p.zone_name ? " · " + p.area_name : ""}`],
    ["map", `${p.map_name || p.map} (${p.map})`],
    ["position", p.pos ? p.pos.join(", ") : "–"],
  ], true);
}

function table(rows, bare) {
  const body = rows.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join("");
  return bare ? body : `<table><tbody>${body}</tbody></table>`;
}

async function showTrail(name, minutes) {
  const d = await api(`/api/${S.realm}/trail/${encodeURIComponent(name)}?minutes=${minutes}`);
  gTrail.clearLayers();
  const pts = d.points.filter((p) => p[1] === S.mapId);
  if (pts.length < 2) { gTrail.addLayer(L.marker(map.getCenter(), { opacity: 0 }).bindTooltip("no trail on this map", { permanent: true })); return; }
  const t0 = pts[0][0], t1 = pts[pts.length - 1][0];
  for (let i = 1; i < pts.length; i++) {
    const a = (pts[i][0] - t0) / Math.max(1, t1 - t0);
    gTrail.addLayer(L.polyline([toLatLng(pts[i - 1][3], pts[i - 1][4]), toLatLng(pts[i][3], pts[i][4])],
      { renderer: canvas, color: `hsl(${45 - a * 45}, 100%, ${35 + a * 25}%)`, weight: 3, opacity: 0.4 + a * 0.6 }));
  }
}

// ---------- spawns ----------
async function toggleSpawns() {
  const heat = $("lySpawnHeat").checked, pts = $("lySpawnPts").checked;
  if (!heat && S.spawnHeat) { map.removeLayer(S.spawnHeat); S.spawnHeat = null; }
  if (!pts) gSpawnPts.clearLayers();
  if (!heat && !pts) return;
  if (!S.spawns || S.spawns.map !== S.mapId) S.spawns = await api(`/api/${S.realm}/spawns?map=${S.mapId}`);
  if (heat && !S.spawnHeat) {
    S.spawnHeat = L.heatLayer(S.spawns.spawns.map((s) => { const ll = toLatLng(s[2], s[3]); return [ll.lat, ll.lng, 0.4]; }),
      { radius: 12, blur: 14, maxZoom: 6, minOpacity: 0.25 }).addTo(map);
  }
  if (pts) drawSpawnPoints();
}

// Crowded 50-yard cells (normal spawns only: no triggers, holiday or pool spawns) and duplicate spawns
// (same entry, same spot, same phase and difficulty), from the Phase 6 reports.
async function drawProblems() {
  gProblems.clearLayers();
  if (!$("lyProblems").checked || S.mapId == null) return;
  const mapId = S.mapId, realm = S.realm;
  const [dens, dup] = await Promise.all([
    api(`/api/${realm}/density?map=${mapId}&cell=50&top=1&grid=flagged`),
    api(`/api/${realm}/spawns/stacked?map=${mapId}&limit=500`)]);
  if (S.mapId !== mapId || S.realm !== realm || !$("lyProblems").checked) return;
  const half = dens.cell / 2;
  for (const [x, y, count, normal, flagged] of dens.grid) {
    if (!flagged) continue;
    gProblems.addLayer(L.rectangle([toLatLng(x - half, y - half), toLatLng(x + half, y + half)],
      { renderer: canvas, color: "#ff5a5a", weight: 1, fillOpacity: 0.25 })
      .bindTooltip(`${normal} spawns in this ${dens.cell}-yard square (${count} with triggers/holiday/pool)<br>
        zone median ${dens.median}, flagged at ${dens.threshold}`));
  }
  for (const g of dup.duplicates.list) {
    if (g.all_pooled_or_event || g.all_triggers) continue;
    const s = g.spawns[0];
    gProblems.addLayer(L.circleMarker(toLatLng(g.x, g.y), { renderer: canvas, radius: 5, weight: 2, color: "#ffb02e", fillOpacity: 0.2 })
      .bindTooltip(`${g.count}× ${esc(s.name || "entry " + s.entry)} on one spot<br>guids ${g.spawns.slice(0, 6).map((m) => m.guid).join(", ")}${g.count > 6 ? "…" : ""}`));
  }
}

function drawSpawnPoints() {
  gSpawnPts.clearLayers();
  if (!S.spawns || map.getZoom() < 6) return;
  const b = map.getBounds();
  let n = 0;
  for (const s of S.spawns.spawns) {
    const ll = toLatLng(s[2], s[3]);
    if (!b.contains(ll)) continue;
    if (++n > 3000) break;
    gSpawnPts.addLayer(L.circleMarker(ll, { renderer: canvas, radius: 2.5, weight: 0, fillColor: "#7ec8ff", fillOpacity: 0.9 })
      .bindTooltip(`${esc(s[5] || "entry " + s[1])} · entry ${s[1]} · spawn ${s[0]}`));
  }
}

// ---------- events ----------
function evText(e) {
  const who = e.name ? e.name + " " : "";
  switch (e.type) {
    case "kill": return `${who}killed ${e.creature_name || "entry " + e.entry}`;
    case "killed_by_creature": return `${who}was killed by ${e.creature_name || "entry " + e.entry}`;
    case "death": return `${who}died`;
    case "loot": return `${who}looted ${e.item_name || "item " + e.item}${e.count > 1 ? " x" + e.count : ""}`;
    case "quest_accept": return `${who}accepted ${e.quest_title || e.quest}`;
    case "quest_status": return `${who}${e.quest_title || e.quest}: ${e.status_name || e.status}`;
    case "quest_reward": return `${who}turned in ${e.quest_title || e.quest}`;
    case "level": return `${who}reached level ${e.level}`;
    case "zone": return `${who}entered ${e.zone_name || "zone " + e.zone}`;
    case "map": return `${who}entered ${e.map_name || "map " + e.map}`;
    case "encounter": return `boss ${e.boss} on ${e.map_name || e.map}: ${e.state_name || e.state}`;
    case "login": return `${who}logged in`;
    case "logout": return `${who}logged out`;
    case "realm_up": return `worldserver started (${e.rev || "?"})`;
    case "server_exit": return `worldserver exited: ${e.exit}`;
    case "crash": return `worldserver CRASHED (${e.signal || e.status})`;
    default: return `${who}${e.type}`;
  }
}

function addEvents(list, live) {
  for (const e of list) S.events.push(e);
  if (S.events.length > 500) S.events.splice(0, S.events.length - 500);
  renderEvents();
}

function renderEvents() {
  const f = $("evFilter").value.trim().toLowerCase();
  const items = S.events.slice().reverse().filter((e) => !f || e.type.includes(f) || (e.name || "").toLowerCase().includes(f)).slice(0, 200);
  $("events").innerHTML = items.map((e, i) => `<li data-i="${S.events.indexOf(e)}" class="${BAD_EVENTS.has(e.type) ? "bad" : ""}">
    <span class="t">${fmtT(e.t)}</span><span class="ty">${esc(e.type)}</span>${esc(evText(e))}</li>`).join("");
}

$("events").addEventListener("click", async (ev) => {
  const li = ev.target.closest("li");
  if (!li) return;
  const e = S.events[+li.dataset.i];
  if (!e || !e.name) return;
  const minutes = Math.max(2, (Date.now() - e.t) / 60000 + 1);
  const d = await api(`/api/${S.realm}/trail/${encodeURIComponent(e.name)}?minutes=${minutes.toFixed(1)}`);
  let best = null;
  for (const p of d.points) if (!best || Math.abs(p[0] - e.t) < Math.abs(best[0] - e.t)) best = p;
  if (!best) { select({ kind: "player", name: e.name }); return; }
  if (best[1] !== S.mapId && S.mapsById[best[1]]) switchMap(best[1], false);
  const ll = toLatLng(best[3], best[4]);
  map.setView(ll, Math.max(map.getZoom(), 6));
  const flash = L.circleMarker(ll, { radius: 14, color: "#ffd23c", weight: 3, fill: false }).addTo(map);
  setTimeout(() => map.removeLayer(flash), 2500);
  select({ kind: "player", name: e.name });
});

init().catch((e) => { setFeed("down", "Could not load: " + e.message); });
