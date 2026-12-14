# Audit ciblé des réparations d’openability

Cette tranche du lot 4 concerne uniquement les fallbacks TMDL de `ensure_openable`.
Elle ne constitue pas un contrat d’audit commun à tous les mécanismes de réparation.

## Inventaire succinct

- `autoheal` retourne des actions avec fichier, objet, avant/après, source, confiance
  et validation, ainsi que les erreurs restantes.
- `m_healing` produit des actions en mémoire avec règle, catégorie, confiance et
  avant/après ; ce rapport ne remplace pas une validation complète du projet.
- `self_healing_v3` utilise les enregistrements de récupération lorsqu’ils sont
  fournis ; `self_healing_report` peut enregistrer des entrées en JSON ou JSONL.
- `repair_strategies` retourne des résultats par stratégie, avec état et problèmes ;
  son contrat est distinct de ceux ci-dessus.

## Fallbacks du guard

Les compteurs `measure_fixes` et `partition_fixes` restent disponibles. Lorsque
le fallback est exécuté, `safety_fallback` contient aussi :

- `potentially_destructive` et `warning` : une mesure remplacée par `BLANK()` ou
  une partition remplacée par une table vide n’est pas sémantiquement équivalente.
- `actions` : une entrée par objet, avec règle, type, nom, chemin relatif au projet,
  numéro de ligne de la déclaration avant fallback, cause et empreintes SHA-256
  UTF-8 des expressions avant/après. Le texte complet n’est pas recopié dans cet audit.
  La ligne et l’empreinte avant décrivent l’état **après autoheal**, pas nécessairement
  le modèle initial. La cause distingue DAX invalide, M invalide et source M vide.
- `replacement_validation` indique que le validateur statique de l’expression de
  remplacement l’a acceptée. `post_fallback_static_openable` rapporte séparément
  le contrôle statique du projet après fallback ; `final` conserve ses diagnostics.
- `commit_status` vaut `committed` si la publication a abouti, `discarded` si
  elle a été abandonnée, `rolled_back` si une erreur de publication a été suivie
  d'une restauration, ou `rollback_failed` si cette restauration est incomplète.
  Un avertissement est journalisé seulement si un fallback destructif a été commis.

Le comportement par défaut reste inchangé. En particulier, le mode strict signale
une violation et retourne un état bloquant, mais ne revient pas sur les changements
déjà commis par le comportement existant. Une seconde exécution sur un projet devenu
statiquement valide ne reproduit pas ces actions.

## Publication et reprise

La copie de préparation conserve un instantané en octets des TMDL. Avant de
publier, le guard vérifie l'ensemble des TMDL du projet, prépare toutes les copies
de sauvegarde et les remplacements dans le répertoire parent du projet, puis remplace
les fichiers modifiés un par un. Des points de montage imbriqués peuvent toutefois
placer une cible sur un autre système de fichiers et faire échouer son remplacement.
Les créations et suppressions de TMDL pendant la
préparation sont refusées. Un fichier à modifier dont le chemin traverse un lien
symbolique est également refusé. Les octets de sauvegarde sont comparés à
l'instantané, y compris les fins de ligne originales.

Le résultat comporte `publication` : état (`unchanged`, `committed`, `discarded`),
nombre de fichiers modifiés, `rollback_failures` et `recovery_dir`. Si la publication
échoue, `PublicationError` est levée ; ses attributs `publication` et `result`
contiennent l'état et l'audit préparé, y compris les actions du fallback. Un retour
`rolled_back` signifie que les remplacements tentés ont été restaurés ou qu'ils
étaient déjà identiques à leur état initial. Pour `rollback_failed`, les chemins
relatifs en échec sont listés et les sauvegardes sont conservées sous `recovery_dir`,
dans le répertoire parent du projet. Comparer les versions et restaurer manuellement
avant de relancer. Le guard ne remplace pas un fichier dont les octets ont changé
depuis sa propre publication. Si le nettoyage du répertoire temporaire échoue,
`recovery_dir` indique aussi les résidus, même après succès ou restauration.
Ces copies peuvent contenir des données sensibles ; sécuriser puis supprimer les
résidus après vérification. La reprise n'est ni automatique ni persistée dans un
journal ; l'appelant doit conserver les informations de l'exception.

## Limites

L’audit est retourné en mémoire : il n’est pas automatiquement conservé entre les
exécutions. Les empreintes ne permettent pas de restaurer les expressions ; les noms,
chemins et empreintes peuvent eux-mêmes révéler des informations sensibles. Une
exception avant la publication ne produit pas nécessairement d’audit exploitable.
La publication de plusieurs fichiers n’est **pas atomique** : des lecteurs peuvent
voir un état intermédiaire, et une interruption brutale peut laisser des fichiers
partiellement publiés et des sauvegardes à rechercher manuellement. Aucun verrou
interprocessus ni journal durable n'est fourni ; les contrôles de concurrence ne
suppriment pas les courses entre vérification, remplacement et restauration. La
protection couvre les octets et les métadonnées copiées par `copy2`/`copystat`, pas
toutes les ACL, liens matériels ou caractéristiques propres au système de fichiers.
Les validateurs et le parseur couvrent uniquement les
formes TMDL reconnues ; un résultat statique positif ne prouve ni l’ouverture dans
Desktop, ni le rafraîchissement, ni la parité métier. Sauvegarder le projet avant
réparation et conserver séparément le résultat si une traçabilité durable est requise.