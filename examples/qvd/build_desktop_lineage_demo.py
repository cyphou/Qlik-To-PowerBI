"""Build a synthetic QVD + Qlik Desktop app and export source lineage artifacts."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from pyqvd import QvdTable

from powerbi_import.script_lineage import parse_script_lineage
from powerbi_import.script_lineage_report import generate_script_lineage_report
from qlik_export.extraction_orchestrator import ExtractionOrchestrator
from qlik_export.qvd_extractor import extract_qvd_sources
from qlik_export.qvf_engine_export import QlikEngineClient


def _build_source_qvds(qvd_dir: Path) -> None:
    products = QvdTable.from_dict({
        "columns": ["ProductID", "ProductName", "Category"],
        "data": [
            [101, "Desk Lamp", "Lighting"],
            [102, "Office Chair", "Furniture"],
            [103, "Notebook", "Stationery"],
            [104, "Floor Lamp", "Lighting"],
        ],
    })
    sales = QvdTable.from_dict({
        "columns": ["SaleID", "ProductID", "CustomerID", "SalesDateText", "Units", "UnitPrice"],
        "data": [
            [5001, 101, "C-01", "2026-01-03", 2, 39.50],
            [5002, 102, "C-02", "2026-01-04", 1, 129.00],
            [5003, 103, "C-01", "2026-01-09", 5, 4.25],
            [5004, 104, "C-03", "2026-02-02", 1, 89.00],
            [5005, 101, "C-02", "2026-02-06", 3, 39.50],
            [5006, 102, "C-03", "2026-02-12", 2, 129.00],
        ],
    })
    products.to_qvd(qvd_dir / "Products.qvd")
    sales.to_qvd(qvd_dir / "Sales.qvd")


def _load_script(connection_name: str) -> str:
    base = f"lib://{connection_name}"
    return f"""SET DateFormat='YYYY-MM-DD';

Products:
LOAD ProductID, ProductName, Category
FROM [{base}/Products.qvd] (qvd);

Sales_Raw:
LOAD SaleID, ProductID, CustomerID, SalesDateText, Units, UnitPrice
FROM [{base}/Sales.qvd] (qvd);

