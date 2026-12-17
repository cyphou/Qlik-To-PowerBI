"""Build a self-contained, evidence-only Qlik and Power BI screen comparison."""

from __future__ import annotations

import argparse
import base64
import html
from pathlib import Path


_THEME = """
:root {
  color-scheme: light;
  --cp-bg: #f7f4ef;
  --cp-bg-elevated: #fcfbf8;
  --cp-surface: #ffffff;
  --cp-surface-soft: #f5f5f5;
  --cp-border: #dedede;
  --cp-border-strong: #919191;
  --cp-text: #242424;
  --cp-text-muted: #5c5c5c;
  --cp-text-soft: #6f6f6f;
  --cp-accent: #b11f4b;
  --cp-accent-hover: #9a1a41;
  --cp-accent-soft: rgba(177, 31, 75, 0.08);
  --cp-accent-fg: #ffffff;
  --cp-success: #16a34a;
  --cp-danger: #dc2626;
  --cp-warning: #f59e0b;
  --cp-link: #0078d4;
  --cp-shadow: 0 18px 48px rgba(0, 0, 0, 0.12);
  --cp-overlay: rgba(255, 255, 255, 0.8);
  --cp-panel: rgba(255, 255, 255, 0.86);
  --cp-panel-strong: rgba(255, 255, 255, 0.96);
  --cp-sheen: rgba(255, 255, 255, 0.55);
  --cp-highlight: rgba(177, 31, 75, 0.12);
}
html[data-theme="dark"] {
  color-scheme: dark;
  --cp-bg: #3d3b3a;
  --cp-bg-elevated: #343231;
  --cp-surface: #292929;
  --cp-surface-soft: #2e2e2e;
  --cp-border: #474747;
  --cp-border-strong: #5f5f5f;
  --cp-text: #dedede;
  --cp-text-muted: #919191;
  --cp-text-soft: #b0b0b0;
  --cp-accent: #fd8ea1;
  --cp-accent-hover: #fb7b91;
  --cp-accent-soft: rgba(253, 142, 161, 0.14);
  --cp-accent-fg: #1a1a1a;
  --cp-success: #4ade80;
  --cp-danger: #f87171;
  --cp-warning: #fbbf24;
  --cp-link: #4da6ff;
  --cp-shadow: 0 18px 48px rgba(0, 0, 0, 0.32);
  --cp-overlay: rgba(41, 41, 41, 0.88);
  --cp-panel: rgba(41, 41, 41, 0.72);
  --cp-panel-strong: rgba(41, 41, 41, 0.96);
    --cp-sheen: rgba(255, 255, 255, 0.04);
  --cp-highlight: rgba(253, 142, 161, 0.12);
}
"""


def _image(path: Path) -> str:
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(f"Not a PNG: {path}")
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def _figure(captures: dict[str, Path], name: str, label: str, title: str) -> str:
  if name not in captures:
    return f'<figure><figcaption>{label}</figcaption><p>{label} screenshot unavailable.</p></figure>'
  return (f'<figure><figcaption>{label}</figcaption>'
      f'<img loading="lazy" src="{_image(captures[name])}" alt="{label} : {title}"></figure>')


def generate_desktop_comparison(qlik_dir: Path, powerbi_dir: Path, output: Path,
                                refresh_status: str, reason: str,
                                refresh_image: Path | None = None,
                                report_name: str = "Consumer Sales") -> int:
    if refresh_status not in {"failed", "unknown", "succeeded"}:
        raise ValueError("Invalid refresh status")
    source = {path.name: path for path in qlik_dir.glob("*.png")}
    target = {path.name: path for path in powerbi_dir.glob("*.png")}
    if not source and not target:
        raise ValueError("No Qlik or Power BI screenshots found")
    statuses = {"failed": "Failed", "unknown": "Not verified", "succeeded": "Succeeded"}
    pages = sorted(set(source) | set(target))
    navigation = "".join(
        f'<a href="#page-{index}">{html.escape(Path(name).stem)}</a>'
        for index, name in enumerate(pages, start=1)
    )
    sections = []
    for index, name in enumerate(pages, start=1):
        title = html.escape(Path(name).stem)
        sections.append(
            f'<section id="page-{index}"><h2>{title}</h2><div class="pair">'
            + _figure(source, name, 'Qlik Sense', title)
            + _figure(target, name, 'Power BI Desktop', title)
            +
            '</div></section>'
        )
    evidence = (f'<details><summary>Power BI refresh error</summary>'
          f'<img class="error-image" src="{_image(refresh_image)}" alt="Power BI refresh error"></details>'
                if refresh_image else "")
    report = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Comparison: {html.escape(report_name)}</title>
<script>
  (() => {{
    const param = new URLSearchParams(window.location.search).get("scoutTheme");
    const theme =
      param || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    document.documentElement.setAttribute("data-theme", theme);
  }})();
</script>
<style>{_THEME}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--cp-bg); color: var(--cp-text); font: 15px/1.5 "Segoe UI", Aptos, Calibri, -apple-system, BlinkMacSystemFont, sans-serif; }}
header, main {{ max-width: 1800px; margin: auto; padding: 20px 24px; }}
header {{ border-bottom: 1px solid var(--cp-border); }}
h1 {{ font-size: 24px; margin: 0 0 8px; }} h2 {{ font-size: 19px; margin: 0 0 12px; }}
p {{ margin: 6px 0; }} .status {{ color: var(--cp-danger); font-weight: 700; }} .status.success {{ color: var(--cp-success); }}
nav {{ display: flex; flex-wrap: wrap; gap: 8px 18px; padding-top: 12px; }} a {{ color: var(--cp-link); }}
section {{ padding: 20px 0; border-bottom: 1px solid var(--cp-border); }}
.pair {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }}
figure {{ margin: 0; min-width: 0; }} figcaption {{ font-weight: 600; margin-bottom: 6px; }}
img {{ display: block; width: 100%; height: auto; border: 1px solid var(--cp-border); }}
.error-image {{ width: auto; max-width: 100%; margin-top: 10px; }}
details {{ margin-top: 12px; }} summary {{ cursor: pointer; color: var(--cp-link); }}
@media (max-width: 800px) {{ .pair {{ grid-template-columns: 1fr; }} header, main {{ padding: 16px; }} }}
</style></head><body><header><h1>{html.escape(report_name)}: Qlik and Power BI</h1>
<p>Power BI refresh: <span class="status{' success' if refresh_status == 'succeeded' else ''}">{statuses[refresh_status]}</span></p>
<p>{html.escape(reason)}</p>
<p>Pages are matched only by identical file names; missing screenshots are identified. No visual equivalence or data validity score is inferred.</p>
{evidence}<nav>{navigation}</nav></header><main>{''.join(sections)}</main></body></html>'''
    with output.open("x", encoding="utf-8") as handle:
        handle.write(report)
    return len(pages)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qlik-dir", type=Path, required=True)
    parser.add_argument("--powerbi-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--refresh-status", choices=("failed", "unknown", "succeeded"), default="unknown")
    parser.add_argument("--reason", default="Refresh status requires verification.")
    parser.add_argument("--refresh-image", type=Path)
    parser.add_argument("--report-name", default="Consumer Sales")
    args = parser.parse_args()
    count = generate_desktop_comparison(args.qlik_dir, args.powerbi_dir, args.output,
                                        args.refresh_status, args.reason, args.refresh_image, args.report_name)
    print({"pages": count, "report": str(args.output), "refresh_status": args.refresh_status})


if __name__ == "__main__":
    main()