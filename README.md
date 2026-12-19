# Protexcord

Passerelle légère et autonome entre une centrale d'alarme **Somfy Protexiom** (branchée en Ethernet direct sur un **Raspberry Pi 2 B**) et **Discord**, conçue pour remplacer les alertes GSM 2G en fin de vie.

## Fonctionnalités

- **Branchement direct Ethernet** : configure automatiquement `eth0` en IP statique (`192.168.50.1/24`) avec un serveur DHCP `dnsmasq` isolé (sans DNS, n'interfère pas avec votre accès internet).
- **Auto-découverte** de l'adresse IP de la centrale via le bail DHCP (`/var/lib/misc/dnsmasq.leases`).
- **Surveillance temps réel** de `status.xml` (zones A/B/C, piles, radio, ouvertures, intrusion/autoprotection, défaut global/GSM) sans même nécessiter de mot de passe.
- **Alertes Discord riches** (embeds colorés) vers un **salon** ou en **message privé (DM)** à un utilisateur.
- **Commandes Discord** (réservées à la cible configurée) : `!status` (état complet), `!ping` (latence / disponibilité).
- **Perte & reprise de connexion** : alerte automatique si la centrale ne répond plus après plusieurs tentatives consécutives.
- **Authentification carte optionnelle** : support préparé pour le mot de passe + carte matricielle (A1–F5) et outil `--probe` pour inspecter votre firmware exact.
- **Léger et robuste** : Python 3 + `venv` + service `systemd` avec redémarrage automatique au boot et en cas d'erreur.

## Schéma de branchement

```mermaid
flowchart LR
    Protexiom["Centrale Somfy Protexiom\n(port Ethernet)"] -- "Câble Ethernet direct" --> Eth0["Raspberry Pi 2 B\neth0 (192.168.50.1/24 + DHCP)"]
    Eth0 --- Wlan0["wlan0 / dongle USB\n(Accès Internet)"]
    Wlan0 -- "HTTPS / WebSocket" --> Discord["Bot Discord\n(Salon ou DM)"]
```

> **Note Raspberry Pi 2 B** : ce modèle n'a pas de Wi-Fi intégré. Pour qu'il ait accès à internet tout en gardant `eth0` dédié à l'alarme, utilisez un dongle Wi-Fi USB (`wlan0`), un adaptateur Ethernet USB ou un partage de connexion USB.

## Installation rapide (One-liner)

Sur votre Raspberry Pi connecté à internet (Raspberry Pi OS / Debian) :

```bash
curl -fsSL https://raw.githubusercontent.com/Cava3/Protexcord/main/scripts/install.sh | bash
```

Pendant l'installation, le script vous demandera :
1. Le **token de votre bot Discord** (saisie masquée)
2. La **destination des alertes** : `channel` (salon) ou `user` (message privé)
3. L'**ID numérique** du salon ou de l'utilisateur
4. Optionnellement : l'IP fixe de la centrale (laissez vide pour l'auto-découverte DHCP), l'intervalle de polling et les identifiants de la carte Protexiom.

À la fin, il installe et active le service `systemd` `protexcord`, puis propose de le démarrer immédiatement (il se relancera automatiquement à chaque redémarrage du Pi).

## Créer le bot Discord

1. Rendez-vous sur le [Portail Développeurs Discord](https://discord.com/developers/applications) et créez une application (**New Application**).
2. Dans **Bot** → cliquez sur **Add Bot** (si besoin) et copiez le **Token**.
3. Si vous utilisez les commandes (`!status`, `!ping`) dans un salon, activez **Message Content Intent** dans les paramètres du bot.
4. Dans **OAuth2 → URL Generator** : cochez le scope `bot`, puis les permissions `Send Messages`, `Embed Links` et `Read Message History`. Invitez le bot sur votre serveur (nécessaire aussi pour que le bot puisse vous envoyer un DM si vous choisissez `user`).
5. Activez le **Mode développeur** dans Discord (Paramètres → Avancés) pour copier l'ID du salon ou de votre utilisateur via clic droit → *Copier l'identifiant*.

## Utilisation et gestion du service

```bash
# Voir l'état du service
sudo systemctl status protexcord

# Suivre les logs en temps réel
sudo journalctl -u protexcord -f

# Redémarrer après modification de la configuration
sudo nano /etc/protexcord/protexcord.env
sudo systemctl restart protexcord

# Tester la connexion à la centrale (diagnostic)
sudo /opt/protexcord/.venv/bin/protexcord --probe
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
