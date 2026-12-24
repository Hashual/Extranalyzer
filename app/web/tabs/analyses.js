// Onglet « Analyses » : flux d'argent (Sankey), rythme du mois, calendrier de chaleur, jours de la semaine, répartition
// détaillée (treemap) et taux d'épargne. Calculs côté serveur (app/analytics/flows.py) ; ici, dessin et navigation.
// Masquage : les formes restent, mais aucun montant, axe, repère ou pourcentage qui permettrait de le recalculer.
import { cssVar, KIND_COLORS, mountChart } from "../charts.js";
import { isMasked, KINDS, MASK } from "../privacy.js";
import { hideTip, showTip, svgEl, withTip } from "../svg.js";
import { el, emptyNote, formatDate, formatMonth, hasTab, money, monthLabels, moneyRound, scopeParams, section,
  setFill } from "../ui.js";

export const id = "analyses";
export const title = "Analyses";

const PCT = new Intl.NumberFormat("fr-FR", { style: "percent", maximumFractionDigits: 0 });
const DAY = new Intl.DateTimeFormat("fr-FR", { day: "numeric", month: "long", timeZone: "UTC" });
const WEEKDAY = new Intl.DateTimeFormat("fr-FR", { weekday: "long", timeZone: "UTC" });
const MONTH = new Intl.DateTimeFormat("fr-FR", { month: "long", year: "numeric", timeZone: "UTC" });
const MONTH_SHORT = new Intl.DateTimeFormat("fr-FR", { month: "short", timeZone: "UTC" });
const WEEKDAYS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"];
const HEAT_LEVELS = 5;
const CALENDAR_ATTRS = { role: "group",
  "aria-label": "Dépenses par jour. Les flèches changent de jour ou de semaine." };

// --- Textes, dates et montants ------------------------------------------------------------------

const capitalize = (text) => text.charAt(0).toUpperCase() + text.slice(1);
const plural = (n, word, many = `${word}s`) => `${n} ${n > 1 ? many : word}`;
const utc = (isoDate) => new Date(`${isoDate}T00:00:00Z`);

function addDays(isoDate, n) {
  const date = utc(isoDate);
  date.setUTCDate(date.getUTCDate() + n);
  return date.toISOString().slice(0, 10);
}

/** "2026-12-01" → « 1er décembre ». */
const dayName = (isoDate) => DAY.format(utc(isoDate)).replace(/^1 /, "1er ");
/** "2026-12-05" → « samedi 5 décembre ». */
const fullDay = (isoDate) => `${WEEKDAY.format(utc(isoDate))} ${dayName(isoDate)}`;
/** "2026-12" → « décembre 2026 ». */
const monthName = (key) => MONTH.format(utc(`${key}-01`));
/** Rang du jour dans la semaine, lundi = 0. */
const weekdayOf = (isoDate) => (utc(isoDate).getUTCDay() + 6) % 7;

/** Montant à l'euro près (« 1 775 € », jamais « -0 € »), masqué comme les autres. */
const euros = (value, kind) => moneyRound(Math.round(Number(value)) || 0, kind);

/** Pourcentage entier, jamais « -0 % ». */
const percent = (ratio) => PCT.format(Math.round(ratio * 100) / 100 || 0);

/** Part arrondie : « 34 % », « < 1 % » ; « — » pour un montant négatif (remboursement), qui n'est pas une part. */
function share(value, total) {
  const ratio = Number(value) / Number(total);
  if (!(ratio >= 0)) return "—";
  return ratio > 0 && ratio < 0.005 ? "<\u00a01\u00a0%" : percent(ratio);
}

/** Montant d'une infobulle, aussi lu par les lecteurs d'écran : des astérisques n'y diraient rien. */
const spoken = (value, kind) => (isMasked(kind) ? "Montant masqué" : money(value, kind));

const someMasked = () => KINDS.some(([kind]) => isMasked(kind));

// --- Briques communes ---------------------------------------------------------------------------

const lead = (...parts) => el("p", { className: "analyses-lead" }, parts);
const note = (text) => el("p", { className: "analyses-note", text });

/** Alternative textuelle d'un graphique : tableau replié. `rows` : lignes de cellules (texte ou nœud). */
function figures(headers, rows) {
  return el("details", { className: "analyses-details" }, el("summary", { text: "Voir les chiffres" }),
    el("div", { className: "scroll-x" }, el("table", { className: "data-table" },
      el("thead", {}, el("tr", {}, headers.map((h, i) =>
        el("th", { scope: "col", className: i ? "num" : "", text: h })))),
      el("tbody", {}, rows.map((cells) => el("tr", {}, cells.map((cell, i) =>
        el(i ? "td" : "th", { className: i ? "num" : "analyses-row-name", attrs: i ? {} : { scope: "row" } }, cell))))))));
}

/** Nom d'un graphique pour les lecteurs d'écran, sans montant. */
const chartName = (label) => `${label}. Chiffres dans le tableau qui suit.`;

