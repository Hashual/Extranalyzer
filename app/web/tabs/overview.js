// Onglet « Vue d'ensemble » : tuiles de totaux (avec leur tendance sur un an), dépenses par catégorie (anneau et
// barres), évolution mensuelle, plus grosses hausses, prochaines échéances.
import { CATEGORY_COLORS, cssVar, hatch, isTouch, KIND_COLORS, mountChart } from "../charts.js";
import { icon } from "../icons.js";
import { periodLabel } from "../period.js";
import { isMasked, MASK } from "../privacy.js";
import { svgEl } from "../svg.js";
import { el, emptyNote, formatDate, hasTab, money, moneyRound, monthLabels, percent, scopeParams, section, setFill,
  signedMoney } from "../ui.js";

export const id = "overview";
export const title = "Vue d'ensemble";

const UNCLASSIFIED = "À classer";
const OTHERS = "Autres";
const PERCENT = new Intl.NumberFormat("fr-FR", { style: "percent", maximumFractionDigits: 0 });
/** Part d'un total ; une petite dépense affiche « < 1 % », pas « 0 % ». */
const share = (ratio) => (ratio > 0 && ratio < 0.01 ? "< 1 %" : PERCENT.format(ratio));
const VIEW_KEY = "extranalyzer.overview.chart";

// sens : +1 si une hausse est une bonne nouvelle, −1 si c'est une mauvaise. `trend` : champ de la série mensuelle.
const TILES = [
  // Les débits à classer comptent dans les Dépenses ; les crédits à classer restent hors des Revenus.
  { key: "expenses", label: "Dépenses", kind: "expense", sense: -1, unclassified: "unclassified_debits",
    trend: (m) => Number(m.expenses), note: (x) => `dont ${money(x, "expense")} à classer` },
  { key: "income", label: "Revenus", kind: "income", sense: 1, unclassified: "unclassified_credits",
    trend: (m) => Number(m.income), note: (x) => `+ ${money(x, "income")} de crédits à classer` },
  { key: "savings_net", label: "Épargne", kind: "savings", sense: 1, trend: (m) => Number(m.savings_net) },
  { key: "balance", label: "Solde", kind: "balance", sense: 1,
    trend: (m) => Number(m.income) - Number(m.expenses) - Number(m.savings_net) },
];

/** Mini-barres d'un an (une par mois, le dernier mois appuyé) : la tendance derrière le chiffre, sans échelle. */
function sparkline(values, label) {
  const top = Math.max(...values, 0);
  const bottom = Math.min(...values, 0);
  if (values.length < 3 || top === bottom) return null;
  const height = 24;
  const y = (v) => ((top - v) / (top - bottom)) * height;
  return svgEl("svg", { class: "spark", viewBox: `0 0 ${values.length * 5 - 2} ${height}`, role: "img",
    "aria-label": label },
  values.map((v, i) => svgEl("rect", { x: i * 5, width: 3, rx: 1, y: Math.min(y(v), y(0)),
    height: Math.max(Math.abs(y(v) - y(0)), 0.75), class: i === values.length - 1 ? "last" : null })));
}

function variation(current, previous, sense, kind, reference) {
  const delta = Number(current) - Number(previous);
  const ratio = Number(previous) === 0 ? "" : `${percent(delta / Math.abs(Number(previous)))} · `;
  // Montant masqué : ni pourcentage (il se recouperait) ni couleur (elle donnerait le sens).
  const text = isMasked(kind) ? MASK : `${ratio}${signedMoney(delta, kind)}`;
  const tone = isMasked(kind) || delta === 0 ? "" : delta * sense > 0 ? "good" : "bad";
  return el("p", { className: `variation ${tone}`.trim(), text: `${text} vs ${reference}` });
}

function tiles(data, ctx) {
  return el("div", { className: "tiles" }, TILES.map((t) => {
    const masked = isMasked(t.kind);
    const tile = el("div", { className: "tile" },
      el("div", { className: "tile-head" },
        el("p", { className: "tile-label", text: t.label }),
        masked ? null : sparkline(data.trend.map(t.trend), `${t.label} : tendance sur ${data.trend.length} mois`)),
      el("p", { className: "tile-value", text: money(data.totals[t.key], t.kind) }));
    if (data.compare_totals) {
      tile.append(variation(data.totals[t.key], data.compare_totals[t.key], t.sense, t.kind, periodLabel(ctx.compare)));
    }
    if (t.unclassified && Number(data.totals[t.unclassified]) > 0) {
      tile.append(el("p", { className: "tile-note", text: t.note(data.totals[t.unclassified]) }));
    }
    return tile;
  }));
}

/** Une comparaison avec une période antérieure aux premiers relevés est partielle : le dire plutôt que d'afficher
 *  « +300 % » sans explication. */
