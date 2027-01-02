// Icônes au trait (24 × 24), dessinées en SVG en ligne pour suivre la couleur du texte. Tracés adaptés de Feather Icons
// (licence MIT, © Cole Bemis). Toujours décoratives : le bouton ou le lien porte son propre nom accessible.
import { svgEl } from "./svg.js";

const CIRCLE = "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z";

const PATHS = {
  // Onglets : la clé est l'identifiant de l'onglet.
  overview: ["M3 11l9-8 9 8", "M5 9.5V21h14V9.5", "M10 21v-6h4v6"],
  analyses: ["M4 20V11", "M10 20V4", "M16 20v-6", "M21 20H2"],
  abonnements: ["M17 2l4 4-4 4", "M3 11V9a3 3 0 0 1 3-3h15", "M7 22l-4-4 4-4", "M21 13v2a3 3 0 0 1-3 3H3"],
  bilan: ["M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z", "M8 3v4", "M16 3v4", "M3 11h18",
    "M9 16l2 2 4-4"],
  budget: [CIRCLE, "M12 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8z", "M12 12h.01"],
  transactions: ["M8 6h13", "M8 12h13", "M8 18h13", "M3 6h.01", "M3 12h.01", "M3 18h.01"],
  categories: ["M20.6 13.4l-7.2 7.2a2 2 0 0 1-2.8 0L3 13V3h10l7.6 7.6a2 2 0 0 1 0 2.8z", "M7.5 7.5h.01"],
  courses: ["M2 3h3l2.7 12.4a2 2 0 0 0 2 1.6h8.6a2 2 0 0 0 2-1.6L22 7H6", "M10 21h.01", "M18 21h.01"],
  a_classer: ["M22 12h-6l-2 3h-4l-2-3H2", "M5.5 5h13L22 12v6a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-6z"],
  epargne: ["M19 7V5a2 2 0 0 0-2-2H5a2 2 0 0 0 0 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5", "M17 14h.01"],
  fiscalite: ["M5 21V3l2.3 1.6L9.7 3 12 4.6 14.3 3l2.4 1.6L19 3v18l-2.3-1.6-2.4 1.6-2.3-1.6L9.7 21l-2.4-1.6z",
    "M9 9.5l2 2 4-4", "M9 15h6"],
  releves: ["M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z", "M14 2v6h6", "M8 13h8", "M8 17h5"],
  banque: ["M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7", "M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"],
  regles: ["M4 21v-7", "M4 10V3", "M12 21v-9", "M12 8V3", "M20 21v-5", "M20 12V3", "M1 14h6", "M9 8h6", "M17 16h6"],
  // Commandes
  logo: ["M4 20V13", "M10 20V8", "M16 20v-9", "M4 8l6-5 6 4 5-4"],
  menu: ["M4 6h16", "M4 12h16", "M4 18h16"],
  eye: ["M1.5 12S5.5 4.5 12 4.5 22.5 12 22.5 12 18.5 19.5 12 19.5 1.5 12 1.5 12z",
    "M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z"],
  "eye-off": ["M10.6 4.6A10 10 0 0 1 12 4.5c6.5 0 10.5 7.5 10.5 7.5a18 18 0 0 1-2.4 3.4",
    "M6.3 6.3A17.6 17.6 0 0 0 1.5 12S5.5 19.5 12 19.5a10 10 0 0 0 5.7-1.8", "M9.9 9.9a3 3 0 0 0 4.2 4.2", "M3 3l18 18"],
  upload: ["M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4", "M17 8l-5-5-5 5", "M12 3v12"],
  download: ["M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4", "M7 10l5 5 5-5", "M12 15V3"],
  logout: ["M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4", "M16 17l5-5-5-5", "M21 12H9"],
  previous: ["M15 18l-6-6 6-6"],
  next: ["M9 18l6-6-6-6"],
  down: ["M6 9l6 6 6-6"],
  close: ["M18 6L6 18", "M6 6l12 12"],
  month: ["M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z", "M8 3v4", "M16 3v4", "M3 11h18",
    "M8 16h8", "M13.5 13.5L16 16l-2.5 2.5"],
  search: ["M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z", "M21 21l-4.3-4.3"],
};

/** Icône décorative ; un nom inconnu (onglet ajouté sans icône) donne un simple rond. */
export function icon(name) {
  return svgEl("svg", { class: "icon", viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" },
    (PATHS[name] || [CIRCLE]).map((d) => svgEl("path", { d })));
}

/** Remplit les emplacements `<span data-icon="nom">` de la page. */
export function fillIcons(root = document) {
  for (const slot of root.querySelectorAll("[data-icon]")) slot.replaceChildren(icon(slot.dataset.icon));
}
