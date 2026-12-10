import io
import json
import os
import zipfile

import pytest

from backend.app.core import storage
from backend.app.core.config import settings
from backend.app.routers import backup as backup_module
from backend.tests.test_orders import PNG_1PX


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    up = tmp_path / "uploads"
    cards = tmp_path / "cards"
    up.mkdir()
    cards.mkdir()
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(up))
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(backup_module, "DEPLOY_DIR", str(cards))
    return up, cards


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _seed(client, token, cards_dir):
    r = client.post("/api/portfolio/upload", headers=_h(token),
                    files={"file": ("a.png", io.BytesIO(PNG_1PX), "image/png")})
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert url.startswith("/uploads/")
    r = client.post("/api/portfolio", headers=_h(token), json={
        "title": "Demo", "category": "Otro", "site_url": "https://x.com", "image_url": url})
    assert r.status_code == 201, r.text
    (cards_dir / "boda-ana").mkdir()
    (cards_dir / "boda-ana" / "index.html").write_text("<h1>hola</h1>")
    return url


def _export(client, token, include_files=True):
    r = client.get(f"/api/admin/backup/export?include_files={str(include_files).lower()}", headers=_h(token))
    assert r.status_code == 200, r.text
    return r.content


def test_requires_admin(client):
    assert client.get("/api/admin/backup/summary").status_code in (401, 403)


def test_export_wipe_restore_roundtrip(client, admin_token, dirs):
    up, cards = dirs
    url = _seed(client, admin_token, cards)

    summary = client.get("/api/admin/backup/summary", headers=_h(admin_token)).json()
    assert summary["pending_local_refs"] == 1
    portfolio_rows = next(t["rows"] for t in summary["tables"] if t["name"] == "portfolio_items")
    assert portfolio_rows == 1

    blob = _export(client, admin_token)
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        names = zf.namelist()
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["format"] == "clik-backup"
        assert manifest["tables"]["users"] == 1
        assert f"files{url}" in names
        assert "files/deployed_cards/boda-ana/index.html" in names
        users = json.loads(zf.read("data/users.json"))
        assert users[0]["role"] == "admin"

    # Confirmación incorrecta
    r = client.post("/api/admin/backup/wipe", headers=_h(admin_token), json={"confirm": "no"})
    assert r.status_code == 400

    r = client.post("/api/admin/backup/wipe", headers=_h(admin_token),
                    json={"confirm": "BORRAR TODO", "delete_local_files": True})
    assert r.status_code == 200, r.text
    assert client.get("/api/portfolio", headers=_h(admin_token)).json() == []
    assert not os.listdir(up) and not os.listdir(cards)
    # El admin sigue logueado
    summary = client.get("/api/admin/backup/summary", headers=_h(admin_token)).json()
    assert summary["total_rows"] == 1

    r = client.post("/api/admin/backup/restore?confirm=RESTAURAR", headers=_h(admin_token),
                    files={"file": ("b.zip", io.BytesIO(blob), "application/zip")})
    assert r.status_code == 200, r.text
    assert r.json()["inserted"]["portfolio_items"] == 1

    # Login de nuevo (el usuario se reinsertó desde el backup)
    tok = client.post("/api/auth/login", json={"email": "admin@test.com", "password": "admin123"}).json()["access_token"]
    items = client.get("/api/portfolio", headers=_h(tok)).json()
    assert len(items) == 1 and items[0]["image_url"] == url
    assert os.path.isfile(up / url.split("/")[-1])
    assert (cards / "boda-ana" / "index.html").read_text() == "<h1>hola</h1>"

    # Restaurar dos veces no duplica
    r = client.post("/api/admin/backup/restore?confirm=RESTAURAR", headers=_h(tok),
                    files={"file": ("b.zip", io.BytesIO(blob), "application/zip")})
    assert r.status_code == 200
    tok = client.post("/api/auth/login", json={"email": "admin@test.com", "password": "admin123"}).json()["access_token"]
    assert len(client.get("/api/portfolio", headers=_h(tok)).json()) == 1
    # Se pueden crear filas nuevas después de restaurar (secuencias OK)
    r = client.post("/api/portfolio", headers=_h(tok), json={"title": "Otra", "category": "Otro", "site_url": "https://y.com"})
    assert r.status_code == 201, r.text


def test_restore_rejects_bad_input(client, admin_token, dirs):
    r = client.post("/api/admin/backup/restore?confirm=RESTAURAR", headers=_h(admin_token),
                    files={"file": ("b.zip", io.BytesIO(b"nope"), "application/zip")})
    assert r.status_code == 400
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"format": "clik-backup", "version": 1}))
        zf.writestr("data/users.json", "[]")
    r = client.post("/api/admin/backup/restore?confirm=RESTAURAR", headers=_h(admin_token),
                    files={"file": ("b.zip", io.BytesIO(buf.getvalue()), "application/zip")})
    assert r.status_code == 400 and "admin" in r.json()["detail"]
    # No se tocó nada: el admin sigue
    assert client.get("/api/admin/backup/summary", headers=_h(admin_token)).status_code == 200


def test_migrate_to_cloudinary(client, admin_token, dirs, monkeypatch):
    up, cards = dirs
    url = _seed(client, admin_token, cards)
    uploaded = []

    def fake_upload(content, name, mime, folder="clik-uploads"):
        uploaded.append(name)
        return f"https://res.cloudinary.com/demo/image/upload/clik-uploads/{name}"

    monkeypatch.setattr(backup_module, "cloudinary_enabled", lambda: True)
    monkeypatch.setattr(backup_module, "upload_to_cloudinary", fake_upload)
    r = client.post("/api/admin/backup/migrate-cloudinary?limit=10", headers=_h(admin_token))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["migrated"] == 1 and body["remaining"] == 0
    item = client.get("/api/portfolio", headers=_h(admin_token)).json()[0]
    assert item["image_url"].startswith("https://res.cloudinary.com/")
    assert client.get("/api/admin/backup/summary", headers=_h(admin_token)).json()["pending_local_refs"] == 0


def test_restore_uploads_files_to_cloudinary(client, admin_token, dirs, monkeypatch):
    up, cards = dirs
    url = _seed(client, admin_token, cards)
    blob = _export(client, admin_token)
    monkeypatch.setattr(backup_module, "cloudinary_enabled", lambda: True)
    monkeypatch.setattr(backup_module, "upload_to_cloudinary",
                        lambda c, n, m, folder="x": f"https://res.cloudinary.com/demo/raw/{n}")
    r = client.post("/api/admin/backup/restore?confirm=RESTAURAR", headers=_h(admin_token),
                    files={"file": ("b.zip", io.BytesIO(blob), "application/zip")})
    assert r.status_code == 200, r.text
    assert r.json()["files_to_cloudinary"] == 1
    tok = client.post("/api/auth/login", json={"email": "admin@test.com", "password": "admin123"}).json()["access_token"]
    assert client.get("/api/portfolio", headers=_h(tok)).json()[0]["image_url"].startswith("https://res.cloudinary.com/")


def test_storage_is_own_file_url(monkeypatch):
    monkeypatch.setattr(settings, "CLOUDINARY_CLOUD_NAME", "micloud")
    assert storage.is_own_file_url("/uploads/x.webp")
    assert storage.is_own_file_url("https://res.cloudinary.com/micloud/image/upload/a.webp")
    assert not storage.is_own_file_url("https://evil.com/a.webp")
