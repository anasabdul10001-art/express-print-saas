"""Buttons written as onclick="...": a raw JSON.stringify there ends the attribute at its first quote."""
import re
from pathlib import Path

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
RAW_JSON = re.compile(r'\bon[a-z]+="[^"\n]*\$\{\s*JSON\.stringify')


def test_no_button_breaks_at_an_unescaped_quote():
    assert RAW_JSON.search('<button onclick="block(${JSON.stringify(name)}, this)">')
    assert not RAW_JSON.search('<button onclick="block(${esc(JSON.stringify(name))}, this)">')
    broken = [f"{file.relative_to(FRONTEND)}:{number}"
              for file in sorted([*FRONTEND.rglob("*.html"), *FRONTEND.rglob("*.js")])
              for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1)
              if RAW_JSON.search(line)]
    assert not broken, broken
