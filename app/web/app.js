// Coquille de l'application : connexion, menu des onglets, barre commune (période, comparaison, comptes, masquage,
// pastilles), dépôt de relevés ; les onglets sont chargés dynamiquement depuis /api/tabs.
// L'état (onglet, période, comparaison, comptes, paramètres d'onglet) vit dans le hash de l'URL.
import { api, ApiError, setUnauthorizedHandler } from "./api.js";
import { fillIcons, icon } from "./icons.js";
import { comparePeriod, isPeriod, localToday, monthRange, periodKind, periodLabel, quarterRange, shiftPeriod,
  shortcutAnchor, yearRange } from "./period.js";
import { hideAll, isKindVisible, isMasked, KINDS, onPrivacyChange, setKindVisible, toggleHideAll } from "./privacy.js";
import { hideTip } from "./svg.js";
import { el, formatDate, maskEuros, money, visuallyHidden } from "./ui.js";

const $ = (id) => document.getElementById(id);
const RESERVED = new Set(["tab", "from", "to", "cmp", "acc"]);
const COMPARE_MODES = new Set(["none", "previous", "yoy"]);
const GROUPS = { suivi: "Suivi", operations: "Opérations", patrimoine: "Patrimoine", reglages: "Réglages" };
const PERIOD_FREE_GROUP = "reglages";        // relevés, connexions, règles : la période n'y change rien
const OWN_PERIOD = new Set(["abonnements", "bilan"]);      // fixent leur période : seul le choix des comptes compte
const NO_PERIOD = new Set(["fiscalite"]);      // année de déclaration imposée, tous comptes confondus : aucun choix
const BOTTOM_TABS = [["overview", "Accueil"], ["transactions", "Opérations"], ["budget", "Budget"],
  ["epargne", "Épargne"]];                   // barre du bas (téléphone), complétée par « Plus »
const LOADING_DELAY = 150;                   // en dessous, un indicateur de chargement ne ferait que clignoter

const state = { tabs: [], modules: new Map(), meta: null, renderToken: 0, userNavigation: false, lastRoute: null };

// --- État dans le hash -------------------------------------------------------------------------

function readRoute() {
  const params = new URLSearchParams(window.location.hash.slice(1));
  const route = {
    tab: params.get("tab"),
    from: params.get("from"),
    to: params.get("to"),
    cmp: params.get("cmp") || "none",
    acc: (params.get("acc") || "").split(",").filter((v) => /^\d+$/.test(v)).map(Number),
    params: {},
  };
  for (const [key, value] of params) if (!RESERVED.has(key)) route.params[key] = value;
  return route;
}

function routeHash(route) {
  const params = new URLSearchParams();
  params.set("tab", route.tab);
  params.set("from", route.from);
  params.set("to", route.to);
  if (route.cmp !== "none") params.set("cmp", route.cmp);
  if (route.acc.length) params.set("acc", route.acc.join(","));
  for (const [key, value] of Object.entries(route.params || {})) {
    if (!RESERVED.has(key) && value !== null && value !== undefined) params.set(key, value);
  }
  return "#" + params.toString();
}

function go(route, { replace = false } = {}) {
  const hash = routeHash(route);
  if (hash === window.location.hash) return renderCurrent();
  if (replace) {
    history.replaceState(null, "", hash);
    return renderCurrent();
  }
  window.location.hash = hash;     // déclenche hashchange → renderCurrent
}

function defaultPeriod() {
  return monthRange(state.meta?.data_range?.max || localToday());
}

/** Complète ou corrige la route lue dans l'URL ; renvoie null si elle était déjà valide. */
function normalized(route) {
  const fixed = { ...route, params: { ...route.params } };
  if (!state.tabs.some((t) => t.id === fixed.tab)) {
    fixed.tab = state.tabs[0]?.id;
    fixed.params = {};
  }
  if (!isPeriod(fixed.from, fixed.to)) Object.assign(fixed, defaultPeriod());
  if (!COMPARE_MODES.has(fixed.cmp)) fixed.cmp = "none";
  const known = new Set((state.meta?.accounts || []).map((a) => a.id));
  fixed.acc = fixed.acc.filter((id) => known.has(id));
  return routeHash(fixed) === routeHash(route) ? null : fixed;
}

// --- Toasts ------------------------------------------------------------------------------------

const TOAST_LINES = 5;                       // au-delà (dépôt de nombreux fichiers), la suite est repliée

