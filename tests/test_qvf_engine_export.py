import csv
import json
import pytest

from qlik_export.qvf_engine_export import (
    QlikEngineClient,
    _cell_value,
    _data_fields,
    _safe_table_stem,
    _ordered_data_fields,
    infer_field_order_from_domains,
    refine_field_candidates_with_pairs,
    capture_field_value_order,
    capture_field_domain,
    capture_associated_pairs,
    engine_manifest_to_datasources,
    propose_field_orders,
    analyze_loaded_field_orders,
    column_orders_from_candidates,
    export_loaded_app,
    main,
)


def test_engine_snapshot_datasources_are_explicit_and_integrity_checked(tmp_path):
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'Sales', 'qNoOfRows': 1, 'qFields': [
                {'qName': 'Region', 'qPresent': True, 'qTags': ['$text']},
                {'qName': 'Amount', 'qPresent': True, 'qTags': ['$numeric']},
            ]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': 'North'}, {'qText': '42', 'qNumber': 42, 'qIsNumeric': True}]}]
    manifest = export_loaded_app(Client(), 'sample.qvf', tmp_path, column_orders={'Sales': ['Region', 'Amount']})
    with pytest.raises(ValueError, match='not independently verified'):
        engine_manifest_to_datasources(manifest, tmp_path)
    datasource = engine_manifest_to_datasources(manifest, tmp_path, allow_unverified_field_order=True)[0]
    assert datasource['tableName'] == 'Sales'
    assert datasource['connection']['quoteStyle'] == 'Csv'
    assert [column['dataType'] for column in datasource['columns']] == ['string', 'real']
    (tmp_path / manifest['tables'][0]['csv_file']).write_text('tampered', encoding='utf-8')
    with pytest.raises(ValueError, match='integrity check failed'):
        engine_manifest_to_datasources(manifest, tmp_path, allow_unverified_field_order=True)


def test_candidate_orders_require_matching_app_snapshot_and_fields():
    table = {'qName': 'Sales', 'qNoOfRows': 2,
             'qFields': [{'qName': 'A', 'qPresent': True}, {'qName': 'B', 'qPresent': True}]}
    layout = {'qTitle': 'Sample', 'qLastReloadTime': 'reload'}
    analysis = {'source_app': 'Sample.qvf', 'last_reload_time': 'reload', 'tables': [
        {'table': 'Sales', 'row_count': 2, 'status': 'candidate', 'candidate_order': ['B', 'A']}]}
    assert column_orders_from_candidates(analysis, 'Sample.qvf', layout, [table]) == {'Sales': ['B', 'A']}
    with pytest.raises(ValueError, match='reload state'):
        column_orders_from_candidates(analysis, 'Sample.qvf', {**layout, 'qLastReloadTime': 'other'}, [table])
    with pytest.raises(ValueError, match='row count changed'):
        column_orders_from_candidates(analysis, 'Sample.qvf', layout, [{**table, 'qNoOfRows': 3}])
    analysis['tables'][0]['status'] = 'ambiguous'
    with pytest.raises(ValueError, match='unresolved'):
        column_orders_from_candidates(analysis, 'Sample.qvf', layout, [table])


def test_capture_associated_pairs_paginates_and_cleans_up():
    class Client:
        def __init__(self): self.destroyed = False
        def request(self, handle, method, params=None):
            if method == 'CreateSessionObject': return {'qReturn': {'qHandle': 10, 'qGenericId': 'pairs'}}
            if method == 'GetLayout':
                return {'qLayout': {'qHyperCube': {'qSize': {'qcx': 2, 'qcy': 2}}}}
            if method == 'GetHyperCubeData':
                offset = params['qPages'][0]['qTop']
                return {'qDataPages': [{'qMatrix': [[
                    {'qElemNumber': offset, 'qText': f'id{offset}'},
                    {'qElemNumber': offset, 'qText': f'value{offset}'},
                ]]}]}
            if method == 'DestroySessionObject': self.destroyed = True; return {}
            raise AssertionError(method)
    client = Client()
    assert capture_associated_pairs(client, 1, 'ID', 'Value', page_size=1) == {
        ('id0', 'value0'), ('id1', 'value1')}
    assert client.destroyed


