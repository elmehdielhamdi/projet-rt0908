/*
 * format.js — fonctions pures du tableau de bord.
 *
 * Deux rôles :
 *  1. Valider ce qui arrive du serveur avant tout affichage (« sanitize… ») :
 *     on ne garde que les champs attendus, avec le bon type ; tout le reste
 *     devient null, et une valeur null s'affiche comme absente.
 *  2. Formater pour l'affichage en français (virgule décimale, heures locales).
 *
 * Aucune fonction de ce fichier ne touche au DOM : elles sont testées avec
 * `node --test` (dossier tests/).
 */

/* ------------------------------------------------------------------ constantes du contrat */

// Une couleur par réseau : la classe CSS correspond aux jetons --lora, --zig, --thr.
export const NETWORKS = {
  lorawan: { label: "LoRaWAN", cls: "lora" },
  zigbee: { label: "Zigbee", cls: "zig" },
  thread: { label: "Thread", cls: "thr" },
};
export const NETWORK_ORDER = ["lorawan", "zigbee", "thread"];

// Période d'émission par réseau (contrat, section 1). Ne sert que de repli quand
// l'API n'a pas encore donné `period_s` pour un nœud (nœud découvert par le flux).
export const DEFAULT_PERIODS_S = { lorawan: 30, zigbee: 15, thread: 5 };

// Les quatre mesures (contrat, section 2), avec le nombre de décimales affichées.
export const MEASURES = [
  { key: "temperature", label: "Température", unit: "°C", decimals: 1, min: -40, max: 60 },
  { key: "humidity", label: "Humidité", unit: "%", decimals: 1, min: 0, max: 100 },
  { key: "pressure", label: "Pression", unit: "hPa", decimals: 1, min: 900, max: 1100 },
  { key: "battery", label: "Batterie", unit: "%", decimals: 0, min: 0, max: 100 },
];
export const MEASURE_BY_KEY = Object.fromEntries(MEASURES.map((m) => [m.key, m]));

// États d'un nœud (contrat, section 1) : libellé en toutes lettres et teinte de la pastille.
export const NODE_STATES = {
  en_ligne: { label: "En ligne", tone: "ok" },
  en_retard: { label: "En retard", tone: "warn" },
  perdu: { label: "Perdu", tone: "bad" },
};

// États d'une interrogation (contrat, section 6).
export const QUERY_STATES = {
  envoyee: { label: "Envoyée", tone: "mute", active: true },
  en_attente: { label: "En attente", tone: "info", active: true },
  reussie: { label: "Réussie", tone: "ok", active: false },
  expiree: { label: "Expirée", tone: "bad", active: false },
};

// Raisons de rejet (contrat, section 5), en clair.
export const REJECT_REASONS = {
  hors_plage: "Valeur hors plage",
  invalide: "Donnée invalide",
  rejeu: "Trame rejouée",
};

/* ------------------------------------------------------------------ validation de base */

/** Nombre fini, ou null. Une chaîne « 12 » n'est pas acceptée : le contrat envoie des nombres JSON. */
export function num(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

/** Chaîne non vide, coupée à `max` caractères, ou null. */
export function text(value, max = 200) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (trimmed === "") return null;
  return trimmed.length > max ? trimmed.slice(0, max - 1) + "…" : trimmed;
}

