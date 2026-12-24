// Onglet « Abonnements » : coût des prélèvements réguliers, alertes à surveiller, échéances des 30 prochains jours et
// liste des abonnements et des charges fixes. Détection côté serveur (app/analytics/subscriptions.py), sur les 24 mois
// avant aujourd'hui, quelle que soit la période choisie ailleurs.
import { isMasked } from "../privacy.js";
import { svgEl } from "../svg.js";
import { amount, el, emptyNote, formatDate, hasTab, money, section } from "../ui.js";

export const id = "abonnements";
export const title = "Abonnements";

const IGNORED_KEY = "extranalyzer.abonnements.ignored";
const IGNORED_MAX = 500;             // les plus anciens identifiants s'effacent
const ALERTS_SHOWN = 3;
const DAYS_SHOWN = 8;
const STALE_DAYS = 10;               // au-delà, les relevés importés ne couvrent plus les derniers prélèvements

const UNITS = { weekly: "par semaine", monthly: "par mois", quarterly: "par trimestre", yearly: "par an" };
const EVERY = { weekly: "chaque semaine", monthly: "chaque mois", quarterly: "chaque trimestre", yearly: "chaque année" };
const DAY = new Intl.DateTimeFormat("fr-FR", { weekday: "short", day: "numeric", month: "short", timeZone: "UTC" });
const DAY_SHORT = new Intl.DateTimeFormat("fr-FR", { day: "numeric", month: "short", timeZone: "UTC" });
const DAY_LONG = new Intl.DateTimeFormat("fr-FR", { day: "numeric", month: "long", timeZone: "UTC" });

const utcDate = (iso) => new Date(`${iso}T00:00:00Z`);

/** Date courte ou longue, « 1er » compris (Intl écrit « 1 janv. »). */
const formatDay = (format, iso) => format.format(utcDate(iso)).replace(/(^|\s)1 /, "$11er ");

function plural(n, word, many = `${word}s`) {
  return `${n} ${n > 1 ? many : word}`;
}

/** Montant sans couleur de signe (tout est une dépense ici) ; masqué, il est annoncé comme tel. */
function sum(value, kind = "expense") {
  return isMasked(kind) ? amount(value, kind) : el("span", { className: "amount", text: money(value, kind) });
}

// --- Alertes ignorées (propres au navigateur) -----------------------------------------------------

function loadIgnored() {
  try {
    const saved = JSON.parse(localStorage.getItem(IGNORED_KEY) || "[]");
    return new Set((Array.isArray(saved) ? saved : []).filter((v) => typeof v === "string"));
  } catch {
    return new Set();
  }
}

function saveIgnored(ignored) {
  try {
    localStorage.setItem(IGNORED_KEY, JSON.stringify([...ignored].slice(-IGNORED_MAX)));
  } catch {
    // navigation privée ou stockage bloqué : le choix vaut pour cet affichage seulement
  }
}

// --- Tuiles ----------------------------------------------------------------------------------------

function tile(label, value, note) {
  return el("div", { className: "tile" },
    el("p", { className: "tile-label", text: label }),
    el("p", { className: "tile-value" }, value),
    note ? el("p", { className: "variation" }, note) : null);
}

function tiles(data) {
  const { subscriptions: subs, charges } = data.totals;
  const withCharges = (value) => (charges.active ? ["et ", sum(value), " de charges fixes"] : null);
  const late = subs.late + charges.late;
  const notes = [charges.active ? `et ${plural(charges.active, "charge fixe", "charges fixes")}` : null,
                 late ? `dont ${late} en retard` : null].filter(Boolean).join(", ");
  return el("div", { className: "tiles" },
    tile("Abonnements par mois", sum(subs.monthly), withCharges(charges.monthly)),
    tile("Abonnements par an", sum(subs.yearly), withCharges(charges.yearly)),
    tile("Reste à débiter ce mois-ci", sum(data.upcoming.month_total),
      `d'ici le ${formatDay(DAY_LONG, data.upcoming.month_end)}, charges comprises`),
    tile("Abonnements actifs", String(subs.active), notes));
}

