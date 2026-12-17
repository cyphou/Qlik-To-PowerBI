import csv
import json

import pytest

from qlik_export.qvd_extractor import (
    extract_qvd_sources,
    find_qvd_references,
    resolve_qvd_path,
)


def test_find_qvd_references_ignores_comments_and_string_literals():
    script = """
    // FROM [ignored.qvd] (qvd);
    LET x = 'FROM fake.qvd (qvd)';
    LOAD * FROM [lib://DataFiles/sales.qvd] (qvd);
    /* FROM hidden.qvd (qvd); */
    LOAD * FROM relative.qvd;
    """
    assert [(item.path, item.line) for item in find_qvd_references(script)] == [
        ("lib://DataFiles/sales.qvd", 4),
        ("relative.qvd", 6),
    ]


def test_dynamic_qvd_paths_are_not_resolved(tmp_path):
    source = tmp_path / "app.qvf"
    source.write_bytes(b"not parsed by this helper")
    resolved, status = resolve_qvd_path("lib://DataFiles/$(vFile).qvd", source)
    assert resolved is None
    assert status == "dynamic_reference"


def test_lib_path_requires_explicit_mapping_and_stays_inside_root(tmp_path):
    source = tmp_path / "app.qvf"
    source.write_bytes(b"fixture")
    library = tmp_path / "library"
    library.mkdir()
    qvd = library / "sales.qvd"
    qvd.write_bytes(b"fixture")
    resolved, status = resolve_qvd_path(
        "lib://DataFiles/sales.qvd", source,
        lib_mappings={"DataFiles": library},
    )
    assert resolved == qvd.resolve()
    assert status == "resolved"
    escaped, status = resolve_qvd_path(
        "lib://DataFiles/../outside.qvd", source,
        lib_mappings={"DataFiles": library},
    )
    assert escaped is None
    assert status == "not_found"


@pytest.fixture
def synthetic_qvd(tmp_path):
    pyqvd = pytest.importorskip("pyqvd")
    from pyqvd import DualIntegerValue

    path = tmp_path / "sales.qvd"
    table = pyqvd.QvdTable.from_dict({
        "columns": ["ID", "Period"],
        "data": [[1, DualIntegerValue(2024, "FY24")], [2, DualIntegerValue(2025, "FY25")]],
    })
    table.to_qvd(path)
    return path


def test_qvd_dual_values_fail_closed_by_default(synthetic_qvd, tmp_path):
    source = tmp_path / "app.qvf"
    source.write_bytes(b"fixture")
    output = tmp_path / "reject"
    manifest = extract_qvd_sources(
        f"LOAD * FROM [{synthetic_qvd}] (qvd);", source, output,
    )
    assert manifest["complete"] is False
    assert manifest["tables"][0]["status"] == "blocked_dual_values"
    assert manifest["tables"][0]["dual_cell_count"] == 2
    assert not list(output.glob("*.csv"))


@pytest.mark.parametrize(("policy", "expected"), [("text", "FY24"), ("number", "2024")])
def test_qvd_dual_policy_exports_explicit_representation(synthetic_qvd, tmp_path, policy, expected):
    source = tmp_path / "app.qvf"
    source.write_bytes(b"fixture")
    output = tmp_path / policy
    manifest = extract_qvd_sources(
        f"LOAD * FROM [{synthetic_qvd}] (qvd);", source, output, value_policy=policy,
    )
    assert manifest["complete"] is True
    table = manifest["tables"][0]
    assert table["status"] == "exported"
    assert table["rows"] == table["rows_written"] == 2
    with (output / table["output_file"]).open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["Period"] == expected
    saved = json.loads((output / "qvd_extraction_manifest.json").read_text(encoding="utf-8"))
    assert saved["script_transformations_applied"] is False


def test_qvd_relative_resolution_reports_ambiguity(tmp_path):
    source = tmp_path / "app.qvf"
    source.write_bytes(b"fixture")
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    (first / "sales.qvd").write_bytes(b"one")
    (second / "sales.qvd").write_bytes(b"two")
    resolved, status = resolve_qvd_path(
        "sales.qvd", source, qvd_dirs=[first, second],
    )
    assert resolved is None
    assert status == "ambiguous"