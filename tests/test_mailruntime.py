"""Runtime Gmail : source des identifiants, connexion testée, fichier 600, une seule relève (faux IMAP, aucun réseau)."""
import imaplib
import json
import os
import sqlite3
import stat
import threading
import time

import pytest

import app.receipts.mailruntime as mailruntime
from app.config import MailSettings
from app.receipts.mailruntime import (MailCredentialsInvalid, MailManagedByServer, MailNotConfigured, MailRuntime,
                                      MailUnreachable, mask_address, normalize)
from app.receipts.mailsync import MailSyncThread
from app.store.db import connect
from tests.test_mailsync import LABEL, FakeImap, ticket_mail

USER = "lecteur.fictif@example.test"
PASSWORD = "abcd efgh ijkl mnop"
LABELS = (("Libellé fictif", "superu"),)
SERVER = MailSettings(user="serveur@example.test", app_password="secret-serveur", labels=LABELS)


class FakeSyncer:
    """Fil de relève factice : enregistre démarrage, arrêt et passages."""

    def __init__(self, cfg, lock, log):
        self.cfg, self.lock, self.log = cfg, lock, log
        self.started = self.stopped = False
        self.ident = None
        self.resets = 0
        log.append(self)

    def start(self):
        assert not any(s.started and not s.stopped for s in self.log if s is not self), "deux relèves à la fois"
        self.started = True
        self.ident = id(self)

    def stop(self):
        self.stopped = True

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return self.started and not self.stopped

    def reset_state(self):
        assert not self.started or self.stopped, "remise à zéro pendant une relève"
        self.resets += 1

    def run_once(self):
        with self.lock:
            return {"messages": 0, "files": 0, "error": None, "user": self.cfg.user}


def runtime(tmp_path, server=None, imap=None, start=True):
    log = []
    rt = MailRuntime(server, lambda cfg, lock: FakeSyncer(cfg, lock, log), tmp_path / "gmail.json", labels=LABELS,
                     interval_min=5, connect=imap or FakeImap({"INBOX": (1, {})}))
    if start:
        rt.start()
    return rt, log


def test_mask_and_normalize():
    assert mask_address("lo.fictif@gmail.com") == "lo…@gmail.com"
    assert mask_address("ab@x.test") == "a…@x.test"
    assert mask_address(None) is None
    assert normalize("  a.b@example.test ", " abcd efgh\tijkl\nmnop ") == ("a.b@example.test", "abcdefghijklmnop")
    for user, pw in [("pas-une-adresse", "abcd"), ("léa.fictive@example.test", "abcd"), ("a@example.test", "abcd’efgh"), ("a@b", "abcd"), ("a@example.test", "   "), ("", "x")]:
        with pytest.raises(MailCredentialsInvalid):
            normalize(user, pw)


def test_disabled_without_credentials(tmp_path):
    rt, log = runtime(tmp_path)
    assert (rt.source, rt.enabled, rt.syncer, rt.thread, rt.address) == (None, False, None, None, None)
    assert rt.labels == LABELS and log == []
    with pytest.raises(MailNotConfigured):
        rt.run_once()


def test_server_settings_take_priority(tmp_path):
    (tmp_path / "gmail.json").write_text(json.dumps({"user": USER, "app_password": "x"}), encoding="utf-8")
    rt, log = runtime(tmp_path, server=SERVER)
    assert rt.source == "server" and rt.settings is SERVER and log[0].cfg is SERVER and log[0].started
    with pytest.raises(MailManagedByServer):
        rt.connect(USER, PASSWORD)
    with pytest.raises(MailManagedByServer):
        rt.disconnect()
    assert (tmp_path / "gmail.json").exists() and len(log) == 1


