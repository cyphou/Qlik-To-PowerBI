# Contrat de preuves et readiness — première tranche

Cette API Python est **opt-in** : elle ne modifie ni les résultats des validateurs, ni le gate historique `QualityGate.evaluate()`. La CLI propose séparément une collecte et une vérification d'intégrité opt-in, décrites ci-dessous. Elle ne réalise aucune validation native et ne certifie pas la migration. Les lots 1 et 2 de la roadmap ne sont pas déclarés terminés par cette tranche.

## Contrat 1.0

`EvidenceManifest` contient `schema_version`, `input_id`, `tool`, `tool_version`, les tableaux `records`, `artifacts`, `warnings`, `limitations` et `repairs`. Chaque enregistrement associe une étape unique à un état `passed`, `failed`, `not_run` ou `error`, une raison sous forme de code, un outil et sa version, et une référence facultative. Une étape exécutée exige un outil et une version. `not_run` ne peut pas référencer une preuve. `passed` sans référence est conservé comme déclaration, mais **ne satisfait jamais une exigence de promotion**. Une étape absente est `not_run`, pas `passed`.

Les listes d'avertissements, limites et réparations contiennent des codes distincts des résultats d'exécution. Elles sont purement déclaratives : elles ne bloquent pas automatiquement la décision et ne remplacent pas une politique sur les réparations. Le manifeste ne charge ni n'exporte les sources, les données intermédiaires ou les journaux.

L'identifiant de l'entrée doit être un identifiant opaque non sensible choisi par l'appelant, pas un chemin ni une URL. Les champs textuels sont des identifiants/codes ASCII et les références et chemins d'artefacts sont relatifs, portables et sans segments `.` ou `..`, URL, échappements ou paramètres. L'empreinte SHA-256 facultative est une chaîne hexadécimale minuscule. Ces contraintes **ne détectent pas tous les secrets ou données personnelles** : l'appelant doit vérifier tous les codes, noms et chemins avant export. Ne pas y copier d'exceptions brutes, de noms clients, de jetons ou de données privées.

Les références et empreintes sont des déclarations : le contrat et la readiness **par défaut** ne vérifient ni existence, ni contenu, ni empreinte, ni authenticité, ni confinement réel des fichiers ou liens symboliques. La vérification locale optionnelle décrite ci-dessous ajoute un contrôle d'intégrité, mais pas de provenance. Un appelant capable de fabriquer un manifeste peut aussi fabriquer les empreintes : contrôler la provenance avant toute décision opérationnelle.

`to_dict()`/`to_json()` produisent le schéma 1.0 ; `from_dict()`/`from_json()` l'acceptent strictement, rejettent champs manquants ou inconnus, doublons et versions inconnues. Aucun ancien format n'est présumé compatible ni automatiquement converti. Sans les options de preuve, la CLI et les exports historiques ne changent pas.

## Politiques initiales proposées

| Cible | Étapes requises : état `passed`, outil, version et référence |
|---|---|
| Dev | `generation`, `static_validation` |
| Test | Dev + `qa`, `desktop_open` |
| Prod | Test + `refresh`, `semantic_execution`, `value_parity`, `visual_parity` |

Ces politiques sont des valeurs initiales codées, non validées pour une organisation donnée ; elles ne sont pas personnalisables dans cette tranche. Elles n'exigent pas `guard` ni `deployment` : le déploiement ne peut pas être un prérequis à sa propre autorisation. Les étapes non requises restent visibles, même en échec. Aucun mécanisme de dérogation n'est fourni. Une preuve requise absente, sans référence, en échec ou en erreur bloque la readiness ; une approbation historique ne la transforme pas en réussite.

Un résultat statique ne remplit jamais automatiquement les preuves `desktop_open`, `refresh`, `semantic_execution`, `value_parity`, `visual_parity` ou `deployment`. Même si toutes les déclarations requises existent, `ready` signifie uniquement que les champs de la politique sont renseignés, pas qu'ils ont été vérifiés indépendamment.

## Utilisation

```python
from powerbi_import.evidence import EvidenceManifest, EvidenceRecord
from powerbi_import.quality_gates import GateEnvironment, QualityGate
from powerbi_import.readiness import evaluate_readiness

manifest = EvidenceManifest(
    input_id="app-opaque-001", tool="migration-tool", tool_version="12.0",
    records=(
        EvidenceRecord("generation", "passed", "generated", "generator", "12.0", "proofs/generation.json"),
        EvidenceRecord("static_validation", "passed", "checked", "validator", "12.0", "proofs/static.json"),
    ),
    limitations=("native_checks_not_run",),
)
result = evaluate_readiness(manifest, GateEnvironment.DEV)
print(result.summary())
print(result.to_dict())
json_text = manifest.to_json()
restored = EvidenceManifest.from_json(json_text)

metrics = {
    "fidelity_score": 100, "error_count": 0,
    "pii_fields_detected": 0, "pii_fields_masked": 0,
}
combined = QualityGate().evaluate_with_evidence("app-opaque-001", GateEnvironment.DEV, metrics, restored)
```

