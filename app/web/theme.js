// Thème clair ou sombre, posé sur <html> avant le premier affichage. Script classique et bloquant, chargé dans l'en-tête
// (la CSP refuse les scripts en ligne) : sans lui, la page clignoterait en clair avant de passer en sombre.
// Le choix (« auto », « light », « dark ») reste dans le navigateur ; « auto » suit le réglage du système.
(() => {
  const KEY = "extranalyzer.theme";
  const CHOICES = ["auto", "light", "dark"];
  const system = window.matchMedia("(prefers-color-scheme: dark)");

  function saved() {
    try {
      const value = localStorage.getItem(KEY);
      return CHOICES.includes(value) ? value : "auto";
    } catch {
      return "auto";
    }
  }

  let choice = saved();

  function apply() {
    const theme = choice === "auto" ? (system.matches ? "dark" : "light") : choice;
    const root = document.documentElement;
    if (root.dataset.theme === theme) return;
    root.dataset.theme = theme;
    // Couleur de la barre du navigateur mobile, accordée à la barre de l'application.
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === "dark" ? "#1b2029" : "#ffffff";
    window.dispatchEvent(new Event("themechange"));
  }

  system.addEventListener("change", apply);
  window.addEventListener("storage", (event) => {
    if (event.key !== KEY) return;
    choice = saved();
    apply();
  });

  window.extranalyzerTheme = {
    get: () => choice,
    set(value) {
      if (!CHOICES.includes(value)) return;
      choice = value;
      try {
        localStorage.setItem(KEY, value);
      } catch {
        // stockage bloqué : le choix vaut pour cette page seulement
      }
      apply();
    },
  };
  apply();
})();
