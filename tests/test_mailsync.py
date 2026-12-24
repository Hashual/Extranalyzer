import email.message
import imaplib
import re
import sqlite3
import threading
import time

import pytest

from app.config import MailSettings
from app.receipts import mailsync
from app.receipts.mailsync import TOO_BIG, UNREADABLE, MailSyncThread, fetch_new, sync_once
from app.receipts.model import ParserUnavailable
from app.store.db import connect

LABEL = "Super U/Tickets de caisses"
OTHER = "intermarche/Tickets de caisses"


def make_mail(n: int, message_id: str | None = None) -> bytes:
    msg = email.message.EmailMessage()
    msg["Message-ID"] = message_id or f"<m{n}@test>"
    msg["Subject"] = "Votre ticket"
    msg.set_content("corps")
    stamp = f"0{n}012025-10101{n}"
    msg.add_attachment(b"%PDF-1.4\nticket" + str(n).encode(), maintype="application", subtype="pdf",
                       filename=f"Ticket {stamp}.pdf")
    msg.add_attachment(b"%PDF-1.4\nslip" + str(n).encode(), maintype="application", subtype="pdf",
                       filename=f"Ticket de CB_{stamp}.pdf")
    msg.add_attachment(b"texte", maintype="text", subtype="plain", filename="notes.txt")
    return msg.as_bytes()


def ticket_mail(tag: str) -> bytes:
    """Mail d'un seul ticket, reconnaissable à `tag`."""
    msg = email.message.EmailMessage()
    msg["Message-ID"] = f"<{tag}@test>"
    msg.set_content("corps")
    msg.add_attachment(b"%PDF-1.4\n" + tag.encode(), maintype="application", subtype="pdf",
                       filename=f"Ticket {tag}.pdf")
    return msg.as_bytes()


class FakeImap:
    """Faux serveur IMAP en mémoire : {libellé: (uidvalidity, {uid: message brut})}."""

    def __init__(self, boxes, login_error=None):
        self.boxes, self.login_error, self.commands, self.current = boxes, login_error, [], None

    def __call__(self, *args, **kwargs):      # sert de fabrique `connect`
        self.commands.append(("connect",))
        return self

    def login(self, user, password):
        self.commands.append(("login",))
        if self.login_error:
            raise self.login_error
        return "OK", [b"ok"]

    def select(self, mailbox, readonly=False):
        self.commands.append(("select", mailbox, readonly))
        name = mailbox.strip('"')
        if name not in self.boxes:
            return "NO", [b"[NONEXISTENT] Unknown Mailbox"]
        self.current = name
        return "OK", [str(len(self.boxes[name][1])).encode()]

    def response(self, code):
        self.commands.append(("response", code))
        return code, [str(self.boxes[self.current][0]).encode()]

    def uid(self, command, *args):
        self.commands.append((command, *args))
        messages = self.boxes[self.current][1]
        if command == "SEARCH":
            start = int(args[0].split()[1].split(":")[0])
            found = [u for u in sorted(messages) if u >= start] or sorted(messages)[-1:]   # comme Gmail
            return "OK", [" ".join(map(str, found)).encode()]
        if command == "FETCH":      # lecture partielle : `BODY.PEEK[]<0.N>` rend au plus N octets
            size = int(re.fullmatch(r"\(BODY\.PEEK\[\]<0\.(\d+)>\)", args[1])[1])
            return "OK", [(b"%s (UID %s BODY[]<0> {10}" % (args[0].encode(), args[0].encode()),
                           messages[int(args[0])][:size]), b")"]
        raise AssertionError(f"commande interdite : {command}")

    def logout(self):
        self.commands.append(("logout",))
        return "BYE", [b""]


def cfg(labels=((LABEL, "superu"),)):
    return MailSettings(user="u@example.test", app_password="secret", labels=tuple(labels))


@pytest.fixture
def write(tmp_path):
    def _write(fn):
        conn = connect(tmp_path / "t.db")
        try:
            return fn(conn)
        finally:
            conn.close()
    return _write


def rows(write, sql):
    return write(lambda c: c.execute(sql).fetchall())


