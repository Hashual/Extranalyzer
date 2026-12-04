"""Sonde en lecture seule de l'API Trade Republic, à lancer à la main : `python -m app.sources.traderepublic.probe`.

Elle demande le téléphone et le PIN, attend la confirmation sur le téléphone, puis interroge quelques abonnements et
n'imprime que la FORME des réponses (noms de clés, types, longueurs de listes) : jamais une valeur. La sortie peut donc
être collée telle quelle. Seules exceptions : codes HTTP, codes d'erreur Trade Republic, statuts de processus de
connexion en majuscules, noms et durées des cookies (jamais leur valeur).
"""
import getpass
import json
import re
import sys
import time
from typing import Callable

from .client import (BASE_URL, LOGIN_TIMEOUT_S, PREFERRED_VENUE, AuthClient, HttpTransport, Session, Stream, SESSION_COOKIE, TRError,
                     WsConnector, urllib_http, websockets_connector)

POLL_EVERY_S = 2
WRAPPER_KEYS = ("default", "tax_wrapper_fr")     # enveloppes des claims : compte principal, PEA
PEA_WRAPPER = "tax_wrapper_fr"
CTO_WRAPPER = "default"
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
IBAN_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{10,30}$")
CODE_RE = re.compile(r"^[A-Z0-9_]{3,60}$")
STATUS_RE = re.compile(r"^[A-Z_]{3,40}$")
ACCOUNT_NO_RE = re.compile(r"^\d{4,}$")
RETRY_CODES = ("FORBIDDEN", "TIMEOUT")
CATEGORY_RE = re.compile(r"^[A-Za-z_]{2,40}$")
ENUM_RE = re.compile(r"^[A-Z_]{2,40}$")
VENUE_RE = re.compile(r"^[A-Z0-9]{2,8}$")
PAUSE_RE = re.compile(r"^(\d+(?:\.\d+)?)([smh])$")
DEFAULT_PAUSES = (600.0, 3600.0, 10800.0, 28800.0)     # 10 min, 1 h, 3 h, 8 h
OVERSHOOT_S = 300                                      # écart toléré entre pause prévue et pause réelle



def _safe_code(code: str) -> str:
    """Code d'erreur Trade Republic, imprimé seulement s'il a la forme d'un code (jamais un texte libre)."""
    return code if CODE_RE.match(code or "") else ("<code>" if code else "-")


def _is_identifier_key(key: str) -> bool:
    return sum(c.isdigit() for c in key) >= 4 or bool(ISIN_RE.match(key) or IBAN_RE.match(key))


def _key(key: object) -> str:
    text = str(key)
    return "<id>" if _is_identifier_key(text) else text


def describe_shape(value: object, depth: int = 3) -> str:
    """Structure seulement : types, noms de clés (masqués s'ils ressemblent à un identifiant), tailles. Jamais une valeur."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, dict):
        if depth <= 0:
            return f"dict[{len(value)}]"
        return "{" + ", ".join(f"{_key(k)}: {describe_shape(v, depth - 1)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        if depth <= 0 or not value:
            return f"list[{len(value)}]"
        return f"list[{len(value)}] of {describe_shape(value[0], depth - 1)}"
    return type(value).__name__


class _Recorder:
    """Enveloppe le transport HTTP : retient nom et durée des cookies reçus, et les statuts bruts de connexion."""

    def __init__(self, http: HttpTransport):
        self._http = http
        self.cookies: dict[str, str] = {}
        self.process_statuses: list[str] = []

    def __call__(self, method, url, headers, body):
        status, response_headers, raw = self._http(method, url, headers, body)
        for name, value in response_headers:
            if name.lower() == "set-cookie":
                self._record_cookie(value)
        if method == "GET" and "/login/processes/" in url and 200 <= status < 300:
            try:
                token = json.loads(raw).get("status")
            except (ValueError, AttributeError):
                token = None
            if isinstance(token, str) and STATUS_RE.match(token):
                self.process_statuses.append(token)
        return status, response_headers, raw

    def _record_cookie(self, header: str) -> None:
        pair, *attributes = header.split(";")
        name = pair.partition("=")[0].strip()
        if not name:
            return
        found = []
        for attribute in attributes:
            attr, _, val = attribute.strip().partition("=")
            if attr.lower() in ("max-age", "expires") and len(val) <= 40:
                found.append(f"{'Max-Age' if attr.lower() == 'max-age' else 'Expires'}={val.strip()}")
        self.cookies[_key(name)] = ", ".join(found) or "cookie de session (aucune durée)"


def _find_keys(node: object, wanted: tuple[str, ...], path: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], object]]:
    """Chemins (clés masquées) et sous-arbres des clés recherchées, n'importe où dans l'arbre."""
    found = []
    if isinstance(node, dict):
        for key, child in node.items():
            here = path + (_key(key),)
            if key in wanted:
                found.append((here, child))
            found.extend(_find_keys(child, wanted, here))
    elif isinstance(node, list):
        for child in node:
            found.extend(_find_keys(child, wanted, path))
    return found


def _account_number(node: object) -> str | None:
    """Premier numéro (chaîne de chiffres) trouvé sous un nœud, en valeur d'abord puis en clé. Jamais imprimé."""
    if isinstance(node, str):
        return node if ACCOUNT_NO_RE.match(node) else None
    if isinstance(node, dict):
        for child in node.values():
            found = _account_number(child)
            if found:
                return found
        return next((k for k in node if isinstance(k, str) and ACCOUNT_NO_RE.match(k)), None)
    if isinstance(node, list):
        for child in node:
            found = _account_number(child)
            if found:
                return found
    return None


