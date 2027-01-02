import sqlite3
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")

SCHEMA_VERSION = 17
BUSY_TIMEOUT_S = 30     # une écriture d'onglet attend la fin d'une ré-analyse au lieu d'échouer

_MIGRATE_2_TO_3 = """
BEGIN;
ALTER TABLE transactions ADD COLUMN classified_by TEXT NULL
    CHECK(classified_by IN ('manual','rule','pair','model'));
ALTER TABLE transactions ADD COLUMN confidence REAL NULL;
ALTER TABLE transactions ADD COLUMN suggested_category_id INTEGER NULL REFERENCES categories(id);
ALTER TABLE transactions ADD COLUMN suggestion_reason TEXT NULL;
UPDATE transactions SET classified_by = 'manual' WHERE manual = 1;
UPDATE transactions SET classified_by = 'rule' WHERE manual = 0 AND rule_id IS NOT NULL;
UPDATE transactions SET classified_by = 'pair' WHERE mirror_of IS NOT NULL
    AND (SELECT s.category_id FROM transactions s WHERE s.id = transactions.mirror_of) IS NOT NULL;
PRAGMA user_version = 3;
COMMIT;
"""

# 3 -> 4 : nombre d'opérations similaires derrière une suggestion (affiché et pris en compte par la validation groupée)
_MIGRATE_3_TO_4 = """
BEGIN;
ALTER TABLE transactions ADD COLUMN suggestion_support INTEGER NULL;
PRAGMA user_version = 4;
COMMIT;
"""

# 4 -> 5 : catégories du seed supprimées ou renommées par l'utilisateur (le seed ne les recrée pas)
_MIGRATE_4_TO_5 = """
BEGIN;
CREATE TABLE IF NOT EXISTS seed_dismissed (
    name TEXT NOT NULL,
    parent_name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(name, parent_name)
);
PRAGMA user_version = 5;
COMMIT;
"""


# 5 -> 6 : sources externes (Enable Banking) et origine des opérations
_MIGRATE_5_TO_6 = """
BEGIN;
ALTER TABLE transactions ADD COLUMN source TEXT NOT NULL DEFAULT 'pdf';
CREATE TABLE bank_links (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    session_id TEXT UNIQUE NOT NULL,
    aspsp_name TEXT NOT NULL,
    aspsp_country TEXT NOT NULL,
    valid_until TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','expired','replaced','revoked')),
    created_at TEXT NOT NULL,
    last_error TEXT,
    retry_after TEXT
);

CREATE TABLE bank_auth_states (
    state TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE TABLE external_accounts (
    id INTEGER PRIMARY KEY,
    link_id INTEGER NOT NULL REFERENCES bank_links(id),
    uid TEXT NOT NULL,
    identification_hash TEXT,
    iban TEXT,
    name TEXT,
    currency TEXT,
    cash_account_type TEXT,
    account_id INTEGER NULL REFERENCES accounts(id),
    ignored INTEGER NOT NULL DEFAULT 0,
    last_sync_at TEXT,
    balance_cents INTEGER,
    balance_date TEXT,
    balance_gap_cents INTEGER,
    accepted_gap_cents INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);

CREATE TABLE external_transactions (
    transaction_id INTEGER PRIMARY KEY REFERENCES transactions(id) ON DELETE CASCADE,
    raw_json TEXT NOT NULL
);

CREATE TABLE sync_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    trigger TEXT NOT NULL,
    added INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    message TEXT
);

CREATE INDEX idx_transactions_source_account ON transactions(source, account_id, op_date);
PRAGMA user_version = 6;
COMMIT;
"""

# 6 -> 7 : suivi des portefeuilles Solana
_MIGRATE_6_TO_7 = """
BEGIN;
CREATE TABLE wallets (
    id INTEGER PRIMARY KEY,
    address TEXT UNIQUE NOT NULL,
    label TEXT NOT NULL,
    savings_category_id INTEGER NULL REFERENCES categories(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    last_sync_at TEXT,
    last_error TEXT
);
CREATE TABLE wallet_snapshots (
    id INTEGER PRIMARY KEY,
    wallet_id INTEGER NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    taken_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ok','error')),
    total_eur_cents INTEGER,
    unpriced_count INTEGER NOT NULL DEFAULT 0,
    message TEXT
);
CREATE TABLE wallet_positions (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL REFERENCES wallet_snapshots(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('sol','token','stake')),
    mint TEXT, symbol TEXT, name TEXT,
    amount TEXT NOT NULL, decimals INTEGER,
    price_eur TEXT, price_source TEXT, value_eur_cents INTEGER,
    stake_account TEXT, vote_account TEXT,
    stake_state TEXT CHECK(stake_state IN ('activating','active','deactivating','inactive'))
);
CREATE TABLE validator_labels (vote_account TEXT PRIMARY KEY, label TEXT NOT NULL);
CREATE TABLE hidden_mints (mint TEXT PRIMARY KEY);
CREATE INDEX idx_wallet_snapshots_wallet ON wallet_snapshots(wallet_id, taken_at);
CREATE INDEX idx_wallet_positions_snapshot ON wallet_positions(snapshot_id);
PRAGMA user_version = 7;
COMMIT;
"""

