/*
 * app.js — tableau de bord : état en mémoire, rendu des quatre écrans, liaison avec l'API.
 *
 * Sources de données (contrat, section 7), toutes sur le même serveur que la page :
 *  - routes REST pour l'état complet (au chargement et après chaque reconnexion) ;
 *  - flux SSE /api/stream pour les mises à jour (measure, node, query, counters, reject).
 *
 * Règles suivies partout :
 *  - toute donnée reçue passe par une fonction « sanitize… » de format.js ;
 *  - tout texte venant du serveur est inséré avec textContent, jamais innerHTML ;
 *  - une valeur absente s'affiche comme absente (« — », « non fournie »).
 */

import {
  NETWORKS, NETWORK_ORDER, MEASURES, NODE_STATES, QUERY_STATES, REJECT_REASONS, DEFAULT_PERIODS_S,
  text, sanitizeNode, sanitizeMeasure, sanitizeQuery, sanitizeReject, sanitizeCounters, sanitizeHistoryPoint, sanitizeLink,
  formatCount, formatMeasure, formatAge, formatDuration, formatClock, formatPeriod, formatLink,
  computeNodeState, estimateClockOffset, median, ageSeconds, retryDelayMs, nativeIdLabel, metaEntries,
  describeRejectDetail, networkLabel,
} from "./format.js";
import { buildChartModel, renderChart, chartCaption } from "./chart.js";

/* ------------------------------------------------------------------ petits outils DOM */

const $ = (id) => document.getElementById(id);

/** Crée un élément ; le texte éventuel est posé avec textContent (jamais interprété comme HTML). */
function el(tag, cls, content) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (content !== undefined && content !== null) e.textContent = content;
  return e;
}

function pill(label, tone) {
  return el("span", `pill ${tone}`, label);
}

function netTag(network) {
  return el("span", `net ${NETWORKS[network]?.cls ?? "other"}`, networkLabel(network));
}

/** Valeur absente : un tiret visible, et le mot « absente » pour les lecteurs d'écran. */
function absent() {
  const b = el("b", "absent");
  b.append(el("span", null, "—"), el("span", "sr-only", "absente"));
  b.firstChild.setAttribute("aria-hidden", "true");
  return b;
}

/* ------------------------------------------------------------------ état en mémoire */

const MAX_QUERIES = 200;
const MAX_REJECTS = 100;
const EVENT_TYPES = ["measure", "node", "query", "counters", "reject"];
const VIEWS = ["vue", "noeud", "req", "rej"];

const state = {
  nodes: new Map(), // nom → nœud validé
  queries: new Map(), // id → demande validée
  rejects: [], // du plus récent au plus ancien
  rejectKeys: new Set(),
  counters: sanitizeCounters(null),
  clockOffsetMs: 0, // heure serveur − heure locale
  history: { node: null, points: [], status: "idle" },
  view: "vue",
  filter: "all",
  currentNode: null,
  measure: "temperature",
  posting: new Set(), // nœuds dont la requête POST est en vol
  queryErrors: new Map(), // nœud → message d'échec du POST
  myQueries: new Set(), // demandes lancées depuis cet onglet (annoncées aux lecteurs d'écran)
  announced: new Map(), // id → dernier état annoncé
};

const conn = {
  es: null,
  status: "connecting", // connecting | live | reconnecting
  attempt: 0,
  retryTimer: null,
  retryAt: null,
  lastEventMs: null,
  reloading: false,
  reloadAgain: false,
  pending: [], // événements reçus pendant un rechargement, appliqués ensuite
  reloadError: null,
};

const serverNow = () => Date.now() + state.clockOffsetMs;

function periodOf(n) {
  return n.periodS ?? DEFAULT_PERIODS_S[n.network] ?? null;
}

function ageOf(n) {
  return ageSeconds(n.lastSeenMs, Date.now(), state.clockOffsetMs);
}

/**
 * État affiché : même règle que l'API (contrat, section 1), recalculée chaque seconde
 * à partir de l'âge, pour que l'état et l'âge affichés ne se contredisent jamais.
 * Si la période est inconnue, on garde l'état donné par l'API.
 */
function stateOf(n) {
  return computeNodeState(ageOf(n), periodOf(n)) ?? n.serverState ?? "perdu";
}

function sortedNodes() {
  const rank = (net) => {
    const i = NETWORK_ORDER.indexOf(net);
    return i === -1 ? NETWORK_ORDER.length : i;
  };
  return [...state.nodes.values()].sort((a, b) => rank(a.network) - rank(b.network) || a.name.localeCompare(b.name, "fr"));
}

function sortedQueries() {
  return [...state.queries.values()].sort((a, b) => (b.createdMs ?? 0) - (a.createdMs ?? 0));
}

