# Protexcord

[![CI](https://github.com/Cava3/Protexcord/actions/workflows/ci.yml/badge.svg)](https://github.com/Cava3/Protexcord/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Raspberry Pi](https://img.shields.io/badge/Raspberry%20Pi-2%20B%20%2F%20ARMv7%2B-A22846?logo=raspberrypi&logoColor=white)](https://www.raspberrypi.com/)
[![Canaux](https://img.shields.io/badge/notifications-Discord%20%7C%20WhatsApp-5865F2)](#fonctionnalités)
[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)

Passerelle légère et autonome entre une centrale d'alarme **Somfy Protexiom** (branchée en Ethernet direct sur un **Raspberry Pi 2 B**) et **Discord** et/ou **WhatsApp (Twilio + ngrok)**, conçue pour remplacer les alertes GSM 2G en fin de vie.

## Fonctionnalités

- **Deux modes de connexion** :
  - **Connexion directe** : configure automatiquement `eth0` en IP statique (`192.168.50.1/24`) avec un serveur DHCP `dnsmasq` isolé (sans DNS, n'interfère pas avec votre accès internet) et auto-découverte via le bail DHCP (`/var/lib/misc/dnsmasq.leases`).
  - **Via le réseau existant** : se connecte à une centrale déjà branchée sur votre box/routeur (sans modifier `eth0` ni installer `dnsmasq`), avec **auto-détection** sur le LAN (`--discover` : noms locaux/`.local`, préfixes MAC Somfy dans le cache ARP, puis scan `/24` sur `/status.xml`) et repli sur la saisie directe d'une **IP**, d'un **nom d'hôte** ou d'un **lien HTTP(S)**.
- **Surveillance complète et capteurs détaillés** : interroge `status.xml` (zones A/B/C, défauts globaux) et la liste détaillée des périphériques (`/fr/u_plistelmt.htm` / `/fr/u_listelmt.htm`) grâce à la carte d'accès matricielle pour identifier les **batteries faibles** et les **capteurs déclenchés**.
- **Multi-canal modulaire** : **Discord** (salon ou DM, embeds colorés), **WhatsApp via Twilio** (un ou plusieurs destinataires), ou **les deux simultanément** sans blocage mutuel.
- **Commandes interactives** (réservées aux cibles/numéros autorisés) : `!status`, `!capteurs`, `!piles`, `!armer [A|B|C|ABC]`, `!desarmer [A|B|C|ABC]`, `!silence [<durée>|stop]` (met en pause les alertes non critiques et désarme temporairement avant de réactiver si l'alarme était armée), `!notif [<type> <on/off>]`, `!cycle [<heures>]`, `!ping` (alias `!test`, test complet de bout en bout), `!infos`, `!webhook`, `!aide` (alias `!help`). Sur WhatsApp, le préfixe `!` est optionnel.
- **Suivi automatique du webhook ngrok** : à l'installation, après un redémarrage, un changement d'URL ou une reprise après coupure internet, l'URL HTTPS à renseigner dans Twilio est automatiquement envoyée aux destinataires WhatsApp (avec repli sur Discord si activé).
- **Sécurité webhook** : vérification de signature `X-Twilio-Signature` (HMAC-SHA1) et filtrage strict sur la liste `WHATSAPP_RECIPIENTS`.
- **Perte, reprise & test cyclique** : alerte automatique si la centrale ne répond plus, et message périodique de vie (configurable via `CYCLIC_TEST_INTERVAL_HOURS`, désactivable avec `!notif test off`).
- **Authentification carte obligatoire** : mot de passe + carte matricielle (30 codes `A1`–`F5` à 4 chiffres) saisis lors de l'installation et stockés dans `/etc/protexcord/protexiom_card.json` (droits `640`). Outillage `--probe` inclus pour diagnostiquer votre firmware exact.
- **Léger et robuste** : Python 3 + `venv` + service(s) `systemd` avec redémarrage automatique au boot et en cas d'erreur (aucune nouvelle dépendance runtime au-delà de `discord.py` et `aiohttp`).

## Schéma de branchement

```mermaid
flowchart LR
    Protexiom["Centrale Somfy Protexiom\n(port Ethernet)"] -- "Câble Ethernet direct" --> Eth0["Raspberry Pi 2 B\neth0 (192.168.50.1/24 + DHCP)"]
    Eth0 --- Wlan0["wlan0 / dongle USB\n(Accès Internet)"]
    Wlan0 -- "HTTPS / WebSocket" --> Discord["Bot Discord\n(Salon ou DM)"]
    Wlan0 -- "API REST + Tunnel ngrok" --> Twilio["Twilio WhatsApp\n(Alertes + Webhook)"]
```

> **Note Raspberry Pi 2 B** : ce modèle n'a pas de Wi-Fi intégré. Pour qu'il ait accès à internet tout en gardant `eth0` dédié à l'alarme, utilisez un dongle Wi-Fi USB (`wlan0`), un adaptateur Ethernet USB ou un partage de connexion USB.

## Installation rapide (One-liner)

Sur votre Raspberry Pi connecté à internet (Raspberry Pi OS / Debian) :

```bash
curl -fsSL https://raw.githubusercontent.com/Cava3/Protexcord/main/scripts/install.sh | bash
```

Pendant l'installation, le script vous demandera :
1. Le **mode de connexion** à la centrale : **Connexion directe** (Ethernet dédié sur `eth0` + serveur DHCP `dnsmasq`) ou **Via le réseau existant** (centrale déjà branchée sur votre box/routeur).
2. Le ou les **canaux de notification** : Discord uniquement, WhatsApp (Twilio + ngrok) uniquement, ou les deux.
3. Si **Discord** est activé : token du bot, type de cible (`channel` ou `user`), ID numérique.
4. Si **WhatsApp** est activé : `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, numéro expéditeur (`TWILIO_WHATSAPP_FROM`), destinataires E.164 (`WHATSAPP_RECIPIENTS`), `TWILIO_CONTENT_SID` optionnel, `authtoken` ngrok et, si vous le souhaitez, l'**URL permanente** (domaine statique gratuit ngrok, ex. `mon-pi.ngrok-free.app` ou `https://mon-pi.ngrok-free.app`).
5. **Centrale Somfy Protexiom** :
   - En mode **direct** : IP fixe/URL optionnelle (laissez vide pour l'auto-découverte DHCP).
   - En mode **réseau existant** : détection automatique sur le réseau local, puis choix d'une centrale détectée ou saisie directe d'une IP / nom d'hôte / lien de l'interface.
   - Puis intervalle de scrutation, **mot de passe utilisateur**, **carte d'accès matricielle obligatoire** (30 codes `A1`–`F5` à 4 chiffres, saisie guidée ligne par ligne, import JSON ou collage direct) et intervalle du test cyclique (24h par défaut).

Si WhatsApp est activé, l'installeur installe aussi `ngrok`, configure le service `protexcord-ngrok`, démarre le tunnel et **envoie automatiquement l'URL HTTPS du webhook au destinataire WhatsApp** (puis l'affiche dans le terminal).

## Configurer WhatsApp (Twilio + ngrok)

1. Créez un compte [Twilio](https://www.twilio.com/) et récupérez votre **Account SID**, **Auth Token** et votre numéro WhatsApp (ou le Sandbox `whatsapp:+14155238886`).
2. Créez un compte [ngrok](https://ngrok.com/) et récupérez votre **Authtoken** (recommandé : réservez le **domaine statique gratuit** dans le tableau de bord ngrok et renseignez-le dans `NGROK_DOMAIN` pour éviter tout changement d'URL après redémarrage).
3. Dans **Twilio Console → Messaging → WhatsApp** (ou *Sandbox settings*), collez l'URL reçue sur WhatsApp (`https://<votre-url-ngrok>/webhooks/twilio/whatsapp`) dans **When a message comes in** avec la méthode **HTTP POST**.
4. **Règle WhatsApp des 24h** : hors fenêtre de 24h après un dernier message reçu de votre part, Meta/Twilio exige un *Content Template* pré-approuvé (`TWILIO_CONTENT_SID`). Protexcord envoie d'abord un message texte complet, et bascule automatiquement sur `TWILIO_CONTENT_SID` si Twilio retourne le code `63016`.

## Créer le bot Discord

1. Rendez-vous sur le [Portail Développeurs Discord](https://discord.com/developers/applications) et créez une application (**New Application**).
2. Dans **Bot** → cliquez sur **Add Bot** (si besoin) et copiez le **Token**.
3. Si vous utilisez les commandes (`!status`, `!capteurs`, `!piles`, `!armer`, `!desarmer`, `!silence`, `!notif`, `!cycle`, `!ping` / `!test`, `!infos`, `!webhook`, `!aide` / `!help`) dans un salon, activez **Message Content Intent** dans les paramètres du bot.
4. Dans **OAuth2 → URL Generator** : cochez le scope `bot`, puis les permissions `Send Messages`, `Embed Links` et `Read Message History`. Invitez le bot sur votre serveur (nécessaire aussi pour que le bot puisse vous envoyer un DM si vous choisissez `user`).
5. Activez le **Mode développeur** dans Discord (Paramètres → Avancés) pour copier l'ID du salon ou de votre utilisateur via clic droit → *Copier l'identifiant*.

## Utilisation et gestion du service

```bash
# Voir l'état des services
sudo systemctl status protexcord
sudo systemctl status protexcord-ngrok

# Suivre les logs en temps réel
sudo journalctl -u protexcord -f
sudo journalctl -u protexcord-ngrok -f

# Renvoyer manuellement l'URL webhook ngrok sur WhatsApp
sudo -u protexcord /opt/protexcord/.venv/bin/protexcord --env-file /etc/protexcord/protexcord.env --notify-webhook

# Redémarrer après modification de la configuration
sudo nano /etc/protexcord/protexcord.env
sudo systemctl restart protexcord

# Auto-détecter une centrale sur le réseau local
sudo /opt/protexcord/.venv/bin/protexcord --discover

# Tester la connexion à la centrale (diagnostic)
sudo /opt/protexcord/.venv/bin/protexcord --probe

# Mettre à jour Protexcord (dernière version ou début de hash de commit)
sudo /opt/protexcord/.venv/bin/protexcord --update
sudo /opt/protexcord/.venv/bin/protexcord --update 9705a64
sudo bash /opt/protexcord/scripts/update.sh [commit]
```

### Désinstallation

```bash
sudo bash /opt/protexcord/scripts/uninstall.sh
```

## Développement local

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
ruff check .
pytest
```

Voir [AGENTS.md](AGENTS.md) pour l'architecture et les conventions du projet.

## Licence

Ce projet est distribué sous licence **GNU Affero General Public License v3.0** (`AGPL-3.0-or-later`). Voir le fichier [LICENSE](LICENSE) pour plus de détails.

Toute utilisation (y compris commerciale) et toute modification sont autorisées, à condition que les versions dérivées — y compris celles exploitées comme service en ligne (SaaS) — restent open source sous la même licence.
