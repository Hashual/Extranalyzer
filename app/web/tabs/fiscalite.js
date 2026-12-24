// Onglet « Fiscalité » : quoi déclarer, où et avec quels documents. Les textes, les sources et leurs dates viennent du
// fichier de règles (app/fiscal/regles_<année>.toml) ; l'appli y ajoute ce qu'elle a vu dans les données, et garde les
// réponses. Une fiche ne présente jamais un montant vu comme un montant à déclarer.
import { amount, el, emptyNote, formatDate, section, shortLabel } from "../ui.js";

export const id = "fiscalite";
export const title = "Fiscalité";

const GROUPS = [
  { id: "declare", title: "À déclarer", empty: "Rien pour l'instant : répondez aux questions ci-dessous." },
  { id: "check", title: "À vérifier", empty: "Vous avez répondu à toutes les questions." },
  { id: "expenses", title: "Dépenses à examiner", empty: "Vous avez répondu à toutes les questions.",
    lead: "Certaines dépenses réduisent l'impôt. L'appli repère des libellés qui y ressemblent ; à vous de confirmer." },
  { id: "nothing", title: "Rien à faire", empty: "Aucun point pour l'instant." },
];
const SHOWN_OPERATIONS = 8;

// Fiches ouvertes : gardées d'un affichage à l'autre (réponse enregistrée, montants masqués, retour sur l'onglet).
const opened = new Set();
let closeToast = null;        // un seul message à la fois : le dernier déplacement remplace le précédent

function link(href, text) {
  return el("a", { href, text, attrs: { target: "_blank", rel: "noreferrer" } });
}

function bullets(items) {
  return el("ul", { className: "fiscalite-bullets" }, items.map((item) => el("li", { text: item })));
}

function block(heading, ...children) {
  return el("div", { className: "fiscalite-block" }, el("h3", { text: heading }), ...children);
}

/** « Quelle page, chez qui, à jour de quand, relue quand » : une ligne par source. */
function sourceList(sources) {
  return el("ul", { className: "fiscalite-bullets fiscalite-sources" }, sources.map((s) => el("li", {},
    link(s.url, s.title), ` · ${s.publisher}`, s.updated ? `, page du ${formatDate(s.updated)}` : "",
    `, relue le ${formatDate(s.checked_on)}`)));
}

// --- En-tête : année, avancement, fraîcheur, dates utiles ---------------------------------------------

function warningText(data) {
  switch (data.freshness) {
    case "outdated":
      return `La déclaration ${data.declared_in} est passée : ces informations portent sur les revenus ${data.income_year} `
        + "et ne valent pas pour l'année en cours. Une mise à jour de l'application est nécessaire.";
    case "recheck":
      return `La déclaration ${data.declared_in} a été annoncée pour avril ${data.declared_in}. Des formulaires ou des `
        + "cases ont pu changer depuis la vérification : comparez avec les sources avant de déclarer.";
    case "old":
      return `Certaines informations ont été vérifiées il y a plus de ${data.old_after_days} jours : ouvrez leurs sources `
        + "avant de vous y fier.";
    default:
      return null;
  }
}

function progressLine({ done, total }) {
  const text = `${done} ${done > 1 ? "points faits" : "point fait"} sur ${total}`;
  return el("div", { className: "fiscalite-progress" },
    el("progress", { max: Math.max(total, 1), value: done, attrs: { "aria-label": "Avancement de la déclaration" } }),
    el("span", { text }));
}

function overview(data) {
  const warning = warningText(data);
  return el("section", { className: "card" },
    el("div", { className: "fiscalite-head" },
      el("h2", { text: `Revenus ${data.income_year}, à déclarer en ${data.declared_in}` }), progressLine(data.progress)),
    warning ? el("p", { className: "notice fiscalite-warning", attrs: { role: "note" }, text: warning }) : null,
    el("p", { className: "fiscalite-lead", text: "Une aide pour préparer votre déclaration, pas un conseil fiscal. "
      + "L'appli ne calcule aucun montant à déclarer : elle dit ce qu'elle a vu et où trouver le reste." }),
    el("p", { className: "muted small", text: `Tout a été vérifié le ${formatDate(data.verified_on)} ou après ; chaque `
      + `fiche porte sa date et ses sources. Les numéros de case sont ceux de la déclaration ${data.boxes_from}`
      + (data.boxes_from < data.declared_in ? ` : à confirmer au printemps ${data.declared_in}.` : ".") }),
    el("p", { className: "muted small", text: "Non traités ici : salaires, logement, activité indépendante." }));
}