def _categories(answer: object) -> list[dict]:
    """Catégories `{categoryType, positions: [...]}` d'une réponse `compactPortfolioByType`."""
    cats = answer.get("categories") if isinstance(answer, dict) else None
    return [c for c in cats if isinstance(c, dict)] if isinstance(cats, list) else []


def _all_positions(answer: object) -> list:
    found = [p for cat in _categories(answer)
             for p in (cat.get("positions") if isinstance(cat.get("positions"), list) else [])]
    if found or _categories(answer):
        return found
    if isinstance(answer, dict) and isinstance(answer.get("positions"), list):
        return answer["positions"]
    return []


def _first_isin(positions: list) -> str | None:
    if positions and isinstance(positions[0], dict):
        for key in ("isin", "instrumentId", "id"):
            value = positions[0].get(key)
            if isinstance(value, str) and ISIN_RE.match(value):
                return value
    return None


def _label(value: object, pattern: re.Pattern, placeholder: str) -> str:
    return value if isinstance(value, str) and pattern.match(value) else placeholder


def _lifetime(claims: dict) -> str:
    iat, exp = claims.get("iat"), claims.get("exp")
    if all(isinstance(v, int) and not isinstance(v, bool) for v in (iat, exp)):
        return f"{exp - iat} s ({(exp - iat) / 3600:.2f} h)"
    return "indisponible (iat/exp absents)"


def _dicts_with(node: object, key: str) -> list[dict]:
    found = []
    if isinstance(node, dict):
        if key in node or "productType" in node:
            found.append(node)
        for child in node.values():
            found.extend(_dicts_with(child, key))
    elif isinstance(node, list):
        for child in node:
            found.extend(_dicts_with(child, key))
    return found


def _first_exchange(instrument: object) -> str | None:
    for _, node in _find_keys(instrument, ("exchangeIds", "exchanges")):
        for item in node if isinstance(node, list) else []:
            if isinstance(item, str) and item:
                return item
            if isinstance(item, dict):
                for key in ("exchangeId", "slug", "id", "name"):
                    if isinstance(item.get(key), str) and item[key]:
                        return item[key]
    return None


def _parse_pauses(text: str) -> tuple[float, ...]:
    """« 10m,1h,3h » -> secondes ; ValueError si une valeur est invalide."""
    pauses = []
    for item in text.split(","):
        match = PAUSE_RE.match(item.strip())
        if not match:
            raise ValueError("durée invalide")
        pauses.append(float(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2)])
    return tuple(pauses)