def test_sync_is_incremental_and_idempotent(tmp_path, write):
    imap = FakeImap({LABEL: (7, {1: make_mail(1), 2: make_mail(2)})})
    first = sync_once(cfg(), write, tmp_path / "r", [], imap)
    assert first == {"messages": 2, "files": 4, "error": None}
    assert rows(write, "SELECT store, status FROM receipts") == [("superu", "pending_parser")] * 2
    assert rows(write, "SELECT COUNT(*) FROM receipt_slips WHERE receipt_id IS NOT NULL") == [(2,)]
    assert rows(write, "SELECT last_uid, uidvalidity, last_error FROM mail_sync") == [(2, 7, None)]
    assert rows(write, "SELECT last_success_at IS NOT NULL FROM mail_sync") == [(1,)]
    imap.commands.clear()
    second = sync_once(cfg(), write, tmp_path / "r", [], imap)
    assert second == {"messages": 0, "files": 0, "error": None}
    assert ("SEARCH", "UID 3:*") in imap.commands
    assert not [c for c in imap.commands if c[0] == "FETCH"]      # le dernier message renvoyé par Gmail est ignoré
    assert rows(write, "SELECT COUNT(*) FROM receipts") == [(2,)]


def test_sync_never_writes_flags(tmp_path, write):
    imap = FakeImap({LABEL: (7, {1: make_mail(1)})})
    sync_once(cfg(), write, tmp_path / "r", [], imap)
    selects = [c for c in imap.commands if c[0] == "select"]
    assert selects == [("select", f'"{LABEL}"', True)]
    fetches = [c for c in imap.commands if c[0] == "FETCH"]
    assert fetches and all(c[2] == f"(BODY.PEEK[]<0.{mailsync.MAX_MESSAGE_BYTES + 1}>)" for c in fetches)
    assert {c[0] for c in imap.commands} <= {"connect", "login", "select", "response", "SEARCH", "FETCH", "logout"}


def test_uidvalidity_change_restarts_from_zero(tmp_path, write):
    boxes = {LABEL: (7, {1: make_mail(1), 2: make_mail(2)})}
    sync_once(cfg(), write, tmp_path / "r", [], FakeImap(boxes))
    imap = FakeImap({LABEL: (8, {1: make_mail(1), 2: make_mail(2), 3: make_mail(3)})})
    result = sync_once(cfg(), write, tmp_path / "r", [], imap)
    assert ("SEARCH", "UID 1:*") in imap.commands
    assert result["messages"] == 1 and result["error"] is None
    assert rows(write, "SELECT COUNT(*) FROM receipts") == [(3,)]
    assert rows(write, "SELECT COUNT(*) FROM receipt_slips") == [(3,)]
    assert rows(write, "SELECT last_uid, uidvalidity FROM mail_sync") == [(3, 8)]


def test_known_message_id_is_skipped(tmp_path, write):
    sync_once(cfg(), write, tmp_path / "r", [], FakeImap({LABEL: (7, {1: make_mail(1, "<same>")})}))
    boxes = {LABEL: (7, {1: make_mail(1, "<same>"), 2: make_mail(2, "<same>")})}
    result = sync_once(cfg(), write, tmp_path / "r", [], FakeImap(boxes))
    assert result["messages"] == 0
    assert rows(write, "SELECT COUNT(*) FROM receipts") == [(1,)]
    assert rows(write, "SELECT last_uid FROM mail_sync") == [(2,)]


