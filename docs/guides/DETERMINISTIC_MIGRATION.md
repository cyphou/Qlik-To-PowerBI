# Deterministic Migration Guide

## Purpose

This toolkit converts Qlik Sense applications and exports into Power BI project
artifacts. Extraction writes intermediate JSON; conversion and generation use
those objects to create Power Query M, DAX, a TMDL semantic model, and a PBIR
report. The primary output is a `.pbip` project that can be reviewed and opened
in Power BI Desktop.

The default core pipeline is rule-based. Given the same recognized input and
configuration, its rules are intended to make consistent conversion decisions.
That is not a guarantee of byte-identical artifacts: for example, generated
identifiers and report timestamps can change. Environment, source content,
configuration, software version, and enabled options also affect a run.
Optional `--llm-refine` is separate from the default rule-based path.

## Workflow

1. **Extract** Qlik objects, script, metadata, and associations into intermediate JSON.
2. **Convert and generate** model tables, relationships, M queries, DAX and report visuals.
3. **Check and repair** using the enabled static validators and healing options.
4. **Review** the generated project, comparison, lineage and repair evidence.
5. **Validate independently** in Desktop and against representative Qlik results.

```bash
python migrate.py app.qvf --output-dir ./output --compare --autoheal --self-heal-v3
```

The default openability guard includes static preflight and may invoke healing
and a safety fallback. `--autoheal` explicitly runs the closed-loop healer;
`--self-heal-v3` enables additional model repairs. These are not the same
mechanism, and an enabled option does not imply that a repair occurred. Use a
separate output directory for each application if preserving its comparison
report: `comparison_report.html` is written in the output directory.

## What The Results Mean

| Check or artifact | Evidence provided | Not established |
| --- | --- | --- |
| Static preflight and post-check | Checks performed on generated files | Complete DAX/M correctness or Desktop loading |
| `--final-project-check` | Optional bounded static check of the final project | Desktop open, refresh, execution, or parity |
| Comparison report | Recorded visual identities and declared source-column coverage | Visual equivalence, populated data, or matching values |
| `powerbi_lineage.json` / `.html` | Static dependencies found in generated Power BI artifacts | Runtime execution, refresh, or complete provenance |
| Desktop runtime probe | Attempts to open the PBIP and inspect live model metadata | Successful refresh or Qlik-to-Power BI value parity |
| Evidence manifest | Optional recorded statuses and artifact references | Authenticity, source identity, or proof that a declared status is true |

`not_run` is not a pass. A reported fidelity score is a conversion report
classification, not proof of business or visual equivalence. Successful static
checks do not guarantee that data sources, credentials, refresh, relationships,
filters, calculations, and visuals behave correctly in the target environment.

## Repair And Review

Review the migration log and repair reports, including the guard's fallback
actions. The guard can replace an invalid measure with `BLANK()` or an invalid
partition with an empty table to improve static openability. Those replacements
can lose business logic or data; do not treat them as equivalent conversions.
Keep the original source and a backup, inspect the changes, and decide whether
the result is suitable for the intended use.

Validate representative measures and totals at detail and aggregate levels,
filters and date boundaries, relationships and security, refresh and credentials,
and the rendered pages against the source application. Unknown expressions,
dynamic Qlik behavior and source-specific semantics require human review.

## Further Reading

- [CLI Reference](CLI_REFERENCE.md)
- [Final Project Check](../FINAL_PROJECT_CHECK.md)
- [Repair Audit](../REPAIR_AUDIT.md)
- [Evidence and Readiness](../EVIDENCE_READINESS.md)
- [Data Preparation Lineage](../DATA_PREP_LINEAGE.md)