def test_capture_associated_pairs_rejects_oversized_domain_and_cleans_up():
    class Client:
        def __init__(self): self.destroyed = False
        def request(self, handle, method, params=None):
            if method == 'CreateSessionObject': return {'qReturn': {'qHandle': 10, 'qGenericId': 'pairs'}}
            if method == 'GetLayout': return {'qLayout': {'qHyperCube': {'qSize': {'qcx': 2, 'qcy': 101}}}}
            if method == 'DestroySessionObject': self.destroyed = True; return {}
            raise AssertionError(method)
    client = Client()
    with pytest.raises(ValueError, match='exceeds the row limit'):
        capture_associated_pairs(client, 1, 'ID', 'Value', max_rows=100)
    assert client.destroyed


def test_refine_field_candidates_uses_associated_pairs_without_guessing():
    rows = [
        {'qValue': [{'qText': 'id1'}, {'qText': 'yes'}]},
        {'qValue': [{'qText': 'id2'}, {'qText': 'no'}]},
    ]
    domains = {
        ('ID', 'Active'): {('id1', 'yes'), ('id2', 'no')},
        ('ID', 'Deleted'): {('id1', 'no'), ('id2', 'yes')},
    }
    candidates, checks = refine_field_candidates_with_pairs(
        rows, [['ID'], ['Active', 'Deleted']], lambda anchor, field: domains.get((anchor, field)))
    assert candidates == [{'ID'}, {'Active'}]
    assert checks == 2
    unresolved, checks = refine_field_candidates_with_pairs(
        rows, [['ID'], ['Active', 'Deleted']], lambda anchor, field: None)
    assert unresolved == [{'ID'}, {'Active', 'Deleted'}]
    assert checks == 0


def test_analyze_loaded_field_orders_rejects_changed_reload(monkeypatch):
    class Client:
        def __init__(self): self.calls = 0
        def open_doc(self, name): return 1
        def get_tables(self, handle): return []
        def request(self, handle, method, params=None):
            self.calls += 1
            return {'qLayout': {'qTitle': 'Sample', 'qLastReloadTime': str(self.calls)}}
    monkeypatch.setattr('qlik_export.qvf_engine_export.propose_field_orders',
                        lambda *args: [])
    with pytest.raises(ValueError, match='changed while analyzing'):
        analyze_loaded_field_orders(Client(), 'Sample.qvf')


def test_pair_analysis_rejects_existing_selections(monkeypatch):
    class Client:
        def open_doc(self, name): return 1
        def request(self, handle, method, params=None):
            return {'qLayout': {'qTitle': 'Sample', 'qLastReloadTime': 'reload'}}
    monkeypatch.setattr('qlik_export.qvf_engine_export.count_default_state_selections',
                        lambda *args: 1)
    with pytest.raises(ValueError, match='requires no active selections'):
        analyze_loaded_field_orders(Client(), 'Sample.qvf', use_pair_evidence=True)


def test_propose_field_orders_refines_ambiguous_pairs(monkeypatch):
    class Client:
        def get_table_page(self, handle, name, offset, count):
            values = [('id1', 'yes', 'no'), ('id2', 'no', 'yes')]
            return [{'qValue': [{'qText': value} for value in row]}
                    for row in values[offset:offset + count]]
    domains = {'ID': {'id1', 'id2'}, 'Active': {'yes', 'no'}, 'Deleted': {'yes', 'no'}}
    pairs = {('ID', 'Active'): {('id1', 'yes'), ('id2', 'no')},
             ('ID', 'Deleted'): {('id1', 'no'), ('id2', 'yes')}}
    monkeypatch.setattr('qlik_export.qvf_engine_export.capture_field_domain',
                        lambda client, handle, name, max_values: domains[name])
    monkeypatch.setattr('qlik_export.qvf_engine_export.capture_associated_pairs',
                        lambda client, handle, first, second, max_rows: pairs[(first, second)])
    table = {'qName': 'Users', 'qNoOfRows': 2,
             'qFields': [{'qName': name, 'qPresent': True} for name in domains]}
    result = propose_field_orders(Client(), 1, [table], sample_rows=2, use_pair_evidence=True)[0]
    assert result['candidate_order'] == ['ID', 'Active', 'Deleted']
    assert result['association_pair_checks'] == 4
    assert result['field_order_verified'] is False


