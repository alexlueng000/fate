"""Run with pytest, httpx and fakeredis[lua]. No external services."""
import re
from unittest.mock import AsyncMock

import pytest
import fakeredis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.routers import users
from app.services import web_verification as verify
from app.models.password_reset import PasswordResetCode

EMAIL = "person@example.com"
PASSWORD = "a long phrase for testing"


@pytest.fixture
def site(monkeypatch):
    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(verify, "store", lambda: redis)
    monkeypatch.setattr(users.settings, "google_client_id", "web-client")
    mail = AsyncMock(return_value=True)
    monkeypatch.setattr(verify.email_service, "send_email", mail)
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    users.User.__table__.create(engine)
    PasswordResetCode.__table__.create(engine)
    app = FastAPI()
    app.include_router(users.router)

    def session():
        with Session(engine) as db:
            yield db
            db.commit()

    app.dependency_overrides[users.get_db_tx] = session
    app.dependency_overrides[users.get_db] = session
    with TestClient(app, base_url="http://testserver/auth/web/") as client:
        yield client, engine, mail, redis
    engine.dispose()


def send(site, purpose):
    client, _, mail, _ = site
    response = client.post("send-code", json={"email": EMAIL, "purpose": purpose})
    assert response.status_code == 200, response.text
    return re.search(r"[0-9]{6}", mail.call_args.args[-1])[0]


def test_verified_registration_and_replay(site):
    client, _, _, _ = site
    payload = dict(email=EMAIL, password=PASSWORD)
    assert client.post("register", json=payload).status_code == 422
    code = send(site, "register")
    assert client.post("register", json=dict(payload, password="short", code=code)).status_code == 422
    result = client.post("register", json=dict(payload, code=code))
    assert result.status_code == 200, result.text
    assert result.json()["access_token"]
    assert client.post("register", json=dict(payload, code=code)).status_code == 400
    assert client.post("login", json=payload).json()["user"]["id"] == result.json()["user"]["id"]


def test_legacy_login_and_limit(site):
    client, engine, _, _ = site
    with Session(engine) as db:
        db.add(users.User(email=EMAIL, password_hash=users.hash_password("oldpass")))
        db.commit()
    payload = dict(email=EMAIL, password="oldpass")
    assert client.post("login", json=payload).json()["detail"] == "verify_email"
    code = send(site, "login")
    assert client.post("send-code", json=dict(email=EMAIL, purpose="login")).status_code == 429
    assert client.post("register", json=dict(email=EMAIL, password=PASSWORD, code=code)).status_code == 400
    assert client.post("login", json=dict(payload, code=code)).status_code == 200
    assert client.post("login", json=payload).status_code == 200


def test_five_errors_invalidate_challenge(site):
    client, _, _, _ = site
    code = send(site, "register")
    bad = "000000" if code != "000000" else "111111"
    for attempt in [bad] * 5 + [code]:
        assert client.post("register", json=dict(email=EMAIL, password=PASSWORD, code=attempt)).status_code == 400


def test_google_new_user_and_nonce(site, monkeypatch):
    client, _, _, _ = site
    nonce = client.get("google/config").json()["nonce"]
    payload = dict(nonce=nonce, credential="test")
    claims = dict(nonce=nonce, sub="123456", email="person@gmail.com", email_verified=False)

    def signed(token, request, audience):
        assert audience == "web-client"
        return claims

    monkeypatch.setattr("google.oauth2.id_token.verify_oauth2_token", signed)
    assert client.post("google", json=payload).status_code == 401
    claims.update(email_verified=True, nonce="wrong")
    assert client.post("google", json=payload).status_code == 401
    claims.update(nonce=nonce)
    response = client.post("google", json=payload)
    assert response.status_code == 200, response.text
    assert client.post("google", json=payload).status_code == 401
    claims.update(nonce=client.get("google/config").json()["nonce"])
    again = client.post("google", json=dict(payload, nonce=claims["nonce"]))
    assert again.json()["user"]["id"] == response.json()["user"]["id"]


