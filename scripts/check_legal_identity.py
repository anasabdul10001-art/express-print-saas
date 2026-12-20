"""
Is the operator's legal identity filled in? Exits with 1 while something is missing.

The site must not take customers until this passes.

On the server (Render: Shell), reading the OPERATOR_* settings:
    python scripts/check_legal_identity.py
From anywhere, reading the pages of a running site:
    python scripts/check_legal_identity.py --url https://express-print-saas.onrender.com
"""

import argparse
import sys
import urllib.request
from pathlib import Path

PAGES = ("impressum.html", "privacy.html", "avv.html", "policies.html", "contact.html")
# what an unfinished page shows: the marker of app/config.py, or the text used before it
MARKERS = ("TODO:", "[wird noch ergänzt]", "{{operator_")


def check_settings() -> list[str]:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from app.database import SessionLocal
    from app.services import operator_service

    with SessionLocal() as db:
        return operator_service.missing(operator_service.details(db))


def check_site(url: str) -> list[str]:
    problems = []
    for page in PAGES:
        with urllib.request.urlopen(f"{url.rstrip('/')}/{page}", timeout=90) as answer:
            text = answer.read().decode("utf-8")
        problems += [f"{page}: {marker}" for marker in MARKERS if marker in text]
        if "{{page_content}}" in text or 'id="page-content"></div>' in text:
            problems.append(f"{page}: no text in the page")
    return problems


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Checks that the operator's legal identity is complete.")
    parser.add_argument("--url", help="check the pages of this running site instead of the settings")
    url = parser.parse_args(arguments).url
    problems = check_site(url) if url else check_settings()
    if problems:
        print("NOT READY FOR CUSTOMERS - legal identity incomplete:")
        print("\n".join(f"  - {problem}" for problem in problems))
        return 1
    print("OK: the legal identity is complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
