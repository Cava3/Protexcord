#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${PROTEXCORD_REPO_URL:-https://github.com/Cava3/Protexcord.git}"
REPO_BRANCH="${PROTEXCORD_BRANCH:-main}"
INSTALL_DIR="/opt/protexcord"
ENV_DIR="/etc/protexcord"
ENV_FILE="${ENV_DIR}/protexcord.env"
CARD_FILE="${ENV_DIR}/protexiom_card.json"
NGROK_CONF="${ENV_DIR}/ngrok.yml"
SERVICE_NAME="protexcord"
NGROK_SERVICE_NAME="protexcord-ngrok"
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

is_yes() {
  local val="${1,,}"
  [[ "$val" == "o" || "$val" == "oui" || "$val" == "y" || "$val" == "yes" ]]
}

collect_protexiom_card() {
  local dest_file="$1"
  local tmp_card
  tmp_card="$(mktemp /tmp/protexiom_card.XXXXXX.json)"
  chmod 600 "$tmp_card"

  echo ""
  info "Carte d'accès Somfy Protexiom (obligatoire — 30 codes à 4 chiffres, A1 à F5)"
  echo "Modes de saisie disponibles :"
  echo "  1) Saisie guidée ligne par ligne (A à F, 5 codes de 4 chiffres séparés par des espaces)"
  echo "  2) Importer un fichier JSON existant"
  echo "  3) Coller directement l'objet JSON"

  local card_mode=""
  while [[ "$card_mode" != "1" && "$card_mode" != "2" && "$card_mode" != "3" ]]; do
    card_mode="$(prompt_value "Mode de saisie de la carte (1/2/3)" "1")"
  done

  if [[ "$card_mode" == "1" ]]; then
    local rows=("A" "B" "C" "D" "E" "F")
    local lines_data=""
    for row in "${rows[@]}"; do
      while true; do
        local row_input=""
        row_input="$(prompt_value "Ligne ${row} (${row}1 ${row}2 ${row}3 ${row}4 ${row}5)")"
        local normalized="${row_input//,/ }"
        # shellcheck disable=SC2206
        local codes=($normalized)
        if [[ "${#codes[@]}" -ne 5 ]]; then
          warn "Veuillez saisir exactement 5 codes séparés par des espaces pour la ligne ${row}."
          continue
        fi
        local valid=true
        for code in "${codes[@]}"; do
          if [[ ! "$code" =~ ^[0-9]{4}$ ]]; then
            warn "Code invalide '${code}' : chaque code doit contenir exactement 4 chiffres."
            valid=false
            break
          fi
        done
        if [[ "$valid" == "true" ]]; then
          lines_data+="${row}:${codes[*]}"$'\n'
          break
        fi
      done
    done

    LINES_DATA="$lines_data" "${INSTALL_DIR}/.venv/bin/python" - "$tmp_card" <<'PYEOF'
import json
import os
import sys

out_path = sys.argv[1]
card = {}
for raw_line in os.environ["LINES_DATA"].strip().splitlines():
    row, codes_str = raw_line.split(":", 1)
    for idx, code in enumerate(codes_str.split(), start=1):
        card[f"{row}{idx}"] = code
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(card, fh, indent=2)
    fh.write("\n")
PYEOF
  elif [[ "$card_mode" == "2" ]]; then
    while true; do
      local src_path=""
      src_path="$(prompt_value "Chemin du fichier JSON de la carte")"
      if [[ ! -f "$src_path" ]]; then
        warn "Fichier introuvable : ${src_path}"
        continue
      fi
      if "${INSTALL_DIR}/.venv/bin/python" - "$src_path" "$tmp_card" <<'PYEOF'
import json
import sys
from protexcord.config import ConfigError, parse_card_json, validate_card

src_path, dst_path = sys.argv[1], sys.argv[2]
try:
    with open(src_path, encoding="utf-8") as fh:
        card = parse_card_json(fh.read())
    validate_card(card)
except (OSError, ConfigError) as exc:
    print(f"Carte invalide : {exc}", file=sys.stderr)
    raise SystemExit(1)
with open(dst_path, "w", encoding="utf-8") as fh:
    json.dump(card, fh, indent=2)
    fh.write("\n")
PYEOF
      then
        break
      fi
      warn "Veuillez fournir un fichier JSON valide contenant les 30 codes A1 à F5."
    done
  else
    while true; do
      local raw_json=""
      raw_json="$(prompt_value 'Collez la carte JSON (ex. {"A1":"1234",...,"F5":"5678"})')"
      if RAW_JSON="$raw_json" "${INSTALL_DIR}/.venv/bin/python" - "$tmp_card" <<'PYEOF'
import json
import os
import sys
from protexcord.config import ConfigError, parse_card_json, validate_card

dst_path = sys.argv[1]
try:
    card = parse_card_json(os.environ["RAW_JSON"])
    validate_card(card)
except ConfigError as exc:
    print(f"Carte invalide : {exc}", file=sys.stderr)
    raise SystemExit(1)
with open(dst_path, "w", encoding="utf-8") as fh:
    json.dump(card, fh, indent=2)
    fh.write("\n")
PYEOF
      then
        break
      fi
      warn "JSON invalide ou incomplet (30 codes A1 à F5 de 4 chiffres requis)."
    done
  fi

  $SUDO mkdir -p "$ENV_DIR"
  $SUDO install -m 640 -o root -g "$SERVICE_USER" "$tmp_card" "$dest_file"
  rm -f "$tmp_card"
  info "Carte d'accès enregistrée dans ${dest_file} (droits restreints 640)."
}