# 7 -> 8 : tickets de caisse (reçus Gmail ou déposés), rayons, état de la relève
_MIGRATE_7_TO_8 = """
BEGIN;
CREATE TABLE aisle_families (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    position INTEGER NOT NULL
);

CREATE TABLE aisles (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    name TEXT NOT NULL,
    family_id INTEGER NULL REFERENCES aisle_families(id),
    UNIQUE(store, name)
);

CREATE TABLE receipts (
    id INTEGER PRIMARY KEY,
    store TEXT NOT NULL,
    stamp TEXT NULL,
    sha256 TEXT UNIQUE NOT NULL,
    stored_path TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('imap','upload')),
    message_id TEXT NULL UNIQUE,
    shop TEXT NULL,
    purchased_at TEXT NULL,
    total_cents INTEGER NULL,
    status TEXT NOT NULL CHECK(status IN ('ok','error','pending_parser')),
    message TEXT NULL,
    tx_key TEXT NULL,
    link_mode TEXT NULL CHECK(link_mode IN ('auto','manual')),
    link_broken INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL
);

CREATE INDEX idx_receipts_tx_key ON receipts(tx_key);

CREATE TABLE receipt_slips (
    id INTEGER PRIMARY KEY,
    sha256 TEXT UNIQUE NOT NULL,
    stored_path TEXT NOT NULL,
    stamp TEXT NULL,
    receipt_id INTEGER NULL REFERENCES receipts(id)
);

CREATE TABLE receipt_lines (
    receipt_id INTEGER NOT NULL REFERENCES receipts(id),
    rank INTEGER NOT NULL,
    aisle_id INTEGER NULL REFERENCES aisles(id),
    label TEXT NOT NULL,
    quantity REAL NOT NULL,
    unit_cents INTEGER NULL,
    amount_cents INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('item','discount')),
    PRIMARY KEY(receipt_id, rank)
);

CREATE TABLE receipt_payments (
    receipt_id INTEGER NOT NULL REFERENCES receipts(id),
    rank INTEGER NOT NULL,
    method TEXT NOT NULL CHECK(method IN ('card','meal_voucher','voucher','cash','other')),
    amount_cents INTEGER NOT NULL,
    PRIMARY KEY(receipt_id, rank)
);

CREATE TABLE mail_sync (
    label TEXT PRIMARY KEY,
    store TEXT NOT NULL,
    uidvalidity INTEGER NULL,
    last_uid INTEGER NOT NULL DEFAULT 0,
    last_success_at TEXT NULL,
    last_attempt_at TEXT NULL,
    last_error TEXT NULL
);

PRAGMA user_version = 8;
COMMIT;
"""


# 8 -> 9 : solde d'un livret saisi à la main
_MIGRATE_8_TO_9 = """
BEGIN;
CREATE TABLE balance_overrides (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
PRAGMA user_version = 9;
COMMIT;
"""

# 9 -> 10 : cryptos regroupées (ex. Altcoins) dans la répartition
_MIGRATE_9_TO_10 = """
BEGIN;
CREATE TABLE crypto_groups (asset_key TEXT PRIMARY KEY, group_name TEXT NOT NULL);
PRAGMA user_version = 10;
COMMIT;
"""

# 10 -> 11 : tickets supprimés, que la relève ne doit pas réimporter (`origin_sha` : ticket supprimé d'où vient la clé)
_MIGRATE_10_TO_11 = """
BEGIN;
CREATE TABLE receipt_tombstones (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('sha256','message_id')),
    origin_sha TEXT NOT NULL,
    deleted_at TEXT NOT NULL
);
PRAGMA user_version = 11;
COMMIT;
"""

# 11 -> 12 : comptes Kraken suivis comme les portefeuilles (relevés et positions partagés)
_MIGRATE_11_TO_12 = """
BEGIN;
ALTER TABLE wallets ADD COLUMN provider TEXT NOT NULL DEFAULT 'solana' CHECK(provider IN ('solana','kraken'));
PRAGMA user_version = 12;
COMMIT;
"""

