# Preuves observées dans la CLI

## Contrôle final indépendant

`--final-project-check` est un contrôle statique opt-in distinct, utilisable
seul ou avec `--evidence-manifest`. Il s'exécute sur le projet PBIP local après
les mutations des parcours mono et batch admis ; les variantes non couvertes
et le déploiement sont refusés. Son objet `final_project_check` apparaît dans
la sortie JSON mono ou dans chaque résultat batch, et son statut est présenté
en texte. Un résultat autre que `passed`, y compris `not_run` en dry-run ou
après interruption précoce, ne constitue pas un succès de contrôle. Les échecs
et exceptions bloquent la réussite de la migration. Voir le guide du contrôle
final pour les options admises, codes de sortie et limites.

Ce résultat n'est pas ajouté au manifeste, ne crée aucune référence de preuve
et ne modifie ni `readiness`, ni `readiness_verified`, ni le gate historique.
Un `passed` ne prouve pas l'ouverture Desktop, un refresh, une exécution
sémantique, une parité ou une aptitude à la promotion. Le contrôle observe un
état ponctuel et ne garantit pas que le projet ne changera pas ensuite.

L'option `--evidence-manifest` active la collecte pour une migration mono-fichier ou un batch par répertoire. Sans elle, les sorties et gates historiques restent inchangés. Chaque manifeste 1.0 est écrit dans le répertoire de sortie sous un nom `evidence-<identifiant-aléatoire>.json`, y compris si l'extraction, la génération ou un contrôle échoue. Chaque application reçoit un nouvel identifiant opaque : il ne permet pas de corréler deux migrations d'une même source.

En mono-fichier avec `--json`, la sortie opt-in est un objet JSON contenant `status`, `exit_code`, `evidence_manifest`, `evidence` et les décisions `readiness` pour dev, test et prod. Le nom du manifeste est relatif au répertoire de sortie ; en dry-run il vaut `null` et le manifeste n'est pas écrit. L'échec d'écriture du manifeste produit une sortie d'erreur et un code de sortie non nul. Les messages et journaux historiques hors manifeste peuvent contenir des chemins ou noms sensibles : ils ne sont pas anonymisés par cette option.

Les enregistrements utilisent exclusivement des codes fixes, la version du paquet et un identifiant aléatoire : aucun nom d'application, chemin source, exception ou donnée n'est copié. Une observation de retour du guard peut être référencée comme décrit ci-dessous ; les autres étapes ne reçoivent pas de référence de promotion. Les statuts signifient :

- `generation` : retour de la fonction de génération, sans garantie que le projet soit correct ni qu'un dossier préexistant ait été renouvelé ; un retour négatif ne distingue pas une exception interceptée d'une génération impossible.
- `static_validation` : résultat du validateur existant ; une réussite exige aussi un nombre de fichiers contrôlés positif. Un résultat incomplet ou une exception est `error`.
- `guard` : résultat du guard statique existant si exécuté ; il ne signifie pas que Desktop a été ouvert.
- `qa` : les statuts des quatre sous-étapes sont examinés, pas le seul `overall_status`. Une sous-étape en échec donne `failed`, toutes passées avec des fichiers vérifiés donnent `passed`, et une étape ignorée, incomplète ou en erreur donne `error`. Certaines erreurs internes peuvent toutefois être ignorées par la QA existante.
- Les étapes runtime non exécutées sont `not_run`. En particulier, aucun contrôle Desktop, refresh, exécution sémantique ou parité n'est déduit des contrôles statiques. Les déploiements et la validation de données ne sont pas instrumentés et sont refusés avec cette option.

## Observation du guard et intégrité opt-in

Lorsque le guard est effectivement appelé et retourne un booléen `openable`, `--evidence-manifest` crée `guard-observation-<identifiant-aléatoire>.json` à la racine de sortie. Son JSON contient uniquement `schema_version`, `input_id`, `kind`, `step`, `status`, `reason` et `scope`, avec des valeurs fixes sauf l'identifiant opaque ; son nom relatif figure dans `EvidenceRecord.reference` pour `guard` et dans un `Artifact` avec le SHA-256 des octets écrits. Une exception, un résultat non booléen, un guard non exécuté ou le dry-run ne produisent pas ce fichier. Le diagnostic de conversion éventuellement activé reste un artefact distinct, non référencé comme preuve de promotion.

Ce fichier est **un résumé du retour observé**, pas le rapport du guard, ni un contrôle du contenu ou de l'état final du projet. Il ne prouve pas une ouverture Desktop. Le guard peut aussi modifier le projet et d'autres étapes peuvent le modifier après son passage. `guard` est facultatif dans les politiques actuelles ; aucune référence n'est attribuée à `generation`, `static_validation` ou `qa` sur la foi de leur simple retour. Par conséquent, les readiness dev, test et prod produites ici restent bloquées, même en cas de réussite observée. Ne pas utiliser cette observation comme justificatif de promotion, même si sa référence est intègre.

