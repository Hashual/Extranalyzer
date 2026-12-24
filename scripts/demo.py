"""Lance l'application sur une base de démonstration entièrement FICTIVE (développement de l'interface).

    .venv/Scripts/python scripts/demo.py [--port 8765] [--dir DOSSIER]

Quinze mois d'opérations inventées, livrets, portefeuilles, tickets de caisse et objectifs de budget. La base est
recréée à chaque lancement dans un dossier temporaire (ou `--dir`, qui doit être vide ou une démo précédente) ;
aucune vraie donnée n'est lue. Mot de passe : « demo ». L'application n'écoute que sur 127.0.0.1.
"""
import argparse
import random
import shutil
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from importlib import resources
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.auth import hash_password  # noqa: E402
from app.classify.normalize import normalize_label  # noqa: E402
from app.classify.seed import load_seed  # noqa: E402
from app.config import Settings  # noqa: E402
from app.receipts.aisles import aisle_id, load_aisle_seed  # noqa: E402
from app.sources.traderepublic.runtime import ADDRESSES  # noqa: E402
from app.store.db import connect  # noqa: E402

PASSWORD = "demo"
MARKER = "DEMO-EXTRANALYZER"        # présent dans le dossier : il peut être effacé et recréé
MONTHS = 15

# (libellé, catégorie « Racine/Enfant », jour du mois, montant en centimes)
MONTHLY = [
    ("PRLV SEPA AGENCE DUPRE LOYER", "Logement", 5, 68000),
    ("PRLV SEPA LUMEN ELECTRICITE", "Factures & abonnements/Énergie", 12, 6250),
    ("PRLV SEPA ZEDFIBRE INTERNET", "Factures & abonnements/Téléphonie/Internet", 8, 2999),
    ("PRLV SEPA ZEDMOBILE FORFAIT", "Factures & abonnements/Téléphonie/Internet", 15, 1199),
    ("PRLV SEPA STREAMFLIX", "Factures & abonnements/Streaming", 18, 1349),
    ("PRLV SEPA MUSICALI", "Factures & abonnements/Streaming", 21, 1099),
    ("PRLV SEPA FORMA SALLE DE SPORT", "Loisirs", 3, 2990),
    ("PRLV SEPA MARA ASSURANCE HABITATION", "Logement", 10, 1840),
    ("F COTIS CARTE", "Frais bancaires", 2, 450),
]
# (libellé, catégorie, nombre moyen par mois, montant min, montant max)
VARIABLE = [
    ("SUPERMARCHE U VILLEA", "Courses", 5.0, 1800, 9500),
    ("INTERMARCHE VILLEB", "Courses", 2.2, 900, 6200),
    ("BOULANGERIE MARTIN", "Courses", 6.0, 120, 980),
    ("PIZZERIA ROMA", "Restauration", 1.6, 1250, 3900),
    ("BURGER HALL", "Restauration", 1.8, 890, 2300),
    ("CAFE DES ARTS", "Restauration", 3.0, 220, 1150),
    ("STATION TOTEM", "Transport/Carburant", 1.7, 3500, 7200),
    ("TRAINS DE FRANCE", "Transport/Train", 0.9, 1900, 8900),
    ("PARKING CENTRE", "Transport/Péage/Parking", 1.3, 200, 1450),
    ("PHARMACIE DU PORT", "Santé", 0.9, 450, 4200),
    ("CINEMA LUX", "Loisirs", 0.9, 780, 2600),
    ("LIBRAIRIE PLUME", "Loisirs", 0.6, 890, 3900),
    ("VETIMENTS NOVA", "Shopping", 0.8, 1900, 11900),
    ("TECHNO SHOP", "Shopping", 0.35, 2900, 24900),
    ("FLEURS ET CADEAUX", "Cadeaux", 0.35, 1500, 6500),
]
UNKNOWN = ["SARL KORVAL", "ASSO LES TILLEULS", "MKTP 8842", "GARAGE PELLETIER"]     # sans règle : « À classer »


def _months(today: date) -> list[date]:
    first = today.replace(day=1)
    months = [first]
    for _ in range(MONTHS - 1):
        first = (first - timedelta(days=1)).replace(day=1)
        months.append(first)
    return months[::-1]


def _month_end(first: date) -> date:
    return (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)


