"""Règles fiscales d'une année de revenus, lues dans `regles_<année>.toml` : fiches, cases, documents et sources datées.

Le chargement refuse un fichier incohérent (source absente ou oubliée, groupe inconnu, faute de frappe dans un champ) :
ce fichier se met à jour à la main chaque année, et une fiche sans source ni date ne doit pas pouvoir s'afficher."""
import tomllib
from dataclasses import dataclass, fields
from datetime import date
from functools import lru_cache
from importlib import resources

GROUPS = ("declare", "check", "expenses", "nothing")
FRESHNESS = ("ok", "old", "recheck", "outdated")            # du moins grave au plus grave


class RulesError(ValueError):
    pass


@dataclass(frozen=True)
class Source:
    id: str
    title: str
    publisher: str
    url: str
    checked_on: date                # jour où la page a été relue pour ce fichier
    updated: date | None = None     # mise à jour annoncée par la page
    official: bool = True


@dataclass(frozen=True)
class Box:
    code: str
    label: str
    source: Source


@dataclass(frozen=True)
class Document:
    name: str
    where: str
    when: str
    url: str | None = None


@dataclass(frozen=True)
class Option:
    value: str
    label: str
    group: str
    note: str


@dataclass(frozen=True)
class CalendarEntry:
    title: str
    when: str
    detail: str
    sources: tuple[Source, ...]

    @property
    def verified_on(self) -> date:
        return min(s.checked_on for s in self.sources)


@dataclass(frozen=True)
class Topic:
    id: str
    title: str
    applies: str                            # sonde de app.fiscal.facts
    group: str
    summary: str
    sources: tuple[Source, ...]
    form: str | None = None
    uncertain: str | None = None            # interprétation ou question non tranchée : affichée comme telle
    warning: str | None = None
    unknown: tuple[str, ...] = ()
    check: tuple[str, ...] = ()
    question: str | None = None
    options: tuple[Option, ...] = ()
    boxes: tuple[Box, ...] = ()
    documents: tuple[Document, ...] = ()
    patterns: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()

    @property
    def verified_on(self) -> date:
        """La plus ancienne vérification : une fiche n'est pas plus fraîche que sa source la moins récente."""
        return min(s.checked_on for s in self.sources)


@dataclass(frozen=True)
class Rules:
    income_year: int
    declared_in: int
    recheck_from: date
    old_after_days: int
    boxes_from: int
    sources: dict[str, Source]
    calendar: tuple[CalendarEntry, ...]
    topics: tuple[Topic, ...]


def _build(cls, data: dict, where: str):
    """Instance de `cls` ; un champ inconnu ou manquant est nommé (les fautes de frappe seraient sinon silencieuses)."""
    unknown = set(data) - {f.name for f in fields(cls)}
    if unknown:
        raise RulesError(f"{where} : champ inconnu {', '.join(sorted(unknown))}")
    try:
        return cls(**{key: tuple(value) if isinstance(value, list) else value for key, value in data.items()})
    except TypeError as exc:
        raise RulesError(f"{where} : {exc}") from None


def parse(text: str) -> Rules:
    data = tomllib.loads(text)
    sources = {key: _build(Source, {"id": key, **value}, f"source {key}") for key, value in data["sources"].items()}
    for source in sources.values():
        if not source.url.startswith("https://"):
            raise RulesError(f"source {source.id} : adresse https attendue")
    used: set[str] = set()

    def source_of(key: str, where: str) -> Source:
        if key not in sources:
            raise RulesError(f"{where} : source inconnue {key}")
        used.add(key)
        return sources[key]

    def sources_of(item: dict, where: str) -> list[Source]:
        if not item.get("sources"):
            raise RulesError(f"{where} : sans source")
        return [source_of(key, where) for key in item["sources"]]

    calendar = tuple(_build(CalendarEntry, {**item, "sources": sources_of(item, f"date {item['title']}")},
                            f"date {item['title']}") for item in data["calendar"])
    topics: dict[str, Topic] = {}
    for item in data["topics"]:
        where = f"fiche {item['id']}"
        if item["id"] in topics:
            raise RulesError(f"{where} : fiche en double")
        options = [_build(Option, o, where) for o in item.get("options", [])]
        if any(group not in GROUPS for group in (item["group"], *(o.group for o in options))):
            raise RulesError(f"{where} : groupe inconnu")
        if bool(options) != bool(item.get("question")):
            raise RulesError(f"{where} : question et réponses vont ensemble")
        if len({o.value for o in options}) != len(options):
            raise RulesError(f"{where} : réponse en double")
        boxes = [_build(Box, {**b, "source": source_of(b["source"], where)}, where) for b in item.get("boxes", [])]
        listed = sources_of(item, where)
        # La source d'une case compte aussi pour la date de la fiche, même si la liste l'a oubliée.
        listed += [s for s in dict.fromkeys(b.source for b in boxes) if s not in listed]
        topics[item["id"]] = _build(Topic, {
            **item, "sources": listed, "options": options, "boxes": boxes,
            "documents": [_build(Document, d, where) for d in item.get("documents", [])]}, where)
    if set(sources) - used:
        raise RulesError(f"source jamais citée : {', '.join(sorted(set(sources) - used))}")
    head = {key: value for key, value in data.items() if key not in ("sources", "calendar", "topics")}
    rules = _build(Rules, {**head, "sources": sources, "calendar": calendar, "topics": tuple(topics.values())}, "en-tête")
    if rules.declared_in != rules.income_year + 1:
        raise RulesError("declared_in : l'année qui suit celle des revenus est attendue")
    return rules


@lru_cache(maxsize=1)
def latest() -> Rules:
    """Règles de l'année de revenus la plus récente livrée avec l'application."""
    files = [f for f in resources.files("app.fiscal").iterdir() if f.name.startswith("regles_")]
    return parse(max(files, key=lambda f: f.name).read_text(encoding="utf-8"))


def freshness(rules: Rules, verified_on: date, today: date) -> str:
    """Confiance dans une information vérifiée le `verified_on` : voir FRESHNESS."""
    if today.year > rules.declared_in:
        return "outdated"
    if verified_on < rules.recheck_from <= today:
        return "recheck"
    return "old" if (today - verified_on).days > rules.old_after_days else "ok"
