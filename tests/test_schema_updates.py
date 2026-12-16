"""The database update at startup must not get in the way of the version that is still running."""

import threading
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError

from app import schema_updates
from app.database import SessionLocal, engine
from app.models.order import Order
from app.models.tenant import Tenant


def _columns(table):
    with engine.begin() as connection:
        return set(connection.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :t"), {"t": table}).scalars())


@pytest.fixture
def quick_locks(monkeypatch):
    monkeypatch.setattr(schema_updates, "LOCK_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(schema_updates, "PAUSE_SECONDS", 0.1)


def test_up_to_date_database_needs_no_table_lock(quick_locks, monkeypatch):
    # A request of the old version is reading: any ALTER TABLE on these tables would fail here.
    monkeypatch.setattr(schema_updates, "ATTEMPTS", 1)
    with engine.connect() as reader:
        for table in schema_updates.COLUMNS:
            reader.execute(text(f"SELECT 1 FROM {table}"))
        schema_updates.apply()


def test_adds_what_is_missing_and_keeps_the_packed_rule(register):
    register()
    with SessionLocal() as db:
        tenant_id = db.query(Tenant.id).scalar()
        db.add_all([Order(tenant_id=tenant_id, status=status) for status in ("shipped", "new")])
        db.commit()
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE orders DROP COLUMN packed_at, DROP COLUMN buyer_username"))
        connection.execute(text("ALTER TABLE tenants DROP COLUMN label_paper, DROP COLUMN billing_city"))

    schema_updates.apply()

    assert {"packed_at", "buyer_username"} <= _columns("orders")
    assert {"label_paper", "billing_city"} <= _columns("tenants")
    with engine.begin() as connection:
        packed = dict(connection.execute(text("SELECT status, packed_at IS NOT NULL FROM orders")).tuples().all())
        assert packed == {"shipped": True, "new": False}
        assert connection.execute(text("SELECT label_paper FROM tenants")).scalar_one() == "100x150"
        assert connection.execute(text(
            "SELECT 1 FROM pg_indexes WHERE indexname = 'ix_orders_buyer_username'")).first()


def test_waits_for_a_request_that_holds_the_table(quick_locks):
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE orders DROP COLUMN ebay_payout"))
    reading = threading.Event()

    def request():
        with engine.connect() as connection:
            connection.execute(text("SELECT 1 FROM orders"))
            reading.set()
            time.sleep(1)

    thread = threading.Thread(target=request)
    thread.start()
    reading.wait()
    schema_updates.apply()
    thread.join()
    assert "ebay_payout" in _columns("orders")


def test_gives_up_after_the_last_attempt(quick_locks, monkeypatch):
    monkeypatch.setattr(schema_updates, "ATTEMPTS", 2)
    with engine.connect() as reader:
        reader.execute(text("SELECT 1 FROM orders"))
        with pytest.raises(OperationalError):
            schema_updates._run("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ebay_payout DECIMAL(10,2)")


def test_other_errors_are_not_repeated(monkeypatch):
    monkeypatch.setattr(schema_updates.time, "sleep", lambda seconds: pytest.fail("must not wait"))
    with pytest.raises(ProgrammingError):
        schema_updates._run("ALTER TABLE no_such_table ADD COLUMN x INTEGER")