def _operations(rng: random.Random, today: date) -> list[tuple[int, date, str, int]]:
    """(compte 1 courant / 2 livret A / 3 livret B, jour, libellé, centimes), sans dépasser aujourd'hui."""
    ops: list[tuple[int, date, str, int]] = []
    months = _months(today)
    for index, first in enumerate(months):
        end = _month_end(first)

        def day(n: int, last: date = end, start: date = first) -> date:
            return min(start + timedelta(days=n - 1), last)

        ops.append((1, day(28), "VIR SEPA SOCIETE ORION SALAIRE", 218000 + 6000 * (index >= 8)))
        for label, _, dom, cents in MONTHLY:
            if "STREAMFLIX" in label and index >= MONTHS - 4:
                cents = 1599                                   # hausse de tarif, à signaler
            if "LUMEN" in label:
                cents += rng.randint(-450, 450)
            ops.append((1, day(dom), label, -cents))
        winter = 1.0 + 0.35 * (first.month == 12) + 0.15 * (first.month in (7, 8))
        for label, _, mean, low, high in VARIABLE:
            count = int(mean * winter) + (rng.random() < (mean * winter) % 1)
            for _ in range(count):
                d = day(rng.randint(1, end.day))
                if d.weekday() < 4 and rng.random() < 0.35:    # davantage de dépenses en fin de semaine
                    d = min(d + timedelta(days=5 - d.weekday()), end)
                ops.append((1, d, f"PAIEMENT CB {d:%d%m} {label} CARTE 0000", -rng.randint(low, high)))
        if first.month in (2, 6, 10):
            ops.append((1, day(14), f"PAIEMENT CB {day(14):%d%m} {rng.choice(UNKNOWN)} CARTE 0000",
                        -rng.randint(1500, 18000)))
        if first.month == 9:
            ops.append((1, day(17), "PRLV SEPA DGFIP TAXE FONCIERE", -41200))
        if first.month in (1, 5, 11):                          # dépenses à examiner dans l'onglet Fiscalité
            ops.append((1, day(16), f"PAIEMENT CB {day(16):%d%m} FONDATION DES TILLEULS CARTE 0000", -3000))
        if first.month in (3, 9):
            ops.append((1, day(11), "PRLV SEPA URSSAF CESU MENAGE", -8400))
        if first.month in (2, 5, 8, 11):
            ops.append((1, day(9), "VIR SEPA KRAKEN DEMO", -20000))
        if first.month == 10:
            ops.append((1, day(22), "VIR DE KRAKEN DEMO", 15000))
        if index % 3 == 1:
            ops.append((1, day(20), "VIR INST M FICTIF REMBOURSEMENT", rng.randint(1500, 6000)))
        for account, amount, label in ((2, 25000, "LIVRET BLEU"), (3, 5000, "LIVRET JEUNE")):
            ops.append((1, day(29), f"VIR VERS {label}", -amount))
            ops.append((account, day(29), "VIR DE C/C EUROCOMPTE", amount))
        if first.month == 8:
            ops.append((2, day(6), "VIR VERS C/C EUROCOMPTE", -60000))
            ops.append((1, day(6), "VIR DE LIVRET BLEU", 60000))
        if first.month == 12:
            ops.append((2, day(31), "INTERETS CREDITEURS", 18450))
    last = months[-1]
    twice = min(last + timedelta(days=8), today)               # débit en double, à signaler
    ops += [(1, twice, f"PAIEMENT CB {twice:%d%m} TECHNO SHOP CARTE 0000", -8990)] * 2
    return sorted((o for o in ops if o[1] <= today), key=lambda o: (o[1], o[0], o[2]))


def _category_ids(conn) -> dict[str, int]:
    return {(f"{parent}/{name}" if parent else name): cid for cid, name, parent in conn.execute(
        "SELECT c.id, c.name, p.name FROM categories c LEFT JOIN categories p ON p.id = c.parent_id")}


