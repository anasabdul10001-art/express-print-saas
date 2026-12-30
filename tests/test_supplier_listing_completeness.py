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
    # Only Micro-USB is documented here; SD/microSD slots and OTG are not
    # ports, so no port count may be claimed.
    assert "Anzahl der Anschlüsse" not in out["specifics"]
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


# The YC-310 live test after PR #300: category 51082 was right, but the two
# required aspects stayed empty although the source documents SD/microSD TF
# and 64/128/256 GB, the title invented iPhone for a Micro-USB/Android
# reader, and Anzahl der Anschlüsse claimed 4 (USB + Micro-USB are 2 ports;
# the SD/microSD slots and OTG are not ports).
YC310_SOURCE = {
    "title": "YC-310 OTG Kartenleser USB Micro-USB SD microSD TF Speicherkarte Android Handy schwarz",
    "text": ("OTG card reader with USB and Micro-USB plug for Android phones. "
             "Supports SD and microSD TF memory cards, supported card capacities "
             "64 GB, 128 GB, 256 GB. Colour black, model YC-310."),
    "specifics": [{"name": "Modell", "value": "YC-310"}, {"name": "Farbe", "value": "Schwarz"}],
    "source_url": "https://arabic.alibaba.com/product-detail/x.html",
}
YC310_ASPECTS = [
    {"name": "Unterstützte Speicherkarte(n)", "required": True, "recommended": False},
    {"name": "Unterstützte Speicherkartenkapazitäten", "required": True, "recommended": False},
    {"name": "Anzahl der Anschlüsse", "required": False, "recommended": True},
    {"name": "Marke", "required": True, "recommended": False},
]


def _yc310_draft():
    return {"title": "OTG Kartenleser Micro USB SD microSD Adapter Speicherkarte Handy iPhone",
            "description": ("Kompakter Kartenleser für unterwegs.\nEigenschaften:\n"
                            "- Micro-USB und USB Anschluss\n- SD und microSD Kartenfächer\n"
                            "- Für Android Handys\n- Farbe Schwarz\n"
                            "Lieferumfang:\n- 1x Kartenleser"),
            "specifics": {"Marke": "Markenlos", "Produktart": "Kartenleser",
                          "Anzahl der Anschlüsse": "4", "Markenkompatibilität": "Android, Apple iPhone"},
            "category_query": "Speicherkartenleser", "missing": []}


def test_yc310_required_aspects_filled_and_nothing_invented():
    out = svc.enrich_listing(_yc310_draft(), YC310_SOURCE)
    assert svc.fill_category_aspects(out, YC310_SOURCE, YC310_ASPECTS) == []
    assert out["specifics"]["Unterstützte Speicherkarte(n)"] == "SD, microSD"
    assert out["specifics"]["Unterstützte Speicherkartenkapazitäten"] == "64 GB, 128 GB, 256 GB"
    assert "iPhone" not in out["title"]
    assert 70 <= len(out["title"]) <= 80
    assert out["specifics"]["Anzahl der Anschlüsse"] == "2"
    assert "iPhone" not in out["specifics"].get("Markenkompatibilität", "")
    for capacity in ("64 GB", "128 GB", "256 GB"):
        assert capacity in out["description"]


def test_yc310_defects_name_invented_iphone_count_and_capacities():
    defects = svc.listing_defects(_yc310_draft(), YC310_SOURCE,
                                  ["Unterstützte Speicherkarte(n)",
                                   "Unterstützte Speicherkartenkapazitäten"])
    blob = " ".join(defects)
    assert "iPhone" in blob and "Anzahl der Anschlüsse" in blob
    assert "64 GB" in blob and "Unterstützte Speicherkarte(n)" in blob


