"""Many market searches at once must not slow down or stop the rest of the site."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app.database import engine
from app.routers import market_research as router
from app.services import ebay_browse_service as svc


def _search(client, headers, word="kabel"):
    return client.get("/market-research/search", params={"q": word}, headers=headers)


def test_only_a_few_searches_run_at_once_and_the_others_wait(client, register):
    headers, _ = register()
    lock, running, most = threading.Lock(), [0], [0]

    def slow(*args, **kwargs):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.1)
        with lock:
            running[0] -= 1
        return []

    with patch.object(router, "search_active_listings", slow), ThreadPoolExecutor(10) as pool:
        answers = list(pool.map(lambda n: _search(client, headers, f"w{n}"), range(10)))
    assert [a.status_code for a in answers] == [200] * 10
    assert most[0] == router.SEARCHES_AT_ONCE


def test_a_search_holds_no_database_connection_while_ebay_answers(client, register):
    headers, _ = register()
    seen = []

    def looks(*args, **kwargs):
        seen.append(engine.pool.checkedout())
        return []

    before = engine.pool.checkedout()
    with patch.object(router, "search_active_listings", looks):
        assert _search(client, headers).status_code == 200
    assert seen == [before]


def test_a_full_queue_answers_at_once_with_a_clear_message(client, register):
    headers, _ = register()
    taken = router.SEARCHES_AT_ONCE + router.SEARCHES_IN_LINE
    for _ in range(taken):
        assert router._admitted.acquire(blocking=False)
    try:
        refused = _search(client, headers)
    finally:
        for _ in range(taken):
            router._admitted.release()
    assert refused.status_code == 503 and refused.json()["detail"] == router.BUSY_DETAIL


def test_a_failed_search_gives_its_place_back(client, register):
    headers, _ = register()

    def broken(*args, **kwargs):
        raise ValueError("ebay down")

    with patch.object(router, "search_active_listings", broken):
        for _ in range(router.SEARCHES_AT_ONCE + router.SEARCHES_IN_LINE + 1):
            assert _search(client, headers).status_code == 502
    with patch.object(router, "search_active_listings", return_value=[]):
        assert _search(client, headers).status_code == 200


def test_every_ebay_read_uses_the_same_tls_settings():
    used = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"itemSummaries": [{"itemId": str(n), "seller": {}} for n in range(5)]}

    def fake_get(url, headers=None, params=None, timeout=None, verify=None):
        used.append(verify)
        return _Resp()

    with patch.object(svc, "_get_app_token", return_value="t"), patch.object(svc.httpx, "get", fake_get):
        svc.search_active_listings("x")
    assert len(used) == 6 and all(v is svc._tls for v in used)
