"""Archivos de las tarjetas desplegadas (ZIP) en Cloudinary.

Cada despliegue sube todos los archivos del ZIP bajo un prefijo único
(clik-deployed/<uuid>/...) y guarda en DeployedCard.files_manifest el mapa
ruta-original -> URL. Así:
  - re-subir el ZIP es atómico (prefijo nuevo, después se borra el viejo),
  - renombrar el slug no mueve archivos,
  - el servidor no necesita disco (requisito de Vercel).

Si Cloudinary no está configurado se sigue usando el disco (DEPLOY_DIR).
"""
import io
import logging
import mimetypes
import os
import threading
import uuid
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Iterable, List, Optional, Tuple

import cloudinary
import cloudinary.api
import cloudinary.uploader
import cloudinary.utils
import httpx

from backend.app.core.config import settings
from backend.app.core.storage import _setup, cloudinary_enabled

log = logging.getLogger("card_storage")

CARD_FOLDER = "clik-deployed"
ZIP_INBOX = "clik-zip-inbox"
UPLOAD_WORKERS = 8

# Se redirigen directo a Cloudinary (no necesitan mismo origen ni CORS y
# pueden ser pesados: no conviene pasarlos por el servidor/función).
REDIRECT_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp", ".ico",
    ".mp3", ".wav", ".ogg", ".m4a", ".aac", ".mp4", ".webm", ".mov", ".pdf",
}
MEDIA_EXT = {".mp3", ".wav", ".ogg", ".m4a", ".aac", ".mp4", ".webm", ".mov"}


def enabled() -> bool:
    return cloudinary_enabled()


def _resource_type(ext: str) -> str:
    # Audio/video como "video" (límite por archivo mucho mayor que "raw"
    # en el plan free); el resto como "raw" (se entrega tal cual).
    return "video" if ext in MEDIA_EXT else "raw"


def _upload_one(args: Tuple[str, int, bytes, str]) -> Tuple[str, str]:
    path, idx, content, prefix = args
    ext = os.path.splitext(path)[1].lower()
    rtype = _resource_type(ext)
    # public_id corto y seguro (los nombres originales pueden tener espacios,
    # tildes, etc.); en "raw" la extensión va dentro del public_id.
    public_id = f"{prefix}/f{idx}{ext}" if rtype == "raw" else f"{prefix}/f{idx}"
    res = cloudinary.uploader.upload(
        io.BytesIO(content),
        public_id=public_id,
        resource_type=rtype,
        overwrite=True,
        unique_filename=False,
        use_filename=False,
    )
    url = res["secure_url"]
    if rtype == "video" and not url.lower().endswith(ext):
        url = os.path.splitext(url)[0] + ext
    return path, url


def upload_files(files: Iterable[Tuple[str, bytes]]) -> dict:
    """Sube (ruta, bytes) a Cloudinary bajo un prefijo nuevo y devuelve el manifest."""
    _setup()
    prefix = f"{CARD_FOLDER}/{uuid.uuid4().hex}"
    items: List[Tuple[str, int, bytes, str]] = []
    sizes: Dict[str, int] = {}
    for i, (path, content) in enumerate(files):
        items.append((path, i, content, prefix))
        sizes[path] = len(content)
    manifest_files: Dict[str, dict] = {}
    try:
        with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
            for path, url in pool.map(_upload_one, items):
                manifest_files[path] = {"url": url, "size": sizes[path]}
    except Exception:
        delete_prefix(prefix)
        raise
    return {
        "backend": "cloudinary",
        "prefix": prefix,
        "files": manifest_files,
        "size_bytes": sum(sizes.values()),
    }


def upload_zip(content: bytes, infos: List[zipfile.ZipInfo]) -> dict:
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        files = [(i.filename, zf.read(i.filename)) for i in infos]
    return upload_files(files)


def upload_dir(root: str) -> dict:
    files = []
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            fp = os.path.join(dirpath, n)
            rel = os.path.relpath(fp, root).replace(os.sep, "/")
            with open(fp, "rb") as f:
                files.append((rel, f.read()))
    return upload_files(files)


