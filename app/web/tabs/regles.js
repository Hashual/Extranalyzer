// Onglet « Règles » : liste filtrable des règles de classement ; chaque ligne s'ouvre sur son formulaire (motif,
// correspondance, sens, compte, catégorie, priorité), avec suppression et aperçu des libellés reconnus. Ajout en tête.
import { categorySelect, confirmDialog, el, emptyNote, score, section } from "../ui.js";

export const id = "regles";
export const title = "Règles";

const MATCHES = [
  ["contains", "contient"],
  ["startswith", "commence par"],
  ["regex", "expression régulière"],
];
const DIRECTIONS = [["", "débit ou crédit"], ["debit", "débit"], ["credit", "crédit"]];

const newRule = { open: false, draft: undefined };      // règle en cours de saisie, gardée d'un rafraîchissement à l'autre

function options(pairs, selected, label) {
  const select = el("select", { attrs: { "aria-label": label } },
    pairs.map(([value, text]) => el("option", { value, text })));
  select.value = selected ?? "";
  return select;
}

function accountSelect(accounts, selected) {
  return options([["", "tous les comptes"], ...accounts.map((a) => [String(a.id), `${a.label} ••${a.number_tail}`])],
    selected === null || selected === undefined ? "" : String(selected), "Compte");
}

/** Champs d'une règle (ligne du tableau ou formulaire d'ajout) ; `read()` renvoie le corps de la requête. */
function ruleFields(meta, rule = {}) {
  const fields = {
    pattern: el("input", { type: "text", value: rule.pattern || "", placeholder: "Motif",
                           attrs: { "aria-label": "Motif" } }),
    match: options(MATCHES, rule.match || "contains", "Type de correspondance"),
    direction: options(DIRECTIONS, rule.direction || "", "Sens"),
    account: accountSelect(meta.accounts, rule.account_id),
    category: categorySelect(meta.categories, rule.category_id ?? null, () => {}, "Catégorie"),
    priority: el("input", { type: "number", step: "1", value: rule.priority ?? "", placeholder: "auto",
                            attrs: { "aria-label": "Priorité" } }),
  };
  fields.category.querySelector('option[value=""]').textContent = "Catégorie…";
  const read = () => ({
    pattern: fields.pattern.value,
    match: fields.match.value,
    direction: fields.direction.value || null,
    account_id: fields.account.value ? Number(fields.account.value) : null,
    category_id: fields.category.value ? Number(fields.category.value) : null,
    priority: fields.priority.value === "" ? null : Number(fields.priority.value),
  });
  return { fields, read };
}

function previewBox() {
  const box = el("div", { className: "preview", attrs: { "aria-live": "polite" } });
  box.hidden = true;
  return box;
}

async function showPreview(ctx, box, body) {
  box.hidden = false;
  box.replaceChildren(el("p", { className: "muted", text: "Recherche…" }));
  try {
    const data = await ctx.api.post("/tabs/regles/test",
      { pattern: body.pattern, match: body.match, direction: body.direction });
    const more = data.total > data.labels.length ? ` (les ${data.labels.length} plus fréquents)` : "";
    box.replaceChildren(el("p", { className: "muted",
      text: `${data.total} libellé(s), ${data.tx_count} opération(s) reconnus${more}.` }));
    if (data.labels.length) {
      box.append(el("ul", { className: "plain-list" }, data.labels.map((l) => el("li", { text: l }))));
    }
  } catch (e) {
    box.replaceChildren(el("p", { className: "error", text: `Aperçu impossible : ${e.message}` }));
  }
}

function newRuleCard(meta, ctx) {
  const { fields, read } = ruleFields(meta, newRule.draft);
  const error = el("p", { className: "error", attrs: { role: "alert" } });
  const box = previewBox();
  const previewButton = el("button", { type: "button", text: "Aperçu" });
  const add = el("button", { type: "button", className: "primary", text: "Ajouter la règle" });
  previewButton.addEventListener("click", () => showPreview(ctx, box, read()));
  add.addEventListener("click", async () => {
    const body = read();
    error.textContent = "";
    if (body.category_id === null) {
      error.textContent = "Choisissez une catégorie.";
      return;
    }
    add.disabled = true;
    try {
      await ctx.api.post("/tabs/regles", body);
      newRule.draft = undefined;
      await ctx.refresh();
    } catch (e) {
      error.textContent = `Ajout impossible : ${e.message}`;
      add.disabled = false;
    }
  });
  const keep = () => { newRule.draft = read(); };
  for (const field of Object.values(fields)) {
    field.addEventListener("input", keep);
    field.addEventListener("change", keep);
  }
  return el("details", { className: "card", open: newRule.open,
    on: { toggle: (event) => { newRule.open = event.target.open; } } }, el("summary", { text: "Nouvelle règle" }),
    el("p", { className: "muted",
              text: "Une nouvelle règle classe les opérations encore à classer. La priorité la plus haute l'emporte ; " +
                    "laissée vide, elle dépend de la précision du motif." }),
    ruleForm(fields), el("div", { className: "row-actions" }, add, previewButton), error, box);
}

