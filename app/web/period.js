// Calculs de période de la barre commune : mois, trimestres et années entiers, période de comparaison, décalage.
// Dates en chaînes ISO AAAA-MM-JJ, calculs en UTC pour éviter les décalages horaires. Aucun accès à la page.

export const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

const MONTHS_SHORT = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."];

function iso(date) {
  return date.toISOString().slice(0, 10);
}

function parts(isoDate) {
  const [y, m, d] = isoDate.split("-").map(Number);
  return { y, m: m - 1, d };
}

function utc(y, m, d) {
  return iso(new Date(Date.UTC(y, m, d)));
}

/** Vrai pour une date ISO qui existe (« 2025-02-31 » a la bonne forme mais pas de sens). */
export function isDate(text) {
  if (!ISO_DATE.test(text || "")) return false;
  const { y, m, d } = parts(text);
  return utc(y, m, d) === text;
}

const FIRST_DAY = "1970-01-01";
const LAST_DAY = "2199-12-31";
const MAX_DAYS = 50 * 366;

/**
 * Vrai pour deux dates réelles, dans l'ordre, et plausibles : une année en cours de frappe (« 0202 ») ne lance pas un
 * calcul sur vingt siècles. Le serveur applique ses propres bornes, un peu plus larges.
 */
export function isPeriod(from, to) {
  return isDate(from) && isDate(to) && from <= to && from >= FIRST_DAY && to <= LAST_DAY
    && daysBetween(from, to) <= MAX_DAYS;
}

export function addDays(isoDate, n) {
  const { y, m, d } = parts(isoDate);
  return utc(y, m, d + n);
}

export function daysBetween(a, b) {
  return Math.round((Date.parse(b) - Date.parse(a)) / 86400000);
}

export function monthRange(anchor) {
  const { y, m } = parts(anchor);
  return { from: utc(y, m, 1), to: utc(y, m + 1, 0) };
}

export function quarterRange(anchor) {
  const { y, m } = parts(anchor);
  const start = Math.floor(m / 3) * 3;
  return { from: utc(y, start, 1), to: utc(y, start + 3, 0) };
}

export function yearRange(anchor) {
  const { y } = parts(anchor);
  return { from: utc(y, 0, 1), to: utc(y, 11, 31) };
}

function shiftYear(isoDate, n) {
  const { y, m, d } = parts(isoDate);
  const lastDay = new Date(Date.UTC(y + n, m + 1, 0)).getUTCDate();
  return utc(y + n, m, Math.min(d, lastDay));
}

/** Nombre de mois entiers couverts (0 si la période ne commence pas un 1er ou ne finit pas un fin de mois). */
export function wholeMonths(period) {
  if (!period.from.endsWith("-01") || !addDays(period.to, 1).endsWith("-01")) return 0;
  const f = parts(period.from);
  const t = parts(period.to);
  return (t.y - f.y) * 12 + (t.m - f.m) + 1;
}

/**
 * Période de même durée, `steps` crans plus tard (ou plus tôt si négatif) : en mois entiers quand la période en est
 * faite (un mois, un trimestre, une année…), sinon en jours.
 */
export function shiftPeriod(period, steps) {
  const months = wholeMonths(period);
  if (months > 0) {
    const f = parts(period.from);
    const start = f.m + steps * months;
    return { from: utc(f.y, start, 1), to: utc(f.y, start + months, 0) };
  }
  const days = steps * (daysBetween(period.from, period.to) + 1);
  return { from: addDays(period.from, days), to: addDays(period.to, days) };
}

export function comparePeriod(period, mode) {
  if (mode === "yoy") {
    // Un mois entier se compare au mois entier : février finit le 29 une année bissextile, le 28 sinon.
    const to = wholeMonths(period) > 0 ? monthRange(shiftYear(period.to, -1)).to : shiftYear(period.to, -1);
    return { mode, from: shiftYear(period.from, -1), to };
  }
  if (mode === "previous") return { mode, ...shiftPeriod(period, -1) };
  return null;
}

/** Date du jour dans le fuseau du navigateur (toISOString donnerait la veille après minuit en France). */
export function localToday() {
  const now = new Date();
  return utc(now.getFullYear(), now.getMonth(), now.getDate());
}

/**
 * Repère des raccourcis Mois / Trimestre / Année : aujourd'hui s'il est dans la période affichée (sinon, après
 * « Année », la fin au 31/12 ferait afficher décembre), la fin de la période sinon.
 */
export function shortcutAnchor(from, to) {
  const today = localToday();
  if (!isPeriod(from, to)) return today;
  return from <= today && today <= to ? today : to;
}

/** Raccourci auquel la période correspond exactement : « month », « quarter », « year » ou null. */
export function periodKind(period) {
  const months = wholeMonths(period);
  const { m } = parts(period.from);
  if (months === 1) return "month";
  if (months === 3 && m % 3 === 0) return "quarter";
  if (months === 12 && m === 0) return "year";
  return null;
}

/** Libellé court : « oct. 2026 », « T4 2026 », « 2026 », sinon les deux dates (« 01/01 – 31/10/26 », l'année n'étant
 *  répétée que si elle change). */
export function periodLabel({ from, to }) {
  const f = parts(from);
  const t = parts(to);
  const kind = periodKind({ from, to });
  if (kind === "month") return `${MONTHS_SHORT[f.m]} ${f.y}`;
  if (kind === "quarter") return `T${f.m / 3 + 1} ${f.y}`;
  if (kind === "year") return String(f.y);
  const dm = (p) => `${String(p.d).padStart(2, "0")}/${String(p.m + 1).padStart(2, "0")}`;
  const yy = (p) => String(p.y).slice(2);
  return f.y === t.y ? `${dm(f)} – ${dm(t)}/${yy(t)}` : `${dm(f)}/${yy(f)} – ${dm(t)}/${yy(t)}`;
}
