"""Tickets hostiles : un PDF reçu par e-mail vient de n'importe qui. Aucun ne doit arrêter l'application, bloquer la
relève, retenir le verrou d'écriture ni empêcher un redémarrage.

Les lecteurs factices ci-dessous sont aussi importés par le processus d'analyse : rien de lourd au niveau du module.
"""
import errno
import os
import stat
import threading
import time
import zlib
from datetime import datetime
from pathlib import Path

import pytest

import app.receipts.isolation as isolation
import app.receipts.service as service
from app.store.files import write_durable
from app.receipts.isolation import TOO_HEAVY, TOO_LONG, IsolatedParser
from app.receipts.model import ParsedReceipt, ParserUnavailable, Payment, ReceiptLine, ReceiptParseError
from app.receipts.pending import PendingReader
from app.receipts.service import INTERRUPTED, analyse, ingest_file, reread_each
from app.receipts.superu import SuperUParser
from app.store.db import connect, transactional

RECEIPT = "Ticket 01012025-101010.pdf"
linux_only = pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="limite de mémoire : Linux seulement")


# --- Lecteurs factices (exécutés dans le processus d'analyse) ----------------------------------

def _parsed(shop="MAGASIN FICTIF", cents=1000, quantity=1.0, label="ARTICLE FICTIF") -> ParsedReceipt:
    return ParsedReceipt(shop, datetime(2025, 1, 1, 10, 10, 10), cents,
                         [ReceiptLine("RAYON FICTIF", label, quantity, None, cents, "item")], [Payment("card", cents)])


class LecteurSelonContenu:
    """Le contenu du fichier décide : mourir, s'endormir, manquer de mémoire, trop répondre ou lire un ticket."""

    store = "superu"

    def kind(self, pdf: Path) -> str | None:
        return "receipt"

    def parse(self, pdf: Path) -> ParsedReceipt:
        data = pdf.read_bytes()
        if b"MEURT" in data:
            os._exit(3)
        if b"DORT" in data:
            time.sleep(120)
        if b"MEMOIRE" in data:
            raise MemoryError
        if b"BAVARD" in data:
            return _parsed(label="x" * (isolation.MAX_ANSWER + 1))
        if b"SECRET" in data:
            return _parsed(shop=",".join(k for k in os.environ if k.startswith("EXTRANALYZER_")) or "RIEN")
        print("une bibliothèque bavarde ne casse pas le protocole")
        return _parsed(shop=str(os.getpid()))


class LecteurFactice:
    """Lecteur exécuté dans le test lui-même ; `parse` appelle `action`."""

    store = "superu"

    def __init__(self, action=_parsed, kind="receipt"):
        self.action, self._kind, self.calls = action, kind, 0

    def kind(self, pdf: Path) -> str | None:
        return self._kind

    def parse(self, pdf: Path) -> ParsedReceipt:
        self.calls += 1
        return self.action()


def pdf_file(tmp_path: Path, content: bytes) -> Path:
    path = tmp_path / f"{content[:8].decode()}.pdf"
    path.write_bytes(b"%PDF-1.4\n" + content)
    return path


def make_pdf(*pages: bytes, filters: bytes = b"/FlateDecode") -> bytes:
    """PDF minimal : une page par flux de contenu, tel quel."""
    n = len(pages)
    objs = [b"<</Type/Catalog/Pages 2 0 R>>",
            b"<</Type/Pages/Kids[%s]/Count %d>>" % (b" ".join(b"%d 0 R" % (3 + 2 * i) for i in range(n)), n)]
    for i, stream in enumerate(pages):
        objs.append(b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 600 800]/Contents %d 0 R/Resources<<>>>>" % (4 + 2 * i))
        objs.append(b"<</Length %d/Filter[%s]>>stream\n%s\nendstream" % (len(stream), filters, stream))
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, obj)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)


def bomb(harmless_first_page: bool = False) -> bytes:
    """Un peu plus de 1 Ko pour 600 Mo décompressés (FlateDecode en cascade)."""
    packer = zlib.compressobj(9)
    inner = b"".join([packer.compress(b" " * 2 ** 20) for _ in range(600)] + [packer.flush()])
    pages = [zlib.compress(zlib.compress(b" ")), zlib.compress(inner, 9)]
    return make_pdf(*pages[0 if harmless_first_page else 1:], filters=b"/FlateDecode/FlateDecode")