def test_infer_column_order_cli_writes_candidates_not_data(tmp_path, monkeypatch):
    class Client:
        def __init__(self, url, origin): pass
        def __enter__(self): return self
        def __exit__(self, *args): return None
    monkeypatch.setattr('qlik_export.qvf_engine_export.QlikEngineClient', Client)
    monkeypatch.setattr('qlik_export.qvf_engine_export.analyze_loaded_field_orders',
                        lambda *args, **kwargs: {'tables': [{'table': 'Sales', 'field_order_verified': False}]})
    monkeypatch.setattr('sys.argv', ['qvf_engine_export', 'sample.qvf', '--output-dir', str(tmp_path),
                                    '--infer-column-order'])
    main()
    report = json.loads((tmp_path / 'column_order_candidates.json').read_text(encoding='utf-8'))
    assert report['tables'][0]['field_order_verified'] is False
    assert not list(tmp_path.glob('*.csv'))
    with pytest.raises(FileExistsError):
        main()


def test_propose_field_orders_handles_unique_and_ambiguous_tables(monkeypatch):
    class Client:
        def get_table_page(self, handle, name, offset, count):
            values = {'Unique': [('Large', 'A'), ('Small', 'B')],
                      'Ambiguous': [('same', 'same'), ('same', 'same')]}
            return [{'qValue': [{'qText': first}, {'qText': second}]}
                    for first, second in values[name][offset:offset + count]]
    domains = {'Code': {'A', 'B'}, 'Description': {'Large', 'Small'},
               'Left': {'same'}, 'Right': {'same'}}
    monkeypatch.setattr('qlik_export.qvf_engine_export.capture_field_domain',
                        lambda client, handle, name, max_values: domains[name])
    tables = [
        {'qName': 'Unique', 'qNoOfRows': 2, 'qFields': [
            {'qName': 'Code', 'qPresent': True}, {'qName': 'Description', 'qPresent': True}]},
        {'qName': 'Ambiguous', 'qNoOfRows': 2, 'qFields': [
            {'qName': 'Left', 'qPresent': True}, {'qName': 'Right', 'qPresent': True}]},
    ]
    result = propose_field_orders(Client(), 1, tables, sample_rows=2)
    assert result[0]['candidate_order'] == ['Description', 'Code']
    assert result[0]['status'] == 'candidate' and result[0]['field_order_verified'] is False
    assert result[1]['status'] == 'ambiguous' and result[1]['candidate_order'] is None
    assert result[1]['candidates_by_position'] == [['Left', 'Right'], ['Left', 'Right']]
    assert all(item['sample_rows_checked'] == 2 for item in result)


def test_propose_field_orders_fails_closed_for_incomplete_samples(monkeypatch):
    class Client:
        def get_table_page(self, handle, name, offset, count):
            return []
    monkeypatch.setattr('qlik_export.qvf_engine_export.capture_field_domain',
                        lambda *args, **kwargs: pytest.fail('must not capture fields'))
    result = propose_field_orders(Client(), 1, [{
        'qName': 'T', 'qNoOfRows': 2,
        'qFields': [{'qName': 'A', 'qPresent': True}, {'qName': 'B', 'qPresent': True}],
    }])
    assert result[0]['status'] == 'unavailable'
    assert result[0]['candidate_order'] is None


def test_capture_field_domain_paginates_and_cleans_up_session():
    class Client:
        def __init__(self):
            self.destroyed = False
        def request(self, handle, method, params=None):
            if method == 'GetField':
                return {'qReturn': {'qHandle': 7}}
            if method == 'EvaluateEx':
                return {'qValue': {'qIsNumeric': True, 'qNumber': 2}}
            if method == 'CreateSessionObject':
                assert params['qProp']['qListObjectDef']['qDef']['qFieldDefs'] == ["Owner's Field"]
                return {'qReturn': {'qHandle': 10, 'qGenericId': 'session-id'}}
            if method == 'GetLayout':
                return {'qLayout': {'qListObject': {'qSize': {'qcy': 2}}}}
            if method == 'GetListObjectData':
                offset = params['qPages'][0]['qTop']
                return {'qDataPages': [{'qMatrix': [[{'qElemNumber': offset, 'qText': ['A', 'B'][offset]}]]}]}
            if method == 'DestroySessionObject':
                self.destroyed = params['qId'] == 'session-id'
                return {}
            raise AssertionError(method)
    client = Client()
    assert capture_field_domain(client, 1, "Owner's Field", page_size=1) == {'A', 'B'}
    assert client.destroyed


