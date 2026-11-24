# Roadmap de développement — Qlik vers Power BI

**État : proposition, aucun lot n'est encore validé par cette roadmap.**

**Date :** 24 novembre 2026
**Référence Qlik :** commit `5bb8fef528f3d8322dd27b6479dac6aa50376a01` ; **référence Tableau :** commit `59f0eea20835f61d353e4b294c9c0d6a8648abb4`.

Cette roadmap opérationnalise la [comparaison Qlik / Tableau](TABLEAU_COMPARISON_NEXT_UPDATES_2026-11-24.md). Elle complète les plans historiques [v12](../DEV_PLAN_v12.md) et [Next Evolution](NEXT_EVOLUTION_EXECUTION_BACKLOG_2026-07-15.md), sans considérer leurs objectifs ou résultats comme validés. Cible : le dépôt Qlik uniquement. Les concepts Tableau sont des références à adapter, pas du code à recopier systématiquement.

## État d'exécution — 24 novembre 2026

La première tranche est implémentée ; les critères complets des lots ci-dessous ne sont pas tous satisfaits.

| Lot | État observé | Suite à réaliser |
|---|---|---|
| 0 | Baseline ciblée : 53 tests réussis. Baseline complète initiale : 3 131 réussis et 2 échecs de chemin Windows trop long. | Formaliser le mini-corpus et la cartographie versionnée des parcours. |
| 1 | Validateurs indisponibles ou en erreur signalés ; guard et validations requis échouent sans succès silencieux ; tests de régression ajoutés. | Revue des parcours et scénarios non couverts, notamment environnement natif. |
| 2 | Contrat de preuves versionné et option CLI `--evidence-manifest` en mono-fichier et batch par répertoire ; l'observation du guard est enregistrée avec référence et empreinte, et `--evidence-verify` déclenche une vérification d'intégrité optionnelle. Le [contrôle statique final](../FINAL_PROJECT_CHECK.md) est accessible via `--final-project-check` sur les parcours pris en charge. | Produire des preuves de promotion appropriées et les relier aux gates ; le contrôle final reste distinct de la readiness et du déploiement. L'observation du guard ne prouve que son retour et la readiness reste bloquée sans justificatifs appropriés. L'intégrité ponctuelle ne démontre ni l'origine ni la qualité. Voir [CLI](../EVIDENCE_CLI.md) et [contrat](../EVIDENCE_READINESS.md). |
| 3 | Inventaire lexical partiel des risques Qlik et résumé dans le rapport comparatif ; option CLI `--conversion-diagnostics` pour persister les diagnostics isolés de chaque application. | Couvrir d'autres chemins producteurs et modes batch ; voir [limites](../CONVERSION_RISK_SCANNER.md). |
| 4 | Journalisation des remplacements destructifs ; publication avec sauvegarde et tentative de restauration en cas d'erreur, tests d'idempotence et de non-mutation. | Élargir aux autres mécanismes de réparation ; la publication multi-fichiers n'est pas atomique et ne protège pas totalement contre les écritures concurrentes ou une interruption brutale. Voir [audit](../REPAIR_AUDIT.md). |
| 5 | Non commencé. | Conditionné à la validation du besoin MCP et des frontières de sécurité. |

**Vérification finale locale :** Python 3.15.2 et pytest 9.2.0 sous Windows ; 3 326 tests réussis et 84 avertissements avec un répertoire temporaire court. Les deux échecs initiaux liés au chemin temporaire Windows n'ont pas fait l'objet d'une correction produit. Aucun test d'ouverture Desktop, de refresh, de parité ou de déploiement n'a été exécuté ; ces résultats restent `not_run`.

**Suite ciblée ultérieure :** 200 tests réussis sur l'observation du guard, l'intégrité, la readiness et les parcours CLI, y compris les échecs d'écriture. La suite complète n'a pas été relancée pour cette tranche. Les trois artefacts de sortie protégés n'ont pas été réécrits par ces tests.

**Contrôle final CLI :** 192 tests ciblés réussis sur le contrôle final, les preuves et les parcours CLI. Il ne certifie ni l'ouverture native ni l'équivalence ; les modes non couverts sont explicitement refusés. Aucun contrôle natif n'a été exécuté ; la suite complète n'a pas été relancée pour cette tranche.

## Objectif et principes

Livrer des migrations dont les limites sont visibles et les résultats vérifiables, en distinguant génération, contrôles statiques, ouverture effective, rafraîchissement, exécution sémantique, comparaison des valeurs et déploiement.

