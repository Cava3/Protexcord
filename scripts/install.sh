#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${PROTEXCORD_REPO_URL:-https://github.com/Cava3/Protexcord.git}"
REPO_BRANCH="${PROTEXCORD_BRANCH:-main}"
INSTALL_DIR="/opt/protexcord"
ENV_DIR="/etc/protexcord"
ENV_FILE="${ENV_DIR}/protexcord.env"
SERVICE_NAME="protexcord"
SERVICE_USER="protexcord"
ETH_IFACE="${PROTEXCORD_ETH_IFACE:-eth0}"
ETH_IP="192.168.50.1"
ETH_PREFIX="24"
DHCP_START="192.168.50.10"
DHCP_END="192.168.50.20"
DNSMASQ_CONF="/etc/dnsmasq.d/protexcord.conf"

# Couleurs simples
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

# Permet la saisie interactive même quand le script est lancé via `curl ... | bash`
TTY_INPUT="/dev/stdin"
if [[ ! -t 0 && -r /dev/tty ]]; then
  TTY_INPUT="/dev/tty"
fi

prompt_value() {
  local prompt_text="$1"
  local default_val="${2:-}"
  local reply=""
  if [[ -n "$default_val" ]]; then
    read -r -p "${prompt_text} [${default_val}] : " reply < "$TTY_INPUT"
    printf '%s' "${reply:-$default_val}"
  else
    read -r -p "${prompt_text} : " reply < "$TTY_INPUT"
    printf '%s' "$reply"
  fi
}

prompt_secret() {
  local prompt_text="$1"
  local reply=""
  read -r -s -p "${prompt_text} : " reply < "$TTY_INPUT"
  echo "" >&2
  printf '%s' "$reply"
}

info "Installation de Protexcord..."

if [[ ! -r /dev/tty && ! -t 0 ]]; then
  error "Aucun terminal interactif disponible pour saisir la configuration."
  exit 1
fi

info "Installation des paquets système requis..."
$SUDO apt-get update -qq
$SUDO apt-get install -y -qq python3 python3-venv python3-pip git dnsmasq iproute2

info "Configuration de l'interface Ethernet directe (${ETH_IFACE} -> ${ETH_IP}/${ETH_PREFIX})..."
configure_eth_static() {
  if command -v nmcli >/dev/null 2>&1 && systemctl is-active --quiet NetworkManager 2>/dev/null; then
    local conn_name="protexiom-${ETH_IFACE}"
    if $SUDO nmcli -t -f NAME connection show | grep -qx "$conn_name"; then
      $SUDO nmcli connection modify "$conn_name" \
        connection.interface-name "$ETH_IFACE" \
        ipv4.method manual \
        ipv4.addresses "${ETH_IP}/${ETH_PREFIX}" \
        ipv4.never-default yes \
        ipv6.method ignore \
        connection.autoconnect yes
    else
      $SUDO nmcli connection add \
        type ethernet \
        ifname "$ETH_IFACE" \
        con-name "$conn_name" \
        ipv4.method manual \
        ipv4.addresses "${ETH_IP}/${ETH_PREFIX}" \
        ipv4.never-default yes \
        ipv6.method ignore \
        connection.autoconnect yes
    fi
    $SUDO nmcli connection up "$conn_name" >/dev/null 2>&1 || \
      warn "Impossible d'activer ${conn_name} maintenant (câble non branché ?). Elle s'activera automatiquement au branchement/redémarrage."
    info "NetworkManager configuré (${conn_name})."
  elif [[ -f /etc/dhcpcd.conf ]]; then
    if ! grep -q "# Protexcord start" /etc/dhcpcd.conf; then
      $SUDO tee -a /etc/dhcpcd.conf >/dev/null <<EOF

# Protexcord start
interface ${ETH_IFACE}
static ip_address=${ETH_IP}/${ETH_PREFIX}
nogateway
# Protexcord end
EOF
      $SUDO systemctl restart dhcpcd 2>/dev/null || \
        warn "Redémarrage de dhcpcd différé."
    fi
    info "dhcpcd configuré pour ${ETH_IFACE}."
  else
    warn "Ni NetworkManager ni dhcpcd détecté. Configurez manuellement ${ETH_IFACE} en ${ETH_IP}/${ETH_PREFIX}."
  fi
}

configure_eth_static

info "Configuration du serveur DHCP dnsmasq (isolé sur ${ETH_IFACE}, DNS désactivé)..."
$SUDO tee "$DNSMASQ_CONF" >/dev/null <<EOF
# Généré par Protexcord - DHCP isolé pour Somfy Protexiom
interface=${ETH_IFACE}
bind-dynamic
port=0
dhcp-authoritative
dhcp-range=${DHCP_START},${DHCP_END},255.255.255.0,24h
dhcp-leasefile=/var/lib/misc/dnsmasq.leases
EOF
$SUDO touch /var/lib/misc/dnsmasq.leases
$SUDO systemctl enable dnsmasq >/dev/null 2>&1 || true
$SUDO systemctl restart dnsmasq || \
  warn "dnsmasq n'a pas pu démarrer immédiatement (normal si ${ETH_IFACE} est débranchée)."

if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  info "Création de l'utilisateur système ${SERVICE_USER}..."
  $SUDO useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

if [[ -d "${INSTALL_DIR}/.git" ]]; then
  info "Mise à jour du dépôt existant dans ${INSTALL_DIR}..."
  $SUDO git -C "$INSTALL_DIR" fetch --quiet origin "$REPO_BRANCH"
  $SUDO git -C "$INSTALL_DIR" checkout --quiet "$REPO_BRANCH"
  $SUDO git -C "$INSTALL_DIR" pull --ff-only --quiet origin "$REPO_BRANCH"
