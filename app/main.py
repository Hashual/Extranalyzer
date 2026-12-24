"""Assemble l'application web : authentification, onglets déclarés, dépôt, suppression et ré-analyse des
relevés.

Lancement : `uvicorn --factory app.main:get_app` (rien n'est construit à l'import du module).
"""
import imaplib
import ipaddress
import logging
import re
import sqlite3
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Annotated, TypeVar

from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app.analytics.totals import unclassified_count
from app.auth import SESSION_COOKIE, SESSION_MAX_AGE, RateLimiter, Sessions, load_or_create_secret, \
    verify_password
from app.classify.pipeline import on_new_transactions, reclassify
from app.classify.seed import is_fresh_install, load_seed
from app.config import Settings, load_settings, parse_hostname
from app.deps import get_conn
from app.importer.creditmutuel import CreditMutuelParser
from app.importer.service import ImportReport, delete_document, import_pdf, reanalyse_all, resolve_conflict
from app.model import ParseError
from app.receipts import PARSERS_RECEIPTS
from app.receipts.aisles import load_aisle_seed
from app.receipts.mailruntime import MailRuntime
from app.receipts.mailsync import MailSyncThread
from app.receipts.matching import match_receipts
from app.receipts.pending import PendingReader
from app.sources.enablebanking.client import Transport, urllib_transport
from app.sources.enablebanking.link import bank_status
from app.sources.enablebanking.runtime import BankRuntime
from app.sources.scheduler import Scheduler
from app.sources.kraken.runtime import KrakenRuntime
from app.sources.solana.runtime import SolanaRuntime
from app.sources.traderepublic.client import HttpTransport, WsConnector, urllib_http, websockets_connector
from app.sources.traderepublic.runtime import TradeRepublicRuntime
from app.store.db import connect, transactional
from app.tabs import ENABLED_TABS, load_tabs
from app.web_json import delete_report_to_json, mask_numbers, report_to_json

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent / "web"
PARSERS = [CreditMutuelParser()]
SAFE_METHODS = frozenset({"GET", "HEAD"})
CSRF_HEADER = "x-extranalyzer"
MULTIPART_OVERHEAD = 64 * 1024     # marge d'en-têtes multipart tolérée au-delà de la taille maximale
MAX_LOGIN_BYTES = 4096            # corps de /api/login, lu avant toute authentification
MAX_PASSWORD_LEN = 1024
MAX_JSON_BYTES = 1024 * 1024      # corps de toutes les autres routes : gardé entier en mémoire avant validation
LOGIN_WAIT_S = 2                  # attente du calcul de mot de passe en cours avant de répondre « occupé »
UPLOAD_PATHS = frozenset({"/api/upload", "/api/tabs/courses/upload"})     # dépôts : limite de taille des fichiers
# Suffixes qu'Internet ne peut pas attribuer : le nom vient du réseau local.
LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".home", ".internal", ".home.arpa")
SECURITY_HEADERS = {
    # form-action : les formulaires partent tous par fetch. Si le JavaScript ne se charge pas, un envoi direct par le
    # navigateur n'aboutirait à rien et, sans method="post", mettrait la saisie dans l'adresse.
    "Content-Security-Policy": "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                               "form-action 'none'",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

T = TypeVar("T")


class UnknownSection(LookupError):
    pass


class LoginBody(BaseModel):
    password: str = Field(max_length=MAX_PASSWORD_LEN)


class ResolveBody(BaseModel):
    accept: bool


def _safe_filename(name: str | None) -> str:
    base = re.split(r"[\\/]", name or "")[-1].strip()
    return base[:255] or "releve.pdf"


def _host_allowed(header: str | None, allowed: frozenset[str]) -> bool:
    """Faux pour un nom public inconnu. Une page hostile dont le nom de domaine se met à pointer vers l'appli (« DNS
    rebinding ») est de la même origine pour le navigateur : elle pourrait essayer des mots de passe. Il lui faut un
    nom public : adresses IP et noms du réseau local restent acceptés sans réglage."""
    if not header:                    # jamais le cas d'un navigateur
        return True
    host = parse_hostname(header)
    if host is None:
        return False
    if "." not in host or host.endswith(LOCAL_SUFFIXES) or host in allowed:
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _content_length(request: Request) -> int | None:
    try:
        return int(request.headers["content-length"])
    except (KeyError, ValueError):
        return None


def _init_storage(settings: Settings) -> None:
    """Au démarrage : crée les dossiers, ouvre la base (schéma, migrations), charge le seed puis repasse la
    chaîne de classement une fois (une base mise à jour, un seuil modifié ou un nouveau seed prennent effet sans
    attendre un import ; une passe stable n'écrit rien).

    Les catégories du seed sont complétées à chaque démarrage, sauf celles que l'utilisateur a supprimées ou
    renommées (mémorisées dans `seed_dismissed`) ; ses règles ne sont installées que sur une installation neuve
    (une règle supprimée ou modifiée par l'utilisateur ne revient pas).

    Tickets de caisse : seed des rayons (sans défaire les choix de l'utilisateur), puis rapprochement. Aucun PDF
    n'est lu ici : un ticket hostile empêcherait l'application de démarrer (voir PendingReader, dans `lifespan`).
    """
    (settings.data_dir / "pdfs").mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "receipts").mkdir(parents=True, exist_ok=True)
    conn = connect(settings.data_dir / "extranalyzer.db")
    try:
        with resources.as_file(resources.files("app.classify").joinpath("rules.seed.toml")) as seed:
            load_seed(conn, seed, with_rules=is_fresh_install(conn))
        reclassify(conn)
        with resources.as_file(resources.files("app.receipts").joinpath("aisles.seed.toml")) as seed:
            load_aisle_seed(conn, seed)
        match_receipts(conn)
        conn.commit()
    finally:
        conn.close()


