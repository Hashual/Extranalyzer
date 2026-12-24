// Graphiques Chart.js (global `Chart`, embarqué dans vendor/) : une instance par conteneur, détruite
// avant d'en créer une nouvelle ; les instances dont le canevas a quitté la page sont libérées.
// Les couleurs viennent des variables CSS, pour suivre le thème clair ou sombre.

const byHost = new WeakMap();
const live = new Set();

export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

const SERIES = 8;             // couleurs distinctes disponibles (--chart-1 … --chart-8)

/** `n` couleurs de série, dans l'ordre fixe de la palette ; au-delà de huit, le gris « Autres », jamais une reprise. */
export function palette(n) {
  return Array.from({ length: n }, (_, i) => cssVar(i < SERIES ? `--chart-${i + 1}` : "--chart-other"));
}

/** Couleur des montants par nature, la même dans toute l'application. */
export const KIND_COLORS = { income: "--chart-3", expense: "--chart-2", savings: "--chart-1" };

/**
 * Couleurs des catégories, de la plus dépensée de l'historique à la septième (les suivantes sont grises) : le bleu
 * reste à l'épargne, qui figure dans les mêmes graphiques. Même règle côté serveur (app/analytics/flows.py).
 */
export const CATEGORY_COLORS = [2, 3, 4, 5, 6, 7, 8].map((slot) => `--chart-${slot}`);

/** Hachures (canevas) : distingue « À classer » des catégories sans dépenser une couleur de la palette. */
export function hatch() {
  const tile = document.createElement("canvas");
  tile.width = tile.height = 6;
  const pen = tile.getContext("2d");
  pen.fillStyle = cssVar("--surface");
  pen.fillRect(0, 0, 6, 6);
  pen.strokeStyle = cssVar("--muted");
  pen.lineWidth = 1.5;
  for (const x of [-3, 3, 9]) {
    pen.beginPath();
    pen.moveTo(x - 3, 9);
    pen.lineTo(x + 9, -3);
    pen.stroke();
  }
  return pen.createPattern(tile, "repeat");
}

/** Réglages communs à tous les graphiques : couleurs du thème, grille discrète, légende et infobulle compactes. */
function applyTheme() {
  const d = Chart.defaults;
  d.color = cssVar("--muted");
  d.borderColor = cssVar("--border");
  d.font.family = getComputedStyle(document.body).fontFamily;
  d.font.size = 12;
  d.set("scales.category", { grid: { display: false }, ticks: { maxRotation: 0, autoSkipPadding: 6 } });
  d.set("scales.linear", { border: { display: false }, ticks: { maxTicksLimit: 6 } });
  d.set("datasets.bar", { maxBarThickness: 36, borderRadius: 3 });
  d.set("datasets.line", { borderWidth: 2, pointRadius: 2, pointHoverRadius: 5 });
  d.set("plugins.legend", { labels: { usePointStyle: true, pointStyle: "rectRounded", boxHeight: 8, padding: 12 } });
  d.set("plugins.tooltip", {
    backgroundColor: cssVar("--surface"), titleColor: cssVar("--text"), bodyColor: cssVar("--text"),
    footerColor: cssVar("--muted"), borderColor: cssVar("--border"), borderWidth: 1, padding: 10, cornerRadius: 8,
    usePointStyle: true, boxPadding: 4,
  });
}

function releaseDetached() {
  for (const chart of live) {
    if (!chart.canvas || !chart.canvas.isConnected) {
      chart.destroy();
      live.delete(chart);
    }
  }
}

/** Pointeur grossier (doigt) : une part de graphique ne s'ouvre pas au toucher, qui sert d'abord à lire l'infobulle. */
export const isTouch = () => window.matchMedia("(pointer: coarse)").matches;

/**
 * Crée le graphique `config` dans `host` (élément de taille fixée par le CSS, classe .chart). `label` le nomme pour les
 * lecteurs d'écran, sans montant (il ignorerait le masquage).
 */
export function mountChart(host, config, label = "Graphique") {
  releaseDetached();
  const previous = byHost.get(host);
  if (previous) {
    previous.destroy();
    live.delete(previous);
  }
  applyTheme();
  const canvas = document.createElement("canvas");
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", label);
  host.replaceChildren(canvas);
  const chart = new Chart(canvas, {
    ...config,
    options: { responsive: true, maintainAspectRatio: false, animation: false, ...config.options },
  });
  byHost.set(host, chart);
  live.add(chart);
  return chart;
}

/** Libellé de tooltip en euros. */
export function euroTooltip(format) {
  return { callbacks: { label: (item) => `${item.dataset.label || item.label} : ${format(item.raw)}` } };
}
