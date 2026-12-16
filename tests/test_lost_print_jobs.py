"""A print job that was given out but never reached the printer is given out again - and one that may
have been printed never is."""
import pytest
from sqlalchemy import text

from app.database import engine
from app.services import agent_idle_cache

PDF = b"%PDF-1.4 label"


@pytest.fixture(autouse=True)
def _fresh_cache():
    agent_idle_cache.forget()


def _sql(statement):
    with engine.begin() as conn:
        result = conn.execute(text(statement))
        return [tuple(row) for row in result] if result.returns_rows else None


@pytest.fixture
def shop(client, register):
    """One order with an uploaded label, waiting for the print program."""
    headers, _ = register()
    product = client.post("/products", headers=headers, json={
        "sku": "LOST", "title": "Adapter", "selling_price": 5, "purchase_price": 1, "stock_quantity": 9}).json()
    agent = client.post("/print-agents", headers=headers, json={"name": "Drucker"}).json()
    order = client.post("/orders", headers=headers, json={"items": [{"product_id": product["id"], "quantity": 1}]}).json()

    class Shop:
        order_id = order["id"]
        agent_id = agent["id"]
        auth = {"Authorization": f"Bearer {agent['api_key']}"}

        def queue(self):
            r = client.post(f"/print-jobs/order/{order['id']}/upload-label", headers=headers,
                            files={"file": ("l.pdf", PDF, "application/pdf")})
            assert r.status_code == 201, r.text
            return r.json()["id"]

        def poll(self):
            r = client.get(f"/print-agents/{self.agent_id}/next-job", headers=self.auth)
            return r.json()["id"] if r.status_code == 200 else r.status_code

        def check(self, agent_id=None, auth=None):
            return client.get(f"/print-agents/{agent_id or self.agent_id}/check", headers=auth or self.auth).status_code

        def later(self, seconds=61):
            _sql(f"UPDATE print_jobs SET taken_at = taken_at - interval '{seconds} seconds'")

    return Shop()


def test_checking_the_connection_never_takes_a_job(shop):
    job = shop.queue()
    assert shop.check() == 200
    assert shop.poll() == job


def test_the_check_refuses_wrong_credentials(shop):
    assert shop.check(auth={"Authorization": "Bearer wrong"}) == 401
    assert shop.check(agent_id="00000000-0000-0000-0000-000000000000") == 403
    _sql("UPDATE print_agents SET status = 'disabled'")
    assert shop.check() == 403


def test_a_job_that_never_reached_the_printer_comes_back(shop):
    """The settings window up to version 1.2.1 took the job and dropped it."""
    job = shop.queue()
    assert shop.poll() == job
    assert shop.poll() == 204 and shop.poll() == 204  # too early to tell, and "nothing" is not remembered
    shop.later()
    assert shop.poll() == job


def test_a_job_whose_label_was_loaded_is_never_given_out_again(client, shop):
    job = shop.queue()
    assert shop.poll() == job
    assert client.get(f"/print-jobs/{job}/label").content == PDF
    shop.later()
    assert shop.poll() == 204  # the report may be missing, but it may be on paper


def test_a_finished_job_is_not_given_out_again(client, shop):
    job = shop.queue()
    shop.poll()
    client.patch(f"/print-jobs/{job}/status", headers=shop.auth, json={"status": "printed"})
    shop.later()
    assert shop.poll() == 204


def test_printing_by_hand_in_the_meantime_prints_once(client, shop):
    lost = shop.queue()
    assert shop.poll() == lost
    second = shop.queue()  # the seller did not want to wait
    assert shop.poll() == second
    client.get(f"/print-jobs/{second}/label")
    shop.later()
    assert shop.poll() == 204
    assert _sql(f"SELECT status FROM print_jobs WHERE id = '{lost}'") == [("failed",)]


@pytest.mark.parametrize("change", [
    "UPDATE orders SET status = 'shipped'",
    "UPDATE orders SET status = 'canceled'",
    "UPDATE orders SET ebay_payment_status = 'FULLY_REFUNDED'",
])
def test_a_lost_job_of_a_finished_order_stays_unprinted(shop, change):
    shop.queue()
    shop.poll()
    shop.later()
    _sql(change)
    assert shop.poll() == 204


@pytest.mark.parametrize("change", [
    "UPDATE print_jobs SET taken_at = now() - interval '49 hours'",
    "UPDATE print_jobs SET taken_at = NULL",  # given out before this was recorded
])
def test_old_jobs_do_not_suddenly_print(shop, change):
    shop.queue()
    shop.poll()
    _sql(change)
    assert shop.poll() == 204
