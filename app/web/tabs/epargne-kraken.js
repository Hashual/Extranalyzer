// Page Kraken de l'onglet « Épargne » : dépôt de l'historique « Registres » et origine du gain ou de la perte
// (frais, échanges, transferts, variation de ce qui est détenu). Tout suit le masquage des soldes.
import { icon } from "../icons.js";
import { isMasked, MASK } from "../privacy.js";
import { confirmDialog, el, formatDate, hasTab, money, section, signedMoney } from "../ui.js";

const HISTORY = "/tabs/banque/kraken/history";
const HELP = "https://support.kraken.com/articles/208267878-how-to-export-your-account-history";
const QUANTITY = new Intl.NumberFormat("fr-FR", { maximumSignificantDigits: 6 });

/** Parts du gain, dans l'ordre d'affichage : clé de l'API, titre, explication, affichée même à zéro. */
const PARTS = [
  ["fees", "Frais prélevés par Kraken", "Ceux inscrits dans votre historique. Une marge peut aussi être comprise dans le prix d'achat : "
    + "elle se retrouve dans la dernière ligne.", true],
  ["realized", "Gains et pertes sur vos échanges et ventes", "Écart entre le prix d'achat d'une crypto et sa valeur le jour où vous "
    + "l'avez échangée ou vendue.", true],
  ["sent_out", "Cryptos envoyées hors de Kraken", "À leur prix d'achat. Elles ne sont pas perdues : elles sont ailleurs.", false],
  ["received", "Cryptos reçues d'ailleurs", "À leur cours du jour de réception.", false],
  ["other", "Récompenses en euros et ajustements", null, false],
  ["in_transit", "Écart entre votre banque et Kraken", "Versements vus d'un seul côté : virement en cours, paiement mal classé "
    + "ou historique incomplet.", false],
  ["hidden", "Cryptos que vous avez masquées", "À leur prix d'achat.", false],
  ["latent", "Variation de ce que vous détenez encore", "Valeur actuelle moins prix d'achat : à comparer au « rendement latent » "
    + "de l'appli Kraken.", true],
];

const quantity = (q) => (q.symbol === "EUR" ? money(Math.abs(Number(q.quantity)), "balance")
  : isMasked("balance") ? MASK : `${QUANTITY.format(Math.abs(Number(q.quantity)))} ${q.symbol}`);
const quantities = (list) => list.map(quantity).join(" + ");

function signed(value) {
  if (value === null) return el("span", { className: "muted", text: "—" });
  const sign = isMasked("balance") || !Number(value) ? "" : Number(value) < 0 ? " neg" : " pos";
  return el("span", { className: `amount${sign}`, text: signedMoney(value, "balance") });
}

function table(heads, rows) {
  return el("div", { className: "table-wrap scroll-x" }, el("table", { className: "data-table" },
    el("thead", {}, el("tr", {}, heads.map(([text, num]) => el("th", { scope: "col", className: num ? "num" : "", text })))),
    el("tbody", {}, rows)));
}

const cells = (...values) => el("tr", {}, values.map(([content, num]) =>
  el("td", { className: num ? "num" : "" }, content)));

function uploadButton(ctx, text) {
  const input = el("input", { type: "file", accept: ".csv,.zip,text/csv,application/zip", className: "visually-hidden" });
  const status = el("p", { attrs: { role: "status" } });
  input.addEventListener("change", async () => {
    const [file] = input.files;
    input.value = "";
    if (!file) return;
    input.disabled = true;
    status.className = "muted";
    status.textContent = "Lecture de l'historique et des cours passés… (jusqu'à une minute)";
    try {
      const form = new FormData();
      form.append("file", file);
      const { rows, added, unpriced } = await ctx.api.post(HISTORY, form);
      const lines = [added ? `Historique Kraken importé : ${added} ligne(s) ajoutée(s) sur ${rows}`
        : "Historique déjà importé : aucune ligne nouvelle"];
      if (unpriced) lines.push("Certains cours passés n'ont pas pu être lus : nouvel essai à la prochaine actualisation.");
      ctx.toast(lines, unpriced ? "warning" : "success", unpriced ? 0 : 8000);
      await ctx.refresh();
    } catch (e) {
      status.className = "error";
      status.textContent = `Import impossible : ${e.message}`;
      input.disabled = false;
    }
  });
  return [el("label", { className: "button button-icon" }, icon("upload"), text, input), status];
}

