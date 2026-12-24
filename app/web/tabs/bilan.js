// Onglet « Bilan annuel » : rétrospective d'une année (chiffre d'ouverture comparé aux mêmes dates de l'année
// précédente, faits marquants, podium des catégories, douze mois). Paramètre d'onglet : `year=<AAAA>` ; la période de
// la barre ne s'applique pas. Calculs côté serveur (app/analytics/yearly.py).
import { KIND_COLORS } from "../charts.js";
import { isMasked, MASK } from "../privacy.js";
import { withTip } from "../svg.js";
import { el, emptyNote, hasTab, money, moneyRound, percent, section, signedMoney, visuallyHidden } from "../ui.js";

export const id = "bilan";
export const title = "Bilan annuel";

const NBSP = "\u00a0";
const NUMBER = new Intl.NumberFormat("fr-FR");
const SHARE = new Intl.NumberFormat("fr-FR", { style: "percent", maximumFractionDigits: 1 });
const POINTS = new Intl.NumberFormat("fr-FR", { maximumFractionDigits: 1, signDisplay: "exceptZero" });
const MONTH_LONG = new Intl.DateTimeFormat("fr-FR", { month: "long", timeZone: "UTC" });
const MONTH_SHORT = new Intl.DateTimeFormat("fr-FR", { month: "short", timeZone: "UTC" });
const SERIES = [
  { key: "expenses", label: "Dépenses", kind: "expense", color: `var(${KIND_COLORS.expense})` },
  { key: "income", label: "Revenus", kind: "income", color: `var(${KIND_COLORS.income})` },
];
const MEDALS = ["🥇", "🥈", "🥉"];
const PLACES = ["Première place", "Deuxième place", "Troisième place"];

// --- Mots et dates --------------------------------------------------------------------------------

/** « 1 ticket », « 12 tickets » (zéro au singulier, comme en français). */
function count(n, one, many = `${one}s`) {
  return `${NUMBER.format(n)}${NBSP}${n > 1 ? many : one}`;
}

