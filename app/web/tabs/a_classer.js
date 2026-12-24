// Onglet « À classer » : une ligne par libellé normalisé sans catégorie (période et comptes de la barre),
// avec catégorie → sous-catégorie pré-remplies par la suggestion du modèle (et son score), création d'une
// règle (cochée par défaut, sauf sur une suggestion), et validation groupée de ce qui est affiché (sauf les
// suggestions fondées sur une seule opération similaire, tant que l'utilisateur ne les a pas choisies lui-même).
// Le bouton « Suggestions seulement » masque les libellés sans suggestion ; la validation groupée ne prend
// que les lignes visibles.
import { amount, confirmDialog, el, emptyNote, formatDate, scopeParams, section, shortLabel,
  suggestionScore } from "../ui.js";

export const id = "a_classer";
export const title = "À classer";

const MATCHES = [
  ["contains", "contient"],
  ["startswith", "commence par"],
  ["regex", "expression régulière"],
];
const SIGNS = { debit: "débits", credit: "crédits", mixed: "débits et crédits" };

// Choix pas encore validés, par libellé : classer une ligne, masquer les montants ou finir un import reconstruit la
// liste, sans perdre ce qui est commencé sur les autres.
const drafts = new Map();
let focusRow = null;            // ligne à reprendre après un classement (la suivante a pris la place de la classée)

function categoryPicker(categories) {
  const root = el("select", { attrs: { "aria-label": "Catégorie" } },
    el("option", { value: "", text: "Catégorie…" }),
    categories.map((c) => el("option", { value: String(c.id), text: c.name })));
  const child = el("select", { disabled: true, attrs: { "aria-label": "Sous-catégorie" } });
  const fillChildren = () => {
    const parent = categories.find((c) => String(c.id) === root.value);
    child.replaceChildren(el("option", { value: "", text: parent ? "(sans sous-catégorie)" : "Sous-catégorie…" }),
      ...(parent?.children || []).map((c) => el("option", { value: String(c.id), text: c.name })));
    child.disabled = !parent || !parent.children.length;
  };
  root.addEventListener("change", fillChildren);
  fillChildren();
  /** Sélectionne une catégorie racine ou une sous-catégorie (id inconnu : rien). */
  const select = (categoryId) => {
    const parent = categories.find((c) => c.id === categoryId || c.children.some((k) => k.id === categoryId));
    if (!parent) return;
    root.value = String(parent.id);
    fillChildren();
    if (parent.id !== categoryId) child.value = String(categoryId);
  };
  return {
    nodes: [root, child],
    select,
    reset: () => { root.value = ""; fillChildren(); },
    value: () => (child.value || root.value ? Number(child.value || root.value) : null),
    onChange: (fn) => [root, child].forEach((s) => s.addEventListener("change", fn)),
  };
}

const MIN_BULK_SUPPORT = 2;     // en dessous, une suggestion n'est validée en lot que si l'utilisateur l'a touchée

/**
 * Ligne d'un groupe ; renvoie { node, group, picker, bulk } : `bulk()` dit si la validation groupée la prend
 * (une catégorie choisie, et pas une suggestion à moins de 2 opérations similaires laissée telle quelle).
 */
