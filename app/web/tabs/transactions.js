// Onglet « Transactions » : tableau filtrable (texte ou montant, catégorie), triable et paginé, avec reclassement et
// export CSV, et choix du mois où compter une opération. Les filtres vivent dans les paramètres de l'onglet (hash de l'URL) : q, category, sort, page.
import { icon } from "../icons.js";
import { isMasked } from "../privacy.js";
import { amount, el, emptyNote, scopeParams, transactionsTable } from "../ui.js";

export const id = "transactions";
export const title = "Transactions";

const SORTS = [
  ["date_desc", "Date (récentes d'abord)"],
  ["date_asc", "Date (anciennes d'abord)"],
  ["amount_asc", "Montant croissant"],
  ["amount_desc", "Montant décroissant"],
];

function filters(ctx, meta, current) {
  const apply = (changes) => {
    const next = { ...current, ...changes };
    if (!("page" in changes)) next.page = "1";
    const params = Object.fromEntries(Object.entries(next).filter(([, v]) => v !== "" && v !== undefined));
    if (params.sort === "date_desc") delete params.sort;
    if (params.page === "1") delete params.page;
    ctx.navigate("transactions", params);
  };

  const search = el("input", { type: "search", value: current.q || "", maxLength: 200, placeholder: "Libellé ou montant",
                               attrs: { "aria-label": "Rechercher un libellé ou un montant", enterkeyhint: "search" } });
  search.addEventListener("change", () => apply({ q: search.value.trim() }));

  const category = el("select", { attrs: { "aria-label": "Filtrer par catégorie" } },
    el("option", { value: "", text: "Toutes les catégories" }),
    el("option", { value: "none", text: "À classer" }));
  for (const root of meta.categories) {
    const group = el("optgroup", { label: root.name });
    group.append(el("option", { value: String(root.id), text: `${root.name} (tout)` }));
    for (const child of root.children) group.append(el("option", { value: String(child.id), text: child.name }));
    category.append(group);
  }
  category.value = current.category || "";
  category.addEventListener("change", () => apply({ category: category.value }));

  const sort = el("select", { attrs: { "aria-label": "Trier" } },
    SORTS.map(([value, text]) => el("option", { value, text })));
  sort.value = current.sort || "date_desc";
  sort.addEventListener("change", () => apply({ sort: sort.value }));

  return { node: el("div", { className: "filters" }, search, category, sort), search, apply };
}

function pager(data, apply) {
  const prev = el("button", { type: "button", text: "← Précédente", disabled: data.page <= 1,
                              on: { click: () => apply({ page: String(data.page - 1) }) } });
  const next = el("button", { type: "button", text: "Suivante →", disabled: data.page >= data.pages,
                              on: { click: () => apply({ page: String(data.page + 1) }) } });
  return el("div", { className: "pager" }, prev, el("span", { text: `Page ${data.page} / ${data.pages}` }), next);
}

/** Nombre d'opérations et sommes de toute la liste filtrée (pas seulement de la page), avec l'export. */
function summary(data, params, search) {
  // Adresse calculée au clic : une recherche tapée sans être validée compte aussi.
  const exportUrl = () => {
    const query = new URLSearchParams(params);
    query.delete("page");
    query.delete("q");
    if (search.value.trim()) query.set("q", search.value.trim());
    return `/api/tabs/transactions/export.csv?${query}`;
  };
  // Une somme mêle parfois plusieurs natures (dépenses et épargne) : masquée si l'une d'elles l'est.
  const kind = (kinds, usual) => kinds.find(isMasked) ?? usual;
  return el("div", { className: "list-summary" },
    el("p", {}, el("strong", { text: `${data.total} opération${data.total > 1 ? "s" : ""}` }),
      Number(data.debits) ? amount(data.debits, kind(data.debit_kinds, "expense")) : null,
      Number(data.credits) ? amount(data.credits, kind(data.credit_kinds, "income")) : null,
      data.elsewhere ? el("span", { className: "muted", text: data.elsewhere > 1
        ? `hors ${data.elsewhere} comptées dans un autre mois` : "hors 1 comptée dans un autre mois" }) : null),
    data.total ? el("a", { className: "button", href: exportUrl(),
      on: { click: (event) => { event.currentTarget.href = exportUrl(); } },
      attrs: { download: "" }, title: "Télécharger toute la liste filtrée pour un tableur" },
    icon("download"), "Exporter (CSV)") : null);
}

export async function render(container, ctx) {
  const current = {
    q: ctx.params.q || "",
    category: ctx.params.category || "",
    sort: ctx.params.sort || "date_desc",
    page: ctx.params.page || "1",
  };
  const params = { ...scopeParams(ctx), sort: current.sort, page: /^\d+$/.test(current.page) ? current.page : "1" };
  if (current.q) params.q = current.q;
  if (current.category) params.category = current.category;

  const [data, meta] = await Promise.all([ctx.api.get("/tabs/transactions/list", params), ctx.api.get("/meta")]);
  const { node, search, apply } = filters(ctx, meta, current);
  const reclass = async (tx, categoryId) => {
    await ctx.api.post(`/tabs/transactions/${tx.id}/category`, { category_id: categoryId });
    await ctx.refresh();
  };
  const countIn = async (tx, month) => {
    await ctx.api.post(`/tabs/transactions/${tx.id}/month`, { month });
    await ctx.refresh();
  };

  container.replaceChildren(
    node,
    summary(data, params, search),
    data.items.length
      ? transactionsTable(data.items, { categories: meta.categories, accounts: meta.accounts, reclass, countIn })
      : emptyNote("Aucune opération ne correspond."),
    ...(data.pages > 1 ? [pager(data, apply)] : []));
}
