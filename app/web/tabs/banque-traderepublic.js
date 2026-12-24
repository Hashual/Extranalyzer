// Section « Trade Republic » de l'onglet Connexions : connexion par numéro et PIN, confirmée dans l'application
// Trade Republic du téléphone ; PEA et compte-titres lus en lecture seule, valeurs et positions dans l'onglet Épargne.
// Le PIN n'est jamais gardé côté navigateur (champ vidé dès l'envoi) ; le numéro n'est rappelé que par ses
// 2 derniers chiffres. Aucun montant n'est affiché ici.
import { confirmDialog, el, hasTab } from "../ui.js";

const API = "/tabs/banque/traderepublic";
const POLL_MS = 2000;               // interrogation de /login/poll tant que la connexion attend sa confirmation
const ATTACH_WAIT_MS = 30000;       // délai laissé à la section pour apparaître à l'écran avant d'abandonner
const RECHECK_MS = 8000;            // un seul nouvel affichage après la connexion, le temps de la première lecture
const LINKED_NOTICE = "Trade Republic relié.";

let lastNotice = null;      // résultat d'une action, affiché une fois après le rafraîchissement
let recheckAfterLink = false;       // connexion tout juste confirmée : la section se redessine une fois, plus tard

function dateTime(iso) {
  if (!iso) return "jamais";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" });
}

/** Bouton qui lance une action, affiche son erreur et rafraîchit l'appli. */
function action(label, run, ctx, { className = "", confirm = null } = {}) {
  const button = el("button", { type: "button", className, text: label });
  const error = el("span", { className: "error", attrs: { role: "alert" } });
  button.addEventListener("click", async () => {
    const danger = /\bdanger\b/.test(className);
    if (confirm && !(await confirmDialog(confirm, { confirmLabel: label, danger }))) return;
    button.disabled = true;
    error.textContent = "";
    try {
      const notice = await run();
      if (typeof notice === "string") lastNotice = notice;
      await ctx.refresh();
    } catch (e) {
      error.textContent = e.message;
      button.disabled = false;
    }
  });
  return el("span", { className: "row-actions" }, button, error);
}

/** Champ numérique secret (PIN) ou code à usage unique : jamais mémorisé par le navigateur. */
function digitsInput(placeholder, label, length, { secret = false } = {}) {
  return el("input", { type: secret ? "password" : "text", placeholder, maxLength: length,
    attrs: { "aria-label": label, inputmode: "numeric", pattern: "[0-9]*",
      autocomplete: secret ? "off" : "one-time-code", spellcheck: "false" } });
}

/** Entrée dans un champ : même effet qu'un clic sur le bouton du formulaire. */
function submitOnEnter(inputs, actionNode) {
  const button = actionNode.querySelector("button");
  for (const input of inputs.filter(Boolean)) {
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !button.disabled) {
        event.preventDefault();
        button.click();
      }
    });
  }
}

/** Numéro (sauf `phone: "none"`) et PIN. `phone: "optional"` : vide, le numéro enregistré est repris. */
function loginForm(ctx, label, { phone = "required", phoneTail = null } = {}) {
  const phoneInput = phone === "none" ? null : el("input", { type: "tel",
    placeholder: phone === "optional" && phoneTail ? `Numéro (vide : celui finissant par ${phoneTail})`
      : "Numéro de téléphone",
    attrs: { "aria-label": "Numéro de téléphone Trade Republic", autocomplete: "tel", spellcheck: "false" } });
  const pin = digitsInput("PIN (4 chiffres)", "PIN Trade Republic", 4, { secret: true });
  const send = action(label, async () => {
    const body = { pin: pin.value.trim() };
    if (phoneInput && phoneInput.value.trim()) body.phone = phoneInput.value.trim();
    else if (phone === "required") throw new Error("saisissez votre numéro de téléphone");   // rien d'envoyé
    pin.value = "";                          // vidé dès l'envoi, même si la saisie est refusée
    if (!/^[0-9]{4}$/.test(body.pin)) throw new Error("le PIN compte 4 chiffres");
    await ctx.api.post(`${API}/login`, body);
  }, ctx, { className: "primary" });
  submitOnEnter([phoneInput, pin], send);
  return el("div", { className: "filters" }, phoneInput, pin, send);
}

function codeForm(ctx) {
  const code = digitsInput("Code à 6 chiffres", "Code de l'application d'authentification", 6);
  const send = action("Valider le code", async () => {
    const value = code.value.trim();
    code.value = "";
    if (!/^[0-9]{6}$/.test(value)) throw new Error("le code compte 6 chiffres");
    const state = await ctx.api.post(`${API}/login/code`, { code: value });
    if (state.status === "linked") return linkedNotice();
  }, ctx, { className: "primary" });
  submitOnEnter([code], send);
  return el("div", { className: "filters" }, code, send);
}