/** Champs d'une règle, chacun sous son intitulé. */
function ruleForm(fields) {
  const labels = { pattern: "Motif", match: "Correspondance", category: "Catégorie", direction: "Sens",
    account: "Compte", priority: "Priorité" };
  return el("div", { className: "rule-form" }, Object.entries(labels).map(([key, label]) =>
    el("label", { className: `rule-${key}` }, el("span", { className: "field-label", text: label }), fields[key])));
}

/** Formulaire de modification d'une règle, construit à l'ouverture de sa ligne. */
function ruleEditor(rule, meta, ctx) {
  const { fields, read } = ruleFields(meta, rule);
  const error = el("p", { className: "error cell-error", attrs: { role: "alert" } });
  const box = previewBox();
  const save = el("button", { type: "button", className: "primary", text: "Enregistrer", disabled: true });
  const previewButton = el("button", { type: "button", text: "Aperçu" });
  const remove = el("button", { type: "button", className: "danger", text: "Supprimer" });

  for (const field of Object.values(fields)) {
    field.addEventListener("input", () => { save.disabled = false; });
    field.addEventListener("change", () => { save.disabled = false; });
  }
  previewButton.addEventListener("click", () => showPreview(ctx, box, read()));
  save.addEventListener("click", async () => {
    const body = read();
    error.textContent = "";
    if (body.category_id === null) {
      error.textContent = "Choisissez une catégorie.";
      return;
    }
    if (body.priority === null) delete body.priority;      // vide : on garde la priorité actuelle
    save.disabled = true;
    try {
      await ctx.api.patch(`/tabs/regles/${rule.id}`, body);
      await ctx.refresh();
    } catch (e) {
      error.textContent = `Enregistrement impossible : ${e.message}`;
      save.disabled = false;
    }
  });
  remove.addEventListener("click", async () => {
    const question = `Supprimer la règle « ${rule.pattern} » → ${rule.category_path} ? ` +
      `Ses ${rule.tx_count} opération(s) seront reclassées par les autres règles ou iront dans « À classer ».`;
    if (!(await confirmDialog(question, { confirmLabel: "Supprimer", danger: true }))) return;
    remove.disabled = true;
    try {
      await ctx.api.delete(`/tabs/regles/${rule.id}`);
      await ctx.refresh();
    } catch (e) {
      error.textContent = `Suppression impossible : ${e.message}`;
      remove.disabled = false;
    }
  });

  return el("div", { className: "rule-editor" }, ruleForm(fields),
    el("div", { className: "row-actions" }, save, previewButton, remove), error, box);
}

const matchName = (match) => MATCHES.find(([value]) => value === match)?.[1] || match;

function ruleItem(rule, meta, ctx) {
  const details = [DIRECTIONS.find(([value]) => value && value === rule.direction)?.[1],
    meta.accounts.find((a) => a.id === rule.account_id)?.label].filter(Boolean);
  const item = el("details", { className: "rule-item" },
    el("summary", {},
      el("span", { className: "rule-what" }, el("span", { className: "muted small", text: `${matchName(rule.match)} ` }),
        el("strong", { text: rule.pattern }),
        details.length ? el("span", { className: "muted small", text: ` · ${details.join(" · ")}` }) : null),
      el("span", { className: "rule-target", text: `→ ${rule.category_path}` }),
      el("span", { className: "muted small num", text: `${rule.tx_count} op.` })));
  item.addEventListener("toggle", () => {
    if (item.open && item.childElementCount === 1) item.append(ruleEditor(rule, meta, ctx));
  });
  return item;
}

function rulesList(rules, meta, ctx) {
  const items = rules.map((rule) => ({ node: ruleItem(rule, meta, ctx),
    text: `${rule.pattern} ${rule.category_path}`.toLowerCase() }));
  const none = emptyNote("Aucune règle ne correspond.");
  none.hidden = true;
  const search = el("input", { type: "search", placeholder: "Filtrer par motif ou catégorie",
    attrs: { "aria-label": "Filtrer les règles" } });
  search.addEventListener("input", () => {
    const wanted = search.value.trim().toLowerCase();
    for (const { node, text } of items) node.hidden = !text.includes(wanted);
    none.hidden = items.some(({ node }) => !node.hidden);
  });
  return [el("div", { className: "filters" }, search), el("div", { className: "rule-list" }, items.map((i) => i.node)), none];
}

export async function render(container, ctx) {
  const [{ rules, auto }, meta] = await Promise.all([ctx.api.get("/tabs/regles"), ctx.api.get("/meta")]);
  container.replaceChildren(
    newRuleCard(meta, ctx),
    section(`Règles (${rules.length})`,
      el("p", { className: "muted",
                text: "Modifier ou supprimer une règle reclasse ses opérations, sauf celles classées à la main." }),
      el("p", { className: "muted auto-info",
                text: `${auto.count} opération${auto.count > 1 ? "s" : ""} classée${auto.count > 1 ? "s" : ""} ` +
                      `automatiquement (seuil ${score(auto.threshold)})` }),
      ...(rules.length ? rulesList(rules, meta, ctx) : [emptyNote("Aucune règle.")])));
}