def _parse_args(argv: list[str]) -> tuple[bool, tuple[float, ...]]:
    duration, pauses, i = False, DEFAULT_PAUSES, 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--duree":
            duration = True
        elif arg == "--pauses" or arg.startswith("--pauses="):
            if arg == "--pauses":
                i += 1
                if i >= len(argv):
                    raise ValueError("--pauses attend une liste, par exemple 10m,1h,3h,8h")
                value = argv[i]
            else:
                value = arg.partition("=")[2]
            try:
                pauses = _parse_pauses(value)
            except ValueError:
                raise ValueError("--pauses : durées attendues sous la forme 10m,1h,3h,8h (unités s, m ou h)") from None
        else:
            raise ValueError(f"argument inconnu : {arg[:30]}")
        i += 1
    return duration, pauses


def _fmt_duration(seconds: float) -> str:
    total = int(round(seconds))
    return f"{total // 3600} h {total % 3600 // 60:02d} min {total % 60:02d} s"


def main(argv: list[str] | None = None, *, input_fn: Callable[[str], str] = input,
         getpass_fn: Callable[[str], str] = getpass.getpass, http: HttpTransport = urllib_http,
         connector: WsConnector = websockets_connector, out=sys.stdout, sleep: Callable[[float], None] = time.sleep,
         now: Callable[[], float] = time.time) -> int:
    def say(text: str = "") -> None:
        print(text, file=out, flush=True)

    def run(name: str, action: Callable[[], object]) -> tuple[object | None, str]:
        """Essai isolé : (résultat, « » si réussi, sinon le code d'erreur). Ne dit que le type et le code, jamais le contenu."""
        try:
            return action(), ""
        except TRError as exc:
            say(f"[{name}] échec : {type(exc).__name__} code={_safe_code(exc.code)} HTTP={exc.status}")
            return None, _safe_code(exc.code) if exc.code else "ERROR"
        except Exception as exc:    # noqa: BLE001 - la sonde continue quoi qu'il arrive
            say(f"[{name}] échec : {type(exc).__name__}")
            return None, type(exc).__name__

    def show_cookies() -> None:
        for name, duration in recorder.cookies.items():
            say(f"  cookie {name} : {duration}")

    try:
        measure, pauses = _parse_args(list(sys.argv[1:] if argv is None else argv))
    except ValueError as exc:
        say(f"Erreur : {exc}")
        return 2
    say("Cette sonde n'imprime aucune donnée personnelle (ni téléphone, PIN, cookie, numéro de compte, ISIN ou montant) : "
        "seulement la structure des réponses. Sa sortie peut être collée telle quelle.")
    phone = input_fn("Numéro de téléphone Trade Republic (format international) : ").strip()
    pin = getpass_fn("PIN Trade Republic : ").strip()

    recorder = _Recorder(http)
    client = AuthClient(recorder)
    current: list[Session] = []      # dernière session valide (mesure de durée)

    def measure_lifetime() -> int:
        say("Mesure de la durée du renouvellement : gardez le PC éveillé et cette fenêtre ouverte "
            f"(environ {_fmt_duration(sum(pauses))} au total). Ctrl+C pour arrêter et obtenir le résumé.")
        longest_ok = first_failed = None      # durées réelles
        try:
            for index, plan in enumerate(pauses, 1):
                start = now()
                say(f"[{time.strftime('%H:%M:%S', time.localtime(start))}] pause {index}/{len(pauses)} : "
                    f"{_fmt_duration(plan)} prévue, sans autre appel")
                sleep(plan)
                real = now() - start
                say(f"[{time.strftime('%H:%M:%S', time.localtime(now()))}] pause réelle : {_fmt_duration(real)}")
                if real > plan + OVERSHOOT_S:
                    say("ATTENTION : la pause réelle dépasse la pause prévue de plus de 5 min "
                        "(le PC s'est peut-être mis en veille : mesure faussée).")
                before = current[0]
                refreshed, error = run("renouvellement", lambda: client.refresh(before))
                if refreshed is None:
                    say(f"renouvellement après {_fmt_duration(real)} : échec ({error})")
                    first_failed = real
                    break
                current[0] = refreshed
                longest_ok = real if longest_ok is None else max(longest_ok, real)
                say(f"renouvellement après {_fmt_duration(real)} : ok ; durée de la session : {_lifetime(refreshed.claims())}")
                say(f"  tr_refresh modifié : {before.cookies.get('tr_refresh') != refreshed.cookies.get('tr_refresh')} ;"
                    f" tr_session modifié : {before.cookies.get(SESSION_COOKIE) != refreshed.cookies.get(SESSION_COOKIE)}")

                def check() -> bool:
                    with Stream.open(connector, refreshed) as stream:
                        stream.request({"type": "accountPairs"})
                    return True
                ok, _ = run("accountPairs", check)
                say("  session renouvelée utilisable : " + ("ok" if ok else "non (voir l'erreur ci-dessus)"))
        except KeyboardInterrupt:
            say("Interrompu par l'utilisateur.")
        say("Résumé : plus longue pause suivie d'un renouvellement réussi : "
            + (_fmt_duration(longest_ok) if longest_ok is not None else "aucune")
            + " ; première pause en échec : " + (_fmt_duration(first_failed) if first_failed is not None else "aucune") + ".")
        return 0
    try:
        process_id = client.start_login(phone, pin)
    except TRError as exc:
        say(f"Connexion refusée : {type(exc).__name__} code={_safe_code(exc.code)} HTTP={exc.status}")
        return 1
    say("Confirmez la connexion dans l'application Trade Republic sur votre téléphone…")

    session: Session | None = None
    last, seen, waited, code_sent = "", 0, 0, False
    while session is None:
        try:
            status, session = client.poll(process_id)
        except TRError as exc:
            say(f"Interrogation du processus : {type(exc).__name__} code={_safe_code(exc.code)} HTTP={exc.status}")
            return 1
        for token in recorder.process_statuses[seen:]:
            say(f"  statut brut reçu : {token}")
        seen = len(recorder.process_statuses)
        if status != last:
            say(f"Statut de connexion : {status}")
            last = status
        if status == "failed":
            return 1
        if status == "authenticator_required" and not code_sent:
            code = input_fn("Code de l'application d'authentification : ").strip()
            try:
                client.send_code(process_id, code)
            except TRError as exc:
                say(f"Code refusé : {type(exc).__name__} code={_safe_code(exc.code)} HTTP={exc.status}")
                return 1
            code_sent = True
        if session is None:
            if waited >= LOGIN_TIMEOUT_S:
                say(f"Aucune confirmation au bout de {LOGIN_TIMEOUT_S} s.")
                return 1
            sleep(POLL_EVERY_S)
            waited += POLL_EVERY_S

    say("Connexion confirmée.")
    current.append(session)
    if measure:
        return measure_lifetime()
    say("Cookies reçus (nom et durée, jamais la valeur) :")
    show_cookies()

    accounts, cash_accounts = {}, {}      # enveloppe -> numéro de compte-titres / espèces (jamais imprimés)

    def inspect_claims() -> None:
        claims = session.claims()
        say(f"Forme des claims : {describe_shape(claims, depth=5)}")
        say(f"Durée de la session : {_lifetime(claims)}")
        wrappers = _find_keys(claims, WRAPPER_KEYS)
        say("Enveloppes trouvées dans les claims : " + (", ".join("/".join(path) for path, _ in wrappers) or "aucune"))
        for path, node in wrappers:
            sec = _account_number(node.get("sec")) if isinstance(node, dict) and "sec" in node else _account_number(node)
            cash = _account_number(node.get("cash")) if isinstance(node, dict) else None
            say(f"  {path[-1]} : compte-titres {'trouvé' if sec else 'introuvable'}, "
                f"compte espèces {'trouvé' if cash else 'introuvable'}")
            if sec and path[-1] not in accounts:
                accounts[path[-1]] = sec
            if cash and path[-1] not in cash_accounts:
                cash_accounts[path[-1]] = cash
    run("claims", inspect_claims)

    refreshed, error = run("renouvellement", lambda: client.refresh(session))
    say(f"Renouvellement immédiat : {'ok' if refreshed is not None else 'échec (' + error + ')'}")
    if refreshed is not None:
        session = refreshed
        show_cookies()
        say(f"Durée de la session après renouvellement : {_lifetime(session.claims())}")

    def account_call() -> None:
        status, _, raw = recorder("GET", BASE_URL + "/api/v2/auth/account", client._headers(session.cookies, False), None)
        try:
            shape = describe_shape(json.loads(raw))
        except ValueError:
            shape = "corps non JSON"
        say(f"[GET /api/v2/auth/account] HTTP {status} : {shape}")
    run("GET /api/v2/auth/account", account_call)

    stream, _ = run("ouverture du flux", lambda: Stream.open(connector, session))
    if stream is None:
        return 0
    try:
        def ask(name: str, payload: dict, depth: int = 3) -> tuple[dict | list | None, str]:
            answer, error = run(name, lambda: stream.request(payload))
            if answer is not None:
                say(f"[{name}] {describe_shape(answer, depth)}")
            return answer, error

        pairs, _ = ask("accountPairs", {"type": "accountPairs"}, depth=4)
        if pairs is not None:
            for entry in _dicts_with(pairs, "securitiesAccountNumber"):
                sec = entry.get("securitiesAccountNumber")
                say("  compte : productType={} accountAccessType={} status={} ; numéro = PEA : {} ; numéro = CTO : {}".format(
                    _label(entry.get("productType"), ENUM_RE, "<valeur>"),
                    _label(entry.get("accountAccessType"), ENUM_RE, "<valeur>"),
                    _label(entry.get("status"), ENUM_RE, "<valeur>"),
                    isinstance(sec, str) and sec == accounts.get(PEA_WRAPPER),
                    isinstance(sec, str) and sec == accounts.get(CTO_WRAPPER)))
        isin = None
        for wrapper, number in accounts.items():
            answer, _ = ask(f"compactPortfolioByType ({wrapper})",
                            {"type": "compactPortfolioByType", "secAccNo": number}, depth=2)
            if answer is None:
                continue
            categories, positions = _categories(answer), _all_positions(answer)
            say(f"  catégories ({wrapper}) : {len(categories)} ; types : "
                + (", ".join(_label(c.get("categoryType"), CATEGORY_RE, "<type>") for c in categories) or "aucun"))
            say(f"  positions ({wrapper}) : {len(positions)}")
            if positions:
                say(f"  forme de la première position ({wrapper}) : {describe_shape(positions[0], depth=4)}")
                isin = isin or _first_isin(positions)
        if isin is None:
            say("Aucun ISIN exploitable dans la première position : abonnements instrument et ticker non essayés.")
        else:
            instrument, _ = ask("instrument", {"type": "instrument", "id": isin}, depth=4)
            ticker, error = ask("ticker (place préférée)", {"type": "ticker", "id": f"{isin}.{PREFERRED_VENUE}"}, depth=4)
            if ticker is not None:
                say(f"  place qui répond : {_label(PREFERRED_VENUE, VENUE_RE, '<place>')}")
            exchange = _first_exchange(instrument) if instrument is not None else None
            if ticker is None and error in RETRY_CODES and exchange and exchange != PREFERRED_VENUE:
                ticker, _ = ask("ticker (première place de l'instrument)",
                                {"type": "ticker", "id": f"{isin}.{exchange}"}, depth=4)
                if ticker is not None:
                    say(f"  place qui répond : {_label(exchange, VENUE_RE, '<place>')}")

        def cash(name: str, payload: dict) -> None:
            answer, _ = ask(name, payload, depth=4)
            entries = answer if isinstance(answer, list) else [answer] if isinstance(answer, dict) else []
            for i, entry in enumerate(entries):
                number = entry.get("accountNumber") if isinstance(entry, dict) else None
                say(f"  entrée {i} : compte espèces PEA : {isinstance(number, str) and number == cash_accounts.get(PEA_WRAPPER)}"
                    f" ; compte espèces CTO : {isinstance(number, str) and number == cash_accounts.get(CTO_WRAPPER)}")
        cash("availableCash (sans compte)", {"type": "availableCash"})
        if PEA_WRAPPER in accounts:
            cash("availableCash (PEA)", {"type": "availableCash", "secAccNo": accounts[PEA_WRAPPER]})
        else:
            say("availableCash (PEA) non essayé : compte du PEA introuvable dans les claims.")
    finally:
        stream.close()
    say("Fin de la sonde.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