// --- À surveiller ----------------------------------------------------------------------------------

const ALERTS = {
  price_increase: {
    label: "Hausse de tarif", link: "Voir les prélèvements",
    text: (a) => [sum(a.old_amount), " → ", sum(a.new_amount), ` ${EVERY[a.cadence]} depuis le ${formatDate(a.date)}, soit `,
                  sum(a.extra_yearly), " de plus par an."],
  },
  duplicate: {
    label: "Débit en double\u00a0?", link: "Voir les opérations",
    text: (a) => [`${a.count} débits de `, sum(a.amount),
                  a.from === a.to ? ` le ${formatDate(a.to)}.` : ` entre le ${formatDate(a.from)} et le ${formatDate(a.to)}.`,
                  " À vérifier avec le commerçant ou la banque."],
  },
  unusual: {
    label: "Montant inhabituel", link: "Voir l'opération",
    text: (a) => [sum(a.amount), ` le ${formatDate(a.date)}, contre `, sum(a.usual_amount), " d'habitude."],
  },
  new: {
    label: "Nouveau", link: "Voir les prélèvements",
    text: (a) => [sum(a.amount), ` ${EVERY[a.cadence]} depuis le ${formatDate(a.date)}, soit `, sum(a.yearly), " par an."],
  },
  missing: {
    label: "Non prélevé", link: "Voir le dernier prélèvement",
    text: (a) => [`Attendu le ${formatDate(a.expected_date)} (`, sum(a.amount),
                  `), rien depuis le ${formatDate(a.last_date)}\u00a0: retard, moyen de paiement refusé ou résiliation.`],
  },
};

function alertRow(ctx, alert, onIgnore) {
  const kind = ALERTS[alert.type];
  const to = alert.type === "missing" ? alert.last_date : alert.to;
  return el("li", { className: "abonnements-alert" },
    el("div", { className: "abonnements-alert-text" },
      el("p", { className: "abonnements-alert-head" },
        el("strong", { text: alert.name }),
        el("span", { className: `tag${alert.level === "warn" ? " warn" : ""}`, text: kind.label })),
      el("p", {}, kind.text(alert))),
    el("div", { className: "abonnements-alert-actions" },
      hasTab(ctx, "transactions") ? el("button", {
        type: "button", text: kind.link, attrs: { "aria-label": `${kind.link}, ${alert.name}` },
        on: { click: () => ctx.navigate("transactions", { q: alert.search, from: alert.from, to }) },
      }) : null,
      el("button", { type: "button", text: "Ignorer", attrs: { "aria-label": `Ignorer l'alerte, ${alert.title}` },
                     on: { click: onIgnore } })));
}

/** Section « À surveiller », redessinée sur place quand une alerte est ignorée ou réaffichée. */
function watchSection(ctx, alerts) {
  const ignored = loadIgnored();
  const list = el("ul", { className: "abonnements-alerts" });
  const footer = el("div", { className: "abonnements-alerts-footer" });
  const status = el("p", { className: "visually-hidden", attrs: { role: "status" } });
  const node = section("À surveiller", list, footer, status);
  const heading = node.querySelector("h2");
  heading.tabIndex = -1;               // reçoit le focus quand le bouton actionné disparaît
  let showAll = false;

  const draw = () => {
    const visible = alerts.filter((a) => !ignored.has(a.id));
    const hidden = alerts.length - visible.length;
    // Une seule alerte de plus que la limite : autant la montrer que proposer un bouton.
    const shown = showAll || visible.length <= ALERTS_SHOWN + 1 ? visible : visible.slice(0, ALERTS_SHOWN);
    list.replaceChildren(...shown.map((a) => alertRow(ctx, a, () => {
      ignored.add(a.id);
      saveIgnored(ignored);
      draw();
      status.textContent = `Alerte ignorée\u00a0: ${a.title}`;
      heading.focus({ preventScroll: true });
    })));
    list.hidden = !visible.length;
    footer.replaceChildren(...[
      visible.length ? null : el("p", { className: "muted", text: "Rien de nouveau à signaler." }),
      shown.length < visible.length ? el("button", {
        type: "button", text: `Afficher les ${visible.length - shown.length} autres alertes`,
        on: { click: () => { showAll = true; draw(); heading.focus({ preventScroll: true }); } },
      }) : null,
      hidden ? el("button", {
        type: "button", className: "link abonnements-restore", text: `Réafficher les alertes ignorées (${hidden})`,
        on: { click: () => {
          for (const a of alerts) ignored.delete(a.id);
          saveIgnored(ignored);
          draw();
          status.textContent = "Alertes réaffichées.";
          heading.focus({ preventScroll: true });
        } },
      }) : null,
    ].filter(Boolean));
  };
  draw();
  return node;
}