def _insert_operations(conn, ops, today: date) -> None:
    accounts = [("00000000001", "C/C EUROCOMPTE DEMO", "checking", 145000),
                ("00000000002", "LIVRET BLEU", "savings", 620000),
                ("00000000003", "LIVRET JEUNE", "savings", 95000)]
    for number, label, kind, _ in accounts:
        conn.execute("INSERT INTO accounts(number, label, kind) VALUES (?, ?, ?)", (number, label, kind))
    balance = {i + 1: opening for i, (*_, opening) in enumerate(accounts)}
    rank = 0
    for first in _months(today):
        end = _month_end(first)
        month_ops = [o for o in ops if first <= o[1] <= end]
        closed = end < today
        document = conn.execute(
            "INSERT INTO documents(sha256, filename, stored_path, parser, statement_date, imported_at) "
            "VALUES (?, ?, ?, 'demo', ?, ?)",
            (f"demo-{first}", f"releve-demo-{first:%Y-%m}.pdf", f"demo-{first}.pdf", end.isoformat(),
             datetime.combine(end, datetime.min.time(), timezone.utc).isoformat())).lastrowid if closed else None
        for account in balance:
            mine = [o for o in month_ops if o[0] == account]
            closing = balance[account] + sum(o[3] for o in mine)
            section = conn.execute(
                "INSERT INTO sections(document_id, account_id, statement_date, opening_cents, closing_cents, "
                "gap_cents, status, content_hash) VALUES (?, ?, ?, ?, ?, 0, 'ok', ?)",
                (document, account, end.isoformat(), balance[account], closing,
                 f"demo-{first}-{account}")).lastrowid if closed else None
            balance[account] = closing
            for _, day, label, cents in mine:
                rank += 1
                conn.execute(
                    "INSERT INTO transactions(section_id, account_id, tx_key, op_date, value_date, label, label_norm, "
                    "amount_cents, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (section, account, f"demo-{rank}", day.isoformat(), day.isoformat(), label, normalize_label(label),
                     cents, "pdf" if closed else "enablebanking"))


def _insert_rules(conn, categories: dict[str, int]) -> None:
    rules = [(label.removeprefix("PRLV SEPA "), path) for label, path, *_ in MONTHLY if label.startswith("PRLV")]
    rules += [(label, path) for label, path, *_ in VARIABLE]
    rules += [("ORION SALAIRE", "Revenus/Salaire"), ("DGFIP", "Impôts & taxes"),
              ("FICTIF REMBOURSEMENT", "Revenus/Remboursements de proches"), ("KRAKEN DEMO", "Épargne/Kraken"),
              ("URSSAF CESU", "Divers"), ("FONDATION DES TILLEULS", "Divers")]
    for pattern, path in rules:
        conn.execute("INSERT INTO rules(pattern, match, category_id, priority) VALUES (?, 'contains', ?, 100)",
                     (pattern, categories[path]))


def _insert_wallets(conn, rng: random.Random, today: date, categories: dict[str, int]) -> None:
    wallets = [("DemoSo1anaAdresse11111111111111111111111111", "Portefeuille démo", "solana",
                [("sol", "So11111111111111111111111111111111111111112", "SOL", "Solana", 100000),
                 ("stake", "DemoStake", "SOL", "Solana en staking", 40000),
                 ("token", "DemoUsdc", "USDC", "Dollar démo", 32000)]),
               ("kraken-demo", "Kraken", "kraken",
                [("token", "kraken:BTC", "BTC", "Bitcoin", 260000), ("token", "kraken:ETH", "ETH", "Ether", 90000)]),
               (ADDRESSES["pea"], "PEA", "traderepublic",
                [("security", "FR0000000001", "ETF MONDE", "ETF Monde démo", 410000)]),
               (ADDRESSES["cto"], "Compte-titres", "traderepublic",
                [("security", "FR0000000002", "ACTIONS", "Actions démo", 85000)])]
    for address, label, provider, positions in wallets:
        wallet = conn.execute(
            "INSERT INTO wallets(address, label, savings_category_id, created_at, last_sync_at, provider) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (address, label, categories.get("Épargne/Kraken") if provider == "kraken" else None,
             (today - timedelta(days=240)).isoformat(), datetime.now(timezone.utc).isoformat(), provider)).lastrowid
        factor = 0.8
        for back in range(240, -1, -1):
            factor = max(0.4, factor * (1 + rng.gauss(0.0012, 0.018 if provider != "traderepublic" else 0.006)))
            taken = datetime.combine(today - timedelta(days=back), datetime.min.time(), timezone.utc)
            values = [int(p[4] * factor) for p in positions]
            snapshot = conn.execute(
                "INSERT INTO wallet_snapshots(wallet_id, taken_at, status, total_eur_cents) VALUES (?, ?, 'ok', ?)",
                (wallet, taken.isoformat(), sum(values))).lastrowid
            for (kind, mint, symbol, name, _), cents in zip(positions, values, strict=True):
                conn.execute(
                    "INSERT INTO wallet_positions(snapshot_id, kind, mint, symbol, name, amount, price_eur, "
                    "price_source, value_eur_cents) VALUES (?, ?, ?, ?, ?, '10', ?, 'demo', ?)",
                    (snapshot, kind, mint, symbol, name, f"{cents / 1000:.4f}", cents))