/** Dernière demande de chaque nœud. */
function latestQueryByNode() {
  const out = new Map();
  for (const q of state.queries.values()) {
    const prev = out.get(q.node);
    if (!prev || (q.createdMs ?? 0) > (prev.createdMs ?? 0)) out.set(q.node, q);
  }
  return out;
}

const isActive = (q) => Boolean(q && QUERY_STATES[q.state]?.active);

/* ------------------------------------------------------------------ mise à jour de l'état (règle : la donnée la plus récente gagne) */

/** Fusionne un nœud reçu par le flux : on ne remplace jamais une mesure par une plus ancienne. */
function mergeNode(fresh) {
  const old = state.nodes.get(fresh.name);
  if (old && old.lastSeenMs !== null && (fresh.lastSeenMs === null || fresh.lastSeenMs < old.lastSeenMs)) {
    fresh = { ...fresh, lastSeenMs: old.lastSeenMs, values: old.values, link: old.link };
  }
  state.nodes.set(fresh.name, fresh);
}

function applyMeasure(m) {
  let n = state.nodes.get(m.name);
  if (!n) {
    // Nœud inconnu jusque-là : on le crée avec ce que la mesure apprend.
    n = { name: m.name, network: m.network, nativeId: m.nativeId, role: null, periodS: null, serverState: null,
      lastSeenMs: null, ageS: null, values: {}, link: sanitizeLink(null), meta: {} };
  }
  if (n.lastSeenMs === null || m.receivedMs >= n.lastSeenMs) {
    n = { ...n, lastSeenMs: m.receivedMs, values: m.values, link: m.link, nativeId: n.nativeId ?? m.nativeId, network: n.network ?? m.network };
  }
  state.nodes.set(n.name, n);
  // Courbe en direct : la mesure s'ajoute à l'historique du nœud affiché.
  const h = state.history;
  if (h.node === m.name && !h.points.some((p) => p.t === m.receivedMs)) {
    const point = { t: m.receivedMs, ...m.values };
    if (h.status === "loading") h.live.push(point);
    h.points.push(point);
    h.points.sort((a, b) => a.t - b.t);
    const oldest = serverNow() - 65 * 60 * 1000;
    while (h.points.length && h.points[0].t < oldest) h.points.shift();
    return true;
  }
  return false;
}

function upsertQuery(q) {
  const old = state.queries.get(q.id);
  if (old) {
    if (old.updatedMs !== null && q.updatedMs !== null && q.updatedMs < old.updatedMs) return false;
    if (!isActive(old) && old.state && isActive(q)) return false; // jamais de retour d'un état final vers « en attente »
  }
  state.queries.set(q.id, q);
  if (state.queries.size > MAX_QUERIES) {
    for (const extra of sortedQueries().slice(MAX_QUERIES)) state.queries.delete(extra.id);
  }
  return true;
}

function rejectKey(r) {
  return JSON.stringify([r.receivedMs, r.node, r.reason, r.details]);
}

function addReject(r) {
  const key = rejectKey(r);
  if (state.rejectKeys.has(key)) return;
  state.rejectKeys.add(key);
  state.rejects.push(r);
  state.rejects.sort((a, b) => (b.receivedMs ?? 0) - (a.receivedMs ?? 0));
  if (state.rejects.length > MAX_REJECTS) {
    for (const extra of state.rejects.splice(MAX_REJECTS)) state.rejectKeys.delete(rejectKey(extra));
  }
}

/** Annonce discrète (aria-live) des changements d'état des demandes lancées depuis cet onglet. */
function announceQuery(q) {
  if (!state.myQueries.has(q.id) || !q.state || state.announced.get(q.id) === q.state) return;
  state.announced.set(q.id, q.state);
  $("announcer").textContent = `Interrogation de ${q.node} : ${QUERY_STATES[q.state].label.toLowerCase()}${q.detail ? ". " + q.detail : ""}`;
}

/* ------------------------------------------------------------------ accès à l'API */

class HttpError extends Error {
  constructor(status) {
    super(`HTTP ${status}`);
    this.status = status;
  }
}

async function getJson(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" }, cache: "no-store" });
  if (!response.ok) throw new HttpError(response.status);
  return response.json();
}

function asArray(data, what) {
  if (!Array.isArray(data)) throw new Error(`réponse inattendue pour ${what}`);
  return data;
}

/**
 * Recharge tout l'état par les routes REST. Appelé à chaque ouverture du flux
 * (premier chargement et après une reconnexion), pour ne rien manquer de ce qui
 * s'est passé pendant la coupure. Les événements reçus pendant ce temps sont mis
 * de côté puis appliqués après, avec la règle « le plus récent gagne ».
 */