Avec `--evidence-verify` en plus de `--evidence-manifest`, la CLI ajoute `readiness_verified` pour chaque environnement, séparément de `readiness` déclarative. L'évaluation utilise comme racine le répertoire de sortie absolu et relit les références pour comparer les octets à leurs empreintes ; elle ne relance ni guard, ni validation native, ni autre étape de migration. Elle intervient avant l'écriture du manifeste ; les résultats sont ponctuels, non persistés dans celui-ci, et ne prouvent pas la provenance, la qualité ou la fraîcheur des preuves. En dry-run aucune référence n'est écrite et la readiness reste bloquée. Une racine invalide ou un fichier modifié bloque la vérification de sa référence ; une étape facultative défectueuse ne bloque pas à elle seule une politique. Le gate historique `--gate` et le code de sortie de migration ne sont pas remplacés par ces décisions informatives.

Le fichier du guard est créé exclusivement, sans écrasement, avec le mode demandé `0600` sur les systèmes POSIX ; sous Windows les ACL sont héritées et ce mode ne garantit pas la confidentialité. L'utilisateur doit choisir un répertoire local et des permissions/ACL contrôlés, y compris pour le manifeste, les logs et les fichiers de projet. Aucun durcissement contre un autre processus modifiant simultanément ce répertoire n'est garanti. Une collision ou une erreur d'écriture échoue sans publier de manifeste ; une observation créée par cette invocation est supprimée au mieux si la finalisation ultérieure échoue. Un diagnostic de conversion déjà écrit peut subsister si une étape ultérieure échoue. Les erreurs sont rapportées par des codes fixes. Les contrôles d'intégrité et leurs limites sont détaillés dans le guide de readiness.

Le batch par répertoire (`--batch` ou répertoire positionnel) est également pris en charge. Chaque application possède un contexte indépendant, des JSON intermédiaires temporaires privés et un manifeste distinct, écrit à la racine du répertoire de sortie sous un nom opaque. Avec `--json`, `results` associe chaque nom de base au résultat réel de cette application, au nom relatif du manifeste, à son contenu et à sa readiness. Les noms et les statistiques dans cette sortie et les logs ne sont pas anonymisés ; seul le manifeste ne contient pas les noms ou chemins source. En cas d'échec d'écriture, l'application échoue avec `evidence_error: manifest_write_failed`, sans nom de manifeste fictif. Le code de sortie batch est non nul si une application échoue. Les résultats d'extraction, de génération et des contrôles requis ne sont pas contournés.

En batch, seule la génération et le guard lorsqu'il est exécuté sont instrumentés : les autres étapes restent `not_run`, même si des contrôles internes à la génération ont eu lieu. Le gate historique n'est pas remplacé par la readiness et ne constitue pas une preuve. Les workers sont acceptés, mais la migration est sérialisée par le verrou historique protégeant les statistiques globales. La collecte isole les intermédiaires entre applications de cette invocation ; elle ne protège pas contre deux processus distincts écrivant simultanément le même projet de sortie. Un projet de même nom déjà présent est refusé pour éviter de déclarer une génération réussie sur un ancien projet. Les collisions de noms de base, y compris entre extensions, sont refusées au lieu de la déduplication historique. Le répertoire de sortie doit être extérieur au répertoire d'entrée pour éviter de rescanner des fichiers produits lors d'une invocation ultérieure.

En batch, `--skip-extraction`, `--batch-recursive`, `--force-deployment`, `--batch-config` et `--migration-manifest` sont refusés avec cette option : leurs intermédiaires partagés, collisions ou sémantiques de contournement ne permettent pas cette garantie. Les modes assistant, assessment, fusion, serveur, déploiement et validation de données restent refusés. Aucun manifeste n'est créé pour une combinaison refusée par le parseur.

La liste blanche du batch accepte les options de source et sortie, `--json`, `--dry-run`, workers, calendrier, culture, sources Binary, `--gate`, guard, preflight, autoheal et journalisation. Les autres options explicites, notamment `--qa`, `--validate`, `--post-check`, `--plugins` et les formats alternatifs, sont refusées plutôt qu'ignorées. Les validations mono-fichier activées par défaut ne sont pas exécutées comme étapes distinctes par le batch historique.

Le dry-run batch exécute l'extraction dans un répertoire temporaire supprimé ensuite ; une extraction invalide fait échouer le batch. Il ne lance pas la génération et ne crée aucun manifeste ; les statuts de preuve sont tous `not_run`. Les fichiers QVW sans conversion restent refusés. Le dry-run mono-fichier conserve son comportement historique décrit ci-dessous.

Attention : le dry-run historique peut encore écrire les JSON intermédiaires pendant l'extraction et certains traitements optionnels peuvent avoir des effets de bord. Cette option ne promet que l'absence d'écriture de son propre manifeste en dry-run ; la génération et le rapport de migration sont alors ignorés pour ce mode.