def delete_prefix(prefix: Optional[str]) -> None:
    """Borra todos los archivos de un despliegue (best effort)."""
    if not prefix or not prefix.startswith(CARD_FOLDER + "/") or not enabled():
        return
    try:
        _setup()
        for rtype in ("raw", "video"):
            cloudinary.api.delete_resources_by_prefix(prefix + "/", resource_type=rtype)
    except Exception:
        log.warning("No se pudieron borrar los archivos de %s en Cloudinary", prefix, exc_info=True)


def delete_manifest(manifest: Optional[dict]) -> None:
    if isinstance(manifest, dict):
        delete_prefix(manifest.get("prefix"))


def resolve(manifest: dict, file_path: str) -> Optional[Tuple[str, str]]:
    """Ruta pedida -> (ruta real en el ZIP, URL). index.html por defecto."""
    files = manifest.get("files") or {}
    path = (file_path or "").lstrip("/")
    candidates = [path] if path and not path.endswith("/") else []
    candidates.append((path.rstrip("/") + "/index.html").lstrip("/") if path else "index.html")
    for c in candidates:
        entry = files.get(c)
        if entry:
            return c, entry["url"]
    return None


def should_redirect(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in REDIRECT_EXT


def media_type(path: str) -> str:
    mt, _ = mimetypes.guess_type(path)
    if path.lower().endswith(".webp"):
        mt = "image/webp"
    return mt or "application/octet-stream"


# ─── Caché en memoria de los archivos que se sirven por proxy ───────────────
# Las URLs incluyen el prefijo único del despliegue, así que el contenido de
# una URL nunca cambia: se puede cachear sin invalidar.
_CACHE_MAX_BYTES = 64 * 1024 * 1024
_CACHE_MAX_ITEM = 5 * 1024 * 1024
_cache: "OrderedDict[str, bytes]" = OrderedDict()
_cache_bytes = 0
_lock = threading.Lock()


def fetch(url: str) -> bytes:
    global _cache_bytes
    with _lock:
        if url in _cache:
            _cache.move_to_end(url)
            return _cache[url]
    r = httpx.get(url, timeout=30, follow_redirects=True)
    r.raise_for_status()
    content = r.content
    if len(content) <= _CACHE_MAX_ITEM:
        with _lock:
            _cache[url] = content
            _cache_bytes += len(content)
            while _cache_bytes > _CACHE_MAX_BYTES and _cache:
                _, old = _cache.popitem(last=False)
                _cache_bytes -= len(old)
    return content


# ─── Subida directa del ZIP navegador -> Cloudinary ─────────────────────────
# En Vercel el body de una request no puede pasar ~4.5 MB, así que los ZIP
# grandes se suben directo a Cloudinary (firmado) y el backend los baja de ahí.
def signed_zip_upload_params() -> dict:
    if not enabled():
        return {"enabled": False}
    import time

    ts = int(time.time())
    params = {"timestamp": ts, "folder": ZIP_INBOX}
    signature = cloudinary.utils.api_sign_request(params, settings.CLOUDINARY_API_SECRET)
    return {
        "enabled": True,
        "upload_url": f"https://api.cloudinary.com/v1_1/{settings.CLOUDINARY_CLOUD_NAME}/raw/upload",
        "api_key": settings.CLOUDINARY_API_KEY,
        "timestamp": ts,
        "folder": ZIP_INBOX,
        "signature": signature,
    }


def inbox_zip_url(public_id: str) -> Optional[str]:
    if not enabled() or not public_id.startswith(ZIP_INBOX + "/") or ".." in public_id:
        return None
    _setup()
    url, _ = cloudinary.utils.cloudinary_url(public_id, resource_type="raw", secure=True)
    return url


def delete_inbox_zip(public_id: Optional[str]) -> None:
    if not public_id or not public_id.startswith(ZIP_INBOX + "/") or not enabled():
        return
    try:
        _setup()
        cloudinary.uploader.destroy(public_id, resource_type="raw")
    except Exception:
        log.warning("No se pudo borrar el ZIP temporal %s", public_id, exc_info=True)