/** Dessine tout de suite, puis à chaque changement de taille de `host` ; s'arrête quand l'onglet est remplacé. */
function drawOnResize(host, draw) {
  let drawn = "";
  const size = () => `${host.clientWidth}x${host.clientHeight}`;
  const run = () => {
    hideTip();
    draw();
    drawn = size();
  };
  const observer = new ResizeObserver(() => {
    if (!host.isConnected) observer.disconnect();
    else if (size() !== drawn) run();
  });
  run();
  observer.observe(host);
}

/** Une seule tabulation pour toute une grille de boutons ; `steps` donne le déplacement de chaque flèche. */
function rovingFocus(group, steps) {
  const moves = { ...steps, Home: -Infinity, End: Infinity };
  const select = (node) => {
    for (const other of group.querySelectorAll('button[tabindex="0"]')) other.tabIndex = -1;
    node.tabIndex = 0;
  };
  group.addEventListener("focusin", (event) => { if (event.target.matches("button")) select(event.target); });
  group.addEventListener("keydown", (event) => {
    const nodes = [...group.querySelectorAll("button")];
    const current = nodes.indexOf(document.activeElement);
    if (current < 0 || !(event.key in moves) || event.ctrlKey || event.metaKey || event.altKey) return;
    event.preventDefault();
    const next = nodes[Math.min(Math.max(current + moves[event.key], 0), nodes.length - 1)];
    // Défiler d'abord, puis donner le focus à l'image suivante : le défilement fermerait l'infobulle du focus.
    next.scrollIntoView({ block: "nearest", inline: "nearest" });
    requestAnimationFrame(() => next.focus({ preventScroll: true }));
  });
}

/** Boutons d'une telle grille : seul le premier (ou le dernier) est atteint par la touche Tabulation. */
function oneTabStop(nodes, at = 0) {
  nodes.forEach((node) => { node.tabIndex = -1; });
  if (nodes.length) nodes.at(at).tabIndex = 0;
}

/**
 * Au doigt, une marque montre son infobulle ; à la souris et au clavier, elle ouvre son lien. Le type de pointeur se lit
 * sur pointerdown : sur Safari, l'événement click ne le donne pas.
 */
function openOrTip(node, open, lines) {
  let finger = false;
  node.addEventListener("pointerdown", (event) => { finger = event.pointerType !== "mouse"; });
  node.addEventListener("click", () => {
    if (finger || !open) showTip(node, lines());
    else open();
    finger = false;                                         // un clic au clavier n'a pas de pointerdown
  });
}

function linkTo(ctx, tabId, params) {
  return hasTab(ctx, tabId) ? () => ctx.navigate(tabId, params) : null;
}

const categoryLink = (ctx, categoryId) => (categoryId === null ? linkTo(ctx, "transactions", { category: "none" })
  : linkTo(ctx, "categories", { id: String(categoryId) }));

// --- 1. Où va l'argent ----------------------------------------------------------------------------

/** Couleur d'un poste du flux : celle de sa catégorie, verte pour l'épargne, neutre pour le reste. */
function flowColor(item) {
  if (item.role === "savings") return KIND_COLORS.savings;
  if (item.role === "balance") return "--text";
  if (item.role === "unclassified") return "--muted";
  return item.slot ? `--chart-${item.slot}` : "--chart-other";
}

function flowLink(ctx, item) {
  if (item.role === "savings") return linkTo(ctx, "epargne", {});
  return item.role === "unclassified" || item.id !== null ? categoryLink(ctx, item.id) : null;
}

/** Montant d'un poste. Le reste est la différence des autres : masqué dès que l'un d'eux l'est. */
function flowAmount(item) {
  return item.role === "balance" && someMasked() ? MASK : money(item.amount, item.kind);
}

/** « 412,00 € · 12 % » ; sans part si un type est masqué (elle redonnerait les autres montants). */
function flowFigures(item, total) {
  return someMasked() ? flowAmount(item) : `${flowAmount(item)} · ${share(item.amount, total)}`;
}

/** Côté du flux : une ligne par poste (nom et montant toujours lisibles), face à son ruban. */
function flowSide(ctx, items, total, className, label) {
  const rows = items.map((item) => {
    const open = flowLink(ctx, item);
    const text = [el("span", { className: "analyses-flow-name", text: item.name }),
                  el("span", { className: "analyses-flow-figures", text: flowFigures(item, total) })];
    const node = el("li", {}, open
      ? el("button", { type: "button", className: "analyses-flow-item", on: { click: open } }, text)
      : el("div", { className: "analyses-flow-item" }, text));
    return { item, node, open };
  });
  return { rows, list: el("ul", { className: `analyses-flow-side ${className}`, attrs: { "aria-label": label } },
    rows.map((row) => row.node)) };
}

/**
 * Trace les rubans d'après la position réelle des lignes de texte. Large : sources à gauche, « Entrées » au centre,
 * destinations à droite. Étroit : le flux descend le long du bord gauche et chaque ruban tourne vers sa ligne.
 * Le sens est lu dans la feuille de style (--analyses-flow), seule à connaître la largeur de bascule.
 */
