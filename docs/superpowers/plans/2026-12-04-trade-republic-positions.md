# Valeur et positions Trade Republic (PEA et compte-titres) — plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Lire, en lecture seule, la valeur et les positions du PEA et du compte-titres Trade Republic par l'API privée de l'application, et les afficher dans une section « Bourse » de l'onglet Épargne.

**Architecture:** Un client maison (`app/sources/traderepublic/`) : authentification web v2 par HTTP (confirmation dans l'application), puis lecture par WebSocket. Chaque enveloppe (PEA, CTO) est une ligne de `wallets` (`provider = 'traderepublic'`) dont les relevés réutilisent `wallet_snapshots` / `wallet_positions`. L'onglet Épargne sépare les fournisseurs boursiers des fournisseurs crypto.

**Tech Stack:** Python 3.12, FastAPI, SQLite, `websockets` (client synchrone `websockets.sync.client`), JavaScript modules sans framework.

**Spec:** `docs/superpowers/specs/2026-12-04-trade-republic-positions-design.md`

## Global Constraints

- Lecture seule : le client n'envoie que l'authentification, `connect`, `sub` et `unsub`. Aucun autre type de message.
- Le PIN n'est jamais stocké ni journalisé ; ni le numéro de téléphone complet, ni un cookie, ni un numéro de compte-titres, ni un montant n'apparaît dans un journal ou une réponse d'API (le téléphone n'est exposé que par ses 2 derniers chiffres).
- Session dans `/data/traderepublic.session` (`settings.data_dir / "traderepublic.session"`), mode 600, écriture atomique (`.tmp` puis `os.replace`, comme `kraken.key`).
- Image `python:3.12-alpine`, wheels binaires uniquement : `websockets==17.4` (wheel `cp312-musllinux_1_2_aarch64` vérifiée) dans `constraints.txt` et `pyproject.toml`.
- Constantes susceptibles de changer regroupées en tête de `client.py` : `APP_VERSION`, `PLATFORM`, `USER_AGENT`, `WS_PROTOCOL_VERSION = 31`, `CONNECT_PAYLOAD`, `PREFERRED_VENUE = "LSX"`.
- Attentes bornées : confirmation de connexion 120 s au total (`LOGIN_TIMEOUT_S`), chaque réponse WebSocket 30 s (`WAIT_CAP_S`). Processus de connexion en attente oublié après 600 s.
- Adresses stables des portefeuilles : `traderepublic:pea`, `traderepublic:cto` ; libellés par défaut « Trade Republic PEA », « Trade Republic CTO ». Pas de catégorie d'épargne (`savings_category_id` NULL).
- Les espèces du compte principal ne sont **jamais** ajoutées au CTO (déjà suivies par Enable Banking). Les espèces du PEA ne sont pas lues (Task 3 : `availableCash` renvoie toujours le compte espèces principal) : aucune position `cash`.
- Position sans cours : valorisée au prix moyen d'achat × quantité, `price_source = 'buy_in'`, et comptée dans `unpriced_count` du relevé (affiché « valorisée(s) au prix d'achat »). Cours obtenu : `price_source = 'traderepublic'`.
- Actualisation au rythme de `settings.sync_hours` (12 h par défaut) et par le bouton ; session renouvelée juste avant chaque actualisation, sans autre appel de maintien.
- Tests hors ligne uniquement : transports HTTP et WebSocket injectés, données fictives. Dépôt public : aucune donnée réelle ni détail d'infrastructure.
- Commits en français, terminés par `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Ne jamais pousser sur `main` sans l'accord de l'utilisateur (un push redéploie le Pi).

## Review Focus

- **Session expirée entre deux actualisations** : les cartes gardent leur dernier relevé, une erreur « session expirée : reconnectez Trade Republic » est enregistrée sur chaque portefeuille, l'état passe à `expired`, la tâche planifiée ne lève rien. Test : Task 6, `test_refresh_with_expired_session_marks_expired_and_keeps_last_value`.
- **Trade Republic refuse la version d'application** (HTTP 422, code `MOBILE_APP_VERSION_NOT_SUPPORTED` ou tout code contenant `VERSION`) : message « Trade Republic a refusé la version de l'application : mise à jour d'Extranalyzer nécessaire », à la connexion comme à l'actualisation. Tests : Task 1 `test_version_rejected_is_typed`, Task 6 `test_refresh_version_rejected_message`.
- **Trame mal formée ou incomplète** (non-JSON, position sans `isin` ou `netSize`, réponse `E`) : la position est ignorée, le relevé se fait quand même ; une réponse `E` à un abonnement critique (portefeuille) donne une erreur générique sans contenu de trame. Tests : Task 4 `test_malformed_positions_are_skipped`, Task 1 `test_error_frame_raises_without_payload_in_message`.
- **Connexion abandonnée ou PIN refusé** : jamais confirmée → après 120 s, état `failed` « confirmation non reçue, recommencez » ; PIN ou numéro refusé → « numéro ou PIN refusé par Trade Republic » ; aucun fichier de session écrit. Tests : Task 6 `test_login_timeout_fails_without_session_file`, `test_login_rejected_message`.
- **Compte sans PEA** (ou sans CTO) : seule l'enveloppe trouvée crée un portefeuille et une carte ; aucune carte vide fantôme. Test : Task 6 `test_only_existing_wrappers_get_a_wallet`.

---

### Task 1: Client Trade Republic (authentification HTTP et flux WebSocket)

**Files:**
- Create: `app/sources/traderepublic/__init__.py`, `app/sources/traderepublic/client.py`
- Create: `tests/faketr.py` (faux serveur HTTP et faux WebSocket, scriptables)
- Modify: `pyproject.toml` (ajouter `websockets` aux dépendances), `constraints.txt` (`websockets==17.4`, section dépendances d'exécution, ordre alphabétique)
- Test: `tests/test_traderepublic_client.py`

**Interfaces:**
- Produces:
  - `HttpResponse = tuple[int, list[tuple[str, str]], bytes]` ; `HttpTransport = Callable[[str, str, dict[str, str], bytes | None], HttpResponse]` ; `urllib_http(method, url, headers, body) -> HttpResponse` (ne lève pas sur 4xx/5xx ; `OSError` réseau → `TRError(0, "NETWORK", "Trade Republic injoignable")`).
  - Exceptions : `TRError(status: int, code: str, message: str)` ; sous-classes `LoginRejected`, `SessionExpired`, `VersionRejected`.
  - `@dataclass Session(cookies: dict[str, str])` avec `to_json() -> dict`, `Session.from_json(d) -> Session`, `claims() -> dict` (charge utile JWT du cookie de session décodée en base64url, sans vérification ; `{}` si absente).
  - `LoginStatus = Literal["pending", "authenticator_required", "confirmed", "failed"]`.
  - `class AuthClient(http: HttpTransport = urllib_http, device_id: str | None = None)` : `start_login(phone: str, pin: str) -> str` (renvoie `process_id`) ; `poll(process_id: str) -> tuple[LoginStatus, Session | None]` ; `send_code(process_id: str, code: str) -> None` ; `refresh(session: Session) -> Session`.
  - `WsConnection` (Protocol) : `send(text: str) -> None`, `recv(timeout: float) -> str`, `close() -> None` ; `WsConnector = Callable[[str, dict[str, str]], WsConnection]` ; `websockets_connector(url, headers) -> WsConnection`.
  - `class Stream` : `Stream.open(connector: WsConnector, session: Session) -> Stream` (envoie `connect {WS_PROTOCOL_VERSION} {CONNECT_PAYLOAD}`, attend `connected`) ; `request(payload: dict, timeout: float = WAIT_CAP_S) -> dict` (envoie `sub <n> <json>`, renvoie la première réponse `<n> A <json>` décodée, ignore les autres identifiants et les deltas `D`, lève `TRError` sur `<n> E`, envoie `unsub <n>` ensuite) ; `close() -> None` ; utilisable en gestionnaire de contexte.
- Points d'entrée (d'après pytr/Picsou, confirmés en Task 3) : `POST /api/v2/auth/web/login` `{phoneNumber, pin}` → `processId` ; `GET /api/v2/auth/web/login/processes/{processId}` (statut `CONFIRMED`/`COMPLETED`, ou demande d'authentificateur) ; `POST /api/v2/auth/web/login/processes/{processId}/authenticator-verification` `{code}` ; renouvellement `GET /api/v1/auth/web/session`. Cookies lus dans les en-têtes `Set-Cookie` de chaque réponse et renvoyés dans l'en-tête `Cookie`.

- [ ] **Step 1: Write the failing tests** in `tests/test_traderepublic_client.py`, using `tests/faketr.py`:
  - `test_start_login_sends_phone_pin_and_web_headers` : corps `{"phoneNumber": "+33600000000", "pin": "1234"}`, en-têtes `X-TR-Platform`, `X-TR-App-Version`, `X-TR-Device-Info` présents ; renvoie le `processId` fictif.
  - `test_poll_pending_then_confirmed_returns_session_with_cookies` : deux réponses (`PENDING`, puis `CONFIRMED` avec `Set-Cookie: tr_session=…; tr_refresh=…`) → `("pending", None)` puis `("confirmed", Session)` dont `cookies` contient les deux noms.
  - `test_poll_authenticator_required_then_send_code` : statut demandant un authentificateur → `"authenticator_required"` ; `send_code` poste `{"code": "123456"}`.
  - `test_login_rejected_is_typed` : 400/401 au démarrage → `LoginRejected`.
  - `test_version_rejected_is_typed` : 422 avec `{"errors": [{"errorCode": "MOBILE_APP_VERSION_NOT_SUPPORTED"}]}` → `VersionRejected`.
  - `test_refresh_expired_session_raises_session_expired` : 401 au renouvellement → `SessionExpired`.
  - `test_claims_decodes_jwt_payload_without_verification` : cookie `tr_session` = JWT fictif → `claims()` renvoie sa charge utile ; cookie absent → `{}`.
  - `test_stream_connects_then_subscribes_and_unsubscribes` : envoyés = `connect 31 {...}`, `sub 1 {"type": "x"}`, `unsub 1` ; réponse `1 A {"ok": true}` → `{"ok": True}` ; une trame `2 A {...}` intercalée est ignorée.
  - `test_error_frame_raises_without_payload_in_message` : `1 E {"errors": [{"errorMessage": "secret 1234"}]}` → `TRError` dont `str()` ne contient pas `1234`.
  - `test_stream_times_out` : aucune réponse → `TRError(0, "TIMEOUT", …)`.
  - `test_session_round_trips_json`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_traderepublic_client.py -q` → FAIL (module absent).