def test_capture_field_domain_rejects_incomplete_domain_and_cleans_up():
    class Client:
        def __init__(self):
            self.destroyed = False
        def request(self, handle, method, params=None):
            if method == 'GetField': return {'qReturn': {'qHandle': 7}}
            if method == 'EvaluateEx': return {'qValue': {'qIsNumeric': True, 'qNumber': 2}}
            if method == 'CreateSessionObject': return {'qReturn': {'qHandle': 10, 'qGenericId': 'session-id'}}
            if method == 'GetLayout': return {'qLayout': {'qListObject': {'qSize': {'qcy': 1}}}}
            if method == 'GetListObjectData': return {'qDataPages': [{'qMatrix': [[{'qElemNumber': 0, 'qText': 'A'}]]}]}
            if method == 'DestroySessionObject': self.destroyed = True; return {}
            raise AssertionError(method)
    client = Client()
    with pytest.raises(ValueError, match='Incomplete Qlik field domain'):
        capture_field_domain(client, 1, 'Field')
    assert client.destroyed


def test_infer_field_order_uses_unique_complete_domain_matching():
    table = {'qFields': [{'qName': 'Code', 'qPresent': True},
                         {'qName': 'Description', 'qPresent': True}]}
    rows = [{'qValue': [{'qText': 'Large'}, {'qText': 'A'}]},
            {'qValue': [{'qText': 'Small'}, {'qText': 'B'}]}]
    assert infer_field_order_from_domains(table, rows, {
        'Code': {'A', 'B'}, 'Description': {'Large', 'Small'},
    }) == ['Description', 'Code']


def test_infer_field_order_accepts_possible_truncated_prefix_only_as_candidate():
    table = {'qFields': [{'qName': 'Code', 'qPresent': True},
                         {'qName': 'LongText', 'qPresent': True}]}
    long_value = 'a' * 255 + 'tail'
    rows = [{'qValue': [{'qText': long_value[:255]}, {'qText': 'ID'}]}]
    assert infer_field_order_from_domains(table, rows, {
        'Code': {'ID'}, 'LongText': {long_value},
    }) == ['LongText', 'Code']


def test_infer_field_order_rejects_ambiguous_or_impossible_domains():
    table = {'qFields': [{'qName': 'First', 'qPresent': True},
                         {'qName': 'Second', 'qPresent': True}]}
    rows = [{'qValue': [{'qText': 'same'}, {'qText': 'same'}]}]
    with pytest.raises(ValueError, match='ambiguous'):
        infer_field_order_from_domains(table, rows, {'First': {'same'}, 'Second': {'same'}})
    with pytest.raises(ValueError, match='No field order'):
        infer_field_order_from_domains(table, rows, {'First': {'other'}, 'Second': {'same'}})


def test_infer_field_order_requires_domains_and_does_not_guess_from_nulls():
    table = {'qFields': [{'qName': 'A', 'qPresent': True}, {'qName': 'B', 'qPresent': True}]}
    with pytest.raises(ValueError, match='Complete field domains'):
        infer_field_order_from_domains(table, [{'qValue': []}], {'A': set()})
    with pytest.raises(ValueError, match='ambiguous'):
        infer_field_order_from_domains(table, [{'qValue': [{'qText': '-'}, {'qText': ''}]}],
                                       {'A': {'x'}, 'B': {'y'}})


def test_data_fields_include_only_present_qv_fields():
    table = {
        "qFields": [
            {"qName": "Sales", "qPresent": True},
            {"qName": "InternalKey", "qKeyType": "ANY_KEY"},
            {"qName": "Region", "qPresent": False},
        ]
    }

    assert [field["qName"] for field in _data_fields(table)] == ["Sales"]


def test_engine_associations_preserve_composite_keys_without_inference():
    client = QlikEngineClient('ws://example', 'http://example')
    client.request = lambda *args: {'qk': [{'qKeyFields': ['A', 'B'], 'qTables': ['First', 'Second']}]}
    assert client.get_associations(1) == [{'fields': ['A', 'B'], 'tables': ['First', 'Second']}]