function drawFlow(host, svg, total, amount, sources, targets) {
  const vertical = getComputedStyle(host).getPropertyValue("--analyses-flow").trim() === "column";
  const width = host.clientWidth;
  const trunk = vertical ? Math.min(Math.max(width * 0.28, 60), 130) : 240;      // épaisseur du total, en px
  const nodeSize = 8;
  const bend = vertical ? trunk + 26 : 0;                                         // abscisse des nœuds, vue étroite
  const thickness = (row) => (Number(row.item.amount) / Number(amount)) * trunk;
  host.style.setProperty("--analyses-trunk", `${trunk}px`);
  host.style.setProperty("--analyses-gutter", `${bend + nodeSize}px`);
  for (const row of [...sources, ...targets]) row.node.style.setProperty("--analyses-size", `${thickness(row)}px`);

  const box = host.getBoundingClientRect();
  const height = host.clientHeight;
  const middle = (node) => { const r = node.getBoundingClientRect(); return r.top - box.top + r.height / 2; };
  const label = total.getBoundingClientRect();
  const shapes = [];

  /** Ruban et nœud d'une ligne : `path(y0, y1, c0, c1)` relie [y0, y1] côté ligne à [c0, c1] côté tronc. */
  const add = (row, x, cursor, path) => {
    const size = thickness(row);
    const visible = Math.max(size, 1.5);                    // un petit poste garde un trait visible
    const y = middle(row.node) - visible / 2;
    const color = { "--analyses-color": `var(${flowColor(row.item)})` };
    const lines = () => [row.item.name, flowFigures(row.item, amount), row.item.members?.join(", ")];
    // Un ruban très fin perdrait toute sa largeur dans le filet de séparation.
    const ribbon = svgEl("path", { class: `analyses-ribbon${size < 3 ? " is-thin" : ""}`,
      d: path(y, y + visible, cursor, cursor + size), style: color });
    const node = svgEl("rect", { class: "analyses-node", x, y, width: nodeSize, height: visible,
      rx: Math.min(2, visible / 2), style: color });
    const active = (on) => {
      for (const part of [ribbon, node, row.node]) part.classList.toggle("is-active", on);
      host.classList.toggle("has-active", on);
    };
    ribbon.addEventListener("pointerenter", () => { active(true); showTip(ribbon, lines()); });
    ribbon.addEventListener("pointerleave", () => { active(false); hideTip(); });
    openOrTip(ribbon, row.open, lines);
    row.highlight = active;
    shapes.push(ribbon, node);
  };

  if (vertical) {
    const y = Math.round(label.top - box.top + label.height / 2);
    const top = y - nodeSize / 2;
    const bottom = y + nodeSize / 2;
    let cursor = 0;
    for (const row of sources) {
      add(row, bend, cursor, (y0, y1, c0, c1) =>
        `M${bend},${y0}C${c0},${y0} ${c0},${y0} ${c0},${top}L${c1},${top}C${c1},${y1} ${c1},${y1} ${bend},${y1}Z`);
      cursor += thickness(row);
    }
    cursor = trunk;                                         // la première ligne part du bord droit : rien ne se croise
    for (const row of targets) {
      cursor -= thickness(row);
      add(row, bend, cursor, (y0, y1, c0, c1) =>
        `M${c1},${bottom}C${c1},${y0} ${c1},${y0} ${bend},${y0}L${bend},${y1}C${c0},${y1} ${c0},${y1} ${c0},${bottom}Z`);
    }
    shapes.push(svgEl("rect", { class: "analyses-node analyses-trunk", x: 0, y: top, width: trunk, height: nodeSize,
      rx: 2 }));
  } else {
    const x = label.left - box.left + label.width / 2 - nodeSize / 2;
    const top = label.bottom - box.top - trunk;
    const left = sources[0].node.getBoundingClientRect().right - box.left + 6;
    const right = targets[0].node.getBoundingClientRect().left - box.left - 6 - nodeSize;
    const curve = (xa, xb) => (a0, a1, b0, b1) => {
      const m = (xa + xb) / 2;
      return `M${xa},${a0}C${m},${a0} ${m},${b0} ${xb},${b0}L${xb},${b1}C${m},${b1} ${m},${a1} ${xa},${a1}Z`;
    };
    for (const [rows, at, path] of [[sources, left, curve(left + nodeSize, x)],
                                    [targets, right, curve(right, x + nodeSize)]]) {
      let cursor = top;
      for (const row of rows) {
        add(row, at, cursor, path);
        cursor += thickness(row);
      }
    }
    shapes.push(svgEl("rect", { class: "analyses-node analyses-trunk", x, y: top, width: nodeSize, height: trunk,
      rx: 2 }));
  }
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  svg.replaceChildren(...shapes);
}