/**
 * Notification ; un bouton la ferme (accessible au clavier), les durables restent jusqu'à ce clic. Le conteneur est
 * une zone annoncée (aria-live) : seule une erreur a en plus son propre rôle, plus pressant.
 */
function toast(lines, kind = "info", duration = 8000) {
  const texts = [].concat(lines).map((line) => el("p", { text: line }));
  const rest = texts.length > TOAST_LINES + 1 ? texts.splice(TOAST_LINES) : [];
  const box = el("div", { className: `toast ${kind}`, attrs: kind === "error" ? { role: "alert" } : {} },
    el("div", { className: "toast-body" }, texts,
      rest.length ? el("details", {}, el("summary", { text: `${rest.length} autres lignes` }), rest) : null));
  const close = () => box.remove();
  box.append(el("button", { type: "button", className: "toast-close icon-button", on: { click: close } },
    icon("close"), visuallyHidden("Fermer la notification")));
  $("toasts").append(box);
  if (duration) setTimeout(close, duration);
  return close;
}

const SECTION_STATUS = {
  ok: (s) => `${s.tx_count} opération(s) importée(s)`,
  error: (s) => `en erreur${s.message ? ` : ${maskEuros(s.message, "balance")}` : s.gap ? ` (écart de ${money(s.gap, "balance")})` : ""}`,
  conflict: () => "diffère d'un relevé déjà importé : à trancher dans l'onglet Relevés",
  superseded: () => "déjà importé, rien de nouveau",
};

function reportLines(report) {
  if (report.error && !report.sections.length) return { kind: "error", lines: [`Import échoué : ${report.error}`] };
  if (report.duplicate_file) return { kind: "info", lines: ["Ce relevé a déjà été importé."] };
  const lines = report.sections.map((s) => {
    const describe = SECTION_STATUS[s.status] || (() => s.status);
    return `Compte ••${s.number_tail} au ${formatDate(s.statement_date)} : ${describe(s)}`;
  });
  if (report.error) lines.push(report.error);
  const failed = report.error || report.sections.some((s) => s.status === "error" || s.status === "conflict");
  return { kind: failed ? "warning" : "success", lines: lines.length ? lines : ["Aucune section trouvée."] };
}

/** Résumé d'un dépôt de plusieurs fichiers : compteurs, puis le détail des seuls fichiers à revoir. */
function summaryLines(results) {
  const count = { ok: 0, duplicates: 0, failed: 0, errors: 0, conflicts: 0 };
  const details = [];
  for (const { name, report, error } of results) {
    if (error) {
      count.failed += 1;
      details.push(`${name} : import échoué (${error})`);
      continue;
    }
    if (report.duplicate_file) count.duplicates += 1;
    else if (report.error && !report.sections.length) count.failed += 1;
    else count.ok += 1;
    count.errors += report.sections.filter((s) => s.status === "error").length;
    count.conflicts += report.sections.filter((s) => s.status === "conflict").length;
    const { kind, lines } = reportLines(report);
    if (kind === "warning" || kind === "error") details.push(...lines.map((line) => `${name} — ${line}`));
  }
  const lines = [
    `${results.length} fichiers : ${count.ok} importé(s), ${count.duplicates} déjà importé(s), ${count.failed} en échec`,
    `Sections en erreur : ${count.errors} · conflits à trancher (onglet Relevés) : ${count.conflicts}`,
    ...details,
  ];
  const problems = count.failed + count.errors + count.conflicts;
  return { kind: problems ? "warning" : "success", lines };
}

/** Dépose les fichiers un par un (une écriture lourde à la fois côté serveur), puis rafraîchit une fois. */
async function uploadFiles(files) {
  const results = [];
  for (const [index, file] of files.entries()) {
    const progress = files.length > 1 ? ` (${index + 1}/${files.length})` : "";
    const dismiss = toast(`Import de ${file.name} en cours…${progress}`, "info", 0);
    try {
      const form = new FormData();
      form.append("file", file);
      results.push({ name: file.name, report: await api.post("/upload", form) });
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) return;     // session expirée : écran de connexion
      results.push({ name: file.name, error: error.message });
    } finally {
      dismiss();
    }
  }
  const single = results.length === 1 && results[0].report;
  const { kind, lines } = single ? reportLines(results[0].report)
    : results.length === 1 ? { kind: "error", lines: [`Import échoué : ${results[0].error}`] }
    : summaryLines(results);
  toast(lines, kind, kind === "success" ? 8000 : 0);
  await refresh();
}