install_ngrok() {
  if command -v ngrok >/dev/null 2>&1; then
    info "ngrok est déjà installé ($(command -v ngrok))."
    return 0
  fi

  local arch=""
  arch="$(dpkg --print-architecture 2>/dev/null || uname -m)"
  local url=""
  case "$arch" in
    armhf|armv7l|armv6l)
      url="https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm.tgz"
      ;;
    arm64|aarch64)
      url="https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-arm64.tgz"
      ;;
    amd64|x86_64)
      url="https://bin.equinox.io/c/bNyj1mQVY4c/ngrok-v3-stable-linux-amd64.tgz"
      ;;
    *)
      warn "Architecture '${arch}' non reconnue pour l'installation automatique de ngrok."
      warn "Installez ngrok manuellement dans /usr/local/bin/ngrok."
      return 1
      ;;
  esac

  info "Téléchargement et installation de ngrok (${arch})..."
  local tmp_tgz
  tmp_tgz="$(mktemp /tmp/ngrok.XXXXXX.tgz)"
  if curl -fsSL "$url" -o "$tmp_tgz" && $SUDO tar -xzf "$tmp_tgz" -C /usr/local/bin ngrok; then
    $SUDO chmod 755 /usr/local/bin/ngrok
    rm -f "$tmp_tgz"
    info "ngrok installé dans /usr/local/bin/ngrok."
    return 0
  fi

  rm -f "$tmp_tgz"
  warn "Échec du téléchargement automatique de ngrok. Installez-le manuellement dans /usr/local/bin/ngrok."
  return 1
}

info "Installation de Protexcord..."

if [[ ! -r /dev/tty && ! -t 0 ]]; then
  error "Aucun terminal interactif disponible pour saisir la configuration."
  exit 1
fi

info "Installation des paquets système requis..."
$SUDO apt-get update -qq
$SUDO apt-get install -y -qq python3 python3-venv python3-pip git dnsmasq iproute2 curl tar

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
echo "Canaux de notification disponibles :"
echo "  1) Discord uniquement"
echo "  2) WhatsApp (Twilio + ngrok) uniquement"
echo "  3) Discord et WhatsApp"

CHANNEL_CHOICE=""
while [[ "$CHANNEL_CHOICE" != "1" && "$CHANNEL_CHOICE" != "2" && "$CHANNEL_CHOICE" != "3" ]]; do
  CHANNEL_CHOICE="$(prompt_value "Choix du canal (1/2/3)" "1")"
done

DISCORD_ENABLED="false"
WHATSAPP_ENABLED="false"
if [[ "$CHANNEL_CHOICE" == "1" || "$CHANNEL_CHOICE" == "3" ]]; then
  DISCORD_ENABLED="true"
fi
if [[ "$CHANNEL_CHOICE" == "2" || "$CHANNEL_CHOICE" == "3" ]]; then
  WHATSAPP_ENABLED="true"
fi

DISCORD_BOT_TOKEN=""
DISCORD_TARGET_TYPE="channel"
DISCORD_TARGET_ID=""