async function reloadAll() {
  if (conn.reloading) {
    conn.reloadAgain = true;
    return;
  }
  conn.reloading = true;
  try {
    const t0 = Date.now();
    const [nodes, counters, queries, rejects] = await Promise.all([
      getJson("/api/nodes"), getJson("/api/counters"), getJson("/api/queries?limit=50"), getJson("/api/rejects?limit=50"),
    ]);
    const localMid = (t0 + Date.now()) / 2; // heure locale estimée du calcul côté serveur

    const fresh = asArray(nodes, "/api/nodes").map(sanitizeNode).filter(Boolean);
    const offsets = fresh.map((n) => estimateClockOffset(n.lastSeenMs, n.ageS, localMid));
    state.clockOffsetMs = median(offsets) ?? 0;
    state.nodes = new Map(fresh.map((n) => [n.name, n]));

    state.counters = sanitizeCounters(counters);
    for (const q of asArray(queries, "/api/queries").map(sanitizeQuery).filter(Boolean)) upsertQuery(q);
    state.rejects = [];
    state.rejectKeys.clear();
    for (const r of asArray(rejects, "/api/rejects").map(sanitizeReject).filter(Boolean)) addReject(r);
    conn.reloadError = null;
  } catch (err) {
    console.warn("Rechargement de l'état impossible :", err);
    conn.reloadError = err instanceof HttpError ? `le serveur a répondu ${err.status}` : "serveur injoignable";
    // Nouvel essai tant que le flux reste ouvert (sinon la reconnexion s'en charge).
    setTimeout(() => { if (conn.status === "live") reloadAll(); }, 3000);
  } finally {
    conn.reloading = false;
    const pending = conn.pending.splice(0);
    for (const [type, data] of pending) applyEvent(type, data);
    if (state.view === "noeud" && state.nodes.size > 0 && !state.nodes.has(state.currentNode)) state.currentNode = sortedNodes()[0]?.name ?? null;
    if (state.currentNode) loadHistory(state.currentNode);
    if (state.view === "noeud") updateHash();
    renderAll();
    if (conn.reloadAgain) {
      conn.reloadAgain = false;
      reloadAll();
    }
  }
}

let historyRequest = 0;

/** Historique d'un nœud sur la dernière heure (route /history). */
async function loadHistory(name) {
  const request = ++historyRequest;
  // Pendant le chargement, l'ancienne courbe reste affichée (pas de clignotement) ;
  // `live` recueille les mesures arrivées par le flux pendant ce temps.
  const keep = state.history.node === name ? state.history.points : [];
  state.history = { node: name, points: keep, live: [], status: "loading" };
  const base = `/api/nodes/${encodeURIComponent(name)}/history?minutes=60`;
  try {
    let data;
    try {
      // Thread émet toutes les 5 s : 720 points par heure, d'où une limite au-delà de 500.
      data = await getJson(`${base}&limit=1000`);
    } catch (err) {
      if (!(err instanceof HttpError) || err.status === 404) throw err;
      data = await getJson(`${base}&limit=500`); // repli si l'API refuse une limite plus haute
    }
    if (request !== historyRequest) return;
    const points = asArray(data, "historique").map(sanitizeHistoryPoint).filter(Boolean);
    // L'historique reçu remplace l'ancien ; on y ajoute seulement les mesures arrivées pendant le chargement.
    const byTime = new Map(points.map((p) => [p.t, p]));
    for (const p of state.history.live ?? []) if (!byTime.has(p.t)) byTime.set(p.t, p);
    state.history = { node: name, points: [...byTime.values()].sort((a, b) => a.t - b.t), live: [], status: "ok" };
  } catch (err) {
    if (request !== historyRequest) return;
    console.warn("Historique indisponible :", err);
    state.history = { node: name, points: state.history.points, live: [], status: err instanceof HttpError && err.status === 404 ? "unknown" : "error" };
  }
  if (state.view === "noeud") drawChart();
}

/** Lance une interrogation (contrat, section 6). Le suivi se fait ensuite par les événements `query`. */
async function askNode(name) {
  if (state.posting.has(name)) return;
  state.posting.add(name);
  state.queryErrors.delete(name);
  renderAll();
  try {
    const response = await fetch(`/api/nodes/${encodeURIComponent(name)}/query`, { method: "POST", headers: { Accept: "application/json" } });
    if (!response.ok) throw new HttpError(response.status);
    const q = sanitizeQuery(await response.json());
    if (!q) throw new Error("réponse illisible");
    state.myQueries.add(q.id);
    state.announced.delete(q.id);
    upsertQuery(q);
    announceQuery(state.queries.get(q.id));
  } catch (err) {
    const message = err instanceof HttpError
      ? (err.status === 404 ? "Nœud inconnu du serveur (404)" : `Échec de l'interrogation (code ${err.status})`)
      : "Serveur injoignable : interrogation non envoyée";
    state.queryErrors.set(name, message);
    $("announcer").textContent = `Interrogation de ${name} : ${message}`;
  } finally {
    state.posting.delete(name);
    renderAll();
  }
}