// --- À venir ---------------------------------------------------------------------------------------

function relativeDay(days) {
  if (days <= 0) return "aujourd'hui";
  return days === 1 ? "demain" : `dans ${days} jours`;
}

/** « ≈ » devant un montant estimé d'après les précédents. */
function expected(item, kind) {
  return el("span", { className: "abonnements-expected" }, item.variable ? "≈\u00a0" : null, sum(item.amount, kind));
}

function dayGroup(items) {
  const [{ date, days, overdue }] = items;
  return el("li", { className: `abonnements-day${overdue ? " overdue" : ""}` },
    el("p", { className: "abonnements-when" },
      el("strong", { text: overdue ? "attendu" : relativeDay(days) }),
      el("span", { className: "muted", text: overdue ? `depuis le ${formatDay(DAY, date)}` : formatDay(DAY, date) })),
    el("ul", { className: "abonnements-due" }, items.map((item) => el("li", {},
      el("span", { className: "abonnements-due-name", text: item.name }), expected(item)))));
}

function figure(label, value) {
  return el("div", {}, el("dt", { text: label }), el("dd", {}, value));
}

function upcomingSection(data) {
  const { upcoming } = data;
  const { income } = upcoming;
  const groups = [];                                             // une par jour ; les échéances sont triées par date
  for (const item of upcoming.items) {
    if (groups.at(-1)?.[0].date === item.date) groups.at(-1).push(item);
    else groups.push([item]);
  }
  const rest = groups.slice(DAYS_SHOWN);
  const restCount = rest.reduce((n, items) => n + items.length, 0);
  const parts = [];
  if (groups.length) {
    parts.push(el("dl", { className: "abonnements-figures" },
      figure(`D'ici le ${formatDay(DAY_LONG, upcoming.month_end)}`, sum(upcoming.month_total)),
      figure("Sur 30 jours", sum(upcoming.total))));
    parts.push(el("ol", { className: "abonnements-timeline" }, groups.slice(0, DAYS_SHOWN).map(dayGroup)));
    if (rest.length) {
      parts.push(el("details", { className: "abonnements-more" },
        el("summary", { text: restCount > 1 ? `Voir les ${restCount} échéances suivantes` : "Voir l'échéance suivante" }),
        el("ol", { className: "abonnements-timeline" }, rest.map(dayGroup))));
    }
  } else {
    parts.push(emptyNote("Aucun prélèvement attendu dans les 30 prochains jours."));
  }
  if (income.items.length) {
    parts.push(el("div", { className: "abonnements-income" },
      el("h3", { text: income.items.length > 1 ? "Revenus attendus" : "Revenu attendu" }),
      el("ul", { className: "plain-list" }, income.items.map((item) => el("li", {},
        el("span", { className: "label", text: item.name }),
        el("span", { className: "muted", text: item.overdue ? `attendu depuis le ${formatDay(DAY, item.date)}`
          : `${relativeDay(item.days)}, ${formatDay(DAY, item.date)}` }),
        expected(item, "income"))))));
  }
  return section("À venir", ...parts);
}

