"""Respaldo, limpieza, restauración y migración de archivos a Cloudinary (solo admin).

Formato del ZIP (format="clik-backup", version=1):
    manifest.json                 metadatos + conteo de filas por tabla
    data/<tabla>.json             filas de cada tabla (lista de objetos)
    files/uploads/<archivo>       (opcional) archivos de UPLOAD_DIR
    files/deployed_cards/<slug>/  (opcional) tarjetas desplegadas desde ZIP

El backup es genérico: recorre Base.metadata, así que cualquier tabla nueva que
se agregue a models.py entra sola en el backup sin tocar este archivo.
"""
import io
import json
import os
import shutil
import tempfile
import zipfile
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import DateTime, Date, JSON, String, Text, delete, func, select, text, update
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from backend.app.core import card_storage
from backend.app.core.config import settings
from backend.app.core.database import Base, engine, get_db
from backend.app.core.dependencies import require_admin
from backend.app.core.storage import cloudinary_enabled, upload_to_cloudinary
from backend.app.core.uploads import _detect_mime
from backend.app.models import models  # noqa: F401  (registra todas las tablas en Base.metadata)
from backend.app.models.models import DeployedCard, User
from backend.app.routers.card_deploy import DEPLOY_DIR

router = APIRouter(prefix="/admin/backup", tags=["backup"])

BACKUP_FORMAT = "clik-backup"
BACKUP_VERSION = 1
WIPE_CONFIRM = "BORRAR TODO"
RESTORE_CONFIRM = "RESTAURAR"
INSERT_CHUNK = 500


# ─── Helpers ──────────────────────────────────────────────────────────────
def _tables():
    """Tablas en orden de dependencias (padres primero)."""
    return list(Base.metadata.sorted_tables)


