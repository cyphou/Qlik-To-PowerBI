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