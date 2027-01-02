# Extranalyzer

Personal web application for analyzing bank statements (FastAPI + SQLite), designed to run on a
Raspberry Pi (linux/arm64) behind WireGuard. Real statements must **never** be committed or copied into
the image: they are uploaded through the web interface and live only in the `data` Docker volume.

> The application's interface is in French. In this guide, interface labels are quoted in French, with
> an English translation where helpful.

## What it does

The interface is designed for the phone first: a bottom navigation bar with the main tabs, and everything else
under "Plus" (More). On a computer, the same menu is a sidebar.

| Tab | What you find there |
|-----|---------------------|
| Vue d'ensemble | Totals with their one-year trend, spending by category, month by month evolution, upcoming payments |
| Analyses | Where the money goes (Sankey diagram), pace of the month against your usual one, spending calendar, days of the week, detailed breakdown (treemap), savings rate |
| Budget | Monthly targets per category, projection to the end of the period, assistant that suggests targets |
| Abonnements | Subscriptions and fixed charges detected on their own, payments due in the next 30 days, alerts (price increase, possible double debit, unusual amount, missed payment) |
| Bilan annuel | The year in figures and highlights, printable or saved as PDF |
| Catégories, Courses, Transactions | Details per category, shopping receipts, search by text, amount or date, CSV export |
| À classer, Règles | Operations left to classify (with suggestions) and the automatic rules |
| Épargne | Savings accounts, wallets and securities, with their history |
| Fiscalité | What to declare for French income tax, where, and with which documents ([details](#french-income-tax-fiscalité-tab)) |
| Relevés, Connexions | Uploaded statements, and automatic sources (bank, Solana, Kraken, Trade Republic, Gmail) |

- **Hiding amounts**: the eye button masks everything at once; its menu chooses what to mask (spending, income,
  savings, balances). Masked amounts also disappear from charts, tooltips and screen reader labels.
- **Counting an operation in another month**: a January rent paid on 30 December weighs on December by default. The
  calendar button next to an operation (Transactions, Catégories) counts it in another month, up to 12 months before or
  after. Budgets, charts and totals follow the chosen month; the statement date, balances, tax figures and payment
  due dates do not change. The operation stays listed at its real date, greyed out and left out of the totals.
- **Theme**: automatic (follows the device), light or dark, at the bottom of the menu.
- **On the home screen**: "Add to Home Screen" in the phone's browser installs the application with its icon,
  in full screen. It still needs the VPN: nothing is stored offline on the phone. Browsers only offer a
  true installation over HTTPS; over plain HTTP some of them create a simple shortcut instead.
- The interface needs a browser from late 2023 or newer (iOS 17, Chrome 114, Firefox 125).

## Docker image

- Multi-stage build on `python:3.12-alpine`; only binary wheels are accepted (`--only-binary=:all:`), with no
  compilation. The final image contains no pip or build tools, runs as an unprivileged user (uid 10001) and
  uses a read-only root filesystem.
- Two layers: the system and the dependencies, which rarely change, then the application code (under 2 MB).
  An application update therefore only makes the Pi download the second one.
- Dead weight is removed: Pillow and pypdfium2 (pdfplumber only needs them to draw pages), Asian character
  tables and unused parts of the standard library. `tests/test_constraints.py` checks that reading a PDF does
  not need them.
- `TZ` defaults to `Europe/Paris` ("today" follows French time); override it under `environment` if needed.
- Minimal build context (`.dockerignore` as an allowlist: only `app/`, `pyproject.toml` and
  `constraints.txt`).
- Pinned dependencies: the build installs the exact versions from `constraints.txt` (see
  "Pinned dependencies"), so two builds of the same commit produce the same packages.
- Image size: about 71 MB on arm64 (see "Measured sizes").
- Fallback: if a dependency had no `musllinux` wheel for aarch64, switch the `python:3.12-alpine` lines in
  the `Dockerfile` to `python:3.12-slim` and adapt the `adduser` and `HEALTHCHECK` commands (not needed so far).

## Building and installing the image

There are three options. In every case, the Pi needs Docker and `docker-compose.yml` (a single file to
copy; the full repository is not needed).

**GitHub option (recommended): GitHub Actions builds the image and the Pi downloads it.** On every push to
`main`, the `.github/workflows/docker.yml` workflow runs the tests, then publishes the `linux/arm64` image
to `ghcr.io/<account>/<repository>` (tags `arm64` and `arm64-<commit>`), with no secret to configure. The
ghcr.io package is created **private**, even when the repository is public; keep it that way. The Pi then
needs a token to pull it. One-time setup:

1. On GitHub, create a classic token (*Settings → Developer settings → Personal access tokens →
   Tokens (classic)*) with only the `read:packages` permission.
2. On the Pi, log in (the token is requested as the password, so it does not appear in the shell
   history):

   ```bash
   docker login ghcr.io -u <github-account>
   ```

3. Add the image name, **in lowercase**, to the Pi's `.env` (step 2 below):

   ```bash
   echo 'IMAGE=ghcr.io/<account>/<repository>' >> .env
   ```

Then run `docker compose pull && docker compose up -d`. The Pi only receives the arm64 image, never the
code.

**Option A: build on the PC and send the image to the Pi** (Docker Desktop, buildx, QEMU emulation):

```bash
docker buildx build --platform linux/arm64 -t extranalyzer:arm64 --load .
docker save extranalyzer:arm64 | gzip > extranalyzer-arm64.tar.gz
scp extranalyzer-arm64.tar.gz docker-compose.yml pi@<pi-ip>:~/extranalyzer/
# on the Pi:
cd ~/extranalyzer && gunzip -c extranalyzer-arm64.tar.gz | docker load
```

**Option B: build on the Pi** (repository cloned on the Pi):

```bash
git clone <repository-url> ~/extranalyzer && cd ~/extranalyzer
docker build -t extranalyzer:arm64 .
```

## Deploying (on the Pi, in the folder containing `docker-compose.yml`)

1. Create the secret (in a folder ignored by git, never committed). On Linux, the compose secret is
   mounted with the owner and permissions of the host file. The container runs as uid 10001, so that uid
   must own the file; otherwise the application cannot read it and keeps restarting.

   ```bash
   mkdir -p secrets && chmod 700 secrets
   printf '%s' 'your-long-password' > secrets/password.txt
   sudo chown 10001:10001 secrets/password.txt && sudo chmod 400 secrets/password.txt
   ```

   (The `secrets/` folder, with mode 700, belongs to your user. Docker can still traverse it, because it
   reads the file as root.)

2. Choose the listening address in a `.env` file next to the compose file (ignored by git; this way
   `docker compose stop/ps/down` also work in a new SSH session). `BIND_ADDR` is the Pi's WireGuard IP
   (for example `10.8.0.1`) or its LAN IP. It is required: `docker compose` refuses to start without it.
   Never use `0.0.0.0`.

   ```bash
   echo 'BIND_ADDR=10.8.0.1' > .env
   ```

   `IMAGE` (optional, defaults to `extranalyzer`, the locally built image) sets the image name; use
   `ghcr.io/<account>/<repository>` for the GitHub option. `IMAGE_TAG` (optional, defaults to `arm64`)
   selects another tag, for example `IMAGE_TAG=arm64-<commit>` to roll back to a specific version, or
   `IMAGE_TAG=amd64` to try it on an x86 PC.

3. Start:

   ```bash
   docker compose up -d
   docker compose ps          # the status should become "healthy"
   ```

4. Open `http://<BIND_ADDR>:8000` from a device connected to the WireGuard VPN.

   The application answers to IP addresses, to names without a dot, and to local names (`.local`, `.lan`,
   `.home`, `.internal`, `.home.arpa`, `.localhost`). Any other name is refused, so that a malicious website
   cannot reach it through your browser. If you open it by a public name (behind a reverse proxy, or a name
   given by your VPN), declare it in `.env`, separated by commas if there are several:

   ```bash
   echo 'ALLOWED_HOSTS=comptes.example.com' >> .env
   ```

The container is hardened: read-only filesystem (writes only to the `/data` volume and a 64 MB `/tmp`
tmpfs), `cap_drop: ALL`, `no-new-privileges`, 256 MB of memory, 1 CPU, capped logs (`max-size: 1m`,
`max-file: "3"`). Optional variable: `EXTRANALYZER_MAX_UPLOAD_MB` (defaults to 20).

### Starting at boot: waiting for WireGuard

> If the Pi joins the VPN through another service (another VPN or a mesh network), use the same drop-in with
> that service's unit name instead of `wg-quick@wg0.service`.

Docker cannot publish the port on the `wg0` IP until the interface exists. Recommended method: start the
Docker service after `wg-quick@wg0`.

```bash
sudo systemctl edit docker.service
```

then paste:

```ini
[Unit]
After=wg-quick@wg0.service
Wants=wg-quick@wg0.service
```

(Save, then run `sudo systemctl daemon-reload`.) With `restart: unless-stopped`, the container then
restarts on its own after a reboot, once `wg0` is up.

### Bank data retrieval (Enable Banking)

Optional: without it, the app works with PDF statements only. With it, account transactions arrive
automatically through open banking (PSD2, read-only), **after the latest PDF statement of each account**.
Design document: `docs/superpowers/specs/2026-11-12-enable-banking-design.md`.

1. **Import all PDF statements first**, up to the most recent one: banks often provide only 90 days of
   history, and a statement whose period already contains transactions from the bank is rejected.
2. Create an account on enablebanking.com, then a **Production** application in the Control Panel
   (`https://enablebanking.com/cp/applications`):
   - redirect URL (allowlist): `http://<BIND_ADDR>:8000/bank/callback`; if it is rejected, register for
     example `https://localhost/bank/callback` and use the copy-paste fallback (step 6);
   - the browser downloads the private key as `<identifier>.pem`;
   - "Activate by linking accounts": link your own Crédit Mutuel accounts (restricted mode, personal
     use). Check the displayed pricing terms at the same time.
3. Store the key as a secret, readable by the container's uid:

   ```bash
   cp <identifier>.pem secrets/enablebanking.pem
   sudo chown 10001:10001 secrets/enablebanking.pem && sudo chmod 400 secrets/enablebanking.pem
   ```

4. Complete `.env`:

   ```bash
   cat >> .env <<'EOF'
   COMPOSE_FILE=docker-compose.yml:docker-compose.banque.yml
   EB_APP_ID=<application identifier>
   EB_REDIRECT_URL=http://10.8.0.1:8000/bank/callback
   EOF
   docker compose up -d
   ```

   Optional: `SYNC_HOURS` (defaults to 12; 0 disables scheduled sync, the button remains) and `EB_ASPSP`
   (the bank preselected in the Enable Banking list, "Crédit Mutuel" by default). The container must be
   able to reach `https://api.enablebanking.com` outbound.
5. **Connexions** (Connections) tab → "Connecter une banque" (Connect a bank): choose the country and bank from the
   Enable Banking list, authenticate on the bank's website, return to the app, link the accounts
   (automatic when the IBAN contains the statement account number) and run the first sync. Then check the
   balance check of each account.
   Several banks can be connected ("Ajouter une banque", Add a bank): each has its own consent, renewal
   and disconnection; scheduled sync goes through all of them, and a failure at one bank does not stop
   the others. In restricted mode, each new bank must also be linked in the Control Panel ("Link
   accounts"). Accounts from a bank with no PDF statement are created as "API only"; their type
   (checking or savings) is inferred from the bank and the account name, and can be corrected in the tab.
6. Fallback: if the return page does not open, copy the full address shown by the browser (with `code=`
   and `state=`) into "Le retour de la banque n'a pas abouti ?" (Bank return failed?) within 30 minutes.

Consent usually lasts 180 days; a "Banque : renouveler" (Bank: renew) badge appears 14 days before the
first bank's consent expires ("Renouveler le consentement", Renew consent, in the tab). The key never
leaves the Docker secret; no token, session identifier or full IBAN is ever logged or displayed.

When a bank is disconnected and Enable Banking does not confirm that the access is closed, the tab says so and
the closing is retried at each scheduled sync until the consent expires. With `SYNC_HOURS=0` there is no
retry: remove the access from the bank's own customer area.

### Solana wallets (Helius)

Optional: tracks, read-only, the euro value of Solana wallets (SOL, tokens, staking accounts) from their
public address. No private key or recovery phrase, and no writes to the blockchain. These values are not
mixed into the statement totals.

**Setup, from the interface (nothing to configure on the server):**

1. Create a free account on [dashboard.helius.dev](https://dashboard.helius.dev) and copy the key shown
   under "API Keys".
2. In Extranalyzer, **Connexions** (Connections) tab, "Portefeuilles Solana" (Solana wallets) section: paste the key
   and click "Enregistrer la clé" (Save key). The application checks it with Helius before saving it.
3. Add your public addresses.

The key is stored in the data volume (`/data/helius.key`, mode 600), so it is part of the volume
backups. It is never written to the database, logged or displayed again; it can be replaced or deleted
from the same section. The container must be able to reach `https://mainnet.helius-rpc.com` outbound.
Scheduled refresh follows `SYNC_HOURS` (defaults to 12; 0 disables it).

Every reading is kept in the database. The charts use the last one of each day (UTC).

**Administrator variant (optional)**: provide the key as a Docker secret. It then takes precedence over
the key entered in the interface, which can no longer change it.

```bash
read -rs HK && printf '%s' "$HK" > secrets/helius.key && unset HK
sudo chown 10001:10001 secrets/helius.key && sudo chmod 400 secrets/helius.key
# .env: add docker-compose.solana.yml to COMPOSE_FILE, then docker compose up -d
```

`HELIUS_URL` (optional) overrides the service address; it must start with `https://`.

### Kraken account

Optional: shows the euro value of your Kraken balances (spot, staking and Earn, euros left on the account)
next to the Solana wallets in the **Épargne** (Savings) tab. Prices come from Kraken's public ticker (euro pair,
or dollar pair converted at the EUR/USD rate); an asset without a pair stays unpriced.

**Setup, from the interface:**

1. On Kraken, Settings → Security → API, create a key with **only "Query Funds"** checked (no trading,
   no deposit, no withdrawal).
2. In Extranalyzer, **Connexions** tab, "Compte Kraken" section: paste the API key and the private key, then
   click "Relier Kraken". The application checks them by reading the balances before saving them.

To see where a gain or loss comes from (fees, losses on swaps, crypto sent elsewhere, change in what you still hold), export
your **Ledgers** ("Registres") from Kraken as CSV and drop the file on the Kraken page of the **Épargne** tab. The file is read
and stored locally; past prices come from Kraken's public candles, and only pair names are sent.

The key is stored in the data volume (`/data/kraken.key`, mode 600), never written to the database, logged or
displayed again. "Délier Kraken" deletes it; the account and its history stay in Épargne. The container must be
able to reach `https://api.kraken.com` outbound. Scheduled refresh follows `SYNC_HOURS`.

### Trade Republic (PEA and securities account)

Optional: shows the value and positions of your Trade Republic PEA and securities account (compte-titres, CTO) in
the "Bourse" (Stocks) section of the **Épargne** tab, read-only. **This uses Trade Republic's unofficial API: it may
stop working without notice.**

**Setup, from the interface:**

1. In Extranalyzer, **Connexions** tab, "Trade Republic" section: enter your phone number (for example
   `+33612345678`) and your 4-digit PIN, then click "Relier Trade Republic".
2. Confirm the login in the Trade Republic app on your phone (a 6-digit code is asked for only if your account
   uses an authenticator). The first reading starts as soon as the login is confirmed.

The PIN is sent once to Trade Republic and never stored. What is stored is the session (Trade Republic cookies),
the phone number and a device identifier, in the data volume (`/data/traderepublic.session`, mode 600): never
written to the database, logged or displayed (only the last two digits of the number are shown). The session is
renewed just before each reading; when Trade Republic refuses it, the section shows "Reconnexion nécessaire"
(reconnection needed) and only the PIN is asked for again ("Se reconnecter"). "Se déconnecter" (Log out) deletes the file; the
accounts and their history stay in Épargne. The container must be able to reach `https://api.traderepublic.com`
and `wss://api.traderepublic.com` outbound.

Scheduled refresh follows `SYNC_HOURS` (defaults to 12); the "Actualiser" (Refresh) buttons of the Connexions tab
and of the Bourse section read the accounts on demand.

- Prices are the last Lang & Schwarz (LSX) quotes, in euros. A position without an LSX price is valued at its
  average buy-in price and marked "au prix d'achat" (at buy-in price).
- Each Bourse card shows when the account was last refreshed or, if the last refresh failed, why (expired session,
  account not found, unexpected response…); the value stays that of the last successful reading.
- Cash is not counted: the main account's cash is already tracked through Enable Banking, and the PEA cash is not
  available through this API.
- If Trade Republic rejects the application version ("mise à jour d'Extranalyzer nécessaire", update needed), the
  values it checks (`APP_VERSION`, `USER_AGENT`, `PLATFORM`, `CONNECT_PAYLOAD`…) are grouped at the top of
  `app/sources/traderepublic/client.py`.
- Troubleshooting: `docker compose exec extranalyzer python -m app.sources.traderepublic.probe` runs a read-only
  probe (phone number and PIN asked on the keyboard, confirmation on the phone) that prints only the shape of the
  responses (key names, types, list lengths), never an amount, a quantity or an account number. `--duree` also
  measures how long the session can still be renewed after pauses without any call.

### Troubleshooting

- Connexions tab shows "non configurée" (not configured) even though `.env` is filled in: `docker compose logs`
  gives the cause (`clé privée illisible`, unreadable private key: redo the `chown`/`chmod` on
  `secrets/enablebanking.pem`).
- `lecture impossible de EXTRANALYZER_PASSWORD_FILE` (cannot read) in `docker compose logs`: the secret is
  not readable by uid 10001; redo the `chown 10001:10001` and `chmod 400` above, then
  `docker compose up -d --force-recreate`.
- The browser shows `nom d'hôte non autorisé` (host name not allowed): set `ALLOWED_HOSTS` as described in
  "Deploying", then `docker compose up -d`; or open the application by its IP address. Your `docker-compose.yml`
  must contain the `EXTRANALYZER_ALLOWED_HOSTS` line: if it does not, copy the new file to the Pi first.
- `required variable BIND_ADDR is missing`: the `.env` file is missing or is not next to the compose file.
- `lecture impossible de EXTRANALYZER_GMAIL_APP_PASSWORD_FILE` in `docker compose logs` (advanced receipt
  setup only): same cause as for the password; redo the `chown 10001:10001` and `chmod 400` on this file.

## French income tax (Fiscalité tab)

The tab lists what to declare, on which form and box, and which documents to fetch, for the accounts the application
knows. It is a help, not tax advice: it never computes an amount to declare. Answers and ticks are kept per income
year in the database.

All the tax content lives in `app/fiscal/regles_<income year>.toml`, apart from the display code. Each entry names its
official source and the day that source was last read; the interface shows the oldest of these dates and warns when the
information is over 180 days old, when the declaration has opened since, or when its year has passed.

**Every year**, once the new forms are out (April): copy the latest file to the new income year, read every page listed
under `[sources]` again, fix the entries that cite it, then update `checked_on`. The header of the file gives the steps,
and `tests/test_fiscal_rules.py` rejects an inconsistent file. The application uses the most recent file.

## Receipts

The application can fetch shopping receipts (PDF) received by email in Gmail, then match them with card
debits ("Courses" / Groceries tab). Fetching is enabled from the interface; nothing to configure on the
server.

1. On the Google account, enable 2-Step Verification (Security), then open "App passwords" and create
   one (any name, for example "Extranalyzer").
2. In Extranalyzer, **Connexions** (Connections) tab, "Tickets de caisse (Gmail)" section: enter the Gmail
   address (`votre.adresse@gmail.com`) and paste the 16 letters shown by Google (spaces are removed), then
   click "Connecter" (Connect).

The application first tests the connection (IMAP login and read-only opening of the inbox, no email read);
a refused password is never saved. Once accepted, the credentials are stored in the data volume
(`/data/gmail.json`, mode 600), so they are part of the volume backups. The password is never written to
the database, logged or displayed again (only the partially masked address is shown). Fetching starts at
once, without restarting the container. The same section shows the last successful fetch and the last error
of each label, and has "Relever maintenant" (Fetch now) and "Déconnecter" (Disconnect, which stops fetching
and deletes the credentials; receipts already fetched remain).

What fetching does:

- Gmail is opened **read-only**: no email is marked as read, moved or deleted.
- It reads two Gmail labels, by default `Super U/Tickets de caisses` (store `superu`) and
  `intermarche/Tickets de caisses` (store `intermarche`), once an hour and at startup; "Relever
  maintenant" (Fetch now), in the Connexions or Courses tab, runs it on demand.
- PDFs are stored in `receipts/` in the `data` volume.
- Each PDF is read in a separate process, limited to about 128 MB of memory and 60 seconds: a malicious file
  gives a receipt "en erreur" (failed) without stopping the application. If a healthy receipt fails this way
  after a restart, "Relire les tickets" (Read again) repairs it.
- An email over 15 MB, or an unreadable one, is skipped and reported in the Connexions tab until the next fetch.
- The only outbound connection used for fetching is `imap.gmail.com:993` (verified TLS).
- Logs contain no address, password, product name or amount.

Optional variables (in `.env` next to the compose file): `RECEIPT_LABELS` (format
`label=store;label=store`, the two labels above by default) and, in the service,
`EXTRANALYZER_MAIL_INTERVAL_MIN` (defaults to 60, positive integer; add it to the compose file's
`environment:` to change it).

**Administrator variant (advanced, optional)**: provide the credentials through the environment. They then
take precedence over the interface, which shows "géré par la configuration du serveur" (managed by the
server configuration) and can no longer change them. Add both variables to the service's `environment:`
in `docker-compose.yml`, for example with a Docker secret for the password (file owned by uid 10001, mode
400, declared under `secrets:` like `password`):

```yaml
      EXTRANALYZER_GMAIL_USER: votre.adresse@gmail.com
      EXTRANALYZER_GMAIL_APP_PASSWORD_FILE: /run/secrets/gmail_app_password
```

## Backing up and restoring the `data` volume

The actual volume name is prefixed with the project name (`docker volume ls`, often `extranalyzer_data`).

```bash
docker compose stop
docker run --rm -v extranalyzer_data:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/extranalyzer-data-$(date +%F).tar.gz -C /data .
docker compose start
```

Restoring (stack stopped, volume created if missing, then restart):

```bash
docker compose down
docker volume create extranalyzer_data
docker run --rm -v extranalyzer_data:/data -v "$PWD":/backup alpine \
  sh -c "tar xzf /backup/extranalyzer-data-YYYY-MM-DD.tar.gz -C /data && chown -R 10001:10001 /data"
docker compose up -d
```

The archive contains the statement PDFs, the receipt PDFs (`receipts/`), the database, and the **working
credentials** entered in the Connexions tab (Gmail app password, Kraken and Helius keys, Trade Republic
session, bank consents). Store it outside the repository, encrypted if it leaves the Pi. If a copy is lost,
revoke these credentials with each service: changing the application's password is not enough.

## Updating

- **Update to the version with the Analyses, Abonnements and Bilan annuel tabs**: make a backup first (see
  above). At the first startup, the application separates operations wrongly paired as internal transfers (a cash
  withdrawal or a card payment of the same amount as a deposit on a savings account). Some may reappear in
  "À classer", and the totals of past months may change: the new ones are right. If you feed a savings account
  by direct debit ("PRLV"), these debits are separated too: classify one of them in "Épargne" with a rule, and
  all are paired again. If a real transfer to a savings account stays in "À classer", classify it in that
  account: the totals are then right.

  Copy the new `docker-compose.yml` to the Pi **only if** you open the application by a public name: it passes
  `ALLOWED_HOSTS` (see "Deploying"). On each device, the page reloads itself once at the first opening.
- **Update to the version with the Connexions tab** (all options): copy the new `docker-compose.yml` to
  the Pi (the published image does not contain it; with option B it comes with `git pull`). It no longer
  declares a Gmail secret: nothing to create. Receipt fetching is now enabled from the Connexions tab (see
  "Receipts"). **If you had enabled fetching through the old secret and `GMAIL_USER`, it stops after the
  update**: the old secret is not migrated. Enter the Gmail address and app password again in the
  Connexions tab, "Tickets de caisse (Gmail)" section. Then `secrets/gmail_app_password.txt` is no longer
  used and can be deleted (`sudo rm secrets/gmail_app_password.txt`), as can the `GMAIL_USER=` line in
  `.env`. On first startup with
  receipts, the database migrates to schema 8 (receipt tables) on its own; nothing else to do.
- **GitHub option**: push to `main`, wait for the workflow to finish (*Actions* tab), then on the Pi:
  `cd ~/extranalyzer && docker compose pull && docker compose up -d`.
- **Option A** (build on the PC): redo the `buildx`, `docker save` and `scp` above, then on the Pi:
  `gunzip -c extranalyzer-arm64.tar.gz | docker load && docker compose up -d`.
- **Option B** (build on the Pi): `git pull && docker build -t extranalyzer:arm64 . && docker compose up -d`.

`docker compose up -d` recreates the container; the `data` volume is kept.

## Local development

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"
.venv/Scripts/python -m pytest
.venv/Scripts/python scripts/demo.py      # http://127.0.0.1:8765, password "demo"
```

`scripts/demo.py` starts the application on fifteen months of made-up operations, savings accounts, wallets,
receipts and budget targets, recreated at each launch: use it to work on the interface without any real
statement.

The interface (`app/web/`) is plain JavaScript modules and one stylesheet, with no build step. A tab is a
server module (`app/tabs/<id>.py`), a client module (`app/web/tabs/<id>.js`) and its name in `ENABLED_TABS`
(`app/tabs/__init__.py`).

## Pinned dependencies

`constraints.txt` pins the exact version of every package in the image: the dependencies from `pyproject.toml`
and all their transitive dependencies. The `Dockerfile` applies it (`-c`); `pyproject.toml` keeps unversioned dependencies for local development.
`tests/test_constraints.py` checks that nothing is missing and that the `Dockerfile` uses it.

Every version must exist as a wheel for linux/arm64 musl (`python:3.12-alpine`), otherwise the build
fails (`--only-binary=:all:`). To update:

1. Update the venv (`.venv/Scripts/python -m pip install -U -e ".[dev]"`) and make the tests pass.
2. Copy the installed versions (`.venv/Scripts/python -m pip freeze`) into `constraints.txt`, without
   `extranalyzer` or the development packages (`pytest`, `httpx2`, `reportlab`…).
3. Check, without Docker, that everything resolves to wheels for the image (both `musllinux` tags are
   needed: some packages, such as `pydantic_core`, only publish `musllinux_1_1`):

   ```bash
   .venv/Scripts/python -m pip install --dry-run --ignore-installed --target .tmp-check -c constraints.txt --only-binary=:all: --platform musllinux_1_2_aarch64 --platform musllinux_1_1_aarch64 --python-version 3.12 --implementation cp --abi cp312 fastapi uvicorn python-multipart pdfplumber itsdangerous websockets
   ```

   The "Would install" list must match the versions in `constraints.txt` exactly.
4. Rebuild the image ("Building and installing the image") and check that it becomes "healthy".

## Measured sizes

Measured with `docker image ls extranalyzer`:

| Platform     | Image size |
|--------------|------------|
| linux/arm64  | 71 MB      |
| linux/amd64  | 68 MB      |

Idle memory (container started, one statement and two receipts imported): about 60 MB.
