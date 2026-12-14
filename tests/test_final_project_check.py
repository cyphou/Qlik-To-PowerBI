"""Isolated tests: all generated projects live in temporary directories."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from powerbi_import.final_project_check import Limits, check_final_project
from powerbi_import.openability import CheckResult, OpenabilityReport


def _write(root, name, contents):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    return path


def _json(root, name, value):
    return _write(root, name, json.dumps(value))


def _project(root):
    _json(root, "App.pbip", {"artifacts": [{"report": {"path": "App.Report"}}]})
    _json(root, "App.Report/.platform", {})
    _json(root, "App.Report/definition.pbir", {
        "datasetReference": {"byPath": {"path": "../App.SemanticModel"}}})
    _json(root, "App.Report/definition/version.json", {})
    _json(root, "App.Report/definition/report.json", {})
    _json(root, "App.Report/definition/pages/pages.json", {
        "pageOrder": ["Page1"], "activePageName": "Page1"})
    _json(root, "App.Report/definition/pages/Page1/page.json", {})
    _json(root, "App.Report/definition/pages/Page1/visuals/v/visual.json", {"$schema": "example"})
    _json(root, "App.SemanticModel/.platform", {})
    _json(root, "App.SemanticModel/definition.pbism", {})
    _write(root, "App.SemanticModel/definition/database.tmdl", "database\n")
    _write(root, "App.SemanticModel/definition/model.tmdl", "model Model\n\tref table Sales\n")
    _write(root, "App.SemanticModel/definition/tables/Sales.tmdl", "table Sales\n\tcolumn Amount\n")
    return root


def _snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


class FinalProjectCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fpc_")
        self.addCleanup(self.tmp.cleanup)
        self.root = _project(Path(self.tmp.name) / "project")

    def test_synthetic_project_and_no_mutation(self):
        before = _snapshot(self.root)
        result = check_final_project(self.root)
        self.assertEqual(result.status, "passed", result.to_dict())
        self.assertEqual(result.openability_preflight.status, "passed")
        self.assertEqual(result.stability.status, "passed")
        for field in ("desktop_open", "refresh", "semantic_execution", "value_parity",
                      "visual_parity", "deployment"):
            self.assertEqual(getattr(result, field).status, "not_run")
        self.assertEqual(before, _snapshot(self.root))

    def test_real_generator_in_temporary_directory(self):
        from powerbi_import.pbip_generator import PowerBIProjectGenerator

        output = Path(self.tmp.name) / "generated"
        objects = {"datasources": [{"name": "Sales", "tables": [{
            "name": "Orders", "columns": [{"name": "Amount", "dataType": "double"}]
        }]}], "worksheets": [], "dashboards": []}
        generated = Path(PowerBIProjectGenerator(str(output)).generate_project("Synthetic", objects))
        before = _snapshot(generated)
        result = check_final_project(generated)
        self.assertEqual(result.status, "passed", result.to_dict())
        self.assertEqual(before, _snapshot(generated))

    def test_missing_essential_and_no_table(self):
        (self.root / "App.Report/definition/report.json").unlink()
        result = check_final_project(self.root)
        self.assertEqual((result.status, result.structure.reason), ("failed", "essential_file_missing"))
        self.assertEqual(result.openability_preflight.status, "not_run")
        _json(self.root, "App.Report/definition/report.json", {})
        (self.root / "App.SemanticModel/definition/tables/Sales.tmdl").unlink()
        self.assertEqual(check_final_project(self.root).structure.reason, "table_missing")

    def test_bad_json_every_extension_and_secret_redaction(self):
        for name in ("App.pbip", "App.Report/definition.pbir", "App.SemanticModel/definition.pbism",
                     "App.Report/.platform", "App.Report/definition/pages/Page1/page.json"):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()
                path.write_bytes(b'{"secret-password": NaN}')
                result = check_final_project(self.root)
                self.assertEqual(result.json_integrity.status, "failed")
                self.assertNotIn("secret-password", repr(result.to_dict()))
                path.write_bytes(original)

    def test_duplicate_keys_invalid_utf8_and_empty_tmdl(self):
        path = self.root / "App.Report/definition/report.json"
        for data in (b'{"a":1,"a":2}', b'\xff'):
            path.write_bytes(data)
            self.assertEqual(check_final_project(self.root).json_integrity.reason, "invalid_json_or_text")
        path.write_text("{}", encoding="utf-8")
        (self.root / "App.SemanticModel/definition/model.tmdl").write_text(" \n", encoding="utf-8")
        self.assertEqual(check_final_project(self.root).json_integrity.reason, "empty_tmdl")

    def test_broken_descriptor_and_missing_page(self):
        _json(self.root, "App.Report/definition.pbir", {"datasetReference": {"byPath": {"path": "../../secret"}}})
        self.assertEqual(check_final_project(self.root).json_integrity.reason, "unsupported_or_broken_references")
        _json(self.root, "App.Report/definition.pbir", {"datasetReference": {"byPath": {"path": "../App.SemanticModel"}}})
        (self.root / "App.Report/definition/pages/Page1/page.json").unlink()
        self.assertEqual(check_final_project(self.root).json_integrity.reason, "unsupported_or_broken_references")

    def test_missing_visual_and_non_object_descriptor(self):
        visual = self.root / "App.Report/definition/pages/Page1/visuals/v/visual.json"
        visual.unlink()
        self.assertEqual(check_final_project(self.root).json_integrity.reason, "unsupported_or_broken_references")
        _json(self.root, "App.Report/definition/pages/Page1/visuals/v/visual.json", {})
        _json(self.root, "App.SemanticModel/definition.pbism", None)
        self.assertEqual(check_final_project(self.root).json_integrity.reason, "unsupported_or_broken_references")

    def test_ambiguous_project_and_hidden_tmdl(self):
        _json(self.root, "Other.pbip", {})
        self.assertEqual(check_final_project(self.root).structure.reason, "expected_one_pbip")
        (self.root / "Other.pbip").unlink()
        _write(self.root, ".hidden/secret.tmdl", "table Secret")
        self.assertEqual(check_final_project(self.root).structure.reason, "openability_coverage_missing")

    def test_limits_and_invalid_inputs(self):
        cases = [(Limits(max_entries=2), "entry_limit"),
                 (Limits(max_depth=1), "depth_limit"),
                 (Limits(max_file_bytes=1), "file_size_limit"),
                 (Limits(max_total_bytes=1), "total_size_limit"),
                 (Limits(max_entries=True), "invalid_limits"),
                 (Limits(max_file_bytes=9 * 1024 * 1024), "invalid_limits")]
        for limits, reason in cases:
            with self.subTest(reason=reason):
                result = check_final_project(self.root, limits=limits)
                self.assertNotEqual(result.status, "passed")
                self.assertEqual(result.structure.reason, reason)
        self.assertEqual(check_final_project("relative").structure.reason, "invalid_root")
        self.assertNotEqual(check_final_project(self.root / "missing").status, "passed")

    def test_openability_failed_missing_empty_issue_and_exception(self):
        bad = OpenabilityReport(str(self.root), [CheckResult("structure", True, "error")])
        with patch("powerbi_import.final_project_check._run_preflight", return_value=bad):
            result = check_final_project(self.root)
            self.assertEqual((result.status, result.openability_preflight.reason),
                             ("error", "openability_coverage_missing"))
        from powerbi_import.openability import check_openability
        bad = check_openability(str(self.root))
        next(c for c in bad.checks if c.name == "dax").ok = False
        with patch("powerbi_import.final_project_check._run_preflight", return_value=bad):
            self.assertEqual(check_final_project(self.root).openability_preflight.status, "failed")
        with patch("powerbi_import.final_project_check._run_preflight", side_effect=RuntimeError("SECRET")):
            result = check_final_project(self.root)
            self.assertEqual(result.openability_preflight.status, "error")
            self.assertNotIn("SECRET", repr(result.to_dict()))

    def test_real_unavailable_validator_and_invalid_dax(self):
        from powerbi_import import openability
        with patch.object(openability, "validate_dax_expression", openability._unavailable_validator("DAX", ImportError())):
            result = check_final_project(self.root)
            self.assertEqual((result.openability_preflight.status, result.openability_preflight.reason),
                             ("error", "validator_unavailable"))
        _write(self.root, "App.SemanticModel/definition/tables/Sales.tmdl",
               "table Sales\n\tmeasure Bad = SUM(\n")
        self.assertEqual(check_final_project(self.root).openability_preflight.status, "failed")

    def test_m_and_dax_validator_execution_exceptions(self):
        from powerbi_import import openability
        _write(self.root, "App.SemanticModel/definition/tables/Sales.tmdl",
               "table Sales\n\tmeasure Total = SUM('Sales'[Amount])\n"
               "\tpartition Sales = m\n\t\tsource =\n\t\t\t\tlet Source = 1 in Source\n")
        def broken(_expression):
            raise RuntimeError("SECRET")

        for name in ("validate_m_query", "validate_dax_expression"):
            with self.subTest(validator=name):
                with patch.object(openability, name, broken):
                    result = check_final_project(self.root)
                    self.assertEqual((result.openability_preflight.status, result.openability_preflight.reason),
                                     ("error", "validator_unavailable"), result.to_dict())
                    self.assertNotIn("SECRET", repr(result.to_dict()))

    def test_suppressed_read_error_and_missing_tmdl_discovery_fail_closed(self):
        from powerbi_import import openability
        original_read = openability._read
        with patch.object(openability, "_read", side_effect=OSError("SECRET")):
            result = check_final_project(self.root)
            self.assertEqual((result.status, result.openability_preflight.reason),
                             ("error", "openability_coverage_missing"))
            self.assertNotIn("SECRET", repr(result.to_dict()))
        self.assertIs(openability._read, original_read)
        with patch.object(openability, "_tmdl_files", return_value=[]):
            result = check_final_project(self.root)
            self.assertEqual(result.openability_preflight.reason, "openability_coverage_missing")

    def test_warning_is_advisory_and_diagnostics_are_redacted(self):
        _json(self.root, "App.Report/definition/pages/Page1/visuals/v/visual.json", {"secret": "SENSITIVE"})
        result = check_final_project(self.root)
        self.assertEqual(result.status, "passed", result.to_dict())
        self.assertEqual(result.warning_count, 1)
        self.assertNotIn("SENSITIVE", repr(result.to_dict()))

    def test_change_during_preflight_is_error(self):
        from powerbi_import.final_project_check import _run_preflight

        def mutate(path, files):
            result = _run_preflight(path, files)
            _json(self.root, "changed.json", {})
            return result

        with patch("powerbi_import.final_project_check._run_preflight", side_effect=mutate):
            result = check_final_project(self.root)
        self.assertEqual((result.status, result.stability.reason), ("error", "project_changed"))

    def test_read_error_and_link_refusal(self):
        with patch("powerbi_import.final_project_check._read_file", side_effect=PermissionError("SECRET")):
            result = check_final_project(self.root)
            self.assertEqual(result.status, "error")
            self.assertNotIn("SECRET", repr(result.to_dict()))
        link = self.root / "outside"
        try:
            link.symlink_to(Path(self.tmp.name), target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation unavailable")
        self.assertEqual(check_final_project(self.root).structure.reason, "link_refused")
        self.assertEqual(check_final_project(link / "project").structure.reason, "link_refused")

    @unittest.skipUnless(os.name == "nt", "Windows junction test")
    def test_windows_junction_refused(self):
        target = Path(self.tmp.name) / "outside"
        target.mkdir()
        link = self.root / "junction"
        completed = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                   capture_output=True, check=False)
        if completed.returncode:
            self.skipTest("junction creation unavailable")
        self.assertEqual(check_final_project(self.root).structure.reason, "link_refused")
        link.rmdir()


if __name__ == "__main__":
    unittest.main()