Sales:
LOAD SaleID,
     ProductID,
     CustomerID,
     Date(Date#(SalesDateText, 'YYYY-MM-DD'), 'YYYY-MM-DD') AS SaleDate,
     Units,
     UnitPrice,
     Units * UnitPrice AS Revenue
RESIDENT Sales_Raw;

DROP TABLE Sales_Raw;

STORE Sales INTO [{base}/Sales_Enriched.qvd] (qvd);
"""


def _app_by_title(client: QlikEngineClient, app_name: str) -> dict[str, Any] | None:
    listing = client.request(-1, "GetDocList").get("qDocList", [])
    matches = [item for item in listing if item.get("qTitle") == app_name]
    if len(matches) > 1:
        raise RuntimeError(f"Multiple Qlik apps have title {app_name!r}; refusing to choose")
    return matches[0] if matches else None


def _ensure_folder_connection(
    client: QlikEngineClient, doc_handle: int, name: str, folder: Path,
) -> None:
    connections = client.request(doc_handle, "GetConnections").get("qConnections", [])
    existing = [connection for connection in connections if connection.get("qName") == name]
    if existing:
        if len(existing) != 1 or Path(existing[0].get("qConnectionString", "")).resolve() != folder.resolve():
            raise RuntimeError(f"Qlik connection {name!r} already exists with a different target")
        return

    client.request(doc_handle, "CreateConnection", {
        "qConnection": {
            "qId": "",
            "qName": name,
            "qType": "folder",
            "qConnectionString": str(folder.resolve()),
            "qUserName": "",
            "qPassword": "",
            "qModifiedDate": "",
            "qMeta": {"qName": name},
            "qLogOn": 0,
        },
    })


def build_demo(
    output_dir: Path,
    *,
    app_name: str,
    engine_url: str = "ws://localhost:4848/app/",
    origin: str = "http://localhost:4848",
    chunk_size: int = 1000,
) -> dict[str, Any]:
    output_dir = output_dir.resolve()
    if output_dir.exists():
        raise FileExistsError(f"Output directory already exists: {output_dir}")

    output_dir.mkdir(parents=True)
    qvd_dir = output_dir / "qvds"
    qvd_dir.mkdir()
    _build_source_qvds(qvd_dir)

    connection_name = re.sub(r"[^A-Za-z0-9_]", "_", app_name)
    script = _load_script(connection_name)
    script_path = output_dir / "QVD_Lineage_Demo.qvs"
    script_path.write_text(script, encoding="utf-8")

    with QlikEngineClient(engine_url, origin, timeout=60) as client:
        if _app_by_title(client, app_name):
            raise FileExistsError(f"A Qlik app named {app_name!r} already exists")
        client.request(-1, "CreateApp", {"qAppName": app_name})
        app_info = _app_by_title(client, app_name)
        if not app_info or not app_info.get("qDocId"):
            raise RuntimeError("Qlik Engine created no app with the requested title")
        app_path = str(app_info["qDocId"])
        doc_handle = client.open_doc(app_path)
        _ensure_folder_connection(client, doc_handle, connection_name, qvd_dir)
        client.request(doc_handle, "SetScript", {"qScript": script})
        reload_result = client.request(doc_handle, "DoReload", {
            "qMode": 0,
            "qPartial": False,
            "qDebug": False,
        })
        if reload_result.get("qSuccess") is False:
            raise RuntimeError("Qlik Engine reported an unsuccessful app reload")
        client.request(doc_handle, "DoSave")
        layout = client.request(doc_handle, "GetAppLayout").get("qLayout", {})
        tables = client.get_tables(doc_handle)
        source_associations = client.get_associations(doc_handle)
        table_counts = {
            table.get("qName", "Unknown"): int(table.get("qNoOfRows", 0) or 0)
            for table in tables
        }
        if table_counts.get("Products") != 4 or table_counts.get("Sales") != 6:
            raise RuntimeError(f"Unexpected demo table counts from Qlik Engine: {table_counts}")
        app_title = layout.get("qTitle", app_name)

    intermediate_dir = output_dir / "intermediate"
    intermediate_dir.mkdir()
    orchestrator = ExtractionOrchestrator(output_dir=str(intermediate_dir))
    extracted = orchestrator.extract(app_path, resolve_binary=False)
    loadscript = extracted.get("loadscript", {})
    extracted_script = loadscript.get("script", "") if isinstance(loadscript, dict) else str(loadscript)
    if not extracted_script.strip():
        raise RuntimeError("Could not extract the load script back from the saved QVF")

    extracted["associations"] = [
        {
            "table1": association["tables"][0],
            "field1": field,
            "table2": association["tables"][1],
            "field2": field,
        }
        for association in source_associations
        if len(association.get("tables", [])) == 2
        for field in association.get("fields", [])
    ]
    extracted["variables"] = []
    extracted["sheets"] = [{"id": "demo_sales_overview", "title": "Sales Overview"}]
    extracted["measures"] = [{
        "name": "Total Units",
        "expression": "Sum(Units)",
        "label": "Total Units",
    }]
    extracted["visualizations"] = [{
        "id": "demo_units_by_category",
        "sheetId": "demo_sales_overview",
        "type": "barchart",
        "title": "Units by Category",
        "dimensions": [{"field": "Category", "label": "Category"}],
        "measures": [{"name": "Total Units", "expression": "Sum(Units)", "label": "Total Units"}],
    }]
    orchestrator._data = extracted
    orchestrator.write_intermediate_json()

    qvd_manifest = extract_qvd_sources(
        extracted_script,
        app_path,
        output_dir / "qvd_extract",
        lib_mappings={connection_name: qvd_dir},
        value_policy="reject",
        chunk_size=chunk_size,
    )
    qvd_dir_for_sources = output_dir / "qvd_extract"
    type_map = {
        "Products": {"ProductID": "Int64"},
        "Sales": {"SaleID": "Int64", "ProductID": "Int64", "Units": "Int64", "UnitPrice": "Double"},
    }
    source_datasources = []
    for table in qvd_manifest["tables"]:
        if table["status"] != "exported":
            continue
        csv_path = qvd_dir_for_sources / table["output_file"]
        query_path = qvd_dir_for_sources / "power_query" / (csv_path.stem + ".pq")
        table_name = Path(table["source_name"]).stem
        source_datasources.append({
            "tableName": table_name,
            "connectionType": "csv",
            "connection": {"path": str(csv_path), "quoteStyle": "Csv"},
            "columns": [
                {"name": name, "dataType": type_map.get(table_name, {}).get(name, "String"),
                 "dataTypeSource": "source"}
                for name in table["columns"]
            ],
            "m_query": query_path.read_text(encoding="utf-8"),
        })
    if len(source_datasources) != 2:
        raise RuntimeError("Expected exactly two extracted QVD datasources for the Power BI demo")

    from powerbi_import.import_to_powerbi import PowerBIImporter

    powerbi_dir = output_dir / "powerbi_projects"
    PowerBIImporter(source_dir=str(intermediate_dir)).import_all(
        report_name=app_title,
        output_dir=str(powerbi_dir),
        source_datasources=source_datasources,
        validate=True,
    )
    pbip_path = powerbi_dir / app_title / f"{app_title}.pbip"
    if not pbip_path.is_file():
        raise RuntimeError("Power BI project generation did not produce the expected PBIP file")

    graph = parse_script_lineage(extracted_script)
    lineage_path = generate_script_lineage_report(
        graph,
        app_title,
        str(output_dir / "lineage"),
    )

    manifest = {
        "app_name": app_title,
        "qvf_path": app_path,
        "source_qvd_dir": str(qvd_dir),
        "source_qvds": ["Products.qvd", "Sales.qvd"],
        "engine_table_rows": table_counts,
        "qvd_extraction_complete": qvd_manifest["complete"],
        "qvd_extraction_manifest": str(output_dir / "qvd_extract" / "qvd_extraction_manifest.json"),
        "powerbi_project": str(pbip_path),
        "powerbi_visual_count": len(extracted["visualizations"]),
        "powerbi_relationship_count": len(extracted["associations"]),
        "script_lineage_html": lineage_path,
        "script_lineage_json": str(output_dir / "lineage" / f"{app_title}_lineage.json"),
        "lineage_nodes": graph.node_count,
        "lineage_edges": graph.edge_count,
        "script_transformations_applied_in_qvd_export": False,
    }
    manifest_path = output_dir / "demo_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--app-name", default=None)
    parser.add_argument("--engine-url", default="ws://localhost:4848/app/")
    parser.add_argument("--origin", default="http://localhost:4848")
    parser.add_argument("--chunk-size", type=int, default=1000)
    args = parser.parse_args()

    app_name = args.app_name or f"QVD Lineage Demo {datetime.now():%Y%m%d_%H%M%S}"
    result = build_demo(
        args.output_dir,
        app_name=app_name,
        engine_url=args.engine_url,
        origin=args.origin,
        chunk_size=args.chunk_size,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
