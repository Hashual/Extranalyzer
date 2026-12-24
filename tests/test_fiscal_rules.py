"""Fichier de règles fiscales : chaque information porte sa source et sa date, et un fichier incohérent est refusé."""
import re
from datetime import date, timedelta
from importlib import resources

import pytest

from app.fiscal import facts
from app.fiscal.rules import GROUPS, RulesError, freshness, latest, parse

FILES = sorted(f.name for f in resources.files("app.fiscal").iterdir() if f.name.endswith(".toml"))

MINIMAL = """
income_year = 2026
declared_in = 2027
recheck_from = 2027-04-01
old_after_days = 180
boxes_from = 2026

[sources.page]
title = "Page"
publisher = "Service-Public.gouv.fr"
url = "https://www.service-public.gouv.fr/x"
checked_on = 2026-12-24

[sources.autre]
title = "Autre"
publisher = "Service-Public.gouv.fr"
url = "https://www.service-public.gouv.fr/y"
checked_on = 2026-11-02

[[calendar]]
title = "Ouverture"
when = "avril 2027"
detail = "Jour non publié."
sources = ["page"]

[[topics]]
id = "fiche"
title = "Fiche"
applies = "pea"
group = "check"
summary = "Résumé."
sources = ["page", "autre"]
question = "Oui ou non ?"
options = [
  { value = "yes", label = "Oui", group = "declare", note = "À déclarer." },
  { value = "no", label = "Non", group = "nothing", note = "Rien." },
]
boxes = [{ code = "2TR", label = "Intérêts", source = "autre" }]
documents = [{ name = "IFU", where = "Banque", when = "février 2027" }]
"""


def test_every_yearly_file_is_valid_and_named_after_its_income_year():
    assert FILES and all(re.fullmatch(r"regles_\d{4}\.toml", name) for name in FILES)
    for name in FILES:
        text = resources.files("app.fiscal").joinpath(name).read_text(encoding="utf-8")
        assert parse(text).income_year == int(name[7:11])


def test_latest_file_is_used():
    assert latest().income_year == max(int(name[7:11]) for name in FILES)


def test_every_topic_says_where_it_comes_from_and_when_it_was_checked():
    rules = latest()
    for topic in rules.topics:
        assert topic.sources, topic.id
        assert topic.verified_on == min(s.checked_on for s in topic.sources)
        assert topic.applies in facts.PROBES, topic.id
        # Une règle affirmée sans réserve ne repose jamais sur le seul document d'une entreprise.
        assert any(s.official for s in topic.sources), topic.id
        assert all(box.source.official for box in topic.boxes), topic.id
    assert all(entry.sources for entry in rules.calendar)
    for source in rules.sources.values():
        assert source.url.startswith("https://") and source.checked_on >= date(2026, 12, 1)
        assert source.updated is None or source.updated <= source.checked_on


def test_boxes_look_like_form_boxes_and_links_are_safe():
    rules = latest()
    assert rules.boxes_from in (rules.income_year, rules.declared_in)
    for topic in rules.topics:
        assert all(re.fullmatch(r"[1-9][A-Z]{2}", box.code) for box in topic.boxes), topic.id
        assert all(doc.url is None or doc.url.startswith("https://") for doc in topic.documents), topic.id
        assert {o.group for o in topic.options} <= set(GROUPS)


def test_staking_is_never_presented_as_settled():
    """Aucune règle officielle propre au staking n'a été trouvée : ni case, ni réponse qui mène à « À déclarer »."""
    staking = next(t for t in latest().topics if t.id == "staking")
    assert staking.uncertain and not staking.boxes and staking.form is None
    assert "declare" not in {staking.group, *(o.group for o in staking.options)}


def test_topic_date_is_the_oldest_of_its_sources():
    assert parse(MINIMAL).topics[0].verified_on == date(2026, 11, 2)


@pytest.mark.parametrize("before, after, message", [
    ('sources = ["page", "autre"]', 'sources = ["page", "inconnue"]', "source inconnue"),
    ('sources = ["page", "autre"]', "sources = []", "sans source"),
    ('source = "autre" }', 'source = "absente" }', "source inconnue"),
    ('group = "check"', 'group = "ailleurs"', "groupe inconnu"),
    ('group = "nothing", note', 'group = "ailleurs", note', "groupe inconnu"),
    ('question = "Oui ou non ?"', "", "question"),
    ('value = "no"', 'value = "yes"', "réponse en double"),
    ("checked_on = 2026-11-02", "", "checked_on"),
    ('summary = "Résumé."', 'summary = "Résumé."\nresume = "faute de frappe"', "resume"),
    ('url = "https://www.service-public.gouv.fr/y"', 'url = "http://exemple.fr"', "https"),
    ('sources = ["page", "autre"]\nquestion', 'sources = ["page"]\nquestion', None),       # citée par la case : valide
    ("declared_in = 2027", "declared_in = 2030", "declared_in"),
])
def test_inconsistent_file_is_refused(before, after, message):
    text = MINIMAL.replace(before, after)
    assert text != MINIMAL
    if message is None:
        parse(text)
        return
    with pytest.raises(RulesError, match=message):
        parse(text)


def test_unused_source_and_duplicate_topic_are_refused():
    extra = '\n[sources.oubliee]\ntitle = "X"\npublisher = "X"\nurl = "https://x.fr"\nchecked_on = 2026-12-24\n'
    with pytest.raises(RulesError, match="oubliee"):
        parse(MINIMAL.replace("\n[[calendar]]", extra + "\n[[calendar]]"))
    topic = MINIMAL[MINIMAL.index("[[topics]]"):]
    with pytest.raises(RulesError, match="fiche en double"):
        parse(MINIMAL + "\n" + topic)


@pytest.mark.parametrize("today, expected", [
    (date(2026, 12, 25), "ok"),
    (date(2026, 11, 2) + timedelta(days=100), "ok"),
    (date(2027, 4, 1), "recheck"),                  # la déclaration ouvre : les formulaires ont pu changer
    (date(2027, 12, 31), "recheck"),
    (date(2028, 1, 1), "outdated"),                 # l'année de déclaration est passée
])
def test_freshness_by_date(today, expected):
    rules = parse(MINIMAL)
    assert freshness(rules, date(2026, 11, 2), today) == expected


def test_freshness_old_and_rechecked():
    rules = parse(MINIMAL)
    assert freshness(rules, date(2026, 9, 1), date(2027, 3, 31)) == "old"
    assert freshness(rules, date(2027, 4, 15), date(2027, 5, 1)) == "ok"          # relu depuis l'ouverture
    assert freshness(rules, date(2027, 4, 15), date(2028, 2, 1)) == "outdated"