- [ ] **Step 3: Implement** `app/sources/traderepublic/client.py` (interfaces ci-dessus). `X-TR-Device-Info` = base64 d'un JSON `{"stableDeviceId": device_id}` (UUID4 si non fourni). `websockets_connector` : `websockets.sync.client.connect(url, additional_headers=headers, open_timeout=WAIT_CAP_S)` adapté au Protocol (`recv(timeout=…)`). Messages d'erreur courts, sans contenu de réponse.
- [ ] **Step 4: Run** the tests → PASS ; puis `.venv/Scripts/python -m pip install websockets==17.4` et `.venv/Scripts/python -m pytest tests/test_constraints.py -q` → PASS.
- [ ] **Step 5: Commit** `feat(traderepublic): client d'authentification et flux WebSocket`.

### Task 2: Sonde en lecture seule

**Files:**
- Create: `app/sources/traderepublic/probe.py`
- Test: `tests/test_traderepublic_probe.py`

**Interfaces:**
- Consumes: `AuthClient`, `Session`, `Stream`, `websockets_connector` (Task 1).
- Produces: `describe_shape(value: object, depth: int = 3) -> str` (structure seulement : noms de clés, types, longueurs de listes ; jamais une valeur) ; `main() -> int`, lancé par `python -m app.sources.traderepublic.probe`.