function coverageNote(data, ctx) {
  if (!ctx.compare || !data.data_from || ctx.compare.from >= data.data_from) return null;
  return el("p", { className: "tile-note coverage-note",
    text: `Comparaison partielle : les données commencent le ${formatDate(data.data_from)}.` });
}

/** Lien d'une catégorie (Catégories, ou Transactions « à classer ») ; null si l'onglet est désactivé. */
function categoryLink(ctx, category) {
  if (category.id === null) {
    return hasTab(ctx, "transactions") ? () => ctx.navigate("transactions", { category: "none" }) : null;
  }
  return hasTab(ctx, "categories") ? () => ctx.navigate("categories", { id: category.id }) : null;
}

/** Montant affiché dans un graphique : jamais négatif (remboursements supérieurs aux dépenses). */
const plotted = (value) => Math.max(Number(value), 0);

/**
 * Couleur d'une catégorie selon son rang sur toutes les données (la même d'une période à l'autre) : les premières ont
 * leur couleur, les suivantes le gris « Autres », « À classer » des hachures.
 */
function colorScale(ranking) {
  const known = new Map(CATEGORY_COLORS.slice(0, ranking.length).map((color, i) => [ranking[i], cssVar(color)]));
  return { of: (name) => known.get(name) || cssVar("--chart-other"), has: (name) => known.has(name) };
}

/** Parts de l'anneau : catégories à couleur propre, puis « Autres », puis « À classer ». */
function slices(categories, scale) {
  const main = categories.filter((c) => scale.has(c.name) && plotted(c.amount) > 0)
    .map((c) => ({ name: c.name, value: plotted(c.amount), color: scale.of(c.name), category: c }));
  const rest = categories.filter((c) => !scale.has(c.name) && c.name !== UNCLASSIFIED);
  const others = rest.reduce((sum, c) => sum + plotted(c.amount), 0);
  if (others > 0) main.push({ name: OTHERS, value: others, color: cssVar("--chart-other"), category: null });
  const pending = categories.find((c) => c.name === UNCLASSIFIED);
  if (pending && plotted(pending.amount) > 0) {
    main.push({ name: UNCLASSIFIED, value: plotted(pending.amount), color: hatch(), category: pending });
  }
  return main;
}

function donut(ctx, host, parts) {
  mountChart(host, {
    type: "doughnut",
    data: {
      labels: parts.map((p) => p.name),
      datasets: [{ data: parts.map((p) => p.value), backgroundColor: parts.map((p) => p.color),
                   borderColor: cssVar("--surface"), borderWidth: 2 }],
    },
    options: {
      cutout: "68%",
      plugins: {
        legend: { display: false },          // la liste voisine nomme chaque couleur
        tooltip: { callbacks: { label: (item) => `${item.label} : ${money(item.raw, "expense")}` } },
      },
      onClick: (_event, elements) => {
        const category = elements.length && !isTouch() ? parts[elements[0].index].category : null;
        const open = category && categoryLink(ctx, category);
        if (open) open();
      },
    },
  });
}

function categoryBars(ctx, categories, scale) {
  const total = categories.reduce((sum, c) => sum + plotted(c.amount), 0);
  const max = Math.max(...categories.map((c) => plotted(c.amount)), 0);
  return el("ul", { className: "bars" }, categories.map((c) => {
    const fill = setFill(el("span", { className: `bar-fill${c.name === UNCLASSIFIED ? " hatched" : ""}` }),
      max > 0 ? plotted(c.amount) / max : 0, scale.of(c.name));
    const open = categoryLink(ctx, c);
    return el("li", {}, el("button", { type: "button", className: "bar-row-button", disabled: !open,
                                       on: { click: () => open && open() } },
      el("span", { className: "bar-name", text: c.name }),
      el("span", { className: "bar-share muted",
        text: total > 0 && !isMasked("expense") ? share(plotted(c.amount) / total) : "" }),
      el("span", { className: "bar-amount", text: money(c.amount, "expense") }),
      el("span", { className: "bar-track" }, fill)));
  }));
}

function categoriesCard(ctx, data, scale) {
  const heading = "Dépenses par catégorie";
  if (!data.by_category.length) return { node: section(heading, emptyNote("Aucune dépense sur la période.")) };
  const host = el("div", { className: "chart chart-donut" });
  const node = section(heading, el("div", { className: "breakdown" },
    el("div", { className: "donut-wrap" }, host,
      el("p", { className: "donut-total" },
        el("span", { className: "muted small", text: "Total" }),
        el("strong", { text: money(data.totals.expenses, "expense") }))),
    categoryBars(ctx, data.by_category, scale)));
  return { node, draw: () => donut(ctx, host, slices(data.by_category, scale)) };
}