function flowCard(ctx, flow) {
  const name = "Où va l'argent";
  if (!flow.sources.length) {
    return { node: section(name,
      emptyNote("Remboursements et dépenses se compensent exactement\u00a0: rien à répartir.")) };
  }
  const sources = flowSide(ctx, flow.sources, flow.total, "analyses-flow-in", "D'où vient l'argent");
  const targets = flowSide(ctx, flow.targets, flow.total, "analyses-flow-out", "Où va l'argent");
  // Le total est la somme des sources : il n'est lisible que si chacune l'est.
  const hidden = flow.sources.some((item) => flowAmount(item) === MASK);
  const total = el("p", { className: "analyses-flow-total" }, el("span", {}, el("small", { text: "Entrées" }), " ",
    el("strong", { text: hidden ? MASK : money(flow.total, "income") })));
  const svg = svgEl("svg", { "aria-hidden": "true", class: "analyses-flow-svg" });   // tout est écrit dans les lignes
  const host = el("div", { className: "analyses-flow" }, svg, sources.list, total, targets.list);
  for (const row of [...sources.rows, ...targets.rows]) {
    for (const [event, on] of [["pointerenter", true], ["pointerleave", false], ["focusin", true], ["focusout", false]]) {
      row.node.addEventListener(event, () => row.highlight?.(on));
    }
  }
  return {
    node: section(name, host, note(`La largeur d'un ruban suit son montant.${
      hasTab(ctx, "categories") ? " Choisir une catégorie ouvre son détail." : ""}`)),
    mount: () => drawOnResize(host, () => drawFlow(host, svg, total, flow.total, sources.rows, targets.rows)),
  };
}

// --- 2. Rythme du mois ------------------------------------------------------------------------------

function rhythmLead(r) {
  const finished = addDays(r.as_of, 1).endsWith("-01");
  const when = finished ? `En ${monthName(r.month)}` : `Au ${dayName(r.as_of)}`;
  const spent = el("strong", { text: euros(r.spent, "expense") });
  // Montant masqué : « plus » ou « moins que d'habitude » serait déjà un indice.
  if (r.usual === null || isMasked("expense")) return lead(`${when}\u00a0: `, spent, " de dépenses.");
  const gap = Math.round(Number(r.spent) - Number(r.usual));
  const date = finished ? "" : " à cette date";
  return lead(`${when}\u00a0: `, spent, gap === 0 ? `, comme d'habitude${date}.`
    : `, soit ${euros(Math.abs(gap), "expense")} de ${gap < 0 ? "moins" : "plus"} que d'habitude${date}.`);
}

function rhythmNotes(r) {
  const notes = [];
  if (r.projection !== null && !isMasked("expense")) {
    notes.push(note(`À ce rythme, le mois finirait autour de ${euros(r.projection, "expense")}\u00a0: les dépenses déjà ` +
      "faites, plus ce qui reste à venir d'habitude après cette date."));
  }
  if (r.usual === null) notes.push(note("Il faut au moins un mois complet de données avant celui-ci pour comparer."));
  // Relevé pas encore importé ou synchronisation arrêtée : le mois paraîtrait trop calme.
  if (r.stale) {
    notes.push(note(`Données connues jusqu'au ${dayName(r.as_of)}\u00a0: les jours suivants ne sont pas comptés. Déposez ` +
      "le dernier relevé ou relancez la synchro."));
  } else if (addDays(r.last_operation, 4) < r.as_of) {
    notes.push(note(`Dernière opération connue\u00a0: le ${dayName(r.last_operation)}.`));
  }
  return notes;
}

function rhythmCard(r) {
  if (!r) return { node: section("Rythme du mois", emptyNote("Aucune dépense connue sur cette période.")) };
  const monthSeries = (key, values, color, order) => {
    const label = capitalize(monthName(key));
    return { label, short: label.replace(/ \d+$/, ""), values, color, order };
  };
  const series = [monthSeries(r.month, r.current, KIND_COLORS.expense, 1)];
  if (r.previous) series.push(monthSeries(r.previous_month, r.previous, "--chart-7", 2));
  if (r.average) {
    const n = r.history_months.length;
    series.push({ label: n > 1 ? `Moyenne des ${n} mois précédents` : "Moyenne du mois précédent", short: "Moyenne",
                  values: r.average, color: "--chart-other", order: 3 });
  }
  const days = Array.from({ length: Math.max(...series.map((s) => s.values.length)) }, (_, i) => i + 1);
  const host = el("div", { className: "chart" });
  const mount = () => mountChart(host, {
    type: "line",
    data: {
      labels: days,
      datasets: series.map((s) => ({
        label: s.label, order: s.order, data: s.values.map(Number), borderWidth: 2,
        borderColor: cssVar(s.color), backgroundColor: cssVar(s.color), pointHoverRadius: 4,
        // Un repère sur le dernier jour connu du mois affiché.
        pointRadius: s.order === 1 ? s.values.map((_, i) => (i === s.values.length - 1 ? 4 : 0)) : 0,
      })),
    },
    options: {
      interaction: { mode: "index", intersect: false },
      scales: {
        x: { ticks: { autoSkipPadding: 14 } },
        y: { beginAtZero: true, ticks: { display: !isMasked("expense"), callback: (v) => euros(v, "expense") } },
      },
      plugins: {
        legend: { position: "bottom" },
        tooltip: { callbacks: {
          title: (items) => (items.length ? `Jour ${items[0].label}` : ""),
          label: (item) => `${item.dataset.label}\u00a0: ${money(item.raw, "expense")}`,
        } },
      },
    },
  }, chartName("Dépenses cumulées jour par jour, comparées au mois précédent et à l'habitude"));
  const cell = (values, i) => (values[i] === undefined ? "—" : euros(values[i], "expense"));
  return {
    node: section("Rythme du mois", rhythmLead(r), ...rhythmNotes(r), host,
      figures(["Jour", ...series.map((s) => s.short)],
        days.map((day, i) => [String(day), ...series.map((s) => cell(s.values, i))]))),
    mount,
  };
}

