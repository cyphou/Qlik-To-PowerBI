# Qlik to Power BI Migration

![Qlik Sense](https://img.shields.io/badge/Qlik_Sense-009848?style=for-the-badge&logo=qlik&logoColor=white)
![Arrow](https://img.shields.io/badge/%E2%86%92-grey?style=for-the-badge)
![Power BI](https://img.shields.io/badge/Power_BI-F2C811?style=for-the-badge&logo=powerbi&logoColor=black)

![Python](https://img.shields.io/badge/python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![Version](https://img.shields.io/badge/version-12.0.0-blue?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-yellow?style=flat-square)

Migrate Qlik Sense applications to Power BI `.pbip` projects with one command, while keeping the output structured, validated, and easy to inspect.

## Migration Flow

```mermaid
flowchart LR
  A[Qlik App\n.qvf / .json / .qvw] --> B[Extraction\nIntermediate JSON]
  B --> C[Conversion + Generation\nDAX + Power Query M + PBIP]
  C --> D[Static checks + optional repair]
  D --> E[PBIP + comparison + lineage]
  E -.-> F[Separate Desktop and data validation]
```

## Architecture

```mermaid
flowchart TB
  subgraph Qlik
    A[Qlik App\n.qvf / .json / .qvw]
    B[Extraction Layer\nqlik_export/]
  end

  subgraph PowerBI
    C[Conversion Layer\nDAX + M + TMDL]
    D[Static Validation\nPreflight + optional QA]
    E[Generated Project\n.pbip + Report + SemanticModel]
  end

  subgraph Review
    F[Comparison Report]
    G[Data Prep Lineage]
    H[End-to-End Lineage]
  end

  A --> B --> C --> E --> D
  B --> F
  E --> F
  B --> G
  E --> G
  E --> H
```

## At A Glance

- 🧭 Input: `.qvf`, `.json`, or `.qvw` with converted siblings
- 🧱 Output: Power BI `.pbip` projects with Semantic Model and Report folders
- 🔁 Workflow: extraction → conversion → generation → static validation and review
- 🧪 Quality gates: schema validation, DAX checks, M checks, relationship checks, and post-generation validation
- 📚 Parity-friendly docs: clear CLI entry points, report artifacts, and lineage sections

## Who It's For

- 🧪 Migration engineers who need reproducible conversion and validation runs
- 📊 BI developers who want the generated project to stay readable in Power BI Desktop
- 🧭 Reviewers who need comparison, lineage, and openability evidence in one place
- ⚙️ Automation users who want a CLI-first workflow for batch runs and CI

## Input / Output

| Stage | What It Means | Artifact |
|---|---|---|
| Input | Qlik source app or export | `.qvf`, `.json`, `.qvw` |
| Extraction | Parse Qlik objects and script | `qlik_export/` JSON files |
| Conversion | Build model and report layers | DAX, Power Query M, TMDL |
| Validation | Check structure and openability | QA and Desktop gate results |
| Output | Power BI project package | `.pbip`, `.SemanticModel`, `.Report` |
| Review | Inspect what changed and why | Comparison and lineage HTML reports |

## Why This Project

This repository supports repeatable Qlik-to-Power-BI migration work with explicit validation and review steps.

- ✨ Clear first-run path for new users
- 🛠️ Direct CLI usage for automation and batch migration
- 📈 Report artifacts that make migration quality visible
- 🧩 Lineage, comparison, and validation outputs that support review workflows

## Installation

Create a virtual environment and install the development dependencies:

```bash
python -m venv venv
venv\Scripts\activate
pip install -e ".[dev]"
```

## Quick Start

### 1. Migrate one app

```bash
python migrate.py app.qvf
```

### 2. Migrate a folder

```bash
python migrate.py ./exports
```

### 3. Send output somewhere else

```bash
python migrate.py app.qvf --out ./output
```

The default flow includes static validation and an openability guard; its repair
fallback can alter model semantics. Opening the generated project in Power BI
Desktop and validating its data are separate steps.

## Determinism And Validation

The core pipeline uses rule-based extraction, conversion and repair. This does
not guarantee byte-identical output, complete conversion or equivalent results:
generated identifiers and timestamps can vary, and unsupported expressions may
require review. LLM refinement is optional and is not part of the default flow.

Static checks do **not** prove Desktop opens the project, refresh succeeds, or
the migrated results match Qlik. Inspect repair actions and independently test
the model, data and visuals before relying on a migration. See the
[Deterministic Migration Guide](docs/guides/DETERMINISTIC_MIGRATION.md).

### QVD Source Extraction

The optional PyQvd reader can export literal QVD sources referenced by a QVF
load script. Install it with `python -m pip install -e ".[qvd]"`, then run
`python -m qlik_export.qvd_extractor --qvf app.qvf --qvd-dir ./data --output-dir ./qvd-export`.
Map each `lib://` connection explicitly with `--lib-map CONNECTION=LOCAL_DIRECTORY`.
The extractor exports QVD contents only; it does not execute Qlik filters,
joins, aliases or transformations. Dual values are rejected by default unless
`--value-policy text` or `--value-policy number` is chosen. See
[QVD examples and extraction notes](examples/qvd/README.md).

### Qlik Engine CSV Exports

For a single QVF loaded in the local Qlik Sense Desktop Engine, export its
current reload state and connect the generated PBIP to CSV in one migration:

```bash
pip install -e ".[qlik-engine]"
python migrate.py app.qvf --qlik-engine-csv --no-ensure-open
```

For apps without usable LOAD-order metadata, analyze field domains first:

```bash
python migrate.py app.qvf --output-dir ./order-analysis --qlik-analyze-field-order --qlik-pair-evidence
```

This analysis does not generate a PBIP. It records the QVF SHA-256, reload
state, and candidate orders without row values. Pair evidence requires no
active default-state selections; checking before and after cannot detect a
selection changed and restored during analysis. A unique sampled candidate is
not proof of the complete row order: independently compare source values and
associations. Analysis and CSV export can also be combined, with explicit
`--qlik-engine-csv --qlik-allow-unverified-field-order`; use a new output
directory. The report remains unverified even after that opt-in.

CSV cannot preserve both parts of Qlik dual values: the default policy rejects
them; `--qlik-dual-policy text` or `number` explicitly selects one part.
`--qlik-recover-long-text` attempts recovery only for unique prefixes, and
unresolved truncation blocks wiring. Text exceeding 32,766 UTF-16 code units
also blocks wiring because Power BI can truncate it; `--qlik-allow-oversized-text`
is an explicit acceptance of potential data loss, not a lossless conversion.
Failed runs can leave sensitive, partial CSV exports in the output directory;
protect and review them. Hashes and CSV headers are checked before wiring.

The Engine app title and reload time must match the extracted QVF. The LOAD
script supplies a **candidate**, not independently verified, row-value column
order; compare values with Qlik before using the data. Missing Engine-internal
keys are blank-filled, so relationships can be incomplete. An independently
verified mapping can be supplied with `--qlik-column-alias TABLE.TARGET=SOURCE`.
The JSON migration report and HTML dashboard identify each CSV table, row count,
unverified order, blank-filled columns and supplied aliases. They do not prove
Power BI refresh or value equivalence. The export directory must not already
exist. This option is available for single-QVF PBIP migrations only.
Relationship cardinalities use Qlik key statistics and the exported CSV values,
including case-insensitive collisions. The report records the selected
cardinalities and flags collisions; many-to-many filters and Qlik's
case-sensitive identifiers still require independent equivalence checks.
When direct Engine CSV sources replace missing datasource metadata, source
associations are recorded but are not automatically turned into relationships.
Model relationships and cross-table filtering must be independently validated.

`GetTablesAndKeys` field order can differ from `GetTableData` row-value order.
For every nonempty multicolumn table, provide an independently verified row-value
order as a JSON object mapping table names to lists of present field names:

```json
{"ItemClass": ["Item Class Desc", "Item Class"]}
```

```bash
pip install -e ".[qlik-engine]"
python -m qlik_export.qvf_engine_export app.qvf --output-dir ./engine-data --column-order-json ./verified-orders.json
```

The exporter checks field coverage, not whether the supplied order is correct.
It marks multicolumn table order as unverified, so the wiring script refuses it
unless the order is independently checked and `--allow-unverified-field-order`
is explicitly supplied. Row-count equality does not verify column alignment.
Earlier exports without field-order metadata may contain swapped values; re-export
and compare against Qlik before wiring them to Power BI. Internal Qlik keys not
returned by the Engine remain unavailable and must not be assumed to be restored.

With `--qlik-engine-csv`, literal `FieldValue('field', n)` references are
captured from the loaded app when available. Text-only values may be substituted
in DAX using that snapshot; dual numeric values and unavailable fields are not
substituted. The snapshot does not update with later Qlik reloads and does not
prove refresh equivalence. The standalone exporter also supports
`--field-value-order maptype` for diagnostics.

## Core Capabilities

- 🧠 Qlik expressions to DAX conversion
- 🔄 Qlik load script to Power Query M conversion
- 🧱 TMDL semantic model generation
- 🖼️ Visual mapping to PBIR report layout
- 🛡️ Validation, QA, and deployment workflows
- 📉 Comparison and lineage reports for review and cutover

## Output

A successful run generates a Power BI project:

```text
artifacts/powerbi_projects/<AppName>/
  <AppName>.pbip
  <AppName>.SemanticModel/
  <AppName>.Report/
```

Open the `.pbip` directly in Power BI Desktop (Developer Mode).

## Reports And Lineage

- 📊 `comparison_report.html` — comparison and static source table coverage
- 🧬 `powerbi_lineage.html` / `.json` — static Power BI internal lineage
- 🧪 Data preparation lineage — script or M steps found by static analysis
- 🧰 The optional Desktop runtime probe is separate from the static preflight

## Documentation

Start with the documentation hub:

- [docs/README.md](docs/README.md)

Most used guides:

- [Quick Start](docs/guides/QUICK_START.md)
- [CLI Reference](docs/guides/CLI_REFERENCE.md)
- [Migration Guide](docs/guides/MIGRATION_GUIDE.md)
- [Deployment Guide](docs/guides/DEPLOYMENT_GUIDE.md)
- [FAQ](docs/FAQ.md)

Useful lineage and validation references:

- [Data Preparation Lineage](docs/DATA_PREP_LINEAGE.md)
- [Data Prep Lineage Guide](docs/DATA_PREP_LINEAGE_GUIDE.md)
- [Deterministic Migration Guide](docs/guides/DETERMINISTIC_MIGRATION.md)
- [Tableau parity roadmap](docs/reports/TABLEAU_PARITY_SYNC_ROADMAP_2026-06-24.md)

## Testing

The repository includes more than 2,000 automated tests covering extraction,
conversion, generation, validation, and Power BI Desktop openability.

```bash
# Run tests
python -m pytest tests/ -q

# Focused CLI tests
python -m pytest tests/test_new_cli_flags.py tests/test_simple_mode.py -q
```

## Project Shape

- `migrate.py` — main migration CLI
- `qlik_export/` — extraction and conversion layer
- `powerbi_import/` — Power BI generation and validation layer
- `artifacts/` — generated projects, reports, and run outputs
- `docs/` — guides, parity notes, and roadmap material

## License

MIT
