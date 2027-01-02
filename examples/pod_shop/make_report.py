"""Turn REPORT.md into REPORT.pdf. Needs `markdown`, `latex2mathml` and a local Chrome or Chromium.

    python -m examples.pod_shop.make_report
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import markdown
from latex2mathml.converter import convert

HERE = Path(__file__).parent
STYLE = """
@page { size: A4; margin: 18mm 18mm 17mm; }
body { font: 10.5pt/1.45 "Liberation Sans", Arial, sans-serif; color: #191919; }
h1 { font-size: 20pt; line-height: 1.2; margin: 0 0 4pt; }
h2 { font-size: 13.5pt; margin: 16pt 0 5pt; break-after: avoid; }
p { margin: 0 0 7pt; } ul, ol { margin: 0 0 8pt; padding-left: 17pt; } li { margin-bottom: 3pt; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0 10pt; font-size: 9pt; line-height: 1.35; }
table { break-inside: avoid; } p:has(+ table), p:has(+ figure) { break-after: avoid; }
th, td { border-bottom: 0.6pt solid #d5d5d5; padding: 4pt 5pt; text-align: left; vertical-align: top; }
th { border-bottom: 1pt solid #888; vertical-align: bottom; } tr { break-inside: avoid; } thead { display: table-header-group; }
code { font: 9pt "Liberation Mono", monospace; } img { max-width: 100%; }
figure { margin: 8pt 0 10pt; break-inside: avoid; text-align: center; }
figure.screen img { max-width: 100%; max-height: 172mm; border: 0.6pt solid #d5d5d5; }
figcaption { font-size: 8.8pt; color: #555; margin-top: 3pt; } math[display=block] { margin: 6pt 0 8pt; }
"""


def render(text: str) -> str:
    text = re.sub(r"\$\$(.+?)\$\$", lambda m: convert(m[1].strip(), display="block"), text, flags=re.S)
    text = re.sub(r"\$([^$\n]+)\$", lambda m: convert(m[1]), text)
    body = markdown.markdown(text, extensions=["tables", "sane_lists"])
    body = re.sub(r'<p><img alt="([^"]*)" src="([^"]*)" ?/?></p>', lambda m: (
        f'<figure class="{"screen" if "workstation" in m[2] or "your_own" in m[2] else "chart"}"><img alt="{m[1]}" '
        f'src="{(HERE / m[2]).as_uri()}"><figcaption>{m[1]}</figcaption></figure>'), body)
    return f'<!doctype html><html lang="en"><meta charset="utf-8"><title>Pod Shop</title><style>{STYLE}</style>{body}</html>'


def main() -> None:
    chrome = next((path for name in ("google-chrome", "chromium", "chrome") if (path := shutil.which(name))), None)
    chrome = chrome or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    with tempfile.TemporaryDirectory() as folder:
        page = Path(folder) / "report.html"
        page.write_text(render((HERE / "REPORT.md").read_text(encoding="utf-8")), encoding="utf-8")
        subprocess.run([chrome, "--headless", "--no-sandbox", "--disable-gpu", "--no-pdf-header-footer",
                        f"--print-to-pdf={HERE / 'REPORT.pdf'}", page.as_uri()], check=True, capture_output=True)
    print(f"Wrote {HERE / 'REPORT.pdf'}")


if __name__ == "__main__":
    main()