def test_export_records_engine_associations_without_creating_relationships(tmp_path):
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'First', 'qNoOfRows': 1,
                     'qFields': [{'qName': 'Key', 'qPresent': True}]}]
        def get_associations(self, handle):
            return [{'fields': ['Key'], 'tables': ['First', 'Second']}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': 'A'}]}]
    manifest = export_loaded_app(Client(), 'sample.qvf', tmp_path)
    assert manifest['source_associations_status'] == 'captured_unmapped'
    assert manifest['source_associations'] == [{'fields': ['Key'], 'tables': ['First', 'Second']}]


def test_export_requires_order_when_engine_metadata_can_be_reordered(tmp_path):
    table = {"qName": "ItemClass", "qNoOfRows": 1, "qFields": [
        {"qName": "Item Class", "qPresent": True},
        {"qName": "Item Class Desc", "qPresent": True},
    ]}
    class Client:
        def open_doc(self, name):
            return 1

        def get_tables(self, handle):
            return [table]

        def get_table_page(self, handle, name, offset, count):
            return [{"qValue": [{"qText": "Print on Price List"}, {"qText": "P01"}]}]

    target = tmp_path / "export"
    with pytest.raises(ValueError, match="Column order required"):
        export_loaded_app(Client(), "sample.qvf", target)
    assert not target.exists()

    manifest = export_loaded_app(Client(), "sample.qvf", target, column_orders={
        "ItemClass": ["Item Class Desc", "Item Class"]})
    with (target / manifest["tables"][0]["csv_file"]).open(encoding="utf-8-sig", newline="") as handle:
        assert list(csv.DictReader(handle)) == [{"Item Class Desc": "Print on Price List", "Item Class": "P01"}]
    assert manifest["tables"][0]["field_order_source"] == "provided"
    assert manifest["tables"][0]["field_order_verified"] is False


def test_export_flags_possible_text_truncation(tmp_path):
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'Shapes', 'qNoOfRows': 1,
                     'qFields': [{'qName': 'Shape', 'qPresent': True}]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': 'x' * 255}]}]
    manifest = export_loaded_app(Client(), 'sample.qvf', tmp_path)
    assert manifest['has_potentially_truncated_text'] is True
    assert manifest['tables'][0]['potentially_truncated_text_cells'] == [{'field': 'Shape', 'count': 1}]


def test_export_flags_text_too_large_for_power_bi(tmp_path):
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'T', 'qNoOfRows': 1,
                     'qFields': [{'qName': 'Text', 'qPresent': True}]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': 'x' * 32767}]}]
    manifest = export_loaded_app(Client(), 'sample.qvf', tmp_path)
    assert manifest['has_powerbi_oversized_text'] is True
    assert manifest['tables'][0]['powerbi_oversized_text_cells'] == [{'field': 'Text', 'count': 1}]


def test_snapshot_requires_explicit_opt_in_for_oversized_text(tmp_path, monkeypatch):
    prefix = 'x' * 255
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'T', 'qNoOfRows': 1,
                     'qFields': [{'qName': 'Text', 'qPresent': True, 'qTags': ['$text']}]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': prefix}]}]
    monkeypatch.setattr('qlik_export.qvf_engine_export.capture_field_domain',
                        lambda *args, **kwargs: {'x' * 32767})
    manifest = export_loaded_app(Client(), 'sample.qvf', tmp_path, recover_long_text=True)
    assert manifest['has_potentially_truncated_text'] is False
    with pytest.raises(ValueError, match='exceeding the Power BI text limit'):
        engine_manifest_to_datasources(manifest, tmp_path)
    assert engine_manifest_to_datasources(manifest, tmp_path, allow_oversized_text=True)[0]['tableName'] == 'T'


def test_export_requires_explicit_policy_for_dual_values(tmp_path):
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'T', 'qNoOfRows': 1,
                     'qFields': [{'qName': 'Code', 'qPresent': True, 'qTags': ['$numeric', '$text']}]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': '001', 'qIsNumeric': True, 'qNumber': 1}]}]
    with pytest.raises(ValueError, match='explicit policy'):
        export_loaded_app(Client(), 'sample.qvf', tmp_path / 'reject')
    for policy, expected in [('text', '001'), ('number', '1')]:
        target = tmp_path / policy
        manifest = export_loaded_app(Client(), 'sample.qvf', target, dual_policy=policy)
        with (target / manifest['tables'][0]['csv_file']).open(encoding='utf-8-sig', newline='') as handle:
            assert list(csv.DictReader(handle)) == [{'Code': expected}]
        assert manifest['dual_policy'] == policy
        assert manifest['tables'][0]['dual_value_cells'] == [{'field': 'Code', 'count': 1}]


def test_export_recovers_unique_long_text_and_flags_ambiguous_prefix(tmp_path, monkeypatch):
    prefix_unique = 'a' * 255
    prefix_ambiguous = 'b' * 255
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'Shapes', 'qNoOfRows': 2,
                     'qFields': [{'qName': 'Shape', 'qPresent': True}]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': prefix_unique}]},
                    {'qValue': [{'qText': prefix_ambiguous}]}]
    monkeypatch.setattr('qlik_export.qvf_engine_export.capture_field_domain',
                        lambda *args, **kwargs: {prefix_unique + 'full',
                                                prefix_ambiguous + 'one', prefix_ambiguous + 'two'})
    manifest = export_loaded_app(Client(), 'sample.qvf', tmp_path, recover_long_text=True)
    table = manifest['tables'][0]
    with (tmp_path / table['csv_file']).open(encoding='utf-8-sig', newline='') as handle:
        rows = list(csv.DictReader(handle))
    assert rows == [{'Shape': prefix_unique + 'full'}, {'Shape': prefix_ambiguous}]
    assert table['domain_matched_long_text_cells'] == [{'field': 'Shape', 'count': 1}]
    assert table['potentially_truncated_text_cells'] == [{'field': 'Shape', 'count': 1}]
    assert manifest['has_potentially_truncated_text'] is True


