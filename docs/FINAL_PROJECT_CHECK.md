# Contrôle statique final autonome d'un projet PBIP

## Objet et utilisation

`powerbi_import.final_project_check.check_final_project(project_dir, *, limits=Limits())`
inspecte **en lecture seule** un répertoire local absolu contenant un projet
généré par le pipeline Qlik. Il renvoie un `FinalProjectResult` immuable ;
`to_dict()` fournit un dictionnaire sérialisable en JSON. Le module utilise la
bibliothèque standard et les validateurs existants du dépôt. Aucun fichier de
rapport ou de preuve n'est écrit et aucun correctif n'est appliqué.

Le module reste autonome et peut être appelé directement. La CLI l'utilise
uniquement sur demande avec `--final-project-check`, sur les parcours décrits
ci-dessous. Il n'est pas branché aux gates ni à la readiness. Un appelant
direct doit lui-même garantir l'ordre d'exécution et le choix du projet. Le
résultat n'est pas un manifeste de preuve ni une autorisation de promotion.

## Intégration CLI opt-in

Exemple : `python migrate.py app.json --output-dir out --final-project-check --json`.
Un répertoire positionnel ou `--batch DIR` lance le batch par répertoire.
Sans l'option, aucun contrôle final n'est ajouté et les sorties historiques
restent inchangées.

- En mono, le contrôle intervient après les écritures du parcours admis :
  génération, optimisation, guard, QA, autoheal, réparations, validation de
  schéma, réécriture des connexions et manifeste notamment, puis avant la
  synthèse finale. Un gate ou contrôle antérieur peut interrompre ce parcours :
  le contrôle final reste alors `not_run`.
- En batch, il intervient pour chaque application après génération, guard,
  rapport et gate. Les résultats sont indépendants par application et les
  workers sont sérialisés autour de la migration, comme le batch historique.
  Une extraction isolée temporaire évite de réutiliser les intermédiaires d'une
  autre application. Les sorties de projets déjà présentes et les noms de
  base en collision sont refusés ; la sortie batch doit être hors de l'entrée.
  Le mono refuse aussi un projet déjà présent. Ce n'est pas une protection
  contre d'autres processus écrivant simultanément.
- Le champ `final_project_check` est séparé des validations et des résultats
  evidence. En JSON mono il est à la racine ; en batch il figure dans chaque
  entrée de `results`. En texte son statut est affiché séparément. Le schéma
  est celui de `FinalProjectResult.to_dict()`, y compris les étapes hors
  périmètre à `not_run`. Une exception ou un résultat incomplet produit `error`
  sans message d'exception ; `failed`, `error` et `not_run` ne réussissent pas.
  Un contrôle mono non réussi aboutit au code 5 s'il est atteint ; une erreur
  antérieure conserve son code d'échec. Un échec par application donne le code
  batch 7. Le résultat du contrôle ne remplace pas les autres conditions de
  succès ni les codes d'erreur du parseur.
- En `--dry-run`, le contrôle et la génération ne sont pas exécutés ; le
  statut est `not_run`, raison `dry_run`, et la commande ne renvoie pas de
  réussite de migration. L'extraction est temporaire ; cela ne transforme pas
  l'aperçu en preuve de validité du projet.

Les options explicites admises sont les options d'entrée/sortie, JSON,
dry-run, calendrier, culture, sources Binary, gate, guard/autoheal, journal
console et evidence ; en mono s'ajoutent validation, post-check, comparaison,
optimisation DAX, time intelligence, QA, self-heal v3, stratégies de réparation,
validation de schéma, réécriture des connexions, manifeste et preflight. En
batch, seuls `--workers`/`--parallel` s'ajoutent aux options communes ; les
options de traitement mono y sont refusées au lieu d'être ignorées. Notamment,
configuration externe, wizard, plugins, `--skip-extraction`, batch récursif,
batch-config, manifeste de migration, fusion, assessment, serveur, formats
alternatifs, déploiement (y compris `--workspace`), contournement du gate et
fichier de log sont refusés avant la migration. Les valeurs d'options hors de
cette liste sont également refusées, même en dry-run : étendre les parcours
nécessite d'établir à nouveau l'ordre des écritures.
Lorsqu'une autre option opt-in impose sa propre liste blanche, l'intersection
des listes s'applique ; aucune option n'assouplit les restrictions de l'autre.

Ce contrôle est ponctuel et statique : il ne lance ni Power BI Desktop, ni
refresh, ni exécution sémantique ou déploiement. Il ne garantit pas la fraîcheur
après son retour et n'autorise pas une promotion. Les autres processus doivent
être tenus à l'écart pendant et après l'observation.

## Contrat et états

- `status` : `passed` uniquement si les quatre étapes ci-dessous ont toutes
  réussi ; `failed` pour un refus ou défaut constaté, `error` pour une erreur
  d'exécution ou une couverture impossible à établir. `not_run` n'est jamais
  interprété comme une réussite.
- `structure` : inventaire borné de l'arbre et présence des fichiers essentiels.
- `json_integrity` : lecture bornée, UTF-8 et analyse JSON des fichiers `.json`,
  `.pbip`, `.pbir`, `.pbism` et `.platform` ; refus des clés dupliquées et des
  nombres non finis ; vérification élémentaire des références locales.