def _meta(conn: sqlite3.Connection) -> dict:
    accounts = [{"id": i, "label": label, "kind": kind, "number_tail": number[-4:]}
                for i, label, kind, number in
                conn.execute("SELECT id, label, kind, number FROM accounts ORDER BY id")]
    rows = conn.execute("SELECT id, name, parent_id, kind FROM categories ORDER BY id").fetchall()
    parents = {i: parent_id for i, _, parent_id, _ in rows}
    roots = {i: {"id": i, "name": name, "kind": kind, "children": []}
             for i, name, parent_id, kind in rows if parent_id is None}
    for i, name, parent_id, _ in rows:
        if parent_id is None:
            continue
        root, seen = parent_id, {i}
        while parents.get(root) is not None and root not in seen:   # remonte jusqu'à la racine
            seen.add(root)
            root = parents[root]
        if root in roots:
            roots[root]["children"].append({"id": i, "name": name})
        else:
            log.warning("catégorie %s ignorée : aucune racine (parent absent ou cycle)", i)
    unclassified = unclassified_count(conn)
    low, high = conn.execute("SELECT MIN(op_date), MAX(op_date) FROM transactions").fetchone()
    return {"accounts": accounts, "categories": list(roots.values()), "unclassified_count": unclassified,
            "data_range": {"min": low, "max": high}, "bank": bank_status(conn, datetime.now(timezone.utc))}


def after_import(conn: sqlite3.Connection, ids: list[int]) -> None:
    """Après un import de relevé ou une synchro bancaire : classement des nouvelles opérations, puis
    rapprochement des tickets."""
    on_new_transactions(conn, ids)
    match_receipts(conn)


class MatchingMailSync(MailSyncThread):
    """Relève suivie du rapprochement des nouveaux tickets, dans sa propre transaction d'écriture.

    `run_once` sert aussi au bouton « Relever maintenant » : le verrou de passage de MailSyncThread
    garantit qu'un passage manuel et un passage de fond ne se chevauchent jamais."""

    def run_once(self) -> dict:
        result = super().run_once()
        self._write(transactional(match_receipts))
        return result