- [ ] **Step 1: Write the failing tests**:
  - `test_describe_shape_never_prints_values` : `describe_shape({"isin": "FR0000000000", "netSize": "12.5", "items": [{"a": 1}, {"a": 2}]})` contient `isin: str`, `netSize: str`, `items: list[2]`, et ne contient ni `FR0000000000`, ni `12.5`.
  - `test_probe_runs_end_to_end_on_fakes` : `main` avec `input`/`getpass`/transports injectés (paramètres optionnels de `main`) déroule connexion → claims → abonnements et imprime uniquement des formes (aucun montant ni ISIN fictif dans la sortie capturée).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** `probe.py` : demande le téléphone (`input`) et le PIN (`getpass`), lance la connexion, affiche « Confirmez dans l'application Trade Republic », interroge jusqu'à confirmation (code demandé si authentificateur), puis affiche : noms des cookies reçus et leur durée (`Max-Age`/`Expires`) ; `describe_shape(session.claims())` ; le résultat d'un renouvellement immédiat (ok/échec) ; pour chaque compte-titres trouvé dans les claims, `describe_shape` de `compactPortfolioByType`, puis pour le premier ISIN `instrument` et `ticker` sur la place préférée, et `availableCash` ; essaie aussi `GET /api/v2/auth/account` et `accountPairs` et affiche leur forme. Chaque essai est isolé : un échec affiche le code d'erreur et continue.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(traderepublic): sonde en lecture seule de la forme des réponses`.

### Task 3: Point de contrôle — sonde sur le compte réel (avec l'utilisateur)

Personne d'autre que l'utilisateur ne peut faire cette étape.

- [ ] **Step 1:** Demander à l'utilisateur de lancer, depuis la racine du worktree sur son PC :
  `.venv/Scripts/python -m app.sources.traderepublic.probe` (chemin absolu du venv dans `CLAUDE.local.md`), de saisir téléphone et PIN, de confirmer sur son téléphone, puis de coller la sortie.
- [ ] **Step 2:** Relire la sortie et noter : statuts réels du processus de connexion et présence d'un authentificateur ; noms des cookies et durée de session ; succès du renouvellement et point d'entrée qui marche ; source des numéros de compte-titres (claims `act.acc.owner` avec `default`/`tax_wrapper_fr`, ou `auth/account`, ou `accountPairs`) ; forme de `compactPortfolioByType`, `instrument`, `ticker`, `availableCash`.
- [ ] **Step 3:** Ajuster les constantes et points d'entrée de `client.py` si la sonde l'exige ; écrire les captures **fictives** de même forme dans `tests/fixtures/traderepublic/` (`claims.json`, `portfolio_pea.json`, `portfolio_cto.json`, `instrument.json`, `ticker.json`, `available_cash.json`) avec des ISIN, quantités et montants inventés. Les tests des tâches suivantes s'appuient sur ces fichiers.
- [ ] **Step 4:** Mettre à jour le § 5.3–5.4 de la spec avec ce qui a été confirmé (sans aucune valeur réelle) ; si la session dure moins de 12 h, s'arrêter et en parler à l'utilisateur (spec § 5.9).
- [ ] **Step 5: Run** `.venv/Scripts/python -m pytest tests/test_traderepublic_client.py tests/test_traderepublic_probe.py -q` → PASS. **Commit** `test(traderepublic): captures fictives conformes au compte réel`.

### Task 4: Lecture des enveloppes et des positions

**Files:**
- Create: `app/sources/traderepublic/holdings.py`
- Modify: `app/sources/solana/holdings.py` (commentaire de `Position.kind` : ajouter `'security' | 'cash'` ; aucune autre modification)
- Test: `tests/test_traderepublic_holdings.py`

**Interfaces:**
- Consumes: `Stream.request`, `Session.claims` (Task 1) ; `Position`, `WalletReading` de `app.sources.solana.holdings`.
- Produces:
  - `WRAPPERS = {"pea": "tax_wrapper_fr", "cto": "default"}` (confirmé en Task 3).
  - `securities_accounts(session: Session) -> dict[str, str]` : `{"pea": secAccNo, "cto": secAccNo}` lus dans `session.claims()["act"]["acc"]["owner"][<enveloppe>]["sec"][0]`, seulement les enveloppes présentes (aucun appel réseau).
  - `read_wrapper(stream: Stream, sec_acc_no: str) -> WalletReading` : une `Position(kind="security", mint=isin, symbol=nom, name=nom, amount=quantité, price_eur, price_source, value_eur_cents)` par titre, positions lues sous `categories[].positions[]`. Aucune position d'espèces (Task 3 : `availableCash` ne lit pas les espèces du PEA). `total_eur_cents` = somme des valeurs ; `unpriced_count` = positions valorisées au prix d'achat.
  - `read_all(session: Session, stream: Stream) -> dict[str, WalletReading]` : `read_wrapper` pour chaque enveloppe trouvée.

**Ruling du contrôleur (Task 3) :** les captures fictives de Task 3 Step 3 sont écrites par l'implémenteur de Task 4, avant ses tests, d'après les formes notées dans le journal (`progress.md`, « T3 sonde n°2 »). Pas de `available_cash.json`.

- [ ] **Step 1: Write the failing tests** (captures de `tests/fixtures/traderepublic/`, flux fictif de `tests/faketr.py`):
  - `test_securities_accounts_maps_wrappers` ; `test_only_cto_when_no_pea_wrapper`.
  - `test_read_wrapper_values_positions_with_ticker` : 2 titres, cours connus → valeurs = cours × quantité arrondies au centime, `price_source == "traderepublic"`, `unpriced_count == 0`.
  - `test_missing_ticker_falls_back_to_buy_in` : `ticker` répond `E` (FORBIDDEN) ou rien en 30 s → valeur = `averageBuyIn × netSize`, `price_source == "buy_in"`, `unpriced_count == 1`.
  - `test_preferred_venue_then_first_available` : `ticker` `ISIN.LSX` d'abord, sans `instrument` ; si LSX répond `E` ou rien → `instrument` puis `ticker` sur la première place de `exchangeIds`.
  - `test_no_cash_position_and_no_available_cash_request` : `read_all` → aucune position `cash`, `availableCash` jamais demandé.
  - `test_malformed_positions_are_skipped` : une position sans `isin`, une avec `netSize` non numérique → ignorées, les autres lues.
  - `test_portfolio_error_frame_fails_the_reading` : `E` sur `compactPortfolioByType` → `TRError`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_traderepublic_holdings.py -q` → FAIL.