async function receiveFiles(files) {
  if (!files.length) return;
  try {
    await uploadFiles(files);
  } catch (error) {
    if (!(error instanceof ApiError && error.status === 401)) toast(`Import échoué : ${error.message}`, "error", 0);
  }
}

/** Dépôt de relevés : bouton du menu, ou fichiers glissés n'importe où sur la page (ordinateur). */
function setupUpload() {
  $("upload-input").addEventListener("change", (event) => {
    const files = [...event.target.files];
    event.target.value = "";
    closePopover($("menu"));
    receiveFiles(files);
  });

  // L'onglet Courses attend des tickets, pas des relevés : le glisser-déposer y est laissé au navigateur.
  const accepts = (event) => event.dataTransfer?.types.includes("Files") && !$("app").hidden
    && readRoute().tab !== "courses";
  const zone = $("drop-zone");
  window.addEventListener("dragover", (event) => {
    if (!accepts(event)) return;
    event.preventDefault();
    zone.hidden = false;
  });
  window.addEventListener("dragleave", (event) => {
    if (event.relatedTarget === null) zone.hidden = true;      // sorti de la fenêtre
  });
  window.addEventListener("drop", (event) => {
    zone.hidden = true;
    if (!accepts(event)) return;
    event.preventDefault();
    receiveFiles([...event.dataTransfer.files]);
  });
}

// --- Barre commune -----------------------------------------------------------------------------

const currentPeriod = (route) => ({ from: route.from, to: route.to });

/** Toute la plage de données, jusqu'à aujourd'hui au moins (l'épargne porte sur les avoirs actuels). */
function wholeRange() {
  const range = state.meta?.data_range;
  if (!range?.min || !range?.max) return null;
  const today = localToday();
  return { from: range.min, to: range.max > today ? range.max : today };
}

/** Autre période, comparaison ou autres comptes : même onglet et mêmes filtres, mais à la première page. */
function updateRoute(changes) {
  const route = readRoute();
  delete route.params.page;
  go({ ...route, ...changes });
}

function accountsLabel(selected) {
  const accounts = state.meta?.accounts || [];
  if (!selected.length) return "";
  if (accounts.length > 1 && selected.length === accounts.length) return "tous les comptes";
  if (selected.length === 1) {
    const account = accounts.find((a) => a.id === selected[0]);
    if (account) return `${account.label} ••${account.number_tail}`;
  }
  return `${selected.length} comptes`;
}

function renderPeriod(route) {
  const period = currentPeriod(route);
  const compare = comparePeriod(period, route.cmp);
  $("period-from").value = route.from;
  $("period-to").value = route.to;
  $("compare").value = route.cmp;
  $("period-label").textContent = periodLabel(period);
  const accounts = accountsLabel(route.acc) || "comptes courants";
  $("accounts-label").textContent = accounts[0].toUpperCase() + accounts.slice(1);
  const extra = [compare && `vs ${periodLabel(compare)}`, accountsLabel(route.acc)].filter(Boolean);
  $("period-extra").textContent = extra.join(" · ");
  const dates = `Du ${formatDate(route.from)} au ${formatDate(route.to)}`;
  $("period-button").title = dates;
  $("page-scope").textContent = [dates, compare && `comparé à ${periodLabel(compare)}`,
    accounts].filter(Boolean).join(" · ");

  const whole = wholeRange();
  $("period-prev").disabled = !whole || route.from <= whole.from;
  $("period-next").disabled = !whole || route.to >= whole.to;
  const isAll = whole && route.from === whole.from && route.to === whole.to;
  const kind = isAll ? "all" : periodKind(period);
  for (const button of document.querySelectorAll("[data-shortcut]")) {
    button.setAttribute("aria-pressed", String(button.dataset.shortcut === kind));
  }

  renderAccounts(route);
}