@pytest.fixture
def isolated():
    parser = IsolatedParser(LecteurSelonContenu(), timeout_s=5)
    yield parser
    parser.close()


@pytest.fixture
def db(tmp_path):
    """Base jetable et sa fonction d'écriture : verrou commun et transaction, comme l'application."""
    lock = threading.Lock()

    def write(fn):
        with lock:
            conn = connect(tmp_path / "t.db")
            try:
                return transactional(fn)(conn)
            finally:
                conn.close()
    write.lock = lock
    return write


def rows(write, sql="SELECT status, message FROM receipts ORDER BY id"):
    return write(lambda conn: conn.execute(sql).fetchall())


def add_pending(write, receipts_dir: Path, *contents: bytes, store="superu") -> None:
    for content in contents:
        write(lambda conn: ingest_file(conn, b"%PDF-1.4\n" + content, RECEIPT, receipts_dir, [], origin="imap",
                                       store=store))


# --- Analyse dans un processus à part ----------------------------------------------------------

def test_isolated_parser_reads_like_the_direct_one(tmp_path):
    from tests.receiptgen import Discount, Item, make_superu_receipt, make_superu_slip
    pdf = make_superu_receipt(tmp_path / "t.pdf", discounts=[Discount("REMISE FICTIVE", 100)], aisles=[
        ("CRÈMERIE €", [Item("YAOURT FICTIF", 600, 2, 300), Item("TOMME FICTIVE", 106, 0.532, 199, weighed=True)])])
    slip = make_superu_slip(tmp_path / "s.pdf")
    parser = IsolatedParser(SuperUParser())
    try:
        assert parser.store == "superu" and parser.kind(pdf) == "receipt" and parser.kind(slip) == "cb_slip"
        assert parser.parse(pdf) == SuperUParser().parse(pdf)
        with pytest.raises(ReceiptParseError, match="format de ticket non reconnu"):
            parser.parse(slip)
        assert parser.kind(pdf_file(tmp_path, b"pas un pdf")) is None
        with pytest.raises(FileNotFoundError):
            parser.parse(tmp_path / "absent.pdf")
    finally:
        parser.close()


def test_one_process_serves_a_whole_pass(tmp_path, isolated):
    first = isolated.parse(pdf_file(tmp_path, b"ticket A")).shop
    assert int(first) != os.getpid()
    assert isolated.kind(pdf_file(tmp_path, b"ticket B")) == "receipt"
    assert isolated.parse(tmp_path / "ticket B.pdf").shop == first


@pytest.mark.parametrize("content, message", [(b"MEURT", TOO_HEAVY), (b"MEMOIRE", TOO_HEAVY), (b"BAVARD", TOO_HEAVY)])
def test_hostile_pdf_is_a_clean_error_and_next_one_is_read(tmp_path, isolated, content, message):
    isolated.parse(pdf_file(tmp_path, b"ticket A"))
    for method in (isolated.kind, isolated.parse):
        with pytest.raises(ReceiptParseError, match=message):
            method(pdf_file(tmp_path, content))
    assert isolated.parse(pdf_file(tmp_path, b"ticket B")).total_cents == 1000


def test_abandoned_analysis_is_tried_again_on_request(tmp_path, isolated, monkeypatch):
    """L'abandon peut tenir à une machine surchargée : redéposer le ticket doit vraiment le relire."""
    pdf = pdf_file(tmp_path, b"ticket A")

    def too_slow(worker, path, timeout):
        raise TimeoutError
    monkeypatch.setattr(isolation._Worker, "ask", too_slow)         # un délai nul laisserait parfois passer la réponse
    with pytest.raises(ReceiptParseError, match=TOO_LONG):
        isolated.kind(pdf)
    monkeypatch.undo()
    assert isolated.kind(pdf) == "receipt" and isolated.parse(pdf).total_cents == 1000


def test_endless_analysis_is_stopped(tmp_path):
    parser = IsolatedParser(LecteurSelonContenu(), timeout_s=1)
    try:
        started = time.monotonic()
        with pytest.raises(ReceiptParseError, match=TOO_LONG):
            parser.kind(pdf_file(tmp_path, b"DORT"))
        assert time.monotonic() - started < 60            # le lecteur, lui, dormirait 120 s
        assert parser.parse(pdf_file(tmp_path, b"ticket")).total_cents == 1000
    finally:
        parser.close()


