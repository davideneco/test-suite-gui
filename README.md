# OpenBMC Fan Control

Application graphique **GTK4 / Libadwaita** pour Linux dédiée au pilotage des ventilateurs sur plateformes **OpenBMC** (DC-SCM AST2600 / AST2700, ex. ASRock Rack `GNRD16DNO`), reprenant l'interface et les composants temps réel de **BenchSuite**.

## Fonctionnalités

- **Lecture continue automatique** : découverte dynamique des contrôleurs `hwmon` (`nct7362`, `aspeed_pwm_tachometer`…), association automatique tachymètres ↔ sorties PWM (`fan9/10` → `pwm9`, `fan13/14` → `pwm11`, etc.), RPM et températures en direct.
- **Mode Manuel** : curseurs individuels par ventilateur (`0–100 %` / `0–255`), curseur global et renommage des canaux (ex. *Radiateur*, *Pompe*).
- **Préréglages en 1 clic** : `25 % Silencieux`, `50 % Équilibré`, `75 % Performance`, `100 % Max`.
- **Mode Auto (`🤖 Auto (PID BMC)`)** : remet proprement les sorties PWM à `255` puis relance `phosphor-pid-control`.
- **Graphique temps réel Cairo** : courbes synchronisées des RPM et de la température maximale.
- **Sécurité thermique intégrée** : plancher PWM minimum configurable, bascule automatique en `Auto / 100 %` si une température dépasse le seuil critique, et option de retour en `Auto` à la fermeture de la fenêtre.
- **Zéro dépendance Python externe** : utilise le client `ssh` avec `ControlMaster` persistant (authentification par mot de passe intégrée via `pty` ou `sshpass`, plus bouton **🔑 Installer clé SSH** en 1 clic).

## Prérequis (Ubuntu / Debian)

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-gi-cairo openssh-client
```

## Lancement

```bash
cd openbmc-fan-control
chmod +x fan_control.sh main.py
./fan_control.sh
```

> **Note réseau** : la machine qui exécute l'interface doit pouvoir joindre l'IP du BMC (par défaut `10.5.13.177`, configurable dans **⚙ Connexion & Sécurité** ou via **🔍 Détecter IP BMC**).
