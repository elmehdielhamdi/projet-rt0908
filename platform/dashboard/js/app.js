// Tableau de bord : toutes les 2 s, refresh() relit l'API puis render() redessine la page.

const NETWORKS = {
  lorawan: { label: "LoRaWAN", cls: "lora", idLabel: "DevEUI" },
  zigbee: { label: "Zigbee", cls: "zig", idLabel: "Adresse IEEE" },
  thread: { label: "Thread", cls: "thr", idLabel: "ML-EID" },
};

const MEASURES = {
  temperature: { label: "Température", unit: "°C", decimals: 1 },
  humidity: { label: "Humidité", unit: "%", decimals: 1 },
  pressure: { label: "Pression", unit: "hPa", decimals: 1 },
  battery: { label: "Batterie", unit: "%", decimals: 0 },
};

const NODE_STATES = {
  en_ligne: { label: "En ligne", tone: "ok" },
  en_retard: { label: "En retard", tone: "warn" },
  perdu: { label: "Perdu", tone: "bad" },
};

const QUERY_STATES = {
  envoyee: { label: "Envoyée", tone: "mute", active: true },
  en_attente: { label: "En attente", tone: "info", active: true },
  reussie: { label: "Réussie", tone: "ok", active: false },
  expiree: { label: "Expirée", tone: "bad", active: false },
};

const REJECT_REASONS = {
  hors_plage: { label: "Hors plage", tone: "warn" },
  invalide: { label: "Invalide", tone: "bad" },
  rejeu: { label: "Trame rejouée", tone: "bad" },
};

const VIEWS = ["vue", "noeud", "rejets"];
const ui = { view: "vue", node: null, measure: "temperature" };
const postErrors = new Map(); // nœud → message si le POST d'interrogation a échoué
let pointerDown = false;