function groupRow(group, categories, ctx, index) {
  const picker = categoryPicker(categories);
  const createRule = el("input", { type: "checkbox", checked: true });
  const pattern = el("input", { type: "text", value: group.label_norm,
                                attrs: { "aria-label": `Motif de la règle pour « ${group.sample_label} »` } });
  const match = el("select", { attrs: { "aria-label": "Type de correspondance" } },
    MATCHES.map(([value, text]) => el("option", { value, text })));
  // Le motif proposé convient presque toujours : il est résumé, et modifiable à la demande.
  const editRule = el("button", { type: "button", className: "link", text: "modifier",
    attrs: { "aria-label": `Modifier la règle pour « ${group.sample_label} »`, "aria-expanded": "false" } });
  const editor = el("div", { className: "rule-fields", hidden: true }, match, pattern);
  const summary = el("span");
  const describe = () => {
    summary.textContent = `Règle : ${match.selectedOptions[0].textContent} « ${pattern.value} » `;
  };
  match.addEventListener("change", describe);
  pattern.addEventListener("input", describe);
  describe();
  editRule.addEventListener("click", () => {
    editor.hidden = !editor.hidden;
    editRule.setAttribute("aria-expanded", String(!editor.hidden));
    editRule.textContent = editor.hidden ? "modifier" : "refermer";
    if (!editor.hidden) pattern.focus();
  });
  const ruleFields = el("div", { className: "rule-summary muted small" }, summary, editRule, editor);
  const submit = el("button", { type: "button", className: "primary", text: "Classer", disabled: true });
  const error = el("p", { className: "error cell-error", attrs: { role: "alert" } });

  let touched = false;                  // le choix vient de l'utilisateur (enregistré avant le compteur du lot)
  picker.onChange(() => { touched = true; submit.disabled = picker.value() === null; });
  let suggestion = null;
  let weak = false;
  if (group.suggested_category_id !== null) {
    picker.select(group.suggested_category_id);
    submit.disabled = picker.value() === null;
    createRule.checked = false;         // pas de règle d'un clic à partir d'une proposition du modèle
    weak = (group.support ?? 0) < MIN_BULK_SUPPORT;
    const support = group.support === null || group.support === undefined ? "" : ` · ${group.support} op.`;
    suggestion = el("span", { className: "tag suggestion",
                              text: `suggestion ${suggestionScore(group.confidence)}${support}`,
                              title: group.reason || "" });
  }
  const bulk = () => picker.value() !== null && (!weak || touched);
  ruleFields.hidden = !createRule.checked;
  createRule.addEventListener("change", () => { ruleFields.hidden = !createRule.checked; });

  const draft = drafts.get(group.label_norm);
  if (draft) {
    picker.reset();
    if (draft.category !== null) picker.select(draft.category);
    touched = draft.touched;
    createRule.checked = draft.createRule;
    pattern.value = draft.pattern;
    match.value = draft.match;
    submit.disabled = picker.value() === null;
    ruleFields.hidden = !createRule.checked;
    describe();
  }
  const node = el("li", { className: "group-row" });
  for (const event of ["input", "change"]) {
    node.addEventListener(event, () => drafts.set(group.label_norm, { category: picker.value(), touched,
      createRule: createRule.checked, pattern: pattern.value, match: match.value }));
  }

  submit.addEventListener("click", async () => {
    const body = { label_norm: group.label_norm, category_id: picker.value(), create_rule: createRule.checked };
    if (createRule.checked) Object.assign(body, { pattern: pattern.value, match: match.value });
    submit.disabled = true;
    error.textContent = "";
    try {
      const query = new URLSearchParams(scopeParams(ctx)).toString();
      await ctx.api.post(`/tabs/a_classer/classify?${query}`, body);
      drafts.delete(group.label_norm);
      focusRow = index;
      await ctx.refresh();          // la ligne disparaît, la pastille de la barre se met à jour
    } catch (e) {
      error.textContent = `Classement impossible : ${e.message}`;
      submit.disabled = false;
    }
  });

  const dates = group.first_date === group.last_date
    ? formatDate(group.first_date)
    : `${formatDate(group.first_date)} → ${formatDate(group.last_date)}`;
  node.append(
    el("div", { className: "group-head" },
      el("div", { className: "group-label" },
        el("strong", { text: shortLabel(group.sample_label), title: group.sample_label }),
        el("span", { className: "muted", text: `${group.count} opération(s), ${SIGNS[group.sign]} · ${dates}` })),
      amount(group.total)),
    ...(suggestion ? [suggestion] : []),
    el("div", { className: "group-actions" }, el("div", { className: "group-picker" }, ...picker.nodes),
      el("label", { className: "check" }, createRule, " Créer une règle"), submit),
    ruleFields, error);
  return { node, group, picker, bulk };
}

/**
 * « Valider les suggestions affichées (N) » : applique ce que l'écran montre — la catégorie choisie dans chaque
 * groupe (pré-remplie ou modifiée) devient une décision manuelle pour toutes ses opérations, sans règle. Une
 * suggestion fondée sur une seule opération similaire n'est prise que si l'utilisateur a touché son choix.
 */