function calendar(data) {
  return section("Dates utiles", el("dl", { className: "fiscalite-calendar" }, data.calendar.map((entry) => el("div", {},
    el("dt", {}, el("strong", { text: entry.title }), el("span", { text: entry.when })),
    el("dd", {}, entry.detail, " ", el("span", { className: "muted small" },
      `Vérifié le ${formatDate(entry.verified_on)} · `, link(entry.sources[0].url, entry.sources[0].publisher)))))));
}

// --- Fiche -------------------------------------------------------------------------------------------------

function facts(topic) {
  if (!topic.facts.length) return null;
  return block("Ce que l'appli a vu", el("ul", { className: "fiscalite-bullets" }, topic.facts.map((fact) =>
    el("li", { className: fact.hint ? "fiscalite-hint" : "" }, fact.text,
      fact.amount === null ? null : [" : ", amount(fact.amount, fact.kind)]))));
}

function operationRow(operation) {
  return el("li", {}, el("span", { className: "muted", text: formatDate(operation.date) }),
    el("span", { className: "fiscalite-label", text: shortLabel(operation.label), title: operation.label }),
    amount(operation.amount, "expense"));
}

function operations(topic, data) {
  if (!topic.operations.length) {
    return block("Ce que l'appli a vu", el("p", { className: "muted",
      text: `Aucune opération au libellé évocateur en ${data.income_year}. Il peut en exister sous un autre nom.` }));
  }
  const rows = topic.operations.map(operationRow);
  const rest = rows.length > SHOWN_OPERATIONS + 1 ? rows.splice(SHOWN_OPERATIONS) : [];
  return block("Opérations à examiner", el("ul", { className: "fiscalite-operations" }, rows),
    rest.length ? el("details", {}, el("summary", { text: `${rest.length} autres opérations` }),
      el("ul", { className: "fiscalite-operations" }, rest)) : null,
    el("p", { className: "muted small" }, "Total des opérations repérées, pas le montant à déclarer : ",
      amount(topic.operations_total, "expense")));
}

function where(topic, data) {
  if (!topic.form) return null;
  return block("Où déclarer", el("p", { text: topic.form }),
    topic.boxes.length ? el("ul", { className: "fiscalite-boxes" }, topic.boxes.map((box) =>
      el("li", {}, el("strong", { className: "fiscalite-box", text: box.code }), el("span", { text: box.label })))) : null,
    topic.boxes.length && data.boxes_from < data.declared_in ? el("p", { className: "muted small",
      text: `Cases de la déclaration ${data.boxes_from}, à confirmer sur celle de ${data.declared_in}.` }) : null);
}

function documents(topic) {
  if (!topic.documents.length) return null;
  return block("Documents à récupérer", el("ul", { className: "fiscalite-bullets" }, topic.documents.map((doc) => el("li", {},
    el("strong", { text: doc.name }), el("br"), doc.where, el("br"),
    el("span", { className: "muted" }, `Quand : ${doc.when}.`, doc.url ? [" ", link(doc.url, "Page d'aide")] : null)))));
}

/** Bouton à deux états ; `key` le retrouve après un nouvel affichage, pour lui rendre le focus. */
function toggle(key, text, pressed, onClick) {
  return el("button", { type: "button", className: "fiscalite-toggle", text, dataset: { key },
                        attrs: { "aria-pressed": String(pressed) }, on: { click: onClick } });
}

function question(topic, mark) {
  if (!topic.question || topic.status === "not_concerned") return null;
  return el("div", { className: "fiscalite-question", attrs: { role: "group", "aria-label": topic.question } },
    el("p", { text: topic.question }),
    el("div", { className: "fiscalite-choices" }, topic.options.map((option) => {
      const chosen = topic.answer === option.value;
      // Une autre réponse change ce qu'il y a à faire : « Fait » repart de zéro.
      return toggle(`answer-${option.value}`, option.label, chosen,
        () => mark(topic, { answer: chosen ? null : option.value, status: null }));
    })),
    topic.note ? el("p", { className: "fiscalite-note", text: topic.note }) : null);
}

function actions(topic, mark) {
  const { answer, status } = topic;
  const buttons = [];
  if (topic.group !== "nothing") {
    buttons.push(toggle("done", "Fait", status === "done", () => mark(topic, { answer, status: status === "done" ? null : "done" })));
  }
  if (topic.group !== "nothing" || status === "not_concerned") {
    buttons.push(toggle("not_concerned", "Pas concerné", status === "not_concerned",
      () => mark(topic, { answer, status: status === "not_concerned" ? null : "not_concerned" })));
  }
  return buttons.length ? el("div", { className: "fiscalite-choices fiscalite-actions" }, buttons) : null;
}

const FRESHNESS_TAGS = { old: "à relire", recheck: "à relire", outdated: "périmé" };