function num(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

// Chaîne non vide coupée à `max` caractères, sinon null.
function text(value, max) {
  return typeof value === "string" && value.trim() !== "" ? value.trim().slice(0, max) : null;
}

// Date ISO 8601 → millisecondes, sinon null.
function time(value) {
  const ms = typeof value === "string" ? Date.parse(value) : NaN;
  return Number.isFinite(ms) ? ms : null;
}

function oneOf(value, table) {
  return typeof value === "string" && Object.hasOwn(table, value) ? value : null;
}

function sanitizeValues(raw) {
  const values = {};
  for (const key in MEASURES) values[key] = num(raw[key]);
  return values;
}

function sanitizeNode(raw) {
  const name = text(raw?.node, 64);
  if (!name) return null;
  const link = raw.link ?? {};
  return {
    name,
    network: text(raw.network, 32),
    nativeId: text(raw.native_id, 80),
    state: oneOf(raw.state, NODE_STATES) ?? "perdu",
    ageS: num(raw.age_s),
    values: sanitizeValues(raw),
    link: { rssi: num(link.rssi), snr: num(link.snr), lqi: num(link.lqi), gateways: num(link.gateways) },
  };
}

function sanitizeQuery(raw) {
  const node = text(raw?.node, 64);
  if (!node) return null;
  return {
    node,
    state: oneOf(raw.state, QUERY_STATES),
    detail: text(raw.detail, 300),
    createdMs: time(raw.created_at),
  };
}

function sanitizeCounters(raw) {
  const c = raw ?? {};
  return { received: num(c.received), rejected: num(c.rejected), deduplicated: num(c.deduplicated) };
}

function sanitizeHistoryPoint(raw) {
  const t = time(raw?.received_at);
  return t === null ? null : { t, ...sanitizeValues(raw) };
}

// Un rejet de /api/rejects ; `details` liste les champs fautifs (4 au plus affichés).
function sanitizeReject(raw) {
  const t = time(raw?.received_at);
  if (t === null) return null;
  const details = Array.isArray(raw.details) ? raw.details.slice(0, 4) : [];
  return {
    t,
    node: text(raw.node, 64),
    network: text(raw.network, 32),
    reason: oneOf(raw.reason, REJECT_REASONS),
    details: details.map((d) => ({
      field: text(d?.field, 40),
      value: num(d?.value) ?? text(d?.value, 40),
      min: num(d?.min),
      max: num(d?.max),
      message: text(d?.message, 200),
    })),
  };
}

function formatNumber(value, decimals) {
  const arrondi = Number(value.toFixed(decimals)) || 0; // évite d'afficher « -0,0 »
  return arrondi.toLocaleString("fr-FR", { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
}

function formatMeasure(key, value) {
  const m = MEASURES[key];
  return value === null ? "—" : `${formatNumber(value, m.decimals)} ${m.unit}`;
}

function formatAge(seconds) {
  const s = Math.floor(seconds);
  const pad = (n) => String(n).padStart(2, "0");
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${pad(s % 60)} s`;
  return `${Math.floor(s / 3600)} h ${pad(Math.floor((s % 3600) / 60))} min`;
}

function formatClock(ms) {
  return ms === null ? null : new Date(ms).toLocaleTimeString("fr-FR");
}

// Exemples : « Température : 84,2 °C (plage -40 à 60 °C) », « fCnt 13 : Uplink was flagged… ».
function formatRejectDetail(d) {
  const m = Object.hasOwn(MEASURES, d.field) ? MEASURES[d.field] : null;
  const name = m?.label ?? d.field ?? "Message";
  const value = typeof d.value === "number" && m ? formatMeasure(d.field, d.value) : d.value;
  if (d.message) return `${value === null ? name : `${name} ${value}`} : ${d.message}`;
  const shown = `${name} : ${value ?? "valeur absente"}`;
  if (d.min === null || d.max === null) return shown;
  return `${shown} (plage ${formatNumber(d.min, 0)} à ${formatNumber(d.max, 0)}${m ? ` ${m.unit}` : ""})`;
}

function formatLink(link) {
  const parts = [];
  if (link.rssi !== null) parts.push(`RSSI ${link.rssi} dBm`);
  if (link.snr !== null) parts.push(`SNR ${formatNumber(link.snr, 1)} dB`);
  if (link.lqi !== null) parts.push(`LQI ${link.lqi}`);
  if (link.gateways !== null) parts.push(`${link.gateways} passerelle${link.gateways >= 2 ? "s" : ""}`);
  return parts.length ? parts.join(" · ") : null;
}

async function getJson(path) {
  const response = await fetch(path, { cache: "no-store" });
  if (!response.ok) throw new Error(`${path} : HTTP ${response.status}`);
  return response.json();
}

async function refresh() {
  const view = ui.view;
  try {
    const [nodes, counters, queries] = await Promise.all([
      getJson("/api/nodes"),
      getJson("/api/counters"),
      getJson("/api/queries?limit=50"),
    ]);
    const data = {
      nodes: nodes.map(sanitizeNode).filter(Boolean),
      counters: sanitizeCounters(counters),
      queries: queries.map(sanitizeQuery).filter(Boolean),
      history: null,
      rejects: null,
    };
    if (view === "rejets") {
      data.rejects = await getJson("/api/rejects?limit=50")
        .then((rows) => rows.map(sanitizeReject).filter(Boolean))
        .catch(() => null);
    }
    // limit=1000 : Thread émet toutes les 5 s, soit 720 points par heure.
    if (view === "noeud") {
      if (!data.nodes.some((n) => n.name === ui.node)) ui.node = data.nodes[0]?.name ?? null;
      if (ui.node) {
        data.history = await getJson(`/api/nodes/${encodeURIComponent(ui.node)}/history?minutes=60&limit=1000`)
          .then((points) => points.map(sanitizeHistoryPoint).filter(Boolean))
          .catch(() => null);
      }
    }
    // Onglet changé pendant la lecture : le refresh lancé par ce clic affichera la bonne vue.
    if (ui.view !== view) return;
    render(data);
    $("status").hidden = true;
  } catch (err) {
    console.warn(err);
    $("status").hidden = false;
  }
}

async function askNode(name) {
  postErrors.delete(name);
  try {
    const response = await fetch(`/api/nodes/${encodeURIComponent(name)}/query`, { method: "POST" });
    if (!response.ok) postErrors.set(name, `Échec de l'interrogation (code ${response.status})`);
  } catch {
    postErrors.set(name, "Serveur injoignable : interrogation non envoyée");
  }
  refresh();
}

const $ = (id) => document.getElementById(id);

// Texte posé avec textContent, jamais comme HTML : une donnée de l'API ne peut pas injecter de balise.
function el(tag, cls, content) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (content !== undefined && content !== null) e.textContent = content;
  return e;
}

function pill(info) {
  return el("span", `pill ${info.tone}`, info.label);
}

function netTag(network) {
  const info = NETWORKS[network];
  return el("span", `net ${info?.cls ?? "other"}`, info?.label ?? network ?? "Réseau inconnu");
}

function render(data) {
  $("t-received").textContent = data.counters.received ?? "—";
  $("t-rejected").textContent = data.counters.rejected ?? "—";
  $("t-dedup").textContent = data.counters.deduplicated ?? "—";

  // Pas de reconstruction pendant un appui : sinon le bouton est remplacé et le clic se perd.
  if (!pointerDown) {
    // Demandes triées de la plus récente à la plus ancienne : la première vue est la dernière.
    const lastQuery = new Map();
    for (const q of data.queries) if (!lastQuery.has(q.node)) lastQuery.set(q.node, q);
    $("node-grid").replaceChildren(...data.nodes.map((n) => card(n, lastQuery.get(n.name))));
  }
  if (ui.view === "noeud") renderNodeView(data);
  if (ui.view === "rejets") renderRejects(data.rejects);
}

// `q` : dernière demande d'interrogation du nœud, ou undefined.
function card(n, q) {
  const top = el("div", "card-top");
  top.append(netTag(n.network), pill(NODE_STATES[n.state]));

  const head = el("div", "card-name");
  const open = el("button", "card-id", n.name);
  open.dataset.open = n.name;
  const idLabel = NETWORKS[n.network]?.idLabel ?? "Identifiant natif";
  head.append(open, el("span", "card-native", n.nativeId ? `${idLabel} ${n.nativeId}` : "Identifiant natif inconnu"));

  const vals = el("div", "vals");
  for (const key in MEASURES) {
    const cell = el("div");
    cell.append(el("b", null, formatMeasure(key, n.values[key])), el("span", null, MEASURES[key].label));
    vals.append(cell);
  }

  const meta = el("div", "card-meta");
  const link = formatLink(n.link);
  meta.append(
    el("span", null, n.ageS === null ? "Aucune mesure reçue" : `Dernière mesure il y a ${formatAge(n.ageS)}`),
    el("span", null, link ? `Liaison : ${link}` : "Qualité de liaison non fournie"),
  );

  const status = el("div", "card-query");
  if (postErrors.has(n.name)) {
    status.append(el("span", "err", postErrors.get(n.name)));
  } else if (q?.state) {
    status.append(pill(QUERY_STATES[q.state]), el("span", null, [formatClock(q.createdMs), q.detail].filter(Boolean).join(" · ")));
  } else {
    status.append(el("span", null, "Aucune interrogation"));
  }
  const busy = Boolean(q && QUERY_STATES[q.state]?.active);
  const ask = el("button", "btn",busy ? "En cours" : "Interroger");
  ask.dataset.ask = n.name;
  ask.disabled = busy;
  const foot = el("div", "card-foot");
  foot.append(status, ask);

  const article = el("article", "card");
  article.append(top, head, vals, meta, foot);
  return article;
}

function renderNodeView(data) {
  const n = data.nodes.find((x) => x.name === ui.node);
  $("node-title").textContent = n ? n.name : "Fiche d'un nœud";
  $("node-state").replaceChildren(...(n ? [netTag(n.network), pill(NODE_STATES[n.state])] : []));
  for (const chip of $("mes-chips").children) {
    chip.setAttribute("aria-pressed", String(chip.dataset.mes === ui.measure));
  }
  const box = $("node-chart");
  if (!n) box.replaceChildren(el("p", "muted", "Aucun nœud sélectionné."));
  else if (data.history === null) box.replaceChildren(el("p", "muted", "Historique indisponible pour l'instant."));
  else box.replaceChildren(drawChart(data.history, ui.measure));
}

// `rejects` : rejets du plus récent au plus ancien, ou null si la liste n'a pas pu être lue.
function renderRejects(rejects) {
  const note = rejects === null ? "Liste des rejets indisponible pour l'instant."
    : rejects.length === 0 ? "Aucun message rejeté pour l'instant."
    : "Messages rejetés, du plus récent au plus ancien (50 au plus).";
  $("reject-note").textContent = note;
  $("reject-table").hidden = !rejects?.length;
  $("reject-rows").replaceChildren(...(rejects ?? []).map((r) => {
    const reason = el("td");
    reason.append(r.reason ? pill(REJECT_REASONS[r.reason]) : "Raison inconnue");
    const network = el("td");
    network.append(netTag(r.network));
    const detail = el("td");
    detail.append(...r.details.map((d) => el("div", null, formatRejectDetail(d))));
    const row = el("tr");
    row.append(el("td", null, new Date(r.t).toLocaleString("fr-FR")), el("td", null, r.node ?? "Nœud inconnu"), network, reason, detail);
    return row;
  }));
}

const C = { width: 720, height: 230, left: 80, right: 704, top: 16, bottom: 200 };

function svg(tag, attrs, content) {
  const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (content !== undefined) e.textContent = content;
  return e;
}

function label(x, y, anchor, content) {
  return svg("text", { x, y, "text-anchor": anchor, class: "c-txt" }, content);
}

function drawChart(points, key) {
  const end = Date.now();
  const start = end - 60 * 60 * 1000;
  const root = svg("svg", { viewBox: `0 0 ${C.width} ${C.height}`, width: C.width, height: C.height });
  root.append(
    svg("line", { x1: C.left, x2: C.right, y1: C.bottom, y2: C.bottom, class: "c-axis" }),
    label(C.left, C.bottom + 18, "start", formatClock(start)),
    label(C.right, C.bottom + 18, "end", formatClock(end)),
  );

  // L'API donne les points du plus ancien au plus récent.
  const series = points.filter((p) => p[key] !== null && p.t >= start);
  if (series.length === 0) {
    root.append(label((C.left + C.right) / 2, (C.top + C.bottom) / 2, "middle", "Aucune mesure sur la dernière heure"));
    return root;
  }

  const values = series.map((p) => p[key]);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const x = (t) => (C.left + ((t - start) / (end - start)) * (C.right - C.left)).toFixed(1);
  const y = (v) => (C.bottom - ((v - min) / (max - min || 1)) * (C.bottom - C.top)).toFixed(1);
  root.append(
    svg("line", { x1: C.left, x2: C.right, y1: C.top, y2: C.top, class: "c-grid" }),
    label(C.left - 8, C.top + 4, "end", formatMeasure(key, max)),
    label(C.left - 8, C.bottom + 4, "end", formatMeasure(key, min)),
  );
  if (series.length === 1) {
    root.append(svg("circle", { cx: x(series[0].t), cy: y(values[0]), r: 2.5, class: "c-dot" }));
  } else {
    const coords = series.map((p) => `${x(p.t)},${y(p[key])}`).join(" ");
    root.append(svg("polyline", { points: coords, class: "c-line" }));
  }
  return root;
}

function showView(view) {
  ui.view = view;
  for (const v of VIEWS) {
    $(`view-${v}`).hidden = v !== view;
    $(`tab-${v}`).setAttribute("aria-selected", String(v === view));
  }
  refresh();
}

// Un seul écouteur délégué : il survit à la reconstruction des cartes.
$("app").addEventListener("click", (ev) => {
  const b = ev.target.closest("button");
  if (!b || b.disabled) return;
  if (b.dataset.view) {
    showView(b.dataset.view);
  } else if (b.dataset.open) {
    ui.node = b.dataset.open;
    showView("noeud");
    window.scrollTo(0, 0);
  } else if (b.dataset.mes) {
    ui.measure = b.dataset.mes;
    refresh();
  } else if (b.dataset.ask) {
    b.disabled = true;
    askNode(b.dataset.ask);
  }
});

$("node-grid").addEventListener("pointerdown", () => { pointerDown = true; });
window.addEventListener("pointerup", () => { pointerDown = false; });
window.addEventListener("pointercancel", () => { pointerDown = false; });

refresh();
setInterval(refresh, 2000);