/* ------------------------------------------------------------------ flux SSE et reconnexion */

/**
 * Ouvre le flux. À la moindre erreur on le ferme et on le recrée nous-mêmes avec
 * un délai croissant (1, 2, 4… 30 s) : le navigateur ne se reconnecte pas seul
 * après une réponse autre que 200, et ce comportement est ainsi le même partout.
 */
function connect() {
  clearTimeout(conn.retryTimer);
  conn.retryTimer = null;
  conn.retryAt = null;
  const es = new EventSource("/api/stream");
  conn.es = es;
  es.addEventListener("open", () => {
    if (conn.es !== es) return;
    conn.attempt = 0;
    setConnStatus("live");
    reloadAll();
  });
  es.addEventListener("error", () => {
    if (conn.es !== es) return;
    es.close();
    conn.es = null;
    const delay = retryDelayMs(conn.attempt++);
    conn.retryAt = Date.now() + delay;
    conn.retryTimer = setTimeout(connect, delay);
    setConnStatus("reconnecting");
  });
  for (const type of EVENT_TYPES) {
    es.addEventListener(type, (ev) => {
      if (conn.es === es) onStreamEvent(type, ev.data);
    });
  }
}

function onStreamEvent(type, raw) {
  conn.lastEventMs = Date.now();
  let data;
  try {
    data = JSON.parse(raw);
  } catch {
    console.warn(`Événement ${type} illisible, ignoré`);
    return;
  }
  if (conn.reloading) {
    conn.pending.push([type, data]);
    return;
  }
  applyEvent(type, data);
}

/** Applique un événement du flux puis redessine ce qui en dépend. */
function applyEvent(type, data) {
  if (type === "measure") {
    const m = sanitizeMeasure(data);
    if (!m) return;
    const chartChanged = applyMeasure(m);
    renderOverview();
    if (state.view === "noeud" && m.name === state.currentNode) renderNodeView({ chart: chartChanged });
  } else if (type === "node") {
    const n = sanitizeNode(data);
    if (!n) return;
    mergeNode(n);
    renderOverview();
    if (state.view === "noeud") renderNodeView({ chart: false });
  } else if (type === "query") {
    const q = sanitizeQuery(data);
    if (!q || !upsertQuery(q)) return;
    state.queryErrors.delete(q.node);
    announceQuery(q);
    renderOverview();
    renderBadge();
    if (state.view === "req") renderQueriesView();
    if (state.view === "noeud" && q.node === state.currentNode) renderNodeView({ chart: false });
  } else if (type === "counters") {
    state.counters = sanitizeCounters(data);
    renderTiles();
    if (state.view === "rej") renderRejectsView();
  } else if (type === "reject") {
    const r = sanitizeReject(data);
    if (!r) return;
    addReject(r);
    if (state.view === "rej") renderRejectsView();
  }
}

function setConnStatus(status) {
  conn.status = status;
  renderLive();
}

/* ------------------------------------------------------------------ rendu : en-tête et indicateur de liaison */

function renderLive() {
  const p = $("live-pill");
  const detail = $("live-detail");
  const now = Date.now();
  if (conn.status === "live") {
    p.className = "pill ok";
    p.textContent = "En direct";
    detail.textContent = conn.lastEventMs ? `dernier événement il y a ${formatAge((now - conn.lastEventMs) / 1000)}` : "en attente d'événements";
  } else if (conn.status === "reconnecting") {
    p.className = "pill warn";
    p.textContent = "Reconnexion…";
    const left = conn.retryAt ? Math.ceil((conn.retryAt - now) / 1000) : 0;
    detail.textContent = left > 0 ? `liaison perdue, nouvel essai dans ${formatAge(left)}` : "nouvel essai en cours";
  } else {
    p.className = "pill mute";
    p.textContent = "Connexion…";
    detail.textContent = "ouverture du flux en direct";
  }
  const banner = $("banner");
  let message = null;
  if (conn.status === "reconnecting") {
    message = "Liaison avec le serveur interrompue. Les âges continuent d'avancer, mais les valeurs et les états datent de la dernière mise à jour reçue. L'état complet sera rechargé au retour du serveur.";
  } else if (conn.reloadError) {
    message = `Chargement de l'état impossible (${conn.reloadError}). Nouvel essai dans quelques secondes.`;
  }
  banner.hidden = message === null;
  if (message !== null) banner.textContent = message;
}

/* ------------------------------------------------------------------ rendu : vue d'ensemble */

