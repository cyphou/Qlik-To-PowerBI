# QVD examples

No QVD files are bundled in this repository. For public reader fixtures, see
the [PyQvd test data directory](https://github.com/MuellerConstantin/PyQvd/tree/main/tests/data):

- `small.qvd`: 1,000 rows and 6 fields
- `medium.qvd`: 20,000 rows and 6 fields
- `large.qvd`: 200,000 rows and 6 fields
- `damaged.qvd`: malformed-file error case

The upstream reader is [PyQvd](https://github.com/MuellerConstantin/PyQvd),
version 2.4.0, distributed under the MIT license. The QVD fixtures remain at
their source; this project does not redistribute them. For a minimal local
test, `tests/test_qvd_extractor.py` creates a synthetic QVD at runtime with
PyQvd, including dual values.

## Extraction

Install the optional reader:

```powershell
python -m pip install -e ".[qvd]"
```

Resolve a Qlik library connection explicitly and extract the referenced QVDs:

```powershell
python -m qlik_export.qvd_extractor `
  --qvf "C:\Qlik\Apps\Sales.qvf" `
  --lib-map "DataFiles=C:\Qlik\DataFiles" `
  --output-dir "C:\Qlik\Exports\Sales-qvd" `
  --value-policy reject
```

Repeat `--lib-map` for each `lib://` connection, or provide `--qvd-dir` for
relative local references. The destination must be new. Variable-expanded
paths are reported as unresolved; connection aliases are never guessed.

The extractor exports the QVD contents as stored. It does not execute the
QVF load script, so the resulting CSVs do not include script filters, joins,
renames, preceding loads or other transformations. Dual values carry numeric
and display representations; the default `reject` policy blocks a potentially
lossy CSV export until the user chooses `text` or `number` explicitly. The
manifest records unresolved references, row/field counts, hashes, and the
selected representation policy without including cell values.

## Qlik Sense Desktop lineage demo

The reproducible demo creates two synthetic source QVDs, creates a new Qlik
Sense Desktop app, reloads its script, stores one transformed QVD, extracts the
source QVDs to CSV, and writes script-lineage HTML and JSON. It never uses the
HCM sample data. Qlik Sense Desktop must be running with its local Engine on
port 4848; the app title must be unused and the output folder must not exist.

Install both optional dependencies:

```powershell
python -m pip install -e ".[qvd,qlik-engine]"
```

Run the demo:

```powershell
python examples/qvd/build_desktop_lineage_demo.py `
  --output-dir "C:\PBI_QLIK_2026\QVD_Lineage_Demo" `
  --app-name "QVD Lineage Demo"
```

The generated QVF is saved in the current user's Qlik Sense `Apps` folder.
The supplied output directory contains the synthetic QVDs, Qlik load script,
raw source-QVD CSV exports, one `.pq` Power Query file per CSV, manifests,
lineage HTML/JSON, and a PBIP project. The PBIP uses the extracted CSVs through
those Power Query definitions, includes the `ProductID` many-to-one relation,
one `Total Units` measure, and a `Units by Category` chart. Static PBIP
validation runs at generation time. The generated M reads CSV snapshots, not
QVD binaries directly, and the CSV exports reflect raw QVD contents rather than
the Qlik load-script transformations. The lineage graph includes QVD `FROM`
sources, a `RESIDENT` transform and the resulting `STORE` edge.