// --- Abonnements et charges fixes --------------------------------------------------------------------

const SPARK = { width: 96, height: 28, pad: 4 };

/** Mini-courbe des derniers montants : en marches pour un tarif, en ligne pour un montant variable. Décorative : les
 *  chiffres sont dans le détail. L'échelle couvre au moins un quart du montant, pour ne pas grossir des centimes. */
function sparkline(item) {
  const values = item.history.map((h) => Number(h.amount));
  const { width, height, pad } = SPARK;
  const high = Math.max(...values);
  const low = Math.min(...values);
  const span = Math.max(high - low, high * 0.25, 0.01);
  const middle = (high + low) / 2;
  const x = (i) => pad + (i * (width - 2 * pad)) / Math.max(values.length - 1, 1);
  const y = (v) => height / 2 - ((v - middle) / span) * (height - 2 * pad);
  const round = (n) => Math.round(n * 10) / 10;
  const path = values.map((v, i) => {
    if (!i) return `M${round(x(0))} ${round(y(v))}`;
    return item.variable ? `L${round(x(i))} ${round(y(v))}` : `H${round(x(i))}V${round(y(v))}`;
  }).join("");
  const last = values.length - 1;
  return svgEl("svg", { class: "abonnements-spark", viewBox: `0 0 ${width} ${height}`, "aria-hidden": "true",
                        focusable: "false" },
    svgEl("path", { d: path, class: "abonnements-spark-line" }),
    svgEl("circle", { cx: round(x(last)), cy: round(y(values[last])), r: 3, class: "abonnements-spark-dot" }));
}

function nextText(item, today) {
  if (item.status === "ended") return `dernier le ${formatDate(item.last_date)}`;
  const waiting = item.status === "late" || item.next_date < today;     // échéance passée, pas encore prélevée
  return `${waiting ? "attendu depuis" : "prochain"} le ${formatDay(DAY_SHORT, item.next_date)}`;
}

function historyList(item) {
  const rows = item.history.map((h, i) => {
    const changed = !item.variable && i > 0 && h.amount !== item.history[i - 1].amount;
    return el("li", {}, el("span", { text: formatDate(h.date) }),
      changed ? el("span", { className: "tag", text: "nouveau montant" }) : null, sum(h.amount));
  });
  return el("ul", { className: "abonnements-history" }, rows.reverse());
}

function facts(item) {
  const rows = [["Coût par an", sum(item.yearly)]];
  if (item.cadence !== "monthly") rows.push(["Équivalent par mois", sum(item.monthly)]);
  rows.push(["Rythme", `${EVERY[item.cadence]}${item.variable ? ", montant variable" : ""}`]);
  rows.push(["Vu depuis le", `${formatDate(item.first_date)} (${plural(item.count, "prélèvement")})`]);
  rows.push(["Catégorie", item.category || "À classer"]);
  if (item.account) rows.push(["Compte", item.account]);
  rows.push(["Libellé", item.label]);
  return el("dl", { className: "abonnements-facts" }, rows.map(([name, value]) => figure(name, value)));
}

function itemRow(ctx, item, today) {
  const ended = item.status === "ended";
  return el("li", {}, el("details", { className: "abonnements-item" },
    el("summary", {},
      el("span", { className: "abonnements-name" }, item.name, " ",
        item.status === "late" ? el("span", { className: "tag warn", text: "en retard" }) : null),
      el("span", { className: "abonnements-price" }, item.variable && !ended ? "≈\u00a0" : null, sum(item.amount), " ",
        el("span", { className: "abonnements-unit", text: UNITS[item.cadence] })),
      el("span", { className: "abonnements-meta", text: nextText(item, today) }),
      sparkline(item)),
    el("div", { className: "abonnements-detail" },
      facts(item),
      el("h3", { text: item.count > item.history.length ? `${item.history.length} derniers montants` : "Montants" }),
      historyList(item),
      hasTab(ctx, "transactions") ? el("button", {
        type: "button", text: "Voir les opérations", attrs: { "aria-label": `Voir les opérations, ${item.name}` },
        on: { click: () => ctx.navigate("transactions", { q: item.search, from: item.first_date,
                                                          to: ended ? item.last_date : today }) },
      }) : null)));
}

