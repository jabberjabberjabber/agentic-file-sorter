"use strict";
// Slopticopter's window. Everything here is a view of what the Go side knows:
// the inventory (scanned), the plan (from the server's rules), and the
// transcript (every event of the run, appended as it happens).

const $ = (s, el = document) => el.querySelector(s);
const el = (tag, cls, text) => {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
};
const fmt = n => (n ?? 0).toLocaleString("en-US");
const bytes = n => {
  n = n || 0;
  for (const u of ["B", "KB", "MB", "GB", "TB"]) {
    if (n < 1024 || u === "TB") return u === "B" ? `${n} B` : `${n.toFixed(n < 10 ? 1 : 0)} ${u}`;
    n /= 1024;
  }
};
const secs = s => s < 60 ? `${s.toFixed(s < 10 ? 1 : 0)}s` : s < 3600 ? `${Math.floor(s / 60)}m ${Math.round(s % 60)}s` : `${Math.floor(s / 3600)}h ${Math.round(s % 3600 / 60)}m`;
const lower = s => (s || "").toLowerCase();
async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : { method: "POST", body: JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

const S = {
  st: {},             // last /api/state
  inv: null,          // {root, dirs: [[parent, name, files, bytes, totFiles, totBytes, exts]], files}
  paths: [],          // dir id -> path (forward slashes)
  byPath: new Map(),  // lowercased path -> dir id
  plan: null,
  events: [],         // transcript
  toolsAt: new Map(), // lowercased folder -> [tool event]
  reason: new Map(),  // call id -> {reasoning, content}
  callEls: new Map(), // call id -> chip
  logEls: new Map(),  // call id -> toollog row
  seen: new Set(),    // lowercased folders the agent looked at
  active: null,       // folder of the running tool
  sel: null,          // {kind: "orig"|"prop"|"unassigned", id}
  openOrig: new Set([0]),
  openProp: new Set(),
  origRows: new Map(),
  live: null,         // the turn being streamed
};

// ------------------------------------------------------------------ splash

const JOKES = [
  "Hovering over your files. Touching none of them.",
  "Airlifting decades of downloads to higher ground.",
  "No files were harmed in the making of this tree. The originals stay exactly where they are.",
  "Sorting your slop so future-you doesn't have to.",
  "Rotor spinning means the model is thinking. Rotor still means it's your move.",
  "Now cleared for low-altitude folder flyovers.",
];
function splash(show) {
  const s = $("#splash");
  if (!show || sessionStorage.splashed) return;
  sessionStorage.splashed = 1;
  $("#splash-joke").textContent = JOKES[Math.floor(Math.random() * JOKES.length)];
  s.hidden = false;
  const done = () => { s.classList.add("out"); setTimeout(() => s.hidden = true, 500); };
  s.onclick = done;
  setTimeout(done, 2200);
}

// ------------------------------------------------------------------ state

async function refreshState() {
  try { S.st = await api("/api/state"); } catch { return; }
  const st = S.st;
  $("#tree-btn").textContent = st.tree || "Choose a folder…";
  $("#tree-btn").title = st.tree ? `${st.tree}\nState: ${st.state_dir || ""}` : "Choose the folder to sort";
  setState(st.state || (st.tree ? "starting" : "ready"), st.detail || (st.tree ? "" : "Choose a folder to sort."));
  showSetup(st.setup);
  $("#model-name").textContent = st.model || st.settings?.model || "no model";
  showAsk(st.asking);
  renderStats();
  renderCtx();
}

function setState(state, detail) {
  S.st.state = state; S.st.detail = detail;
  const pill = $("#state-pill");
  const words = { ready: "ready", thinking: "thinking", tool: "working", paused: "paused", waiting: "server down",
    asking: "question", your_turn: "your turn", connecting: "connecting", starting: "starting", error: "error" };
  pill.textContent = words[state] || state;
  pill.className = "pill " + state;
  $("#state-detail").textContent = detail || "";
  $("#state-detail").title = detail || "";
  const has = !!S.st.tree;
  const running = ["thinking", "tool", "connecting", "starting", "waiting", "asking", "your_turn"].includes(state);
  $("#btn-start").hidden = !(has && !S.st.started && state === "ready");
  $("#btn-pause").hidden = !(has && running);
  $("#btn-resume").hidden = !(has && state === "paused");
  $("#btn-continue").hidden = state !== "your_turn";
  const rotor = $("#rotor");
  rotor.classList.toggle("spin", state === "thinking");
  rotor.classList.toggle("tool", state === "tool");
}

function showSetup(text) {
  const s = $("#setup");
  s.hidden = !text;
  s.textContent = text || "";
}

function renderCtx() {
  const st = S.st, w = st.window || 0, used = st.stats?.used || st.used || 0;
  const reset = st.settings?.context_reset_at || 0.85;
  $("#ctx-fill").style.width = w ? `${Math.min(100, 100 * used / w)}%` : "0";
  $("#ctx-mark").style.left = `${reset * 100}%`;
  const tps = st.stats?.tps ? `· ${st.stats.tps.toFixed(0)} tok/s` : "";
  $("#tps").textContent = w ? `${tps} · ${fmt(used)} / ${fmt(w)}` : tps;
}

function stat(k, v, cls, title) {
  const d = el("div", "stat" + (cls ? " " + cls : ""));
  if (title) d.title = title;
  const vv = el("span", "v");
  if (v instanceof Node) vv.append(v); else vv.textContent = v;
  d.append(vv, el("span", "k", k));
  return d;
}

function renderStats() {
  const box = $("#stats");
  box.textContent = "";
  const st = S.st, p = S.plan, total = S.inv?.files || 0;
  if (!st.tree) { box.append(stat("files", "—")); return; }
  const placed = p?.placed || 0;
  const pct = total ? 100 * placed / total : 0;
  const big = el("div", "stat big");
  big.title = "Files a rule places somewhere. The agent's own sense of 'done' is in the estimate.";
  big.append(el("span", "v", `${fmt(placed)} of ${fmt(total)} placed · ${pct.toFixed(1)}%`));
  const bar = el("div", "bar"); const fill = el("i"); fill.style.width = pct + "%"; bar.append(fill);
  big.append(bar);
  box.append(big);
  box.append(stat("rules", fmt(p?.rules?.length || 0)));
  const fd = S.find;
  if (fd?.score != null) {
    box.append(stat(`findability · ${fd.band.toLowerCase()}`, `${fd.score.toFixed(1)}  (was ${fd.original.toFixed(1)})`,
      "score-" + fd.band.replace(/ /g, "-"),
      `How cheaply a person browsing finds a file, against the best tree the same files could have (100).\n` +
      `Average ${fd.mean_bits} bits to reach a file now, ${fd.original_bits} in the original; the ideal is about ${fd.floor_bits}.\n` +
      `The agent sees only the word (${fd.band}) and the weakest folders:\n` + (fd.weakest || []).slice(0, 5).join("\n")));
  }
  const c = st.stats?.calls || {};
  box.append(stat("survey · inspect · assign", `${c.survey || 0} · ${c.inspect || 0} · ${c.assign || 0}`));
  const s = st.stats || {};
  box.append(stat("model · tools", `${secs(s.model_secs || 0)} · ${secs(s.tool_secs || 0)}`,
    "", "Time spent generating, and time spent in tool calls"));
  box.append(stat("turns", fmt(s.turns || 0)));
  box.append(stat("generated", fmt(s.generated || 0) + " tok"));
  if (s.resets) box.append(stat("fresh starts", s.resets, "", "Clean conversations begun when the context filled"));
  if (s.server_waits) box.append(stat("server outages", s.server_waits));
  if (s.loops) box.append(stat("loops cut", s.loops, "", "Times the model got stuck repeating itself and was asked again"));
  if (S.events.length) {
    const t0 = new Date(S.events[0].data.t);
    box.append(stat("since start", secs((Date.now() - t0) / 1000)));
  }
}

// --------------------------------------------------------------- inventory

async function loadInventory() {
  S.inv = await api("/api/inventory");
  S.paths = []; S.byPath = new Map();
  const root = (S.inv.root || "").replace(/\\/g, "/").replace(/\/$/, "");
  S.inv.dirs.forEach((d, i) => {
    S.paths[i] = d[0] < 0 ? root : S.paths[d[0]] + "/" + d[1];
    S.byPath.set(lower(S.paths[i]), i);
  });
  S.children = S.inv.dirs.map(() => []);
  S.inv.dirs.forEach((d, i) => { if (d[0] >= 0) S.children[d[0]].push(i); });
  S.openOrig = new Set([0]);
  renderOrig();
}

async function loadFindability() {
  try { S.find = await api("/api/findability"); } catch { return; }
  // Points lost in each proposed folder and everything below it.
  S.heat = new Map();
  for (const [p, v] of Object.entries(S.find.heat || {})) {
    let k = lower(p);
    while (true) {
      S.heat.set(k, (S.heat.get(k) || 0) + v);
      const i = k.lastIndexOf("/");
      if (i < 0) break;
      k = k.slice(0, i);
    }
  }
  renderStats();
  if (S.plan) renderProp();
}

async function loadPlan() {
  try { S.plan = await api("/api/plan"); } catch { return; }
  if (!S.plan?.nodes) S.plan = null;
  if (S.plan) {
    S.ruleById = new Map(S.plan.rules.map(r => [r.id, r]));
    S.propChildren = S.plan.nodes.map(n => n.c || []);
  }
  updateOrigRows();
  renderProp();
  renderStats();
  if (S.sel) showDetail(S.sel, true);
}

function dirIdFor(folder) {
  let k = lower(folder).replace(/\\/g, "/").replace(/\/$/, "");
  while (k) {
    if (S.byPath.has(k)) return S.byPath.get(k);
    const i = k.lastIndexOf("/");
    if (i < 0) break;
    k = k.slice(0, i);
  }
  return 0;
}

// ------------------------------------------------------------ original tree

function renderOrig() {
  const box = $("#orig-tree");
  box.textContent = "";
  S.origRows = new Map();
  if (!S.inv?.dirs.length) return;
  box.append(origNode(0, 0));
}

function origNode(id, depth) {
  const d = S.inv.dirs[id];
  const node = el("div", "node");
  const row = el("div", "row");
  row.style.setProperty("--d", depth);
  const kids = S.children[id];
  const caret = el("span", "caret", kids.length ? (S.openOrig.has(id) ? "▾" : "▸") : "");
  const name = el("span", "name", d[1]);
  const meta = el("span", "meta");
  row.append(caret, name, meta);
  node.append(row);
  S.origRows.set(id, row);
  fillOrigRow(id);
  caret.onclick = e => { e.stopPropagation(); toggleOrig(id, node, depth); };
  row.onclick = () => select({ kind: "orig", id });
  row.ondblclick = () => toggleOrig(id, node, depth);
  if (S.openOrig.has(id) && kids.length) {
    const box = el("div", "kids");
    for (const k of sortedKids(kids)) box.append(origNode(k, depth + 1));
    node.append(box);
  }
  return node;
}

function sortedKids(kids) {
  return [...kids].sort((a, b) => S.inv.dirs[b][4] - S.inv.dirs[a][4] || lower(S.inv.dirs[a][1]).localeCompare(lower(S.inv.dirs[b][1])));
}

function toggleOrig(id, node, depth) {
  if (!S.children[id].length) return;
  const kids = node.querySelector(":scope > .kids");
  if (kids) { kids.remove(); S.openOrig.delete(id); }
  else {
    S.openOrig.add(id);
    const box = el("div", "kids");
    for (const k of sortedKids(S.children[id])) box.append(origNode(k, depth + 1));
    node.append(box);
  }
  node.querySelector(":scope > .row > .caret").textContent = S.openOrig.has(id) ? "▾" : "▸";
}

function fillOrigRow(id) {
  const row = S.origRows.get(id);
  if (!row) return;
  const d = S.inv.dirs[id];
  const tot = d[4], placed = S.plan?.assigned?.[id] || 0;
  row.classList.toggle("full", tot > 0 && placed >= tot);
  row.classList.toggle("partly", placed > 0 && placed < tot);
  row.classList.toggle("sel", S.sel?.kind === "orig" && S.sel.id === id);
  row.classList.toggle("active", S.active != null && lower(S.active) === lower(S.paths[id]));
  const name = row.querySelector(".name");
  name.classList.toggle("seen", S.seen.has(lower(S.paths[id])));
  name.textContent = d[1];
  const going = S.plan?.going?.[id];
  // Only when most of the folder goes one way; a mixed folder has no one answer.
  if (going != null && going > 0 && (S.plan.going_n?.[id] || 0) * 2 > tot) {
    const g = el("span", "going", "→ " + propPath(going));
    name.append(g);
  }
  const meta = row.querySelector(".meta");
  meta.textContent = "";
  const mini = el("span", "mini"); const f = el("i"); f.style.width = (tot ? 100 * placed / tot : 0) + "%"; mini.append(f);
  meta.append(el("span", null, fmt(tot)), mini);
  row.title = `${S.paths[id]}\n${fmt(tot)} files, ${bytes(d[5])}; ${fmt(placed)} placed\n${d[6] || ""}`;
}

function updateOrigRows() { for (const id of S.origRows.keys()) fillOrigRow(id); }

function revealOrig(id) {
  const chain = [];
  for (let i = id; i >= 0; i = S.inv.dirs[i][0]) chain.unshift(i);
  let changed = false;
  for (const i of chain.slice(0, -1)) if (!S.openOrig.has(i)) { S.openOrig.add(i); changed = true; }
  if (changed) renderOrig();
  S.origRows.get(id)?.scrollIntoView({ block: "nearest" });
}

$("#orig-filter").oninput = e => {
  const q = lower(e.target.value.trim());
  if (q.length < 2) return;
  const hit = S.paths.findIndex((p, i) => i > 0 && lower(S.inv.dirs[i][1]).includes(q));
  if (hit > 0) { revealOrig(hit); select({ kind: "orig", id: hit }); }
};

// ------------------------------------------------------------ proposed tree

function propPath(id) {
  const parts = [];
  for (let i = id; i > 0; i = S.plan.nodes[i].p) parts.unshift(S.plan.nodes[i].n);
  return parts.join("/");
}

function renderProp() {
  const box = $("#prop-tree");
  box.textContent = "";
  if (!S.plan) { box.append(el("div", "sys", "Nothing placed yet.")); return; }
  const top = sortedProp(S.propChildren[0]);
  for (const k of top) box.append(propNode(k, 0));
  const un = S.inv ? S.inv.files - S.plan.placed : 0;
  if (un > 0) {
    const node = el("div", "node unassigned-node");
    const row = el("div", "row");
    row.style.setProperty("--d", 0);
    const meta = el("span", "meta", fmt(un));
    const lost = S.heat?.get("_unassigned") || 0;
    if (lost >= 0.3) { const h = el("span", "heat", `−${lost.toFixed(1)}`); h.style.setProperty("--h", Math.min(1, lost / 5)); meta.prepend(h); }
    row.append(el("span", "caret", ""), el("span", "name", "_Unassigned (not placed yet)"), meta);
    row.onclick = () => select({ kind: "unassigned" });
    if (S.sel?.kind === "unassigned") row.classList.add("sel");
    node.append(row);
    box.append(node);
  }
  $("#prop-hint").textContent = `${fmt(S.plan.nodes.length - 1)} folders from ${fmt(S.plan.rules.length)} rules`;
}

function sortedProp(kids) {
  return [...kids].sort((a, b) => lower(S.plan.nodes[a].n).localeCompare(lower(S.plan.nodes[b].n)));
}

function propNode(id, depth) {
  const n = S.plan.nodes[id];
  const node = el("div", "node");
  const row = el("div", "row");
  row.style.setProperty("--d", depth);
  const kids = S.propChildren[id];
  const key = propPath(id);
  const open = S.openProp.has(key);
  const caret = el("span", "caret", kids.length ? (open ? "▾" : "▸") : "");
  const meta = el("span", "meta", `${fmt(n.f)} · ${bytes(n.b)}`);
  const lost = S.heat?.get(lower(key)) || 0;
  if (lost >= 0.3) {
    const h = el("span", "heat", `−${lost.toFixed(1)}`);
    h.style.setProperty("--h", Math.min(1, lost / 5));
    h.title = `${lost.toFixed(2)} findability points lost in here`;
    meta.prepend(h);
  }
  row.append(caret, el("span", "name", n.n), meta);
  row.title = `${key}\n${fmt(n.f)} files, ${bytes(n.b)}`;
  if (S.sel?.kind === "prop" && S.sel.id === id) row.classList.add("sel");
  node.append(row);
  const toggle = () => {
    if (!kids.length) return;
    const k = node.querySelector(":scope > .kids");
    if (k) { k.remove(); S.openProp.delete(key); }
    else { S.openProp.add(key); node.append(propKids(id, depth)); }
    caret.textContent = S.openProp.has(key) ? "▾" : "▸";
  };
  caret.onclick = e => { e.stopPropagation(); toggle(); };
  row.onclick = () => select({ kind: "prop", id });
  row.ondblclick = toggle;
  if (open && kids.length) node.append(propKids(id, depth));
  return node;
}

function propKids(id, depth) {
  const box = el("div", "kids");
  for (const k of sortedProp(S.propChildren[id])) box.append(propNode(k, depth + 1));
  return box;
}

function revealProp(id) {
  for (let i = S.plan.nodes[id].p; i > 0; i = S.plan.nodes[i].p) S.openProp.add(propPath(i));
  renderProp();
  const rows = $("#prop-tree").querySelectorAll(".row.sel");
  rows[0]?.scrollIntoView({ block: "nearest" });
}

// ------------------------------------------------------------------ detail

function select(sel) {
  S.sel = sel;
  updateOrigRows();
  for (const r of $("#prop-tree").querySelectorAll(".row.sel")) r.classList.remove("sel");
  if (sel.kind === "prop") revealProp(sel.id);
  if (sel.kind === "unassigned") renderProp();
  showDetail(sel);
}

let detailSeq = 0;
async function showDetail(sel, quiet) {
  const box = $("#detail");
  const seq = ++detailSeq;
  const keepScroll = quiet ? box.scrollTop : 0;
  if (sel.kind === "orig") {
    const frag = origDetail(sel.id);
    box.textContent = ""; box.append(frag); box.scrollTop = keepScroll;
    try {
      const f = await api(`/api/folder?id=${sel.id}`);
      if (seq === detailSeq) fillFiles(f);
    } catch { }
  } else if (sel.kind === "prop") {
    box.textContent = ""; box.append(propDetail(sel.id)); box.scrollTop = keepScroll;
  } else {
    box.textContent = ""; box.append(unassignedDetail()); box.scrollTop = keepScroll;
  }
}

function h3(t) { return el("h3", null, t); }
function kv(pairs) {
  const d = el("div", "kv");
  for (const [k, v] of pairs) {
    d.append(el("span", "k", k));
    const vv = el("span", "v");
    if (v instanceof Node) vv.append(v); else vv.textContent = v;
    d.append(vv);
  }
  return d;
}

function origDetail(id) {
  const d = S.inv.dirs[id], path = S.paths[id];
  $("#detail-title").textContent = d[1];
  $("#detail-hint").textContent = "original folder";
  const f = document.createDocumentFragment();
  const p = el("div", "path", path.replace(/\//g, "\\"));
  const open = el("button", null, "Open in Explorer");
  open.style.marginTop = "5px";
  open.onclick = () => fetch("/api/reveal?path=" + encodeURIComponent(path));
  f.append(p, open);
  const placed = S.plan?.assigned?.[id] || 0;
  f.append(h3("Contents"), kv([
    ["Files here", `${fmt(d[2])} (${bytes(d[3])})`],
    ["With subfolders", `${fmt(d[4])} (${bytes(d[5])}) in ${fmt(countDirs(id))} folders`],
    ["Types here", d[6] || "—"],
    ["Placed", `${fmt(placed)} of ${fmt(d[4])}`],
  ]));

  // Where this folder's own files go.
  if (S.plan) {
    const dests = [];
    S.plan.nodes.forEach((n, i) => { const c = n.s?.[id]; if (c) dests.push([i, c]); });
    dests.sort((a, b) => b[1] - a[1]);
    if (dests.length) {
      f.append(h3("Its files go to"));
      const chips = el("div", "chips");
      for (const [i, c] of dests.slice(0, 30)) {
        const ch = el("span", "chip link", `${propPath(i)} · ${fmt(c)}`);
        ch.onclick = () => select({ kind: "prop", id: i });
        chips.append(ch);
      }
      f.append(chips);
    }
    const lp = lower(path);
    const rules = S.plan.rules.filter(r => lower(r.base) === lp || lower(r.base).startsWith(lp + "/"));
    if (rules.length) {
      f.append(h3(`Rules made here (${rules.length})`));
      for (const r of rules.slice(0, 60)) f.append(ruleEl(r));
    }
  }

  const evs = S.toolsAt.get(lower(path)) || [];
  f.append(h3(evs.length ? `What the agent did here (${evs.length})` : "The agent hasn't looked here yet"));
  for (const ev of evs) f.append(toolEvEl(ev));
  let below = 0;
  const lp = lower(path) + "/";
  for (const [k, v] of S.toolsAt) if (k.startsWith(lp)) below += v.length;
  if (below) f.append(el("div", "sys", `${below} more calls in folders below this one.`));

  const files = el("div"); files.id = "detail-files";
  files.append(h3("Files here"), el("div", "sys", "loading…"));
  f.append(files);
  return f;
}

function countDirs(id) {
  let n = 0;
  const stack = [id];
  while (stack.length) { const i = stack.pop(); n++; stack.push(...S.children[i]); }
  return n - 1;
}

function fillFiles(res) {
  const box = $("#detail-files");
  if (!box) return;
  box.textContent = "";
  const facts = new Map(), tags = new Map();
  if (res.facts) {
    for (const r of res.facts.facts || []) facts.set(r.name, r);
    for (const r of res.facts.tags || []) tags.set(r.name, r.tags);
  }
  const files = res.files || [];
  box.append(h3(files.length ? `Files here${files.length >= 200 ? " (first 200)" : ""}` : "No files directly here"));
  if (res.facts_error) box.append(el("div", "sys", "What extraction learned isn't shown: " + res.facts_error));
  if (!files.length) return;
  const t = el("table", "facts");
  const hd = el("tr"); for (const c of ["name", "what it is", "size", "date"]) hd.append(el("th", null, c));
  t.append(hd);
  for (const [name, size, date] of files) {
    const tr = el("tr");
    const n = el("td"); n.append(el("div", null, name));
    tr.append(n);
    const w = el("td");
    const fx = facts.get(name);
    if (fx) {
      w.append(el("div", "subj", [fx.doc_type, fx.subject].filter(Boolean).join(": ")));
      if (fx.keywords?.length) w.append(el("div", "kw", fx.keywords.join(", ")));
      w.title = `method: ${fx.method || "?"}${fx.languages?.length ? ", " + fx.languages.join(" ") : ""}`;
    } else if (tags.get(name)) {
      w.append(el("div", "kw", summarizeTags(tags.get(name))));
    }
    tr.append(w, el("td", "num", bytes(size)), el("td", "num", date));
    t.append(tr);
  }
  box.append(t);
}

function summarizeTags(s) {
  try {
    const o = JSON.parse(s);
    return Object.entries(o).slice(0, 6).map(([k, v]) => `${k}: ${v}`).join(" · ");
  } catch { return s.slice(0, 200); }
}

function ruleEl(r) {
  const d = el("div", "rule");
  const top = el("div");
  top.append(el("code", null, r.match), el("span", null, "  →  "), el("code", null, r.dest));
  if (r.dest !== r.expanded) top.append(el("span", "kw", `  (${r.expanded})`));
  d.append(top);
  d.append(el("div", "why", `${r.why || "no reason given"} — ${fmt(r.files)} files${r.priority ? ", priority " + r.priority : ""}`));
  return d;
}

function propDetail(id) {
  const n = S.plan.nodes[id];
  const path = propPath(id);
  $("#detail-title").textContent = n.n;
  $("#detail-hint").textContent = "proposed folder";
  const f = document.createDocumentFragment();
  f.append(el("div", "path", path));
  const here = S.find?.heat ? Object.entries(S.find.heat).find(([k]) => lower(k) === lower(path))?.[1] || 0 : null;
  f.append(h3("Contents"), kv([
    ...(here != null ? [["Findability lost", `${here.toFixed(2)} points here, ${(S.heat.get(lower(path)) || 0).toFixed(2)} with subfolders`]] : []),
    ["Files directly here", fmt(n.d)],
    ["With subfolders", `${fmt(n.f)} (${bytes(n.b)})`],
    ["Subfolders", fmt((n.c || []).length)],
  ]));
  const rules = Object.entries(n.r || {}).sort((a, b) => b[1] - a[1]);
  if (rules.length) {
    f.append(h3("Placed here by"));
    for (const [rid] of rules) { const r = S.ruleById.get(+rid); if (r) f.append(ruleEl(r)); }
  }
  const src = Object.entries(n.s || {}).sort((a, b) => b[1] - a[1]);
  if (src.length) {
    f.append(h3("Comes from"));
    const chips = el("div", "chips");
    for (const [did, c] of src.slice(0, 40)) {
      const ch = el("span", "chip link", `${S.paths[did].slice(S.paths[0].length) || "/"} · ${fmt(c)}`);
      ch.onclick = () => { revealOrig(+did); select({ kind: "orig", id: +did }); };
      chips.append(ch);
    }
    f.append(chips);
  }
  // Rules made via a shortcut that expands here or below.
  const kids = (n.c || []).map(k => S.plan.nodes[k]).sort((a, b) => b.f - a.f);
  if (kids.length) {
    f.append(h3("Biggest subfolders"));
    f.append(kv(kids.slice(0, 15).map(k => [k.n, `${fmt(k.f)} files · ${bytes(k.b)}`])));
  }
  return f;
}

function unassignedDetail() {
  $("#detail-title").textContent = "Not placed yet";
  $("#detail-hint").textContent = "files no rule covers";
  const f = document.createDocumentFragment();
  const d = S.inv.dirs;
  const direct = d.map((x, i) => {
    let a = S.plan?.assigned?.[i] || 0;
    for (const k of S.children[i]) a -= S.plan?.assigned?.[k] || 0;
    return [i, x[2] - a];
  }).filter(x => x[1] > 0).sort((a, b) => b[1] - a[1]);
  const total = direct.reduce((s, x) => s + x[1], 0);
  f.append(el("div", "path", `${fmt(total)} files in ${fmt(direct.length)} folders`));
  f.append(h3("Most files waiting"));
  const chips = el("div", "chips");
  for (const [i, c] of direct.slice(0, 60)) {
    const ch = el("span", "chip link", `${S.paths[i].slice(S.paths[0].length) || "/"} · ${fmt(c)}`);
    ch.onclick = () => { revealOrig(i); select({ kind: "orig", id: i }); };
    chips.append(ch);
  }
  f.append(chips);
  return f;
}

function prettyResult(text) {
  try { return JSON.stringify(JSON.parse(text), null, 1); } catch { return text; }
}

function toolEvEl(ev) {
  const d = el("div", "ev");
  const h = el("div", "h");
  h.append(el("span", "n", ev.name), el("span", "a", argsText(ev.args)), el("span", "t", `${secs(ev.secs || 0)} · ${new Date(ev.t).toLocaleTimeString([], { hour12: false })}`));
  d.append(h);
  const why = S.reason.get(ev.id);
  if (why) d.append(el("div", "why", tail(why, 600)));
  h.onclick = () => {
    const pre = d.querySelector("pre");
    if (pre) pre.remove();
    else d.append(el("pre", null, prettyResult(ev.result)));
  };
  return d;
}

function tail(s, n) { s = s.trim(); return s.length > n ? "…" + s.slice(-n) : s; }
function argsText(a) {
  if (!a) return "";
  return Object.entries(a).map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`).join("  ");
}

// ------------------------------------------------------------------ stream

function stream() { return $("#stream"); }
function follow() {
  if ($("#follow").checked) { const s = stream(); s.scrollTop = s.scrollHeight; }
}
$("#show-thinking").onchange = e => document.body.classList.toggle("nothink", !e.target.checked);

function addUser(text, label) {
  const d = el("div", "user");
  d.append(el("div", "who", label || "You"), el("div", null, text));
  stream().append(d);
}
function addSys(text, bad) { stream().append(el("div", "sys" + (bad ? " bad" : ""), text)); }

function turnEl() {
  const t = el("div", "turn");
  t.think = el("div", "think"); t.say = el("div", "say"); t.calls = el("div", "calls"); t.meta = el("div", "turnmeta");
  t.append(t.think, t.say, t.calls, t.meta);
  return t;
}

function fillTurn(t, d, history) {
  pending = { reasoning: "", content: "" };
  const r = d.reasoning || "";
  t.think.textContent = r.length > LIVE_MAX ? "…" + r.slice(-LIVE_MAX) : r;
  t.think.hidden = !d.reasoning;
  if (history && d.reasoning && d.reasoning.length > 280) {
    t.think.classList.add("folded");
    t.think.onclick = () => t.think.classList.toggle("folded");
  }
  t.say.textContent = d.content || "";
  t.say.hidden = !d.content;
  t.calls.textContent = "";
  for (const c of d.calls || []) {
    let args = c.args;
    try { args = argsText(JSON.parse(c.args)); } catch { }
    const chip = el("span", "call", `${c.name}  ${args}`);
    chip.title = c.args;
    chip.onclick = () => openCall(c.id);
    t.calls.append(chip);
    S.callEls.set(c.id, chip);
    S.reason.set(c.id, d.reasoning || d.content || "");
  }
  const m = [];
  if (d.secs) m.push(secs(d.secs));
  if (d.completion_tokens) m.push(`${fmt(d.completion_tokens)} tokens`);
  if (d.tps) m.push(`${d.tps.toFixed(0)} tok/s`);
  if (d.prompt_tokens) m.push(`context ${fmt(d.prompt_tokens)}`);
  t.meta.textContent = m.join(" · ");
}

function openCall(id) {
  const ev = S.events.find(e => e.kind === "tool" && e.data.id === id)?.data;
  if (!ev) return;
  const did = dirIdFor(ev.folder || S.paths[0]);
  revealOrig(did);
  select({ kind: "orig", id: did });
}

function toolLogRow(d, running) {
  let r = S.logEls.get(d.id);
  if (!r) {
    r = el("div", "tl");
    S.logEls.set(d.id, r);
    $("#toollog").append(r);
  }
  r.textContent = "";
  const err = !running && isErr(d.result);
  r.className = "tl" + (running ? " run" : "") + (err ? " err" : "");
  const sc = el("span", "sc" + (d.secs > 10 ? " slow" : ""), running ? "…" : secs(d.secs || 0));
  r.append(el("span", "tm", new Date(d.t || Date.now()).toLocaleTimeString([], { hour12: false })),
    el("span", "nm", d.name), el("span", "ar", argsText(d.args)), sc);
  r.title = running ? "running" : `${(d.result || "").length.toLocaleString()} characters back`;
  r.onclick = () => openCall(d.id);
  const log = $("#toollog");
  log.scrollTop = log.scrollHeight;
}

function isErr(result) {
  if (!result) return false;
  if (/^(ERROR|SKIPPED|DENIED)/.test(result)) return true;
  return /^\{"error"/.test(result.trim());
}

function noteTool(d) {
  const k = lower(d.folder || "");
  if (!k) return;
  if (!S.toolsAt.has(k)) S.toolsAt.set(k, []);
  S.toolsAt.get(k).push(d);
  if (["survey", "inspect"].includes(d.name)) S.seen.add(k);
}

function applyEvent(kind, d, history) {
  switch (kind) {
    case "user":
      if (d.fresh) addSys(d.why ? `— Clean conversation (${d.why}). The rules so far stay in the index. —` : "— New conversation —");
      addUser(d.text, d.fresh ? "First message" : "You");
      break;
    case "notes": break;
    case "queued": addSys(`Queued for the agent: “${d.text}”`); break;
    case "ask":
      { const q = el("div", "user"); q.append(el("div", "who", "The agent asks"), el("div", null, d.question)); stream().append(q); }
      break;
    case "answer": addUser(d.text, "Your answer"); break;
    case "error": addSys(d.text, true); break;
    case "model": addSys(`Model ${d.model} at ${d.url}, ${d.window ? fmt(d.window) + " tokens of context" : "context size unknown"}.`); break;
    case "prompt": if (d.source) addSys(`Instructions from ${d.source}`); break;
    case "assistant": {
      let t = !history && S.live ? S.live : null;
      if (!t) { t = turnEl(); stream().append(t); }
      t.classList.remove("cursor");
      fillTurn(t, d, history);
      S.live = null;
      break;
    }
    case "tool": {
      noteTool(d);
      const chip = S.callEls.get(d.id);
      if (chip) { chip.classList.remove("run"); chip.classList.toggle("err", isErr(d.result)); chip.title = d.result.slice(0, 600); }
      toolLogRow(d, false);
      break;
    }
  }
}

function onLive(kind, d) {
  switch (kind) {
    case "turn_start":
      S.live = turnEl();
      S.live.classList.add("cursor");
      S.live.think.hidden = true; S.live.say.hidden = true;
      stream().append(S.live);
      break;
    case "delta":
      if (!S.live) { S.live = turnEl(); stream().append(S.live); }
      if (d.k === "tool") S.live.meta.textContent = "writing a tool call…";
      else queueDelta(d.k, d.s);
      break;
    case "turn_abort":
      if (S.live) { S.live.classList.remove("cursor"); S.live.meta.textContent = "stopped: " + d.error; S.live.style.opacity = .5; }
      S.live = null;
      break;
    case "tool_start": {
      S.active = d.folder;
      const chip = S.callEls.get(d.id);
      if (chip) chip.classList.add("run");
      toolLogRow({ ...d, t: new Date().toISOString() }, true);
      const id = dirIdFor(d.folder || "");
      if (S.inv) { revealOrig(id); updateOrigRows(); }
      break;
    }
  }
}

// Tokens arrive faster than the page should redraw: collect them and draw
// once per frame, and keep only the tail of a long live thought on screen.
const LIVE_MAX = 12000;
let pending = { reasoning: "", content: "" }, drawQueued = false;
function queueDelta(k, s) {
  pending[k] += s;
  if (!drawQueued) { drawQueued = true; requestAnimationFrame(drawDeltas); }
}
function drawDeltas() {
  drawQueued = false;
  const t = S.live;
  if (!t) { pending = { reasoning: "", content: "" }; return; }
  for (const [k, box] of [["reasoning", t.think], ["content", t.say]]) {
    if (!pending[k]) continue;
    box.hidden = false;
    if (!box.firstChild) box.append(document.createTextNode(""));
    const node = box.firstChild;
    node.appendData(pending[k]);
    if (node.length > LIVE_MAX * 1.5) node.deleteData(0, node.length - LIVE_MAX);
    pending[k] = "";
  }
  follow();
}

async function loadTranscript() {
  stream().textContent = "";
  $("#toollog").textContent = "";
  S.callEls.clear(); S.logEls.clear(); S.toolsAt.clear(); S.reason.clear(); S.seen.clear();
  S.live = null;
  S.events = await api("/api/transcript");
  for (const e of S.events) applyEvent(e.kind, e.data, true);
  updateOrigRows();
  $("#tools-hint").textContent = `${fmt(S.events.filter(e => e.kind === "tool").length)} calls`;
  const notes = S.st.notes;
  if (!S.st.started && notes) addUser(notes, "Notes for the agent");
  follow();
}

function showAsk(q) {
  const a = $("#ask");
  a.hidden = !q;
  a.textContent = "";
  if (q) {
    a.append(el("b", null, "The agent is asking: "), document.createTextNode(q), el("div", "hint", "Type your answer below and press Send."));
    $("#msg").placeholder = "Your answer to the agent's question";
  } else {
    $("#msg").placeholder = "Notes for the agent before it starts, or a message while it works (delivered after its current step)";
  }
}

// ------------------------------------------------------------------ events

let es;
function connect() {
  es = new EventSource("/api/events");
  es.onmessage = m => {
    const { kind, data } = JSON.parse(m.data);
    if (["assistant", "tool", "user", "queued", "ask", "answer", "error", "model", "prompt", "notes"].includes(kind)) {
      S.events.push({ kind, data });
      applyEvent(kind, data, false);
      if (kind === "tool") {
        S.active = null;
        updateOrigRows();
        if (S.sel?.kind === "orig" && lower(S.paths[S.sel.id]) === lower(data.folder || "")) showDetail(S.sel, true);
        $("#tools-hint").textContent = `${fmt(S.events.filter(e => e.kind === "tool").length)} calls`;
      }
      if (kind === "ask") showAsk(data.question);
      if (kind === "answer") showAsk("");
      if (kind === "notes") { S.st.notes = data.notes; addUser(data.text || data.notes, "Notes for the agent"); }
      follow();
      return;
    }
    onLive(kind, data);
    switch (kind) {
      case "state": setState(data.state, data.detail); break;
      case "setup": showSetup(data.text); break;
      case "plan": loadPlan(); break;
      case "findability": loadFindability(); break;
      case "estimate": S.st.estimate = data.estimate; renderStats(); break;
      case "opening": resetView(); break;
      case "opened": openedTree(); break;
      case "mirror": mirrorLine(data.text); break;
    }
    if (kind === "turn_start") follow();
  };
  es.onerror = () => { setState("error", "Lost the connection to Slopticopter. Retrying…"); };
  es.onopen = () => refreshState();
}

function resetView() {
  S.inv = null; S.plan = null; S.sel = null; S.events = [];
  $("#orig-tree").textContent = ""; $("#prop-tree").textContent = ""; stream().textContent = ""; $("#toollog").textContent = "";
  $("#detail").textContent = "";
}

async function openedTree() {
  await refreshState();
  await loadInventory();
  await loadPlan();
  await loadFindability();
  await loadTranscript();
  renderStats();
}

// ---------------------------------------------------------------- controls

$("#btn-start").onclick = async () => {
  const notes = $("#msg").value.trim();
  if (notes) { await api("/api/send", { text: notes }); $("#msg").value = ""; }
  await api("/api/start", {});
  S.st.started = true;
};
$("#btn-pause").onclick = () => api("/api/pause", {});
$("#btn-resume").onclick = () => api("/api/resume", {});
$("#btn-continue").onclick = () => api("/api/send", { text: "Continue." });

$("#msg-form").onsubmit = async e => {
  e.preventDefault();
  const t = $("#msg").value.trim();
  if (!t) return;
  try { await api("/api/send", { text: t }); $("#msg").value = ""; autosize(); }
  catch (err) { addSys(err.message, true); }
};
const autosize = () => { const m = $("#msg"); m.style.height = "auto"; m.style.height = Math.min(140, m.scrollHeight) + "px"; };
$("#msg").oninput = autosize;
$("#msg").onkeydown = e => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#msg-form").requestSubmit(); }
};

$("#tree-btn").onclick = e => {
  e.stopPropagation();
  const m = $("#tree-menu");
  if (!m.hidden) { m.hidden = true; return; }
  m.textContent = "";
  const pick = el("div", null, "Choose a folder…");
  pick.onclick = async () => {
    m.hidden = true;
    try {
      const r = await api("/api/browse", {});
      if (r.path) await api("/api/open", { tree: r.path });
    } catch (err) { addSys(err.message, true); }
  };
  m.append(pick);
  const known = (S.st.known || []).filter(k => lower(k.tree) !== lower(S.st.tree));
  if (known.length) m.append(el("div", "sep"));
  for (const k of known.slice(0, 12)) {
    const it = el("div", null, k.tree);
    it.title = "last worked on " + new Date(k.modified).toLocaleString();
    it.onclick = async () => { m.hidden = true; await api("/api/open", { tree: k.tree }); };
    m.append(it);
  }
  m.hidden = false;
};
document.addEventListener("click", () => { $("#tree-menu").hidden = true; });

// ---------------------------------------------------------------- settings

const dlgS = $("#dlg-settings");
async function loadModels(url, current) {
  const sel = dlgS.querySelector("[name=model]");
  sel.textContent = "";
  const add = (v, t) => { const o = el("option", null, t || v); o.value = v; sel.append(o); };
  try {
    const r = await api("/api/models?url=" + encodeURIComponent(url));
    for (const m of r.models) add(m.id, `${m.id}${m.loaded ? " (loaded)" : ""}${m.n_ctx ? " · " + fmt(m.n_ctx) + " ctx" : ""}${m.vision ? " · sees images" : ""}`);
    if (current && !r.models.some(m => m.id === current)) add(current, current + " (not listed)");
  } catch (err) {
    add(current || "", (current || "(none)") + " — can't reach the server");
  }
  sel.value = current || "";
}
$("#btn-settings").onclick = async () => {
  await refreshState();
  const s = S.st.settings || {};
  const f = dlgS.querySelector("form");
  f.base_url.value = s.base_url || "";
  f.api_key.value = s.api_key || "";
  f.temperature.value = s.temperature;
  f.context_reset_pct.value = Math.round((s.context_reset_at || 0.85) * 100);
  f.request_timeout.value = s.request_timeout;
  f.first_message.value = s.first_message || "";
  $("#paths").textContent = `Settings: ${S.st.config_dir}\\config.json\nOwn AGENTS.md (used if the folder has none): ${S.st.config_dir}\\AGENTS.md\nRun state: ${S.st.state_dir || S.st.data_dir}`;
  dlgS.showModal();
  loadModels(s.base_url, s.model);
};
$("#models-refresh").onclick = () => loadModels(dlgS.querySelector("[name=base_url]").value, dlgS.querySelector("[name=model]").value);
dlgS.onclose = async () => {
  if (dlgS.returnValue !== "save") return;
  const f = dlgS.querySelector("form");
  try {
    await api("/api/settings", {
      base_url: f.base_url.value, model: f.model.value, api_key: f.api_key.value,
      temperature: +f.temperature.value, context_reset_at: (+f.context_reset_pct.value || 85) / 100,
      request_timeout: +f.request_timeout.value || 600, first_message: f.first_message.value,
    });
  } catch (err) { addSys("Settings not saved: " + err.message, true); }
};
$("#btn-prompt").onclick = async () => {
  try {
    const p = await api("/api/prompt");
    $("#prompt-src").textContent = `Instructions from ${p.instructions_from || "(none)"}. First message: “${p.first_message}”. Each request also ends with pshagent's context line.`;
    $("#prompt-text").textContent = "SYSTEM\n\n" + p.system + "\n\nTOOLS\n\n" + JSON.stringify(p.tools, null, 2);
  } catch (err) {
    $("#prompt-text").textContent = err.message;
  }
  $("#dlg-prompt").showModal();
};

// ------------------------------------------------------------------ mirror

const dlgM = $("#dlg-mirror");
$("#btn-mirror").onclick = () => {
  const f = $("#mirror-form");
  if (!f.dest.value) f.dest.value = (S.st.tree || "") + (S.st.settings?.mirror_suffix || ".Organized");
  dlgM.showModal();
};
async function runMirror(apply) {
  const f = $("#mirror-form");
  $("#mirror-out").textContent = "";
  if (apply && !confirm(`Copy every file into ${f.dest.value}?\n\nThe source folder is not changed.`)) return;
  try { await api("/api/mirror", { dest: f.dest.value, apply, verify: f.verify.checked }); }
  catch (err) { mirrorLine("! " + err.message); }
}
$("#mirror-dry").onclick = () => runMirror(false);
$("#mirror-apply").onclick = () => runMirror(true);
$("#mirror-open").onclick = () => fetch("/api/reveal?path=" + encodeURIComponent($("#mirror-form").dest.value));
let mirrorProgress = null;
function mirrorLine(t) {
  const out = $("#mirror-out");
  if (t === "\x00start") { for (const b of dlgM.querySelectorAll(".buttons button")) b.disabled = b.value !== "close"; return; }
  if (t === "\x00done") { for (const b of dlgM.querySelectorAll(".buttons button")) b.disabled = false; mirrorProgress = null; return; }
  if (/^\s+[\d,]+\/[\d,]+ files/.test(t)) {          // progress: rewrite one line
    if (!mirrorProgress) { mirrorProgress = document.createTextNode(""); out.append(mirrorProgress); }
    mirrorProgress.textContent = t + "\n";
  } else {
    mirrorProgress = null;
    out.append(t + "\n");
  }
  out.scrollTop = out.scrollHeight;
}

// -------------------------------------------------------------------- boot

(async function boot() {
  await refreshState();
  const still = location.search.includes("still");  // no live updates: for screenshots
  splash(!still && S.st.settings?.splash !== false);
  if (!still) connect();
  if (S.st.tree) await openedTree();
  const want = new URLSearchParams(location.search).get("sel");   // ?sel=<folder name>, for screenshots
  if (want && S.inv) {
    const id = S.inv.dirs.findIndex(d => lower(d[1]) === lower(want));
    if (id >= 0) { revealOrig(id); select({ kind: "orig", id }); }
  }
  setInterval(refreshState, 2000);
})();
