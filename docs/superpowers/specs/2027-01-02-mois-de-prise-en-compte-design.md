# Mois de prise en compte d'une opération

Approuvé le 02/01/2027.

## Besoin

Le loyer de janvier, viré le 30 décembre, s'ajoute à celui de décembre : deux loyers le même mois, aucun le suivant.
L'utilisateur veut reporter (ou avancer) le montant d'un mois à l'autre **sans toucher à la date du relevé**.

## Approches

- **Retenue : un mois de prise en compte par opération**, à côté de la date bancaire. Les analyses lisent le premier,
  le reste de l'application la seconde.
- Modifier la date : l'opération ne correspond plus au relevé, et son identité (`tx_key`) change, donc doublon à la
  réimportation.
- Deux écritures qui se compensent : fausses opérations dans les listes, les comptages et l'export.

## Ce que fait l'application

- Dans Transactions et Catégories, chaque opération a une commande « Compter dans un autre mois », de 12 mois avant à
  12 mois après celui de sa date. Le mois proposé d'office est le plus proche (le suivant après le 15, sinon le
  précédent). Choisir le mois de la date annule le report.
- L'opération apparaît dans les deux mois : dans le sien, grisée et hors total ; dans l'autre, comptée. Sa date
  affichée est toujours celle du relevé, avec une étiquette « compté en janv. 2027 ».
- Jour retenu là où il en faut un (calendrier, rythme) : le plus proche de la vraie date, soit le 1er du mois pour un
  report, le dernier jour pour une avance.
- Export CSV : colonne « Compté en » (AAAA-MM), remplie pour toutes les lignes.

| Suivent le mois choisi | Gardent la date du relevé |
|---|---|
| Vue d'ensemble, Budget, Analyses, Bilan annuel, Catégories, flux mensuels de l'Épargne, sommes de Transactions | Relevés et leur contrôle, soldes et avoirs, Fiscalité, Abonnements, Courses et rapprochement des tickets, À classer, appariement des virements internes, étendue et fraîcheur des données |

- Le choix survit à la réimportation et à la réanalyse du relevé (rattaché à `tx_key`, comme un classement manuel).
- Jambe miroir d'un virement interne : elle suit sa source, qui seule porte la commande.
- Budget : un montant reporté vers un mois n'est pas « en avance » sur le rythme habituel, et la projection ne le
  compte pas une seconde fois (le loyer attendu le 5 est déjà payé).

## Hors périmètre

Étaler un montant sur plusieurs mois, n'en reporter qu'une partie, reporter automatiquement.

## Choix de réalisation

- `transactions.moved_to` (date ou NULL) et `transactions.budget_date`, colonne générée
  `COALESCE(moved_to, op_date)`, indexée : aucune insertion existante ne change.
- `month_overrides(tx_key, month)` mémorise la décision ; `moved_to` en est dérivé.
- Schéma 17.
