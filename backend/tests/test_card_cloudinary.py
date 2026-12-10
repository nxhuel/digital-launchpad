"""Tarjetas desplegadas guardadas en Cloudinary (sin disco)."""
import io
import os

import pytest

from backend.app.core import card_storage
from backend.app.core.config import settings
from backend.app.routers import card_deploy
from backend.tests.test_card_deploy import BASIC_FILES, auth_headers, make_zip


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    cards = tmp_path / "cards"
    cards.mkdir()
    monkeypatch.setattr(card_deploy, "DEPLOY_DIR", str(cards))
    from backend.app.routers import backup as backup_module
    monkeypatch.setattr(backup_module, "DEPLOY_DIR", str(cards))
    monkeypatch.setattr(settings, "CLOUDINARY_CLOUD_NAME", "test-cloud")
    monkeypatch.setattr(settings, "CLOUDINARY_API_KEY", "k")
    monkeypatch.setattr(settings, "CLOUDINARY_API_SECRET", "s")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "auto")
    state = {"store": {}, "deleted_prefixes": [], "destroyed": [], "cards_dir": cards}

    def fake_upload(file, **kw):
        data = file.read()
        rtype = kw.get("resource_type", "image")
        url = f"https://res.cloudinary.com/test-cloud/{rtype}/upload/v1/{kw['public_id']}"
        state["store"][url] = data
        return {"secure_url": url, "public_id": kw["public_id"]}

    def fake_delete_prefix(prefix, resource_type="raw"):
        state["deleted_prefixes"].append((prefix, resource_type))
        return {}

    def fake_destroy(public_id, **kw):
        state["destroyed"].append(public_id)
        return {"result": "ok"}

    monkeypatch.setattr(card_storage.cloudinary.uploader, "upload", fake_upload)
    monkeypatch.setattr(card_storage.cloudinary.uploader, "destroy", fake_destroy)
    monkeypatch.setattr(card_storage.cloudinary.api, "delete_resources_by_prefix", fake_delete_prefix)
    monkeypatch.setattr(card_storage, "fetch", lambda url: state["store"][url])
    return state


def _upload(client, token, slug="boda", files=None):
    buf = make_zip(files or BASIC_FILES)
    return client.post(
        "/api/admin/deployed-cards/upload",
        headers=auth_headers(token),
        files={"file": (f"{slug}.zip", buf, "application/zip")},
        data={"slug": slug},
    )


def test_upload_and_serve_from_cloudinary(client, admin_token, cloud):
    r = _upload(client, admin_token)
    assert r.status_code == 201, r.text
    assert r.json()["size_bytes"] > 0
    assert os.listdir(cloud["cards_dir"]) == []  # nada en disco

    r = client.get("/tarjetas-digitales/boda/")
    assert r.status_code == 200 and "Hola" in r.text
    assert r.headers["content-type"].startswith("text/html")
    r = client.get("/tarjetas-digitales/boda/styles.css")
    assert r.status_code == 200 and "color: red" in r.text
    assert r.headers["content-type"].startswith("text/css")
    r = client.get("/tarjetas-digitales/boda/assets/foto.png", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"].startswith("https://res.cloudinary.com/test-cloud/raw/")
    assert client.get("/tarjetas-digitales/boda/nada.js").status_code == 404


def test_rename_redeploy_delete(client, admin_token, cloud):
    card = _upload(client, admin_token).json()
    r = client.post(f"/api/admin/deployed-cards/{card['id']}/rename", headers=auth_headers(admin_token), json={"slug": "boda-ana"})
    assert r.status_code == 200, r.text
    assert "Hola" in client.get("/tarjetas-digitales/boda-ana/").text

    new_files = {**BASIC_FILES, "index.html": "<html>Version 2</html>"}
    r = client.post(
        f"/api/admin/deployed-cards/{card['id']}/redeploy",
        headers=auth_headers(admin_token),
        files={"file": ("v2.zip", make_zip(new_files), "application/zip")},
    )
    assert r.status_code == 200, r.text
    assert "Version 2" in client.get("/tarjetas-digitales/boda-ana/").text
    assert len({p for p, _ in cloud["deleted_prefixes"]}) == 1  # se borró la versión vieja

    r = client.delete(f"/api/admin/deployed-cards/{card['id']}", headers=auth_headers(admin_token))
    assert r.status_code == 204
    assert len({p for p, _ in cloud["deleted_prefixes"]}) == 2
    assert client.get("/tarjetas-digitales/boda-ana/").status_code == 404


def test_upload_via_cloudinary_inbox(client, admin_token, cloud, monkeypatch):
    zip_bytes = make_zip(BASIC_FILES).getvalue()
    monkeypatch.setattr(card_deploy, "_download_bytes", lambda url: zip_bytes)
    params = client.post("/api/admin/deployed-cards/zip-upload-params", headers=auth_headers(admin_token)).json()
    assert params["enabled"] and params["folder"] == "clik-zip-inbox" and params["signature"]

    r = client.post("/api/admin/deployed-cards/detect-features", headers=auth_headers(admin_token),
                    data={"zip_public_id": "clik-zip-inbox/abc", "filename": "grande.zip"})
    assert r.status_code == 200, r.text
    r = client.post("/api/admin/deployed-cards/upload", headers=auth_headers(admin_token),
                    data={"zip_public_id": "clik-zip-inbox/abc", "filename": "grande.zip", "slug": "grande"})
    assert r.status_code == 201, r.text
    assert "clik-zip-inbox/abc" in cloud["destroyed"]
    assert "Hola" in client.get("/tarjetas-digitales/grande/").text
    r = client.post("/api/admin/deployed-cards/upload", headers=auth_headers(admin_token),
                    data={"zip_public_id": "otra-carpeta/x", "filename": "x.zip", "slug": "x"})
    assert r.status_code == 422


def test_migrate_legacy_card_from_disk(client, admin_token, cloud, monkeypatch):
    # Tarjeta subida "antes" (sin Cloudinary): queda en disco
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    assert _upload(client, admin_token, slug="vieja").status_code == 201
    assert os.path.isdir(cloud["cards_dir"] / "vieja")
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "auto")
    summary = client.get("/api/admin/backup/summary", headers=auth_headers(admin_token)).json()
    assert summary["pending_cards"] == 1
    # Sigue sirviéndose desde disco
    assert "Hola" in client.get("/tarjetas-digitales/vieja/").text

    r = client.post("/api/admin/backup/migrate-cloudinary", headers=auth_headers(admin_token))
    assert r.status_code == 200, r.text
    assert r.json()["cards_migrated"] == 1 and r.json()["remaining"] == 0
    assert not os.path.exists(cloud["cards_dir"] / "vieja")
    assert "Hola" in client.get("/tarjetas-digitales/vieja/").text
    summary = client.get("/api/admin/backup/summary", headers=auth_headers(admin_token)).json()
    assert summary["pending_cards"] == 0
