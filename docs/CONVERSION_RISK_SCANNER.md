# Inventaire lexical des risques de conversion Qlik

Les API publiques `qlik_export.scan_intermediate(data)` et
`qlik_export.scan_intermediate_directory(directory)` retournent un dictionnaire
JSON sérialisable. La seconde lit les onze fichiers intermédiaires attendus ; elle
signale les fichiers absents, invalides, illisibles ou trop volumineux. Utiliser
le répertoire de l'extraction **de l'application courante** : le scanner ne
peut pas vérifier la provenance ou la fraîcheur des données.

Le statut est toujours `partial` : seules certaines expressions, certains appels
du script et les sources QVD littérales suivant `FROM` ou déclarées par un type
QVD sont reconnus. Les fonctions inter-enregistrements incluent `Above`, `Below`,
`Peek`, `Previous` et `RangeSum`. Les chemins dynamiques, variables, syntaxe non
reconnue et contexte sémantique ne sont pas résolus. Les fichiers, textes, nœuds,
profondeur et diagnostics sont bornés ; un dépassement est signalé dans
`input_issues`. Une liste vide ne démontre ni prise en charge ni absence de risque.

Les catégories décrivent un risque potentiel, jamais une conversion observée ou
un statut exact. Les contrôles de conversion, exécution native et parité restent
`not_run`. Les occurrences dupliquées ne sont pas dédupliquées. Les contenus,
chemins de données et clés arbitraires ne sont pas exportés ; un pointeur JSON
contenant une clé non reconnue est remplacé par `null`.

Dans les propriétés de feuille (`cells[].properties`) et les paramètres de
visuel (`settings`) conservés par l'extraction, le scanner reconnaît aussi les
expressions `qv` de tri `qHyperCubeDef.qDimensions[]/qMeasures[].qDef.qSortCriterias[].qExpression`
et les conditions de calcul `qCalcCond` ou `qCalcCondition.qCond` de l'hypercube
ou d'une dimension/mesure. Seules les signatures lexicales enregistrées y sont
signalées ; l'existence ou la conservation du tri et des conditions dans le
rapport généré ne sont pas vérifiées. Les champs `qv` de titres, messages ou
autres propriétés ne sont pas analysés. La même propriété copiée dans une
feuille et un visuel produit deux occurrences, sans dédupliquer ni prouver que
les deux copies sont utilisées. Les pointeurs sûrs et offsets désignent le
champ intermédiaire, pas nécessairement l'objet source ou la cible générée.

Le rapport comparatif HTML existant inclut automatiquement un résumé agrégé,
explicitement partiel et distinct des statuts de migration. S'il ne peut pas
scanner, il l'indique sans reproduire l'exception. Les autres sections historiques
du rapport conservent leurs propres règles de confidentialité.

## Persistance CLI opt-in avec preuve

Ajouter `--conversion-diagnostics --evidence-manifest` à une migration mono ou
à `--batch DIR` ; `--output-dir DIR` choisit le répertoire de sortie et `--json`
retourne un objet exploitable. L'option n'est pas activée par défaut et exige
une extraction fraîche : `--skip-extraction` est refusé. Les modes batch-config,
manifest de migration, serveur et autres parcours non pris en charge sont
refusés ; les options mono non compatibles avec l'isolation sont aussi refusées.
Le batch récursif, les noms d'entrée dupliqués et une sortie dans le répertoire
source sont refusés dans le parcours preuve. Les projets déjà présents ne sont
pas réutilisés : choisir une autre sortie ou les gérer explicitement.

Chaque extraction réussie utilise un répertoire temporaire propre à l'application.
Le scanner le lit avant sa suppression et avant la génération ; un échec de
génération ultérieur n'efface pas cette observation. Le batch conserve une
observation par application même avec plusieurs workers. Les extractions
échouées ou non réalisées sont `not_run` et ne sont jamais remplacées par une
extraction précédente. En `--dry-run`, l'extraction utilise un répertoire
temporaire, mais le scanner est `not_run`, aucun diagnostic ou manifeste n'est
écrit, et la génération n'est pas exécutée. Les journaux sur disque sont refusés
avec cette combinaison. Les temporaires eux-mêmes sont créés puis supprimés.

Un résultat scanné a toujours `status: partial`, y compris si aucun problème n'a
été détecté. Un fichier intermédiaire absent, illisible, invalide ou trop grand
est décrit dans `input_issues` du diagnostic et ne transforme pas le scan en
résultat complet. Une exception du scanner est `error` et entraîne un code de
sortie non nul. Une erreur de création du diagnostic ou du manifeste est
également signalée avec un code de sortie non nul, ainsi qu'un échec du nettoyage
temporaire. En batch, les autres
applications conservent leur propre résultat.

Le fichier `conversion-diagnostics-<identifiant>.json` contient l'inventaire du
scanner, sans expression brute ni noms ou chemins d'application. Le manifeste
`evidence-<identifiant>.json` le référence par un nom généré et un SHA-256 ; sa
liste `limitations` inclut `conversion_scan_partial`, `conversion_scan_not_run`
ou `conversion_scan_error`. La sortie CLI JSON expose aussi
`conversion_diagnostics` (`status`, `reason`, `artifact`) par application ; ce
champ vaut `null` pour l'artefact en cas de non-exécution ou d'erreur d'écriture.
Les erreurs ne recopient pas le texte des exceptions. Le manifeste ne contient
ni noms ni chemins sensibles ; la sortie JSON batch et les autres artefacts de
migration peuvent néanmoins contenir des noms, chemins ou données sensibles.

La création est exclusive : un fichier existant, y compris un lien, n'est pas
écrasé ; une collision est une erreur. Les identifiants sont propres à chaque
exécution. Le diagnostic est créé avec le mode demandé `0600` sous POSIX, sous
réserve des restrictions supplémentaires de l'umask. Sous Windows, ce mode ne
garantit pas des ACL privées : protéger le répertoire de sortie et ses ACL avant
exécution. Les permissions des fichiers existants ne sont pas modifiées. Si le
diagnostic est créé mais que le manifeste échoue ensuite, le diagnostic peut
rester orphelin : son nom figure dans la sortie lorsque disponible ; ne pas
relancer en supposant qu'il a été supprimé.

Le diagnostic n'est pas une preuve de conversion réussie et ne modifie ni les
gates ni la readiness. Conversion réelle, exécution native et parité restent
`not_run` dans le scan ; les autres étapes de preuve ont leurs propres statuts.
Le rapport comparatif existant reçoit son répertoire de l'appelant ; il ne
garantit pas lui-même que cette extraction correspond au projet comparé.