def test_sync_auth_error_is_recorded_not_raised(tmp_path, write):
    imap = FakeImap({LABEL: (7, {1: make_mail(1)})},
                    login_error=imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials"))
    result = sync_once(cfg(), write, tmp_path / "r", [], imap)
    assert result["error"] and result["messages"] == 0
    assert "u@example.test" not in result["error"]
    assert rows(write, "SELECT last_error IS NOT NULL, last_success_at, last_attempt_at IS NOT NULL "
                       "FROM mail_sync") == [(1, None, 1)]


def test_missing_label_does_not_stop_other_label(tmp_path, write):
    imap = FakeImap({LABEL: (7, {1: make_mail(1)})})
    result = sync_once(cfg([(OTHER, "intermarche"), (LABEL, "superu")]), write, tmp_path / "r", [], imap)
    assert result["messages"] == 1 and result["error"]
    got = {r[0]: r[1:] for r in rows(write, "SELECT label, last_error IS NOT NULL, last_success_at IS NOT NULL, "
                                            "last_uid FROM mail_sync")}
    assert got == {OTHER: (1, 0, 0), LABEL: (0, 1, 1)}


def test_network_error_is_recorded(tmp_path, write):
    def boom(*a, **k):
        raise OSError("réseau coupé")
    result = sync_once(cfg(), write, tmp_path / "r", [], boom)
    assert result["error"].startswith("OSError")


def test_fetch_new_yields_only_pdf_attachments():
    imap = FakeImap({LABEL: (7, {1: make_mail(1)})})
    [msg] = list(fetch_new(cfg(), {}, imap))
    assert (msg.label, msg.store, msg.uidvalidity, msg.uid, msg.message_id) == (LABEL, "superu", 7, 1, "<m1@test>")
    assert [n for n, _ in msg.attachments] == ["Ticket 01012025-101011.pdf", "Ticket de CB_01012025-101011.pdf"]


def test_thread_runs_at_start_and_on_trigger(tmp_path, write):
    imap = FakeImap({LABEL: (7, {1: make_mail(1)})})
    thread = MailSyncThread(cfg(), write, tmp_path / "r", [], imap)
    thread.start()
    try:
        assert thread.wait_pass(5)
        assert rows(write, "SELECT last_uid FROM mail_sync") == [(1,)]
        imap.boxes[LABEL][1][2] = make_mail(2)
        thread.trigger()
        assert thread.wait_pass(5)
        assert rows(write, "SELECT last_uid FROM mail_sync") == [(2,)]
    finally:
        thread.stop()
        thread.join(5)
    assert not thread.is_alive()


def test_message_is_atomic_when_ingestion_fails_midway(tmp_path, write, monkeypatch):
    import sqlite3

    import app.receipts.mailsync as mailsync

    real, calls = mailsync.ingest_file, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 4:             # 2e pièce jointe du 2e message
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **kwargs)
    monkeypatch.setattr(mailsync, "ingest_file", flaky)
    imap = FakeImap({LABEL: (7, {1: make_mail(1), 2: make_mail(2)})})
    result = sync_once(cfg(), write, tmp_path / "r", [], imap)
    assert result["error"] and result["messages"] == 1
    assert rows(write, "SELECT COUNT(*) FROM receipts") == [(1,)]       # rien du message 2
    assert rows(write, "SELECT COUNT(*) FROM receipt_slips") == [(1,)]
    assert rows(write, "SELECT last_uid, last_success_at FROM mail_sync") == [(1, None)]
    monkeypatch.setattr(mailsync, "ingest_file", real)                  # reprise : le message 2 est rejoué
    again = sync_once(cfg(), write, tmp_path / "r", [], FakeImap({LABEL: (7, {1: make_mail(1), 2: make_mail(2)})}))
    assert again == {"messages": 1, "files": 2, "error": None}
    assert rows(write, "SELECT COUNT(*) FROM receipts") == [(2,)]


def test_unexpected_error_is_recorded_not_raised(tmp_path, write):
    def boom(*a, **k):
        raise ValueError("inattendu")
    result = sync_once(cfg(), write, tmp_path / "r", [], boom)
    assert result["error"].startswith("ValueError")
    assert rows(write, "SELECT last_error FROM mail_sync")[0][0].startswith("ValueError")


def test_deleted_receipt_message_is_not_reingested_after_uidvalidity_change(tmp_path, write):
    from app.receipts.service import delete_receipt
    from app.store.db import transactional
    sync_once(cfg(), write, tmp_path / "r", [], FakeImap({LABEL: (7, {1: make_mail(1, "<same>")})}))
    [(rid,)] = rows(write, "SELECT id FROM receipts")
    write(transactional(lambda conn: delete_receipt(conn, rid)))
    # UIDVALIDITY change : tout est relu ; la pièce jointe diffère (autre empreinte), seul le message_id la bloque
    boxes = {LABEL: (8, {1: make_mail(1, "<same>"), 2: make_mail(2, "<same>")})}
    result = sync_once(cfg(), write, tmp_path / "r", [], FakeImap(boxes))
    assert result["error"] is None and result["messages"] == 0
    assert rows(write, "SELECT COUNT(*) FROM receipts") == [(0,)]
    assert rows(write, "SELECT COUNT(*) FROM receipt_slips") == [(0,)]
    assert rows(write, "SELECT last_uid, uidvalidity FROM mail_sync") == [(2, 8)]



