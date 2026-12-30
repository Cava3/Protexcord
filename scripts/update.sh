#!/usr/bin/env bash
set -euo pipefail

COMMIT_REF="${1:-}"
INSTALL_DIR="${PROTEXCORD_INSTALL_DIR:-/opt/protexcord}"
BRANCH="${PROTEXCORD_BRANCH:-main}"
SERVICE_NAME="protexcord"
NGROK_SERVICE_NAME="protexcord-ngrok"

GREEN="\033[0;32m"
YELLOW="\033[1;33m"
RED="\033[0;31m"
NC="\033[0m"

info()  { printf "%b[INFO]%b %s\n" "$GREEN" "$NC" "$*"; }
warn()  { printf "%b[WARN]%b %s\n" "$YELLOW" "$NC" "$*"; }
error() { printf "%b[ERREUR]%b %s\n" "$RED" "$NC" "$*" >&2; }

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  if command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
  else
    error "Ce script doit être exécuté en root ou avec sudo."
    exit 1
  fi
else
  SUDO=""
fi

if [[ ! -d "${INSTALL_DIR}/.git" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  if [[ -d "${SCRIPT_DIR}/.git" ]]; then
    INSTALL_DIR="$SCRIPT_DIR"
  else
    error "Dépôt Git introuvable dans ${INSTALL_DIR}."
    exit 1
  fi
fi

if [[ -n "$COMMIT_REF" ]]; then
  if [[ ! "$COMMIT_REF" =~ ^[0-9a-fA-F]{4,40}$ ]]; then
    error "Hash de commit invalide : '${COMMIT_REF}' (4 à 40 caractères hexadécimaux attendus)."
    exit 1
  fi
fi

info "Récupération des mises à jour dans ${INSTALL_DIR}..."
$SUDO git -C "$INSTALL_DIR" fetch --all --prune --quiet

if [[ -n "$COMMIT_REF" ]]; then
  TARGET_COMMIT="$($SUDO git -C "$INSTALL_DIR" rev-parse --verify "${COMMIT_REF}^{commit}")"
  info "Basculement vers le commit ${TARGET_COMMIT:0:12}..."
  $SUDO git -C "$INSTALL_DIR" checkout --detach "$TARGET_COMMIT"
else
  info "Mise à jour vers la branche ${BRANCH}..."
  $SUDO git -C "$INSTALL_DIR" checkout "$BRANCH"
  $SUDO git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
  TARGET_COMMIT="$($SUDO git -C "$INSTALL_DIR" rev-parse HEAD)"
fi

if [[ -x "${INSTALL_DIR}/.venv/bin/python" ]]; then
  info "Réinstallation des dépendances Python..."
  $SUDO "${INSTALL_DIR}/.venv/bin/python" -m pip install --quiet "$INSTALL_DIR"
else
  warn "Environnement virtuel absent dans ${INSTALL_DIR}/.venv — étape pip ignorée."
fi

if command -v systemctl >/dev/null 2>&1; then
  for svc in "$NGROK_SERVICE_NAME" "$SERVICE_NAME"; do
    if systemctl is-enabled --quiet "$svc" 2>/dev/null; then
      info "Redémarrage de ${svc}..."
      $SUDO systemctl restart "$svc"
    fi
  done
fi

info "Protexcord mis à jour vers le commit ${TARGET_COMMIT:0:12}."