// --- 3. Calendrier des dépenses --------------------------------------------------------------------------

/** Jours du calendrier : { date, amount (null : inconnu), count, level }. */
function calendarDays(c) {
  return c.amounts.map((amount, i) => ({ date: addDays(c.start, i), amount, count: c.counts[i], level: c.levels[i] }));
}

/** Case d'un jour : bouton vers ses opérations, ou simple case si le jour est inconnu (à venir, avant les données). */
function dayCell(ctx, day, ...content) {
  const number = String(Number(day.date.slice(8)));
  if (day.amount === null) {
    return el("span", { className: "analyses-day is-unknown", dataset: { day: number } }, ...content);
  }
  const open = linkTo(ctx, "transactions", { from: day.date, to: day.date });
  const node = el("button", { type: "button", className: "analyses-day", dataset: { day: number, level: day.level },
                              on: open ? { click: open } : {} }, ...content);
  return withTip(node, () => [capitalize(`${fullDay(day.date)} ${day.date.slice(0, 4)}`),
    day.count === 0 ? "Aucune dépense" : spoken(day.amount, "expense"),
    day.count ? plural(day.count, "opération") : null]);
}

const place = (node, row, column) => {
  node.style.setProperty("--analyses-row", String(row));
  node.style.setProperty("--analyses-col", String(column));
  return node;
};

/** Douze mois : une colonne par semaine, lundi en haut ; défile dans son cadre, calé sur la fin. */
function yearCalendar(ctx, days) {
  const offset = weekdayOf(days[0].date);
  const column = (i) => Math.floor((offset + i) / 7) + 2;      // la première colonne porte les jours de la semaine
  const cells = days.map((day, i) => place(dayCell(ctx, day), ((offset + i) % 7) + 2, column(i)));
  const months = [];
  days.forEach((day, i) => {
    if (i > 0 && !day.date.endsWith("-01")) return;
    if (months.length && column(i) - months.at(-1).column < 3) months.pop();   // mois entamé : pas la place
    const name = MONTH_SHORT.format(utc(day.date));
    months.push({ column: column(i), text: day.date.slice(5, 7) === "01" ? `${name} ${day.date.slice(0, 4)}` : name });
  });
  // Première case vide : elle cache les noms de mois qui passent dessous en défilant.
  const names = ["", ...WEEKDAYS].map((name, i) => place(el("span", { className: "analyses-cal-weekday",
    text: i % 2 ? `${name.slice(0, 3).toLowerCase()}.` : "", attrs: { "aria-hidden": "true" } }), i + 1, 1));
  const grid = el("div", { className: "analyses-cal", attrs: CALENDAR_ATTRS },
    months.map((m) => place(el("span", { className: "analyses-cal-month", text: m.text,
      attrs: { "aria-hidden": "true" } }), 1, m.column)), names, cells);
  grid.style.setProperty("--analyses-weeks", String(column(days.length - 1) - 1));
  rovingFocus(grid, { ArrowUp: -1, ArrowDown: 1, ArrowLeft: -7, ArrowRight: 7 });
  oneTabStop(cells, -1);
  const frame = el("div", { className: "analyses-cal-frame" }, grid);
  return { node: frame, mount: () => { frame.scrollLeft = frame.scrollWidth; } };
}

/** Un mois ou moins : calendrier mural, avec le montant du jour arrondi à l'euro. */
function monthCalendar(ctx, days) {
  const cells = days.map((day) => {
    const amount = Number(day.amount);
    const text = !amount || isMasked("expense") ? "" : Math.abs(amount) < 0.5 ? "<\u00a01"
      : euros(amount, "expense").replace(/\s*€/, "");
    return dayCell(ctx, day, el("span", { className: "analyses-day-amount", text, attrs: { "aria-hidden": "true" } }));
  });
  const blanks = Array.from({ length: weekdayOf(days[0].date) }, () => el("span"));
  const grid = el("div", { className: "analyses-month", attrs: CALENDAR_ATTRS },
  WEEKDAYS.map((name) => el("span", { className: "analyses-month-weekday", text: `${name.slice(0, 3).toLowerCase()}.`,
                                      attrs: { "aria-hidden": "true" } })), blanks, cells);
  rovingFocus(grid, { ArrowUp: -7, ArrowDown: 7, ArrowLeft: -1, ArrowRight: 1 });
  oneTabStop(cells.filter((cell) => cell.matches("button")), -1);
  return { node: grid, mount: () => {} };
}