- [ ] **Step 3: Implement** `holdings.py`. Montants en `Decimal` à partir des chaînes (`netSize`, `averageBuyIn`, `last.price`) ; centimes avec `ROUND_HALF_UP`. Au plus une requête `ticker` LSX par ISIN distinct ; jamais d'`instrument` (ruling de relecture T4 : pas de repli sur une autre place, devise inconnue).
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat(traderepublic): lecture des positions du PEA et du compte-titres`.

### Task 5: Migration 13 → 14 (fournisseur et genres de position)

**Files:**
- Modify: `app/store/schema.sql` (bloc `-- v14 : … -- fin v14` avant `PRAGMA user_version`, qui reconstruit `wallets` et `wallet_positions` ; `user_version = 14`)
- Modify: `app/store/db.py` (`SCHEMA_VERSION = 14`, `_MIGRATE_13_TO_14`, étape `if version == 13`)
- Test: `tests/test_store.py`

**Interfaces:**
- Produces: `wallets.provider` accepte `'traderepublic'` ; `wallet_positions.kind` accepte `'security'` et `'cash'`. Colonnes, index `idx_wallet_positions_snapshot` et clés étrangères inchangés.

- [ ] **Step 1: Write the failing tests** in `tests/test_store.py`:
  - `_as_v13(schema)` (retire le bloc v14 et remet `user_version = 13`), puis `_as_v12` part de `_as_v13`.
  - `test_migrate_13_to_14_keeps_wallets_snapshots_and_positions` : base v13 avec un portefeuille `kraken`, un relevé `ok` et une position `token` → après `connect` : version 14, mêmes lignes (ids compris), `PRAGMA foreign_key_check` vide, `PRAGMA foreign_keys` = 1, insertion `provider = 'traderepublic'` et position `kind = 'security'` acceptées, `provider = 'autre'` refusé.
  - `test_fresh_schema_accepts_traderepublic` sur une base neuve.
  - Mettre à jour les assertions `== 13` des migrations existantes en `== SCHEMA_VERSION`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_store.py -q` → FAIL.