def create_app(settings: Settings, enabled_tabs: list[str] | None = None,
               bank_transport: Transport = urllib_transport,
               solana_transport: Transport = urllib_transport, kraken_transport: Transport = urllib_transport,
               traderepublic_http: HttpTransport = urllib_http, traderepublic_ws: WsConnector = websockets_connector,
               start_mail_thread: bool = True,
               mail_connect=imaplib.IMAP4_SSL) -> FastAPI:
    tabs = load_tabs(ENABLED_TABS if enabled_tabs is None else enabled_tabs)
    _init_storage(settings)
    db_path, pdf_dir = settings.data_dir / "extranalyzer.db", settings.data_dir / "pdfs"
    receipts_dir = settings.data_dir / "receipts"
    sessions = Sessions(load_or_create_secret(settings.data_dir / "secret.key"),
                        revoked_file=settings.data_dir / "sessions_revoked.json", tag=settings.session_tag)
    limiter = RateLimiter(limit=5, window=60)
    # Un seul calcul scrypt à la fois (16 Mo chacun) : la limite d'essais est par adresse, pas au total.
    login_slot = threading.BoundedSemaphore(1)
    write_lock = threading.Lock()      # une seule écriture lourde (import, conflit, ré-analyse) à la fois
    max_bytes = settings.max_upload_mb * 1024 * 1024

    def write(fn: Callable[[sqlite3.Connection], T]) -> T:
        with write_lock:
            conn = connect(db_path)
            try:
                return fn(conn)
            finally:
                conn.close()

    def read(fn: Callable[[sqlite3.Connection], T]) -> T:
        """Lecture sans le verrou d'écriture (récupération bancaire avant écriture)."""
        conn = connect(db_path)
        try:
            return fn(conn)
        finally:
            conn.close()

    bank = BankRuntime(settings.bank, read, write, after_import, transport=bank_transport)
    scheduler = (Scheduler(bank.scheduled_tick, settings.sync_hours * 3600)
                 if bank.configured and settings.sync_hours > 0 else None)
    solana = SolanaRuntime(settings.solana, read, write, transport=solana_transport,
                           key_file=settings.data_dir / "helius.key", base_url=settings.helius_url)
    # toujours planifiée : une clé peut être saisie plus tard dans l'interface (le tour ne fait rien sans clé)
    solana_scheduler = (Scheduler(solana.scheduled_tick, settings.sync_hours * 3600, name="synchro-solana")
                        if settings.sync_hours > 0 else None)
    kraken = KrakenRuntime(read, write, transport=kraken_transport, key_file=settings.data_dir / "kraken.key")
    kraken_scheduler = (Scheduler(kraken.scheduled_tick, settings.sync_hours * 3600, name="synchro-kraken")
                        if settings.sync_hours > 0 else None)
    traderepublic = TradeRepublicRuntime(read, write, http=traderepublic_http, connector=traderepublic_ws,
                                         session_file=settings.data_dir / "traderepublic.session")
    traderepublic_scheduler = (Scheduler(traderepublic.scheduled_tick, settings.sync_hours * 3600,
                                         name="synchro-traderepublic") if settings.sync_hours > 0 else None)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Gardée ouverte : sans aucune connexion, SQLite efface ses fichiers -wal et -shm, que la requête suivante recrée.
        # Disque plein, elle échouerait même pour lire. La lecture est ce qui les fait ouvrir.
        keeper = connect(db_path, check_same_thread=False)
        keeper.execute("SELECT 1 FROM categories LIMIT 1").fetchone()
        schedulers = [s for s in (scheduler, solana_scheduler, kraken_scheduler, traderepublic_scheduler)
                      if s is not None]
        for task in schedulers:
            task.start()
        pending = PendingReader(lambda fn: write(transactional(fn)), receipts_dir, PARSERS_RECEIPTS)
        pending.start()
        try:
            yield
        finally:
            for task in schedulers:
                task.stop()
            pending.stop(timeout=5)
            mail.stop()
            keeper.close()

    app = FastAPI(title="Extranalyzer", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.db_path = db_path

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Sans le champ `input` que FastAPI renvoie par défaut : il recopierait la saisie fautive (mot de passe,
        # clé API, secret) dans la réponse.
        detail = [{k: v for k, v in err.items() if k in ("type", "loc", "msg")} for err in exc.errors()]
        return JSONResponse({"detail": detail}, status_code=422)

    @app.exception_handler(OverflowError)
    async def out_of_range(request: Request, exc: OverflowError) -> JSONResponse:
        """Identifiant trop grand pour SQLite, dans n'importe quelle route. Tout autre dépassement est un défaut de
        calcul : il reste une erreur interne."""
        if "SQLite" not in str(exc):
            raise exc
        route = request.scope.get("endpoint")        # la fonction, et non l'adresse, qui contient la valeur
        log.warning("valeur hors limites refusée (%s.%s)", getattr(route, "__module__", "?"),
                    getattr(route, "__name__", "?"))
        return JSONResponse({"detail": "valeur hors limites"}, status_code=422)

    app.state.receipts_dir = receipts_dir
    app.state.write = write
    app.state.max_upload_bytes = max_bytes
    # Relève Gmail : identifiants du serveur, sinon ceux saisis dans l'onglet Connexions (data_dir/gmail.json).
    # Le fil de fond n'est démarré que sur demande (jamais dans les tests) ; une connexion depuis l'interface
    # le (re)démarre sans redémarrage de l'application.
    mail = MailRuntime(settings.mail,
                       lambda cfg, lock: MatchingMailSync(cfg, write, receipts_dir, PARSERS_RECEIPTS,
                                                          connect=mail_connect, lock=lock),
                       settings.data_dir / "gmail.json", labels=settings.mail_labels,
                       interval_min=settings.mail_interval_min, connect=mail_connect)
    if start_mail_thread:
        mail.start()
    app.state.mail = mail
    app.state.bank = bank
    app.state.solana = solana
    app.state.kraken = kraken
    app.state.traderepublic = traderepublic

    def size_guard(request: Request, path: str) -> JSONResponse | None:
        """Borne le corps avant sa lecture : FastAPI le garde entier en mémoire."""
        login, upload = path == "/api/login", path in UPLOAD_PATHS
        length = _content_length(request)
        # « Transfer-Encoding: chunked » l'emporte sur la taille annoncée, qui ne borne alors plus rien ; l'interface
        # annonce toujours la taille. Ailleurs qu'à la connexion et aux dépôts, pas de taille : pas de corps.
        if "transfer-encoding" in request.headers or (length is None and (login or upload)):
            return JSONResponse({"detail": "en-tête Content-Length requis"}, status_code=411)
        limit = MAX_LOGIN_BYTES if login else max_bytes + MULTIPART_OVERHEAD if upload else MAX_JSON_BYTES
        if length is not None and length > limit:
            detail = (f"fichier trop volumineux (maximum {settings.max_upload_mb} Mo)" if upload
                      else "requête trop volumineuse")
            return JSONResponse({"detail": detail}, status_code=413)
        return None

    def api_guard(request: Request, path: str) -> JSONResponse | None:
        """Refus éventuel d'une requête /api avant routage (CSRF, session, taille du corps)."""
        writes = request.method not in SAFE_METHODS
        if writes and request.headers.get(CSRF_HEADER) != "1":
            return JSONResponse({"detail": "en-tête X-Extranalyzer manquant"}, status_code=403)
        if not (path == "/api/login" and request.method == "POST") \
                and not sessions.valid(request.cookies.get(SESSION_COOKIE)):
            return JSONResponse({"detail": "authentification requise"}, status_code=401)
        return size_guard(request, path) if writes else None

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.scope["path"]          # celui du routage, sans passer par l'en-tête Host
        is_api = path == "/api" or path.startswith("/api/")
        if not _host_allowed(request.headers.get("host"), settings.allowed_hosts):
            response = JSONResponse({"detail": "nom d'hôte non autorisé : ajoutez-le à EXTRANALYZER_ALLOWED_HOSTS, "
                                               "ou ouvrez l'application par son adresse IP"}, status_code=421)
        else:
            response = api_guard(request, path) if is_api else None
        if response is None:
            try:
                response = await call_next(request)
            except Exception:      # ici plutôt que chez Starlette, dont la réponse n'aurait aucun de ces en-têtes
                log.exception("erreur non gérée (%s %r)", request.method, path)
                response = JSONResponse({"detail": "erreur interne du serveur"}, status_code=500)
        response.headers.update(SECURITY_HEADERS)
        # Pages et modules : redemandés à chaque chargement (304 pour un module inchangé). Après un déploiement, un
        # téléphone ne garde ni d'anciens modules JS face à un index.html neuf, ni l'inverse.
        response.headers["Cache-Control"] = "no-store" if is_api else "no-cache"
        return response

    api = APIRouter(prefix="/api")

    @api.post("/login")
    def login(body: LoginBody, request: Request, response: Response):
        ip = request.client.host if request.client else "inconnue"
        if not limiter.acquire(ip):
            raise HTTPException(429, "trop de tentatives, réessayez dans une minute")
        if not login_slot.acquire(timeout=LOGIN_WAIT_S):      # l'essai reste compté : chaque attente occupe un fil
            raise HTTPException(503, "serveur occupé, réessayez dans un instant")
        try:
            correct = verify_password(body.password, settings.password_hash)
        finally:
            login_slot.release()
        if not correct:
            raise HTTPException(401, "mot de passe incorrect")
        limiter.succeeded(ip)
        response.set_cookie(SESSION_COOKIE, sessions.issue(), max_age=SESSION_MAX_AGE, path="/",
                            httponly=True, samesite="strict", secure=False)
        return {"ok": True}

    @api.post("/logout")
    def logout(request: Request, response: Response):
        try:
            sessions.revoke(request.cookies.get(SESSION_COOKIE))     # le jeton ne vaut plus rien, même copié
        except OSError as exc:       # disque plein : révoqué en mémoire seulement, mais le navigateur oublie le sien
            log.warning("déconnexion non enregistrée (%s) : le jeton redeviendra valable au redémarrage",
                        type(exc).__name__)
        response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict", secure=False)
        return {"ok": True}

    @api.get("/tabs")
    def list_tabs():
        return [{"id": t.id, "title": t.title, "order": t.order, "group": t.group} for t in tabs]

    @api.get("/meta")
    def meta(conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
        return _meta(conn)

    def _import(data: bytes, filename: str) -> ImportReport:
        try:
            return write(lambda conn: import_pdf(conn, data, filename, pdf_dir, PARSERS, after_import))
        except Exception as exc:     # fichier hostile ou inattendu : rapport d'erreur, le serveur continue
            log.error("échec de l'import d'un relevé (%s)", type(exc).__name__)
            return ImportReport(None, False, [], "échec de l'analyse du relevé")
    @api.post("/upload")
    async def upload(file: Annotated[UploadFile, File()]):
        data = await file.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise HTTPException(413, f"fichier trop volumineux (maximum {settings.max_upload_mb} Mo)")
        if b"%PDF-" not in data[:1024]:
            report = ImportReport(None, False, [], "le fichier n'est pas un PDF")
        else:
            report = await run_in_threadpool(_import, data, _safe_filename(file.filename))
        return report_to_json(report)

    @api.post("/sections/{section_id}/resolve")
    def resolve(section_id: int, body: ResolveBody):
        def run(conn: sqlite3.Connection) -> tuple[str, int]:
            if conn.execute("SELECT 1 FROM sections WHERE id = ?", (section_id,)).fetchone() is None:
                raise UnknownSection
            orphaned = resolve_conflict(conn, section_id, body.accept, after_import, pdf_dir=pdf_dir,
                                        parsers=PARSERS)
            return conn.execute("SELECT status FROM sections WHERE id = ?", (section_id,)).fetchone()[0], orphaned
        try:
            status, orphaned = write(run)
        except UnknownSection:
            raise HTTPException(404, f"section {section_id} introuvable") from None
        except (ValueError, ParseError) as exc:
            raise HTTPException(409, mask_numbers(str(exc))) from None
        return {"id": section_id, "status": status, "orphaned_overrides": orphaned}

    @api.delete("/documents/{document_id}")
    def delete(document_id: int):
        report = write(lambda conn: delete_document(conn, document_id, pdf_dir, on_new_transactions))
        if report is None:
            raise HTTPException(404, f"relevé {document_id} introuvable")
        write(transactional(match_receipts))    # tickets reliés aux débits supprimés : déliés ou signalés
        return delete_report_to_json(report)

    @api.post("/reanalyse")
    def reanalyse():
        reports = write(lambda conn: reanalyse_all(conn, pdf_dir, PARSERS, after_import))
        return [report_to_json(r) for r in reports]

    for tab in tabs:
        api.include_router(tab.router, prefix=f"/tabs/{tab.id}")
    app.include_router(api)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/bank/callback", include_in_schema=False)
    def bank_callback():
        """Retour de la banque : page statique sans donnée (le cookie SameSite=Strict n'accompagne pas une
        navigation venue de la banque) ; son script renvoie `code` et `state` à l'API depuis l'appli."""
        return FileResponse(WEB_DIR / "bank-callback.html")

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
    return app


def get_app() -> FastAPI:
    return create_app(load_settings())
