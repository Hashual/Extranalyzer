"""Contrôles statiques de l'interface (app/web) : il n'y a pas de compilation pour repérer un import cassé, une fonction
absente des téléphones visés ou une écriture que la politique de sécurité (CSP) refuse."""
import re
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "app" / "web"
SCRIPTS = sorted(p for p in WEB.rglob("*.js") if "vendor" not in p.parts)
STYLES = sorted(WEB.rglob("*.css"))
PAGES = sorted(WEB.rglob("*.html"))

# Le menu et les feuilles reposent sur `popover` (iOS 17.0) : rien de plus récent sans solution de repli.
TOO_RECENT = {
    "Promise.withResolvers": "iOS 17.4",
    "Object.groupBy": "iOS 17.4",
    "Map.groupBy": "iOS 17.4",
    "Promise.try": "iOS 18.2",
    "light-dark(": "iOS 17.5",
}


def name(path: Path) -> str:
    return path.relative_to(WEB).as_posix()


def exports(source: str) -> set[str]:
    found = set(re.findall(r"^export (?:async )?(?:function\*?|const|let|class) (\w+)", source, re.M))
    for group in re.findall(r"^export \{([^}]*)\}", source, re.M):
        found |= {part.split(" as ")[-1].strip() for part in group.split(",") if part.strip()}
    return found


@pytest.mark.parametrize("path", SCRIPTS, ids=name)
def test_named_imports_exist(path):
    source = path.read_text(encoding="utf-8")
    for names, target in re.findall(r"^import \{([^}]*)\} from \"([^\"]+)\";", source, re.M):
        module = (path.parent / target).resolve()
        assert module.is_file(), f"{target} introuvable"
        wanted = {part.split(" as ")[0].strip() for part in names.split(",") if part.strip()}
        assert wanted <= exports(module.read_text(encoding="utf-8")), f"absent de {target}"


@pytest.mark.parametrize("path", SCRIPTS, ids=name)
def test_imported_names_are_used(path):
    """Un import oublié après une modification est le signe d'un code mort, ou d'un appel resté sur l'ancien nom."""
    source = path.read_text(encoding="utf-8")
    body = re.sub(r"^import [^;]*;", "", source, flags=re.M)
    for names in re.findall(r"^import \{([^}]*)\} from", source, re.M):
        for part in filter(str.strip, names.split(",")):
            local = part.split(" as ")[-1].strip()
            assert re.search(rf"\b{re.escape(local)}\b", body), f"{local} importé pour rien"


@pytest.mark.parametrize("path", SCRIPTS + STYLES, ids=name)
def test_no_browser_feature_newer_than_popover(path):
    source = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.S)
    source = re.sub(r"(?<!:)//.*", "", source)
    assert {f: since for f, since in TOO_RECENT.items() if f in source} == {}


@pytest.mark.parametrize("path", SCRIPTS + PAGES, ids=name)
def test_nothing_the_content_security_policy_refuses(path):
    """`default-src 'self'` : ni attribut style, ni gestionnaire en ligne, ni script dans la page."""
    source = path.read_text(encoding="utf-8")
    assert not re.search(r"\sstyle=\"|\son(?:click|change|input|load|submit)=\"|javascript:", source)
    assert "cssText" not in source and 'setAttribute("style"' not in source
    if path.suffix == ".html":
        assert all("src=" in tag for tag in re.findall(r"<script[^>]*>", source))


def test_page_elements_used_by_the_shell_exist():
    """`$("x")` d'app.js désigne un élément de la page : un identifiant renommé d'un seul côté casse le démarrage."""
    page = (WEB / "index.html").read_text(encoding="utf-8")
    ids = set(re.findall(r'\bid="([^"]+)"', page))
    script = (WEB / "app.js").read_text(encoding="utf-8")
    assert set(re.findall(r'\$\("([\w-]+)"\)', script)) <= ids


