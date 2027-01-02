BEGIN;

CREATE TABLE accounts (
    id INTEGER PRIMARY KEY,
    number TEXT UNIQUE NOT NULL,
    label TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('checking','savings','exchange','wallet')),
    source TEXT NOT NULL DEFAULT 'pdf'
);

CREATE TABLE documents (
    id INTEGER PRIMARY KEY,
    sha256 TEXT UNIQUE NOT NULL,
    filename TEXT,
    stored_path TEXT NOT NULL,
    parser TEXT NOT NULL,
    statement_date TEXT,
    imported_at TEXT NOT NULL
);

CREATE TABLE sections (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    statement_date TEXT NOT NULL,
    opening_cents INTEGER,
    closing_cents INTEGER,
    gap_cents INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ok','error','conflict','superseded')),
    content_hash TEXT NOT NULL,
    message TEXT
);

CREATE TABLE categories (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    parent_id INTEGER NULL REFERENCES categories(id),
    kind TEXT NOT NULL CHECK(kind IN ('expense','income','savings')),
    UNIQUE(name, parent_id)
);

CREATE TABLE rules (
    id INTEGER PRIMARY KEY,
    pattern TEXT NOT NULL,
    match TEXT NOT NULL CHECK(match IN ('contains','startswith','regex')),
    direction TEXT NULL CHECK(direction IN ('debit','credit')),
    account_id INTEGER NULL REFERENCES accounts(id),
    category_id INTEGER NOT NULL REFERENCES categories(id),
    priority INTEGER NOT NULL
);

CREATE TABLE transactions (
    id INTEGER PRIMARY KEY,
    -- nullable: future non-PDF sources (exchange/wallet) have no section
    section_id INTEGER REFERENCES sections(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    tx_key TEXT UNIQUE NOT NULL,
    op_date TEXT NOT NULL,
    value_date TEXT,
    label TEXT NOT NULL,
    label_norm TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    category_id INTEGER NULL REFERENCES categories(id),
    rule_id INTEGER NULL REFERENCES rules(id),
    manual INTEGER NOT NULL DEFAULT 0,
    mirror_of INTEGER NULL REFERENCES transactions(id),
    classified_by TEXT NULL CHECK(classified_by IN ('manual','rule','pair','model')),
    confidence REAL NULL,
    suggested_category_id INTEGER NULL REFERENCES categories(id),
    suggestion_reason TEXT NULL,
    suggestion_support INTEGER NULL,
    source TEXT NOT NULL DEFAULT 'pdf'
);

CREATE TABLE manual_overrides (
    tx_key TEXT PRIMARY KEY,
    category_id INTEGER NOT NULL REFERENCES categories(id)
);

-- Catégories du seed supprimées ou renommées par l'utilisateur : le seed ne les recrée pas
-- (parent_name '' pour une racine).
CREATE TABLE seed_dismissed (
    name TEXT NOT NULL,
    parent_name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(name, parent_name)
);

-- Sources externes (v6) : connexion bancaire Enable Banking, comptes distants, synchros.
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
-- fin v6

-- Portefeuilles Solana (v7)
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
-- fin v7

CREATE INDEX idx_transactions_op_date ON transactions(op_date);
CREATE INDEX idx_transactions_category_id ON transactions(category_id);
CREATE INDEX idx_transactions_account_id ON transactions(account_id);

CREATE UNIQUE INDEX ux_categories_name_parent ON categories(name, COALESCE(parent_id, 0));
CREATE INDEX idx_transactions_section_id ON transactions(section_id);
CREATE INDEX idx_transactions_mirror_of ON transactions(mirror_of);
CREATE INDEX idx_sections_account_date ON sections(account_id, statement_date);

-- v8 : tickets de caisse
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
-- fin v8

-- v9 : solde d'un livret saisi à la main
CREATE TABLE balance_overrides (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
-- fin v9

-- v10 : cryptos regroupées (ex. Altcoins) dans la répartition
CREATE TABLE crypto_groups (asset_key TEXT PRIMARY KEY, group_name TEXT NOT NULL);
-- fin v10

-- v11 : tickets supprimés, que la relève ne doit pas réimporter
CREATE TABLE receipt_tombstones (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('sha256','message_id')),
    origin_sha TEXT NOT NULL,
    deleted_at TEXT NOT NULL
);
-- fin v11

-- v12 : comptes Kraken suivis comme les portefeuilles (provider)
ALTER TABLE wallets ADD COLUMN provider TEXT NOT NULL DEFAULT 'solana' CHECK(provider IN ('solana','kraken'));
-- fin v12

-- v13 : objectifs de budget mensuels, datés (l'objectif d'un mois est la ligne la plus récente qui le précède)
CREATE TABLE budget_targets (
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    effective_from TEXT NOT NULL,          -- 'AAAA-MM'
    monthly_cents INTEGER NULL CHECK(monthly_cents IS NULL OR monthly_cents >= 0),   -- NULL : plus d'objectif
    created_at TEXT NOT NULL,
    PRIMARY KEY(category_id, effective_from)
);
-- fin v13

-- v14 : fournisseur Trade Republic et genres de position boursière (reconstruction des tables)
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
-- fin v14

-- v15 : déclaration de revenus, réponse et état de chaque fiche de l'onglet Fiscalité
CREATE TABLE tax_marks (
    income_year INTEGER NOT NULL,          -- année des revenus (celle du fichier de règles)
    topic TEXT NOT NULL,                   -- identifiant de la fiche dans app/fiscal/regles_<année>.toml
    answer TEXT NULL,
    status TEXT NULL CHECK(status IN ('done','not_concerned')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(income_year, topic)
);
-- fin v15

-- v16 : historique Kraken importé (« Registres »)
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
-- fin v16

-- v17 : mois de prise en compte. `op_date` reste la date du relevé ; `budget_date`, lue par les analyses mensuelles,
-- en diffère si l'utilisateur compte l'opération dans un autre mois (`month_overrides`, dont `moved_to` est dérivé).
ALTER TABLE transactions ADD COLUMN moved_to TEXT NULL;
ALTER TABLE transactions ADD COLUMN budget_date TEXT GENERATED ALWAYS AS (COALESCE(moved_to, op_date)) VIRTUAL;
CREATE INDEX idx_transactions_budget_date ON transactions(budget_date);
CREATE TABLE month_overrides (
    tx_key TEXT PRIMARY KEY,
    month TEXT NOT NULL CHECK(month GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]')
);
-- fin v17

PRAGMA user_version = 17;

COMMIT;