function capital(text) {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** Énumération : « mars », « mars et avril », « mars, avril et mai ». */
function listing(items) {
  return items.length < 2 ? items.join("") : `${items.slice(0, -1).join(", ")} et ${items.at(-1)}`;
}

function utcMonth(year, month) {
  return new Date(Date.UTC(year, month - 1, 1));
}

/** "2026-03" ou "2026-03-14" → « mars ». */
function monthName(iso) {
  const [y, m] = iso.split("-").map(Number);
  return MONTH_LONG.format(utcMonth(y, m));
}

function monthYear(iso) {
  return `${monthName(iso)}${NBSP}${iso.slice(0, 4)}`;
}

/** "2026-03-01" → « 1er mars ». */
function dayName(iso) {
  const day = Number(iso.slice(8, 10));
  return `${day === 1 ? "1er" : day}${NBSP}${monthName(iso)}`;
}

/** « le 3 mars », « du 3 au 8 mars » ou « du 28 février au 4 mars ». */
function dayRange(start, end) {
  if (start === end) return `le ${dayName(start)}`;
  const first = Number(start.slice(8, 10));
  const from = start.slice(0, 7) === end.slice(0, 7) ? (first === 1 ? "1er" : String(first)) : dayName(start);
  return `du ${from} au ${dayName(end)}`;
}

function monthBounds(key) {
  const [y, m] = key.split("-").map(Number);
  return { from: `${key}-01`, to: new Date(Date.UTC(y, m, 0)).toISOString().slice(0, 10) };
}

/** « Année 2025 », « 2026, jusqu’au 23 décembre »… : ce que le bilan couvre vraiment. */
function heading(data) {
  if (data.partial_start && data.partial_end) return `${data.year}, ${dayRange(data.start, data.end)}`;
  if (data.partial_start) return `${data.year}, à partir du ${dayName(data.start)}`;
  if (data.partial_end) return `${data.year}, jusqu’au ${dayName(data.end)}`;
  return `Année ${data.year}`;
}

// --- En-tête : choix de l'année, impression ------------------------------------------------------------

function yearButton(ctx, year, text, name) {
  return el("button", { type: "button", className: "bilan-step-year", disabled: year === undefined,
                        attrs: { "aria-label": year === undefined ? `${name}${NBSP}: aucune` : `${name}${NBSP}: ${year}` },
                        on: { click: () => ctx.navigate("bilan", { year: String(year) }) } },
    el("span", { text, attrs: { "aria-hidden": "true" } }));
}

/** Ouvre l'impression du navigateur : chiffres dépliés, et « Bilan 2026 » comme nom de fichier proposé. */
function printReview(year, figures) {
  const before = { title: document.title, open: figures.open };
  figures.open = true;
  document.title = `Bilan ${year}`;
  window.addEventListener("afterprint", () => {
    figures.open = before.open;
    document.title = before.title;
  }, { once: true });
  window.print();
}

function header(ctx, data, figures) {
  const older = data.years.filter((y) => y < data.year).at(-1);
  const newer = data.years.find((y) => y > data.year);
  return el("div", { className: "bilan-head" },
    el("nav", { className: "bilan-years", attrs: { "aria-label": "Année du bilan" } },
      yearButton(ctx, older, "‹", "Année précédente"),
      el("strong", { text: String(data.year), attrs: { "aria-current": "page" } }),
      yearButton(ctx, newer, "›", "Année suivante")),
    figures && typeof window.print === "function"
      ? el("button", { type: "button", className: "bilan-print", text: "Imprimer ou enregistrer en PDF",
                       on: { click: () => printReview(data.year, figures) } }) : null);
}

// --- Ouverture ------------------------------------------------------------------------------------------

/**
 * Écart avec les mêmes dates de l'année précédente ; rien sans comparaison ou montant masqué (un pourcentage en dirait
 * déjà trop). `sense` : +1 si une hausse est une bonne nouvelle, −1 si c'est une mauvaise.
 */
function change(current, previous, year, kind, sense) {
  if (previous === null || previous === undefined || isMasked(kind)) return null;
  const before = Number(previous);
  const delta = Math.round((Number(current) - before) * 100) / 100;
  if (delta === 0) return el("p", { className: "variation", text: `Autant qu’en ${year}` });
  const text = before > 0 ? `${percent(delta / before)} par rapport à ${year} (${signedMoney(delta, kind)})`
    : `${signedMoney(delta, kind)} par rapport à ${year}`;
  return el("p", { className: `variation ${delta * sense > 0 ? "good" : "bad"}`, text });
}

/** Le taux d'épargne relie deux montants : il disparaît dès que l'un des deux est masqué. */
function rateHidden() {
  return isMasked("savings") || isMasked("income");
}

function rateChange(current, previous, year) {
  if (current === null || previous === null || previous === undefined || rateHidden()) return null;
  const points = Math.round((current - previous) * 1000) / 10;
  if (points === 0) return el("p", { className: "variation", text: `Autant qu’en ${year}` });
  const unit = Math.abs(points) >= 2 ? "points" : "point";
  return el("p", { className: `variation ${points > 0 ? "good" : "bad"}`,
                   text: `${POINTS.format(points)}${NBSP}${unit} par rapport à ${year}` });
}

function figure(label, value, ...notes) {
  return el("div", { className: "bilan-figure" }, el("dt", { text: label }),
    el("dd", {}, el("span", { className: "bilan-figure-value", text: value }), ...notes));
}

/** Avec quoi l'année est comparée, ou pourquoi elle ne l'est pas. */
function comparisonText(data) {
  const c = data.comparison;
  if (c.available) {
    return data.partial_start || data.partial_end
      ? `Comparaison sur les mêmes dates de ${c.year}${NBSP}: ${dayRange(c.start, c.end)}.`
      : `Comparaison avec toute l’année ${c.year}.`;
  }
  const start = `Pas de comparaison avec ${c.year}${NBSP}: `;
  if (c.reason === "starts") return `${start}les données ne commencent que le ${dayName(c.since)}${NBSP}${c.year}.`;
  if (c.reason === "gap") {
    return `${start}aucune opération en ${listing(c.months.map(monthYear))}, un relevé manque peut-être.`;
  }
  return `${start}aucune opération à ces dates.`;
}

function opening(data) {
  const t = data.totals;
  const past = data.comparison.totals;
  const year = data.comparison.year;
  const debits = Number(t.unclassified_debits) > 0
    ? el("p", { className: "tile-note", text: `dont ${money(t.unclassified_debits, "expense")} à classer` }) : null;
  const credits = Number(t.unclassified_credits) > 0
    ? el("p", { className: "tile-note", text: `+ ${money(t.unclassified_credits, "income")} de crédits à classer` })
    : null;
  return el("section", { className: "card bilan-opening" },
    el("h2", { text: heading(data) }),
    el("div", { className: "bilan-main" },
      el("p", { className: "bilan-main-label", text: "Dépensé" }),
      el("p", { className: "bilan-main-value", text: money(t.expenses, "expense") }),
      change(t.expenses, past?.expenses, year, "expense", -1), debits),
    el("dl", { className: "bilan-figures-row" },
      figure("Reçu", money(t.income, "income"), change(t.income, past?.income, year, "income", 1), credits),
      figure("Épargné", money(t.savings, "savings"), change(t.savings, past?.savings, year, "savings", 1)),
      t.rate === null ? null : figure("Taux d’épargne", rateHidden() ? MASK : SHARE.format(t.rate),
        rateChange(t.rate, past?.rate, year))),
    el("p", { className: "muted small", text: comparisonText(data) }),
    data.gaps.length ? el("p", { className: "muted small", text: `${capital(listing(data.gaps.map(monthName)))}${NBSP}: `
      + "aucune opération, donc hors des moyennes et des jours sans dépense." }) : null);
}

// --- Faits marquants ------------------------------------------------------------------------------------

/** Lien vers les opérations concernées, ou null si l'onglet Transactions est désactivé. */
function operations(ctx, params) {
  return hasTab(ctx, "transactions")
    ? { text: "Voir les opérations", open: () => ctx.navigate("transactions", params) } : null;
}

/** Liste des faits : ceux qui n'ont pas de donnée n'existent pas. */
function factList(ctx, data) {
  const f = data.facts;
  const whole = { from: data.start, to: data.end };
  const search = (shop) => (shop.search ? operations(ctx, { q: shop.search, ...whole }) : null);
  const facts = [];
  const add = (emoji, label, value, text, link = null) => facts.push({ emoji, label, value, text, link });

  if (Number(data.per_day) > 0) {
    add("📅", "Moyenne par jour", money(data.per_day, "expense"), `de dépenses, sur ${count(data.days, "jour")}`);
  }
  if (f.favorite && f.favorite.count > 1) {
    add("💙", "Commerçant préféré", f.favorite.name,
      `${count(f.favorite.count, "passage")}, ${money(f.favorite.amount, "expense")} en tout`, search(f.favorite));
  }
  if (f.costliest) {
    add("🛒", "Commerçant le plus coûteux", f.costliest.name,
      `${money(f.costliest.amount, "expense")} en ${count(f.costliest.count, "passage")}`, search(f.costliest));
  }
  if (f.largest) {
    const { date, search: q } = f.largest;
    add("💥", "Plus grosse dépense", money(f.largest.amount, "expense"),
      `${f.largest.name}, le ${dayName(date)}${f.largest.category ? ` (${f.largest.category})` : ""}`,
      operations(ctx, q ? { q, from: date, to: date } : { from: date, to: date }));
  }
  if (f.top_day) {
    const { date, amount, recurring } = f.top_day;
    const fixed = Number(recurring) <= 0 ? ""
      : Number(recurring) === Number(amount) ? ", uniquement des charges récurrentes"
        : `, dont ${money(recurring, "expense")} de charges récurrentes`;
    add("🔥", "Jour le plus cher", capital(dayName(date)),
      `${money(amount, "expense")} en ${count(f.top_day.count, "opération")}${fixed}`,
      operations(ctx, { from: date, to: date }));
  }
  for (const [emoji, label, month] of [["🌿", "Mois le plus sage", f.quiet_month],
                                       ["🎢", "Mois le plus dépensier", f.busy_month]]) {
    if (month) {
      add(emoji, label, capital(monthName(month.month)), `${money(month.amount, "expense")} de dépenses`,
        operations(ctx, monthBounds(month.month)));
    }
  }
  if (f.no_spend) {
    add("🧘", "Jours sans dépense", count(f.no_spend.days, "jour"),
      `sur ${NUMBER.format(f.no_spend.of)}, hors charges récurrentes`);
    const streak = f.no_spend.streak;
    if (streak && streak.length > 1) {
      add("🏅", "Plus longue série sans dépense", count(streak.length, "jour"), dayRange(streak.start, streak.end));
    }
  }
  if (f.recurring) {
    const r = f.recurring;
    const ended = r.active > 0 && r.active < r.count
      ? `, dont ${NUMBER.format(r.active)} encore ${r.active > 1 ? "actives" : "active"} le ${dayName(data.end)}` : "";
    add("🔁", "Charges récurrentes", money(r.paid, "expense"),
      count(r.count, "charge régulière", "charges régulières") + ended + (Number(r.yearly) > 0
        ? `${ended ? `${NBSP}:` : ","} environ ${money(r.per_month, "expense")} par mois, soit ${
          money(r.yearly, "expense")} par an` : ""),
      hasTab(ctx, "abonnements") ? { text: "Voir les abonnements", open: () => ctx.navigate("abonnements") } : null);
  }
  if (f.automatic) {
    const a = f.automatic;                             // tronqué : « 100 % » veut dire toutes
    add("🗂️", "Classement automatique", SHARE.format(Math.floor(a.ratio * 100 + 1e-9) / 100),
      `${count(a.count, "opération")} sur ${NUMBER.format(a.operations)} ${a.count > 1 ? "classées" : "classée"} `
      + "sans intervention");
  }
  if (f.receipts) {
    const { item, family, count: receipts } = f.receipts;
    if (item) {
      add("🧺", "Article le plus acheté", item.label,
        `dans ${count(item.count, "ticket")} sur ${NUMBER.format(receipts)}`);
    }
    if (family) {
      add("🏬", "Rayon principal", family.name, `${money(family.amount, "expense")} d’après les tickets de caisse`,
        hasTab(ctx, "courses") ? { text: "Voir le rayon", open: () => ctx.navigate("courses",
          { family: String(family.id), ...whole }) } : null);
    }
    add("🧾", "Tickets de caisse", count(receipts, "ticket"),
      receipts > 1 ? "détaillés article par article" : "détaillé article par article",
      hasTab(ctx, "courses") ? { text: "Voir les courses", open: () => ctx.navigate("courses", whole) } : null);
  }
  return facts;
}

function factCards(ctx, data) {
  const facts = factList(ctx, data);
  if (!facts.length) return null;
  return el("section", { className: "bilan-block" },
    el("h2", { className: "bilan-title", text: "Faits marquants" }),
    el("ul", { className: "bilan-facts" }, facts.map((fact) => el("li", { className: "tile bilan-fact" },
      el("p", { className: "tile-label" }, el("span", { text: `${fact.emoji} `, attrs: { "aria-hidden": "true" } }),
        fact.label),
      el("p", { className: "tile-value", text: fact.value }),
      el("p", { className: "muted small", text: fact.text }),
      fact.link ? el("button", { type: "button", className: "link bilan-link", on: { click: fact.link.open } },
        fact.link.text, visuallyHidden(`${NBSP}: ${fact.label.toLowerCase()}`)) : null))),
    el("p", { className: "muted small bilan-foot", text: "Les jours sont ceux inscrits par la banque. Commerçants, plus "
      + "grosse dépense et jours sans dépense laissent de côté les charges récurrentes, débitées une fois par mois pour "
      + "un montant stable." }));
}

// --- Podium -----------------------------------------------------------------------------------------------

function podium(ctx, data) {
  if (!data.podium.length) return null;
  const top = Number(data.podium[0].amount);
  const open = (id) => () => ctx.navigate("categories", { id: String(id), from: data.start, to: data.end });
  return section("Podium des dépenses", el("ol", { className: "bilan-podium" }, data.podium.map((c, i) => {
    const masked = isMasked("expense");
    const block = el("span", { className: "bilan-podium-step", attrs: { "aria-hidden": "true" } });
    block.style.setProperty("--h", String(Number(c.amount) / top));
    const inside = [
      el("span", { className: "bilan-medal", text: MEDALS[i], attrs: { "aria-hidden": "true" } }),
      visuallyHidden(`${PLACES[i]}${NBSP}: `),
      el("span", { className: "bilan-podium-name", text: c.name }), " ",
      el("span", { className: "bilan-podium-amount", text: money(c.amount, "expense") }), " ",
      masked || c.share === null ? null
        : el("span", { className: "bilan-podium-note", text: `${SHARE.format(c.share)} des dépenses` }), " ",
      evolution(c, data.comparison.year), block];
    return el("li", {}, hasTab(ctx, "categories")
      ? el("button", { type: "button", className: "bilan-podium-place", on: { click: open(c.id) } }, inside)
      : el("div", { className: "bilan-podium-place" }, inside));
  })));
}

/** Évolution d'une catégorie sur un an ; rien sans comparaison, montant masqué ou catégorie alors remboursée. */
function evolution(category, year) {
  if (category.previous === null || isMasked("expense")) return null;
  const before = Number(category.previous);
  if (before < 0) return null;
  const delta = Number(category.amount) - before;
  const text = before === 0 ? `rien en ${year}` : delta === 0 ? `autant qu’en ${year}`
    : `${percent(delta / before)} sur un an`;
  const tone = before === 0 || delta === 0 ? "" : delta < 0 ? "good" : "bad";
  return el("span", { className: `variation ${tone}`.trim(), text });
}

// --- Douze mois --------------------------------------------------------------------------------------------

/** Repère rond (1, 2 ou 5 × 10ⁿ) sous le maximum, et sa moitié. */
function gridValues(max) {
  if (!(max > 0)) return [];
  const unit = 10 ** Math.floor(Math.log10(max));
  const mark = [5, 2, 1].find((n) => n * unit <= max) * unit;
  return [mark, mark / 2];
}

function legend() {
  return el("ul", { className: "bilan-legend" }, SERIES.map((s) => {
    const key = el("span", { className: "swatch" });
    key.style.setProperty("--swatch", s.color);
    return el("li", {}, key, s.label);
  }));
}

function columns(data) {
  const plotted = (row, key) => Math.max(Number(row[key] || 0), 0);
  const maxOf = (keys) => Math.max(...data.months.flatMap((row) => keys.map((key) => plotted(row, key))));
  const shared = maxOf(SERIES.map((s) => s.key));
  // Une seule des deux séries masquée : chacune a son échelle, sinon la visible trahirait l'autre.
  const split = isMasked("expense") !== isMasked("income");
  const scale = Object.fromEntries(SERIES.map((s) => [s.key, split ? maxOf([s.key]) : shared]));
  const marks = SERIES.some((s) => isMasked(s.kind)) ? [] : gridValues(shared);

  const axis = marks.map((value) => {
    const label = el("span", { className: "bilan-mark", text: moneyRound(value, "expense") });
    label.style.setProperty("--at", String(value / shared));
    return label;
  });
  const lines = marks.map((value) => {
    const line = el("span", { className: "bilan-line" });
    line.style.setProperty("--at", String(value / shared));
    return line;
  });
  const months = data.months.map((row) => {
    const known = row.expenses !== null;
    const bars = known ? SERIES.map((s) => {
      const bar = el("span", { className: "bilan-bar" });
      bar.style.setProperty("--h", String(scale[s.key] > 0 ? plotted(row, s.key) / scale[s.key] : 0));
      bar.style.setProperty("--bar", s.color);
      return bar;
    }) : [];
    const [y, m] = row.month.split("-").map(Number);
    const name = MONTH_SHORT.format(utcMonth(y, m));
    const node = el("div", { className: `bilan-month${known ? "" : " empty"}` },
      el("div", { className: "bilan-bars" }, bars),
      el("span", { className: "bilan-month-name", text: name }),
      el("span", { className: "bilan-month-letter", text: capital(name).charAt(0) }));
    if (!known) {
      node.setAttribute("aria-hidden", "true");
      return el("li", {}, node);
    }
    node.tabIndex = 0;
    node.setAttribute("role", "img");
    const cut = data.partial_end && row.month === data.end.slice(0, 7) ? `jusqu’au ${dayName(data.end)}`
      : data.partial_start && row.month === data.start.slice(0, 7) ? `à partir du ${dayName(data.start)}` : null;
    return el("li", {}, withTip(node, () => [capital(monthYear(row.month)),
      ...SERIES.map((s) => `${s.label}${NBSP}: ${money(row[s.key], s.kind)}`), cut]));
  });
  const plot = el("div", { className: "bilan-plot" },
    el("div", { className: "bilan-axis", attrs: { "aria-hidden": "true" } }, axis),
    el("div", { className: "bilan-area" }, lines, el("ul", { className: "bilan-months" }, months)));
  plot.style.setProperty("--axis", marks.length ? `${moneyRound(marks[0], "expense").length + 1}ch` : "0px");
  return plot;
}

/** Les mêmes chiffres en tableau (repliés à l'écran, dépliés à l'impression). */
function monthsTable(data) {
  const cell = (value, kind) => el("td", { className: "num", text: value === null ? "—" : money(value, kind) });
  return el("details", { className: "bilan-details" },
    el("summary", { text: "Voir les chiffres" }),
    el("div", { className: "scroll-x" }, el("table", { className: "data-table" },
      el("caption", { className: "visually-hidden", text: `Dépenses et revenus de ${data.year}, mois par mois` }),
      el("thead", {}, el("tr", {}, el("th", { scope: "col", text: "Mois" }),
        SERIES.map((s) => el("th", { scope: "col", className: "num", text: s.label })))),
      el("tbody", {}, data.months.map((row) => el("tr", {},
        el("th", { scope: "row", text: capital(monthName(row.month)) }),
        SERIES.map((s) => cell(row[s.key], s.kind))))),
      el("tfoot", {}, el("tr", {}, el("th", { scope: "row", text: "Total" }),
        SERIES.map((s) => cell(data.totals[s.key], s.kind)))))));
}

// --- États vides et rendu ------------------------------------------------------------------------------------

function emptyReview(ctx, data) {
  if (data.years.length) {
    const nearest = data.years.reduce((a, b) => (Math.abs(b - data.year) < Math.abs(a - data.year) ? b : a));
    return section(`Année ${data.year}`, emptyNote(`Aucune opération en ${data.year} sur les comptes affichés.`),
      el("button", { type: "button", text: `Voir le bilan ${nearest}`,
                     on: { click: () => ctx.navigate("bilan", { year: String(nearest) }) } }));
  }
  const releves = hasTab(ctx, "releves");
  return section("Pas encore de bilan",
    emptyNote(ctx.accountIds.length
      ? "Aucune opération sur les comptes choisis. Le menu des comptes permet d’en afficher d’autres."
      : "Le bilan se construit avec les opérations importées. Déposer un relevé suffit pour commencer, une année "
        + "entière donne le meilleur résultat."),
    releves && !ctx.accountIds.length
      ? el("button", { type: "button", text: "Ouvrir les relevés", on: { click: () => ctx.navigate("releves") } }) : null);
}

export async function render(container, ctx) {
  const params = {};
  const wanted = Number(ctx.params.year);
  if (/^\d{4}$/.test(ctx.params.year || "") && wanted >= 1900 && wanted <= 2200) params.year = wanted;
  if (ctx.accountIds.length) params.accounts = ctx.accountIds.join(",");
  const data = await ctx.api.get("/tabs/bilan/summary", params);

  if (data.empty) {
    container.replaceChildren(el("div", { className: "bilan" },
      data.years.length ? header(ctx, data, null) : null, emptyReview(ctx, data)));
    return;
  }
  const figures = monthsTable(data);
  container.replaceChildren(el("div", { className: "bilan" },
    header(ctx, data, figures),
    opening(data),
    factCards(ctx, data),
    podium(ctx, data),
    section("Mois par mois", legend(), columns(data), figures)));
}
