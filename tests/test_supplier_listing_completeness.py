import json
from app.services import supplier_listing_service as svc

SOURCE = {"title": "USB C to 3.5mm adapter", "text": "DAC chip",
          "specifics": [{"name": "Farbe", "value": "Schwarz"}, {"name": "Anschluss", "value": "USB-C"}]}

def test_parse_keeps_missing_list():
    answer = json.dumps({"title": "USB C auf 3,5mm Klinke Adapter DAC AUX Kopfhörer Audio für iPhone 17",
                         "description": "x" * 250, "specifics": {"Marke": "Markenlos"},
                         "category_query": "USB C Adapter", "missing": ["Kabellänge"]})
    assert svc._parse(answer)["missing"] == ["Kabellänge"]

def test_enrich_merges_page_specifics_and_defaults():
    written = {"title": "T" * 70, "description": "x" * 250, "specifics": {"Produktart": "Adapter"}, "missing": []}
    out = svc.enrich_listing(written, SOURCE)
    assert out["specifics"]["Farbe"] == "Schwarz"
    assert out["specifics"]["Anschluss"] == "USB-C"
    assert out["specifics"]["Marke"] and out["specifics"]["Herstellernummer"]
    assert out["missing"] == []

def test_enrich_names_what_is_still_unknown():
    written = {"title": "Kurz", "description": "kurz", "specifics": {}, "missing": ["Kompatibilität"]}
    out = svc.enrich_listing(written, {"title": "x", "text": "", "specifics": []})
    assert "Kompatibilität" in out["missing"] and len(out["missing"]) >= 3

import httpx
import pytest

ARABIC_SOURCE = {
    "title": "محول سماعات USB C إلى 3.5 مم DAC AUX لهاتف ايفون",
    "text": "محول صوت DAC كابل سماعات",
    "specifics": [{"name": "اللون", "value": "أسود"}, {"name": "المادة", "value": "نايلون"},
                  {"name": "شيء مجهول", "value": "قيمة عربية"}],
    "source_url": "https://arabic.alibaba.com/product-detail/x.html",
}


def _provider(name):
    return {"name": name, "url": "https://example.test/v1", "key": "k", "model": "m",
            "max_images": 3, "extra": {}}


def _answer():
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
        "title": "USB C auf 3,5mm Klinke Adapter DAC AUX Kopfhörer Audio für iPhone 17 Pro Max",
        "description": "Deutsche Beschreibung. " * 15,
        "specifics": {"Marke": "Markenlos", "Produktart": "Adapter"},
        "category_query": "USB C Adapter", "missing": []})}}]},
        request=httpx.Request("POST", "https://example.test/v1"))


def _status(code):
    return httpx.Response(code, json={"error": {"code": "rate_limit_exceeded"}},
                          request=httpx.Request("POST", "https://example.test/v1"))


def test_groq_413_retries_with_smaller_request(monkeypatch):
    calls = []

    def fake_post(url, headers=None, timeout=None, json=None):
        calls.append(json)
        return _status(413) if len(calls) == 1 else _answer()

    monkeypatch.setattr(svc.invoice_ai_service, "providers", lambda: [_provider("Groq")])
    monkeypatch.setattr(svc.httpx, "post", fake_post)
    out = svc.write_listing(ARABIC_SOURCE, "de", [b"x" * 100] * 3)
    assert out["provider"] == "Groq"
    assert len(calls) == 2
    assert calls[1]["max_tokens"] < calls[0]["max_tokens"]


def test_all_providers_fail_then_german_fallback_without_arabic(monkeypatch):
    monkeypatch.setattr(svc.invoice_ai_service, "providers",
                        lambda: [_provider("Groq"), _provider("OpenRouter")])
    monkeypatch.setattr(svc.httpx, "post", lambda *a, **k: _status(413))
    with pytest.raises(ValueError) as exc:
        svc.write_listing(ARABIC_SOURCE, "de", [])
    assert "Groq: HTTP 413" in str(exc.value) and "OpenRouter: HTTP 413" in str(exc.value)
    out = svc.enrich_listing(svc.basic_listing(ARABIC_SOURCE), ARABIC_SOURCE)
    blob = out["title"] + out["description"] + " ".join(out["specifics"].keys()) \
        + " ".join(out["specifics"].values())
    assert not svc.ARABIC.search(blob)
    assert "USB-C" in out["title"] and "Adapter" in out["title"]
    assert out["specifics"]["Farbe"] == "Schwarz"
    assert out["specifics"]["Marke"] == "Markenlos"