- [ ] **Step 3: Implement**. Reconstruction selon la procédure SQLite : `CREATE TABLE wallets_new (...)`, `INSERT ... SELECT`, `DROP TABLE wallets`, `ALTER TABLE wallets_new RENAME TO wallets`, idem `wallet_positions`, recréer l'index. Dans `db.py`, désactiver les clés étrangères **hors transaction** avant le script (`PRAGMA foreign_keys=OFF`), lancer `_MIGRATE_13_TO_14` (BEGIN … `PRAGMA user_version = 14`; COMMIT), vérifier `PRAGMA foreign_key_check` vide (sinon lever), puis `PRAGMA foreign_keys=ON` — même en cas d'erreur. Sans cela, `DROP TABLE wallets` supprimerait en cascade tous les relevés.
- [ ] **Step 4: Run** `.venv/Scripts/python -m pytest -q tests/test_store.py tests/test_holdings.py tests/test_kraken.py tests/test_solana_wallets.py` → PASS.
- [ ] **Step 5: Commit** `feat(store): migration 14, fournisseur Trade Republic et positions boursières`.

### Task 6: Runtime (connexion, session, actualisation, planification)

**Files:**
- Create: `app/sources/traderepublic/runtime.py`
- Modify: `app/main.py` (paramètres `traderepublic_http: HttpTransport = urllib_http`, `traderepublic_ws: WsConnector = websockets_connector` dans `create_app` ; runtime `session_file=settings.data_dir / "traderepublic.session"` ; `Scheduler(tr.scheduled_tick, settings.sync_hours * 3600, name="synchro-traderepublic")` si `sync_hours > 0`, ajouté à la liste des planificateurs ; `app.state.traderepublic`)
- Test: `tests/test_traderepublic_runtime.py`