- Une vérification non exécutée vaut `not_run`, jamais `passed`.
- Un contrôle statique ne prouve ni l'ouverture native, ni la validité métier, ni la parité visuelle ou de valeurs.
- Toute approximation ou réparation potentiellement destructive doit être signalée ; aucune substitution silencieuse ne constitue une migration fidèle.
- Maintenir la compatibilité des interfaces publiques autant que possible ; documenter les changements de schéma, de comportement et de code de sortie.
- Utiliser des exemples publics ou synthétiques pour la CI ; les données et preuves privées restent hors du dépôt.
- Les métriques et délais seront définis après la baseline, pas à partir d'une estimation supposée.

## Ordre et dépendances

| Lot | Priorité | Dépendances | Résultat attendu |
|---|---|---|---|
| 0 — Baseline et parcours actifs | P0 | Aucune | État reproductible, corpus et chemins d'exécution identifiés |
| 1 — Validation fail-closed | P0 | Lot 0 | Indisponibilité des validateurs et exceptions visibles et bloquantes |
| 2 — Contrat de preuves | P1 | Lots 0–1 | États explicites, manifestes et décisions de qualité séparés |
| 3 — Couverture de conversion Qlik | P1 | Lots 0–2 | Inventaire du parcours actif et diagnostics par fonctionnalité utilisée |
| 4 — Réparation traçable | P2 | Lots 1–3 | Réparations réversibles, auditées et revalidées |
| 5 — Interface MCP | P3 | Lots 1–2 ; besoin confirmé | Interface optionnelle sur des capacités stables |

Les lots 2 et 3 peuvent être étudiés en parallèle après le lot 1. Le lot 5 est conditionnel ; il ne bloque pas la fiabilisation du moteur.

## Lot 0 — Baseline et parcours actifs

**Responsables suggérés :** Orchestrator, Extractor, Generator, Tester.

- [ ] **B0.1 — Cartographier le chemin public :** entrée CLI, `run_extraction()`, adaptation des objets, `run_generation()`, génération PBIP, contrôles, rapports et codes de sortie. Identifier les variantes mono-fichier, batch, `--skip-extraction`, `--dry-run` et les options pertinentes ; distinguer code actif et helpers non appelés.
- [ ] **B0.2 — Inventorier un mini-corpus reproductible :** sources synthétiques et exemples publics couvrant au minimum une migration valide, une entrée invalide, une expression DAX non prise en charge et un problème de requête M. Noter leur provenance, leurs résultats attendus et les prérequis. Ne jamais intégrer de données clientes.
- [ ] **B0.3 — Capturer la baseline :** environnement Python, commit, commandes, tests ciblés, suite complète si disponible et résultats par fixture. Documenter séparément échecs préexistants, tests ignorés et contrôles natifs non exécutés.

**Points de départ :** `migrate.py`, `qlik_export/extraction_orchestrator.py`, `qlik_export/format_adapter.py`, `powerbi_import/pbip_generator.py`, `tests/` et les exemples du dépôt.

**Terminé quand :** les parcours réels sont documentés et reproductibles sur une machine propre ; le corpus et ses limites sont identifiés ; aucun résultat n'est présenté comme réussi sans exécution. Le lot ne requiert pas de Power BI Desktop ni de compte distant.

## Lot 1 — Validation fail-closed et comportement CLI

**Responsables suggérés :** Orchestrator, Wiring, Tester. **Dépendance :** B0.

Constats à traiter : `openability.py`, `autoheal.py` et `openability_guard.py` remplacent les validateurs DAX/M par des fonctions ne renvoyant aucun problème en cas d'erreur d'import. Dans le chemin CLI mono-fichier, une exception du guard est également interceptée avec un message de niveau debug et le traitement continue. Le guard peut aussi remplacer des expressions invalides par `BLANK()` ou une table vide ; ce comportement doit rester explicitement visible.

- [ ] **V1.1 — Sécuriser les dépendances des validateurs :** supprimer les réussites implicites quand un validateur est indisponible. Produire un diagnostic identifiable et un état bloquant ; conserver la cause technique sans exposer de secrets.
- [ ] **V1.2 — Sécuriser les consommateurs :** vérifier tous les points d'entrée openability, autoheal et guard. Si le contrôle nécessaire est indisponible, ne pas appliquer de réparation ni de fallback destructif en le présentant comme validé.
- [ ] **V1.3 — Propager au CLI et batch :** vérifier les exceptions et codes de sortie des parcours réellement actifs. Pour une validation ou un guard explicitement requis, ne jamais continuer comme si le contrôle avait réussi ; distinguer étape volontairement désactivée et étape échouée. Préserver les options et documenter les éventuelles incompatibilités.
- [ ] **V1.4 — Couvrir les échecs :** simuler indépendamment l'échec d'import DAX et M, une exception pendant l'exécution, un contrôle valide et une expression invalide. Vérifier état, diagnostic, code de sortie et absence de modification des artefacts lorsque la validation est indisponible.