function heatLegend(text) {
  return el("div", { className: "analyses-legend" },
    el("span", { text }),
    el("span", { className: "analyses-legend-scale" }, "moins",
      Array.from({ length: HEAT_LEVELS + 1 }, (_, level) =>
        el("span", { className: "analyses-swatch", dataset: { level }, attrs: { "aria-hidden": "true" } })), "plus"));
}

/** Jours connus résumés par mois : total, jour le plus cher, jours sans dépense. */
function monthlyFigures(days) {
  const months = new Map();
  for (const day of days) {
    const key = day.date.slice(0, 7);
    if (!months.has(key)) months.set(key, []);
    months.get(key).push(day);
  }
  return figures(["Mois", "Dépenses", "Jour le plus cher", "Jours sans dépense"], [...months].map(([key, list]) => {
    const top = list.reduce((a, b) => (Number(b.amount) > Number(a.amount) ? b : a));
    return [formatMonth(key), euros(list.reduce((sum, day) => sum + Number(day.amount), 0), "expense"),
      Number(top.amount) > 0 ? `le ${Number(top.date.slice(8))} (${euros(top.amount, "expense")})` : "—",
      String(list.filter((day) => day.count === 0).length)];
  }));
}

function calendarCard(ctx, c) {
  const name = "Calendrier des dépenses";
  if (!c) return { node: section(name, emptyNote("Aucune dépense connue sur cette période.")) };
  const days = calendarDays(c);
  const known = days.filter((day) => day.amount !== null);
  const spent = known.filter((day) => day.count > 0);
  const top = known.reduce((a, b) => (Number(b.amount) > Number(a.amount) ? b : a));
  const { node, mount } = c.mode === "month" ? monthCalendar(ctx, days) : yearCalendar(ctx, days);
  // Une période de plusieurs années n'en montre que la fin : dire laquelle.
  const legend = c.mode === "year" ? `Du ${formatDate(c.start)} au ${formatDate(c.end)}`
    : isMasked("expense") ? "" : "Montants en euros, arrondis";
  return {
    node: section(name,
      lead(`${plural(known.length - spent.length, "jour")} sans dépense sur ${known.length}.`,
        Number(top.amount) > 0 ? ` Jour le plus cher\u00a0: ${fullDay(top.date)}, ${euros(top.amount, "expense")}.` : ""),
      node, heatLegend(legend),
      hasTab(ctx, "transactions") ? note("Choisir un jour ouvre ses opérations.") : null,
      c.mode === "year" ? monthlyFigures(known)
        : spent.length ? figures(["Jour", "Dépenses", "Opérations"], spent.map((day) =>
          [capitalize(fullDay(day.date)), money(day.amount, "expense"), String(day.count)])) : null),
    mount,
  };
}

// --- 4. Jours de la semaine --------------------------------------------------------------------------------

function weekdaysCard(w) {
  const name = "Jours de la semaine";
  if (!w || w.top === null) {
    return { node: section(name, emptyNote("Aucune dépense variable sur cette période (hors loyer, abonnements…).")) };
  }
  if (w.rows.some((row) => row.days === 0)) {
    return { node: section(name, emptyNote("Il faut au moins une semaine de données pour comparer les jours.")) };
  }
  const max = Number(w.rows[w.top].amount);
  const left = w.excluded ? `, hors ${plural(w.excluded, "dépense récurrente", "dépenses récurrentes")} ` +
    "(loyer, abonnements…)" : "";
  return { node: section(name,
    lead(`Le ${WEEKDAYS[w.top].toLowerCase()} coûte le plus cher\u00a0: `,
      el("strong", { text: euros(max, "expense") }), " en moyenne."),
    el("ul", { className: "analyses-week" }, w.rows.map((row, i) =>
      el("li", { className: i === w.top ? "is-top" : "" },
        el("span", { text: WEEKDAYS[i] }),
        el("span", { className: "analyses-week-track" },
          setFill(el("span", { className: "analyses-week-bar" }), Number(row.amount) / max)),
        el("span", { className: "analyses-week-amount", text: money(row.amount, "expense") })))),
    note(`Dépense moyenne par jour du ${formatDate(w.start)} au ${formatDate(w.end)}${left}.`)) };
}

// --- 5. Répartition détaillée ------------------------------------------------------------------------------------

/**
 * Treemap « squarified » (Bruls, Huizing, van Wijk) : partage le rectangle entre `items` (triés, `value` > 0) en
 * rangées de tuiles les plus carrées possible. Renvoie [{ item, x, y, w, h }].
 */