function renderTiles() {
  const nodes = [...state.nodes.values()];
  const count = (s) => nodes.filter((n) => stateOf(n) === s).length;
  $("t-online").textContent = nodes.length ? `${formatCount(count("en_ligne"))} / ${formatCount(nodes.length)}` : "—";
  $("t-late").textContent = nodes.length ? formatCount(count("en_retard")) : "—";
  $("t-lost").textContent = nodes.length ? formatCount(count("perdu")) : "—";
  $("t-received").textContent = formatCount(state.counters.received) ?? "—";
  $("t-rejected").textContent = formatCount(state.counters.rejected) ?? "—";
  $("t-dedup").textContent = formatCount(state.counters.deduplicated) ?? "—";
}

const chipButtons = new Map(); // "all" | réseau → bouton

function buildChips() {
  const box = $("net-chips");
  for (const net of ["all", ...NETWORK_ORDER]) {
    const b = el("button", "chip");
    b.type = "button";
    b.dataset.net = net;
    b.setAttribute("aria-pressed", net === state.filter ? "true" : "false");
    box.append(b);
    chipButtons.set(net, b);
  }
}

function renderChips() {
  const nodes = [...state.nodes.values()];
  for (const [net, b] of chipButtons) {
    const n = net === "all" ? nodes.length : nodes.filter((x) => x.network === net).length;
    b.textContent = `${net === "all" ? "Tous" : NETWORKS[net].label} · ${formatCount(n)}`;
    b.setAttribute("aria-pressed", net === state.filter ? "true" : "false");
  }
}

const cards = new Map(); // nom → références des éléments de la carte

/** Crée la carte d'un nœud une seule fois ; les mises à jour ne changent ensuite que les textes. */
function createCard(name) {
  const card = el("article", "card");
  const top = el("div", "card-top");
  const net = el("span");
  const st = el("span");
  top.append(net, st);

  const head = el("div", "card-name");
  const open = el("button", "card-id", name);
  open.type = "button";
  open.dataset.open = name;
  open.setAttribute("aria-label", `Ouvrir la fiche de ${name}`);
  const native = el("span", "card-native");
  head.append(open, native);

  const vals = el("div", "vals");
  const valueCells = {};
  for (const m of MEASURES) {
    const d = el("div");
    d.append(el("b"), el("span", null, m.label)); // le <b> est remplacé par la valeur ou par « absente »
    vals.append(d);
    valueCells[m.key] = d;
  }

  const meta = el("div", "card-meta");
  const age = el("span");
  const link = el("span");
  meta.append(age, link);

  const foot = el("div", "card-foot");
  const query = el("div", "card-query");
  const ask = el("button", "btn ghost", "Interroger");
  ask.type = "button";
  ask.dataset.ask = name;
  ask.setAttribute("aria-label", `Interroger ${name}`);
  foot.append(query, ask);

  card.append(top, head, vals, meta, foot);
  return { card, net, st, native, valueCells, age, link, query, ask, sig: {} };
}

/** Remplace le contenu d'un conteneur seulement si sa « signature » a changé (évite de réécrire le DOM à chaque seconde). */
function setOnce(refs, key, sig, fill) {
  if (refs.sig[key] === sig) return;
  refs.sig[key] = sig;
  fill();
}

function updateCard(n, latest) {
  const refs = cards.get(n.name);
  const s = stateOf(n);
  setOnce(refs, "net", n.network, () => refs.net.replaceChildren(netTag(n.network)));
  setOnce(refs, "st", s, () => refs.st.replaceChildren(pill(NODE_STATES[s].label, NODE_STATES[s].tone)));
  setOnce(refs, "native", n.nativeId, () => {
    refs.native.textContent = n.nativeId ? `${nativeIdLabel(n.network)} ${n.nativeId}` : "Identifiant natif inconnu";
    refs.native.title = refs.native.textContent;
  });
  for (const m of MEASURES) {
    const v = formatMeasure(m.key, n.values[m.key]);
    setOnce(refs, m.key, v, () => refs.valueCells[m.key].firstChild.replaceWith(v === null ? absent() : el("b", null, v)));
  }
  const age = ageOf(n);
  refs.age.textContent = age === null ? "Aucune mesure reçue" : `Dernière mesure il y a ${formatAge(age)}`;
  const link = formatLink(n.link);
  refs.link.textContent = link ? `Liaison : ${link}` : "Qualité de liaison non fournie";

  // Dernière interrogation du nœud, ou échec du POST.
  const err = state.queryErrors.get(n.name);
  const q = latest.get(n.name);
  const qSig = err ? `err:${err}` : q ? `${q.id}:${q.state}:${q.detail}` : "none";
  setOnce(refs, "query", qSig, () => {
    if (err) refs.query.replaceChildren(el("span", "err", err));
    else if (q && q.state) {
      const line = el("span", null, [formatClock(q.createdMs), q.detail].filter(Boolean).join(" · "));
      refs.query.replaceChildren(pill(QUERY_STATES[q.state].label, QUERY_STATES[q.state].tone), line);
    } else refs.query.replaceChildren(el("span", null, "Aucune interrogation"));
  });
  const busy = state.posting.has(n.name) || isActive(q);
  refs.ask.disabled = busy;
  refs.ask.textContent = state.posting.has(n.name) ? "Envoi…" : isActive(q) ? "En cours" : "Interroger";
}