**Fichiers à examiner :** `powerbi_import/openability.py`, `powerbi_import/autoheal.py`, `powerbi_import/openability_guard.py`, `migrate.py`, `tests/test_openability.py`, `tests/test_autoheal.py`, `tests/test_openability_guard.py`, tests CLI existants.

**Terminé quand :** aucun chemin public testé ne transforme un validateur indisponible ou un guard requis en succès ; tests positifs et négatifs passent ; le comportement et les changements de contrat sont documentés. Les fallbacks destructifs restent identifiables, même si les contrôles statiques passent ensuite.

## Lot 2 — Contrat de preuves et readiness

**Responsables suggérés :** Assessor, Reviewer, Orchestrator. **Dépendances :** lots 0 et 1.

- [ ] **E2.1 — Définir un contrat versionné :** pour chaque étape, enregistrer `passed`, `failed`, `not_run` ou `error`, une raison, l'outil/version et une référence de preuve si disponible. Distinguer échec d'une vérification et erreur de son exécution.
- [ ] **E2.2 — Adapter les résultats existants :** relier contrôles statiques, QA, guard, rapports et lineage sans supprimer leurs informations existantes. Représenter les réparations et limitations séparément des résultats d'exécution.
- [ ] **E2.3 — Produire un manifeste de preuves :** version du schéma et de l'outil, identité de l'entrée sans secrets, artefacts produits, statuts, avertissements, limites et empreintes lorsque pertinentes. Utiliser des chemins relatifs sûrs ; ne pas inclure les données intermédiaires ou sources privées par défaut.
- [ ] **E2.4 — Relier les gates existants :** définir explicitement les preuves requises par politique Dev/Test/Prod ; les preuves absentes ou erronées ne passent pas un gate qui les exige. Une dérogation autorisée reste identifiable et ne transforme pas le contrôle en réussite.
- [ ] **E2.5 — Stabiliser les interfaces :** définir la compatibilité de l'export JSON/CLI et les règles de lecture des versions précédentes ; générer un résumé lisible et un résultat machine.

**Points de départ :** `powerbi_import/quality_gates.py`, `powerbi_import/openability.py`, `powerbi_import/qa_pipeline.py`, `powerbi_import/report_packager.py`, `powerbi_import/full_lineage.py`, `migrate.py`.

**Terminé quand :** les tests de schéma, états manquants, compatibilité, données sensibles et politiques passent ; un run statique ne peut pas déclarer Desktop/refresh/parité comme exécutés ; les preuves requises non fournies empêchent la promotion selon la politique.

## Lot 3 — Contrat de conversion et couverture Qlik

**Responsables suggérés :** Dax, Wiring, Extractor, Semantic, Tester. **Dépendances :** lots 0–2.

- [ ] **C3.1 — Inventorier les dispatchs actifs :** extraction → adaptation → conversion DAX/M → TMDL/PBIR, avec fonctions, arités et types connus, comportement sur les valeurs nulles et tests du parcours public. Distinguer explicitement les helpers non branchés.
- [ ] **C3.2 — Définir le registre Qlik :** pour chaque occurrence détectée, enregistrer source, résultat cible, catégorie `exact`, `approximated`, `healed` ou `unsupported`, hypothèses et remédiation. Une classification exacte doit être limitée aux conditions prouvées ; toute métrique agrégée est descriptive.
- [ ] **C3.3 — Implémenter par tranches fondées sur fixtures :** d'abord Set Analysis et agrégations `Aggr`, puis fonctions inter-enregistrements et ordre, puis scripts/connexions QVD et relations associatives. L'ordre détaillé dépend des erreurs constatées dans B0.
- [ ] **C3.4 — Faire persister les diagnostics :** transporter les avertissements depuis l'extraction jusqu'au rapport et au manifeste ; les cas non pris en charge ne doivent pas apparaître comme réussites silencieuses.