def test_worker_killed_while_idle_is_replaced_silently(tmp_path, isolated):
    """Le tueur de mémoire du système vise d'abord ce processus, même au repos : le ticket suivant n'y est pour rien."""
    first = isolated.parse(pdf_file(tmp_path, b"ticket A")).shop
    isolated._worker._proc.kill()
    isolated._worker._proc.wait(10)
    assert isolated.parse(pdf_file(tmp_path, b"ticket B")).shop != first


def test_worker_leaves_when_idle(tmp_path, isolated, monkeypatch):
    monkeypatch.setattr(isolation, "IDLE_S", 0.05)
    isolated.parse(pdf_file(tmp_path, b"ticket A"))
    limit = time.monotonic() + 10
    while isolated._worker is not None and time.monotonic() < limit:
        time.sleep(0.02)
    assert isolated._worker is None
    assert isolated.parse(pdf_file(tmp_path, b"ticket B")).total_cents == 1000


def test_worker_gets_no_secret(tmp_path, isolated, monkeypatch):
    monkeypatch.setenv("EXTRANALYZER_GMAIL_APP_PASSWORD", "secret-fictif")
    assert isolated.parse(pdf_file(tmp_path, b"SECRET")).shop == "RIEN"


def test_worker_leaves_nothing_in_the_current_folder(tmp_path, isolated, monkeypatch):
    """Sous Windows, un environnement trop dépouillé fait créer au système un dossier « %SystemDrive% » sur place."""
    folder = tmp_path / "vide"
    folder.mkdir()
    pdf = pdf_file(tmp_path, b"ticket A")
    monkeypatch.chdir(folder)
    assert isolated.parse(pdf).total_cents == 1000
    assert list(folder.iterdir()) == []


@linux_only
@pytest.mark.parametrize("harmless_first_page", [False, True])
def test_decompression_bomb(tmp_path, harmless_first_page):
    pdf = tmp_path / "bombe.pdf"
    pdf.write_bytes(bomb(harmless_first_page))
    assert pdf.stat().st_size < 4096
    parser = IsolatedParser(SuperUParser())
    try:
        with pytest.raises(ReceiptParseError, match=TOO_HEAVY):
            parser.parse(pdf)
    finally:
        parser.close()


# --- Ingestion ---------------------------------------------------------------------------------

def test_bomb_is_kept_as_error_or_refused(tmp_path, db, isolated):
    """Magasin connu (relève) : ticket en erreur, visible et supprimable. Dépôt manuel : refus qui dit pourquoi."""
    data = b"%PDF-1.4\nMEMOIRE"
    mail = db(lambda conn: ingest_file(conn, data, RECEIPT, tmp_path / "r", [isolated], origin="imap", store="superu"))
    assert (mail.outcome, mail.status, mail.message) == ("stored", "error", TOO_HEAVY)
    upload = db(lambda conn: ingest_file(conn, data + b"2", RECEIPT, tmp_path / "r", [isolated], origin="upload"))
    assert (upload.outcome, upload.message) == ("rejected", TOO_HEAVY)
    assert rows(db) == [("error", TOO_HEAVY)]


def test_unknown_layout_of_a_known_store_is_an_error_at_once(tmp_path, db):
    """Autrefois « en attente d'un lecteur », puis relu (toutes ses pages) au démarrage suivant."""
    result = db(lambda conn: ingest_file(conn, make_pdf(zlib.compress(b" ")), RECEIPT, tmp_path / "r", [SuperUParser()],
                                         origin="imap", store="superu"))
    assert (result.status, result.message) == ("error", "format de ticket non reconnu")
    other = db(lambda conn: ingest_file(conn, b"%PDF-1.4\nautre", RECEIPT, tmp_path / "r", [SuperUParser()],
                                        origin="imap", store="intermarche"))
    assert other.status == "pending_parser"


def test_unavailable_parser_marks_nothing(tmp_path, db, monkeypatch):
    """Processus d'analyse impossible à lancer (mémoire, système) : ce n'est pas la faute du ticket."""
    monkeypatch.setattr(isolation, "_COMMAND", [str(tmp_path / "absent")])
    parser = IsolatedParser(LecteurSelonContenu())
    with pytest.raises(ParserUnavailable):
        db(lambda conn: ingest_file(conn, b"%PDF-1.4\nx", RECEIPT, tmp_path / "r", [parser], origin="imap",
                                    store="superu"))
    assert rows(db) == []
    add_pending(db, tmp_path / "r", b"ticket")
    with pytest.raises(ParserUnavailable):
        reread_each(db, tmp_path / "r", [parser], only_pending=True)
    assert rows(db) == [("pending_parser", None)]