else
  info "Clonage de ${REPO_URL} dans ${INSTALL_DIR}..."
  $SUDO rm -rf "$INSTALL_DIR"
  $SUDO git clone --branch "$REPO_BRANCH" --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

info "Création de l'environnement virtuel Python et installation des dépendances..."
$SUDO python3 -m venv "${INSTALL_DIR}/.venv"
$SUDO "${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip >/dev/null
$SUDO "${INSTALL_DIR}/.venv/bin/pip" install "$INSTALL_DIR" >/dev/null

# --- Saisie interactive de la configuration ---
echo ""
info "Configuration de Protexcord"
echo "------------------------------------------------------------"

DISCORD_BOT_TOKEN=""
while [[ -z "$DISCORD_BOT_TOKEN" ]]; do
  DISCORD_BOT_TOKEN="$(prompt_secret "Token du bot Discord (saisie masquée)")"
  if [[ -z "$DISCORD_BOT_TOKEN" ]]; then
    warn "Le token du bot Discord est obligatoire."
  fi
done

DISCORD_TARGET_TYPE=""
while [[ "$DISCORD_TARGET_TYPE" != "channel" && "$DISCORD_TARGET_TYPE" != "user" ]]; do
  DISCORD_TARGET_TYPE="$(prompt_value "Destination des alertes (channel ou user)" "channel")"
  DISCORD_TARGET_TYPE="${DISCORD_TARGET_TYPE,,}"
  if [[ "$DISCORD_TARGET_TYPE" != "channel" && "$DISCORD_TARGET_TYPE" != "user" ]]; then
    warn "Veuillez saisir 'channel' (salon) ou 'user' (message privé)."
  fi
done

DISCORD_TARGET_ID=""
while [[ ! "$DISCORD_TARGET_ID" =~ ^[0-9]+$ ]]; do
  if [[ "$DISCORD_TARGET_TYPE" == "channel" ]]; then
    DISCORD_TARGET_ID="$(prompt_value "ID numérique du salon Discord")"
  else
    DISCORD_TARGET_ID="$(prompt_value "ID numérique de l'utilisateur Discord")"
  fi
  if [[ ! "$DISCORD_TARGET_ID" =~ ^[0-9]+$ ]]; then
    warn "L'ID Discord doit contenir uniquement des chiffres."
  fi
done

PROTEXIOM_HOST="$(prompt_value "IP fixe de la centrale Protexiom (vide = auto-découverte DHCP)" "")"
POLL_INTERVAL="$(prompt_value "Intervalle de scrutation en secondes" "5")"
if [[ ! "$POLL_INTERVAL" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  warn "Valeur invalide, utilisation de 5 secondes."
  POLL_INTERVAL="5"
fi

info "Écriture de la configuration dans ${ENV_FILE}..."
$SUDO mkdir -p "$ENV_DIR"
$SUDO tee "$ENV_FILE" >/dev/null <<EOF
# Généré par scripts/install.sh
DISCORD_BOT_TOKEN=${DISCORD_BOT_TOKEN}
DISCORD_TARGET_TYPE=${DISCORD_TARGET_TYPE}
DISCORD_TARGET_ID=${DISCORD_TARGET_ID}

PROTEXIOM_HOST=${PROTEXIOM_HOST}
PROTEXIOM_PORT=80
PROTEXIOM_USE_HTTPS=false
DHCP_LEASES_FILE=/var/lib/misc/dnsmasq.leases
POLL_INTERVAL=${POLL_INTERVAL}
REQUEST_TIMEOUT=5
OFFLINE_THRESHOLD=3

# Optionnel : authentification carte (voir README.md)
PROTEXIOM_PASSWORD=
PROTEXIOM_CARD_FILE=
PROTEXIOM_CARD_JSON=
PROTEXIOM_FETCH_DETAILS=false

LOG_LEVEL=INFO
EOF
$SUDO chown root:"$SERVICE_USER" "$ENV_FILE"
$SUDO chmod 640 "$ENV_FILE"
$SUDO chown -R root:root "$INSTALL_DIR"

info "Validation de la configuration..."
$SUDO "${INSTALL_DIR}/.venv/bin/protexcord" --env-file "$ENV_FILE" --check

info "Installation du service systemd (${SERVICE_NAME})..."
$SUDO install -m 644 "${INSTALL_DIR}/systemd/protexcord.service" "/etc/systemd/system/${SERVICE_NAME}.service"
$SUDO systemctl daemon-reload
$SUDO systemctl enable "$SERVICE_NAME" >/dev/null

echo ""
START_NOW="$(prompt_value "Démarrer Protexcord maintenant ? (o/n)" "o")"
if [[ "${START_NOW,,}" == "o" || "${START_NOW,,}" == "oui" || "${START_NOW,,}" == "y" || "${START_NOW,,}" == "yes" ]]; then
  $SUDO systemctl restart "$SERVICE_NAME"
  sleep 2
  $SUDO systemctl --no-pager --lines=10 status "$SERVICE_NAME" || true
  echo ""
  info "Protexcord est démarré et configuré pour se relancer automatiquement au boot."
else
  echo ""
  info "Installation terminée ! Pour lancer Protexcord :"
  echo "  sudo systemctl start ${SERVICE_NAME}"
fi

echo ""
info "Commandes utiles :"
echo "  Logs en direct  : sudo journalctl -u ${SERVICE_NAME} -f"
echo "  Diagnostic IP   : sudo ${INSTALL_DIR}/.venv/bin/protexcord --probe"
echo "  Configuration   : sudo nano ${ENV_FILE}"
echo "  Redémarrage     : sudo systemctl restart ${SERVICE_NAME}"
