# BenchSuite-Go

**Édition native Go + uPlot de BenchSuite** (branche `benchsuite-go`) — banc open source de validation **chauffe / stabilité / détection de pannes matérielles** pour serveurs Linux (Ubuntu), compilé en **un seul binaire statique** sans dépendance GTK4 ni Python.

> La version Python/GTK4 historique reste disponible et intacte sur la branche `main`.

---

## Pourquoi BenchSuite-Go ?

- **Un seul binaire statique (`benchsuite-go`) :** zéro `venv`, zéro `python3-gi`, zéro `cairo` — copiez simplement le binaire sur un serveur Ubuntu fraîchement installé.
- **Interface Web locale + headless SSH (`go:embed`) :** accessible dans un navigateur local (`http://127.0.0.1:8787`) ou à distance via un simple tunnel SSH (`ssh -L 8787:127.0.0.1:8787 user@serveur`), avec télémétrie en direct via Server-Sent Events (SSE).
- **Moteur graphique uPlot v1.6.32 embarqué (MIT) :** affiche **100 000+ points sans lag**, zoom glisser-déposer fluide, cartes Min/Moy/Max recalculées sur le zoom, **renommage interactif des courbes** sauvegardé dans le HTML (`metrics.series_labels`), export PNG/presse-papiers, comparaison multi-rapports et thème Clair/Sombre/Auto.
- **Concurrence native Go orientée chauffe / stabilité / erreurs :**
  - Collecte parallèle des capteurs (`hwmon` CPU0/CPU1 multi-socket, RAPL, DIMM RAM, `nvidia-smi`/AMD/Intel GPU, disques `hwmon` strictement rattachés au bloc sans jamais confondre un HDD et un NVMe, NIC PCI `hwmon` + compteurs d'erreurs matérielles).
  - Surveillance noyau temps réel (`journalctl -k -f` / `dmesg --follow` + ECC `nvidia-smi`) coupant instantanément le groupe de processus sur Xid critique, MCE, AER, ECC UE, OOM ou surchauffe, **tout en conservant 100 % des courbes et scores partiels**.
  - Protection disque système **fail-closed** (`internal/safety`) : bloque toute écriture brute `/dev/*` si le disque OS est indétectable (ZFS/overlay) ou si une partition est montée.
  - Boucle réseau physique port-à-port (`net loopback`) en **double network namespace** (`ns_a`/`ns_b`, repli `nmcli`) avec rapatriement synchrone vers `netns 1`.
- **100 % rétrocompatible :** lit les séquences `suites/*.json` existantes et produit des rapports `benchsuite_report_*.json` compatibles avec `windows_viewer/benchsuite_viewer.py`.

---

## Compilation (Ubuntu / Linux)

Prérequis pour compiler : Go 1.24+ (aucune dépendance externe à télécharger — 100 % bibliothèque standard Go).

```bash
chmod +x build_go.sh
./build_go.sh
```

---

## Utilisation

### 1. Interface Web locale (ou en SSH sans écran)

```bash
./benchsuite-go
# ou pour exposer sur le réseau local :
./benchsuite-go serve --listen 0.0.0.0:8787 --out ~/BenchmarkResults
```

Depuis votre poste de travail en SSH :
```bash
ssh -L 8787:127.0.0.1:8787 utilisateur@ip-du-serveur
# puis ouvrir http://127.0.0.1:8787
```

### 2. Mode CLI (automation / bench à la chaîne)

```bash
# Inventaire matériel & vérification des outils Ubuntu (apt)
./benchsuite-go info
./benchsuite-go tools

# Séquences de qualification (suites/*.json)
./benchsuite-go suites
./benchsuite-go run rapide_cpu_ram
./benchsuite-go run qualification_proto_complet --disks /dev/nvme1n1,/dev/nvme2n1 --gpus 0,1

# Tests unitaires
./benchsuite-go bench cpu_stress --profile cpu_all_5m
./benchsuite-go bench storage_fio_ssd --profile heat_rand_mixed_1h --disks /dev/nvme1n1
./benchsuite-go bench storage_fio_hdd --profile hdd_heat_mixed_30m --disks /dev/sdb
./benchsuite-go bench gpu_oclburn --time 300 --gpus 0,1
./benchsuite-go net loopback ens1f2np2 ens1f3np3 --mode bidir --time 60

# Regénérer un rapport HTML uPlot depuis un JSON BenchSuite existant
./benchsuite-go render-html ~/BenchmarkResults/benchsuite_report_20261212.json
```

Codes de sortie CLI : `0` = conforme · `1` = erreur de test · `2` = panne matérielle critique détectée.

---

## Architecture Go

```
cmd/benchsuite-go/     Point d'entrée unique (Web UI + CLI)
assets.go              Ressources embarquées via go:embed (uPlot, web/, suites/*.json)
web/                   Interface Web locale temps réel (HTML / CSS / JS + uPlot)
internal/
  model/               Structures JSON rétrocompatibles BenchSuite & windows_viewer
  executil/            Exécution isolée (Setpgid, KillProcessGroup, tampons bornés, liste blanche sudo)
  safety/              Protection disque système fail-closed & partitions montées
  faults/              Surveillance pannes noyau (journalctl/dmesg) + ECC NVIDIA
  sysinfo/             Inventaire parallèle (DMI, CPU, RAM, GPU, SSD/HDD, NIC, outils apt)
  sensors/             Collecte capteurs parallèle (CPU0/CPU1, RAPL, GPU, disques stricts, NIC)
  bench/               Moteurs stress-ng, fio SSD/HDD, GPU, iperf3 / double netns, séquences
  verdict/             Verdict automatique chauffe / stabilité / erreurs
  export/              Exports JSON, CSV et HTML autonome uPlot v1.6.32
  web/                 Serveur HTTP + API REST + Server-Sent Events (/api/events)
third_party/uplot/     uPlot v1.6.32 (MIT)
```

## Tests unitaires

```bash
go test -v ./...
```