function acceptAll(rows, ctx) {
  const chosen = () => rows.filter((r) => !r.node.hidden && r.bulk());     // seulement les lignes visibles
  const button = el("button", { type: "button", className: "primary" });
  const node = el("div", { className: "accept-all" });
  let n = 0;
  const update = () => {
    n = chosen().reduce((total, r) => total + r.group.count, 0);
    node.hidden = n === 0 && !rows.some((r) => r.group.suggested_category_id !== null);   // rien à valider en lot
    button.textContent = `Valider les suggestions affichées (${n})`;
    button.disabled = n === 0;
  };
  rows.forEach((r) => r.picker.onChange(update));
  update();
  const error = el("p", { className: "error cell-error", attrs: { role: "alert" } });
  button.addEventListener("click", async () => {
    const items = chosen().map((r) => ({ label_norm: r.group.label_norm, category_id: r.picker.value() }));
    if (!items.length) return;
    const skipped = rows.filter((r) => !r.node.hidden && r.picker.value() !== null && !r.bulk()).length;
    const question = `Classer ${n} opération(s) dans les catégories affichées ? ` +
                     "Chacune devient une décision manuelle ; aucune règle n'est créée." +
                     (skipped ? ` ${skipped} libellé(s) dont la suggestion ne repose que sur une opération ` +
                                "similaire ne sont pas inclus : choisissez leur catégorie pour les inclure." : "");
    if (!(await confirmDialog(question, { confirmLabel: "Classer" }))) return;
    button.disabled = true;
    error.textContent = "";
    try {
      const query = new URLSearchParams(scopeParams(ctx)).toString();
      await ctx.api.post(`/tabs/a_classer/accept_suggestions?${query}`, { items });
      for (const { label_norm: label } of items) drafts.delete(label);
      await ctx.refresh();
    } catch (e) {
      error.textContent = `Validation impossible : ${e.message}`;
      update();
    }
  });
  node.append(suggestionsFilter(rows, update), button, error);
  return { node };
}

const ONLY_SUGGESTIONS_KEY = "extranalyzer.a_classer.onlySuggestions";

/** Bouton bascule « Suggestions seulement » : masque les libellés sans suggestion (choix gardé dans le navigateur). */
function suggestionsFilter(rows, onChange) {
  const withSuggestion = rows.filter((r) => r.group.suggested_category_id !== null).length;
  const button = el("button", { type: "button", className: "toggle" });
  let only = false;
  try { only = localStorage.getItem(ONLY_SUGGESTIONS_KEY) === "1"; } catch { /* stockage indisponible */ }
  // Sans aucune suggestion, le filtre viderait la liste (et sa commande n'est pas affichée) : il est ignoré.
  if (withSuggestion === 0) only = false;
  const apply = () => {
    rows.forEach((r) => { r.node.hidden = only && r.group.suggested_category_id === null; });
    button.textContent = only ? `Tout afficher (${rows.length})` : `Suggestions seulement (${withSuggestion})`;
    button.classList.toggle("on", only);           // pas d'aria-pressed : le libellé change déjà
    onChange();
  };
  button.addEventListener("click", () => {
    only = !only;
    try { localStorage.setItem(ONLY_SUGGESTIONS_KEY, only ? "1" : "0"); } catch { /* stockage indisponible */ }
    apply();
  });
  button.hidden = withSuggestion === 0;
  apply();
  return button;
}

export async function render(container, ctx) {
  const [data, meta] = await Promise.all([
    ctx.api.get("/tabs/a_classer/list", scopeParams(ctx)), ctx.api.get("/meta")]);
  if (!data.groups.length) {
    container.replaceChildren(section("Tout est classé",
      emptyNote("Aucune opération à classer sur cette période et ces comptes.")));
    return;
  }
  const count = data.groups.reduce((n, g) => n + g.count, 0);
  const rows = data.groups.map((g, i) => groupRow(g, meta.categories, ctx, i));
  container.replaceChildren(
    el("p", { className: "muted",
              text: `${count} opération(s) à classer sur la période, en ${data.groups.length} libellé(s). ` +
                    "Une règle classe aussi les opérations à classer des autres périodes." }),
    acceptAll(rows, ctx).node,
    el("ul", { className: "group-list" }, rows.map((r) => r.node)));
  if (focusRow !== null) {
    const shown = (r) => !r.node.hidden;            // « Suggestions seulement » cache des lignes
    (rows.slice(focusRow).find(shown) || rows.findLast(shown))?.picker.nodes[0].focus({ preventScroll: true });
  }
  focusRow = null;
}