function renderCards() {
  const grid = $("node-grid");
  const nodes = sortedNodes();
  // Ajoute les cartes manquantes, retire celles des nœuds disparus, garde l'ordre.
  let orderChanged = false;
  for (const n of nodes) {
    if (!cards.has(n.name)) {
      cards.set(n.name, createCard(n.name));
      orderChanged = true;
    }
  }
  for (const [name, refs] of cards) {
    if (!state.nodes.has(name)) {
      refs.card.remove();
      cards.delete(name);
    }
  }
  const current = [...grid.children];
  if (orderChanged || current.length !== nodes.length || nodes.some((n, i) => current[i] !== cards.get(n.name).card)) {
    grid.replaceChildren(...nodes.map((n) => cards.get(n.name).card));
  }
  const latest = latestQueryByNode();
  for (const n of nodes) {
    const refs = cards.get(n.name);
    refs.card.hidden = state.filter !== "all" && n.network !== state.filter;
    updateCard(n, latest);
  }
  $("grid-empty").hidden = nodes.some((n) => !cards.get(n.name).card.hidden);
}

function renderOverview() {
  renderTiles();
  renderChips();
  renderCards();
}

/* ------------------------------------------------------------------ rendu : fiche d'un nœud */

const measureChips = new Map();

function buildMeasureChips() {
  const box = $("mes-chips");
  for (const m of MEASURES) {
    const b = el("button", "chip");
    b.type = "button";
    b.dataset.mes = m.key;
    box.append(b);
    measureChips.set(m.key, b);
  }
}

let selectSignature = "";

function renderNodeSelect() {
  const nodes = sortedNodes();
  const sig = nodes.map((n) => `${n.name}|${n.network}`).join(",");
  const select = $("node-select");
  if (sig !== selectSignature) {
    selectSignature = sig;
    select.replaceChildren(...nodes.map((n) => {
      const o = el("option", null, `${n.name} · ${networkLabel(n.network)}`);
      o.value = n.name;
      return o;
    }));
  }
  if (state.currentNode) select.value = state.currentNode;
}

function queryRow(q, withNode) {
  const tr = el("tr");
  tr.append(el("td", "num", formatClock(q.createdMs) ?? "—"));
  if (withNode) {
    tr.append(el("td", "mono nw", q.node));
    const net = el("td");
    net.append(netTag(q.network));
    tr.append(net);
  }
  const st = el("td");
  st.append(q.state ? pill(QUERY_STATES[q.state].label, QUERY_STATES[q.state].tone) : el("span", "muted", "inconnu"));
  tr.append(st, el("td", "detail", q.detail ?? "—"));
  let duration = formatDuration(q.durationMs);
  if (duration === null && isActive(q) && q.createdMs !== null) duration = `${formatDuration(serverNow() - q.createdMs)} (en cours)`;
  tr.append(el("td", "num", duration ?? "—"));
  return tr;
}

function emptyRow(colspan, message) {
  const tr = el("tr");
  const td = el("td", "empty", message);
  td.colSpan = colspan;
  tr.append(td);
  return tr;
}

function renderNodeView({ chart = true } = {}) {
  renderNodeSelect();
  const n = state.nodes.get(state.currentNode);
  const ask = $("node-ask");
  if (!n) {
    $("node-state").replaceChildren();
    $("node-kv").replaceChildren();
    $("node-reqs").replaceChildren();
    $("node-chart").replaceChildren(el("p", "muted small", "Aucun nœud sélectionné."));
    $("chart-cap").textContent = "";
    ask.disabled = true;
    return;
  }
  const s = stateOf(n);
  $("node-state").replaceChildren(netTag(n.network), pill(NODE_STATES[s].label, NODE_STATES[s].tone));

  const latest = latestQueryByNode().get(n.name);
  ask.disabled = state.posting.has(n.name) || isActive(latest);
  ask.textContent = state.posting.has(n.name) ? "Envoi…" : isActive(latest) ? "Interrogation en cours" : "Interroger ce nœud";
  const err = state.queryErrors.get(n.name);
  $("node-ask-status").textContent = err ?? "";
  $("node-ask-status").className = err ? "small err" : "muted small";

  // Fiche : identifiants, rôle, période, dernière mesure, liaison, informations de meta.
  const age = ageOf(n);
  const link = formatLink(n.link);
  const rows = [
    ["Nom", n.name, "mono"],
    ["Réseau", netTag(n.network)],
    [nativeIdLabel(n.network), n.nativeId ?? "inconnu", "mono"],
    ["Rôle", n.role ?? "inconnu"],
    ["Période d'émission", formatPeriod(periodOf(n)) ?? "inconnue"],
    ["Dernière mesure", age === null ? "aucune mesure reçue" : `${formatClock(n.lastSeenMs)}, il y a ${formatAge(age)}`],
    ["Qualité de liaison", link ?? (n.network === "thread" ? "non fournie par ce réseau" : "non fournie")],
    ...metaEntries(n.meta, n.nativeId).map(([label, value]) => [label, value, "mono"]),
  ];
  $("node-kv").replaceChildren(...rows.flatMap(([label, value, cls]) => {
    const dd = el("dd", cls);
    if (typeof value === "string") dd.textContent = value;
    else dd.append(value);
    return [el("dt", null, label), dd];
  }));

  for (const m of MEASURES) {
    const b = measureChips.get(m.key);
    const v = formatMeasure(m.key, n.values[m.key]);
    b.textContent = `${m.label} · ${v ?? "absente"}`;
    b.setAttribute("aria-pressed", m.key === state.measure ? "true" : "false");
  }

  const qs = sortedQueries().filter((q) => q.node === n.name);
  $("node-reqs").replaceChildren(...(qs.length ? qs.map((q) => queryRow(q, false)) : [emptyRow(4, "Aucune interrogation pour ce nœud.")]));

  if (chart) drawChart();
}