def test_connect_tests_login_then_writes_file_and_starts(tmp_path):
    imap = FakeImap({"INBOX": (1, {})})
    rt, log = runtime(tmp_path, imap=imap)
    rt.connect(f"  {USER} ", PASSWORD)
    assert imap.commands == [("connect",), ("login",), ("select", "INBOX", True), ("logout",)]
    path = tmp_path / "gmail.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"user": USER, "app_password": "abcdefghijklmnop"}
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not (tmp_path / "gmail.json.tmp").exists()
    assert rt.source == "app" and rt.enabled and rt.address == "le…@example.test"
    [syncer] = log
    assert syncer.started and rt.thread is syncer and syncer.cfg.labels == LABELS and syncer.cfg.interval_min == 5
    assert rt.run_once()["user"] == USER


def test_connect_without_thread_start_keeps_manual_pass(tmp_path):
    rt, log = runtime(tmp_path, start=False)
    rt.connect(USER, PASSWORD)
    assert rt.thread is None and not log[0].started and rt.run_once()["error"] is None


@pytest.mark.parametrize("imap, error", [
    (FakeImap({"INBOX": (1, {})}, login_error=imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid")),
     MailCredentialsInvalid),
    (FakeImap({}), MailCredentialsInvalid),                         # INBOX refusée
    (FakeImap({"INBOX": (1, {})}, login_error=imaplib.IMAP4.abort("coupure")), MailUnreachable),
])
def test_connect_failure_writes_nothing(tmp_path, imap, error):
    rt, log = runtime(tmp_path, imap=imap)
    with pytest.raises(error) as info:
        rt.connect(USER, PASSWORD)
    assert "abcd" not in str(info.value) and USER not in str(info.value)
    assert not (tmp_path / "gmail.json").exists() and not (tmp_path / "gmail.json.tmp").exists()
    assert rt.source is None and log == []
    assert imap.commands[-1] == ("logout",)


def test_connect_network_failure(tmp_path):
    def unreachable(*args, **kwargs):
        raise OSError("réseau indisponible")
    rt, log = runtime(tmp_path, imap=unreachable)
    with pytest.raises(MailUnreachable):
        rt.connect(USER, PASSWORD)
    assert not (tmp_path / "gmail.json").exists() and log == []


def test_write_failure_leaves_no_tmp_and_keeps_previous(tmp_path, monkeypatch):
    rt, log = runtime(tmp_path)
    rt.connect(USER, PASSWORD)

    def broken_replace(src, dst):
        raise OSError("disque plein")
    monkeypatch.setattr(mailruntime.os, "replace", broken_replace)
    with pytest.raises(OSError):
        rt.connect("autre.fictif@example.test", "qrst uvwx yzab cdef")
    assert not (tmp_path / "gmail.json.tmp").exists()
    assert json.loads((tmp_path / "gmail.json").read_text(encoding="utf-8"))["user"] == USER
    assert rt.settings.user == USER and len(log) == 1 and not log[0].stopped


def test_reconnect_stops_old_thread_before_starting_new(tmp_path):
    rt, log = runtime(tmp_path)
    rt.connect(USER, PASSWORD)
    rt.connect("autre.fictif@example.test", "qrst uvwx yzab cdef")
    old, new = log
    assert old.stopped and new.started and rt.thread is new
    assert old.lock is new.lock            # verrou de passage commun : jamais deux passages simultanés
    assert isinstance(new.lock, type(threading.Lock()))


def test_disconnect_stops_and_deletes(tmp_path):
    rt, log = runtime(tmp_path)
    rt.connect(USER, PASSWORD)
    rt.disconnect()
    assert log[0].stopped and rt.thread is None and rt.syncer is None
    assert (rt.source, rt.enabled) == (None, False)
    assert not (tmp_path / "gmail.json").exists()
    with pytest.raises(MailNotConfigured):
        rt.run_once()
    rt.disconnect()                       # sans identifiants : sans effet


def test_restart_loads_saved_file(tmp_path):
    rt, _ = runtime(tmp_path)
    rt.connect(USER, PASSWORD)
    rt.stop()
    again, log = runtime(tmp_path)
    assert again.source == "app" and again.settings.user == USER and log[0].started


def test_unreadable_file_is_ignored(tmp_path):
    (tmp_path / "gmail.json").write_text("{pas du json", encoding="utf-8")
    rt, log = runtime(tmp_path)
    assert rt.source is None and log == []


def test_stop_prevents_further_start(tmp_path):
    rt, log = runtime(tmp_path)
    rt.connect(USER, PASSWORD)
    rt.stop()
    assert log[0].stopped and rt.thread is None
    rt.connect("autre.fictif@example.test", "qrst uvwx yzab cdef")
    assert not log[1].started and rt.thread is None


@pytest.mark.parametrize("user, pw", [("léa.fictive@example.test", PASSWORD), (USER, "abcd efgh ijkl mnoé"),
                                      (USER, "abcd’efgh ijkl mnop")])
def test_non_ascii_refused_before_imap(tmp_path, user, pw):
    imap = FakeImap({"INBOX": (1, {})})
    rt, log = runtime(tmp_path, imap=imap)
    with pytest.raises(MailCredentialsInvalid):
        rt.connect(user, pw)
    assert imap.commands == [] and not (tmp_path / "gmail.json").exists() and log == []


def test_stale_tmp_is_replaced_by_private_file(tmp_path):
    stale = tmp_path / "gmail.json.tmp"
    stale.write_text("reste", encoding="utf-8")
    if os.name == "posix":
        stale.chmod(0o644)
    rt, _ = runtime(tmp_path)
    rt.connect(USER, PASSWORD)
    assert not stale.exists()
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "gmail.json").stat().st_mode) == 0o600