/** Connexion confirmée : avis affiché une fois, et un seul nouvel affichage prévu pour montrer la première lecture. */
function linkedNotice() {
  recheckAfterLink = true;
  return LINKED_NOTICE;
}

/**
 * Interroge /login/poll toutes les 2 s tant que l'état reste « pending » et que `node` est affiché : la boucle
 * s'arrête dès que la section quitte l'écran (autre onglet, section redessinée) ou que l'état change, et l'onglet
 * est alors redessiné.
 */
function watchLogin(node, info, ctx) {
  const born = Date.now();
  let shown = false;
  const tick = async () => {
    if (!node.isConnected) {
      if (shown || Date.now() - born > ATTACH_WAIT_MS) return;
      setTimeout(tick, POLL_MS);           // section pas encore à l'écran (onglet en cours d'assemblage)
      return;
    }
    shown = true;
    let state;
    try {
      state = await ctx.api.post(`${API}/login/poll`, {});
    } catch (e) {
      if (!node.isConnected || e.status === 401) return;
      info.textContent = e.message;        // Trade Republic injoignable : processus gardé, nouvel essai
      setTimeout(tick, POLL_MS);
      return;
    }
    if (!node.isConnected) return;
    if (state.status === "pending") {
      info.textContent = "";
      setTimeout(tick, POLL_MS);
      return;
    }
    if (state.status === "linked") lastNotice = linkedNotice();
    await ctx.refresh();
  };
  setTimeout(tick, POLL_MS);
}

function walletsList(wallets) {
  if (!wallets.length) return null;
  return el("ul", { className: "plain-list" }, wallets.map((w) => el("li", {},
    el("strong", { text: w.label }),
    el("span", { className: "muted", text: ` · dernière actualisation : ${dateTime(w.last_sync_at)}` }),
    w.last_error ? el("span", { className: "error", attrs: { role: "alert" }, text: ` · échec : ${w.last_error}` })
      : null)));
}

function noticeLine(notice) {
  return notice ? el("p", { className: "muted", attrs: { role: "status" }, text: notice }) : null;
}

/** Message de l'état (refus, délai dépassé, session expirée…), sauf s'il répète l'erreur d'un compte. */
function stateMessage(state) {
  if (!state.message || state.wallets.some((w) => w.last_error === state.message)) return null;
  return el("p", { className: "error", attrs: { role: "alert" }, text: state.message });
}

function refreshButton(ctx) {
  return action("Actualiser", async () => {
    const r = await ctx.api.post(`${API}/refresh`, {});
    return r.errors ? "Actualisation en échec (voir ci-dessous)." : "Comptes Trade Republic actualisés.";
  }, ctx, { className: "primary" });
}

function logoutButton(ctx) {
  return action("Se déconnecter", () => ctx.api.delete(`${API}/session`), ctx, { className: "danger",
    confirm: "Se déconnecter de Trade Republic ? La session enregistrée est supprimée ; les comptes et leur "
      + "historique restent dans Épargne, sans être actualisés." });
}

function toSavings(state, ctx) {
  if (!state.wallets.length || !hasTab(ctx, "epargne")) return null;
  return el("p", {}, el("button", { type: "button", className: "link",
    text: "Valeur, positions et évolution : voir l'onglet Épargne", on: { click: () => ctx.navigate("epargne") } }));
}

function head(subtitle, ...actions) {
  return el("div", { className: "wallets-head" },
    el("div", {}, el("h2", { text: "Trade Republic" }), el("p", { className: "muted", text: subtitle })),
    actions.length ? el("div", { className: "filters" }, ...actions) : null);
}

function unlinkedView(state, notice, ctx) {
  return el("section", { className: "card" },
    el("h2", { text: "Trade Republic" }),
    noticeLine(notice),
    el("p", { text: "Lecture seule : valeur et positions du PEA et du compte-titres. API non officielle de Trade "
      + "Republic, qui peut cesser de fonctionner sans préavis." }),
    loginForm(ctx, "Relier Trade Republic"),
    el("p", { className: "muted", text: "La connexion se confirme ensuite dans l'application Trade Republic de votre "
      + "téléphone. Le PIN sert à cette seule connexion : il n'est jamais enregistré." }),
    state.wallets.length ? el("p", { className: "muted", text: `Les comptes ${state.wallets.map((w) => `« ${w.label} »`)
      .join(" et ")} et leur historique sont conservés, mais ne sont plus actualisés sans connexion.` }) : null);
}