function itemList(ctx, items, today) {
  return el("ul", { className: "abonnements-list" }, items.map((item) => itemRow(ctx, item, today)));
}

function runningSection(ctx, heading, note, items, emptyText, today) {
  return section(heading, note ? el("p", { className: "muted small", text: note }) : null,
    items.length ? itemList(ctx, items, today) : emptyNote(emptyText));
}

// --- Rendu -----------------------------------------------------------------------------------------

function emptyState(ctx) {
  const links = [["releves", "Importer des relevés"], ["banque", "Connecter une banque"]].filter(([tab]) => hasTab(ctx, tab));
  return section("Aucun prélèvement régulier détecté",
    el("p", { text: "Il faut au moins trois prélèvements du même organisme à intervalle régulier, ou deux pour une " +
      "échéance annuelle. Plus l'historique est long, plus la détection est fiable." }),
    links.length ? el("div", { className: "actions" }, links.map(([tab, text]) =>
      el("button", { type: "button", text, on: { click: () => ctx.navigate(tab) } }))) : null);
}

/** Une ligne par compte dont les dernières opérations manquent : ses échéances récentes sont des suppositions. */
function staleNotes(data) {
  return data.coverage.filter(({ until }) => (utcDate(data.today) - utcDate(until)) / 86400000 > STALE_DAYS)
    .map(({ account, until }) => el("p", { className: "tile-note abonnements-stale",
      text: `${account}\u00a0: opérations connues jusqu'au ${formatDate(until)}. Les échéances passées depuis sont ` +
        "supposées prélevées\u00a0; un relevé plus récent permettra de le vérifier." }));
}

export async function render(container, ctx) {
  const accounts = ctx.accountIds.length ? ctx.accountIds.join(",") : undefined;
  const data = await ctx.api.get("/tabs/abonnements/summary", { accounts });

  const running = (items) => items.filter((item) => item.status !== "ended");
  const ended = [...data.subscriptions, ...data.charges].filter((item) => item.status === "ended")
    .sort((a, b) => b.last_date.localeCompare(a.last_date));
  const subscriptions = running(data.subscriptions);
  const charges = running(data.charges);
  const watch = data.alerts.length ? watchSection(ctx, data.alerts) : null;
  const intro = el("p", { className: "muted small", text: "Analyse des 24 derniers mois, jusqu'à aujourd'hui." });

  if (!subscriptions.length && !charges.length && !ended.length) {
    container.replaceChildren(...[intro, watch, emptyState(ctx)].filter(Boolean));
    return;
  }
  container.replaceChildren(...[
    intro,
    ...staleNotes(data),
    tiles(data),
    watch,
    // Écran large : échéances à gauche, listes à droite ; téléphone : l'un sous l'autre.
    el("div", { className: "grid-2" },
      upcomingSection(data),
      el("div", { className: "abonnements-lists" },
        runningSection(ctx, "Abonnements", null, subscriptions, "Aucun abonnement en cours.", data.today),
        runningSection(ctx, "Charges fixes", "Logement, impôts, énergie, assurance, frais bancaires et crédits, " +
          "d'après la catégorie des opérations.", charges, "Aucune charge fixe en cours. Elles apparaissent ici une " +
          "fois leurs opérations classées dans ces catégories.", data.today))),
    ended.length ? el("details", { className: "card abonnements-ended" },
      el("summary", { text: `Terminés (${ended.length})` }),
      el("p", { className: "muted small", text: "Prélèvements réguliers qui ont cessé, ou dont le " +
        "compte n'a plus d'opération depuis plus de quatre mois." }),
      itemList(ctx, ended, data.today)) : null,
  ].filter(Boolean));
}