// --- Évolution mensuelle : revenus et dépenses, ou dépenses par catégorie ----------------------------

function flowsChart(host, months) {
  const bar = (label, key, kind, color) => ({ type: "bar", label, kind, order: 2, backgroundColor: cssVar(color),
    data: months.map((m) => Number(m[key])) });
  mountChart(host, {
    data: {
      labels: monthLabels(months.map((m) => m.month)),
      datasets: [
        bar("Revenus", "income", "income", KIND_COLORS.income),
        bar("Dépenses", "expenses", "expense", KIND_COLORS.expense),
        { type: "line", label: "Épargne", kind: "savings", order: 1, data: months.map((m) => Number(m.savings_net)),
          borderColor: cssVar(KIND_COLORS.savings), backgroundColor: cssVar(KIND_COLORS.savings) },
      ],
    },
    options: evolutionOptions(["income", "expense", "savings"], false),
  });
}

/** Montant d'une catégorie dans un mois ; `hasOwn` : une catégorie peut s'appeler « constructor ». */
function spentIn(month, name) {
  return Object.hasOwn(month.by_category, name) ? month.by_category[name] : 0;
}

function stackedChart(host, months, scale) {
  const names = new Set(months.flatMap((m) => Object.keys(m.by_category)));
  const own = [...names].filter((n) => scale.has(n));
  const rest = [...names].filter((n) => !scale.has(n) && n !== UNCLASSIFIED);
  const series = (label, color, value) => ({ type: "bar", label, kind: "expense", stack: "depenses",
    backgroundColor: color, borderColor: cssVar("--surface"), borderWidth: 1, data: months.map(value) });
  const datasets = own.map((n) => series(n, scale.of(n), (m) => plotted(spentIn(m, n))));
  if (rest.length) {
    datasets.push(series(OTHERS, cssVar("--chart-other"),
      (m) => rest.reduce((sum, n) => sum + plotted(spentIn(m, n)), 0)));
  }
  if (names.has(UNCLASSIFIED)) {
    datasets.push(series(UNCLASSIFIED, hatch(), (m) => plotted(spentIn(m, UNCLASSIFIED))));
  }
  mountChart(host, { data: { labels: monthLabels(months.map((m) => m.month)), datasets },
    options: evolutionOptions(["expense"], true) });
}

function evolutionOptions(kinds, stacked) {
  // L'axe porte plusieurs types de montants : il est masqué dès que l'un d'eux l'est.
  const axisKind = kinds.find((kind) => isMasked(kind)) || kinds[0];
  return {
    interaction: { mode: "index", intersect: false },
    scales: { x: { stacked }, y: { stacked, ticks: { callback: (v) => moneyRound(v, axisKind) } } },
    plugins: {
      legend: { position: "bottom" },
      tooltip: {
        filter: (item) => item.raw !== 0,
        callbacks: { label: (item) => `${item.dataset.label} : ${money(item.raw, item.dataset.kind)}` },
      },
    },
  };
}

function evolutionCard(data, scale) {
  const months = data.trend.length ? data.trend : data.monthly;
  const host = el("div", { className: "chart chart-wide" });
  const views = { flows: ["Revenus et dépenses", () => flowsChart(host, months)],
    categories: ["Par catégorie", () => stackedChart(host, months, scale)] };
  let view = "flows";
  try { if (localStorage.getItem(VIEW_KEY) in views) view = localStorage.getItem(VIEW_KEY); } catch { /* bloqué */ }

  const buttons = el("div", { className: "segmented", attrs: { role: "group", "aria-label": "Présentation" } },
    Object.entries(views).map(([key, [label]]) => el("button", { type: "button", text: label, dataset: { view: key },
      on: { click: () => {
        view = key;
        try { localStorage.setItem(VIEW_KEY, key); } catch { /* bloqué : choix valable pour cet affichage */ }
        draw();
      } } })));
  function draw() {
    for (const b of buttons.children) b.setAttribute("aria-pressed", String(b.dataset.view === view));
    views[view][1]();
  }
  const node = el("section", { className: "card" },
    el("div", { className: "card-head" }, el("h2", { text: "Évolution mois par mois" }), buttons), host);
  return { node, draw };
}

// --- Listes ------------------------------------------------------------------------------------------

function increasesCard(data, ctx) {
  const reference = ctx.compare ? periodLabel(ctx.compare) : "la période précédente";
  return section("Plus grosses hausses", data.top_increases.length
    ? el("ul", { className: "plain-list" }, data.top_increases.map((row) => el("li", {},
      el("span", { text: row.name }),
      el("span", { className: "amount neg", text: signedMoney(row.increase, "expense") }))))
    : emptyNote(`Aucune hausse par rapport à ${reference}.`),
  data.top_increases.length ? el("p", { className: "muted small", text: `Par rapport à ${reference}.` }) : null);
}

