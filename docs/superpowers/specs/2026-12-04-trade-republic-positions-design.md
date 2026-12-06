# Extranalyzer — valeur et positions Trade Republic (PEA et compte-titres) (design)

Date : 2026-12-04 · Statut : **implémenté** (2026-12-05), validé par l'utilisateur (2026-12-04)

## 1. Intention

Le compte Trade Republic est relié par Enable Banking (open banking DSP2). Cette voie ne donne que le **compte
espèces** : le PEA et le compte-titres (CTO) ne sont pas des comptes de paiement et n'y figurent pas. L'utilisateur
veut voir dans Extranalyzer **la valeur et les positions** de son PEA et de son compte-titres Trade Republic, à côté
de ses livrets et de ses comptes crypto, dans l'onglet Épargne.

Aucune API officielle n'existe. La seule voie est l'**API privée** de l'application Trade Republic (WebSocket
`wss://api.traderepublic.com`), connue par rétro-ingénierie et documentée par deux projets libres : pytr (MIT,
[pytr-org/pytr](https://github.com/pytr-org/pytr)) et Picsou
([Cloeille/picsou-finance](https://github.com/Cloeille/picsou-finance), doc
`docs/features/trade-republic.md`). L'utilisateur a choisi d'écrire un **client maison** dans Extranalyzer, comme
pour Kraken, Helius et Enable Banking, plutôt que de dépendre de pytr ou d'un conteneur annexe.

## 2. Objectifs, non-objectifs, anti-objectifs

**Objectifs**
- Relier Trade Republic une fois depuis l'onglet Connexions (téléphone, PIN, confirmation dans l'application
  Trade Republic), puis actualiser sans intervention tant que la session tient.
- Une section **« Bourse »** dans l'onglet Épargne, distincte de la crypto (choix de l'utilisateur), avec deux
  cartes **« Trade Republic PEA »** et **« Trade Republic CTO »** : valeur, variation sur la période et détail des
  positions (titre, quantité, cours, valeur).
- Garder un relevé de valeur à chaque actualisation, pour que l'évolution apparaisse comme pour Kraken.
- Signaler clairement une session expirée ou une API cassée, en gardant le dernier relevé affiché.

**Non-objectifs**
- Historique des achats, plus-values, dividendes, frais, plans d'investissement, opérations du compte-titres.
- Import des transactions Trade Republic (le compte espèces arrive déjà par Enable Banking).
- Une troisième carte pour les cryptos Trade Republic : elles restent dans le CTO, où Trade Republic les range.
- Plusieurs titulaires ou comptes joints Trade Republic.

**Anti-objectifs** (échec même si « ça marche »)
- Toute écriture vers Trade Republic : aucun ordre, aucune modification d'alerte, de plan ou de paramètre. Le
  client n'envoie que les messages de connexion et des abonnements en lecture.
- Stocker le PIN, ou journaliser le PIN, le numéro de téléphone complet, un cookie ou un jeton.
- Compter deux fois l'argent du compte espèces (déjà suivi par Enable Banking).
- Déconnecter l'application Trade Republic du téléphone de l'utilisateur.
- Alourdir l'image : pas de navigateur (Chromium/Playwright), pas de dépendance qui demande une compilation.

## 3. Contraintes

- **Image Docker** `python:3.12-alpine`, dépendances en wheels binaires uniquement, conteneur en lecture seule,
  uid 10001, données dans `/data`. Le Pi est en ARM ; la wheel de toute nouvelle dépendance doit exister pour
  musllinux sur cette architecture (sinon : pur Python).
- **Configuration par l'interface**, pas par des secrets Docker (préférence de l'utilisateur, comme Kraken et
  Helius) : rien à ajouter dans `.env`.
- **Dépôt public** : aucun détail d'infrastructure, aucune donnée réelle dans les tests ni la doc. Tests sur des
  réponses fictives, sans réseau, transport injecté (comme `Transport` des autres sources).
