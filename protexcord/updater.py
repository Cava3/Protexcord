"""Mise à jour de Protexcord (avec choix optionnel d'un hash de commit Git)."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_COMMIT_HASH_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
DEFAULT_INSTALL_DIR = Path("/opt/protexcord")
DEFAULT_BRANCH = "main"


class UpdateError(RuntimeError):
    """Erreur survenue pendant la mise à jour de Protexcord."""


def validate_commit_ref(commit_ref: str) -> str:
    """Valide un début de hash de commit Git (4 à 40 caractères hexadécimaux)."""
    cleaned = commit_ref.strip()
    if not _COMMIT_HASH_RE.match(cleaned):
        raise UpdateError(
            f"Hash de commit invalide : {commit_ref!r} "
            "(attendu : 4 à 40 caractères hexadécimaux, ex. 9705a64)."
        )
    return cleaned.lower()


def _run_cmd(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise UpdateError(f"Commande échouée ({' '.join(cmd)}) : {detail}")
    return proc


def detect_repo_dir(preferred: Path = DEFAULT_INSTALL_DIR) -> Path:
    """Détecte le dépôt Git à mettre à jour."""
    if (preferred / ".git").is_dir():
        return preferred
    local_root = Path(__file__).resolve().parent.parent
    if (local_root / ".git").is_dir():
        return local_root
    raise UpdateError(
        f"Aucun dépôt Git trouvé dans {preferred} ni dans {local_root}."
    )


def perform_update(
    commit_ref: str | None = None,
    *,
    repo_dir: Path | None = None,
    branch: str = DEFAULT_BRANCH,
    restart_service: bool = True,
) -> str:
    """Met à jour le dépôt vers ``branch`` ou un commit précis, réinstalle et redémarre."""
    target_dir = repo_dir if repo_dir is not None else detect_repo_dir()
    if not (target_dir / ".git").is_dir():
        raise UpdateError(f"Dépôt Git introuvable dans {target_dir}.")

    clean_hash = validate_commit_ref(commit_ref) if commit_ref else None

    logger.info("Récupération des mises à jour dans %s...", target_dir)
    _run_cmd(["git", "-C", str(target_dir), "fetch", "--all", "--prune", "--quiet"])

    if clean_hash:
        resolved = _run_cmd(
            ["git", "-C", str(target_dir), "rev-parse", "--verify", f"{clean_hash}^{{commit}}"]
        ).stdout.strip()
        logger.info("Basculement vers le commit %s...", resolved[:12])
        _run_cmd(["git", "-C", str(target_dir), "checkout", "--detach", resolved])
    else:
        logger.info("Mise à jour vers la branche %s...", branch)
        _run_cmd(["git", "-C", str(target_dir), "checkout", branch])
        _run_cmd(["git", "-C", str(target_dir), "pull", "--ff-only", "origin", branch])
        resolved = _run_cmd(
            ["git", "-C", str(target_dir), "rev-parse", "HEAD"]
        ).stdout.strip()

    python_bin = target_dir / ".venv" / "bin" / "python"
    pip_python = str(python_bin) if python_bin.is_file() else sys.executable
    logger.info("Réinstallation du paquet Python...")
    _run_cmd([pip_python, "-m", "pip", "install", "--quiet", str(target_dir)])

    if restart_service:
        systemctl = subprocess.run(
            ["which", "systemctl"],
            capture_output=True,
            text=True,
            check=False,
        )
        if systemctl.returncode == 0:
            for svc in ("protexcord-ngrok", "protexcord"):
                check = subprocess.run(
                    ["systemctl", "is-enabled", "--quiet", svc],
                    check=False,
                )
                if check.returncode == 0:
                    logger.info("Redémarrage du service %s...", svc)
                    _run_cmd(["systemctl", "restart", svc])

    return resolved
