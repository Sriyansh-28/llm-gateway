import httpx
from sqlalchemy import select

from gateway.db import api_keys


def as_key(gateway, key):
    return httpx.Client(base_url=gateway.url, headers={"Authorization": f"Bearer {key}"})


def test_keys_are_stored_hashed(keys, engine):
    _, key = keys.create("mine", "caller")
    with engine.connect() as conn:
        row = conn.execute(select(api_keys)).one()
    assert key not in repr(row)
    assert key.startswith(row.prefix)
    assert keys.find(key).name == "mine"


def test_a_key_is_useless_under_another_secret(keys, engine):
    from gateway.auth import KeyStore

    _, key = keys.create("mine", "caller")
    assert KeyStore(engine, "another secret").find(key) is None


def test_roles_are_separate(gateway, keys):
    admin = as_key(gateway, keys.create("boss", "admin")[1])
    caller = as_key(gateway, gateway.key)
    assert caller.get("/admin/keys").status_code == 403
    assert caller.post("/admin/keys", json={"name": "x"}).status_code == 403
    assert admin.post("/v1/chat/completions", json={}).status_code == 403
    assert httpx.get(f"{gateway.url}/admin/keys").status_code == 401


def test_admin_creates_lists_and_revokes_keys(gateway, keys):
    admin = as_key(gateway, keys.create("boss", "admin")[1])
    made = admin.post("/admin/keys", json={"name": "app"}).json()
    assert as_key(gateway, made["key"]).get("/v1/models").status_code == 200
    listed = admin.get("/admin/keys")
    assert made["key"] not in listed.text
    assert "key_hash" not in listed.text
    assert admin.delete(f"/admin/keys/{made['id']}").status_code == 204
    assert as_key(gateway, made["key"]).get("/v1/models").status_code == 401
    assert admin.delete(f"/admin/keys/{made['id']}").status_code == 404


def test_changing_the_bootstrap_key_revokes_the_old_one(keys):
    keys.sync_bootstrap_admin("a" * 32)
    keys.sync_bootstrap_admin("a" * 32)
    assert keys.find("a" * 32).role == "admin"
    keys.sync_bootstrap_admin("b" * 32)
    assert keys.find("a" * 32) is None
    assert keys.find("b" * 32).role == "admin"
    keys.sync_bootstrap_admin("a" * 32)
    assert keys.find("a" * 32).role == "admin"


def test_a_key_can_be_made_with_limits(gateway, keys):
    admin = as_key(gateway, keys.create("boss", "admin")[1])
    limits = {"daily_tokens": 5000, "daily_cost_usd": "0.25"}
    made = admin.post("/admin/keys", json={"name": "app", **limits})
    assert made.status_code == 201
    listed = admin.get("/admin/keys").json()[-1]
    assert (listed["daily_tokens"], listed["daily_cost_nusd"]) == (5000, 250_000_000)
    assert admin.post("/admin/keys", json={"name": "x", "daily_tokens": -1}).status_code == 400
