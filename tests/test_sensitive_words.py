import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.services import supplier_listing_service as s

SCRIPT = Path(__file__).resolve().parent.parent / "frontend" / "app" / "sensitive-words.js"
DENIAL = "Kompatibles Zubehör, kein Original-Apple-Produkt."


def found(title="", description="", specifics=""):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    texts = {"Titel": title, "Beschreibung": description, "Artikelmerkmale": specifics}
    code = f"console.log(JSON.stringify(require({json.dumps(str(SCRIPT))}).find({json.dumps(texts)})))"
    out = subprocess.run([node, "-e", code], capture_output=True, check=True, timeout=60).stdout
    return {f["word"]: f for f in json.loads(out.decode("utf-8"))}


def test_lightning_and_apple_are_reported_with_their_place():
    hits = found("Apple Lightning Kabel", "Schnelles Laden", "Marke: Markenlos")
    assert set(hits) == {"Apple", "Lightning"} and hits["Lightning"]["serious"]
    assert hits["Apple"]["places"] == ["Titel"] and "8-Pin" in hits["Lightning"]["advice"]


def test_what_the_item_fits_is_no_problem():
    assert found("USB C Adapter für Samsung iPhone 15 16", f"Kabel für iPhone.\n{DENIAL}", "Marke: Markenlos") == {}
    assert found("Cable compatible with iPhone", s.WORDS["en"]["apple"], "Brand: Unbranded") == {}
    for words in s.WORDS.values():
        assert found("", words["apple"]) == {}


def test_a_brand_without_fuer_is_reported_but_parts_of_words_are_not():
    assert set(found("Samsung Ladegerät", "", "Marke: JBL")) == {"Samsung", "JBL"}
    assert found("Blitzlightningkabel Ananasapple Pixel Loop") == {}


def test_apple_brand_next_to_the_denial_is_a_contradiction():
    hits = found("USB-C Kabel", DENIAL, "Marke: Apple")
    assert hits["Apple"]["serious"] and "Widerspruch" in hits["Apple"]["advice"]


def prompt_for(monkeypatch, source):
    sent = []

    class Answer:
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: {"choices": [{"message": {"content": json.dumps(
            {"title": "USB-C Kabel", "description": "Eine Beschreibung, lang genug.", "specifics": {}})}}]})
    monkeypatch.setattr(s.invoice_ai_service, "providers", lambda: [
        {"name": "Test", "url": "https://ai.example", "key": "k", "model": "m", "extra": {}}])
    monkeypatch.setattr(s.httpx, "post", lambda url, **kw: sent.append(kw["json"]["messages"][0]["content"]) or Answer())
    s.write_listing({"title": "Kabel", "text": "", **source}, "de", [])
    return sent[0]


def test_only_a_real_apple_product_is_not_called_an_accessory(monkeypatch):
    apple = [{"name": "Marke", "value": "Apple"}]
    original = prompt_for(monkeypatch, {"specifics": apple, "source_url": "https://www.kaufland.de/product/1/"})
    assert DENIAL not in original and "Original von Apple" in original
    for source in ({}, {"specifics": [{"name": "Marke", "value": "für Apple"}], "source_url": "https://www.kaufland.de/product/1/"},
                   {"specifics": apple, "source_url": "https://www.alibaba.com/product-detail/x_1.html"}):
        assert DENIAL in prompt_for(monkeypatch, source)
