# Comparaison Qlik / Tableau et prochaines évolutions

## Périmètre et méthode

- Date de l'analyse : 24 novembre 2026 ; inspection statique, sans exécution des tests.
- Qlik-To-PowerBI : branche `main`, commit `5bb8fef528f3d8322dd27b6479dac6aa50376a01`, version déclarée 12.0.0.
- [TableauToPowerBI](https://github.com/cyphou/TableauToPowerBI) : branche `main`, commit `59f0eea20835f61d353e4b294c9c0d6a8648abb4`, version déclarée 44.0.0. Une copie temporaire a servi à la comparaison ; le dépôt Tableau n'a pas été modifié.
- Les numéros de version ne sont pas comparables comme mesure de maturité. La présence d'un module ne démontre ni son branchement effectif ni sa fiabilité. Toute reprise doit être adaptée au modèle Qlik et testée sur le chemin public.

## Constats

| Sujet | Qlik | Tableau | Piste |
|---|---|---|---|
| Validation | Précontrôle statique dans `powerbi_import/openability.py` ; gates Dev/Test/Prod dans `powerbi_import/quality_gates.py`. | Contrats distincts pour readiness, round-trip et preuves d'exécution. | Séparer explicitement validation statique, ouverture Desktop, refresh, exécution sémantique et déploiement. |
| Parité fonctionnelle | Convertisseurs et rapports existants ; pas de module homonyme `parity_registry.py`. | Registre de fonctionnalités et scan par classe de couverture. | Construire un inventaire Qlik par fonctionnalité utilisée, sans interpréter un score comme une preuve de parité. |
| Réparation | `self_healing_v3.py`, `m_healing.py`, `repair_strategies.py` et journal de réparation existent. | Contrat de réparation central et modules spécialisés DAX/M/visuels. | Évaluer les chevauchements avant d'harmoniser les actions et leur niveau de confiance. |
| Intégration agents | API REST présente ; pas de module `powerbi_import/mcp_server.py`. | Serveur MCP avec catalogue d'outils et déploiement protégé. | Étudier une interface MCP après stabilisation des contrats de qualité. |
| Preuves | Rapports de comparaison, lineage et packaging existent. | Manifestes de preuves, états d'exécution et scorecard de readiness. | Réutiliser les rapports Qlik dans un contrat de preuves versionné. |
| Spécificités source | Extraction et lineage des scripts de chargement Qlik. | L'extraction, les calculs et les workflows Tableau sont propres à Tableau. | Adapter les concepts, pas copier les détecteurs ni les règles de conversion source. |

**Point de vigilance concret :** dans `powerbi_import/openability.py`, les exceptions lors de l'import des validateurs DAX ou M sont interceptées et remplacées par des fonctions qui ne remontent aucune erreur. Un validateur indisponible peut donc sembler réussir : ce cas doit être rendu visible et testé. Par ailleurs, ce précontrôle ne lance pas Power BI Desktop ; un résultat statique positif ne prouve pas l'ouverture effective.

## Backlog proposé pour Qlik

### P0 — Contrat de validation et baseline

1. Relever les chemins effectivement exécutés de l'extraction jusqu'au PBIP, les résultats actuels et les tests disponibles ; établir une baseline reproductible sur des exemples publics/synthétiques.
2. Distinguer dans un rapport versionné : génération, contrôle statique, ouverture Desktop, refresh, exécution DAX/M, comparaison de valeurs et déploiement. Utiliser `not_run` si une vérification n'a pas été exécutée ; ne pas promouvoir un résultat statique en réussite native.
3. Rendre explicite et bloquante, ou au minimum indéterminée selon la politique choisie, l'indisponibilité des validateurs DAX/M ; préserver des diagnostics exploitables.

**Acceptation :** tests positifs et négatifs par état, cas de validateurs indisponibles, sérialisation stable ; aucune preuve Desktop ou de parité ne peut être déduite d'un précontrôle seul. Établir séparément les résultats des tests ciblés, du corpus et, si disponibles et autorisés, des contrôles natifs.

### P1 — Matrice de couverture Qlik et diagnostics

1. Inventorier les fonctions et transformations effectivement accessibles depuis le pipeline public, leurs entrées acceptées et leurs limites.
2. Classer chaque fonctionnalité utilisée comme exacte, approximative avec avertissement, réparée sous conditions, ou non prise en charge ; préciser hypothèses, impact et action manuelle.
3. Prioriser notamment Set Analysis, `Aggr`, fonctions inter-enregistrements, scripts Qlik, associations/relations et sources QVD. Aucun classement « exact » sans preuve adaptée au contexte.

**Acceptation :** cas producteurs positifs et négatifs, warnings persistants jusqu'au rapport, aucune conversion non prise en charge silencieuse. Les poids d'un score éventuel restent descriptifs, non une mesure de parité réelle.

### P1 — Preuves et readiness

1. Définir un manifeste versionné regroupant provenance, versions, contrôles et limites, rapports de lineage, alertes et réparations.
2. Relier ce manifeste aux gates existants sans confondre décision Dev/Test/Prod et preuve d'exécution native.
3. Inclure les états non exécutés et les limitations connues ; ne pas inclure de secrets ou de données source sensibles par défaut.

**Acceptation :** tests de schéma, de reproductibilité et de cas incomplets ; absence de faux feu vert lorsque les preuves exigées manquent.

### P2 — Réparations auditables

1. Comparer les contrats de réparation existants aux concepts Tableau : action, diagnostic initial, règle, changement, confiance et résultat de revalidation.
2. Ajouter des contrôles PBIR visuels uniquement pour des défauts reproduits sur des sorties Qlik, avec tests avant/après et idempotence.
3. Refuser toute réparation ambiguë ou susceptible de modifier silencieusement le sens métier.

**Acceptation :** réparation traçable, idempotente et revalidée ; un cas ambigu reste signalé plutôt que corrigé arbitrairement.

### P3 — Surface MCP et expériences opérateur

Étudier une interface MCP sur les capacités Qlik déjà stables : assessment, migration, qualité et précontrôle. Schémas typés, erreurs structurées, chemins autorisés et tests de protocole sont requis. Le déploiement reste une opération séparée, protégée et explicite. La faisabilité et le besoin utilisateur sont à confirmer avant implémentation.

## Synchronisation dans l'autre sens : Qlik vers Tableau

La feuille historique `TABLEAU_PARITY_SYNC_ROADMAP_2026-06-24.md` recommande notamment des modules de lineage de scripts Qlik et des options CLI. Dans le commit Tableau inspecté, les modules homonymes `script_lineage.py`, `script_lineage_report.py`, `automation.py` et `repair_strategies.py` ne sont pas présents sous `powerbi_import`, mais plusieurs autres composants cités par ce document existent déjà. Cette observation ne démontre pas l'absence de fonctionnalités équivalentes ailleurs.

Avant toute reprise vers Tableau :

1. Vérifier si le besoin concerne réellement Tableau : un parseur de script Qlik ne doit pas être porté tel quel vers les classeurs ou les flux Tableau Prep.
2. Comparer les contrats de lineage, de réparation et d'automatisation existants, puis identifier les capacités génériques réellement manquantes.
3. Ajouter uniquement les capacités pertinentes, avec adaptateurs propres à la source, tests du parcours public et compatibilité CLI ; ne pas viser la parité de noms de fichiers ou d'options comme objectif en soi.

## Sources et limites

- Qlik : `README.md`, `pyproject.toml`, `powerbi_import/openability.py`, `powerbi_import/quality_gates.py` et la feuille historique mentionnée ci-dessus.
- Tableau, au commit inspecté : [README](https://github.com/cyphou/TableauToPowerBI/blob/59f0eea20835f61d353e4b294c9c0d6a8648abb4/README.md), [roadmap](https://github.com/cyphou/TableauToPowerBI/blob/59f0eea20835f61d353e4b294c9c0d6a8648abb4/docs/ROADMAP.md), [registre de parité](https://github.com/cyphou/TableauToPowerBI/blob/59f0eea20835f61d353e4b294c9c0d6a8648abb4/powerbi_import/parity_registry.py), [readiness](https://github.com/cyphou/TableauToPowerBI/blob/59f0eea20835f61d353e4b294c9c0d6a8648abb4/powerbi_import/release_readiness.py) et [serveur MCP](https://github.com/cyphou/TableauToPowerBI/blob/59f0eea20835f61d353e4b294c9c0d6a8648abb4/powerbi_import/mcp_server.py).
- La documentation Tableau rapporte un corpus en échec au 13 novembre 2026 malgré des tests automatisés réussis ; il s'agit d'une observation documentée, pas d'une validation reproduite ici.
- Aucune migration réelle, ouverture Desktop, exécution sémantique, comparaison de valeurs ou opération distante n'a été effectuée dans cette analyse.