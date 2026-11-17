/*
 * chart.js — courbe d'historique dessinée en SVG, sans bibliothèque.
 *
 * Le travail est coupé en deux :
 *  - buildChartModel() calcule tout (échelles, graduations, segments, interruptions)
 *    et ne renvoie que des nombres et des textes : c'est testable sans navigateur ;
 *  - renderChart() transforme ce modèle en éléments SVG.
 *
 * Choix d'affichage :
 *  - axe du temps exact : la fenêtre va de « maintenant − 60 min » à « maintenant »,
 *    graduée toutes les 10 minutes à l'heure locale ;
 *  - axe des valeurs gradué avec des pas « ronds » (1, 2, 2,5 ou 5 × 10^n) ;
 *  - la ligne est coupée quand deux mesures sont séparées de plus de 3 périodes
 *    (le seuil « perdu » du contrat) : le silence du nœud est visible, il n'est
 *    jamais comblé par un trait inventé ;
 *  - la dernière mesure est marquée par un point et sa valeur.
 */

import { MEASURE_BY_KEY, formatNumber, formatMeasure, formatClock, formatClockShort, formatAge, num } from "./format.js";

export const CHART_HEIGHT = 230;
export const WINDOW_MS = 60 * 60 * 1000;
const MARGIN = { top: 26, right: 74, bottom: 30, left: 56 };
const SVG_NS = "http://www.w3.org/2000/svg";

/** Pas « rond » le plus proche au-dessus de `raw` : 1, 2, 2,5, 5 ou 10 × 10^n. */
export function niceStep(raw) {
  if (!(raw > 0) || !Number.isFinite(raw)) return 1;
  const exp = 10 ** Math.floor(Math.log10(raw));
  const f = raw / exp;
  const nice = f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10;
  return nice * exp;
}

/** Nombre de décimales nécessaires pour écrire exactement `step` (0,25 → 2). */
export function stepDecimals(step) {
  for (let d = 0; d <= 6; d++) {
    const scaled = step * 10 ** d;
    if (Math.abs(scaled - Math.round(scaled)) < 1e-9) return d;
  }
  return 6;
}

/**
 * Graduations de l'axe des valeurs couvrant [min, max] en `maxTicks` repères au plus.
 * Une série constante est élargie d'un pas pour rester lisible.
 */
export function niceTicks(min, max, maxTicks = 5) {
  if (!Number.isFinite(min) || !Number.isFinite(max)) return null;
  if (max < min) [min, max] = [max, min];
  if (max - min < 1e-9) {
    const pad = Math.max(Math.abs(min) * 0.005, 0.5);
    min -= pad;
    max += pad;
  }
  const step = niceStep((max - min) / Math.max(1, maxTicks - 1));
  const decimals = stepDecimals(step);
  const lo = Math.floor(min / step + 1e-9) * step;
  const hi = Math.ceil(max / step - 1e-9) * step;
  const ticks = [];
  const count = Math.round((hi - lo) / step);
  for (let i = 0; i <= count; i++) ticks.push(Number((lo + i * step).toFixed(decimals)));
  return { min: ticks[0], max: ticks[ticks.length - 1], step, decimals, ticks };
}

/** Repères de temps alignés sur l'heure locale (toutes les `stepMin` minutes) dans [start, end]. */
export function timeTicks(startMs, endMs, stepMin = 10) {
  const d = new Date(startMs);
  d.setSeconds(0, 0);
  d.setMinutes(d.getMinutes() + ((stepMin - (d.getMinutes() % stepMin)) % stepMin));
  if (d.getTime() < startMs) d.setMinutes(d.getMinutes() + stepMin);
  const out = [];
  while (d.getTime() <= endMs) {
    out.push(d.getTime());
    d.setMinutes(d.getMinutes() + stepMin);
  }
  return out;
}

/**
 * Coupe une série triée `[{t, v}]` en segments continus : un écart de plus de
 * `maxGapMs` entre deux mesures commence un nouveau segment.
 */
export function splitSegments(points, maxGapMs) {
  const segments = [];
  let current = [];
  for (const p of points) {
    if (current.length && p.t - current[current.length - 1].t > maxGapMs) {
      segments.push(current);
      current = [];
    }
    current.push(p);
  }
  if (current.length) segments.push(current);
  return segments;
}

