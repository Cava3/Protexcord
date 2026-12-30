# AGENTS.md — Protexcord

Guide rapide pour les agents IA et contributeurs travaillant sur **Protexcord**.

## Objectif

Remplacer l'alerte GSM 2G (fin de vie en France) d'une centrale **Somfy Protexiom** par une passerelle IP locale vers **Discord** et/ou **WhatsApp (Twilio + ngrok)**, tournant sur un **Raspberry Pi 2 B** (ou compatible Linux).

- Mode **direct** : interface `eth0` en IP statique `192.168.50.1/24` + serveur DHCP `dnsmasq` dédié (DNS désactivé, `port=0`).
- Mode **network** : connexion à une centrale déjà sur le LAN existant (sans toucher `eth0` ni `dnsmasq`), avec auto-détection (`--discover`).
- Interface internet (`wlan0` dongle Wi-Fi USB ou autre) : laissée intacte par l'installeur.
- Cible matérielle : ARMv7, 1 Go RAM → **pas de Docker obligatoire**, Python 3 léger + `venv` + `systemd`.

## Architecture du dépôt

```text
protexcord/
├── __init__.py
├── __main__.py
├── config.py        # Chargement et validation de la config (env / protexcord.env)
├── state.py         # Modèles AlarmStatus, ElementStatus, AlarmEvent, Severity + diffing
├── storage.py       # Persistance JSON atomique (read/write/remove)
├── queue.py         # File d'attente persistée pour retry après coupure réseau
├── notifications.py # Types de notifications (incl. internet, systeme) + préférences JSON
├── commands.py      # Parseur et routeur de commandes commun (Discord / WhatsApp)
├── formatting.py    # Formatage texte / Markdown WhatsApp et rapports capteurs/batteries
├── system_info.py   # Collecte infos Raspberry Pi (température CPU, RAM, disque, réseau)
├── discovery.py     # Auto-découverte LAN (noms .local, OUI Somfy ARP, scan /24)
├── ngrok.py         # Surveillance du tunnel ngrok et suivi d'URL webhook Twilio
├── protexiom.py     # Client HTTP async : status.xml, auth carte obligatoire, pilotage zones
├── updater.py       # Mise à jour Git / pip / systemctl (branche ou hash de commit)
├── service.py       # ServiceRunner : scrutation, silence persisté, file retry, santé Pi
├── main.py          # CLI (--check, --probe, --discover, --notify-webhook, --update)
└── notifiers/
    ├── base.py      # Interface Notifier (Protocol)
    ├── manager.py   # MultiNotifier (fanout non bloquant)
    ├── discord.py   # Bot Discord (embeds d'alerte + commandes préfixées !)
    └── whatsapp.py  # Client Twilio WhatsApp + webhook aiohttp (signature HMAC-SHA1)
scripts/
├── install.sh       # Installeur interactif idempotent (compatible curl | bash via /dev/tty)
├── update.sh        # Mise à jour (optionnel : début de hash de commit Git)
└── uninstall.sh     # Désinstallation propre
systemd/
├── protexcord.service
└── protexcord-ngrok.service
tests/
└── test_*.py
.github/workflows/
└── ci.yml           # ruff + pytest (Python 3.10, 3.11, 3.12)
```

## Protocole Somfy Protexiom (local, non officiel)

1. **`GET http(s)://<ip>/status.xml`** (sans authentification, encodage `iso-8859-15` ou `utf-8`, certificats auto-signés autorisés en local) :
   - `<zone0>`, `<zone1>`, `<zone2>` : Zones A, B, C (`on` / `off`)
   - `<defaut0>` : Piles (`ok` / `nok`)
   - `<defaut1>` : Liaisons radio / communication (`ok` / `nok`)
   - `<defaut2>` : Ouvertures / portes & fenêtres (`ok` / `nok`)
   - `<defaut3>` : Intrusion / autoprotection boîtier (`ok` / `nok`)
   - `<defaut4>` : Défaut global / alarme / GSM (`ok` / `nok`)
   - Champs optionnels selon firmware : `<gsm>`, `<recgsm>`, `<opegsm>`, `<camera>`
2. **Authentification carte matricielle (`/fr/login.htm`)** :
   - Obligatoire en service normal pour lire les capteurs (`/fr/u_plistelmt.htm` / `/fr/u_listelmt.htm`) et piloter les zones (`/fr/u_pilotage.htm`).
   - Toujours refermer la session proprement (`/fr/logout.htm`) et sérialiser via `_auth_lock`.

## Conventions de développement

- Python `>=3.10`, typage moderne (`X | None`, `list[...]`), formatage et lint via `ruff`.
- Dépendances minimales (`discord.py` et `aiohttp` uniquement en runtime ; `xml.etree.ElementTree` et `html.parser` en stdlib).
- Ne jamais committer de secrets (`*.env`, tokens Discord/Twilio/ngrok, cartes d'authentification, captures HTML/XML brutes).
- Garder `scripts/install.sh` **idempotent**, capable de lire depuis `/dev/tty` et d'échapper les secrets dans `protexcord.env` et `ngrok.yml`.
- Toute modification de parsing, d'événements, de persistance ou de config doit être couverte par un test unitaire dans `tests/`.

## Commandes utiles

```bash
# Installer l'environnement de dev
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# Vérifier lint + tests
ruff check .
pytest

# Diagnostic / découverte / validation
python -m protexcord --check
python -m protexcord --probe
python -m protexcord --discover

# Mise à jour (branche main ou commit précis)
python -m protexcord --update
python -m protexcord --update 9705a64
sudo bash scripts/update.sh [commit]
```