def test_yc310_repair_round_fills_required_aspects(monkeypatch):
    calls = []

    def fake_post(url, headers=None, timeout=None, json=None):
        calls.append(json)
        system = json["messages"][0]["content"]
        assert "für iPhone" not in system  # no Apple wording for a Micro-USB product
        return _draft("OTG Kartenleser Micro USB SD microSD Adapter Speicherkarte Handy Android PC",
                      description=("Kartenleser für Android Handys.\nEigenschaften:\n"
                                   "- Unterstützte Speicherkartenkapazitäten: 64 GB, 128 GB, 256 GB\n"
                                   "- SD und microSD\n- USB und Micro-USB\n- Schwarz\n"
                                   "Lieferumfang:\n- 1x Kartenleser"),
                      specifics={"Marke": "Markenlos", "Produktart": "Kartenleser",
                                 "Anzahl der Anschlüsse": "2"})

    monkeypatch.setattr(svc.invoice_ai_service, "providers", lambda: [_provider("Groq")])
    monkeypatch.setattr(svc.httpx, "post", fake_post)
    written = svc.enrich_listing(_yc310_draft(), YC310_SOURCE)
    # Deterministic fill already covers both required aspects: no AI round.
    out = svc.repair_for_required_aspects(written, YC310_SOURCE, "de", [], YC310_ASPECTS)
    assert calls == []
    assert out["specifics"]["Unterstützte Speicherkartenkapazitäten"] == "64 GB, 128 GB, 256 GB"


# The live retest after PR #301: everything held except the capacities.
# The Arabic Alibaba page words them in Arabic / as a list / in a structured
# specific, and the specifics stood last in the source text, so the cut for
# the AI dropped them. eBay also asks "Maximale unterstützte
# Speicherkartenkapazität" (the maximum alone) beside the plural aspect.
ARABIC_CAPACITY_SOURCES = [
    {"title": "قارئ كروت OTG", "specifics": [],
     "text": "يدعم بطاقات ذاكرة SD وmicroSD بسعة 64 جيجابايت و128 جيجابايت و256 جيجابايت"},
    {"title": "قارئ كروت OTG", "text": "",
     "specifics": [{"name": "سعة بطاقة الذاكرة المدعومة", "value": "64GB/128GB/256GB"}]},
    {"title": "OTG card reader", "specifics": [],
     "text": "Supports SD and microSD memory cards up to 64/128/256 GB"},
    {"title": "قارئ كروت", "text": "الحد الأقصى لسعة بطاقة الذاكرة: ٢٥٦ جيجابايت",
     "specifics": []},
    {"title": "قارئ كروت", "text": "",
     "specifics": [{"name": "الحد الأقصى لسعة بطاقة الذاكرة", "value": "256"}]},
]


def test_capacities_in_arabic_and_list_wording_are_documented():
    expected = [["64 GB", "128 GB", "256 GB"]] * 3 + [["256 GB"]] * 2
    for source, want in zip(ARABIC_CAPACITY_SOURCES, expected):
        assert svc.supported_capacities(source) == want


def test_phone_storage_is_not_a_card_capacity():
    source = {"title": "Adapter", "specifics": [],
              "text": "Kompatibel mit iPhone 15 128 GB und Galaxy S24 256 GB"}
    assert svc.supported_capacities(source) == []
    source["text"] = "Supports iPhone 15 with 128 GB storage"
    assert svc.supported_capacities(source) == []


def test_arabic_capacities_fill_required_aspects_and_description():
    source = {**YC310_SOURCE, "text": ARABIC_CAPACITY_SOURCES[0]["text"],
              "specifics": [{"name": "النموذج", "value": "YC-310"}]}
    out = svc.enrich_listing(_yc310_draft(), source)
    aspects = YC310_ASPECTS + [{"name": "Maximale unterstützte Speicherkartenkapazität",
                                "required": True, "recommended": False}]
    assert svc.fill_category_aspects(out, source, aspects) == []
    assert out["specifics"]["Unterstützte Speicherkartenkapazitäten"] == "64 GB, 128 GB, 256 GB"
    assert out["specifics"]["Maximale unterstützte Speicherkartenkapazität"] == "256 GB"
    for capacity in ("64 GB", "128 GB", "256 GB"):
        assert capacity in out["description"]