/** Cases des comptes : reconstruites seulement si la liste change, pour garder le focus d'une case à l'autre. */
function renderAccounts(route) {
  const list = $("accounts-list");
  const accounts = state.meta?.accounts || [];
  const signature = JSON.stringify(accounts.map((a) => [a.id, a.label, a.number_tail]));
  if (list.dataset.signature !== signature) {
    list.dataset.signature = signature;
    list.replaceChildren(...accounts.map((account) => el("label", { className: "check" },
      el("input", { type: "checkbox", name: "acc", value: account.id }), ` ${account.label} ••${account.number_tail}`)));
  }
  // Sans sélection explicite : vue par défaut de l'API = comptes courants.
  const shown = new Set(route.acc.length ? route.acc : accounts.filter((a) => a.kind === "checking").map((a) => a.id));
  for (const box of list.querySelectorAll("input")) box.checked = shown.has(Number(box.value));
}

function renderBar(route) {
  const tab = state.tabs.find((t) => t.id === route.tab);
  // Des commandes de période sans effet sur l'onglet seraient trompeuses.
  const own = OWN_PERIOD.has(route.tab);
  $("app").classList.toggle("no-period", own || NO_PERIOD.has(route.tab) || tab?.group === PERIOD_FREE_GROUP);
  $("app").classList.toggle("own-period", own && (state.meta?.accounts || []).length > 1);
  $("page-title").textContent = tab?.title || "";
  document.title = tab ? `${tab.title} · Extranalyzer` : "Extranalyzer";
  renderPeriod(route);
  renderAlerts();
  renderTabs(route);
}

// Pastille commune à toutes les banques connectées : la plus urgente, nommée s'il y en a plusieurs.
const bankName = (b) => (b.links > 1 && b.aspsp_name ? ` ${b.aspsp_name}` : "");
const BANK_ALERTS = {
  expiring: (b) => `Banque : renouveler${bankName(b)} (${b.days_left} j)`,
  expired: (b) => `Banque${bankName(b)} : connexion expirée`,
  error: (b) => `Banque${bankName(b)} : erreur de synchro`,
};

const tabEnabled = (tabId) => state.tabs.some((t) => t.id === tabId);

/** Pastilles : opérations à classer, et connexion bancaire à renouveler, expirée, en erreur ou à rattacher. */
function renderAlerts() {
  const count = state.meta?.unclassified_count ?? 0;
  const badge = $("unclassified");
  badge.replaceChildren(icon("a_classer"), el("span", { className: "pill-text", text: "À classer" }),
    el("span", { className: "pill-count", text: String(count) }));
  badge.title = `${count} opération(s) à classer`;
  badge.setAttribute("aria-label", badge.title);
  badge.hidden = count === 0 || !tabEnabled("a_classer");

  const bank = state.meta?.bank;
  const pill = $("bank-alert");
  const text = bank && BANK_ALERTS[bank.status] ? BANK_ALERTS[bank.status](bank)
    : bank?.to_attach ? `Banque : ${bank.to_attach} compte(s) à rattacher` : "";
  pill.textContent = text;
  pill.hidden = !text || !tabEnabled("banque");
}

function setupBar() {
  const onDates = () => {
    const from = $("period-from").value;
    const to = $("period-to").value;
    if (isPeriod(from, to)) updateRoute({ from, to });
  };
  $("period-from").addEventListener("change", onDates);
  $("period-to").addEventListener("change", onDates);

  const step = (n) => () => updateRoute(shiftPeriod(currentPeriod(readRoute()), n));
  $("period-prev").addEventListener("click", step(-1));
  $("period-next").addEventListener("click", step(1));

  const ranges = { month: monthRange, quarter: quarterRange, year: yearRange };
  for (const button of document.querySelectorAll("[data-shortcut]")) {
    button.addEventListener("click", () => {
      const route = readRoute();
      const range = ranges[button.dataset.shortcut];
      const target = range ? range(shortcutAnchor(route.from, route.to)) : wholeRange();
      if (target) updateRoute(target);
    });
  }

  $("compare").addEventListener("change", (event) => updateRoute({ cmp: event.target.value }));

  $("accounts-list").addEventListener("change", (event) => {
    // Sélection explicite, même si tout est coché (sinon retour à la vue « comptes courants »).
    const checked = [...$("accounts-list").querySelectorAll("input:checked")].map((b) => Number(b.value));
    $("accounts-note").textContent = checked.length ? "" : "Au moins un compte doit rester affiché.";
    if (checked.length) updateRoute({ acc: checked });
    else event.target.checked = true;
  });

  // La pastille compte toutes les opérations à classer : elle ouvre l'onglet sur toute la plage de
  // données et tous les comptes (sélection explicite), pour montrer exactement cette population.
  $("unclassified").addEventListener("click", () => {
    const range = state.meta?.data_range;
    const everything = range?.min && range?.max ? { from: range.min, to: range.max } : {};
    state.userNavigation = true;
    go({ ...readRoute(), ...everything, acc: (state.meta?.accounts || []).map((a) => a.id), tab: "a_classer",
      params: {} });
  });

  $("bank-alert").addEventListener("click", () => navigate("banque"));

  $("logout").addEventListener("click", async () => {
    let failed = false;
    try {
      await api.post("/logout");
    } catch (error) {
      failed = !(error instanceof ApiError && error.status === 401);
    }
    showLogin();          // les comptes quittent l'écran dans tous les cas
    if (failed) {
      $("login-error").textContent = "Déconnexion non enregistrée : le serveur ne répond pas. La session reste ouverte "
        + "sur cet appareil ; reconnectez-vous puis déconnectez-vous pour la fermer.";
    }
  });

  // Hauteur de la barre collante → --bar-block-size : scroll-padding pour qu'un élément focalisé
  // ou une ancre ne finisse jamais caché dessous.
  const bar = document.querySelector(".bar");
  new ResizeObserver(() => {
    document.documentElement.style.setProperty("--bar-block-size", `${bar.offsetHeight}px`);
  }).observe(bar);

  // Lien d'évitement : le hash porte l'état de l'application, une ancre l'effacerait.
  document.querySelector(".skip-link").addEventListener("click", (event) => {
    event.preventDefault();
    $("content").focus();
  });
}

