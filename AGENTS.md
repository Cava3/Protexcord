# AGENTS.md — Protexcord

Guide rapide pour les agents IA et contributeurs travaillant sur **Protexcord**.

## Objectif

Remplacer l'alerte GSM 2G (fin de vie en France) d'une centrale **Somfy Protexiom** par une passerelle IP locale vers **Discord**, tournant sur un **Raspberry Pi 2 B** branché en Ethernet direct sur la centrale.

- Interface `eth0` : IP statique `192.168.50.1/24` + serveur DHCP `dnsmasq` dédié (DNS désactivé, `port=0`).
- Interface internet (`wlan0` dongle Wi-Fi USB ou autre) : laissée intacte par l'installeur.
- Cible matérielle : ARMv7, 1 Go RAM → **pas de Docker obligatoire**, Python 3 léger + `venv` + `systemd`.

## Architecture du dépôt

```text
protexcord/
├── __init__.py
├── config.py        # Chargement et validation de la config (env / protexcord.env)
├── state.py         # Modèles AlarmStatus, Event, Severity + diffing des états
├── protexiom.py     # Client HTTP async : status.xml, auto-découverte DHCP, auth carte (optionnelle)
├── notifier.py      # Bot Discord (embeds d'alerte + commandes !status / !ping / !probe)
└── main.py          # Boucle principale, CLI (--check, --probe), gestion des signaux
scripts/
├── install.sh       # Installeur interactif idempotent (compatible curl | bash via /dev/tty)
└── uninstall.sh     # Désinstallation propre
systemd/
└── protexcord.service
tests/
├── test_config.py
├── test_state.py
└── test_protexiom.py
.github/workflows/
└── ci.yml           # ruff + pytest
```

## Protocole Somfy Protexiom (local, non officiel)

1. **`GET http://<ip>/status.xml`** (sans authentification, encodage `iso-8859-15` ou `utf-8`) :
   - `<zone0>`, `<zone1>`, `<zone2>` : Zones A, B, C (`on` / `off`)
   - `<defaut0>` : Piles (`ok` / `nok`)
   - `<defaut1>` : Liaisons radio / communication (`ok` / `nok`)
   - `<defaut2>` : Ouvertures / portes & fenêtres (`ok` / `nok`)
   - `<defaut3>` : Intrusion / autoprotection boîtier (`ok` / `nok`)
   - `<defaut4>` : Défaut global / alarme / GSM (`ok` / `nok`)
   - Champs optionnels selon firmware : `<gsm>`, `<recgsm>`, `<opegsm>`, `<camera>`
2. **Authentification optionnelle (`/fr/login.htm`)** :
   - La centrale demande une coordonnée aléatoire de la carte matricielle (A1–F5, 30 codes à 4 chiffres) en plus du mot de passe.
   - Toujours refermer la session proprement (`/fr/logout.htm` si disponible), car les centrales Protexiom limitent fortement les sessions concurrentes.
   - Les variations entre firmwares (Protexiom 600, 5000, Protexial IO) doivent rester tolérées : utiliser `protexcord --probe` sur une vraie centrale pour vérifier les champs exacts.

## Conventions de développement

- Python `>=3.10`, typage moderne (`X | None`, `list[...]`), formatage et lint via `ruff`.
- Dépendances minimales (`discord.py` et `aiohttp` uniquement en runtime ; `xml.etree.ElementTree` et `html.parser` en stdlib).
- Ne jamais committer de secrets (`*.env`, tokens Discord, codes de carte d'authentification, captures HTML/XML brutes).
- Garder l'installeur `scripts/install.sh` **idempotent** et capable de lire les réponses depuis `/dev/tty` lors d'un `curl ... | bash`.
- Toute modification de parsing XML, de détection d'événements ou de config doit être couverte par un test unitaire dans `tests/`.

## Commandes utiles

```bash
# Installer l'environnement de dev
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# Vérifier lint + tests
ruff check .
pytest

# Lancer en diagnostic sur la centrale
python -m protexcord --probe

# Valider la configuration sans démarrer le bot
python -m protexcord --check
```

## Notes pour la suite (améliorations possibles)

- Ajuster le parsing de `/fr/login.htm` et `/fr/u_listelmt.htm` à partir d'une vraie capture `protexcord --probe` sur la centrale de l'utilisateur.
- Ajouter éventuellement un mode simulation (`--simulate`) pour tester les alertes Discord sans centrale branchée.
- Ajouter la traduction des noms de capteurs depuis la centrale si l'auth carte est activée.
