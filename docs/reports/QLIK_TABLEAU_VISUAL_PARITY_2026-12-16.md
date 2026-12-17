# Qlik and Tableau Visual Migration Parity

This is a scoped comparison of the visual extraction and rendering surfaces in
QlikToPowerBI and TableauToPowerBI. It is not a claim of full feature parity.
TableauToPowerBI is used as a read-only reference.

## Status

| Capability | TableauToPowerBI reference | QlikToPowerBI status |
|---|---|---|
| Source inventory | Extracts workbook, worksheet, dashboard, story and supporting objects | Extracts Qlik apps into 11 intermediate JSON artifacts; QVF, JSON and Qlik Engine paths are supported |
| Visual geometry | Dashboard zones preserve rectangles and layout relationships | Sheet cell positions are extracted when available; the reconstruction plan can specify explicit positions |
| Chart bindings | Worksheet marks, dimensions, measures and encodings are extracted | Dimensions and measures are extracted/adapted and serialized to PBIR roles; explicit plan bindings are available |
| Palette and typography | Worksheet/dashboard formatting extraction includes colors, fonts, alignment, borders, banding and formats | Explicit fixed Qlik visual colors are carried into PBIR and supplied palettes are registered as Power BI themes. Page/visual styling may also be plan-driven; conditional color expressions remain unconverted. App theme metadata was not exposed by the tested HCM Engine API |
| Background inheritance | Dashboard, zone and inherited backgrounds are distinguished | Page background/outspace and visual fills can be specified; nested extension background inheritance is not generally extractable |
| Filters and controls | Filter and action metadata is extracted from workbook objects | Native fields and filter panes can be reconstructed from explicit bindings; extension controls may only expose labels/properties |
| Navigation and actions | Dashboard actions, stories and device layouts are extracted | Visible navigation labels can be reconstructed as PBIR page navigators/actions; inaccessible extension definitions are not reproduced internally |
| Custom extensions | Coverage depends on source object and available metadata | Partial: HCM extension container internals were unavailable through the tested QVF/Engine APIs; visible behavior was reconstructed from labels and screenshots. Unbound cards become explicitly labelled placeholders |
| AI assistance | Not used as a parity assumption | No generic AI plan generator is implemented. AI was not needed for the HCM plan because field and measure mappings were verified explicitly |
| Quality review | Source-specific validation and visual review | `--preceptor` runs static checks and accepts screenshots; screenshot byte similarity is not pixel-level equivalence, so visual equivalence remains unverified |

## HCM Runtime Evidence

The seven-page HCM report uses a separate JSON plan; the reusable engine contains
no HCM-specific field or measure rules. The plan applies the measured Qlik palette,
Source Sans Pro, page backgrounds, filter styling and per-KPI fills. It is stored
at [examples/qlik/hcm_reconstruction_plan.json](../../examples/qlik/hcm_reconstruction_plan.json)
and executed by [scripts/reconstruct_qlik_report.py](../../scripts/reconstruct_qlik_report.py).

The original `PBIP_generic_05` Desktop build refreshed successfully. The tested aggregate measures
and Operations filter context matched the corresponding Qlik Engine results.
Seven source and seven Power BI screenshots, runtime evidence, the desktop
comparison, and the preceptor result are in the generated `PBIP_generic_05`
artifact directory. The preceptor reports five static dimensions at 5/5 and
escalates with a warning because visual equivalence is unassessed. Do not treat
the reconstructed HCM extension visuals as exact reproductions of their source
definitions.

A separate local Cowork demonstration package contains the source QVF, its
11 extracted JSON files, the automatic baseline, the reconstructed PBIP, and
the HCM plan and screenshots. The PBIP copy uses absolute local CSV paths; its
full refresh was not independently confirmed after relocation. The package
contains potentially sensitive HR data and must not be shared without the
appropriate authorization. It is not part of this repository.

## Next Parity Work

- Add Qlik-native extraction for extension layout/style metadata where the Qlik
  APIs expose it; preserve unknown and inherited style as unknown rather than
  guessing.
- Add a generic plan-generation interface only for genuinely ambiguous mappings;
  require schema-grounded proposals and explicit review before generation.
- Add pixel-aware visual comparison and responsive-layout checks before assigning
  a visual-equivalence score.
- Track generic self-healing as a separate capability; it is not part of this
  reconstruction engine today.