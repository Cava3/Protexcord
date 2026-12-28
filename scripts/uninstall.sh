#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="protexcord"
NGROK_SERVICE_NAME="protexcord-ngrok"
INSTALL_DIR="/opt/protexcord"
ENV_DIR="/etc/protexcord"
DNSMASQ_CONF="/etc/dnsmasq.d/protexcord.conf"

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Exécutez ce script avec sudo." >&2
  exit 1
fi

echo "Arrêt et suppression du service ${SERVICE_NAME}..."
systemctl disable --now "$SERVICE_NAME" 2>/dev/null || true
rm -f "/etc/systemd/system/${SERVICE_NAME}.service"

echo "Arrêt et suppression du service ${NGROK_SERVICE_NAME} (si présent)..."
systemctl disable --now "$NGROK_SERVICE_NAME" 2>/dev/null || true
rm -f "/etc/systemd/system/${NGROK_SERVICE_NAME}.service"

systemctl daemon-reload

echo "Suppression de la configuration dnsmasq Protexcord..."
rm -f "$DNSMASQ_CONF"
systemctl restart dnsmasq 2>/dev/null || true

echo "Suppression des fichiers dans ${INSTALL_DIR}..."
rm -rf "$INSTALL_DIR"

echo "Configuration conservée dans ${ENV_DIR} (supprimez manuellement si souhaité)."
echo "Désinstallation terminée."