def test_start_after_stop_rebuilds_thread(tmp_path, monkeypatch):
    """Vrais fils de relève : un fil arrêté n'est jamais redémarré (Thread.start deux fois lèverait)."""
    import app.receipts.mailsync as mailsync
    monkeypatch.setattr(mailsync, "sync_once", lambda *a, **k: {"messages": 0, "files": 0, "error": None})
    made = []

    def make(cfg, lock):
        made.append(mailsync.MailSyncThread(cfg, lambda fn: None, tmp_path, [], lock=lock))
        return made[-1]
    rt = MailRuntime(None, make, tmp_path / "gmail.json", labels=LABELS, connect=FakeImap({"INBOX": (1, {})}))
    rt.connect(USER, PASSWORD)
    rt.start()
    assert made[0].wait_pass(5)
    rt.stop()
    assert not made[0].is_alive()
    rt.start()
    assert len(made) == 2 and rt.thread is made[1] and made[1].is_alive() and made[1].wait_pass(5)
    rt.stop()
    assert not made[1].is_alive()


def test_stopped_thread_skips_pass_waiting_for_lock(tmp_path, monkeypatch):
    import app.receipts.mailsync as mailsync
    calls = []
    monkeypatch.setattr(mailsync, "sync_once", lambda *a, **k: calls.append(1) or {"messages": 1, "files": 0,
                                                                                    "error": None})
    lock = threading.Lock()
    lock.acquire()                         # un passage de la nouvelle relève est en cours
    thread = mailsync.MailSyncThread(SERVER, None, tmp_path, [], lock=lock)
    thread.start()
    thread.stop()                          # remplacée pendant qu'elle attend le verrou
    lock.release()
    thread.join(5)
    assert not thread.is_alive() and calls == []
    idle = mailsync.MailSyncThread(SERVER, None, tmp_path, [], lock=lock)
    idle.stop()
    assert idle.run_once() == {"messages": 0, "files": 0, "error": None} and calls == []   # contrôle sous verrou


# --- Changement de boîte et déconnexion --------------------------------------------------------

def test_state_is_reset_only_when_the_mailbox_changes(tmp_path):
    rt, log = runtime(tmp_path)
    rt.connect(USER, PASSWORD)
    assert log[0].resets == 1                       # boîte précédente inconnue
    rt.connect(USER.upper(), "qrst uvwx yzab cdef")
    assert log[1].resets == 0                       # même boîte, nouveau mot de passe : la relève continue
    rt.connect("autre.fictif@example.test", PASSWORD)
    assert log[2].resets == 1
    rt.disconnect()
    assert [s.resets for s in log] == [1, 0, 2]
    rt.stop()
    again, log = runtime(tmp_path)
    assert log == []
    again.connect(USER, PASSWORD)
    again.stop()
    _, log = runtime(tmp_path)
    assert [s.resets for s in log] == [0]           # redémarrage : on reprend où on en était


