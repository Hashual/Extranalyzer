# Mois de prise en compte : plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** compter une opération dans un autre mois que celui de sa date, sans modifier cette date.

**Architecture:** la décision vit dans `month_overrides(tx_key, month)` ; `transactions.moved_to` en est dérivé et la
colonne générée `budget_date = COALESCE(moved_to, op_date)` sert à toutes les analyses mensuelles via `scope_clause`.

**Tech Stack:** FastAPI, SQLite (colonnes générées), JavaScript sans compilation, pytest.

**Spec:** `docs/superpowers/specs/2027-01-02-mois-de-prise-en-compte-design.md`

## Global Constraints

- Interface et commits en français ; données de test fictives ; aucun détail d'infrastructure.
- Rien de plus récent qu'iOS 17.0 dans l'interface ; ni style ni gestionnaire en ligne (CSP).
- Plage autorisée : 12 mois avant à 12 mois après le mois de `op_date`.

## Review Focus

- Le mois d'arrivée n'a encore aucune opération (2 janvier, dernière opération le 30 décembre) : Analyses et Vue
  d'ensemble montrent quand même le loyer. → tâche 2
- Loyer de janvier compté le 1er, habituellement débité le 5 : ni « à surveiller », ni projection doublée. → tâche 2
- Relevé supprimé puis réimporté, ou libellé relu autrement : le choix reste. → tâche 1
- Virement interne reporté : la jambe miroir suit, y compris si l'appariement arrive après. → tâche 1
- Deux loyers identiques le même mois : seul celui qu'on déplace bouge. → tâche 1

### Task 1 : décision en base

**Files:** `app/store/schema.sql`, `app/store/db.py`, `app/store/repo.py`, `app/classify/pipeline.py`,
`app/importer/service.py` ; tests `tests/test_store.py`, `tests/test_mois_compte.py`.

**Produces:** `repo.set_counted_month(conn, tx_id, month: str | None) -> None` (ValueError : mois invalide, hors plage
ou jambe miroir) ; `repo.refresh_moved(conn) -> None` ; `repo.move_month_overrides(conn, moves)` ;
colonnes `moved_to`, `budget_date` ; index `idx_transactions_budget_date`.

- [ ] Tests : migration 16 → 17 ; report au 1er, avance au dernier jour ; retour au mois d'origine ; hors plage refusé ;
  réimportation et réanalyse ; miroir (avant et après appariement).
- [ ] Schéma, migration, dépôt, appels dans `insert_transaction`, `_carry_overrides` et `reclassify`.
- [ ] Commit.

### Task 2 : analyses

**Files:** `app/analytics/{totals,budget,flows,recurring,subscriptions,yearly}.py`,
`app/tabs/{overview,categories,epargne,courses,a_classer}.py`, `app/main.py`.

**Consumes:** `budget_date`, `moved_to`. **Produces:** `scope_clause(p, account_ids, include_mirrors=False,
real_dates=False)` ; `totals.data_range(conn) -> Period | None`.

- [ ] Tests : chaque écran de la colonne de gauche de la fiche suit le mois ; chaque écran de droite ne bouge pas.
- [ ] `scope_clause` lit `budget_date` ; `real_dates=True` pour Abonnements, Courses, À classer et la couverture.
- [ ] Budget : `expected` inclut le montant reporté, `projection` ne le recompte pas.
- [ ] Commit.

### Task 3 : commande, liste et export

**Files:** `app/tabs/_transactions.py`, `app/tabs/transactions.py`, `app/tabs/categories.py`.

**Produces:** `POST /api/tabs/{transactions/{id},categories/transactions/{id}}/month` avec `{"month": "AAAA-MM" | null}` ;
lignes avec `counted_month` (ou null) et `elsewhere` (bool) ; `/list` avec `elsewhere` (nombre).

- [ ] Tests : ligne présente dans les deux mois, sommes sans la ligne grisée, 404, 422, CSV.
- [ ] Commit.

### Task 4 : interface

**Files:** `app/web/ui.js`, `app/web/icons.js`, `app/web/style.css`, `app/web/tabs/{transactions,categories}.js`,
`README.md`.

- [ ] `transactionsTable(rows, { …, countIn })` : bouton par ligne, boîte de choix du mois, étiquette, ligne grisée.
- [ ] Suite complète, puis vérification dans `scripts/demo.py` (ordinateur et téléphone).
- [ ] Commit.