def test_google_link_requires_mailbox_proof(site, monkeypatch):
    client, engine, _, _ = site
    with Session(engine) as db:
        user = users.new_web_user(db, EMAIL, password_hash=users.hash_password(PASSWORD))
        db.commit()
        uid = user.id
    monkeypatch.setattr(verify, "google_identity", lambda *_: ("123", EMAIL, True))
    payload = dict(nonce=client.get("google/config").json()["nonce"], credential="test")
    assert client.post("google", json=payload).status_code == 403
    response = client.post("google", json=dict(payload, code=send(site, "google")))
    assert response.json()["user"]["id"] == uid


def test_no_bypass_when_mail_fails(site):
    client, _, mail, _ = site
    mail.return_value = False
    assert client.post("send-code", json=dict(email=EMAIL, purpose="register")).status_code == 503
    code = re.search(r"[0-9]{6}", mail.call_args.args[-1])[0]
    assert client.post("register", json=dict(email=EMAIL, password=PASSWORD, code=code)).status_code == 400


def test_reset_failures_persist(site):
    client, engine, _, _ = site
    with Session(engine) as db:
        users.new_web_user(db, EMAIL, password_hash=users.hash_password(PASSWORD))
        code = users.create_reset_code(db, EMAIL).code
        db.commit()
    wrong = "000000" if code != "000000" else "111111"
    for value in [wrong] * 5 + [code]:
        result = client.post("http://testserver/auth/password-reset/reset",
                             json=dict(email=EMAIL, code=value, new_password="different password"))
        assert result.status_code == 400, result.text
    with Session(engine) as db:
        assert db.query(PasswordResetCode).one().failed_attempts == 5


def test_disabled_google_and_blocked_user(site, monkeypatch):
    client, engine, _, _ = site
    monkeypatch.setattr(users.settings, "google_client_id", None)
    assert client.get("google/config").json() == {"client_id": None}
    with Session(engine) as db:
        user = users.new_web_user(db, EMAIL, password_hash=users.hash_password(PASSWORD))
        user.status = 0
        db.commit()
    assert client.post("login", json=dict(email=EMAIL, password=PASSWORD)).status_code == 403


def test_unverified_email_does_not_auto_link(site, monkeypatch):
    client, engine, _, _ = site
    with Session(engine) as db:
        db.add(users.User(email=EMAIL, password_hash=users.hash_password(PASSWORD)))
        db.commit()
    monkeypatch.setattr(verify, "google_identity", lambda *_: ("123", EMAIL, True))
    payload = dict(nonce=client.get("google/config").json()["nonce"], credential="test")
    assert client.post("google", json=payload).status_code == 409
    with Session(engine) as db:
        assert db.query(users.User).one().google_sub is None


def account(site):
    client, engine, _, _ = site
    with Session(engine) as db:
        user = users.new_web_user(db, EMAIL, google_sub="google-1", password_hash=users.hash_password(PASSWORD))
        db.commit()
        uid = user.id
    client.headers["Authorization"] = "Bearer " + users.create_access_token(uid)
    return uid


def test_name_is_one_field_and_owner_only(site):
    client, engine, _, _ = site
    uid = account(site)
    path = "http://testserver/me/username"
    assert client.patch(path, json={"id": 2, "username": "test"}).status_code == 422
    assert client.patch(path, json={"username": "   "}).status_code == 422
    assert client.patch(path, json={"username": "  林小明  "}).json() == {
        "id": uid, "username": "林小明", "nickname": "林小明"}
    with Session(engine) as db:
        db.add(users.User(username="Jade"))
        db.commit()
    assert client.patch(path, json={"username": "Jade"}).status_code == 409


