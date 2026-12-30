"""Utilitaires de persistance JSON atomique pour Protexcord."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def read_json_file(path: Path) -> Any | None:
    """Lit un fichier JSON si présent et valide, sinon retourne ``None``."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Impossible de lire %s (%s).", path, exc)
        return None


def write_json_atomic(path: Path, data: Any, *, prefix: str = ".protexcord_") -> bool:
    """Écrit ``data`` en JSON de façon atomique (fichier temporaire + ``os.replace``)."""
    encoded = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=prefix,
            suffix=".tmp",
            dir=str(path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(encoded)
            os.replace(tmp_name, path)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return True
    except OSError as exc:
        logger.error("Impossible d'enregistrer %s : %s", path, exc)
        return False


def remove_file_quiet(path: Path) -> None:
    """Supprime un fichier s'il existe, sans lever d'erreur."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Impossible de supprimer %s : %s", path, exc)