@pytest.mark.parametrize("parsed", [
    _parsed(cents=10 ** 20), _parsed(quantity=float("inf")), _parsed(quantity=float("nan")), _parsed(label="\ud800")])
def test_absurd_receipt_is_an_error_and_keeps_former_lines(tmp_path, db, parsed):
    """SQLite refuse ces valeurs avec des erreurs qui n'ont rien d'une erreur de lecture : contrôle avant d'écrire."""
    receipts_dir = tmp_path / "r"
    db(lambda conn: ingest_file(conn, b"%PDF-1.4\nx", RECEIPT, receipts_dir, [LecteurFactice()], origin="upload"))
    assert reread_each(db, receipts_dir, [LecteurFactice(lambda: parsed)]) == {"error": 1}
    [(status, message)] = rows(db)
    assert status == "error" and message
    assert rows(db, "SELECT COUNT(*) FROM receipt_lines") == [(1,)]


def test_stored_pdf_is_synced_before_it_gets_its_name(tmp_path, db, monkeypatch):
    steps = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: steps.append("fsync") or real_fsync(fd))
    monkeypatch.setattr(os, "replace", lambda a, b: steps.append("replace") or real_replace(a, b))
    receipts_dir = tmp_path / "r"
    receipts_dir.mkdir()
    db(lambda conn: ingest_file(conn, b"%PDF-1.4\nx", RECEIPT, receipts_dir, [], origin="imap", store="superu"))
    assert steps[:2] == ["fsync", "replace"]
    [stored] = receipts_dir.iterdir()
    assert stored.read_bytes() == b"%PDF-1.4\nx"

    def full(*_args):
        raise OSError("disque plein")
    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError):
        db(lambda conn: ingest_file(conn, b"%PDF-1.4\ny", RECEIPT, receipts_dir, [], origin="imap", store="superu"))
    assert list(receipts_dir.iterdir()) == [stored] and len(rows(db)) == 1


@pytest.mark.skipif(os.name != "posix", reason="Windows ne synchronise pas les dossiers")
def test_filesystem_that_cannot_sync_a_folder_still_keeps_receipts(tmp_path, monkeypatch):
    """Certains partages réseau refusent fsync sur un dossier : le fichier est déjà entier et à sa place."""
    real = os.fsync

    def refuse_folders(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "Invalid argument")
        real(fd)
    monkeypatch.setattr(os, "fsync", refuse_folders)
    write_durable(tmp_path / "ticket.pdf", b"contenu")
    assert [(p.name, p.read_bytes()) for p in tmp_path.iterdir()] == [("ticket.pdf", b"contenu")]


def test_uploading_a_known_receipt_again_restores_its_damaged_pdf(tmp_path, db):
    data = b"%PDF-1.4\nx"

    def upload():
        return db(lambda conn: ingest_file(conn, data, RECEIPT, tmp_path / "r", [LecteurFactice()], origin="upload"))
    upload()
    [stored] = (tmp_path / "r").iterdir()
    assert (upload().outcome, upload().message) == ("duplicate", None)
    stored.write_bytes(b"")                 # coupure de courant avec une ancienne version
    again = upload()
    assert again.outcome == "duplicate" and "rétabli" in again.message and stored.read_bytes() == data
    stored.unlink()
    upload()
    assert stored.read_bytes() == data and len(rows(db)) == 1


def test_given_analysis_is_not_done_again_under_the_lock(tmp_path, db):
    parser = LecteurFactice()
    data = b"%PDF-1.4\nx"
    analysis = analyse(data, RECEIPT, [parser])
    result = db(lambda conn: ingest_file(conn, data, RECEIPT, tmp_path / "r", [parser], origin="upload",
                                         analysis=analysis))
    assert result.status == "ok" and parser.calls == 1


# --- Relecture ---------------------------------------------------------------------------------

def test_analysis_runs_without_the_write_lock(tmp_path, db):
    add_pending(db, tmp_path / "r", b"ticket")
    free = []

    def action():
        free.append(db.lock.acquire(blocking=False))
        db.lock.release()
        return _parsed()
    assert reread_each(db, tmp_path / "r", [LecteurFactice(action)]) == {"ok": 1}
    assert free == [True] and rows(db) == [("ok", None)]