def test_verified_account_erasure(site, monkeypatch):
    from datetime import date, time
    from app import models as m
    from app.services import account_deletion
    from app.models.conversation_digest import ConversationDigest
    client, engine, mail, redis = site
    uid = account(site)
    removed = []
    monkeypatch.setattr(account_deletion, "delete_conv", removed.append)
    for model in (m.UserProfile, m.Conversation, m.Message, ConversationDigest, m.Order):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(users.User(id=99, email="other@example.com"))
        for owner in (uid, 99):
            db.add(m.UserProfile(id=owner, user_id=owner, birth_date=date(2000, 1, 1),
                                 birth_time=time(12), birth_location="Taipei", gender="female"))
            db.add(m.Conversation(id=owner, user_id=owner, title="private"))
            db.add(m.Message(user_id=owner, conversation_id=owner, role="user", content="private"))
            db.add(ConversationDigest(conversation_id=owner, summary="private"))
        db.add(m.Order(id=10, user_id=uid, amount_cents=100, currency="USD", product_id=1, out_trade_no="trade"))
        db.commit()
    path = "http://testserver/me"
    assert client.post(path + "/deletion-code").status_code == 200
    code = re.search(r"[0-9]{6}", mail.call_args.args[-1])[0]
    assert client.request("DELETE", path, json=dict(code=code, confirm=False)).status_code == 422
    wrong = "000000" if code != "000000" else "111111"
    assert client.request("DELETE", path, json=dict(code=wrong, confirm=True)).status_code == 400
    assert client.request("DELETE", path, json=dict(code=code, confirm=True)).status_code == 200
    assert client.get(path).status_code == 401
    assert client.post("login", json=dict(email=EMAIL, password=PASSWORD)).status_code == 401
    with Session(engine) as db:
        old = db.get(users.User, uid)
        assert old.status == 2 and not (old.email or old.google_sub or old.password_hash)
        assert db.query(m.Message).one().user_id == 99
        assert db.query(m.UserProfile).one().user_id == 99
        assert db.query(m.Conversation).one().user_id == 99
        assert db.query(ConversationDigest).one().conversation_id == 99
        assert db.get(m.Order, 10).user_id == uid
    assert f"bazi_conv_{uid}" in removed
    redis.delete(verify.key("mail-minute", EMAIL))
    new = client.post("register", json=dict(email=EMAIL, password=PASSWORD, code=send(site, "register")))
    assert new.json()["user"]["id"] != uid


def test_phone_deletion_rejects_mock_sms_and_login_codes(site, monkeypatch):
    from types import SimpleNamespace
    from app.models import Conversation
    client, engine, _, _ = site
    Conversation.__table__.create(engine)
    uid = account(site)
    with Session(engine) as db:
        user = db.get(users.User, uid)
        user.email = user.google_sub = None
        user.phone = "13800138000"
        db.commit()
    sms = SimpleNamespace(dev_mode=True, send_verification_code=AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(users, "create_sms_service", lambda _: sms)
    path = "http://testserver/me"
    assert client.post(path + "/deletion-code").status_code == 503
    sms.dev_mode = False
    assert client.post(path + "/deletion-code").status_code == 200
    phone, code = sms.send_verification_code.call_args.args
    assert phone == "13800138000"
    assert client.request("DELETE", path, json=dict(code=code, confirm=True)).status_code == 200


def test_local_preview_password_only_and_reenable_verification(site, monkeypatch):
    client, engine, mail, _ = site
    monkeypatch.setattr(users.settings, 'app_env', 'development')
    monkeypatch.setattr(users.settings, 'skip_email_verification', True)
    assert not client.get('config').json()['email_verification_required']
    data = dict(email=EMAIL, password='abc12345')
    assert client.post('register', json=dict(data, password='abc1234')).status_code == 422
    uid = client.post('register', json=data).json()['user']['id']
    assert client.post('register', json=data).status_code == 409
    for purpose in ('register', 'login'):
        assert client.post('send-code', json=dict(email=EMAIL, purpose=purpose)).status_code == 409
    assert client.post('login', json=dict(data, password='wrongpwd')).status_code == 401
    assert client.post('login', json=data).json()['user']['id'] == uid
    mail.assert_not_awaited()
    with Session(engine) as db:
        assert db.get(users.User, uid).email_verified_at is None
    monkeypatch.setattr(users.settings, 'app_env', 'production')
    assert client.get('config').json()['email_verification_required']
    assert client.post('register', json=data).status_code == 422
    assert client.post('login', json=data).json()['detail'] == 'verify_email'
    assert client.post('login', json=dict(data, code=send(site, 'login'))).status_code == 200


def test_eight_character_password_with_verification(site):
    from pydantic import ValidationError
    client, _, _, _ = site
    data = dict(email=EMAIL, code=send(site, 'register'))
    assert client.post('register', json=dict(data, password='abc12345')).status_code == 200
    with pytest.raises(ValidationError):
        users.ResetPasswordRequest(**data, new_password='abc1234')
    assert users.ResetPasswordRequest(**data, new_password='abc12345').new_password == 'abc12345'