def test_parse_rejects_source_language_answer():
    answer = json.dumps({"title": "محول سماعات يو اس بي", "description": "وصف عربي طويل " * 5,
                         "specifics": {}, "category_query": "x", "missing": []})
    with pytest.raises(ValueError):
        svc._parse(answer)


def test_enrich_drops_arabic_page_specifics():
    written = {"title": "T" * 70, "description": "x" * 250, "specifics": {}, "missing": []}
    out = svc.enrich_listing(written, ARABIC_SOURCE)
    assert out["specifics"]["Farbe"] == "Schwarz"
    assert not svc.ARABIC.search(" ".join(out["specifics"].keys()) + " ".join(out["specifics"].values()))


CARD_READER_SOURCE = {
    "title": "قارئ كروت OTG مايكرو يو اس بي SD microSD لهاتف اندرويد Speicherkarte Handy",
    "text": "OTG card reader micro usb SD microSD Speicherkarte Handy Android schwarz",
    "specifics": [{"name": "اللون", "value": "أسود"}],
    "source_url": "https://arabic.alibaba.com/product-detail/x.html",
}


def _draft(title, description="Deutsche Beschreibung mit Nutzen und Eigenschaften. " * 6, specifics=None):
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({
        "title": title, "description": description,
        "specifics": specifics or {"Marke": "Markenlos", "Produktart": "Kartenleser"},
        "category_query": "Speicherkartenleser", "missing": []})}}]},
        request=httpx.Request("POST", "https://example.test/v1"))


def test_short_title_and_placeholders_are_sent_back_for_repair(monkeypatch):
    calls = []
    bad = _draft("OTG USB 2.0 Kartenleser SD und Micro SD Adapter für Android",
                 description="Beschreibung. " * 10 + "Kompatibel mit: [BITTE PRÜFEN: Liste]",
                 specifics={"Farbe": "[BITTE PRÜFEN]"})
    good = _draft("OTG Kartenleser Micro USB SD microSD Adapter Speicherkarte Handy Android PC")
    monkeypatch.setattr(svc.invoice_ai_service, "providers", lambda: [_provider("Groq")])

    def fake_post(url, headers=None, timeout=None, json=None):
        calls.append(json)
        return bad if len(calls) == 1 else good

    monkeypatch.setattr(svc.httpx, "post", fake_post)
    out = svc.write_listing(CARD_READER_SOURCE, "de", [])
    assert len(calls) == 2
    feedback = calls[1]["messages"][1]["content"][0]["text"]
    assert "59 Zeichen" in feedback and "Platzhalter" in feedback
    assert 70 <= len(out["title"]) <= 80
    assert not svc.PLACEHOLDER.search(out["title"] + out["description"])


def test_enrich_strips_placeholders_and_derives_aspects():
    written = {"title": "OTG USB 2.0 Kartenleser SD und Micro SD Adapter für Android",
               "description": "Nutzen. " * 30 + "\nKompatibel mit: [BITTE PRÜFEN: Liste]\n"
                              "Lieferumfang:\n- 1x Kartenleser",
               "specifics": {"Farbe": "[BITTE PRÜFEN]", "Produktart": "Kartenleser"},
               "missing": ["Kabellänge", "Farbe"]}
    out = svc.enrich_listing(written, CARD_READER_SOURCE)
    blob = out["title"] + out["description"] + " ".join(out["specifics"].values())
    assert not svc.PLACEHOLDER.search(blob)
    assert out["specifics"]["Farbe"] == "Schwarz"
    assert "Micro USB" in out["specifics"]["Konnektivität"]
    assert out["specifics"]["Anzahl der Anschlüsse"]
    assert out["specifics"]["Inbegriffene Artikel"] == "1x Kartenleser"
    assert "Android" in out["specifics"]["Markenkompatibilität"]
    assert "Kabellänge" not in out["specifics"]  # no cable: never invented
    assert not any("Kabellänge" in m or m == "Farbe" for m in out["missing"])
    assert 70 <= len(out["title"]) <= 80


def test_card_reader_category_beats_generic_cable_category():
    cats = [{"id": "123422", "name": "Handy & Kommunikation > Kabel & Adapter"},
            {"id": "51082", "name": "Computer > Speicherkartenleser & Adapter"}]
    ranked = svc.rank_categories(cats, "OTG Kartenleser Micro USB SD microSD Speicherkarte")
    assert ranked[0]["id"] == "51082"