def test_capacities_reach_the_ai_before_the_source_cut(monkeypatch):
    calls = []

    def fake_post(url, headers=None, timeout=None, json=None):
        calls.append(json)
        return _draft("OTG Kartenleser Micro USB SD microSD Adapter Speicherkarte Handy Android PC")

    monkeypatch.setattr(svc.invoice_ai_service, "providers", lambda: [_provider("Groq")])
    monkeypatch.setattr(svc.httpx, "post", fake_post)
    source = {**YC310_SOURCE, "text": "x" * 5000 + " " + ARABIC_CAPACITY_SOURCES[0]["text"]}
    svc.write_listing(source, "de", [])
    sent = calls[0]["messages"][1]["content"][0]["text"]
    assert "64 GB, 128 GB, 256 GB" in sent


def test_alibaba_detail_attributes_and_description_are_read():
    from app.services import page_details
    page = ('{"productBasicProperties":[{"attrName":"Modell","attrValue":"YC-310"}],'
            '"productAttributes":[{"attrName":"سعة بطاقة الذاكرة المدعومة","attrValue":"64GB/128GB/256GB"}],'
            '"detailDescription":"<p>يدعم بطاقات SD وmicroSD بسعة حتى 256 جيجابايت</p>"}')
    found = page_details.from_alibaba(page)
    assert {"name": "سعة بطاقة الذاكرة المدعومة", "value": "64GB/128GB/256GB"} in found["specifics"]
    assert "256" in found["description"]
    source = {**YC310_SOURCE, "specifics": found["specifics"], "description": found["description"]}
    assert svc.supported_capacities(source) == ["64 GB", "128 GB", "256 GB"]


def test_card_reader_without_documented_capacities_names_the_gap_once():
    source = {**YC310_SOURCE, "text": YC310_SOURCE["text"].split(", supported")[0] + "."}
    out = svc.enrich_listing(_yc310_draft(), source)
    notes = [m for m in out["missing"] if "Speicherkartenkapazitäten" in m]
    assert len(notes) == 1 and "selbst ergänzen" in notes[0]
    assert "Unterstützte Speicherkartenkapazitäten" not in out["specifics"]


# PR #303 live re-test regression: title came back 66 characters, category
# 96991 Speicherkarten (the cards themselves) beat 51082 Speicherkartenleser,
# and the missing-items warning showed twice. All three must be deterministic.
def test_66_char_title_is_lengthened_to_70_80():
    title = "OTG USB Kartenleser Micro USB SD microSD Adapter für Android Handy"
    assert len(title) == 66
    written = {"title": title, "description": "x" * 250,
               "specifics": {"Produktart": "Kartenleser", "Farbe": "Schwarz"}, "missing": []}
    out = svc.enrich_listing(written, YC310_SOURCE)
    assert 70 <= len(out["title"]) <= 80
    assert "iPhone" not in out["title"]


def test_overlong_title_is_trimmed_to_80():
    written = {"title": "OTG Kartenleser " + "Speicherkarte " * 8,
               "description": "x" * 250, "specifics": {}, "missing": []}
    out = svc.enrich_listing(written, YC310_SOURCE)
    assert len(out["title"]) <= 80


def test_reader_category_beats_medium_category():
    cats = [{"id": "96991", "name": "Computer > Speicherkarten"},
            {"id": "51082", "name": "Computer > Speicherkartenleser & Adapter"}]
    ranked = svc.rank_categories(
        cats, "OTG Kartenleser Micro USB SD microSD Speicherkarte Android Handy")
    assert ranked[0]["id"] == "51082"
    # Deterministic regardless of eBay's suggestion order.
    assert svc.rank_categories(cats[::-1],
        "OTG Kartenleser Micro USB SD microSD Speicherkarte")[0]["id"] == "51082"


def test_missing_warning_shown_once_in_frontend():
    from pathlib import Path
    html = Path("frontend/app/new-listing.html").read_text(encoding="utf-8")
    assert "Noch zu ergänzen, bevor eingestellt wird" not in html