def test_oversized_pdf_attachment_is_skipped(monkeypatch):
    monkeypatch.setattr(mailsync, "MAX_ATTACHMENT_BYTES", 100)
    msg = email.message.EmailMessage()
    msg.add_attachment(b"%PDF-1.4\n" + b"x" * 200, maintype="application", subtype="pdf", filename="geant.pdf")
    msg.add_attachment(b"%PDF-1.4\npetit", maintype="application", subtype="pdf", filename="petit.pdf")
    assert [name for name, _ in mailsync._pdf_attachments(msg)] == ["petit.pdf"]


# --- Mails hostiles ou hors norme --------------------------------------------------------------

def nested_mail(depth: int) -> bytes:
    """MIME imbriqué : au-delà d'un millier de niveaux, le module email lève RecursionError."""
    out = [b"Message-ID: <imbrique@test>\r\nMIME-Version: 1.0\r\n"]
    out += [b'Content-Type: multipart/mixed; boundary="b%d"\r\n\r\n--b%d\r\n' % (i, i) for i in range(depth)]
    out.append(b"Content-Type: text/plain\r\n\r\nx\r\n")
    out += [b"--b%d--\r\n" % i for i in reversed(range(depth))]
    return b"".join(out)


def two_boxes(second: bytes) -> FakeImap:
    return FakeImap({LABEL: (7, {1: make_mail(1), 2: second, 3: make_mail(3)}), OTHER: (9, {1: make_mail(4)})})


def assert_everything_else_is_fetched(write, message: str) -> None:
    assert rows(write, "SELECT label, last_uid, last_error FROM mail_sync ORDER BY store DESC") == [
        (LABEL, 3, message), (OTHER, 1, None)]
    assert rows(write, "SELECT COUNT(*) FROM receipts") == [(3,)]


BOTH = cfg([(LABEL, "superu"), (OTHER, "intermarche")])


def test_unreadable_mail_does_not_block_the_next_ones(tmp_path, write):
    imap = two_boxes(nested_mail(1500))
    result = sync_once(BOTH, write, tmp_path / "r", [], imap)
    assert result == {"messages": 4, "files": 6, "error": UNREADABLE}
    assert_everything_else_is_fetched(write, UNREADABLE)
    assert sync_once(BOTH, write, tmp_path / "r", [], imap) == {"messages": 0, "files": 0, "error": None}


@pytest.mark.parametrize("error", [OverflowError("Python int too large to convert to SQLite INTEGER"),
                                   UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")])
def test_mail_that_cannot_be_stored_does_not_block_the_next_ones(tmp_path, write, monkeypatch, error):
    real = mailsync.ingest_file

    def refuse(conn, data, *args, **kwargs):
        result = real(conn, data, *args, **kwargs)
        if data.endswith(b"ticket2"):
            raise error
        return result
    monkeypatch.setattr(mailsync, "ingest_file", refuse)
    assert sync_once(BOTH, write, tmp_path / "r", [], two_boxes(make_mail(2)))["error"] == UNREADABLE
    assert_everything_else_is_fetched(write, UNREADABLE)          # rien du message 2, même à moitié


def test_message_id_that_sqlite_refuses_does_not_block_the_next_ones(tmp_path, write, monkeypatch):
    real = mailsync._parse_message

    def with_surrogate(raw):
        message_id, attachments = real(raw)
        return ("\ud800" if message_id == "<m2@test>" else message_id), attachments
    monkeypatch.setattr(mailsync, "_parse_message", with_surrogate)
    assert sync_once(BOTH, write, tmp_path / "r", [], two_boxes(make_mail(2)))["error"] == UNREADABLE
    assert_everything_else_is_fetched(write, UNREADABLE)


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database is locked"), OSError("disque plein"),
                                   ParserUnavailable("analyse impossible à lancer")])
