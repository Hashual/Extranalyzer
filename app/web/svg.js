// Graphiques dessinés en SVG ou en HTML (ceux que Chart.js ne sait pas faire) : création d'éléments SVG et infobulle
// commune. Couleurs et tailles viennent des classes CSS ; les textes passent par des nœuds texte, jamais par du HTML.
import { el } from "./ui.js";

const NS = "http://www.w3.org/2000/svg";

/** Crée un élément SVG : svgEl("rect", { x: 0, class: "cell", on: { click: fn } }, ...enfants). */
export function svgEl(tag, attrs = {}, ...children) {
  const node = document.createElementNS(NS, tag);
  const { on, style, text, ...rest } = attrs;
  for (const [key, value] of Object.entries(rest)) {
    if (value !== null && value !== undefined && value !== false) node.setAttribute(key, String(value));
  }
  // Propriétés CSS (dont --personnalisées) par le CSSOM : la CSP refuse les attributs style écrits en HTML.
  for (const [key, value] of Object.entries(style || {})) node.style.setProperty(key, value);
  for (const [event, handler] of Object.entries(on || {})) node.addEventListener(event, handler);
  if (text !== undefined && text !== null) node.textContent = text;
  for (const child of children.flat()) if (child) node.append(child);
  return node;
}

let tip = null;
const marks = new WeakSet();

function tooltipNode() {
  if (!tip || !tip.isConnected) {
    tip = el("div", { className: "viz-tip", hidden: true, attrs: { role: "status", "aria-live": "off" } });
    document.body.append(tip);
    // Un défilement ou un changement d'onglet laisse l'infobulle orpheline : elle se ferme.
    window.addEventListener("scroll", hideTip, { passive: true, capture: true });
    window.addEventListener("hashchange", hideTip);
    // Au doigt, elle reste affichée une fois le doigt levé : toucher ailleurs la ferme.
    window.addEventListener("pointerdown", (event) => {
      if (!event.composedPath().some((node) => marks.has(node))) hideTip();
    }, { capture: true });
  }
  return tip;
}

export function hideTip() {
  if (tip) tip.hidden = true;
}

/** Affiche l'infobulle près de `target`, sans déborder de la fenêtre. `lines` : [titre, ...détails]. */
export function showTip(target, lines) {
  const node = tooltipNode();
  const [head, ...rest] = lines;
  node.replaceChildren(el("strong", { text: head }), ...rest.filter(Boolean).map((line) => el("span", { text: line })));
  node.hidden = false;
  const box = target.getBoundingClientRect();
  const margin = 8;
  const left = Math.min(Math.max(box.left + box.width / 2 - node.offsetWidth / 2, margin),
    window.innerWidth - node.offsetWidth - margin);
  const above = box.top - node.offsetHeight - margin;
  node.style.setProperty("--tip-left", `${Math.round(left)}px`);
  node.style.setProperty("--tip-top", `${Math.round(above >= margin ? above : box.bottom + margin)}px`);
}

/**
 * Rend une marque interrogeable à la souris, au doigt et au clavier : infobulle au survol et au focus, et nom
 * accessible repris des mêmes lignes. `lines` est une fonction, relue à chaque affichage (masquage des montants).
 */
export function withTip(node, lines) {
  node.addEventListener("pointerenter", () => showTip(node, lines()));
  node.addEventListener("pointerleave", (event) => { if (event.pointerType === "mouse") hideTip(); });
  marks.add(node);
  node.addEventListener("focus", () => { if (node.matches(":focus-visible")) showTip(node, lines()); });
  node.addEventListener("blur", hideTip);
  node.setAttribute("aria-label", lines().filter(Boolean).join(", "));
  return node;
}