// --- Thème et masquage des montants --------------------------------------------------------------

function setupTheme() {
  const theme = window.extranalyzerTheme;       // theme.js, chargé dans l'en-tête
  for (const input of $("theme").querySelectorAll("input")) {
    input.checked = input.value === theme.get();
    input.addEventListener("change", () => theme.set(input.value));
  }
  // Les graphiques lisent leurs couleurs au tracé : ils sont redessinés avec celles du nouveau thème. Pas pendant une
  // saisie : en thème « Auto », le téléphone qui passe en sombre l'effacerait.
  window.addEventListener("themechange", () => { if (!isEditing($("tab-container"))) renderCurrent(); });
}

/** Un formulaire est ouvert, ou un champ de texte est rempli. */
function isEditing(container) {
  return container.querySelector("form") !== null
    || [...container.querySelectorAll("input:not([type=checkbox], [type=radio], [type=file]), textarea")]
      .some((field) => field.value !== "");
}

function renderPrivacy() {
  const all = hideAll();
  const toggle = $("privacy-toggle");
  const label = all ? "Afficher les montants" : "Masquer les montants";
  toggle.replaceChildren(icon(all ? "eye-off" : "eye"));
  toggle.title = label;
  toggle.setAttribute("aria-label", label);
  toggle.classList.toggle("on", all);           // pas d'aria-pressed : le libellé dit déjà ce que fera le bouton
  for (const box of $("privacy-list").querySelectorAll("input")) {
    box.checked = isKindVisible(box.value);
    box.disabled = all;           // tout est masqué : les cases reprennent effet au réaffichage
  }
  $("privacy-note").hidden = !all;
}

const maskedKinds = () => KINDS.map(([kind]) => kind).filter(isMasked);

/** Cache tout de suite les montants déjà à l'écran : l'onglet n'est redessiné qu'à la réponse du serveur. */
function hideShownAmounts() {
  hideTip();
  $("tab-container").classList.add("is-hiding");
  for (const line of $("toasts").querySelectorAll("p")) line.textContent = maskEuros(line.textContent, ...maskedKinds());
}

function setupPrivacy() {
  $("privacy-list").replaceChildren(...KINDS.map(([kind, label]) =>
    el("label", { className: "check" },
      el("input", { type: "checkbox", name: "kind", value: kind,
                    on: { change: (event) => setKindVisible(kind, event.target.checked) } }),
      ` ${label}`)));
  $("privacy-toggle").addEventListener("click", toggleHideAll);
  let masked = maskedKinds();
  onPrivacyChange(() => {
    const now = maskedKinds();
    if (now.some((kind) => !masked.includes(kind))) hideShownAmounts();
    masked = now;
    renderPrivacy();
    renderCurrent();
  });
  renderPrivacy();
}