# 12 -> 13 : objectifs de budget mensuels datés
_MIGRATE_12_TO_13 = """
BEGIN;
CREATE TABLE budget_targets (
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    effective_from TEXT NOT NULL,
    monthly_cents INTEGER NULL CHECK(monthly_cents IS NULL OR monthly_cents >= 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY(category_id, effective_from)
);
PRAGMA user_version = 13;
COMMIT;
"""

# 13 -> 14 : fournisseur Trade Republic et positions boursières. SQLite ne modifie pas un CHECK : on
# reconstruit les tables. À lancer clés étrangères désactivées (sinon DROP TABLE wallets supprimerait
# en cascade tous les relevés) ; wallet_snapshots n'est pas touchée, sa référence suit le nom « wallets ».
_MIGRATE_13_TO_14 = """
BEGIN;
CREATE TABLE wallets_new (
    id INTEGER PRIMARY KEY,
    address TEXT UNIQUE NOT NULL,
    label TEXT NOT NULL,
    savings_category_id INTEGER NULL REFERENCES categories(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    last_sync_at TEXT,
    last_error TEXT,
    provider TEXT NOT NULL DEFAULT 'solana' CHECK(provider IN ('solana','kraken','traderepublic'))
);
INSERT INTO wallets_new(id, address, label, savings_category_id, created_at, last_sync_at, last_error, provider)
    SELECT id, address, label, savings_category_id, created_at, last_sync_at, last_error, provider FROM wallets;
DROP TABLE wallets;
ALTER TABLE wallets_new RENAME TO wallets;
CREATE TABLE wallet_positions_new (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL REFERENCES wallet_snapshots(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('sol','token','stake','security','cash')),
    mint TEXT, symbol TEXT, name TEXT,
    amount TEXT NOT NULL, decimals INTEGER,
    price_eur TEXT, price_source TEXT, value_eur_cents INTEGER,
    stake_account TEXT, vote_account TEXT,
    stake_state TEXT CHECK(stake_state IN ('activating','active','deactivating','inactive'))
);
INSERT INTO wallet_positions_new(id, snapshot_id, kind, mint, symbol, name, amount, decimals, price_eur,
                                 price_source, value_eur_cents, stake_account, vote_account, stake_state)
    SELECT id, snapshot_id, kind, mint, symbol, name, amount, decimals, price_eur,
           price_source, value_eur_cents, stake_account, vote_account, stake_state FROM wallet_positions;
DROP TABLE wallet_positions;
ALTER TABLE wallet_positions_new RENAME TO wallet_positions;
CREATE INDEX idx_wallet_positions_snapshot ON wallet_positions(snapshot_id);
PRAGMA user_version = 14;
"""


# 14 -> 15 : réponses et état des fiches de l'onglet Fiscalité
_MIGRATE_14_TO_15 = """
BEGIN;
CREATE TABLE tax_marks (
    income_year INTEGER NOT NULL,          -- année des revenus (celle du fichier de règles)
    topic TEXT NOT NULL,                   -- identifiant de la fiche dans app/fiscal/regles_<année>.toml
    answer TEXT NULL,
    status TEXT NULL CHECK(status IN ('done','not_concerned')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(income_year, topic)
);
PRAGMA user_version = 15;
COMMIT;
"""

# 15 -> 16 : historique Kraken importé (« Registres »)
_MIGRATE_15_TO_16 = """
BEGIN;
CREATE TABLE kraken_ledger (
    wallet_id INTEGER NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    txid TEXT NOT NULL,                    -- identifiant Kraken de la ligne : un fichier redéposé ne crée pas de doublon
    refid TEXT NOT NULL,                   -- commun aux lignes d'une même opération
    at TEXT NOT NULL,
    type TEXT NOT NULL,
    subtype TEXT NOT NULL,
    asset TEXT NOT NULL,
    amount TEXT NOT NULL,
    fee TEXT NOT NULL,
    price_eur TEXT NULL,                   -- cours public du moment, là où l'opération n'a pas d'euros
    PRIMARY KEY(wallet_id, txid)
);
PRAGMA user_version = 16;
COMMIT;
"""

# 16 -> 17 : mois de prise en compte d'une opération
_MIGRATE_16_TO_17 = """
BEGIN;
ALTER TABLE transactions ADD COLUMN moved_to TEXT NULL;
ALTER TABLE transactions ADD COLUMN budget_date TEXT GENERATED ALWAYS AS (COALESCE(moved_to, op_date)) VIRTUAL;
CREATE INDEX idx_transactions_budget_date ON transactions(budget_date);
CREATE TABLE month_overrides (
    tx_key TEXT PRIMARY KEY,
    month TEXT NOT NULL CHECK(month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]')
);
PRAGMA user_version = 17;
COMMIT;
"""