/** Fonction affine qui envoie [d0, d1] sur [r0, r1]. */
export function linearScale(d0, d1, r0, r1) {
  const span = d1 - d0 || 1;
  return (v) => r0 + ((v - d0) / span) * (r1 - r0);
}

/**
 * Calcule tout ce qu'il faut pour dessiner la courbe.
 * @param {object} o
 * @param {Array<{t:number}>} o.points  historique (champ t en ms, plus les quatre mesures)
 * @param {string} o.key                mesure affichée (temperature, humidity…)
 * @param {number} o.nowMs              « maintenant », à l'heure du serveur
 * @param {number|null} o.periodS       période d'émission du nœud
 * @param {number} o.width              largeur disponible en pixels
 */
export function buildChartModel({ points, key, nowMs, periodS, width, height = CHART_HEIGHT, windowMs = WINDOW_MS }) {
  const measure = MEASURE_BY_KEY[key];
  const startMs = nowMs - windowMs;
  const w = Math.max(280, Math.round(width));
  const plot = { left: MARGIN.left, right: w - MARGIN.right, top: MARGIN.top, bottom: height - MARGIN.bottom };
  const x = linearScale(startMs, nowMs, plot.left, plot.right);

  const xTicks = timeTicks(startMs, nowMs, w < 420 ? 20 : 10).map((t) => ({ x: x(t), label: formatClockShort(t) }));

  // Seules les mesures présentes et dans la fenêtre sont dessinées.
  const series = points
    .map((p) => ({ t: p.t, v: num(p[key]) }))
    .filter((p) => p.v !== null && p.t >= startMs && p.t <= nowMs + 5000)
    .sort((a, b) => a.t - b.t);

  const base = { width: w, height, plot, unit: measure?.unit ?? "", label: measure?.label ?? key, xTicks, startMs, nowMs };
  if (series.length === 0) {
    return { ...base, empty: true, yTicks: [], segments: [], gaps: [], last: null, summary: `${base.label} : aucune mesure sur la dernière heure.` };
  }

  const values = series.map((p) => p.v);
  const vMin = Math.min(...values);
  const vMax = Math.max(...values);
  const ticks = niceTicks(vMin, vMax, 5);
  const y = linearScale(ticks.min, ticks.max, plot.bottom, plot.top);
  const yTicks = ticks.ticks.map((v) => ({ y: y(v), label: formatNumber(v, ticks.decimals) }));

  // Seuil d'interruption : 3 périodes (seuil « perdu ») ; 90 s si la période est inconnue.
  const maxGapMs = (num(periodS) !== null && periodS > 0 ? 3 * periodS : 30) * 1000;
  const raw = splitSegments(series, maxGapMs);
  const segments = raw.map((seg) => seg.map((p) => ({ x: x(p.t), y: y(p.v), t: p.t, v: p.v })));

  // Bandes d'interruption : entre deux segments, puis après la dernière mesure si le nœud s'est tu.
  const gaps = [];
  for (let i = 1; i < raw.length; i++) {
    const from = raw[i - 1][raw[i - 1].length - 1].t;
    const to = raw[i][0].t;
    gaps.push({ x0: x(from), x1: x(to), from, to, trailing: false });
  }
  const lastPoint = series[series.length - 1];
  const silentMs = nowMs - lastPoint.t;
  if (silentMs > maxGapMs) gaps.push({ x0: x(lastPoint.t), x1: plot.right, from: lastPoint.t, to: nowMs, trailing: true });

  const last = { x: x(lastPoint.t), y: y(lastPoint.v), t: lastPoint.t, v: lastPoint.v, label: formatNumber(lastPoint.v, measure?.decimals ?? 1) };
  const summary =
    `${base.label} sur la dernière heure : ${series.length} mesure${series.length > 1 ? "s" : ""}, ` +
    `de ${formatMeasure(key, vMin)} à ${formatMeasure(key, vMax)} ; dernière valeur ${formatMeasure(key, lastPoint.v)} à ${formatClock(lastPoint.t)}` +
    (gaps.length ? ` ; ${gaps.length} interruption${gaps.length > 1 ? "s" : ""}.` : ".");

  return { ...base, empty: false, yTicks, segments, gaps, last, silentMs, maxGapMs, count: series.length, summary };
}

/* ------------------------------------------------------------------ rendu SVG (navigateur) */

function svg(doc, tag, attrs = {}, content = null) {
  const e = doc.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, typeof v === "number" ? v.toFixed(1) : v);
  if (content !== null) e.textContent = content; // toujours textContent, jamais innerHTML
  return e;
}