function pendingView(state, ctx) {
  const info = el("p", { className: "error", attrs: { role: "alert" } });
  const node = el("section", { className: "card" },
    el("h2", { text: "Trade Republic" }),
    el("p", { attrs: { role: "status" }, text: "Confirmez la connexion dans l'application Trade Republic de votre "
      + `téléphone${state.phone_tail ? ` (numéro finissant par ${state.phone_tail})` : ""}…` }),
    el("p", { className: "muted", text: "Cette page se met à jour seule dès la confirmation. Sans confirmation "
      + "sous 2 minutes, la demande expire : recommencez." }),
    info);
  watchLogin(node, info, ctx);
  return node;
}

function authenticatorView(state, ctx) {
  return el("section", { className: "card" },
    el("h2", { text: "Trade Republic" }),
    el("p", { text: "Trade Republic demande le code à 6 chiffres de votre application d'authentification." }),
    state.message ? el("p", { className: "error", attrs: { role: "alert" }, text: state.message }) : null,
    codeForm(ctx));
}

/**
 * Un seul nouvel affichage, quelques secondes après la connexion, si la première lecture n'avait pas encore abouti
 * (jamais d'interrogation sans fin) ; rien si la section a quitté l'écran entre-temps.
 */
function recheckOnce(node, ctx) {
  recheckAfterLink = false;
  setTimeout(() => { if (node.isConnected) ctx.refresh().catch(() => {}); }, RECHECK_MS);
}

function linkedView(state, notice, ctx) {
  // Avis tiré des données : affiché tant qu'aucun compte n'a encore de relevé ni d'échec.
  const firstReading = state.wallets.length > 0 && state.wallets.every((w) => !w.last_sync_at && !w.last_error);
  const node = el("section", { className: "card" },
    head("Relié en lecture seule (PEA et compte-titres).", refreshButton(ctx), logoutButton(ctx)),
    noticeLine(notice),
    stateMessage(state),
    walletsList(state.wallets),
    firstReading ? el("p", { className: "muted", attrs: { role: "status" }, text: "Première lecture des comptes en "
      + "cours : cliquez sur « Actualiser » dans un moment si les comptes n'ont pas encore de relevé." }) : null,
    state.wallets.length ? null : el("p", { className: "muted", text: "Aucun compte lu pour l'instant : cliquez sur "
      + "« Actualiser »." }),
    toSavings(state, ctx));
  if (recheckAfterLink) {
    if (firstReading) recheckOnce(node, ctx);
    else recheckAfterLink = false;
  }
  return node;
}

function expiredView(state, notice, ctx) {
  return el("section", { className: "card" },
    head("Reconnexion nécessaire.", logoutButton(ctx)),
    noticeLine(notice),
    el("p", { className: "error", attrs: { role: "alert" },
      text: state.message || "session expirée : reconnectez Trade Republic" }),
    el("p", { text: `Saisissez votre PIN pour vous reconnecter${state.phone_tail
      ? ` (numéro finissant par ${state.phone_tail})` : ""}, puis confirmez dans l'application Trade Republic.` }),
    loginForm(ctx, "Se reconnecter", { phone: "none" }),
    walletsList(state.wallets),
    toSavings(state, ctx));
}

/** Connexion refusée ou expirée : une session plus ancienne peut encore servir (numéro connu) ; les comptes restent. */
function failedView(state, notice, ctx) {
  const session = Boolean(state.phone_tail);
  return el("section", { className: "card" },
    session ? head("La dernière connexion a échoué ; la session précédente reste utilisable si elle n'a pas expiré.",
      refreshButton(ctx), logoutButton(ctx)) : el("h2", { text: "Trade Republic" }),
    noticeLine(notice),
    el("p", { className: "error", attrs: { role: "alert" }, text: state.message || "connexion échouée, recommencez" }),
    loginForm(ctx, session ? "Se reconnecter" : "Relier Trade Republic",
      { phone: session ? "optional" : "required", phoneTail: state.phone_tail }),
    walletsList(state.wallets),
    toSavings(state, ctx));
}

export async function traderepublicSection(ctx) {
  const state = await ctx.api.get(API);
  const notice = lastNotice;
  lastNotice = null;
  switch (state.status) {
    case "pending": return pendingView(state, ctx);
    case "authenticator_required": return authenticatorView(state, ctx);
    case "linked": return linkedView(state, notice, ctx);
    case "expired": return expiredView(state, notice, ctx);
    case "failed": return failedView(state, notice, ctx);
    default: return unlinkedView(state, notice, ctx);
  }
}