def _to_json(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _from_json(column, value: Any) -> Any:
    if value is None:
        return None
    if isinstance(column.type, DateTime) and isinstance(value, str):
        return datetime.fromisoformat(value)
    if isinstance(column.type, Date) and isinstance(value, str):
        return date.fromisoformat(value)
    return value


def _dir_stats(path: str) -> Dict[str, int]:
    count = size = 0
    if os.path.isdir(path):
        for root, _dirs, files in os.walk(path):
            for f in files:
                fp = os.path.join(root, f)
                if os.path.isfile(fp):
                    count += 1
                    size += os.path.getsize(fp)
    return {"files": count, "bytes": size}


def _rewrite(value: Any, mapping: Dict[str, str]) -> Any:
    """Reemplaza URLs /uploads/... por su nueva URL (también dentro de JSON)."""
    if isinstance(value, str):
        if value in mapping:
            return mapping[value]
        if "/uploads/" in value:
            for old, new in mapping.items():
                if old in value:
                    value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_rewrite(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: _rewrite(v, mapping) for k, v in value.items()}
    return value


def _find_upload_refs(value: Any, out: set) -> None:
    """Junta las rutas /uploads/<archivo> que aparecen en un valor (texto o JSON)."""
    if isinstance(value, str):
        idx = value.find("/uploads/")
        while idx != -1:
            end = idx + len("/uploads/")
            while end < len(value) and (value[end].isalnum() or value[end] in "._-"):
                end += 1
            ref = value[idx:end]
            if len(ref) > len("/uploads/"):
                out.add(ref)
            idx = value.find("/uploads/", end)
    elif isinstance(value, list):
        for v in value:
            _find_upload_refs(v, out)
    elif isinstance(value, dict):
        for v in value.values():
            _find_upload_refs(v, out)


def _text_columns(table):
    return [c for c in table.columns if isinstance(c.type, (String, Text, JSON))]


def _local_refs_in_db(db: Session) -> set:
    refs: set = set()
    for table in _tables():
        cols = _text_columns(table)
        if not cols:
            continue
        for row in db.execute(select(*cols)).all():
            for v in row:
                _find_upload_refs(v, refs)
    return refs


def _apply_mapping_in_db(db: Session, mapping: Dict[str, str]) -> int:
    """Reescribe en la DB todas las referencias de `mapping`. Devuelve filas tocadas."""
    touched = 0
    for table in _tables():
        cols = _text_columns(table)
        pk = list(table.primary_key.columns)
        if not cols or len(pk) != 1:
            continue
        pkc = pk[0]
        for row in db.execute(select(pkc, *cols)).all():
            changes = {}
            for col, v in zip(cols, row[1:]):
                nv = _rewrite(v, mapping)
                if nv != v:
                    changes[col.name] = nv
            if changes:
                db.execute(update(table).where(pkc == row[0]).values(**changes))
                touched += 1
    return touched


def _reset_sequences(conn) -> None:
    """En PostgreSQL deja cada secuencia en MAX(id) para que los próximos INSERT no choquen."""
    if conn.dialect.name != "postgresql":
        return
    for table in _tables():
        pk = list(table.primary_key.columns)
        if len(pk) != 1 or not pk[0].autoincrement:
            continue
        col = pk[0].name
        conn.execute(text(
            f"SELECT setval(pg_get_serial_sequence('{table.name}', '{col}'), "
            f"COALESCE((SELECT MAX({col}) FROM {table.name}), 1), "
            f"(SELECT MAX({col}) FROM {table.name}) IS NOT NULL)"
        ))


def _cards_pending(db: Session) -> List[DeployedCard]:
    """Tarjetas desplegadas cuyos archivos siguen en disco (sin manifest de Cloudinary)."""
    return [c for c in db.query(DeployedCard).order_by(DeployedCard.id).all() if not c.files_manifest]


def _safe_join(root: str, rel: str) -> Optional[str]:
    """Une root + rel evitando path traversal (zip-slip)."""
    dest = os.path.realpath(os.path.join(root, rel))
    root_real = os.path.realpath(root)
    if dest != root_real and not dest.startswith(root_real + os.sep):
        return None
    return dest


def _clear_dir(path: str) -> None:
    if not os.path.isdir(path):
        return
    for name in os.listdir(path):
        fp = os.path.join(path, name)
        if os.path.isdir(fp) and not os.path.islink(fp):
            shutil.rmtree(fp, ignore_errors=True)
        else:
            try:
                os.remove(fp)
            except OSError:
                pass


# ─── Resumen ──────────────────────────────────────────────────────────────
@router.get("/summary")
def backup_summary(db: Session = Depends(get_db), _: User = Depends(require_admin)):
    tables = []
    total = 0
    for table in _tables():
        n = db.execute(select(func.count()).select_from(table)).scalar() or 0
        total += n
        tables.append({"name": table.name, "rows": n})
    refs = _local_refs_in_db(db)
    return {
        "dialect": engine.dialect.name,
        "tables": tables,
        "total_rows": total,
        "uploads": _dir_stats(settings.UPLOAD_DIR),
        "deployed_cards": _dir_stats(DEPLOY_DIR),
        "pending_local_refs": len(refs),
        "pending_cards": len(_cards_pending(db)),
        "cloudinary_enabled": cloudinary_enabled(),
    }


# ─── Exportar ─────────────────────────────────────────────────────────────
@router.get("/export")
def export_backup(
    include_files: bool = Query(True, description="Incluir archivos locales (uploads y tarjetas desplegadas)"),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    tmp = tempfile.NamedTemporaryFile(prefix="clik-backup-", suffix=".zip", delete=False)
    tmp.close()
    counts: Dict[str, int] = {}
    files_count = {"uploads": 0, "deployed_cards": 0}
    try:
        with zipfile.ZipFile(tmp.name, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for table in _tables():
                pk = list(table.primary_key.columns)
                stmt = select(table).order_by(*pk) if pk else select(table)
                rows = [
                    {k: _to_json(v) for k, v in r._mapping.items()}
                    for r in db.execute(stmt).all()
                ]
                counts[table.name] = len(rows)
                zf.writestr(f"data/{table.name}.json", json.dumps(rows, ensure_ascii=False, default=str))

            if include_files:
                for label, root in (("uploads", settings.UPLOAD_DIR), ("deployed_cards", DEPLOY_DIR)):
                    if not os.path.isdir(root):
                        continue
                    for dirpath, _dirs, files in os.walk(root):
                        for f in files:
                            fp = os.path.join(dirpath, f)
                            rel = os.path.relpath(fp, root).replace(os.sep, "/")
                            # Carpetas temporales de despliegues a medio hacer
                            if rel.startswith("."):
                                continue
                            zf.write(fp, f"files/{label}/{rel}")
                            files_count[label] += 1

            manifest = {
                "format": BACKUP_FORMAT,
                "version": BACKUP_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "created_by": admin.email,
                "dialect": engine.dialect.name,
                "tables": counts,
                "table_order": [t.name for t in _tables()],
                "includes_files": include_files,
                "files": files_count,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    except Exception:
        os.unlink(tmp.name)
        raise

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return FileResponse(
        tmp.name,
        media_type="application/zip",
        filename=f"clik-backup-{stamp}.zip",
        background=BackgroundTask(os.unlink, tmp.name),
    )


# ─── Limpiar ──────────────────────────────────────────────────────────────
class WipeIn(BaseModel):
    confirm: str
    delete_local_files: bool = False


@router.post("/wipe")
def wipe_system(body: WipeIn, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    """Borra TODOS los datos. Solo se conserva el usuario admin que ejecuta la acción,
    para poder seguir logueado y restaurar un backup a continuación.
    Los archivos en Cloudinary NO se tocan (los usa el backup)."""
    if body.confirm.strip() != WIPE_CONFIRM:
        raise HTTPException(status_code=400, detail=f'Escribí "{WIPE_CONFIRM}" para confirmar')
    users_table = User.__table__
    deleted: Dict[str, int] = {}
    admin_id = admin.id
    try:
        conn = db.connection()
        for table in reversed(_tables()):
            if table is users_table:
                res = conn.execute(delete(table).where(table.c.id != admin_id))
            else:
                res = conn.execute(delete(table))
            deleted[table.name] = res.rowcount or 0
        _reset_sequences(conn)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if body.delete_local_files:
        _clear_dir(settings.UPLOAD_DIR)
        _clear_dir(DEPLOY_DIR)
    return {"ok": True, "deleted": deleted, "kept_admin": admin.email}


# ─── Restaurar ────────────────────────────────────────────────────────────
@router.post("/restore")
def restore_backup(
    file: UploadFile = File(...),
    confirm: str = Query(...),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Reemplaza TODOS los datos por los del ZIP (borra antes, en la misma transacción:
    si algo falla no queda nada a medias). Si el ZIP trae archivos y Cloudinary está
    configurado, los sube a Cloudinary y reescribe las URLs; si no, van a disco."""
    if confirm.strip() != RESTORE_CONFIRM:
        raise HTTPException(status_code=400, detail=f'Escribí "{RESTORE_CONFIRM}" para confirmar')

    spool = tempfile.TemporaryFile()
    shutil.copyfileobj(file.file, spool)
    spool.seek(0)
    try:
        zf = zipfile.ZipFile(spool)
    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="El archivo no es un ZIP válido")

    with zf:
        names = set(zf.namelist())
        if "manifest.json" not in names:
            raise HTTPException(status_code=400, detail="El ZIP no es un backup de Clik (falta manifest.json)")
        manifest = json.loads(zf.read("manifest.json"))
        if manifest.get("format") != BACKUP_FORMAT:
            raise HTTPException(status_code=400, detail="El ZIP no es un backup de Clik")
        if int(manifest.get("version", 0)) > BACKUP_VERSION:
            raise HTTPException(status_code=400, detail="Backup de una versión más nueva del sistema")

        # 1) Leer datos y validarlos ANTES de tocar nada
        data: Dict[str, List[dict]] = {}
        for table in _tables():
            key = f"data/{table.name}.json"
            data[table.name] = json.loads(zf.read(key)) if key in names else []
        if not any(r.get("role") == "admin" for r in data.get("users", [])):
            raise HTTPException(status_code=400, detail="El backup no tiene ningún usuario admin: no se restaura para no dejarte afuera")

        # 2) Archivos subidos
        upload_files = [n for n in names if n.startswith("files/uploads/") and not n.endswith("/")]
        card_files = [n for n in names if n.startswith("files/deployed_cards/") and not n.endswith("/")]
        mapping: Dict[str, str] = {}
        uploaded_cloud = 0
        if upload_files and cloudinary_enabled():
            for n in upload_files:
                rel = n[len("files/uploads/"):]
                ref = f"/uploads/{rel}"
                content = zf.read(n)
                mime = _detect_mime(content) or "application/octet-stream"
                try:
                    mapping[ref] = upload_to_cloudinary(content, os.path.basename(rel), mime)
                    uploaded_cloud += 1
                except Exception as e:  # noqa: BLE001
                    raise HTTPException(status_code=502, detail=f"No se pudo subir {rel} a Cloudinary: {e}")

        # 3) Base de datos: borrar todo + insertar, atómico
        inserted: Dict[str, int] = {}
        try:
            conn = db.connection()
            for table in reversed(_tables()):
                conn.execute(delete(table))
            for table in _tables():
                rows = data.get(table.name) or []
                cols = {c.name: c for c in table.columns}
                clean = []
                for r in rows:
                    row = {k: _from_json(cols[k], _rewrite(v, mapping) if mapping else v)
                           for k, v in r.items() if k in cols}
                    clean.append(row)
                for i in range(0, len(clean), INSERT_CHUNK):
                    conn.execute(table.insert(), clean[i:i + INSERT_CHUNK])
                inserted[table.name] = len(clean)
            _reset_sequences(conn)
            db.commit()
        except HTTPException:
            db.rollback()
            raise
        except Exception as e:  # noqa: BLE001
            db.rollback()
            raise HTTPException(status_code=400, detail=f"No se pudo restaurar (no se modificó nada): {e}")

        # 4) Tarjetas desplegadas: a Cloudinary si está configurado (las que
        #    todavía no tienen manifest), si no a disco.
        cards_to_cloud = 0
        if card_files and card_storage.enabled():
            by_slug: Dict[str, List[tuple]] = {}
            for n in card_files:
                rel = n[len("files/deployed_cards/"):]
                slug, _, path = rel.partition("/")
                if slug and path and not slug.startswith("."):
                    by_slug.setdefault(slug, []).append((path, n))
            for card in db.query(DeployedCard).all():
                if card.files_manifest or card.slug not in by_slug:
                    continue
                try:
                    card.files_manifest = card_storage.upload_files(
                        [(path, zf.read(n)) for path, n in by_slug[card.slug]]
                    )
                    db.commit()
                    cards_to_cloud += 1
                except Exception:  # noqa: BLE001
                    db.rollback()
            card_files = []

        # 5) Archivos a disco (uploads si no hay Cloudinary + tarjetas sin Cloudinary)
        written_local = 0
        targets = [(n, "files/deployed_cards/", DEPLOY_DIR) for n in card_files]
        if not mapping:
            targets += [(n, "files/uploads/", settings.UPLOAD_DIR) for n in upload_files]
        for n, prefix, root in targets:
            dest = _safe_join(root, n[len(prefix):])
            if dest is None:
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(n) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            written_local += 1

    return {
        "ok": True,
        "backup_created_at": manifest.get("created_at"),
        "inserted": inserted,
        "total_rows": sum(inserted.values()),
        "files_to_cloudinary": uploaded_cloud,
        "files_to_disk": written_local,
        "cards_to_cloudinary": cards_to_cloud,
    }


# ─── Migrar archivos locales a Cloudinary ────────────────────────────────
@router.post("/migrate-cloudinary")
def migrate_to_cloudinary(
    limit: int = Query(25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    """Sube a Cloudinary los archivos de /uploads que la DB todavía referencia y
    reescribe las URLs. Procesa de a `limit` para no pasar el timeout del server:
    el panel lo llama en bucle hasta que `remaining` llegue a 0."""
    if not cloudinary_enabled():
        raise HTTPException(status_code=400, detail="Cloudinary no está configurado (CLOUDINARY_* en el .env)")
    refs = sorted(_local_refs_in_db(db))
    available: List[tuple] = []
    missing: List[str] = []
    for ref in refs:
        path = _safe_join(settings.UPLOAD_DIR, ref[len("/uploads/"):])
        if path and os.path.isfile(path):
            available.append((ref, path))
        else:
            missing.append(ref)
    batch = available[:limit]
    mapping: Dict[str, str] = {}
    errors: List[str] = []
    for ref, path in batch:
        with open(path, "rb") as f:
            content = f.read()
        mime = _detect_mime(content) or "application/octet-stream"
        try:
            mapping[ref] = upload_to_cloudinary(content, os.path.basename(path), mime)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{ref}: {e}")
    touched = _apply_mapping_in_db(db, mapping) if mapping else 0
    db.commit()

    # Tarjetas desplegadas que siguen en disco (una tarjeta = un ítem del lote)
    cards_migrated = 0
    cards_missing: List[str] = []
    cards_left = 0
    budget = max(limit - len(batch), 0)
    for card in _cards_pending(db):
        root = _safe_join(DEPLOY_DIR, card.slug)
        if not root or not os.path.isdir(root):
            cards_missing.append(card.slug)
            continue
        if budget <= 0:
            cards_left += 1
            continue
        budget -= 1
        try:
            card.files_manifest = card_storage.upload_dir(root)
            db.commit()
            cards_migrated += 1
            # Ya está en Cloudinary: se libera el disco
            shutil.rmtree(root, ignore_errors=True)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            errors.append(f"tarjeta {card.slug}: {e}")

    return {
        "migrated": len(mapping),
        "cards_migrated": cards_migrated,
        "cards_missing": cards_missing,
        "rows_updated": touched,
        "remaining": len(available) - len(mapping) + cards_left,
        # Referencias cuyo archivo no está en el disco de ESTE servidor:
        # no se pueden migrar desde acá (quedan rotas o hay que subirlas a mano).
        "missing": missing,
        "errors": errors,
    }