function recurringCard(data) {
  return section("Dépenses récurrentes", data.recurring.length
    ? el("ul", { className: "plain-list" }, data.recurring.map((row) => el("li", {},
      el("span", { className: "label", text: row.label_norm, title: row.label_norm }),
      el("span", { className: "amount", text: `${money(row.current_amount, "expense")} / mois` }))))
    : emptyNote("Aucune dépense récurrente détectée : il faut au moins trois mois de période."));
}

const DUE_SHOWN = 5;
const DUE_DAY = new Intl.DateTimeFormat("fr-FR", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" });

/** Prochains prélèvements (onglet Abonnements) : chargés après coup, l'accueil n'attend pas leur détection. */
function upcomingCard(ctx) {
  const node = section("Prochaines échéances", el("p", { className: "muted", text: "Recherche des prélèvements…" }));
  const show = (...content) => node.replaceChildren(node.firstElementChild, ...content);
  const open = () => ctx.navigate("abonnements");
  const load = async () => {
    const accounts = ctx.accountIds.length ? { accounts: ctx.accountIds.join(",") } : {};
    const { upcoming } = await ctx.api.get("/tabs/abonnements/summary", accounts);
    if (!upcoming.items.length) {
      show(emptyNote("Aucun prélèvement régulier attendu dans les 30 jours."));
      return;
    }
    const rest = upcoming.items.length - DUE_SHOWN;
    show(
      el("p", { className: "muted small" }, "Reste à débiter ce mois-ci : ",
        el("strong", { className: "due-total", text: money(upcoming.month_total, "expense") })),
      el("ul", { className: "plain-list due-list" }, upcoming.items.slice(0, DUE_SHOWN).map((item) => el("li", {},
        el("span", { className: "due-date muted",
          text: item.overdue ? "attendu" : DUE_DAY.format(new Date(`${item.date}T00:00:00Z`)) }),
        el("span", { className: "label", text: item.name, title: item.name }),
        el("span", { className: "amount", text: `${item.variable ? "≈ " : ""}${money(item.amount, "expense")}` })))),
      el("button", { type: "button", className: "link",
        text: rest > 1 ? `Voir les ${rest} autres et les alertes`
          : rest === 1 ? "Voir l'autre échéance et les alertes" : "Voir tous les abonnements", on: { click: open } }));
  };
  load().catch((e) => show(el("p", { className: "error", text: `Échéances indisponibles : ${e.message}` })));
  return node;
}

const SHORTCUTS = [
  ["analyses", "Analyses", "Où va l'argent, rythme du mois, calendrier des dépenses"],
  ["bilan", "Bilan annuel", "L'année en chiffres et ses faits marquants"],
];

/** Vues détaillées : sur téléphone elles sont dans « Plus », donc peu visibles sans ce rappel. */
function shortcuts(ctx) {
  const links = SHORTCUTS.filter(([tab]) => hasTab(ctx, tab));
  return links.length ? el("div", { className: "shortcuts" }, links.map(([tab, name, hint]) =>
    el("button", { type: "button", className: "shortcut", on: { click: () => ctx.navigate(tab) } },
      icon(tab), el("strong", { text: name }), el("span", { className: "muted small", text: hint }), icon("next"))))
    : null;
}

/** Aucune opération en base : dire par où commencer plutôt qu'afficher des zéros. */
function welcome(ctx) {
  return section("Bienvenue dans Extranalyzer",
    el("p", { text: "Aucune opération pour l'instant. Deux façons de commencer :" }),
    el("div", { className: "actions" },
      el("button", { type: "button", className: "primary", text: "Déposer un relevé PDF",
        on: { click: () => document.getElementById("upload-input").click() } }),
      hasTab(ctx, "banque") ? el("button", { type: "button", text: "Connecter ma banque",
        on: { click: () => ctx.navigate("banque") } }) : null));
}

export async function render(container, ctx) {
  const data = await ctx.api.get("/tabs/overview/summary", scopeParams(ctx));
  if (data.data_from === null) {
    container.replaceChildren(welcome(ctx));
    return;
  }
  const scale = colorScale(data.category_rank);
  const categories = categoriesCard(ctx, data, scale);
  const evolution = evolutionCard(data, scale);

  container.replaceChildren(...[
    tiles(data, ctx),
    coverageNote(data, ctx),
    categories.node,
    evolution.node,
    el("div", { className: "grid-2" }, increasesCard(data, ctx),
      hasTab(ctx, "abonnements") ? upcomingCard(ctx) : recurringCard(data)),
    shortcuts(ctx),
  ].filter(Boolean));

  categories.draw?.();
  evolution.draw();
}