**Interfaces:**
- Consumes: Task 1 (`AuthClient`, `Session`, `Stream`, exceptions), Task 4 (`read_all`), `wallets.record_reading` / `record_error`, `RefreshBusy` et `RefreshSummary` de `app.sources.solana.runtime`, `Runner` de `app.sources.enablebanking.link`.
- Produces:
  - `PROVIDER = "traderepublic"`, `ADDRESSES = {"pea": "traderepublic:pea", "cto": "traderepublic:cto"}`, `LABELS = {"pea": "Trade Republic PEA", "cto": "Trade Republic CTO"}`.
  - `ensure_wallets(conn, now: str, kinds: Iterable[str]) -> dict[str, int]` ; `wallet_ids(conn) -> dict[str, int]`.
  - `class TradeRepublicRuntime(read: Runner, write: Runner, http: HttpTransport = urllib_http, connector: WsConnector = websockets_connector, clock: Callable[[], datetime] = _utc_now, session_file: Path | None = None, sleep: Callable[[float], None] = time.sleep)` :
    - `state() -> dict` : `{"status": "unlinked" | "pending" | "authenticator_required" | "linked" | "expired" | "failed", "phone_tail": str | None, "message": str | None}`.
    - `start_login(phone: str | None, pin: str) -> dict` (téléphone omis → celui de la session enregistrée ; normalisé en `+33…` ; refusé s'il n'est pas un numéro plausible) ; `poll_login() -> dict` (un appel = au plus une interrogation de Trade Republic) ; `send_code(code: str) -> dict` (6 chiffres) ; `logout() -> None`.
    - `refresh(trigger: str) -> RefreshSummary` ; `scheduled_tick() -> None`.
  - Fichier de session : JSON `{"phone": "+33…", "device_id": "…", "cookies": {...}}`.