def test_every_custom_property_is_defined():
    """Une couleur ou un espacement mal orthographié s'efface sans erreur : la règle entière devient sans effet."""
    css = "\n".join(p.read_text(encoding="utf-8") for p in STYLES)
    scripts = "\n".join(p.read_text(encoding="utf-8") for p in SCRIPTS)
    defined = set(re.findall(r"(--[\w-]+)\s*:", css)) | set(re.findall(r"[\"'](--[\w-]+)[\"']", scripts))
    prefixes = tuple(re.findall(r"`(--[\w-]+)\$\{", scripts)) or ("\0",)          # `--nom-${côté}`
    used = set(re.findall(r"var\((--[\w-]+)\s*\)", css))          # sans valeur de repli
    assert {v for v in used - defined if not v.startswith(prefixes)} == set()


def test_every_tab_has_its_client_module():
    """Un onglet actif sans module client laisserait une page vide ; un module sans onglet ne serait jamais chargé."""
    from app.tabs import ENABLED_TABS
    modules = {path.stem for path in (WEB / "tabs").glob("*.js")
               if re.search(r"^export (?:async )?function render\b", path.read_text(encoding="utf-8"), re.M)
               and re.search(rf'^export const id = "{path.stem}";', path.read_text(encoding="utf-8"), re.M)}
    assert modules == set(ENABLED_TABS)


def test_series_and_savings_keep_the_same_colours_everywhere():
    """Épargne, dépenses et revenus viennent de KIND_COLORS ; le serveur suit l'ordre de CATEGORY_COLORS."""
    from app.analytics.flows import CATEGORY_SLOTS
    charts = (WEB / "charts.js").read_text(encoding="utf-8")
    colours = re.search(r"export const CATEGORY_COLORS = \[(.*?)\]", charts).group(1)
    assert [int(slot) for slot in colours.split(",")] == list(CATEGORY_SLOTS)


def test_an_old_cached_page_is_replaced_not_left_blank():
    """La page d'accueil des versions sans #boot reste en cache après la mise à jour : le démarrage doit s'en apercevoir
    avant de chercher le moindre élément, sinon l'écran reste vide."""
    script = (WEB / "app.js").read_text(encoding="utf-8")
    body = re.search(r"^function start\(\) \{\n(.*?)^\}\n", script, re.M | re.S)
    launched = script[body.end():]
    assert 'if ($("boot")) start();\nelse replaceOldPage();' in launched
    outside = script[:body.start()] + launched
    assert not re.search(r"^(?:\$\(|setup\w+\(|fillIcons\(|boot\()", outside, re.M)


def test_every_sheet_can_be_closed_without_touching_outside():
    """Sur iOS avant 18.3, toucher à côté d'un popover ne le ferme pas."""
    page = (WEB / "index.html").read_text(encoding="utf-8")
    sheets = re.findall(r'<\w+ id="([\w-]+)"[^>]*\spopover[\s>]', page)
    assert set(sheets) == {"menu", "period-panel", "privacy-menu"}
    for target in sheets:
        assert re.search(rf'<button[^>]*popovertarget="{target}"[^>]*popovertargetaction="hide"', page), target


def test_silent_alternative_text_has_a_fallback():
    """`content: "x" / ""` est ignoré avant Safari 17.4 et Firefox 128 : la forme simple doit précéder."""
    style = (WEB / "style.css").read_text(encoding="utf-8")
    found = re.findall(r'(content: ("[^"]*");\s*)?content: ("[^"]*") / "";', style)
    assert found and all(simple == value for _, simple, value in found)


def test_network_failures_are_told_in_french():
    script = (WEB / "api.js").read_text(encoding="utf-8")
    assert script.count("fetch(") == 1 and "le serveur ne répond pas" in script


def test_login_screen_keeps_no_amount():
    """Notifications et infobulle vivent hors de #app : elles survivraient à la déconnexion."""
    script = (WEB / "app.js").read_text(encoding="utf-8")
    login = re.search(r"^function showLogin\(\) \{\n(.*?)^\}\n", script, re.M | re.S).group(1)
    assert '$("toasts").replaceChildren()' in login and "hideTip()" in login
