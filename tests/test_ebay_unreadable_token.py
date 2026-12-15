"""An eBay token stored with another encryption key: that account is marked for
reconnecting, the others keep syncing - and a wrong key marks nobody."""

import logging
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet

from app.core.crypto import encrypt_token
from app.database import SessionLocal
from app.models.ebay_account import EbayAccount
from app.services import auto_sync, ebay_oauth_service

NOW = datetime.now(timezone.utc)


def _foreign(value="token"):
    return Fernet(Fernet.generate_key()).encrypt(value.encode()).decode()


def _add(tenant_id, name, encrypt, access_valid=True):
    with SessionLocal() as db:
        account = EbayAccount(
            tenant_id=tenant_id, ebay_user_id=name, environment="PRODUCTION", status="CONNECTED",
            access_token_encrypted=encrypt("access-" + name), refresh_token_encrypted=encrypt("refresh-" + name),
            access_token_expires_at=NOW + timedelta(hours=1 if access_valid else -1))
        db.add(account)
        db.commit()
        return account.id


def _status(account_id):
    with SessionLocal() as db:
        return db.get(EbayAccount, account_id).status


def _token(account_id):
    with SessionLocal() as db:
        return ebay_oauth_service.get_valid_access_token(db.get(EbayAccount, account_id), db)


@pytest.fixture
def tenant_id(register):
    from app.models.user import User
    register()
    with SessionLocal() as db:
        return db.query(User).first().tenant_id


@pytest.mark.parametrize("access_valid", [True, False])
def test_unreadable_account_is_marked_for_reconnecting(tenant_id, access_valid):
    good = _add(tenant_id, "good", encrypt_token)
    bad = _add(tenant_id, "bad", _foreign, access_valid)
    with pytest.raises(ValueError, match="ebay_token_unreadable_reconnect_required"):
        _token(bad)
    assert _status(bad) == "ERROR"
    assert _status(good) == "CONNECTED" and _token(good) == "access-good"


def test_wrong_encryption_key_marks_nobody(tenant_id):
    accounts = [_add(tenant_id, name, _foreign) for name in ("one", "two")]
    for account_id in accounts:
        with pytest.raises(ValueError, match="ebay_token_unreadable_check_encryption_key"):
            _token(account_id)
    assert [_status(a) for a in accounts] == ["CONNECTED", "CONNECTED"]


def test_auto_sync_tries_the_unreadable_account_only_once(tenant_id, monkeypatch, caplog):
    good = _add(tenant_id, "good", encrypt_token)
    bad = _add(tenant_id, "bad", _foreign)
    tried = []

    def fake_sync(account, tenant, db):
        tried.append(account.id)
        ebay_oauth_service.get_valid_access_token(account, db)
        return {"created": 0}

    monkeypatch.setattr(auto_sync.ebay_order_service, "sync_orders", fake_sync)
    with caplog.at_level(logging.WARNING, logger="auto_sync"):
        assert auto_sync.run_once() == 1
        assert auto_sync.run_once() == 1
    assert tried.count(good) == 2 and tried.count(bad) == 1
    assert caplog.text.count("ebay_token_unreadable_reconnect_required") == 1
