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