def _insert_receipts(conn, rng: random.Random) -> None:
    articles = [("LAITS ET DERIVES", "LAIT DEMI ECREME", 119), ("FRUITS ET LEGUMES", "POMMES", 289),
                ("BOUCHERIE FRAICHE PREEMB", "POULET FERMIER", 899), ("OEUFS", "OEUFS X12", 345),
                ("FROMAGE LS", "COMTE 12 MOIS", 612), ("LEGUMES", "CAROTTES", 199),
                ("POISSONNERIE", "FILET DE LIEU", 1090), ("RAYON MYSTERE", "ARTICLE SANS RAYON", 450)]
    debits = conn.execute("SELECT tx_key, op_date, -amount_cents FROM transactions "
                          "WHERE label LIKE '%SUPERMARCHE U%' ORDER BY op_date").fetchall()
    for number, (tx_key, day, total) in enumerate(debits):
        receipt = conn.execute(
            "INSERT INTO receipts(store, sha256, stored_path, origin, shop, purchased_at, total_cents, status, "
            "tx_key, link_mode, imported_at) VALUES ('superu', ?, ?, 'upload', 'SUPER U VILLEA', ?, ?, 'ok', ?, "
            "'auto', ?)", (f"demo-ticket-{number}", f"demo-ticket-{number}.pdf", f"{day}T18:12:00", total, tx_key,
                           f"{day}T20:00:00+00:00")).lastrowid
        left, rank = total, 0
        while left > 0:
            aisle, label, price = rng.choice(articles)
            cents = min(left, price)
            left -= cents
            conn.execute("INSERT INTO receipt_lines(receipt_id, rank, aisle_id, label, quantity, unit_cents, "
                         "amount_cents, kind) VALUES (?, ?, ?, ?, 1, ?, ?, 'item')",
                         (receipt, rank, aisle_id(conn, "superu", aisle), label, cents, cents))
            rank += 1
        conn.execute("INSERT INTO receipt_payments(receipt_id, rank, method, amount_cents) VALUES (?, 0, 'card', ?)",
                     (receipt, total))


def _insert_targets(conn, categories: dict[str, int], today: date) -> None:
    month = _months(today)[2].strftime("%Y-%m")
    for name, cents in (("Courses", 42000), ("Restauration", 9000), ("Transport", 17000), ("Loisirs", 8000),
                        ("Shopping", 9000), ("Logement", 70000)):
        conn.execute("INSERT INTO budget_targets(category_id, effective_from, monthly_cents, created_at) "
                     "VALUES (?, ?, ?, ?)", (categories[name], month, cents, today.isoformat()))


def build(data_dir: Path, today: date | None = None, seed: int = 7) -> None:
    """Crée la base de démonstration dans `data_dir` (vidé s'il contient une démo précédente)."""
    today = today or date.today()
    if data_dir.exists() and any(data_dir.iterdir()):
        if not (data_dir / MARKER).exists():
            raise SystemExit(f"{data_dir} n'est pas vide et n'est pas une démo : choisissez un autre dossier")
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / MARKER).write_text("données fictives\n", encoding="utf-8")
    rng = random.Random(seed)
    conn = connect(data_dir / "extranalyzer.db")
    try:
        with resources.as_file(resources.files("app.classify").joinpath("rules.seed.toml")) as path:
            load_seed(conn, path)
        with resources.as_file(resources.files("app.receipts").joinpath("aisles.seed.toml")) as path:
            load_aisle_seed(conn, path)
        categories = _category_ids(conn)
        _insert_rules(conn, categories)
        _insert_operations(conn, _operations(rng, today), today)
        _insert_wallets(conn, rng, today, categories)
        _insert_receipts(conn, rng)
        _insert_targets(conn, categories, today)
        conn.commit()
    finally:
        conn.close()


def main() -> None:
    import uvicorn

    from app.main import create_app

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--dir", type=Path, default=Path(tempfile.gettempdir()) / "extranalyzer-demo")
    args = parser.parse_args()
    build(args.dir)
    app = create_app(Settings(data_dir=args.dir, password_hash=hash_password(PASSWORD)), start_mail_thread=False)
    print(f"Démo (données fictives) : http://127.0.0.1:{args.port}, mot de passe « {PASSWORD} »", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