function tags(topic) {
  const found = [];
  if (topic.status === "done") found.push(el("span", { className: "tag good", text: "✓ Fait" }));
  if (topic.status === "not_concerned") found.push(el("span", { className: "tag", text: "Pas concerné" }));
  if (topic.uncertain) found.push(el("span", { className: "tag warn", text: "Non tranché" }));
  if (topic.group === "expenses" && topic.operations_count) {
    const n = topic.operations_count;
    found.push(el("span", { className: "tag", text: `${n} ${n > 1 ? "opérations" : "opération"}` }));
  }
  if (FRESHNESS_TAGS[topic.freshness]) {
    found.push(el("span", { className: "tag warn", text: FRESHNESS_TAGS[topic.freshness] }));
  }
  return found;
}

function topicItem(topic, data, mark) {
  const details = el("details", { className: "fiscalite-topic", open: opened.has(topic.id), dataset: { topic: topic.id } },
    el("summary", {},
      el("span", { className: "fiscalite-name" }, el("span", { text: topic.title }), tags(topic)),
      el("span", { className: "fiscalite-meta",
                   text: `${topic.form ? `${topic.form} · v` : "V"}érifié le ${formatDate(topic.verified_on)}` })),
    el("div", { className: "fiscalite-detail" },
      el("p", { text: topic.summary }),
      topic.uncertain ? el("p", { className: "notice", text: topic.uncertain }) : null,
      question(topic, mark),
      where(topic, data),
      topic.group === "expenses" || topic.operations.length ? operations(topic, data) : facts(topic),
      topic.unknown.length ? block("Ce que l'appli ne sait pas", bullets(topic.unknown)) : null,
      topic.check.length ? block("À vérifier de votre côté", bullets(topic.check)) : null,
      documents(topic),
      topic.warning ? block("Bon à savoir", el("p", { text: topic.warning })) : null,
      block(`Vérifié le ${formatDate(topic.verified_on)}, pour les revenus ${data.income_year}`, sourceList(topic.sources)),
      actions(topic, mark),
      el("p", { className: "error", attrs: { role: "alert" } })));
  details.addEventListener("toggle", () => (details.open ? opened.add(topic.id) : opened.delete(topic.id)));
  return el("li", {}, details);
}

function groupSection(group, data, mark) {
  const topics = data.topics.filter((t) => t.group === group.id);
  const card = section(group.title,
    group.lead && topics.length ? el("p", { className: "muted", text: group.lead }) : null,
    topics.length ? el("ul", { className: "fiscalite-list" }, topics.map((t) => topicItem(t, data, mark)))
      : emptyNote(group.empty));
  if (topics.length) card.querySelector("h2").append(el("span", { className: "fiscalite-count", text: ` ${topics.length}` }));
  return card;
}

// --- Affichage et réponses -----------------------------------------------------------------------------------

/** Espaces insécables devant « : ; ? ! » et dans les guillemets : aucune ligne ne commence par une ponctuation. */
function keepPunctuation(node) {
  const texts = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    const text = texts.currentNode;
    text.data = text.data.replace(/ (?=[:;?!»€%])/g, "\u00a0").replace(/« /g, "«\u00a0");
  }
  return node;
}

function findTopic(container, topicId) {
  return container.querySelector(`details[data-topic="${topicId}"]`);
}

export async function render(container, ctx) {
  const draw = async () => {
    const data = await ctx.api.get("/tabs/fiscalite/summary");
    const cards = [overview(data), ...GROUPS.map((group) => groupSection(group, data, mark)), calendar(data)];
    container.replaceChildren(...cards.map(keepPunctuation));
    return data;
  };

  /** Enregistre la réponse, puis redessine : la fiche peut changer de groupe, mais reste ouverte sous le doigt. */
  async function mark(topic, change) {
    const before = findTopic(container, topic.id);
    const key = document.activeElement?.dataset.key;
    const top = before.getBoundingClientRect().top;
    const error = before.querySelector(".error");
    const buttons = before.querySelectorAll("button");
    error.textContent = "";
    for (const button of buttons) button.disabled = true;
    let data;
    try {
      await ctx.api.put(`/tabs/fiscalite/topics/${topic.id}`, change);
      data = await draw();
    } catch (e) {
      for (const button of buttons) button.disabled = false;
      error.textContent = `Mise à jour impossible : ${e.message}`;
      return;
    }
    const after = findTopic(container, topic.id);
    const target = (key && after.querySelector(`button[data-key="${key}"]`)) || after.querySelector("summary");
    target.focus({ preventScroll: true });
    window.scrollBy(0, after.getBoundingClientRect().top - top);
    const moved = data.topics.find((t) => t.id === topic.id).group;
    if (moved !== topic.group) {
      closeToast?.();
      closeToast = ctx.toast(`« ${topic.title} » : déplacé dans « ${GROUPS.find((g) => g.id === moved).title} ».`, "info", 4000);
    }
  }

  await draw();
}