/** Construit l'élément <svg> à partir du modèle. */
export function renderChart(model, doc = document) {
  const { width, height, plot } = model;
  const root = svg(doc, "svg", { viewBox: `0 0 ${width} ${height}`, width, height, role: "img", "aria-label": model.summary });
  root.setAttribute("width", String(width));
  root.setAttribute("height", String(height));

  // Unité au-dessus de l'axe des valeurs.
  root.append(svg(doc, "text", { x: plot.left - 8, y: 12, "text-anchor": "end", class: "c-txt c-unit" }, model.unit));

  // Graduations horizontales et valeurs.
  for (const t of model.yTicks) {
    root.append(svg(doc, "line", { x1: plot.left, x2: plot.right, y1: t.y, y2: t.y, class: "c-grid" }));
    root.append(svg(doc, "text", { x: plot.left - 8, y: t.y + 4, "text-anchor": "end", class: "c-txt" }, t.label));
  }

  // Axe du temps : trait de base, repères et heures.
  root.append(svg(doc, "line", { x1: plot.left, x2: plot.right, y1: plot.bottom, y2: plot.bottom, class: "c-axis" }));
  for (const t of model.xTicks) {
    root.append(svg(doc, "line", { x1: t.x, x2: t.x, y1: plot.bottom, y2: plot.bottom + 5, class: "c-axis" }));
    root.append(svg(doc, "text", { x: t.x, y: plot.bottom + 18, "text-anchor": "middle", class: "c-txt" }, t.label));
  }

  if (model.empty) {
    root.append(svg(doc, "text", { x: (plot.left + plot.right) / 2, y: (plot.top + plot.bottom) / 2, "text-anchor": "middle", class: "c-txt c-empty" }, "Aucune mesure sur la dernière heure"));
    return root;
  }

  // Bandes d'interruption, avec une infobulle native.
  for (const g of model.gaps) {
    const band = svg(doc, "rect", { x: g.x0, y: plot.top, width: Math.max(1, g.x1 - g.x0), height: plot.bottom - plot.top, class: "c-gap" });
    const what = g.trailing ? `Aucune mesure depuis ${formatClock(g.from)}` : `Aucune mesure de ${formatClock(g.from)} à ${formatClock(g.to)}`;
    band.append(svg(doc, "title", {}, what));
    root.append(band);
  }

  // Segments continus : aire claire, trait, et un point pour une mesure isolée.
  for (const seg of model.segments) {
    const pts = seg.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    if (seg.length === 1) {
      root.append(svg(doc, "circle", { cx: seg[0].x, cy: seg[0].y, r: 2.5, class: "c-dot" }));
      continue;
    }
    const first = seg[0];
    const lastP = seg[seg.length - 1];
    root.append(svg(doc, "polygon", { points: `${first.x.toFixed(1)},${plot.bottom} ${pts} ${lastP.x.toFixed(1)},${plot.bottom}`, class: "c-area" }));
    root.append(svg(doc, "polyline", { points: pts, class: "c-line" }));
  }

  // Extrémité : dernière mesure, point plein et valeur écrite.
  const { last } = model;
  root.append(svg(doc, "circle", { cx: last.x, cy: last.y, r: 4.5, class: "c-end" }));
  const room = width - last.x;
  const labelX = room > 60 ? last.x + 9 : last.x - 9;
  root.append(svg(doc, "text", { x: labelX, y: last.y + 4, "text-anchor": room > 60 ? "start" : "end", class: "c-txt c-last" }, `${last.label} ${model.unit}`));
  return root;
}

/** Légende sous la courbe, en une phrase. */
export function chartCaption(model) {
  if (model.empty) return `${model.label} en ${model.unit} : aucune mesure reçue sur la dernière heure.`;
  let cap = `${model.label} en ${model.unit}, de ${formatClockShort(model.startMs)} à ${formatClockShort(model.nowMs)}, ${model.count} mesure${model.count > 1 ? "s" : ""}.`;
  cap += ` La courbe est coupée quand le nœud se tait plus de ${formatAge(model.maxGapMs / 1000)} (trois périodes).`;
  const trailing = model.gaps.find((g) => g.trailing);
  if (trailing) cap += ` Elle s'arrête à la dernière mesure reçue, il y a ${formatAge(model.silentMs / 1000)}.`;
  return cap;
}