def _migrate_13_to_14(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys=OFF")     # sans effet dans une transaction : donc avant le script
    try:
        if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
            raise RuntimeError("migration 13 -> 14 : impossible de désactiver les clés étrangères")
        conn.executescript(_MIGRATE_13_TO_14)   # transaction laissée ouverte, validée après contrôle
        orphelines = 0
        for table in ("wallets", "wallet_snapshots", "wallet_positions"):
            orphelines += len(conn.execute(f"PRAGMA foreign_key_check({table})").fetchall())
        if orphelines:
            conn.rollback()
            raise RuntimeError(f"migration 13 -> 14 : {orphelines} référence(s) orpheline(s) dans les portefeuilles")
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("PRAGMA foreign_keys=ON")


def connect(path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Ouvre la base ; crée le schéma si user_version vaut 0, migre une base plus ancienne.

    `check_same_thread=False` : connexion ouverte dans un thread et utilisée (séquentiellement) dans un
    autre, comme une dépendance FastAPI par requête.
    """
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S, check_same_thread=check_same_thread)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        conn.close()
        raise RuntimeError(f"schéma de base inconnu (user_version={version} > {SCHEMA_VERSION})")
    if version == 0:
        schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
        conn.executescript(schema)
        return conn
    try:
        if version == 1:    # 1 -> 2 : message persistant d'une section (ex. collision d'identités)
            conn.executescript("BEGIN; ALTER TABLE sections ADD COLUMN message TEXT; PRAGMA user_version = 2; COMMIT;")
            version = 2
        if version == 2:    # 2 -> 3 : origine et confiance du classement
            conn.executescript(_MIGRATE_2_TO_3)
            version = 3
        if version == 3:    # 3 -> 4 : nombre d'opérations similaires d'une suggestion
            conn.executescript(_MIGRATE_3_TO_4)
            version = 4
        if version == 4:    # 4 -> 5 : catégories du seed écartées par l'utilisateur
            conn.executescript(_MIGRATE_4_TO_5)
            version = 5
        if version == 5:    # 5 -> 6 : sources externes (Enable Banking)
            conn.executescript(_MIGRATE_5_TO_6)
            version = 6
        if version == 6:    # 6 -> 7 : portefeuilles Solana
            conn.executescript(_MIGRATE_6_TO_7)
            version = 7
        if version == 7:    # 7 -> 8 : tickets de caisse
            conn.executescript(_MIGRATE_7_TO_8)
            version = 8
        if version == 8:    # 8 -> 9 : solde d'un livret saisi à la main
            conn.executescript(_MIGRATE_8_TO_9)
            version = 9
        if version == 9:    # 9 -> 10 : cryptos regroupées
            conn.executescript(_MIGRATE_9_TO_10)
            version = 10
        if version == 10:   # 10 -> 11 : tickets supprimés
            conn.executescript(_MIGRATE_10_TO_11)
            version = 11
        if version == 11:   # 11 -> 12 : comptes Kraken
            conn.executescript(_MIGRATE_11_TO_12)
            version = 12
        if version == 12:   # 12 -> 13 : objectifs de budget
            conn.executescript(_MIGRATE_12_TO_13)
            version = 13
        if version == 13:   # 13 -> 14 : fournisseur Trade Republic
            _migrate_13_to_14(conn)
            version = 14
        if version == 14:   # 14 -> 15 : suivi de la déclaration de revenus
            conn.executescript(_MIGRATE_14_TO_15)
            version = 15
        if version == 15:   # 15 -> 16 : historique Kraken importé
            conn.executescript(_MIGRATE_15_TO_16)
            version = 16
        if version == 16:   # 16 -> 17 : mois de prise en compte
            conn.executescript(_MIGRATE_16_TO_17)
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        conn.close()
        raise
    return conn


def transactional(fn: Callable[[sqlite3.Connection], T]) -> Callable[[sqlite3.Connection], T]:
    """Enveloppe `fn` (qui ne valide pas) dans une transaction : validée si elle réussit, annulée sinon.

    IMMEDIATE : le verrou d'écriture s'attend dès l'ouverture. Une transaction qui lit d'abord et n'écrit
    qu'ensuite échouerait aussitôt (« database is locked ») si une autre écrit entre-temps, sans aucune attente.
    """
    def run(conn: sqlite3.Connection) -> T:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(conn)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise
    return run