if [[ "$DISCORD_ENABLED" == "true" ]]; then
  echo ""
  info "Configuration Discord"
  while [[ -z "$DISCORD_BOT_TOKEN" ]]; do
    DISCORD_BOT_TOKEN="$(prompt_secret "Token du bot Discord (saisie masquée)")"
    if [[ -z "$DISCORD_BOT_TOKEN" ]]; then
      warn "Le token du bot Discord est obligatoire."
    fi
  done

  DISCORD_TARGET_TYPE=""
  while [[ "$DISCORD_TARGET_TYPE" != "channel" && "$DISCORD_TARGET_TYPE" != "user" ]]; do
    DISCORD_TARGET_TYPE="$(prompt_value "Destination des alertes Discord (channel ou user)" "channel")"
    DISCORD_TARGET_TYPE="${DISCORD_TARGET_TYPE,,}"
    if [[ "$DISCORD_TARGET_TYPE" != "channel" && "$DISCORD_TARGET_TYPE" != "user" ]]; then
      warn "Veuillez saisir 'channel' (salon) ou 'user' (message privé)."
    fi
  done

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
fi

TWILIO_ACCOUNT_SID=""
TWILIO_AUTH_TOKEN=""
TWILIO_WHATSAPP_FROM=""
WHATSAPP_RECIPIENTS=""
TWILIO_CONTENT_SID=""
TWILIO_WEBHOOK_PORT="8080"
NGROK_AUTHTOKEN=""
NGROK_DOMAIN=""
NGROK_ENABLED="false"

if [[ "$WHATSAPP_ENABLED" == "true" ]]; then
  echo ""
  info "Configuration WhatsApp (Twilio + ngrok)"
  while [[ -z "$TWILIO_ACCOUNT_SID" ]]; do
    TWILIO_ACCOUNT_SID="$(prompt_value "Twilio Account SID (ex. AC...)")"
    if [[ -z "$TWILIO_ACCOUNT_SID" ]]; then
      warn "TWILIO_ACCOUNT_SID est obligatoire."
    fi
  done

  while [[ -z "$TWILIO_AUTH_TOKEN" ]]; do
    TWILIO_AUTH_TOKEN="$(prompt_secret "Twilio Auth Token (saisie masquée)")"
    if [[ -z "$TWILIO_AUTH_TOKEN" ]]; then
      warn "TWILIO_AUTH_TOKEN est obligatoire."
    fi
  done

  while [[ -z "$TWILIO_WHATSAPP_FROM" ]]; do
    TWILIO_WHATSAPP_FROM="$(prompt_value "Numéro expéditeur Twilio WhatsApp" "whatsapp:+14155238886")"
  done

  while [[ -z "$WHATSAPP_RECIPIENTS" ]]; do
    WHATSAPP_RECIPIENTS="$(prompt_value "Destinataire(s) WhatsApp E.164 (séparés par des virgules, ex. +33612345678)")"
    if [[ -z "$WHATSAPP_RECIPIENTS" ]]; then
      warn "Au moins un numéro destinataire est obligatoire."
    fi
  done

  TWILIO_CONTENT_SID="$(prompt_value "Twilio Content SID pour alertes hors fenêtre 24h (optionnel)" "")"
  TWILIO_WEBHOOK_PORT="$(prompt_value "Port local du serveur webhook Twilio" "8080")"
  if [[ ! "$TWILIO_WEBHOOK_PORT" =~ ^[0-9]+$ ]]; then
    warn "Port invalide, utilisation de 8080."
    TWILIO_WEBHOOK_PORT="8080"
  fi

  NGROK_ENABLED="true"
  install_ngrok || true
  while [[ -z "$NGROK_AUTHTOKEN" ]]; do
    NGROK_AUTHTOKEN="$(prompt_secret "Token d'authentification ngrok (authtoken, saisie masquée)")"
    if [[ -z "$NGROK_AUTHTOKEN" ]]; then
      warn "Le token ngrok est obligatoire pour exposer le webhook Twilio."
    fi
  done
  NGROK_DOMAIN="$(prompt_value "Domaine statique ngrok (optionnel, ex. mon-pi.ngrok-free.app)" "")"
fi