- [ ] **Step 1: Write the failing tests**:
  - `test_login_confirmed_saves_session_file_0600_and_creates_wallets` : connexion confirmée → fichier présent, droits 600 (sauter la vérification des droits sous Windows comme `test_kraken`), aucun PIN dedans ; portefeuilles `traderepublic:pea` et `traderepublic:cto` créés ; une actualisation enregistre un relevé `ok` par enveloppe.
  - `test_only_existing_wrappers_get_a_wallet` : claims sans PEA → seul le CTO existe.
  - `test_login_timeout_fails_without_session_file` : horloge fictive au-delà de 120 s sans confirmation → `failed`, message « confirmation non reçue, recommencez », pas de fichier.
  - `test_login_rejected_message` : `LoginRejected` → `failed`, « numéro ou PIN refusé par Trade Republic ».
  - `test_authenticator_flow` : `authenticator_required` puis `send_code("123456")` puis `linked`.
  - `test_refresh_with_expired_session_marks_expired_and_keeps_last_value` : relevé ok, puis renouvellement 401 → `record_error` « session expirée : reconnectez Trade Republic » sur chaque portefeuille, `state()["status"] == "expired"`, `wallet_value` du jour inchangée ; `scheduled_tick()` ne lève rien.
  - `test_refresh_version_rejected_message`.
  - `test_reconnect_with_pin_only_reuses_phone`.
  - `test_logout_deletes_session_keeps_wallets_and_history`.
  - `test_refresh_busy` (deux actualisations simultanées → `RefreshBusy`).
  - `test_logs_never_contain_pin_phone_or_cookies` (`caplog` sur tout le parcours).
  - `test_create_app_wires_traderepublic` : `create_app(..., traderepublic_http=fake, traderepublic_ws=fake)` expose `app.state.traderepublic`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_traderepublic_runtime.py -q` → FAIL.
- [ ] **Step 3: Implement** `runtime.py` sur le modèle de `KrakenRuntime` : lecture réseau hors verrou d'écriture, écriture par `self._write`, verrou non bloquant d'actualisation, écriture atomique du fichier de session (copier `set_key` de Kraken). Le processus en attente est gardé en mémoire (un seul, oublié après 600 s). Après confirmation : enregistrer la session, `securities_accounts`, `ensure_wallets`, puis `refresh("connexion")`.
- [ ] **Step 4: Run** → PASS, puis `.venv/Scripts/python -m pytest -q` → PASS.
- [ ] **Step 5: Commit** `feat(traderepublic): connexion, session et actualisation planifiée`.

### Task 7: Section « Trade Republic » de l'onglet Connexions

**Files:**
- Create: `app/tabs/banque_traderepublic.py` (monté dans `app/tabs/banque.py` : `router.include_router(banque_traderepublic.router, prefix="/traderepublic")`)
- Create: `app/web/tabs/banque-traderepublic.js` (`export async function traderepublicSection(ctx)`)
- Modify: `app/web/tabs/banque.js` (section ajoutée après Kraken, dans les deux branches qui assemblent les sections)
- Modify: `app/web/tabs/epargne.js` (petit bouton « Actualiser » dans l'en-tête de la section Bourse, demande de l'utilisateur, spec § 5.5)
- Test: `tests/test_traderepublic_api.py`

**Interfaces:**
- Consumes: `TradeRepublicRuntime` (Task 6), via `request.app.state.traderepublic`.
- Produces (sous `/api/tabs/banque/traderepublic`, en-tête CSRF `X-Extranalyzer` comme les autres routes) :
  - `GET ""` → `{"status", "phone_tail", "message", "wallets": [{"kind": "pea"|"cto", "id": int, "label": str, "last_sync_at", "last_error"}]}`.
  - `POST /login` `{phone?: str, pin: str}` (champs `Field(repr=False)`) → `state` ; 422 si format invalide, 502 si Trade Republic injoignable.
  - `POST /login/poll` → `state` ; `POST /login/code` `{code}` → `state`.
  - `POST /refresh` → `{"refreshed", "errors"}` ; 409 si déjà en cours ; 503 si non relié.
  - `DELETE /session` → `{"ok": true}`.

- [ ] **Step 1: Write the failing tests**: parcours complet sur faux transports (login → poll pending → poll linked → GET montre deux portefeuilles) ; `test_pin_never_in_response_or_logs` ; `test_status_exposes_only_phone_tail` (2 derniers chiffres) ; `test_refresh_conflict_and_not_linked` ; `test_logout`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_traderepublic_api.py -q` → FAIL.
- [ ] **Step 3: Implement** les routes (forme de `banque_kraken.py`) et la section JS : non relié → texte « Lecture seule : valeur et positions du PEA et du compte-titres. API non officielle de Trade Republic, qui peut cesser de fonctionner sans préavis. » + champs téléphone (`type="tel"`) et PIN (`type="password"`, `inputmode="numeric"`, `autocomplete="off"`) ; en attente → « Confirmez la connexion dans l'application Trade Republic… », interrogation de `/login/poll` toutes les 2 s tant que l'état est `pending` et que la section est affichée ; `authenticator_required` → champ code à 6 chiffres ; relié → portefeuilles, dernière actualisation, erreurs, boutons « Actualiser » et « Se déconnecter » (confirmation) ; `expired` → message et champ PIN seul. Vider le champ PIN après envoi. Dans l'onglet Épargne, la section Bourse reçoit un petit bouton « Actualiser » qui appelle `POST /api/tabs/banque/traderepublic/refresh` puis recharge l'onglet ; sur 503 ou une erreur de session expirée, il affiche « Trade Republic n'est pas relié ou la session a expiré : voir l'onglet Connexions ».
- [ ] **Step 4: Run** → PASS ; `node --check app/web/tabs/banque-traderepublic.js app/web/tabs/banque.js`.
- [ ] **Step 5: Commit** `feat(connexions): section Trade Republic`.

### Task 8: Section « Bourse » de l'onglet Épargne