function squarify(items, x, y, w, h) {
  const total = items.reduce((sum, item) => sum + item.value, 0);
  if (!total || w <= 0 || h <= 0) return [];
  const unit = (w * h) / total;
  const tiles = [];
  let rest = items.map((item) => ({ item, area: item.value * unit }));
  const worst = (row, side) => {
    const sum = row.reduce((s, r) => s + r.area, 0);
    return Math.max(...row.map((r) => Math.max((side * side * r.area) / sum ** 2, sum ** 2 / (side * side * r.area))));
  };
  while (rest.length) {
    const side = Math.min(w, h);
    let n = 1;
    while (n < rest.length && worst(rest.slice(0, n + 1), side) <= worst(rest.slice(0, n), side)) n += 1;
    const row = rest.slice(0, n);
    rest = rest.slice(n);
    const depth = row.reduce((s, r) => s + r.area, 0) / side;
    let offset = 0;
    for (const { item, area } of row) {
      const length = area / depth;
      tiles.push(w >= h ? { item, x, y: y + offset, w: depth, h: length }
        : { item, x: x + offset, y, w: length, h: depth });
      offset += length;
    }
    if (w >= h) { x += depth; w -= depth; } else { y += depth; h -= depth; }
  }
  return tiles;
}

const HEADER = 20;            // bandeau du nom d'une catégorie détaillée, en px

function drawMap(ctx, host, roots, total) {
  const pen = document.createElement("canvas").getContext("2d");
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize);
  pen.font = `700 ${rem * 0.75}px ${getComputedStyle(host).fontFamily}`;               // celle de .analyses-map-root
  const headerWidth = (text) => pen.measureText(text).width + 14;
  const setBox = (node, box) => {
    for (const side of ["x", "y", "w", "h"]) node.style.setProperty(`--analyses-${side}`, `${box[side]}px`);
    return node;
  };
  const leaves = [];
  const leaf = (item, name, color, box) => {
    const lines = () => [name, spoken(item.amount, "expense"),
      isMasked("expense") ? null : `${share(item.amount, total)} des dépenses`];
    const node = el("button", { type: "button", className: "analyses-tile" }, el("span", { text: item.name }),
      isMasked("expense") ? null : el("span", { className: "analyses-tile-amount", text: euros(item.amount, "expense") }));
    node.style.setProperty("--analyses-color", `var(${color})`);
    openOrTip(node, categoryLink(ctx, item.id), lines);
    leaves.push(withTip(setBox(node, box), lines));
    return node;
  };
  const parts = [];
  for (const { item: root, ...box } of squarify(roots, 0, 0, host.clientWidth, host.clientHeight)) {
    const color = root.id === null ? "--muted" : root.slot ? `--chart-${root.slot}` : "--chart-other";
    const children = root.children.filter((c) => Number(c.amount) > 0).map((c) => ({ ...c, value: Number(c.amount) }));
    // Détaillée si son nom tient en bandeau au-dessus des sous-catégories ; sinon une seule tuile, nommée.
    if (children.length < 2 || box.h < HEADER * 2.5 || headerWidth(root.name) > box.w) {
      parts.push(leaf(root, root.name, color, box));
      continue;
    }
    parts.push(setBox(el("span", { className: "analyses-map-root", text: root.name }), { ...box, h: HEADER }));
    for (const { item, ...inner } of squarify(children, box.x, box.y + HEADER, box.w, box.h - HEADER)) {
      parts.push(leaf(item, `${root.name} › ${item.name}`, color, inner));
    }
  }
  host.replaceChildren(...parts);
  // Étiquettes : le montant s'efface s'il ne tient pas, puis le nom (lectures groupées, puis écritures).
  const overflows = (node) => node.scrollHeight > node.clientHeight + 1 || node.scrollWidth > node.clientWidth + 1
    || [...node.children].some((text) => text.scrollWidth > text.clientWidth);
  for (const className of ["no-amount", "no-label"]) {
    for (const node of [...host.children].filter(overflows)) node.classList.add(className);
  }
  return leaves;
}

function breakdownCard(ctx, rows) {
  const name = "Répartition détaillée";
  const roots = rows.filter((r) => Number(r.amount) > 0).map((r) => ({ ...r, value: Number(r.amount) }));
  if (!roots.length) return { node: section(name, emptyNote("Aucune dépense sur cette période.")) };
  // Parts des seules catégories dépensées, comme la Vue d'ensemble : une catégorie remboursée fausserait le total.
  const total = roots.reduce((sum, r) => sum + r.value, 0);
  const link = (item, className = "") => {
    const open = categoryLink(ctx, item.id);
    return open
      ? el("button", { type: "button", className: `link ${className}`.trim(), text: item.name, on: { click: open } })
      : el("span", { className, text: item.name });
  };
  const line = (item, className) => [link(item, className), money(item.amount, "expense"),
    isMasked("expense") ? "—" : share(item.amount, total)];
  const host = el("div", { className: "analyses-map", attrs: { role: "group",
    "aria-label": "Dépenses par catégorie et sous-catégorie. Les flèches passent de l'une à l'autre." } });
  rovingFocus(host, { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 });
  return {
    node: section(name,
      lead(el("strong", { text: roots[0].name }), isMasked("expense") ? " est le premier poste de dépense."
        : ` est le premier poste\u00a0: ${share(roots[0].amount, total)} des dépenses.`),
      host,
      figures(["Catégorie", "Montant", "Part"], rows.flatMap((root) =>
        [line(root), ...root.children.map((child) => line(child, "analyses-child"))]))),
    mount: () => drawOnResize(host, () => oneTabStop(drawMap(ctx, host, roots, total))),
  };
}