echo ""
info "Configuration de la centrale Somfy Protexiom"
PROTEXIOM_HOST="$(prompt_value "IP fixe de la centrale Protexiom (vide = auto-découverte DHCP)" "")"
POLL_INTERVAL="$(prompt_value "Intervalle de scrutation en secondes" "5")"
if [[ ! "$POLL_INTERVAL" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  warn "Valeur invalide, utilisation de 5 secondes."
  POLL_INTERVAL="5"
fi

PROTEXIOM_PASSWORD=""
while [[ -z "$PROTEXIOM_PASSWORD" ]]; do
  PROTEXIOM_PASSWORD="$(prompt_secret "Mot de passe utilisateur de la centrale Protexiom (saisie masquée)")"
  if [[ -z "$PROTEXIOM_PASSWORD" ]]; then
    warn "Le mot de passe de la centrale est obligatoire."
  fi
done

collect_protexiom_card "$CARD_FILE"

CYCLIC_TEST_INTERVAL_HOURS="$(prompt_value "Intervalle du test cyclique en heures (0 = désactivé)" "24")"
if [[ ! "$CYCLIC_TEST_INTERVAL_HOURS" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  warn "Valeur invalide, utilisation de 24 heures."
  CYCLIC_TEST_INTERVAL_HOURS="24"
fi

info "Écriture de la configuration dans ${ENV_FILE}..."
$SUDO mkdir -p "$ENV_DIR"
$SUDO tee "$ENV_FILE" >/dev/null <<EOF
# Généré par scripts/install.sh
DISCORD_ENABLED=${DISCORD_ENABLED}
DISCORD_BOT_TOKEN=${DISCORD_BOT_TOKEN}
DISCORD_TARGET_TYPE=${DISCORD_TARGET_TYPE}
DISCORD_TARGET_ID=${DISCORD_TARGET_ID}

WHATSAPP_ENABLED=${WHATSAPP_ENABLED}
TWILIO_ACCOUNT_SID=${TWILIO_ACCOUNT_SID}
TWILIO_AUTH_TOKEN=${TWILIO_AUTH_TOKEN}
TWILIO_WHATSAPP_FROM=${TWILIO_WHATSAPP_FROM}
WHATSAPP_RECIPIENTS=${WHATSAPP_RECIPIENTS}
TWILIO_CONTENT_SID=${TWILIO_CONTENT_SID}
TWILIO_VALIDATE_SIGNATURE=true
TWILIO_WEBHOOK_HOST=127.0.0.1
TWILIO_WEBHOOK_PORT=${TWILIO_WEBHOOK_PORT}
TWILIO_WEBHOOK_PATH=/webhooks/twilio/whatsapp

NGROK_ENABLED=${NGROK_ENABLED}
NGROK_API_URL=http://127.0.0.1:4040
NGROK_DOMAIN=${NGROK_DOMAIN}
NGROK_CHECK_INTERVAL=15
WHATSAPP_WEBHOOK_PUBLIC_URL=
WHATSAPP_WEBHOOK_STATE_FILE=/var/lib/protexcord/ngrok_state.json

PROTEXIOM_HOST=${PROTEXIOM_HOST}
PROTEXIOM_PORT=80
PROTEXIOM_USE_HTTPS=false
DHCP_LEASES_FILE=/var/lib/misc/dnsmasq.leases
POLL_INTERVAL=${POLL_INTERVAL}
REQUEST_TIMEOUT=5
OFFLINE_THRESHOLD=3

# Authentification obligatoire (carte matricielle A1-F5)
PROTEXIOM_PASSWORD=${PROTEXIOM_PASSWORD}
PROTEXIOM_CARD_FILE=${CARD_FILE}
PROTEXIOM_CARD_JSON=
PROTEXIOM_FETCH_DETAILS=true
PROTEXIOM_DETAILS_INTERVAL=60

# Notifications et test cyclique
CYCLIC_TEST_INTERVAL_HOURS=${CYCLIC_TEST_INTERVAL_HOURS}
NOTIF_PREFS_FILE=/var/lib/protexcord/notifications.json

LOG_LEVEL=INFO
EOF
$SUDO chown root:"$SERVICE_USER" "$ENV_FILE"
$SUDO chmod 640 "$ENV_FILE"

if [[ "$WHATSAPP_ENABLED" == "true" ]]; then
  info "Écriture de la configuration ngrok dans ${NGROK_CONF}..."
  {
    printf 'version: "2"\n'
    printf 'authtoken: %s\n' "$NGROK_AUTHTOKEN"
    printf 'web_addr: 127.0.0.1:4040\n'
    printf 'tunnels:\n'
    printf '  protexcord-whatsapp:\n'
    printf '    proto: http\n'
    printf '    addr: 127.0.0.1:%s\n' "$TWILIO_WEBHOOK_PORT"
    if [[ -n "$NGROK_DOMAIN" ]]; then
      printf '    domain: %s\n' "$NGROK_DOMAIN"
    fi
  } | $SUDO tee "$NGROK_CONF" >/dev/null
  $SUDO chown root:"$SERVICE_USER" "$NGROK_CONF"
  $SUDO chmod 640 "$NGROK_CONF"
fi

$SUDO chown -R root:root "$INSTALL_DIR"

info "Validation de la configuration..."
$SUDO "${INSTALL_DIR}/.venv/bin/protexcord" --env-file "$ENV_FILE" --check

if [[ "$WHATSAPP_ENABLED" == "true" ]]; then
  info "Installation du service systemd ngrok (${NGROK_SERVICE_NAME})..."
  $SUDO install -m 644 "${INSTALL_DIR}/systemd/${NGROK_SERVICE_NAME}.service" "/etc/systemd/system/${NGROK_SERVICE_NAME}.service"
fi

info "Installation du service systemd (${SERVICE_NAME})..."
$SUDO install -m 644 "${INSTALL_DIR}/systemd/${SERVICE_NAME}.service" "/etc/systemd/system/${SERVICE_NAME}.service"
$SUDO systemctl daemon-reload
if [[ "$WHATSAPP_ENABLED" == "true" ]]; then
  $SUDO systemctl enable "$NGROK_SERVICE_NAME" >/dev/null
fi
$SUDO systemctl enable "$SERVICE_NAME" >/dev/null

echo ""
START_NOW="$(prompt_value "Démarrer Protexcord maintenant ? (o/n)" "o")"
if is_yes "$START_NOW"; then
  if [[ "$WHATSAPP_ENABLED" == "true" ]]; then
    info "Démarrage du tunnel ngrok (${NGROK_SERVICE_NAME})..."
    $SUDO systemctl restart "$NGROK_SERVICE_NAME" || \
      warn "Impossible de démarrer ${NGROK_SERVICE_NAME} maintenant."
    sleep 2
    info "Récupération et envoi de l'URL webhook Twilio au destinataire WhatsApp..."
    if ! $SUDO -u "$SERVICE_USER" "${INSTALL_DIR}/.venv/bin/protexcord" \
      --env-file "$ENV_FILE" --notify-webhook --webhook-timeout 25; then
      warn "L'envoi automatique de l'URL webhook n'a pas abouti (pensez à rejoindre le sandbox Twilio ou configurer TWILIO_CONTENT_SID)."
      warn "Vous pourrez relancer : sudo -u ${SERVICE_USER} ${INSTALL_DIR}/.venv/bin/protexcord --env-file ${ENV_FILE} --notify-webhook"
    fi
  fi

  $SUDO systemctl restart "$SERVICE_NAME"
  sleep 2
  $SUDO systemctl --no-pager --lines=10 status "$SERVICE_NAME" || true
  echo ""
  info "Protexcord est démarré et configuré pour se relancer automatiquement au boot."
else
  echo ""
  info "Installation terminée ! Pour lancer Protexcord :"
  if [[ "$WHATSAPP_ENABLED" == "true" ]]; then
    echo "  sudo systemctl start ${NGROK_SERVICE_NAME}"
  fi
  echo "  sudo systemctl start ${SERVICE_NAME}"
fi

echo ""
info "Commandes utiles :"
echo "  Logs en direct  : sudo journalctl -u ${SERVICE_NAME} -f"
if [[ "$WHATSAPP_ENABLED" == "true" ]]; then
  echo "  Logs ngrok      : sudo journalctl -u ${NGROK_SERVICE_NAME} -f"
  echo "  Envoyer webhook : sudo -u ${SERVICE_USER} ${INSTALL_DIR}/.venv/bin/protexcord --env-file ${ENV_FILE} --notify-webhook"
fi
echo "  Diagnostic IP   : sudo ${INSTALL_DIR}/.venv/bin/protexcord --probe"
echo "  Configuration   : sudo nano ${ENV_FILE}"
echo "  Redémarrage     : sudo systemctl restart ${SERVICE_NAME}"