function drawChart() {
  const box = $("node-chart");
  const cap = $("chart-cap");
  const n = state.nodes.get(state.currentNode);
  const h = state.history;
  if (!n || box.clientWidth === 0) return;
  if (h.node !== n.name || (h.status === "loading" && h.points.length === 0)) {
    box.replaceChildren(el("p", "muted small", "Chargement de l'historique…"));
    cap.textContent = "";
    return;
  }
  if (h.status === "unknown" || (h.status === "error" && h.points.length === 0)) {
    box.replaceChildren(el("p", "muted small", h.status === "unknown" ? "Historique indisponible : nœud inconnu du serveur." : "Historique indisponible pour l'instant."));
    cap.textContent = "";
    return;
  }
  const style = getComputedStyle(box);
  const width = box.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  // « Maintenant » est pris à l'heure du serveur, comme les horodatages des mesures.
  const model = buildChartModel({ points: h.points, key: state.measure, nowMs: serverNow(), periodS: periodOf(n), width });
  box.replaceChildren(renderChart(model));
  cap.textContent = chartCaption(model);
}

/* ------------------------------------------------------------------ rendu : interrogations et rejets */

function renderBadge() {
  const active = [...state.queries.values()].filter(isActive).length;
  const badge = $("req-badge");
  badge.hidden = active === 0;
  // Chiffre visible, et « en cours » pour les lecteurs d'écran (nom de l'onglet : « Interrogations 2 en cours »).
  badge.replaceChildren(String(active), el("span", "sr-only", " en cours"));
}

function renderQueriesView() {
  const qs = sortedQueries();
  $("req-body").replaceChildren(...(qs.length ? qs.map((q) => queryRow(q, true)) : [emptyRow(6, "Aucune interrogation pour l'instant. Lancez-en une depuis la vue d'ensemble.")]));
}

function renderRejectsView() {
  const c = state.counters;
  const parts = [];
  parts.push(c.rejected === null ? "Nombre total de rejets inconnu." : `${formatCount(c.rejected)} message${c.rejected >= 2 ? "s" : ""} rejeté${c.rejected >= 2 ? "s" : ""} depuis le démarrage`);
  if (c.rejected !== null) parts[0] += c.replays === null ? "." : `, dont ${formatCount(c.replays)} rejeu${c.replays >= 2 ? "x" : ""} LoRaWAN (trame rejouée).`;
  if (state.rejects.length) parts.push(`Les ${formatCount(state.rejects.length)} derniers :`);
  $("rej-summary").textContent = parts.join(" ");

  const rows = state.rejects.map((r) => {
    const tr = el("tr");
    tr.append(el("td", "num", formatClock(r.receivedMs) ?? "—"));
    tr.append(el("td", r.node ? "mono nw" : "muted nw", r.node ?? "non identifié"));
    const net = el("td");
    net.append(r.network ? netTag(r.network) : el("span", "muted", "—"));
    tr.append(net);
    const reason = el("td");
    const known = REJECT_REASONS[r.reason];
    reason.append(pill(known ?? r.reason ?? "inconnue", r.reason === "hors_plage" ? "warn" : "bad"));
    tr.append(reason);
    const detail = el("td", "detail");
    const lines = r.details.map(describeRejectDetail);
    if (lines.length === 0) detail.textContent = "—";
    else if (lines.length === 1) detail.textContent = lines[0];
    else {
      const ul = el("ul", "details");
      ul.append(...lines.map((l) => el("li", null, l)));
      detail.append(ul);
    }
    tr.append(detail);
    return tr;
  });
  $("rej-body").replaceChildren(...(rows.length ? rows : [emptyRow(5, "Aucun rejet pour l'instant.")]));
}

