"""Almacenamiento de archivos subidos: Cloudinary (producción) o disco local (dev/tests).

- Si CLOUDINARY_* está configurado y STORAGE_BACKEND != "local", todo archivo
  nuevo va a Cloudinary y en la DB queda la URL https absoluta.
- Si no, se guarda en UPLOAD_DIR y se sirve en /uploads/<nombre> (comportamiento viejo).

Pensado para la migración a Vercel: el disco de una función serverless es
efímero, así que en Vercel los archivos TIENEN que vivir en Cloudinary.
"""
import io
import os
import uuid

import cloudinary
import cloudinary.uploader

from backend.app.core.config import settings

UPLOAD_FOLDER = "clik-uploads"


def cloudinary_enabled() -> bool:
    if settings.STORAGE_BACKEND == "local":
        return False
    return bool(
        settings.CLOUDINARY_CLOUD_NAME
        and settings.CLOUDINARY_API_KEY
        and settings.CLOUDINARY_API_SECRET
    )


def _setup() -> None:
    cloudinary.config(
        cloud_name=settings.CLOUDINARY_CLOUD_NAME,
        api_key=settings.CLOUDINARY_API_KEY,
        api_secret=settings.CLOUDINARY_API_SECRET,
        secure=True,
    )


def _resource_type(mime: str) -> str:
    if mime.startswith("image/"):
        return "image"
    if mime.startswith(("video/", "audio/")):
        # Cloudinary maneja audio como resource_type "video"
        return "video"
    # PDFs y otros documentos: "raw" se entrega siempre (las cuentas free
    # bloquean la entrega de PDFs subidos como "image").
    return "raw"


def upload_to_cloudinary(content: bytes, stored_name: str, mime: str, folder: str = UPLOAD_FOLDER) -> str:
    """Sube bytes a Cloudinary y devuelve la secure_url.

    Se usa el nombre interno (uuid.ext) como public_id para que la URL sea
    estable e idempotente: re-subir el mismo archivo pisa el mismo recurso.
    """
    _setup()
    rtype = _resource_type(mime)
    base, ext = os.path.splitext(stored_name)
    # En "raw" la extensión forma parte del public_id (si no, se pierde).
    public_id = stored_name if rtype == "raw" else base
    result = cloudinary.uploader.upload(
        io.BytesIO(content),
        folder=folder,
        public_id=public_id,
        resource_type=rtype,
        overwrite=True,
        unique_filename=False,
        use_filename=False,
    )
    return result["secure_url"]


def store_file(content: bytes, ext: str, mime: str) -> str:
    """Guarda un archivo nuevo y devuelve la URL pública que va a la DB."""
    stored_name = f"{uuid.uuid4().hex}{ext}"
    if cloudinary_enabled():
        return upload_to_cloudinary(content, stored_name, mime)
    path = os.path.join(settings.UPLOAD_DIR, stored_name)
    with open(path, "wb") as f:
        f.write(content)
    return f"/uploads/{stored_name}"


def is_own_file_url(url: str) -> bool:
    """True si la URL es un archivo subido por este sistema (disco local o nuestro Cloudinary)."""
    if not url:
        return False
    if url.startswith("/uploads/"):
        return True
    cloud = settings.CLOUDINARY_CLOUD_NAME
    return bool(cloud) and url.startswith(f"https://res.cloudinary.com/{cloud}/")