def test_long_text_recovery_does_not_claim_to_restore_numeric_dual_values(tmp_path, monkeypatch):
    class Client:
        def open_doc(self, name): return 1
        def get_tables(self, handle):
            return [{'qName': 'T', 'qNoOfRows': 1,
                     'qFields': [{'qName': 'Value', 'qPresent': True, 'qTags': ['$numeric']}]}]
        def get_table_page(self, handle, name, offset, count):
            return [{'qValue': [{'qText': 'x' * 255, 'qIsNumeric': True, 'qNumber': 7}]}]
    monkeypatch.setattr('qlik_export.qvf_engine_export.capture_field_domain',
                        lambda *args, **kwargs: pytest.fail('numeric output does not use display text'))
    manifest = export_loaded_app(Client(), 'sample.qvf', tmp_path, recover_long_text=True)
    assert manifest['tables'][0]['domain_matched_long_text_cells'] == []
    assert manifest['tables'][0]['potentially_truncated_text_cells'] == [{'field': 'Value', 'count': 1}]


def test_export_rejects_missing_or_duplicate_order_fields():
    table = {"qName": "T", "qNoOfRows": 1, "qFields": [
        {"qName": "A", "qPresent": True}, {"qName": "B", "qPresent": True}]}
    for order in (["A"], ["A", "A"], ["A", "C"]):
        with pytest.raises(ValueError, match="every present field exactly once"):
            _ordered_data_fields(table, order)


def test_capture_field_value_order_preserves_qlik_order_and_dual_values():
    class Client:
        def request(self, handle, method, params):
            if method == "GetField":
                assert params["qFieldName"] == "Owner's Field"
                return {"qReturn": {"qHandle": 7}}
            expression = params["qExpression"]
            if expression == "FieldValueCount('Owner''s Field')":
                return {"qValue": {"qIsNumeric": True, "qNumber": 2}}
            if expression == "FieldValue('Owner''s Field',1)":
                return {"qValue": {"qText": "roadmap", "qNumber": "NaN"}}
            assert expression == "FieldValue('Owner''s Field',2)"
            return {"qValue": {"qText": "01", "qIsNumeric": True, "qNumber": 1}}

    assert capture_field_value_order(Client(), 1, "Owner's Field") == [
        {"position": 1, "text": "roadmap", "number": None},
        {"position": 2, "text": "01", "number": 1},
    ]


def test_capture_field_value_order_rejects_missing_and_large_fields():
    class Client:
        def __init__(self, handle):
            self.handle = handle

        def request(self, handle, method, params):
            if method == "GetField":
                return {"qReturn": {"qHandle": self.handle}}
            return {"qValue": {"qIsNumeric": True, "qNumber": 10001}}

    with pytest.raises(ValueError, match="field not found"):
        capture_field_value_order(Client(None), 1, "Missing")
    with pytest.raises(ValueError, match="limit"):
        capture_field_value_order(Client(1), 1, "Large")