**Files:**
- Modify: `app/analytics/holdings.py` (`dashboard`, `series`, `crypto_tracked_since`, nouveau `market_tracked_since`)
- Modify: `app/web/tabs/epargne.js` (tuile, courbe, section, cartes), `app/web/tabs/banque-wallets.js` (`positionsBlock` : branche `traderepublic`)
- Test: `tests/test_holdings.py`, `tests/test_tabs_api.py` (API de l'onglet Épargne)

**Interfaces:**
- Consumes: portefeuilles `provider = 'traderepublic'` et leurs relevés (Tasks 5–6).
- Produces:
  - `MARKET_PROVIDERS = frozenset({"traderepublic"})` dans `app/analytics/holdings.py` : seul endroit qui dit ce qui est « Bourse ».
  - `dashboard()` : les lieux boursiers ont `"kind": "market"` (les autres restent `"wallet"`) ; nouveau bloc `"market": {"value", "count", "unread_count", "unpriced_count", "tracked_since"}` ; `"crypto"` ne compte plus que les fournisseurs crypto ; `"total"` additionne livrets, crypto et Bourse ; `by_asset` gagne une part « Bourse » ; `crypto_categories` ne reçoit que des relevés crypto.
  - `series()` : chaque point a `"market"` en plus de `"savings"` et `"crypto"`.
  - `crypto_tracked_since(conn)` restreint aux fournisseurs crypto ; `market_tracked_since(conn) -> date | None`.

- [ ] **Step 1: Write the failing tests** in `tests/test_holdings.py`:
  - `test_market_wallets_are_not_crypto` : un portefeuille Kraken et un Trade Republic → `crypto.value` = Kraken seul, `market.value` = Trade Republic seul, `total.value` = somme ; le lieu Trade Republic a `kind == "market"`.
  - `test_market_positions_stay_out_of_crypto_categories` : un ISIN ne figure dans aucune `crypto_categories` ; `by_asset` contient « Bourse ».
  - `test_series_has_market_line_from_its_own_start` : avant le premier relevé boursier → `market` vaut `None`, après → valeur.
  - `test_market_unpriced_counts_buy_in_positions`.
  - Les tests existants de `dashboard`/`series` restent verts (ajouter seulement les nouvelles clés attendues).
  - Dans `tests/test_tabs_api.py`, `test_epargne_exposes_market_block` : `GET /api/tabs/epargne` renvoie le bloc `market` et des points de série avec `market`.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest tests/test_holdings.py -q` → FAIL.
- [ ] **Step 3: Implement** l'analytique, puis le front :
  - `epargne.js` : tuile « Bourse » (valeur ou « — », note « n position(s) valorisée(s) au prix d'achat » si `unpriced_count`), couche « Bourse » dans la courbe empilée (couleur `--chart-3`), note « Bourse suivie depuis le … », section « Bourse » dans `placesBlocks` (vide : « Aucun compte boursier relié. » + lien vers Connexions), cartes `market` traitées comme les cartes `wallet` pour le dépliage des positions.
  - `banque-wallets.js` : `securitiesPositions(wallet)` pour `provider === "traderepublic"` — colonnes « Titre » (nom, puis ISIN en petit), « Quantité », « Cours », « Valeur », dernière colonne « au prix d'achat » si `price_source === "buy_in"`, « espèces » pour `kind === "cash"` ; tri par valeur décroissante ; aucun bouton « Masquer ». Masquage des montants comme `krakenPositions`.
- [ ] **Step 4: Run** `.venv/Scripts/python -m pytest -q` → PASS ; `node --check app/web/tabs/epargne.js app/web/tabs/banque-wallets.js`.
- [ ] **Step 5: Commit** `feat(epargne): section Bourse pour le PEA et le compte-titres`.

### Task 9: Documentation, vérification et mise en service

**Files:**
- Modify: `README.md` (section « Trade Republic (PEA and securities account) » après Kraken, en anglais comme le reste du README, exemples génériques uniquement)
- Modify: `docs/superpowers/specs/2026-12-04-trade-republic-positions-design.md` (statut « implémenté »)

- [ ] **Step 1:** Rédiger la section README : mise en route depuis l'onglet Connexions (téléphone, PIN, confirmation dans l'application), ce qui est stocké (session dans le volume de données, jamais le PIN), reconnexion quand la session expire, avertissement « unofficial API, may stop working without notice », espèces du compte principal non comptées (suivies par Enable Banking), constantes à ajuster dans `client.py` si Trade Republic refuse la version.
- [ ] **Step 2: Run** `.venv/Scripts/python -m pytest -q` → tous PASS ; lancer l'appli localement (compétence `run`) avec de fausses réponses, ou à défaut vérifier l'onglet Épargne avec une base contenant un relevé Trade Republic fictif : section « Bourse », tuile, cartes, détail des positions.
- [ ] **Step 3: Commit** `docs: Trade Republic (PEA et compte-titres)`.
- [ ] **Step 4:** Pousser la branche, ouvrir la PR, et **attendre l'accord de l'utilisateur** pour fusionner (la fusion redéploie le Pi).
- [ ] **Step 5:** Après déploiement, l'utilisateur relie Trade Republic depuis l'onglet Connexions ; vérifier avec lui sur le Pi (journaux du conteneur, sans montant) qu'un relevé `ok` existe pour chaque enveloppe et que la section Bourse s'affiche.