**Points de départ :** `qlik_export/dax_converter.py`, `qlik_export/qlik_script_converter.py`, `qlik_export/m_query_generator.py`, `qlik_export/format_adapter.py`, `powerbi_import/tmdl_generator.py`, tests de conversion et d'intégration existants.

**Terminé quand :** chaque tranche comporte au moins un test positif et un test négatif via le parcours public, vérifie les hypothèses sémantiques et la persistance des diagnostics ; l'exécution native et la parité restent `not_run` sans preuves distinctes.

## Lot 4 — Réparations contrôlées et auditables

**Responsables suggérés :** Wiring, Visual, Reviewer, Tester. **Dépendances :** lots 1–3.

- [ ] **H4.1 — Inventorier les mécanismes existants :** comparer `autoheal`, `self_healing_v3`, `m_healing`, les stratégies et leurs journaux avant toute refonte.
- [ ] **H4.2 — Définir un enregistrement commun :** règle, objet, cause, avant/après ou empreintes, confiance, résultat de revalidation et caractère potentiellement destructif ; préserver l'accès aux diagnostics antérieurs.
- [ ] **H4.3 — Encadrer les fallbacks :** rendre les remplacements par `BLANK()` ou table vide explicitement visibles et soumis à une politique ; ne jamais les présenter comme équivalents à la source.
- [ ] **H4.4 — Ajouter des règles sur défauts reproduits uniquement :** commencer par les problèmes PBIR/DAX/M observés sur le corpus, puis tester idempotence, non-régression et refus des cas ambigus.

**Terminé quand :** chaque correction possède une fixture avant/après, une revalidation et un contrôle d'idempotence ; les remplacements destructifs et refus sont auditables ; une réparation ne revendique pas de parité métier.

## Lot 5 — MCP optionnel

**Responsables suggérés :** Orchestrator, Assessor, Tester. **Dépendances :** lots 1–2 ; besoin confirmé.

- [ ] **M5.1 — Valider le besoin :** définir les utilisateurs, les opérations et les frontières de sécurité avant d'ajouter une surface réseau ou locale.
- [ ] **M5.2 — Exposer progressivement des opérations stables :** assessment et résultats de validation en lecture d'abord ; migration seulement avec écriture explicite et chemins contrôlés. Aucun secret dans les arguments ou journaux.
- [ ] **M5.3 — Tester le protocole :** schémas d'entrée/sortie, erreurs, isolation, longs traitements et absence de pollution du transport. Le déploiement reste séparé et exige une confirmation explicite.

**Terminé quand :** contrat et sécurité sont documentés, tests positifs/négatifs passent et les statuts de preuves sont identiques au chemin CLI. Ne pas implémenter ce lot si le besoin n'est pas établi.

## Plan de validation transversal

Après mise en place de l'environnement du projet, commencer par les tests existants les plus proches du lot ; par exemple pour le lot 1 :

```powershell
python -m pytest tests/test_openability.py tests/test_openability_guard.py tests/test_autoheal.py tests/test_m_validator.py tests/test_qa_pipeline.py -q
```

Puis exécuter les nouveaux tests ciblés et les tests d'intégration CLI/batch concernés. Avant clôture d'un lot, exécuter la suite complète si l'environnement le permet :

```powershell
python -m pytest tests/ -q --tb=short
```

Consigner commandes, environnement, dates, nombres de tests, échecs et exclusions. Comparer à B0 sans masquer les échecs antérieurs. Vérifier l'intégrité des rapports générés et exécuter les contrôles natifs uniquement dans un environnement autorisé avec données accessibles ; sinon conserver `not_run`. Un rapport statique positif ne certifie pas l'ouverture ni la parité.

## Première unité de travail recommandée

Commencer par **B0.1–B0.3**, puis un changement limité **V1.1–V1.4** : reproduire les deux validateurs indisponibles, corriger la propagation dans les trois modules et les chemins CLI réellement concernés, et ajouter les tests de régression. Livrer cette tranche indépendamment du registre de parité et du MCP.

## Hors périmètre et décisions ouvertes

- Pas de synchronisation automatique vers Tableau ; comparer séparément les fonctionnalités génériques avant toute reprise inverse.
- Pas de garantie de parité métier ou visuelle, ni d'objectif chiffré sans corpus et méthode définis.
- Définir pendant B0/B1 le format exact du contrat, le traitement des consommateurs existants, les politiques par environnement et le corpus de référence ; ne pas les présumer déjà approuvés.
- Aucun test, migration réelle ou contrôle Desktop n'a été exécuté pour élaborer cette roadmap.