def test_export_records_requested_field_value_order(tmp_path):
    class Client:
        def open_doc(self, name):
            return 1

        def get_tables(self, handle):
            return [{"qName": "MapType", "qNoOfRows": 1,
                     "qFields": [{"qName": "MapType", "qPresent": True}]}]

        def get_table_page(self, handle, name, offset, count):
            return [{"qValue": [{"qText": "roadmap"}]}]

        def request(self, handle, method, params):
            if method == "GetField":
                return {"qReturn": {"qHandle": 7}}
            if params["qExpression"].startswith("FieldValueCount"):
                return {"qValue": {"qIsNumeric": True, "qNumber": 1}}
            return {"qValue": {"qText": "roadmap", "qNumber": "NaN"}}

    manifest = export_loaded_app(Client(), "sample.qvf", tmp_path,
                                 field_value_fields=["MapType"])
    assert manifest["field_value_orders"]["MapType"] == [
        {"position": 1, "text": "roadmap", "number": None}]


def test_capture_field_value_order_rejects_invalid_numeric_value():
    class Client:
        def request(self, handle, method, params):
            if method == "GetField":
                return {"qReturn": {"qHandle": 7}}
            if params["qExpression"].startswith("FieldValueCount"):
                return {"qValue": {"qIsNumeric": True, "qNumber": 1}}
            return {"qValue": {"qText": "bad", "qIsNumeric": True, "qNumber": "NaN"}}

    with pytest.raises(ValueError, match="Invalid Qlik numeric value"):
        capture_field_value_order(Client(), 1, "MapType")


def test_field_values_only_does_not_export_tables(tmp_path, monkeypatch):
    class Client:
        def __init__(self, url, origin):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def open_doc(self, name):
            return 1

        def request(self, handle, method, params=None):
            if method == "GetAppLayout":
                return {"qLayout": {"qTitle": "Sample", "qLastReloadTime": "2026-01-01T00:00:00Z"}}
            if method == "GetField":
                return {"qReturn": {"qHandle": 7}}
            if params["qExpression"].startswith("FieldValueCount"):
                return {"qValue": {"qIsNumeric": True, "qNumber": 1}}
            return {"qValue": {"qText": "roadmap", "qNumber": "NaN"}}

    monkeypatch.setattr("qlik_export.qvf_engine_export.QlikEngineClient", Client)
    monkeypatch.setattr("sys.argv", ["qvf_engine_export", "sample.qvf", "--output-dir", str(tmp_path),
                                    "--field-value-order", "maptype", "--field-values-only"])
    main()
    data = json.loads((tmp_path / "field_value_orders.json").read_text(encoding="utf-8"))
    assert data["field_value_orders"]["maptype"][0]["text"] == "roadmap"
    assert data["app_title"] == "Sample"
    assert data["last_reload_time"] == "2026-01-01T00:00:00Z"
    assert not (tmp_path / "manifest.json").exists()
    with pytest.raises(FileExistsError):
        main()


def test_cell_value_uses_numeric_value_and_preserves_nulls():
    field = {"qTags": ["$numeric"]}

    assert _cell_value({"qIsNumeric": True, "qNumber": 1234.5, "qText": "1,234.50"}, field) == "1234.5"
    assert _cell_value({"qState": "N", "qText": "-"}, field) == ""
    assert _cell_value({"qIsNumeric": False, "qText": "-"}, field) == ""
    assert _cell_value({"qIsNumeric": False, "qText": "-"}, {"qTags": ["$text"]}) == "-"


def test_dates_keep_engine_display_value_and_table_name_is_safe():
    field = {"qTags": ["$date"]}

    assert _cell_value({"qIsNumeric": True, "qNumber": 45000, "qText": "2023-03-15"}, field) == "2023-03-15"
    assert _safe_table_stem(2, "Sales/Details") == "02_Sales_Details"


def test_open_doc_reuses_matching_active_app():
    client = QlikEngineClient("ws://localhost:4848/app/", "http://localhost:4848")
    calls = []

    def request(handle, method, params=None):
        calls.append((handle, method))
        if method == "GetActiveDoc":
            return {"qReturn": {"qHandle": 7}}
        if method == "GetAppLayout":
            return {"qLayout": {"qTitle": "Consumer Sales"}}
        raise AssertionError(f"Unexpected Engine call: {method}")

    client.request = request

    assert client.open_doc("Consumer Sales.qvf") == 7
    assert calls == [(-1, "GetActiveDoc"), (7, "GetAppLayout")]