def test_transient_failure_replays_the_mail(tmp_path, write, monkeypatch, error):
    def fail(*args, **kwargs):
        raise error
    with monkeypatch.context() as patch:
        patch.setattr(mailsync, "ingest_file", fail)
        assert sync_once(cfg(), write, tmp_path / "r", [], FakeImap({LABEL: (7, {1: make_mail(1)})}))["error"]
    assert rows(write, "SELECT last_uid FROM mail_sync") == [(0,)]
    assert sync_once(cfg(), write, tmp_path / "r", [], FakeImap({LABEL: (7, {1: make_mail(1)})}))["files"] == 2


def test_huge_mail_is_skipped_without_being_downloaded(tmp_path, write, monkeypatch):
    monkeypatch.setattr(mailsync, "MAX_MESSAGE_BYTES", 5000)
    huge = email.message.EmailMessage()
    huge["Message-ID"] = "<geant@test>"
    huge.set_content("x" * 20_000)
    imap, parsed = two_boxes(huge.as_bytes()), []
    real = mailsync._parse_message
    monkeypatch.setattr(mailsync, "_parse_message", lambda raw: parsed.append(len(raw)) or real(raw))
    result = sync_once(BOTH, write, tmp_path / "r", [], imap)
    assert result["error"] == TOO_BIG and result["files"] == 6
    assert_everything_else_is_fetched(write, TOO_BIG)
    assert len(parsed) == 3 and max(parsed) <= 5000               # jamais décodé, même en partie


def test_mail_at_the_limit_is_read(tmp_path, write, monkeypatch):
    raw = make_mail(1)
    monkeypatch.setattr(mailsync, "MAX_MESSAGE_BYTES", len(raw))
    result = sync_once(cfg(), write, tmp_path / "r", [], FakeImap({LABEL: (7, {1: raw})}))
    assert result == {"messages": 1, "files": 2, "error": None}


def test_mail_with_too_many_pdfs_is_bounded(tmp_path, write, monkeypatch):
    """Chaque PDF hostile peut coûter une minute de lecture, et un mail de 15 Mo en contenir des milliers."""
    monkeypatch.setattr(mailsync, "MAX_PDFS", 3)
    crowded = email.message.EmailMessage()
    crowded["Message-ID"] = "<foule@test>"
    crowded.set_content("corps")
    for n in range(5):
        crowded.add_attachment(b"%PDF-1.4\nfoule" + str(n).encode(), maintype="application", subtype="pdf",
                               filename=f"Ticket foule {n}.pdf")
    imap = FakeImap({LABEL: (7, {1: crowded.as_bytes(), 2: make_mail(2)})})
    assert sync_once(cfg(), write, tmp_path / "r", [], imap) == {
        "messages": 2, "files": 5, "error": mailsync.TOO_MANY}
    assert rows(write, "SELECT last_uid, last_error FROM mail_sync") == [(2, mailsync.TOO_MANY)]
    assert sync_once(cfg(), write, tmp_path / "r", [], imap) == {"messages": 0, "files": 0, "error": None}


_HEAD = b"Message-ID: <piege@test>\r\nMIME-Version: 1.0\r\n"
_PARTS = _HEAD + b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
TRAPS = {
    "lignes vides": _HEAD + b"\r\n" * 5_000_000,
    "retours chariot": _HEAD + b"\r\n" + b"\r" * 5_000_000,
    "paramètres": _HEAD + b"Content-Type: application/pdf" + b"; a=b" * 80_000 + b"\r\n\r\nx",
    "en-tête replié": _HEAD + b"Content-Disposition: attachment;\r\n" + (b" " + b";" * 990 + b"\r\n") * 40 + b"\r\nx",
    "parties vides": _PARTS + b"--b\r\n\r\n\r\n" * 2000 + b"--b--\r\n",
    "beaucoup d'en-têtes": _PARTS + (b"--b\r\nContent-Type: application/pdf; a=\"" + b"x" * 1900 + b"\"\r\n\r\nx\r\n") * 40
                           + b"--b--\r\n",
}


@pytest.mark.parametrize("trap", TRAPS)
def test_small_mail_that_costs_a_lot_is_refused_at_once(tmp_path, write, trap):
    """Sous la taille permise, ces mails épuisaient la mémoire du conteneur ou occupaient la relève pendant des heures,
    puis recommençaient au démarrage suivant."""
    started = time.monotonic()
    result = sync_once(BOTH, write, tmp_path / "r", [], two_boxes(TRAPS[trap]))
    assert result["error"] == UNREADABLE and time.monotonic() - started < 20
    assert_everything_else_is_fetched(write, UNREADABLE)