def test_failed_reset_does_not_prevent_disconnection(tmp_path, monkeypatch):
    rt, log = runtime(tmp_path)
    rt.connect(USER, PASSWORD)

    def locked(self):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(FakeSyncer, "reset_state", locked)
    rt.disconnect()
    assert not rt.enabled and not (tmp_path / "gmail.json").exists()


class SlowImap(FakeImap):
    def uid(self, command, *args):
        if command == "FETCH":
            time.sleep(0.02)
        return super().uid(command, *args)


@pytest.fixture
def mailbox(tmp_path):
    """Vraies relèves sur une base jetable ; `box["imap"]` : boîte servie à la prochaine connexion."""
    lock, box = threading.Lock(), {}

    def write(fn):
        with lock:
            conn = connect(tmp_path / "t.db")
            try:
                return fn(conn)
            finally:
                conn.close()

    def imap(*args, **kwargs):
        return box["imap"](box["messages"])
    box["count"] = lambda: write(lambda c: c.execute("SELECT COUNT(*) FROM receipts").fetchone()[0])
    box["state"] = lambda: write(lambda c: c.execute(
        "SELECT uidvalidity, last_uid, last_success_at, last_error FROM mail_sync").fetchall())
    box["runtime"] = MailRuntime(None, lambda cfg, pass_lock: MailSyncThread(cfg, write, tmp_path / "r", [], imap,
                                                                             pass_lock),
                                 tmp_path / "gmail.json", labels=((LABEL, "superu"),), connect=imap)
    yield box
    box["runtime"].stop()


def box_of(tag: str, count: int) -> dict:
    return {LABEL: (11, {n: ticket_mail(f"{tag}{n}") for n in range(1, count + 1)}), "INBOX": (1, {})}


def test_new_mailbox_is_read_from_its_first_message(mailbox):
    """Même libellé et même UIDVALIDITY dans les deux boîtes : les UID de l'une ne valent rien dans l'autre."""
    rt = mailbox["runtime"]
    mailbox |= {"imap": FakeImap, "messages": box_of("A", 5)}
    rt.connect("a@example.test", PASSWORD)
    assert rt.run_once()["messages"] == 5
    rt.disconnect()
    assert mailbox["state"]() == [(None, 0, None, None)]
    mailbox["messages"] = box_of("B", 7)
    rt.connect("b@example.test", PASSWORD)
    assert rt.run_once()["messages"] == 7 and mailbox["count"]() == 12
    mailbox["messages"] = box_of("A", 5)
    rt.connect("a@example.test", PASSWORD)              # sans déconnexion ; tout est relu, rien n'est doublé
    assert rt.run_once() == {"messages": 0, "files": 0, "error": None} and mailbox["count"]() == 12


@pytest.mark.parametrize("background", [True, False])
def test_disconnect_stops_the_pass_in_progress(mailbox, monkeypatch, background):
    """Le fil de fond comme « Relever maintenant » ; même si l'ancien passage n'est pas attendu, il n'écrit plus."""
    monkeypatch.setattr(mailruntime, "JOIN_TIMEOUT_S", 0)
    mailbox |= {"imap": SlowImap, "messages": box_of("C", 200)}
    rt = mailbox["runtime"]
    if background:
        rt.start()
    rt.connect("c@example.test", PASSWORD)
    syncer = rt.syncer
    manual = threading.Thread(target=syncer.run_once)
    if not background:
        manual.start()
    limit = time.monotonic() + 20
    while mailbox["count"]() < 3 and time.monotonic() < limit:
        time.sleep(0.01)
    rt.disconnect()
    fetched = mailbox["count"]()
    assert 3 <= fetched < 200
    (syncer if background else manual).join(20)
    assert mailbox["count"]() == fetched and mailbox["state"]() == [(None, 0, None, None)]
