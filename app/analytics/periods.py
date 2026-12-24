import calendar
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class Period:
    start: date
    end: date  # bornes incluses


def previous_period(p: Period) -> Period:
    """Période de même durée située juste avant `p` : en mois si elle est faite de mois entiers, sinon en jours.

    Avril comparé aux 30 jours d'avant commencerait le 2 mars : un loyer débité le 1er passerait pour une hausse.
    Bornée à l'an 1 ; une période qui y commence n'a pas de précédente et ne renvoie que ce premier jour."""
    if p.start == date.min:
        return Period(date.min, date.min)
    prev_end = p.start - timedelta(days=1)
    if p.start.day == 1 and p.end.day == calendar.monthrange(p.end.year, p.end.month)[1]:
        first = p.start.year * 12 + p.start.month - 1               # mois comptés depuis l'an 0
        first = max(2 * first - (p.end.year * 12 + p.end.month), 12)
        return Period(date(first // 12, first % 12 + 1, 1), prev_end)
    return Period(date.fromordinal(max(2 * p.start.toordinal() - p.end.toordinal() - 1, 1)), prev_end)


def month_keys(p: Period) -> list[str]:
    """Tous les mois 'YYYY-MM' qui intersectent la période."""
    keys = []
    y, m = p.start.year, p.start.month
    while (y, m) <= (p.end.year, p.end.month):
        keys.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return keys


def clip_month(p: Period, key: str) -> Period:
    """Intersection du mois `key` avec la période."""
    y, m = int(key[:4]), int(key[5:])
    first = date(y, m, 1)
    nxt = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    return Period(max(first, p.start), min(nxt - timedelta(days=1), p.end))
