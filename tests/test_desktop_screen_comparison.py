import pytest

from powerbi_import.desktop_screen_comparison import generate_desktop_comparison


def test_report_embeds_paired_screenshots_and_escapes_text(tmp_path):
    qlik = tmp_path / 'qlik'
    powerbi = tmp_path / 'powerbi'
    qlik.mkdir()
    powerbi.mkdir()
    for directory in (qlik, powerbi):
        (directory / 'Page & One.png').write_bytes(b'\x89PNG\r\n\x1a\nexample')
    output = tmp_path / 'report.html'
    assert generate_desktop_comparison(qlik, powerbi, output, 'failed', '<error>') == 1
    result = output.read_text(encoding='utf-8')
    assert result.count('data:image/png;base64,') == 2
    assert 'Page &amp; One' in result
    assert '&lt;error&gt;' in result
    assert 'Power BI refresh' in result and 'Failed' in result
    assert '<html lang="en">' in result
    with pytest.raises(FileExistsError):
        generate_desktop_comparison(qlik, powerbi, output, 'failed', 'error')


def test_report_marks_missing_pairs(tmp_path):
    qlik = tmp_path / 'qlik'
    powerbi = tmp_path / 'powerbi'
    qlik.mkdir()
    powerbi.mkdir()
    (qlik / 'Page.png').write_bytes(b'\x89PNG\r\n\x1a\nexample')
    output = tmp_path / 'report.html'
    assert generate_desktop_comparison(qlik, powerbi, output, 'unknown', '') == 1
    result = output.read_text(encoding='utf-8')
    assert 'Power BI Desktop screenshot unavailable' in result
    assert result.count('data:image/png;base64,') == 1


def test_report_labels_successful_refresh_in_english(tmp_path):
    qlik = tmp_path / 'qlik'
    powerbi = tmp_path / 'powerbi'
    qlik.mkdir()
    powerbi.mkdir()
    (qlik / 'Page.png').write_bytes(b'\x89PNG\r\n\x1a\nexample')
    output = tmp_path / 'report.html'
    generate_desktop_comparison(qlik, powerbi, output, 'succeeded', '')
    assert 'Succeeded' in output.read_text(encoding='utf-8')


def test_report_rejects_completely_missing_captures(tmp_path):
    qlik = tmp_path / 'qlik'
    powerbi = tmp_path / 'powerbi'
    qlik.mkdir()
    powerbi.mkdir()
    with pytest.raises(ValueError, match='No Qlik or Power BI screenshots'):
        generate_desktop_comparison(qlik, powerbi, tmp_path / 'report.html', 'unknown', '')


def test_report_uses_and_escapes_requested_app_name(tmp_path):
    qlik = tmp_path / 'qlik'
    powerbi = tmp_path / 'powerbi'
    qlik.mkdir()
    powerbi.mkdir()
    for directory in (qlik, powerbi):
        (directory / 'Page.png').write_bytes(b'\x89PNG\r\n\x1a\nexample')
    output = tmp_path / 'report.html'
    generate_desktop_comparison(qlik, powerbi, output, 'unknown', '', report_name='Budget <2026>')
    result = output.read_text(encoding='utf-8')
    assert '<title>Comparison: Budget &lt;2026&gt;</title>' in result
    assert '<h1>Budget &lt;2026&gt;: Qlik and Power BI</h1>' in result
    assert 'Consumer Sales' not in result