// --- Menus et feuilles (API Popover) --------------------------------------------------------------
// Le panneau s'ouvre dans la couche supérieure et se ferme seul (Échap, clic ailleurs). Sur téléphone, c'est une
// feuille en bas d'écran ; sur grand écran, un menu accroché à son bouton par le positionnement d'ancrage CSS ou, à
// défaut, placé par le script. Sans l'API Popover (navigateurs anciens), le bouton bascule la classe .is-open.

const HAS_POPOVER = Object.hasOwn(HTMLElement.prototype, "popover");
const HAS_ANCHOR = CSS.supports("position-area: block-end");
const WIDE = window.matchMedia("(width >= 64rem)");

/** Place `menu` (position: fixed) sous `trigger`, aligné sur son bord droit, sans déborder de la fenêtre. */
function placeMenu(menu, trigger) {
  const box = trigger.getBoundingClientRect();
  const margin = 8;
  const width = menu.offsetWidth;
  const height = menu.offsetHeight;
  const left = Math.max(Math.min(box.right - width, window.innerWidth - width - margin), margin);
  const below = box.bottom + 4;
  const top = below + height > window.innerHeight - margin ? Math.max(box.top - height - 4, margin) : below;
  menu.style.setProperty("--menu-left", `${left}px`);
  menu.style.setProperty("--menu-top", `${top}px`);
}

function closePopover(menu) {
  if (!HAS_POPOVER) menu.classList.remove("is-open");
  else if (menu.matches(":popover-open")) menu.hidePopover();
}

function setupMenus() {
  for (const trigger of document.querySelectorAll("[popovertarget]")) {
    const menu = $(trigger.getAttribute("popovertarget"));
    const closes = trigger.getAttribute("popovertargetaction") === "hide";
    if (!HAS_POPOVER) {
      if (!closes) trigger.setAttribute("aria-expanded", "false");
      trigger.addEventListener("click", () => {
        const open = !closes && !menu.classList.contains("is-open");
        menu.classList.toggle("is-open", open);
        if (!closes) trigger.setAttribute("aria-expanded", String(open));
      });
      document.addEventListener("click", (event) => {
        if (!menu.contains(event.target) && !trigger.contains(event.target)) {
          menu.classList.remove("is-open");
          if (!closes) trigger.setAttribute("aria-expanded", "false");
        }
      });
    } else if (!HAS_ANCHOR && !closes) {
      menu.addEventListener("toggle", (event) => {
        if (event.newState === "open" && WIDE.matches && trigger.offsetParent) placeMenu(menu, trigger);
      });
    }
  }
  // Une feuille ouverte sur téléphone n'a plus de sens quand la fenêtre devient large (rotation, redimensionnement).
  WIDE.addEventListener("change", () => ["menu", "period-panel", "privacy-menu"].forEach((id) => closePopover($(id))));
}

// --- Onglets -----------------------------------------------------------------------------------

/** Ouvre l'onglet `tabId` ; `from` et `to` dans `params` changent aussi la période, le reste va à l'onglet. */
function navigate(tabId, params = {}) {
  if (!tabEnabled(tabId)) return;
  const { from, to, ...rest } = params;
  state.userNavigation = true;
  go({ ...readRoute(), ...(isPeriod(from, to) ? { from, to } : {}), tab: tabId, params: rest });
}

async function refresh() {
  state.meta = await api.get("/meta");
  return renderCurrent();
}

/** Lien vers un onglet : vrai lien (ouvrable dans un nouvel onglet du navigateur), href tenu à jour par renderTabs. */
function tabLink(tab, label) {
  const follow = (event) => {
    closePopover($("menu"));
    // Onglet déjà affiché ou ouvert à part : pas de navigation ici, donc pas de focus à déplacer ensuite.
    if (event.ctrlKey || event.metaKey || event.shiftKey) return;
    if (event.currentTarget.hash !== window.location.hash) state.userNavigation = true;
  };
  return el("a", { href: `#tab=${encodeURIComponent(tab.id)}`, dataset: { tab: tab.id }, on: { click: follow } },
    icon(tab.id), el("span", { className: "tab-label", text: label }));
}