// --- 6. Taux d'épargne -----------------------------------------------------------------------------------------------

/** Ligne repère horizontale, avec son nom et sa valeur, tracée même s'il n'y a qu'un seul mois. */
function targetLine(value) {
  return {
    id: "analysesTarget",
    afterDatasetsDraw({ ctx: canvas, chartArea, scales, options }) {
      const y = scales.y.getPixelForValue(value);
      const text = `Repère ${percent(value)}`;
      canvas.save();
      canvas.strokeStyle = cssVar("--muted");
      canvas.lineWidth = 1.5;
      canvas.setLineDash([6, 4]);
      canvas.beginPath();
      canvas.moveTo(chartArea.left, y);
      canvas.lineTo(chartArea.right, y);
      canvas.stroke();
      canvas.font = `12px ${options.font?.family || "sans-serif"}`;
      canvas.textAlign = "right";
      canvas.textBaseline = "bottom";
      const width = canvas.measureText(text).width;
      canvas.fillStyle = cssVar("--surface");
      canvas.fillRect(chartArea.right - width - 6, y - 18, width + 6, 15);
      canvas.fillStyle = cssVar("--muted");
      canvas.fillText(text, chartArea.right - 2, y - 3);
      canvas.restore();
    },
  };
}

function savingsCard(data) {
  const name = "Taux d'épargne";
  if (data.average_rate === null) {
    return { node: section(name, emptyNote("Aucun revenu classé sur cette période\u00a0: classer un salaire dans " +
      "« Revenus » suffit à calculer le taux.")) };
  }
  const hidden = isMasked("income") || isMasked("savings");       // le taux relie les deux montants
  const rates = data.months.map((m) => m.rate);
  const known = rates.filter((r) => r !== null);
  const host = el("div", { className: "chart" });
  const shown = data.months.length;
  const mount = () => mountChart(host, {
    type: "bar",
    data: {
      labels: monthLabels(data.months.map((m) => m.month)),
      datasets: [{ label: name, data: rates, backgroundColor: cssVar(KIND_COLORS.savings), maxBarThickness: 24,
                   borderRadius: 4 }],
    },
    options: {
      scales: {
        // Un mois de très faible revenu donnerait des milliers de % : l'échelle s'arrête à ±100 %.
        y: { suggestedMax: 0.25, min: Math.min(...known) < -1 ? -1 : undefined, max: Math.max(...known) > 1 ? 1 : undefined,
             ticks: { display: !hidden, callback: (v) => percent(v) } },
      },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: (item) => (hidden ? MASK : percent(item.raw)) } },
      },
    },
    plugins: hidden ? [] : [targetLine(data.target)],
  }, chartName("Taux d'épargne par mois"));
  const months = data.month_count > 1 ? ` sur ${data.month_count} mois` : "";
  const income = euros(data.income, "income");
  const average = el("strong", { text: percent(data.average_rate) });
  const sentence = () => (Number(data.savings) < 0
    ? lead(average, ` des revenus${months}\u00a0: ${euros(-Number(data.savings), "savings")} retirés de l'épargne `,
      `de plus que versés, pour ${income} de revenus.`)
    : lead(average, ` des revenus épargnés en moyenne${months}\u00a0: ${euros(data.savings, "savings")} sur ${income}.`));
  return {
    node: section(name,
      hidden ? lead("Taux masqué avec les montants.") : sentence(),
      host,
      rates.includes(null) ? note("Un mois sans revenu classé n'a pas de taux.") : null,
      shown < data.month_count ? note(`Les ${shown} derniers mois sont affichés.`) : null,
      figures(["Mois", "Revenus", "Épargne", "Taux"], data.months.map((m) => [formatMonth(m.month),
        euros(m.income, "income"), euros(m.savings, "savings"),
        m.rate === null ? "—" : hidden ? MASK : percent(m.rate)]))),
    mount,
  };
}

// --- Ensemble -----------------------------------------------------------------------------------------------------------

export async function render(container, ctx) {
  const data = await ctx.api.get("/tabs/analyses/summary", scopeParams(ctx));

  // Un remboursement qui annule exactement une dépense laisse un flux vide, pas une période vide.
  if (!data.flow.sources.length && !data.calendar?.counts.some((n) => n > 0)) {
    container.replaceChildren(section("Analyses",
      emptyNote("Aucune opération sur cette période. Choisir une période plus longue, ou déposer un relevé de compte.")));
    return;
  }
  const flow = flowCard(ctx, data.flow);
  const rhythm = rhythmCard(data.rhythm);
  const calendar = calendarCard(ctx, data.calendar);
  const weekdays = weekdaysCard(data.weekdays);
  const breakdown = breakdownCard(ctx, data.breakdown);
  const savings = savingsCard(data.savings_rate);
  hideTip();
  container.replaceChildren(flow.node, rhythm.node, calendar.node,
    el("div", { className: "grid-2" }, weekdays.node, breakdown.node), savings.node);
  // Les graphiques se mesurent : ils se dessinent une fois en page.
  for (const card of [flow, rhythm, calendar, weekdays, breakdown, savings]) card.mount?.();
}