def test_receipt_deleted_during_its_analysis(tmp_path, db):
    add_pending(db, tmp_path / "r", b"ticket")

    def action():
        [(receipt_id,)] = rows(db, "SELECT id FROM receipts")
        db(lambda conn: service.delete_receipt(conn, receipt_id))
        return _parsed()
    assert reread_each(db, tmp_path / "r", [LecteurFactice(action)]) == {}
    assert rows(db) == [] and rows(db, "SELECT COUNT(*) FROM receipt_lines") == [(0,)]


def test_killed_reading_is_not_replayed(tmp_path, db):
    """SystemExit imite le processus tué en pleine lecture : au démarrage suivant, le fichier n'est pas rejoué."""
    add_pending(db, tmp_path / "r", b"ticket")

    def killed():
        raise SystemExit(137)
    parser = LecteurFactice(killed)
    with pytest.raises(SystemExit):
        reread_each(db, tmp_path / "r", [parser], only_pending=True)
    assert rows(db) == [("error", INTERRUPTED)]
    assert reread_each(db, tmp_path / "r", [parser], only_pending=True) == {} and parser.calls == 1
    assert reread_each(db, tmp_path / "r", [LecteurFactice()]) == {"ok": 1}        # « Relire les tickets »
    assert rows(db) == [("ok", None)]


def test_former_valid_receipt_stays_valid_when_its_reading_is_killed(tmp_path, db):
    db(lambda conn: ingest_file(conn, b"%PDF-1.4\nx", RECEIPT, tmp_path / "r", [LecteurFactice()], origin="upload"))

    def killed():
        raise SystemExit(137)
    with pytest.raises(SystemExit):
        reread_each(db, tmp_path / "r", [LecteurFactice(killed)])
    assert rows(db) == [("ok", None)]


def test_pending_reader_stops_between_two_receipts(tmp_path, db):
    add_pending(db, tmp_path / "r", b"A", b"B", b"C")

    def action():
        reader.stop(0)
        return _parsed()
    reader = PendingReader(db, tmp_path / "r", [LecteurFactice(action)])
    reader.start()
    reader.join(10)
    assert [status for status, _ in rows(db)] == ["ok", "pending_parser", "pending_parser"]


# --- Démarrage de l'application ----------------------------------------------------------------

@pytest.fixture
def settings(tmp_path):
    from app.auth import hash_password
    from app.config import Settings
    return Settings(data_dir=tmp_path / "data", password_hash=hash_password("mot-de-passe-test"), sync_hours=0)


@pytest.fixture
def installed(settings, db, tmp_path):
    """Application déjà installée, avec un ticket en attente d'un lecteur ; renvoie une fonction de lecture."""
    from app.main import create_app
    create_app(settings, start_mail_thread=False)

    def write(fn):
        conn = connect(settings.data_dir / "extranalyzer.db")
        try:
            return transactional(fn)(conn)
        finally:
            conn.close()
    add_pending(write, settings.data_dir / "receipts", b"ticket")
    return write


def wait_for(condition, timeout=10):
    limit = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < limit, "délai dépassé"
        time.sleep(0.02)


def test_server_answers_while_a_pending_receipt_is_read(settings, installed, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    gate, reading = threading.Event(), threading.Event()

    def action():
        reading.set()
        assert gate.wait(30)
        return _parsed()
    monkeypatch.setattr(main, "PARSERS_RECEIPTS", [LecteurFactice(action)])
    with TestClient(main.create_app(settings, start_mail_thread=False)) as client:
        assert reading.wait(10)
        assert client.get("/healthz").json() == {"ok": True}
        assert rows(installed) == [("error", INTERRUPTED)]
        gate.set()
        wait_for(lambda: rows(installed) == [("ok", None)])


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_deadly_pending_receipt_does_not_loop_at_startup(settings, installed, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main

    def killed():
        raise SystemExit(137)
    parser = LecteurFactice(killed)
    monkeypatch.setattr(main, "PARSERS_RECEIPTS", [parser])
    app = main.create_app(settings, start_mail_thread=False)
    assert parser.calls == 0                  # aucun PDF n'est lu avant que le serveur écoute
    with TestClient(app):
        wait_for(lambda: parser.calls == 1)
    with TestClient(main.create_app(settings, start_mail_thread=False)) as client:
        assert client.get("/healthz").status_code == 200
        time.sleep(0.2)
    assert parser.calls == 1 and rows(installed) == [("error", INTERRUPTED)]