function howTo(ctx, d) {
  const since = d.series.length ? ` (au plus tard le ${formatDate(d.series[0].date)})` : "";
  return section("D'où vient ce gain ou cette perte ?",
    el("p", { text: "Avec votre historique Kraken, l'appli sépare les frais, les pertes sur vos échanges et la variation de ce que "
      + "vous détenez encore." }),
    el("ol", {},
      el("li", {}, "Sur kraken.com, touchez votre icône de profil, puis « Documents » (",
        el("a", { href: HELP, attrs: { target: "_blank", rel: "noopener noreferrer" }, text: "aide de Kraken" }), ")."),
      el("li", { text: `« Créer une exportation » : type « Registres », format CSV, depuis l'ouverture du compte${since}.` }),
      el("li", { text: "Revenez le télécharger quand il est prêt : de quelques minutes à une semaine, sans e-mail de Kraken." }),
      el("li", { text: "Déposez-le ici tel quel, sans l'ouvrir dans un tableur." })),
    ...uploadButton(ctx, "Déposer l'historique Kraken"),
    el("p", { className: "muted small", text: "Le fichier reste sur votre serveur. Pour les cours passés, seuls des noms de cryptos "
      + "sont demandés à Kraken." }));
}

function warnings(f) {
  const found = [];
  if (f.missing_start.length) {
    found.push(`Il manque le début de l'historique (${f.missing_start.join(", ")}) : exportez-le depuis l'ouverture du compte, `
      + "sinon les gains et pertes sont faux.");
  }
  if (f.mismatch.length) {
    found.push(`Les quantités de l'historique ne correspondent pas à vos avoirs (${f.mismatch.join(", ")}) : déposez un fichier plus `
      + "récent.");
  }
  if (f.unpriced) {
    found.push(`${f.unpriced} opération(s) sans cours connu : leur gain ou leur perte n'est pas compté à part.`);
  }
  return found.map((text) => el("p", { className: "notice", text }));
}

function partsTable(f) {
  const line = (title, text, value) => cells(
    [[title, text ? el("div", { className: "muted small", text }) : null]], [value, true]);
  const strong = (title, value) => el("tr", {}, el("th", { scope: "row", text: title }),
    el("td", { className: "num" }, el("strong", { text: money(value, "balance") })));
  return el("table", { className: "data-table gain-parts" }, el("tbody", {},
    strong("Versé au total", f.deposited),
    PARTS.filter(([key, , , always]) => always || Number(f.parts[key])).map(([key, title, text]) =>
      line(title, text, signed(f.parts[key]))),
    strong("Valeur actuelle", f.value)));
}

function details(title, ...children) {
  return el("details", {}, el("summary", { text: title }), ...children);
}

function lists(f) {
  const count = (list, total) => (list.length < total ? `${list.length} sur ${total}` : total);
  return [
    f.assets.length ? details("Crypto par crypto", table(
      [["Actif"], ["Prix d'achat", true], ["Valeur", true], ["Variation", true]],
      f.assets.map((a) => cells([a.symbol], [money(a.cost, "balance"), true], [money(a.value, "balance"), true],
        [a.symbol === "EUR" ? signed(null) : signed(a.gain), true])))) : null,
    f.exchanges.length ? details(`Achats, échanges et ventes (${count(f.exchanges, f.exchanges_total)})`, table(
      [["Date"], ["Donné"], ["Reçu"], ["Valeur", true], ["Frais", true], ["Gain ou perte", true]],
      f.exchanges.map((e) => cells([formatDate(e.date)], [quantities(e.sold)], [quantities(e.bought)],
        [e.value === null ? "—" : money(e.value, "balance"), true], [money(e.fees, "balance"), true], [signed(e.gain), true])))) : null,
    f.moves.length ? details(`Cryptos envoyées ou reçues (${count(f.moves, f.moves_total)})`, table(
      [["Date"], ["Sens"], ["Quantité"], ["Valeur ce jour-là", true]],
      f.moves.map((m) => cells([formatDate(m.date)], [Number(m.quantity) < 0 ? "Envoyé" : "Reçu"], [quantity(m)],
        [signed(m.value), true])))) : null,
  ];
}

function removeButton(ctx) {
  const status = el("span", { className: "error", attrs: { role: "alert" } });
  return [el("button", { type: "button", className: "link", text: "Effacer cet historique", on: { click: async () => {
    if (!await confirmDialog("Effacer l'historique Kraken importé ? La valeur et la courbe ne changent pas.",
      { confirmLabel: "Effacer", danger: true })) return;
    try {
      await ctx.api.delete(HISTORY);
      await ctx.refresh();
    } catch (e) {
      status.textContent = ` Effacement impossible : ${e.message}`;
    }
  } } }), status];
}

/** Section « D'où vient ce gain ? » d'un compte Kraken ; null pour les autres placements. */
export function krakenHistory(ctx, d) {
  if (d.place.provider !== "kraken" || !hasTab(ctx, "banque")) return null;
  const f = d.history;
  if (!f) return howTo(ctx, d);
  return section("D'où vient ce gain ou cette perte ?",
    ...(f.parts ? [...warnings(f), partsTable(f), ...lists(f)]
      : [el("p", { text: "Aucune valeur connue à cette date : choisissez une période plus récente." })]),
    el("p", { className: "muted" }, `Historique importé : du ${formatDate(f.first)} au ${formatDate(f.last)}, ${f.count} lignes. `,
      ...removeButton(ctx)),
    ...uploadButton(ctx, "Déposer un fichier plus récent"));
}