Le gate combiné exige les deux décisions : gate historique et readiness. L'`app_id` du gate doit correspondre exactement à l'`input_id` du manifeste ; cela ne vérifie toutefois pas l'identité réelle de la source. Il rejette par `ValueError` un manifeste ou environnement invalide et des métriques critiques absentes ou mal typées. Pour tous les environnements, il exige explicitement `fidelity_score`, `error_count`, `pii_fields_detected` et `pii_fields_masked`. En Prod, il exige aussi `image_count`, `images_reviewed`, `m_query_count` et `m_queries_reviewed`. Si `rls_audit_passed` est fourni, il doit être booléen ; le gate historique décide quand cet audit est requis. Les seuils et sévérités historiques restent inchangés, notamment les contrôles d'images et de requêtes M de sévérité moyenne non bloquants. Les métriques elles-mêmes ne sont pas vérifiées par cette API.

## Vérification locale opt-in

`verify_referenced_artifacts(manifest, root, *, max_bytes=...)` examine chaque enregistrement qui possède une référence, y compris les étapes facultatives ou en échec. La référence doit correspondre **exactement** au chemin d'un `Artifact` dans le même manifeste, avec une empreinte SHA-256 renseignée. Les artefacts non référencés ne sont pas examinés ; plusieurs étapes peuvent partager une même référence. Les résultats sont des objets immuables par étape (`step`, `verified`, `reason`), sans chemin, empreinte ou exception brute.

La racine est un répertoire absolu fourni explicitement par l'appelant, sans `..` ni chemin réseau UNC. L'appelant doit choisir un stockage local : un lecteur réseau mappé ou un montage réseau n'est pas détecté. Ses composants et les composants des références sont contrôlés par `lstat` : liens symboliques et points de réanalyse Windows (notamment jonctions) sont refusés ; les composants intermédiaires doivent être des répertoires et la cible un fichier régulier. Les références respectent aussi les règles du contrat, avec en plus le refus des noms de périphériques Windows et des segments terminés par un point. La lecture est bornée à 16 Mio par fichier par défaut, avec un maximum configurable de 64 Mio ; dépassement et erreurs d'accès bloquent. Le SHA-256 calculé sur les octets lus doit correspondre à celui déclaré.

```python
from powerbi_import.evidence_integrity import verify_referenced_artifacts
from powerbi_import.readiness import evaluate_readiness_verified
from powerbi_import.quality_gates import GateEnvironment

# manifest est un EvidenceManifest validé ; root est un chemin local absolu
# choisi par l'appelant, et non déduit du contenu du manifeste.
integrity = verify_referenced_artifacts(manifest, root, max_bytes=1024 * 1024)
result = evaluate_readiness_verified(manifest, GateEnvironment.DEV, root)
print([item.to_dict() for item in integrity], result.to_dict())
```

`evaluate_readiness_verified` réexécute les lectures à chaque appel et exige, pour chaque étape requise, à la fois la readiness déclarative habituelle et une intégrité vérifiée. Une étape facultative défectueuse reste visible mais ne bloque pas la politique. Un fichier supprimé après une réussite est `file_missing` ; un fichier modifié ou issu d'une autre exécution avec une empreinte différente est `digest_mismatch`. Un résultat précédent ne peut pas être transmis comme preuve de vérification. `QualityGate.evaluate_with_evidence()` continue d'utiliser la readiness déclarative. La CLI peut calculer séparément cette vérification avec `--evidence-verify` et `--evidence-manifest` ; elle ne remplace ni le gate historique ni la readiness déclarative et n'effectue aucune validation native. L'appelant doit explicitement utiliser son résultat pour sa décision.

Codes possibles : `verified`, `artifact_not_declared`, `digest_missing`, `invalid_root`, `unsafe_path`, `link_refused`, `not_directory`, `not_regular_file`, `file_missing`, `file_too_large`, `digest_mismatch`, `file_changed`, `file_unavailable`. Une configuration de taille invalide lève `ValueError` sans exposer de valeur sensible. Une racine invalide bloque les références, mais n'ajoute pas d'erreur globale lorsqu'il n'y en a aucune ; les étapes requises sans référence restent bloquées par la readiness.

**Limites importantes :** il s'agit d'une observation ponctuelle, pas d'un bac à sable ni d'une garantie contre les courses TOCTOU. Les contrôles `lstat`, l'ouverture (avec `O_NOFOLLOW` quand disponible), les comparaisons de métadonnées et le nouvel examen des répertoires réduisent certains risques mais ne garantissent pas l'ouverture confinée atomique, notamment lors du remplacement concurrent de répertoires ou sur Windows. Un fichier peut changer après la vérification ou pendant une opération ultérieure ; le système de fichiers et la racine doivent être contrôlés par l'appelant. Les liens physiques et points de montage ne sont pas une preuve d'origine et ne sont pas détectés comme des liens symboliques. Une empreinte identique à celle du manifeste ne prouve ni fraîcheur chronologique, ni exécution pendant le run courant : des octets anciens identiques et un manifeste ancien cohérent passeront. Aucune signature, attestation, identité de source, qualité du contenu, validité native Power BI ou vérité du statut `passed` n'est vérifiée. Le choix de la racine, la provenance du manifeste, les permissions et la conservation des résultats relèvent de l'appelant.

La CLI produit seulement un résumé du retour booléen du guard, non une preuve de l'état final du projet ou d'une validation Desktop ; les étapes obligatoires `generation` et `static_validation` n'ont pas de références de promotion et restent bloquées. Voir le guide CLI pour son format, ses permissions et sa portée. Les véritables rapports de contrôle d'artefact, les adaptateurs QA/lineage, l'intégration dans les gates, les dérogations et les politiques de réparations restent à implémenter. L'état synthétique `overall_status` du QA existant ne doit pas être converti automatiquement en preuve de réussite : inspecter les étapes et erreurs réelles avant de produire un enregistrement.