/** Horodatage ISO 8601 → millisecondes depuis l'époque, ou null. */
export function parseTime(value) {
  if (typeof value !== "string" || value.length > 40) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

/** Garde une valeur seulement si elle fait partie des clés connues de `table`. */
function oneOf(value, table) {
  return typeof value === "string" && Object.hasOwn(table, value) ? value : null;
}

/* ------------------------------------------------------------------ validation des objets du contrat */

/** Qualité de liaison : quatre nombres, chacun éventuellement absent. */
export function sanitizeLink(raw) {
  const link = raw && typeof raw === "object" ? raw : {};
  return {
    rssi: num(link.rssi),
    snr: num(link.snr),
    lqi: num(link.lqi),
    gateways: num(link.gateways),
  };
}

/** Les quatre mesures d'un objet reçu, chacune nombre ou null. */
function sanitizeValues(raw) {
  const out = {};
  for (const m of MEASURES) out[m.key] = num(raw[m.key]);
  return out;
}

/** Objet nœud de l'API (contrat, section 7). Renvoie null si le nom manque. */
export function sanitizeNode(raw) {
  if (!raw || typeof raw !== "object") return null;
  const name = text(raw.node, 64);
  if (!name) return null;
  const meta = raw.meta && typeof raw.meta === "object" && !Array.isArray(raw.meta) ? raw.meta : {};
  return {
    name,
    network: text(raw.network, 32),
    nativeId: text(raw.native_id, 80),
    role: text(raw.role, 60),
    periodS: num(raw.period_s),
    serverState: oneOf(raw.state, NODE_STATES),
    lastSeenMs: parseTime(raw.last_seen),
    ageS: num(raw.age_s),
    values: sanitizeValues(raw),
    link: sanitizeLink(raw.link),
    meta,
  };
}

/** Mesure normalisée (contrat, section 5), reçue par le flux SSE. */
export function sanitizeMeasure(raw) {
  if (!raw || typeof raw !== "object") return null;
  const name = text(raw.node, 64);
  const receivedMs = parseTime(raw.received_at);
  if (!name || receivedMs === null) return null;
  return {
    name,
    network: text(raw.network, 32),
    nativeId: text(raw.native_id, 80),
    receivedMs,
    values: sanitizeValues(raw),
    link: sanitizeLink(raw.link),
  };
}

/** Point d'historique : `{received_at, temperature, humidity, pressure, battery, link}`. */
export function sanitizeHistoryPoint(raw) {
  if (!raw || typeof raw !== "object") return null;
  const t = parseTime(raw.received_at);
  if (t === null) return null;
  return { t, ...sanitizeValues(raw) };
}

/** Objet demande (contrat, section 7). */
export function sanitizeQuery(raw) {
  if (!raw || typeof raw !== "object") return null;
  const id = text(raw.id, 64);
  const node = text(raw.node, 64);
  if (!id || !node) return null;
  return {
    id,
    node,
    network: text(raw.network, 32),
    state: oneOf(raw.state, QUERY_STATES),
    detail: text(raw.detail, 300),
    createdMs: parseTime(raw.created_at),
    updatedMs: parseTime(raw.updated_at),
    expiresMs: parseTime(raw.expires_at),
    durationMs: num(raw.duration_ms),
  };
}

/** Une entrée de `details` d'un rejet. La valeur reçue peut être de n'importe quel type. */
function sanitizeRejectDetail(raw) {
  if (!raw || typeof raw !== "object") return null;
  let value = null;
  if (typeof raw.value === "number" && Number.isFinite(raw.value)) value = raw.value;
  else if (typeof raw.value === "string") value = raw.value.slice(0, 80);
  else if (typeof raw.value === "boolean") value = String(raw.value);
  return {
    field: text(raw.field, 40),
    value,
    min: num(raw.min),
    max: num(raw.max),
    message: text(raw.message, 300),
  };
}

/** Rejet (contrat, section 5). `node` vaut null quand le nœud n'a pas été identifié. */
export function sanitizeReject(raw) {
  if (!raw || typeof raw !== "object") return null;
  const details = Array.isArray(raw.details)
    ? raw.details.slice(0, 8).map(sanitizeRejectDetail).filter(Boolean)
    : [];
  return {
    node: text(raw.node, 64),
    network: text(raw.network, 32),
    receivedMs: parseTime(raw.received_at),
    reason: text(raw.reason, 40),
    details,
  };
}

/** Compteurs (contrat, section 5). */
export function sanitizeCounters(raw) {
  const c = raw && typeof raw === "object" ? raw : {};
  return {
    received: num(c.received),
    accepted: num(c.accepted),
    rejected: num(c.rejected),
    deduplicated: num(c.deduplicated),
    replays: num(c.replays),
  };
}

/* ------------------------------------------------------------------ formatage */

const numberFormats = new Map();

/**
 * Nombre au format français avec exactement `decimals` décimales, ou null si
 * la valeur n'est pas un nombre. Le signe moins typographique (−) remplace le tiret.
 */
export function formatNumber(value, decimals = 0) {
  if (num(value) === null) return null;
  if (Number(value.toFixed(decimals)) === 0) value = 0; // −0,04 arrondi s'écrit « 0,0 », pas « −0,0 »
  let f = numberFormats.get(decimals);
  if (!f) {
    f = new Intl.NumberFormat("fr-FR", { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
    numberFormats.set(decimals, f);
  }
  return f.format(value).replace("-", "−");
}

/** Entier au format français (« 1 284 »), ou null. */
export function formatCount(value) {
  return formatNumber(value, 0);
}

/** Mesure avec son unité (« 21,4 °C »), ou null si la valeur est absente. */
export function formatMeasure(key, value) {
  const m = MEASURE_BY_KEY[key];
  const n = m ? formatNumber(value, m.decimals) : null;
  return n === null ? null : `${n} ${m.unit}`;
}

const pad2 = (n) => String(n).padStart(2, "0");

/**
 * Âge en secondes → texte court qui change chaque seconde tant qu'il reste lisible :
 * « 4 s », « 3 min 07 s », « 2 h 05 min », « 3 j 04 h ». Null si l'âge est inconnu.
 */
export function formatAge(seconds) {
  if (num(seconds) === null) return null;
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${pad2(s % 60)} s`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ${pad2(Math.floor((s % 3600) / 60))} min`;
  return `${Math.floor(s / 86400)} j ${pad2(Math.floor((s % 86400) / 3600))} h`;
}

/** Durée en millisecondes → « 0,4 s », « 23,4 s », « 1 min 15 s ». */
export function formatDuration(ms) {
  if (num(ms) === null || ms < 0) return null;
  if (ms < 60000) return `${formatNumber(ms / 1000, 1)} s`;
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)} min ${pad2(s % 60)} s`;
}

/** Heure locale « 14:02:11 », ou null. */
export function formatClock(ms) {
  if (num(ms) === null) return null;
  return new Date(ms).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

/** Heure locale courte « 14:00 » (graduations de la courbe). */
export function formatClockShort(ms) {
  if (num(ms) === null) return null;
  return new Date(ms).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
}

/** Période d'émission (« 30 s »). */
export function formatPeriod(seconds) {
  const n = formatNumber(seconds, Number.isInteger(seconds) ? 0 : 1);
  return n === null ? null : `${n} s`;
}

/** Pluriel français simple : « 1 passerelle », « 2 passerelles ». */
export function plural(count, singular, pluralForm = singular + "s") {
  return `${formatCount(count)} ${Math.abs(count) >= 2 ? pluralForm : singular}`;
}

/* ------------------------------------------------------------------ règles métier */

/**
 * État d'un nœud selon l'âge de sa dernière mesure et sa période P (contrat, section 1) :
 * en ligne si âge < 1,5 P ; en retard si âge < 3 P ; perdu sinon, ou si aucune mesure.
 * Renvoie null si la période est inconnue (on garde alors l'état donné par l'API).
 */
export function computeNodeState(ageS, periodS) {
  if (num(periodS) === null || periodS <= 0) return null;
  if (num(ageS) === null) return "perdu";
  if (ageS >= 3 * periodS) return "perdu";
  if (ageS >= 1.5 * periodS) return "en_retard";
  return "en_ligne";
}

/**
 * Décalage entre l'horloge du serveur et celle du navigateur, en ms.
 * L'API donne pour un nœud `last_seen` et `age_s` calculés à la même heure serveur :
 * heure serveur ≈ last_seen + age_s. On soustrait l'heure locale de réception.
 * Ainsi l'âge affiché ne dépend pas d'une horloge locale mal réglée.
 */
export function estimateClockOffset(lastSeenMs, ageS, localNowMs) {
  if (num(lastSeenMs) === null || num(ageS) === null || num(localNowMs) === null) return null;
  return lastSeenMs + ageS * 1000 - localNowMs;
}

/** Médiane d'une liste de nombres (null si vide) : résiste à une valeur aberrante. */
export function median(values) {
  const v = values.filter((x) => num(x) !== null).sort((a, b) => a - b);
  if (v.length === 0) return null;
  const mid = Math.floor(v.length / 2);
  return v.length % 2 ? v[mid] : (v[mid - 1] + v[mid]) / 2;
}

/** Âge en secondes d'un instant serveur, à l'heure locale `localNowMs` corrigée du décalage. */
export function ageSeconds(lastSeenMs, localNowMs, offsetMs = 0) {
  if (num(lastSeenMs) === null || num(localNowMs) === null) return null;
  return Math.max(0, (localNowMs + (num(offsetMs) ?? 0) - lastSeenMs) / 1000);
}

/**
 * Délai avant la prochaine tentative de reconnexion : 1 s, 2 s, 4 s… plafonné à 30 s,
 * avec ±20 % d'aléa pour que plusieurs onglets ne reviennent pas tous en même temps.
 * `random` est injectable pour les tests.
 */
export function retryDelayMs(attempt, random = Math.random) {
  const base = Math.min(30000, 1000 * 2 ** Math.max(0, attempt));
  return Math.round(base * (0.8 + 0.4 * random()));
}

/** Libellé de l'identifiant natif selon le réseau. */
export function nativeIdLabel(network) {
  return { lorawan: "DevEUI", zigbee: "Adresse IEEE", thread: "ML-EID" }[network] ?? "Identifiant natif";
}

/**
 * Qualité de liaison en texte. LoRaWAN : RSSI, SNR et nombre de passerelles ;
 * Zigbee : LQI ; sinon « non fournie ». Seules les valeurs présentes sont écrites.
 */
export function formatLink(link) {
  const l = link ?? {};
  const parts = [];
  if (num(l.rssi) !== null) parts.push(`RSSI ${formatNumber(l.rssi, 0)} dBm`);
  if (num(l.snr) !== null) parts.push(`SNR ${formatNumber(l.snr, 1)} dB`);
  if (num(l.lqi) !== null) parts.push(`LQI ${formatNumber(l.lqi, 0)}`);
  if (num(l.gateways) !== null) parts.push(plural(l.gateways, "passerelle"));
  return parts.length ? parts.join(" · ") : null;
}

const META_LABELS = {
  application_id: "Application ChirpStack",
  dev_eui: "DevEUI",
  network_address: "Adresse réseau (16 bits)",
  device_type: "Type d'équipement Zigbee",
  thread_role: "Rôle Thread",
  rloc16: "RLOC16",
};
const DEVICE_TYPES = { Coordinator: "Coordinateur", Router: "Routeur", EndDevice: "Terminal" };
const THREAD_ROLES = { leader: "Leader", router: "Routeur", child: "Terminal", sleepy_child: "Terminal endormi" };

/**
 * Informations utiles de `meta` (contrat, section 8), sous forme de paires
 * [libellé, valeur affichable]. Les clés inconnues sont ignorées ; le DevEUI
 * n'est pas répété s'il est déjà l'identifiant natif.
 */
export function metaEntries(meta, nativeId = null) {
  const out = [];
  if (!meta || typeof meta !== "object") return out;
  for (const key of Object.keys(META_LABELS)) {
    const raw = meta[key];
    let value = null;
    if (key === "network_address") {
      const n = num(raw);
      if (n !== null && Number.isInteger(n) && n >= 0 && n <= 0xffff) value = "0x" + n.toString(16).padStart(4, "0");
      else value = text(raw, 20);
    } else if (key === "device_type") {
      value = DEVICE_TYPES[raw] ?? text(raw, 40);
    } else if (key === "thread_role") {
      value = THREAD_ROLES[raw] ?? text(raw, 40);
    } else {
      value = text(raw, 80);
    }
    if (value === null) continue;
    if (key === "dev_eui" && value === nativeId) continue;
    out.push([META_LABELS[key], value]);
  }
  return out;
}

/** Valeur reçue dans un rejet, avec l'unité de la mesure si elle est numérique. */
function describeValue(field, value) {
  if (value === null) return "absente";
  if (typeof value === "number") return formatMeasure(field, value) ?? formatNumber(value, 2);
  return `« ${value} »`;
}

/**
 * Une entrée `details` d'un rejet en une phrase. Le champ `message`, quand il
 * existe, est affiché tel quel (contrat, section 5).
 */
export function describeRejectDetail(d) {
  const m = MEASURE_BY_KEY[d.field];
  const fieldLabel = m ? m.label : d.field ?? "Champ inconnu";
  if (d.message) return d.field ? `${fieldLabel} : ${d.message}` : d.message;
  let sentence = `${fieldLabel} : ${describeValue(d.field, d.value)} reçu`;
  if (d.min !== null && d.max !== null) {
    const unit = m ? ` ${m.unit}` : "";
    sentence += `, plage valide de ${formatNumber(d.min, 0)} à ${formatNumber(d.max, 0)}${unit}`;
  }
  return sentence;
}

/** Libellé d'un réseau, y compris inconnu (affiché tel quel) ou absent. */
export function networkLabel(network) {
  return NETWORKS[network]?.label ?? network ?? "Réseau inconnu";
}
