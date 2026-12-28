"""Watched-product Verlauf is a neat list, one day per row (29.12.2026).

Petar: «هون بدي تطلع قائمة مرتبة تحت بعض لكل منتج عم نراقبه» — the history
under each monitored product must stack one below another with aligned
columns (Tag | Verkauft | Gesamt | Preis), not run inline side by side.
Both watch views (single products and a watched seller's products) share
the pattern.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ITEM = (ROOT / "frontend" / "app" / "item-watch.js").read_text(encoding="utf-8")
SELLER = (ROOT / "frontend" / "app" / "seller-watch.js").read_text(encoding="utf-8")
PAGE = (ROOT / "frontend" / "app" / "market-research.html").read_text(encoding="utf-8")


def _history_list(js):
    start = js.index("function historyList(hist)")
    return js[start:js.index("function historyRow", start)]


def test_history_is_a_list_not_inline_spans():
    for js in (ITEM, SELLER):
        assert "inline-block me-4" not in js
        body = _history_list(js)
        # One table row per day, inside a scrollable wrapper so narrow
        # screens never break the parent table.
        assert '<div class="overflow-x-auto">' in body
        assert "hist.map(" in body
        assert '<tr class="border-b border-slate-100">' in body


def test_history_columns_are_aligned_and_labelled():
    for js in (ITEM, SELLER):
        body = _history_list(js)
        for key in ("watch.colDay", "watch.colSold", "watch.colTotal",
                    "market.colPrice"):
            assert f'tx("{key}"' in body
        assert "day(h.day)" in body
        assert "num(h.sold_total)" in body
        assert "eur(h.price)" in body
        # Sold > 0 stays green, 0 stays slate.
        assert 'h.sold ? "text-emerald-600" : "text-slate-500"' in body


def test_baseline_day_shows_start():
    assert 'h.is_baseline ? esc(tx("watch.start", "Start"))' in _history_list(ITEM)
    # The seller listing-days API has no is_baseline flag; its oldest row
    # is the one without a sold delta.
    assert "index === hist.length - 1" in _history_list(SELLER)


def test_loading_and_empty_states_kept():
    assert 't("market.loadingHistory")' in ITEM
    assert 'tx("watch.noDays"' in ITEM
    assert 't("market.loadingHistory")' in SELLER


def test_script_cache_versions_bumped():
    assert '<script src="item-watch.js?v=3"></script>' in PAGE
    assert '<script src="seller-watch.js?v=5"></script>' in PAGE
