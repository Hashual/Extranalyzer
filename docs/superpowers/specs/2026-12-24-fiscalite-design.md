# Onglet Fiscalité : quoi déclarer, où, avec quels documents

## Intention

Préparer sa déclaration de revenus française sans être spécialiste : savoir ce que les comptes connus de l'application
obligent à déclarer, dans quel formulaire et quelle case, où récupérer chaque document, et **à quelle date chaque
information a été vérifiée**. C'est une aide, pas un conseil fiscal.

## Objectifs / non-objectifs

- Objectifs : comptes à l'étranger et comptes crypto, ventes de cryptos, staking, revenus de Trade Republic, PEA,
  livrets, dépenses donnant un avantage fiscal (dons, garde d'enfants, emploi à domicile, cotisation syndicale).
- Chaque fiche sépare **ce que l'appli sait** (tiré des données), **ce qu'elle ne sait pas** et **ce qu'il faut
  vérifier**, puis donne le formulaire, les cases, les documents, les sources et leur date de vérification.
- Non-objectifs : salaire, logement, activité indépendante, calcul de l'impôt, calcul des plus-values, télédéclaration.
- Anti-objectif : afficher un montant « à déclarer ». L'appli ne montre que ce qu'elle a vu, en le disant (« vu dans vos
  opérations »), et renvoie au document qui fait foi. Une case ou une règle non confirmée est signalée comme telle.

## Contraintes

- Les règles changent chaque année : elles vivent dans un fichier de données par année de revenus, hors du code.
- Kraken n'est lu que par ses soldes : ni achats, ni ventes, ni récompenses. Aucune plus-value calculable.
- Anciens relevés Kraken comptés deux fois : les fiches ne lisent aucune valeur de relevé, seulement l'existence d'un
  compte, sa date de premier relevé et la présence d'un placement ; sinon passer par `double_counted`.
- Aucune requête vers l'extérieur : les liens s'ouvrent dans le navigateur, l'appli n'envoie rien.

## Approches considérées

1. **Page fixe de rappels** : simple, mais ne tient compte ni des comptes ni des réponses ; tout paraît concerner tout
   le monde. Écartée.
2. **Fiches triées par les données et par des questions simples, réponses gardées par année** (retenue). Demande une
   table, mais la liste se réduit à ce qui compte et l'avancement se voit.
3. **Calcul des montants à reporter** : il manque l'historique d'achat, et une erreur coûterait cher à l'utilisateur.
   Écartée ; un futur import de l'historique Kraken pourrait la rouvrir.

## Fichier de règles (`app/fiscal/regles_<année>.toml`)

- En tête : année des revenus, année de déclaration, jour à partir duquel tout doit être relu (ouverture de la
  déclaration), durée au-delà de laquelle une vérification est ancienne, année des formulaires dont viennent les cases.
- `[sources.<id>]` : titre, éditeur, adresse, date de mise à jour de la page, **date à laquelle elle a été relue**
  (`checked_on`).
- `[[calendar]]` : dates utiles. `[[topics]]` : fiches (condition d'affichage, groupe, formulaire, texte, points
  inconnus et à vérifier, question à choix, cases, documents, motifs de libellés, sources).
- Une fiche affiche la date de vérification **la plus ancienne** de ses sources : relire une page, c'est changer une
  seule date. Le chargement refuse un fichier incohérent (source absente ou inutilisée, réponse sans groupe…).
- Le fichier de l'année de revenus la plus récente est utilisé. Mise à jour annuelle : copier le fichier, relire
  chaque source, corriger, changer les dates (mode d'emploi en tête du fichier).

## Tri des fiches

Groupes : **À déclarer**, **À vérifier**, **Dépenses à examiner**, **Rien à faire**. Une fiche part de son groupe de
départ ; la réponse à sa question la déplace ; « Pas concerné » la range dans « Rien à faire ». « Fait » la coche sans la
déplacer. Avancement : fiches faites / fiches à traiter (hors « Rien à faire », et hors dépenses où rien n'est repéré).

## Fraîcheur

Par fiche et pour l'ensemble, du plus grave au moins grave : `outdated` (l'année de déclaration est passée), `recheck`
(la déclaration a ouvert depuis la vérification : les formulaires ont pu changer), `old` (vérification trop ancienne),
`ok`. Un bandeau l'explique en haut de page. Les cases portent l'année du formulaire où elles ont été lues.

## Données et API

- Table `tax_marks(income_year, topic, answer, status, updated_at)`, clé `(income_year, topic)`, version 15 de la base.
- `GET /api/tabs/fiscalite/summary` : tout l'onglet. `PUT /api/tabs/fiscalite/topics/{id}` `{answer, status}` :
  remplace la réponse et l'état de la fiche ; les deux vides suppriment la ligne.
- Dépenses repérées : débits des comptes courants de l'année, hors virements internes et épargne, dont le libellé
  contient l'un des motifs de la fiche (mots entiers, sans accents), hors motifs exclus.
- L'IBAN des comptes reliés à la banque n'est lu que pour son pays ; il ne sort pas de l'API.

## Laissé au constructeur

Mise en page, textes, icône, ordre dans le menu (après Épargne). L'année est fixée par le fichier de règles : les
commandes de période de la barre sont masquées dans cet onglet.