function buildTabs() {
  const groups = Object.entries(GROUPS).map(([key, name]) => [name, state.tabs.filter((t) => t.group === key)]);
  $("tabs").replaceChildren(...groups.filter(([, tabs]) => tabs.length).map(([name, tabs]) =>
    el("div", { className: "side-group" }, el("h2", { text: name }),
      el("ul", {}, tabs.map((tab) => el("li", {}, tabLink(tab, tab.title)))))));

  const shortcuts = BOTTOM_TABS.map(([id, label]) => [state.tabs.find((t) => t.id === id), label]).filter(([t]) => t);
  $("bottom-tabs").replaceChildren(...shortcuts.map(([tab, label]) => el("li", {}, tabLink(tab, label))),
    $("more").closest("li"));
}

/** Met à jour les liens des onglets : période, comparaison et comptes suivent ; onglet actif et compteur. */
function renderTabs(route) {
  const count = state.meta?.unclassified_count ?? 0;
  for (const link of document.querySelectorAll("a[data-tab]")) {
    link.href = routeHash({ ...route, tab: link.dataset.tab, params: {} });
    if (link.dataset.tab === route.tab) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
    link.querySelector(".nav-count")?.remove();
    if (link.dataset.tab === "a_classer" && count) {
      link.append(el("span", { className: "nav-count", text: String(count), attrs: { "aria-hidden": "true" } }));
    }
  }
  // Un onglet absent de la barre du bas se trouve sous « Plus », alors marqué comme actif.
  $("more").classList.toggle("current", !BOTTOM_TABS.some(([id]) => id === route.tab));
}

async function loadModule(tabId) {
  if (!state.modules.has(tabId)) state.modules.set(tabId, import(`./tabs/${tabId}.js`));
  try {
    return await state.modules.get(tabId);
  } catch (error) {
    state.modules.delete(tabId);    // nouvel essai au prochain affichage
    throw error;
  }
}

/** Levée quand un affichage remplacé par un plus récent tente encore d'écrire dans la page. */
class StaleRender extends Error {}

/**
 * Cadre donné à un onglet pour un affichage : il n'entre dans la page qu'à la première écriture, et refuse les
 * écritures d'un affichage dépassé (une réponse lente ne remplace donc jamais le contenu d'un onglet plus récent).
 */
function makeView(token) {
  const view = el("div", { className: "view" });
  view.replaceChildren = (...nodes) => {
    if (token !== state.renderToken) throw new StaleRender("affichage dépassé");
    Element.prototype.replaceChildren.apply(view, nodes);
    if (!view.isConnected) $("tab-container").replaceChildren(view);
  };
  return view;
}

/** Attente visible : silhouette de page au changement d'onglet, simple estompage sinon. */
function showLoading(changedTab) {
  const container = $("tab-container");
  if (!changedTab && container.childElementCount) {
    container.classList.add("is-loading");
    return;
  }
  container.replaceChildren(el("div", { className: "skeleton", attrs: { role: "status" } },
    visuallyHidden("Chargement…"), ...Array.from({ length: 5 }, () => el("div", { className: "skeleton-block" }))));
}

async function renderCurrent() {
  if (!state.tabs.length) return;
  const route = readRoute();
  const fixed = normalized(route);
  if (fixed) return go(fixed, { replace: true });

  renderBar(route);
  const { lastRoute, userNavigation } = state;
  const changedTab = lastRoute?.tab !== route.tab;
  state.lastRoute = route;
  state.userNavigation = false;
  const token = ++state.renderToken;
  const container = $("tab-container");
  const period = currentPeriod(route);
  const ctx = {
    period,
    compare: comparePeriod(period, route.cmp),
    accountIds: route.acc,          // vide = vue par défaut (comptes courants)
    enabledTabs: state.tabs.map((t) => t.id),
    params: route.params,
    api,
    navigate,
    refresh,
    toast,
  };
  // Nouvel onglet, nouvelle fiche ou nouvelle page d'une liste, à la demande de l'utilisateur : retour en haut
  // (« Précédent » laisse le navigateur retrouver sa position).
  const changedView = changedTab || JSON.stringify(lastRoute?.params) !== JSON.stringify(route.params);
  if (userNavigation && changedView) window.scrollTo(0, 0);
  const timer = setTimeout(() => { if (token === state.renderToken) showLoading(changedTab); }, LOADING_DELAY);
  container.setAttribute("aria-busy", "true");
  try {
    const module = await loadModule(route.tab);
    if (token !== state.renderToken) return;      // un affichage plus récent a pris la main
    await module.render(makeView(token), ctx);
    // Changement d'onglet voulu par l'utilisateur : le focus passe au nouveau contenu (lecteurs d'écran,
    // clavier) ; un changement de période ou un rafraîchissement le laisse où il est.
    if (userNavigation && token === state.renderToken) $("content").focus({ preventScroll: true });
  } catch (error) {
    if (token !== state.renderToken || (error instanceof ApiError && error.status === 401)) return;
    container.replaceChildren(el("div", { className: "card failure" },
      el("p", { className: "error", attrs: { role: "alert" }, text: `Impossible d'afficher l'onglet : ${error.message}` }),
      el("button", { type: "button", text: "Réessayer", on: { click: () => renderCurrent() } })));
  } finally {
    clearTimeout(timer);
    if (token === state.renderToken) {
      container.classList.remove("is-loading", "is-hiding");
      container.removeAttribute("aria-busy");
    }
  }
}