def test_long_headers_of_an_ordinary_mail_are_accepted():
    """Signature DKIM, chemin parcouru, nom de fichier accentué : longs, mais légitimes."""
    raw = make_mail(1).replace(b"Subject:", b"DKIM-Signature: v=1;\r\n" + (b" " + b"B" * 900 + b"\r\n") * 5
                               + b"Subject:", 1)
    msg = email.message.EmailMessage()
    msg.add_attachment(b"%PDF-1.4\n", maintype="application", subtype="pdf", filename="é" * 200 + ".pdf")
    assert [len(mailsync._parse_message(m)[1]) for m in (raw, msg.as_bytes())] == [2, 1]


def test_largest_accepted_attachment_fits_in_the_message_limit():
    encoded = mailsync.MAX_ATTACHMENT_BYTES * 4 / 3 * 78 / 76       # base64, retours à la ligne compris
    assert encoded + 512 * 1024 < mailsync.MAX_MESSAGE_BYTES


def test_binary_attachment_is_kept_byte_for_byte():
    data = b"%PDF-1.4\r\n\x80\xff\n\rfin"
    raw = (b"Message-ID: <binaire@test>\r\nMIME-Version: 1.0\r\nContent-Type: application/pdf\r\n"
           b"Content-Transfer-Encoding: binary\r\n\r\n") + data
    assert mailsync._parse_message(raw) == ("<binaire@test>", [("ticket.pdf", data)])


# --- Lecture des PDF et arrêt en cours de passage ----------------------------------------------

class Parser:
    store = "superu"

    def __init__(self, on_kind):
        self.on_kind, self.calls = on_kind, 0

    def kind(self, pdf):
        self.calls += 1
        return self.on_kind()

    def parse(self, pdf):
        raise AssertionError("ticket CB : rien à lire")


def test_pdf_is_read_without_the_write_lock(tmp_path, write):
    lock, free = threading.Lock(), []

    def locked_write(fn):
        with lock:
            return write(fn)

    def on_kind():
        free.append(lock.acquire(blocking=False))
        lock.release()
        return "cb_slip"
    sync_once(cfg(), locked_write, tmp_path / "r", [Parser(on_kind)], FakeImap({LABEL: (7, {1: make_mail(1)})}))
    assert free == [True, True]


def test_known_files_are_not_read_again(tmp_path, write):
    parser = Parser(lambda: "cb_slip")
    boxes = {LABEL: (7, {1: make_mail(1)})}
    sync_once(cfg(), write, tmp_path / "r", [parser], FakeImap(boxes))
    assert parser.calls == 2
    boxes = {LABEL: (8, {1: make_mail(1), 2: make_mail(1, "<transfere@test>")})}      # renumérotation, puis transfert
    sync_once(cfg(), write, tmp_path / "r", [parser], FakeImap(boxes))
    assert parser.calls == 2


@pytest.mark.parametrize("where", ["avant la lecture", "pendant la lecture"])
def test_stopped_pass_writes_nothing_more(tmp_path, write, where):
    """« Déconnecter » : plus aucun message lu ni rangé, connexion IMAP fermée, pas de « relève réussie »."""
    stop = threading.Event()
    imap = FakeImap({LABEL: (7, {n: make_mail(n) for n in range(1, 6)}), OTHER: (9, {1: make_mail(6)})})
    calls = []

    def on_kind():
        calls.append(1)
        if len(calls) == (2 if where == "avant la lecture" else 3):     # deux pièces jointes par message
            stop.set()
        return "cb_slip"
    result = sync_once(BOTH, write, tmp_path / "r", [Parser(on_kind)], imap, should_stop=stop.is_set)
    expected = 0 if where == "avant la lecture" else 1
    assert result == {"messages": expected, "files": 2 * expected, "error": None}
    assert rows(write, "SELECT last_uid, last_success_at FROM mail_sync WHERE store = 'superu'") == [(expected, None)]
    assert len([c for c in imap.commands if c[0] == "FETCH"]) == expected + 1
    assert imap.commands[-1] == ("logout",)