- `openability_preflight` : exécution des neuf vérifications du précontrôle
  existant `powerbi_import.openability.check_openability`, **sans le guard**.
  Un résultat incomplet, une erreur de lecture détectée, une découverte TMDL
  différente de l'inventaire ou une exception est bloquant. Les défauts des
  vérifications de sévérité `error` bloquent même si leur liste de problèmes
  est vide. Le contrôle `schema` est consultatif : `warning_count` enregistre
  son échec, sans le transformer en validation de schéma complète.
- `stability` : seconde comparaison des métadonnées de l'arbre après contrôle.
- `desktop_open`, `refresh`, `semantic_execution`, `value_parity`,
  `visual_parity`, `deployment` : toujours `not_run`, raison `outside_scope`.

Chaque étape possède `status` et un `reason` stable, non sensible. Les étapes
non atteintes sont `not_run` / `prerequisite_not_met`. `entries_checked` compte
fichiers et répertoires ; `bytes_checked` somme les tailles déclarées des fichiers
de tout l'arbre, y compris les ressources non analysées. Les résultats ne
contiennent ni chemins, noms de fichiers, contenu, messages de validateurs,
exceptions ou secrets. Ils ne constituent donc pas une liste de corrections.

Le précontrôle est exécuté avec un espace de noms de fonctions isolé pour
observer ses erreurs de lecture actuellement absorbées, sans modifier les
fonctions globales du module utilisé ailleurs. Ce mécanisme dépend de l'API et
des helpers existants : absence, changement incompatible, vérifications
manquantes ou exception entraînent un échec fermé. Les validateurs externes
conservent leurs propres limites ; ce mécanisme ne démontre pas qu'ils analysent
toutes les expressions, ni qu'ils ne masquent jamais une erreur interne.

## Périmètre supporté

Un unique fichier `Nom.pbip` à la racine doit référencer `Nom.Report`, dont
`definition.pbir` doit référencer `../Nom.SemanticModel` par `byPath`. Sont
exigés les deux `.platform`, `definition.pbism`, `definition.pbir`, les TMDL
`database.tmdl`, `model.tmdl`, au moins une table TMDL directe non vide, et
`definition/version.json`, `definition/report.json`,
`definition/pages/pages.json`. Chaque page de `pageOrder` doit avoir son
`page.json` ; `activePageName`, s'il est renseigné, doit figurer dans l'ordre.
Chaque répertoire de page ou de visuel doit contenir son descripteur JSON objet ;
les descripteurs essentiels doivent également être des objets JSON.
Les TMDL essentiels doivent être non vides et tous les TMDL lisibles en UTF-8 ;
les TMDL optionnels vides sont acceptés, comme ceux produits par le générateur.
Les TMDL cachés ou à extension de casse différente sont refusés car leur
couverture par les glob du précontrôle n'est pas portable.

Cette tranche refuse volontairement les variantes non couvertes, notamment
plusieurs fichiers PBIP, les rapports connectés à un modèle externe par ID ou
un autre agencement. Un échec ne prouve pas nécessairement qu'un projet est
inutilisable. La présence de fichiers et les références vérifiées ne constituent
pas une validation des schémas PBIP/PBIR, des bindings, des ressources, des
tables déclarées dans le modèle ni de l'exhaustivité des pages ou visuels.
Les heuristiques existantes ne sont pas des parseurs complets DAX, M ou TMDL.
Même un `passed` ne démontre **ni validité complète DAX/M/TMDL, ni ouverture
Power BI Desktop, ni refresh, exécution sémantique ou parité métier/visuelle**.

## Limites de ressources et sécurité

`Limits` permet seulement de réduire les plafonds : 10 000 entrées, profondeur
32, 8 Mio par fichier et 128 Mio cumulés. Les limites s'appliquent à l'arbre
entier, pas seulement aux fichiers interprétés ; les limites invalides et les
dépassements bloquent. Il n'y a pas de garantie de délai maximal : des systèmes
de fichiers lents peuvent bloquer des appels système. Les chemins relatifs,
les chemins UNC et les composants `..` sont refusés. Les liens symboliques,
jonctions et autres points de réanalyse Windows sont refusés dans le chemin
d'accès et dans tout l'arbre ; les fichiers spéciaux sont également refusés.
Les fichiers sont ouverts en lecture ; `O_NOFOLLOW` est utilisé s'il existe.

**Hypothèse indispensable :** arbre local stable et non hostile pendant tout
le contrôle, avec droits de lecture constants. La bibliothèque standard ne
fournit pas ici de parcours atomique portable par descripteurs pour tous les
composants, notamment sous Windows. Une modification concurrente entre
vérification et ouverture peut donc faire suivre un lien ou une jonction, lire
un fichier non prévu, dépasser une limite, être masquée par le précontrôle ou
échapper aux comparaisons de métadonnées. Le second inventaire détecte certains
changements, pas tous ; ce contrôle n'est ni un bac à sable ni un instantané
transactionnel. Isoler les écrivains et contrôler les permissions ; ne pas
l'utiliser sur un arbre adversarial. Aucun résultat ne garantit l'état ultérieur.

## Vérification de cette tranche

Les tests dédiés construisent leurs projets sous des répertoires temporaires,
dont un avec le vrai générateur. Ils testent notamment succès, refus, erreurs,
couverture du précontrôle, validateurs indisponibles, limites, absence de
mutation et jonctions Windows. Aucune suite complète ni validation native ne
sont implicites dans leur réussite.