- **API instable** : Trade Republic change ses en-têtes, sa version d'application acceptée et ses abonnements sans
  préavis (exemples relevés : `compactPortfolio` remplacé par `compactPortfolioByType` en 2026 ; ticket pytr #418
  du 23/11/2026, « MOBILE_APP_VERSION_NOT_SUPPORTED » sur la connexion v2). Les valeurs susceptibles de changer
  (version d'application, plateforme, agent utilisateur, place de cotation préférée) sont des constantes regroupées
  en tête du client, pour qu'un correctif tienne en une ligne.
- **Validation réelle** : seul l'utilisateur peut confirmer une connexion sur son téléphone. Les formes exactes des
  réponses réelles (claims, comptes, positions) se vérifient avec lui, sur le Pi, en lecture seule et sans afficher
  de montant ni d'identifiant dans les journaux.

## 4. Approches envisagées

| Approche | Pour | Contre | Décision |
|---|---|---|---|
| **Client maison** (Python, connexion « web v2 » par confirmation dans l'appli, WebSocket) | Même forme que les autres sources (transport injectable, tests hors ligne) ; image légère ; aucune dépendance lourde | Quand Trade Republic change son API, le correctif est à notre charge | **Retenue** par l'utilisateur |
| Bibliothèque pytr | Correctifs de la communauté en mettant la dépendance à jour | Une dizaine de dépendances, dont `curl_cffi` et `cryptography` (wheels Alpine ARM incertaines) ; pensée pour la ligne de commande ; aussi fragile | Écartée |
| Conteneur annexe avec navigateur (comme Picsou) | Gère aussi l'ancienne connexion par code SMS (v1), protégée par le pare-feu AWS WAF | ~630 Mo de Chromium sur le Pi, un service de plus ; inutile avec la connexion v2 | Écartée |

## 5. Conception

### 5.1 Où ça vit

- `app/sources/traderepublic/` : `client.py` (HTTP d'authentification + WebSocket), `holdings.py` (lecture des
  comptes et positions → `WalletReading`), `runtime.py` (session, actualisation, planification), sur le modèle de
  `app/sources/kraken/`.
- `app/tabs/banque_traderepublic.py` : section « Trade Republic » de l'onglet Connexions, montée sous
  `/api/tabs/banque/traderepublic` comme `banque_kraken`.
- `app/web/tabs/banque-traderepublic.js` : formulaire de connexion et état.
- `app/main.py` : runtime et planificateur (`settings.sync_hours`, comme Kraken).

### 5.2 Données : réutiliser les portefeuilles

Le PEA et le CTO sont chacun une ligne de `wallets` avec un nouveau `provider = 'traderepublic'`, et leurs relevés
passent par `wallet_snapshots` / `wallet_positions` (`wallets.record_reading`, `record_error`). Le stockage des
relevés et leur historique sont ainsi réutilisés tels quels. En revanche, aujourd'hui **tout portefeuille est
traité comme de la crypto** dans l'onglet Épargne (voir § 5.5) : il faut séparer les fournisseurs boursiers.

- `wallets.address` (unique) : clé stable et non sensible, par exemple `traderepublic:pea` et
  `traderepublic:cto`. Ne pas y mettre le numéro de compte-titres.
- Libellés par défaut « Trade Republic PEA » et « Trade Republic CTO », renommables par les routes existantes des
  portefeuilles.
- Migration 13 → 14 : élargir la contrainte `CHECK(provider IN (...))` de `wallets` à `'traderepublic'`. SQLite ne
  modifie pas une contrainte en place : reconstruire la table (ou une autre technique sûre, au choix du
  constructeur), avec test de migration sur une base de version 13.
- Positions : `wallet_positions.kind` n'accepte que `'sol'`, `'token'`, `'stake'`. Les titres passent en `'token'`
  avec `mint` = ISIN, `symbol` = nom court, `name` = nom du titre, `amount` = quantité, `price_eur`,
  `price_source = 'traderepublic'`. Élargir l'énumération à `'security'` reste possible si l'affichage l'exige
  (choix laissé au constructeur, voir § 6).
- Espèces : **aucune position d'espèces** (constaté sur le compte réel, § 5.4). `availableCash` renvoie toujours
  le compte espèces principal, même restreint au compte-titres du PEA : les espèces du PEA ne sont pas lisibles
  par ce moyen. Les espèces du compte principal ne sont pas reprises dans le CTO : elles sont déjà suivies par
  Enable Banking. Le genre `'cash'` reste accepté par le schéma pour un usage futur.
- Catégorie d'épargne : Kraken crée une catégorie à son nom pour comparer valeur et sommes versées. Pour Trade
  Republic, l'argent versé arrive sur le compte espèces, pas directement dans le PEA ou le CTO : ne pas créer de
  catégorie (`savings_category_id` NULL, donc « versé » et « écart » inconnus).

### 5.3 Connexion (web v2, sans pare-feu)

Les points d'entrée viennent de pytr et Picsou ; le constructeur les vérifie sur le compte réel avant d'écrire
le reste.

1. L'utilisateur saisit son numéro de téléphone et son PIN dans l'onglet Connexions.
2. `POST https://api.traderepublic.com/api/v2/auth/web/login` avec `{phoneNumber, pin}` et les en-têtes de
   l'application web (`X-TR-Platform`, `X-TR-App-Version`, `X-TR-Device-Info`, agent utilisateur). Réponse :
   `processId`. Le PIN n'est plus jamais utilisé ni conservé.
3. L'utilisateur confirme dans l'application Trade Republic de son téléphone. Le serveur interroge
   `GET /api/v2/auth/web/login/processes/{processId}` jusqu'à `CONFIRMED`/`COMPLETED` (délai maximal 2 min).
   Si le compte exige un code d'authentificateur (TOTP), l'interface le demande et l'envoie à
   `POST .../processes/{processId}/authenticator-verification`.
4. Les cookies obtenus (session et rafraîchissement) sont enregistrés dans `/data/traderepublic.session` (mode 600,
   écriture atomique, comme `kraken.key`), avec le numéro de téléphone pour proposer une reconnexion où seul le PIN
   est demandé. Ce fichier n'est jamais renvoyé à l'interface ni journalisé.
5. Avant chaque actualisation, la session est renouvelée (`GET /api/v1/auth/web/session`). Si le
   renouvellement est refusé, l'état passe à « reconnexion nécessaire » ; les cartes gardent leur dernier relevé.

Confirmé sur le compte réel (sondes du 2026-12-04, aucune valeur réelle ici) : statuts du processus `PENDING` puis
`CONFIRMED` ; pas d'authentificateur demandé sur ce compte ; cookies `JSESSIONID`, `tr_session`, `tr_refresh`,
`tr_claims`, `tr_external_id`, `tr_subject` (cookies de session, sans durée) et `tr_device` (un an) ; le jeton
d'accès dure **300 s** (`exp - iat`), aussi après renouvellement ; le renouvellement fonctionne encore après des
pauses sans aucun appel de 10 min, 1 h, 3 h et 8 h (mesure de l'utilisateur, environ 12 h au total).
`GET /api/v2/auth/account` renvoie beaucoup de données personnelles : ne pas l'utiliser.

Côté HTTP, l'attente de confirmation ne doit pas bloquer une requête plus de quelques secondes : la route de
démarrage renvoie l'état « en attente de confirmation » et l'interface interroge une route d'état (ou la route
attend au plus le délai du proxy). Choix laissé au constructeur, dans le respect du verrou d'écriture existant.

« Se déconnecter » supprime le fichier de session ; les cartes et leur historique restent, comme pour Kraken.

### 5.4 Lecture des comptes et des positions

Sur le WebSocket (`connect 31 {...}`, puis `sub <id> <json>`, réponses `A`/`D`/`C`/`E`) :

1. **Comptes** : claims du jeton de session (cookie `tr_session`, comme la sonde), `act.acc.owner.<enveloppe>.sec[0]` : `default` → CTO,
   `tax_wrapper_fr` → PEA (confirmé, et cohérent avec `accountPairs` : `productType` `DEFAULT` et `TAX_WRAPPER`).
   Aucun appel réseau supplémentaire.
2. **Positions** : `compactPortfolioByType` `{secAccNo}` → `{categories: [{categoryType, positions: [...]}]}` ;
   chaque position `{isin, name, netSize, averageBuyIn, virtualSize, status, instrumentType, imageId, …}`, nombres
   en **chaînes**. Le nom vient de la position.
3. **Cours** : `ticker` `ISIN.LSX` seulement (`{bid, ask, last, pre, open: {time, price (chaîne), size}}`, prix
   retenu : `last.price`). LSX cote en euros ; les autres places de `instrument` ne disent pas leur devise, donc
   aucun repli sur une autre place (un prix en dollars serait compté en euros sans le dire). LSX refusée, muette
   ou sans prix utilisable → valorisation au prix d'achat (point 5). Après un premier délai dépassé, les ISIN
   suivants de la même lecture passent directement au prix d'achat. Valeur = cours × quantité.
4. **Espèces** : non lues (voir § 5.2).
5. Chaque attente est bornée (30 s). Une position sans cours est valorisée au **prix moyen d'achat** et marquée
   comme telle (`price_source`), plutôt que retirée du total ; le relevé compte ces positions dans
   `unpriced_count` si l'affichage le permet sans les exclure (sinon, choix du constructeur, à signaler).
6. Les réponses sont traitées comme non fiables : champ manquant ou mal formé → position ignorée et comptée, jamais
   de plantage ; message d'erreur générique, sans contenu de trame.

Le WebSocket ouvre, lit, puis se ferme à chaque actualisation : aucune connexion permanente.

### 5.5 Interface

Onglet **Connexions**, section « Trade Republic » (sous Kraken) :
- non relié : explication courte (« lecture seule : valeur et positions du PEA et du compte-titres ») et formulaire
  téléphone + PIN ;
- en attente : « Confirmez la connexion dans l'application Trade Republic », puis champ de code si un
  authentificateur est demandé ;
- relié : comptes trouvés, dernière actualisation, bouton « Actualiser », bouton « Se déconnecter » ;
- reconnexion nécessaire : message clair et formulaire réduit au PIN.

Onglet **Épargne** : une section **« Bourse »**, à part de la crypto (choix de l'utilisateur). Aujourd'hui, tout
portefeuille compte comme crypto : `dashboard()` (tuile, versé/écart, `unread_count`, `unpriced_count`),
`series()` (ligne « crypto » de la courbe), `crypto_tracked_since()` et `crypto_categories()` (camembert
« Répartition des cryptos », fusion et groupes) dans `app/analytics/holdings.py`, et `placesBlocks()` dans
`app/web/tabs/epargne.js`. Il faut :
- distinguer les fournisseurs boursiers (`provider = 'traderepublic'`) des fournisseurs crypto (`solana`,
  `kraken`) dans ces fonctions, en un seul endroit (ensemble de fournisseurs boursiers) ;
- une tuile « Bourse » et une ligne « Bourse » dans la courbe d'évolution, avec leur propre date de début de suivi
  (« Bourse suivie depuis le … ») ;
- une section « Bourse » avec les cartes PEA et CTO, dont le détail des positions est un tableau propre aux titres
  (nom, ISIN, quantité, cours, valeur, mention « valorisé au prix d'achat » le cas échéant), sans les actions
  propres aux jetons Solana (« Masquer ») ;
- un petit bouton « Actualiser » dans l'en-tête de la section Bourse (demande de l'utilisateur), qui lance la même
  actualisation que celui de l'onglet Connexions, puis recharge l'onglet ; si Trade Republic n'est pas relié ou
  que la session a expiré, il affiche le message correspondant et renvoie vers l'onglet Connexions ;
- exclure les positions boursières du camembert et des groupes crypto. Les cryptos détenues chez Trade Republic
  restent dans la carte CTO et dans le total Bourse, pas dans la répartition crypto.
- Le total d'épargne global, s'il additionne livrets et crypto, additionne aussi la Bourse.

### 5.6 Erreurs et journaux

- Erreurs enregistrées sur le relevé (`record_error`), comme Kraken : « session expirée : reconnectez Trade
  Republic », « Trade Republic a refusé la version de l'application : mise à jour d'Extranalyzer nécessaire »,
  « Trade Republic injoignable ».
- Journaux : nombre de positions lues, de positions sans cours, durée ; jamais de montant, d'ISIN associé à une
  quantité, de numéro de compte, de téléphone ni de cookie.

### 5.7 Documentation

README : section « Trade Republic (PEA et compte-titres) » avec la mise en route depuis l'interface, la mention
« API non officielle, peut cesser de fonctionner sans préavis », et ce qui est stocké (session, jamais le PIN).

### 5.8 Ordre de construction et vérification sur le compte réel

1. **Sonde en lecture seule d'abord** (décision de conception, à corriger par l'utilisateur s'il préfère autre
   chose) : un script lancé par l'utilisateur lui-même sur le Pi (dans le conteneur, via `docker compose exec`),
   qui demande téléphone et PIN au clavier, attend la confirmation dans l'application, puis affiche **la forme**
   des réponses : comptes et enveloppes trouvés, noms des champs des positions, nombre de titres, places de
   cotation obtenues, durée de validité annoncée de la session si elle est lisible. Jamais de montant, de quantité,
   d'ISIN associé à une quantité, de numéro de compte ni de cookie. Ce script sert aussi de base au client.
2. Captures fictives construites d'après cette forme, pour les tests hors ligne.
3. Client, lecture des positions, runtime, migration, interface Connexions, section Bourse.
4. Déploiement après accord de l'utilisateur, puis première connexion par l'utilisateur depuis l'interface.

L'utilisateur n'a pas encore dit si son compte exige un code d'application d'authentification : la sonde le
révèle (réponse du démarrage de connexion). L'étape d'authentificateur est prévue dans tous les cas, mais ne sera
testée sur le compte réel que s'il l'exige.

### 5.9 Fréquence et durée de session

Actualisation au rythme de la synchro planifiée (`SYNC_HOURS`, 12 h par défaut, valeur du Pi) et par les boutons
« Actualiser » (Connexions et section Bourse). La session est renouvelée juste avant chaque actualisation, **sans**
appels supplémentaires pour la maintenir en vie (moins de trafic vers une API non officielle). Décision de
l'utilisateur après la mesure (§ 5.3) : on garde 12 h. La plus longue pause mesurée sans appel est de 8 h : si un
renouvellement après 12 h était refusé, l'état « reconnexion nécessaire » le signale et les cartes gardent leur
dernier relevé.

## 6. Laissé au constructeur

- Bibliothèque WebSocket (`websockets` si une wheel musllinux ARM existe, sinon un client minimal sur `ssl` +
  `socket` de la bibliothèque standard) et forme exacte du transport injectable pour les tests.
- Technique de migration de la contrainte `provider`, et éventuel ajout de `'security'` à `wallet_positions.kind`.
- Mécanisme d'attente de la confirmation (route qui attend ou interrogation par l'interface).
- Points d'entrée exacts (v1/v2) de renouvellement de session, et source de vérité des numéros de compte-titres,
  à confirmer sur le compte réel avec l'utilisateur.