/* ------------------------------------------------------------------ navigation entre les écrans */

function renderAll() {
  renderLive();
  renderOverview();
  renderBadge();
  if (state.view === "noeud") renderNodeView();
  if (state.view === "req") renderQueriesView();
  if (state.view === "rej") renderRejectsView();
}

function updateHash() {
  const hash = state.view === "noeud" && state.currentNode ? `#noeud/${encodeURIComponent(state.currentNode)}` : `#${state.view}`;
  if (location.hash !== hash) history.replaceState(null, "", hash);
}

function showView(view, { focusTab = false } = {}) {
  state.view = view;
  for (const v of VIEWS) {
    const tab = $(`tab-${v}`);
    const selected = v === view;
    $(`view-${v}`).hidden = !selected;
    tab.setAttribute("aria-selected", selected ? "true" : "false");
    tab.tabIndex = selected ? 0 : -1;
    if (selected && focusTab) tab.focus();
  }
  if (view === "noeud") {
    // Tant que la liste des nœuds n'est pas chargée, on garde le nœud demandé (lien #noeud/…).
    if (state.nodes.size > 0 && !state.nodes.has(state.currentNode)) state.currentNode = sortedNodes()[0]?.name ?? null;
    if (state.currentNode && state.history.node !== state.currentNode) loadHistory(state.currentNode);
  }
  updateHash();
  renderAll();
}

function openNode(name) {
  state.currentNode = name;
  if (state.history.node !== name) loadHistory(name);
  showView("noeud");
  window.scrollTo(0, 0);
}

function readHash() {
  const raw = location.hash.slice(1);
  if (raw.startsWith("noeud/")) {
    let name = null;
    try {
      name = text(decodeURIComponent(raw.slice(6)), 64);
    } catch {
      name = null;
    }
    state.currentNode = name;
    state.view = "noeud";
  } else if (VIEWS.includes(raw)) {
    state.view = raw;
  }
}

/* ------------------------------------------------------------------ démarrage */

function bindEvents() {
  // Un seul écouteur pour tous les boutons de l'application (délégation).
  $("app").addEventListener("click", (ev) => {
    const b = ev.target.closest("button");
    if (!b || b.disabled) return;
    if (b.dataset.view) showView(b.dataset.view);
    else if (b.dataset.net) {
      state.filter = b.dataset.net;
      renderOverview();
    } else if (b.dataset.ask) askNode(b.dataset.ask);
    else if (b.dataset.open) openNode(b.dataset.open);
    else if (b.dataset.mes) {
      state.measure = b.dataset.mes;
      renderNodeView();
    }
  });

  // Onglets au clavier : flèches gauche et droite, Début, Fin (motif « tabs » de l'ARIA APG).
  $("app").querySelector('[role="tablist"]').addEventListener("keydown", (ev) => {
    const i = VIEWS.indexOf(state.view);
    let next = null;
    if (ev.key === "ArrowRight") next = VIEWS[(i + 1) % VIEWS.length];
    else if (ev.key === "ArrowLeft") next = VIEWS[(i - 1 + VIEWS.length) % VIEWS.length];
    else if (ev.key === "Home") next = VIEWS[0];
    else if (ev.key === "End") next = VIEWS[VIEWS.length - 1];
    if (next) {
      ev.preventDefault();
      showView(next, { focusTab: true });
    }
  });

  $("node-select").addEventListener("change", (ev) => openNode(ev.target.value));
  $("node-ask").addEventListener("click", () => {
    if (state.currentNode) askNode(state.currentNode);
  });

  // La courbe est dessinée à la largeur réelle de son cadre (textes lisibles sur téléphone).
  let pending = false;
  new ResizeObserver(() => {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      if (state.view === "noeud") drawChart();
    });
  }).observe($("node-chart"));

  window.addEventListener("hashchange", () => {
    readHash();
    if (state.view === "noeud" && state.currentNode && state.history.node !== state.currentNode) loadHistory(state.currentNode);
    showView(state.view);
  });
}

/** Horloge locale : chaque seconde, les âges, les états et les durées avancent sans appel réseau. */
let tickCount = 0;
function tick() {
  tickCount++;
  renderLive();
  renderTiles();
  renderCards();
  renderBadge();
  if (state.view === "noeud") renderNodeView({ chart: tickCount % 5 === 0 }); // la fenêtre de la courbe glisse toutes les 5 s
  if (state.view === "req" && [...state.queries.values()].some(isActive)) renderQueriesView();
}

buildChips();
buildMeasureChips();
bindEvents();
readHash();
showView(state.view);
connect();
setInterval(tick, 1000);