// --- Connexion et démarrage ---------------------------------------------------------------------

function showLogin() {
  state.tabs = [];
  state.meta = null;
  state.lastRoute = null;
  state.renderToken += 1;             // un affichage en cours n'écrira plus rien
  document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
  ["menu", "period-panel", "privacy-menu"].forEach((id) => closePopover($(id)));
  $("app").hidden = true;
  $("boot").hidden = true;
  $("tab-container").replaceChildren();
  $("toasts").replaceChildren();      // ces deux-là vivent hors de #app et peuvent porter un montant
  hideTip();
  $("login-error").textContent = "";
  $("login").hidden = false;
  $("password").value = "";
  $("password").focus();
}

async function showApp() {
  [state.tabs, state.meta] = await Promise.all([api.get("/tabs"), api.get("/meta")]);
  $("login").hidden = true;
  $("boot").hidden = true;
  $("app").hidden = false;
  buildTabs();
  await renderCurrent();
}

function setupLogin() {
  $("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const error = $("login-error");
    const button = event.target.querySelector("[type=submit]");
    error.textContent = "";
    button.disabled = true;
    try {
      await api.post("/login", { password: $("password").value });
      await showApp();
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) error.textContent = "Mot de passe incorrect.";
      else if (e instanceof ApiError && e.status === 429) error.textContent = "Trop de tentatives. Réessayez dans une minute.";
      else error.textContent = `Connexion impossible : ${e.message}`;
    } finally {
      button.disabled = false;
    }
  });
}

/** Premier affichage ; si le serveur ne répond pas (Pi arrêté, VPN coupé), le dire et proposer de réessayer. */
async function boot() {
  $("boot-message").textContent = "Connexion au serveur…";
  $("boot-retry").hidden = true;
  try {
    await showApp();
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return;      // écran de connexion déjà affiché
    $("boot-message").textContent = "Le serveur ne répond pas. Vérifiez qu'il est allumé et que votre VPN est actif. "
      + (error.status ? `(${error.message})` : "");
    $("boot-retry").hidden = false;
  }
}

const RELOADED_KEY = "extranalyzer.reloaded";

/**
 * Page d'accueil d'une ancienne version, gardée par le navigateur : ce script n'y trouve pas ses éléments et l'écran
 * resterait vide. La page est redemandée au serveur puis rechargée, une seule fois ; ensuite, c'est à l'utilisateur.
 */
async function replaceOldPage() {
  let first = false;
  try {
    first = sessionStorage.getItem(RELOADED_KEY) === null;
    sessionStorage.setItem(RELOADED_KEY, "1");
  } catch {
    // stockage bloqué : rien n'empêcherait de recharger en boucle
  }
  await fetch("/", { cache: "reload" }).catch(() => {});
  if (first) window.location.reload();
  else {
    document.body.replaceChildren(el("button", { type: "button", text: "Nouvelle version : recharger la page",
                                                 on: { click: () => window.location.reload() } }));
  }
}

function start() {
  try {
    sessionStorage.removeItem(RELOADED_KEY);
  } catch {
    // stockage bloqué
  }
  fillIcons();
  $("boot-retry").addEventListener("click", boot);
  setUnauthorizedHandler(showLogin);
  setupLogin();
  setupBar();
  setupUpload();
  setupTheme();
  setupPrivacy();
  setupMenus();
  window.addEventListener("hashchange", () => renderCurrent());
  window.addEventListener("unhandledrejection", (event) => {
    if (event.reason instanceof StaleRender) event.preventDefault();      // sans conséquence : page déjà remplacée
  });
  boot();
}

if ($("boot")) start();
else replaceOldPage();
