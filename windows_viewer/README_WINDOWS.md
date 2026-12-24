# BenchSuite Viewer pour Windows (BDD SQLite + Visionneuse locale)

Outil léger sans dépendance externe pour consulter sur un PC Windows **tous les fichiers générés par BenchSuite** stockés dans un même dossier (`benchsuite_report_*.json`, `.html`, `.pdf`, `.csv`, `dmesg_*.txt`, `fleet_summary.*`, `state.json`, etc.).

---

## Prérequis sur le PC Windows

- **Python 3.10 ou plus récent** uniquement (aucun `pip install` requis : tout repose sur la bibliothèque standard Python).
  - Si vous n'avez pas les droits administrateur pour un installeur classique :
    - installez **Python** depuis le **Microsoft Store**, ou
    - décompressez **Python embeddable** (version portable sans installation).
- Un navigateur standard (Microsoft Edge, Google Chrome, Firefox).

---

## Utilisation rapide (Windows)

1. Copiez le dossier `windows_viewer\` (et idéalement `third_party\chartjs\` au même niveau parent si vous voulez les courbes JSON complètes 100 % hors ligne) sur votre PC Windows.
2. Double-cliquez sur **`Lancer_BenchSuite_Viewer.bat`**.
3. Sélectionnez le dossier contenant vos rapports BenchSuite (le choix est mémorisé pour la fois suivante).
4. L'outil crée/met à jour **`benchsuite.db`** (base SQLite) dans ce dossier et ouvre automatiquement votre navigateur sur `http://127.0.0.1:<port>/`.

Vous pouvez aussi passer directement le chemin du dossier en ligne de commande ou glisser-déposer le dossier sur le `.bat` :

```bat
python benchsuite_viewer.py "D:\Rapports_BenchSuite"
```

Options utiles :
- `--scan-only` : met à jour `benchsuite.db` sans lancer d'interface web (pratique en tâche planifiée).
- `--db "C:\chemin\ma_base.db"` : place la base SQLite ailleurs que dans le dossier des rapports (utile si le dossier des rapports est en lecture seule).
- `--export-html "D:\catalogue.html"` : génère un tableau de bord HTML statique autonome ouvrable sans Python.
- `--port 8765` : impose le port local sur `127.0.0.1`.

---

## Ce que vous obtenez

- **Navigation & classement par dossiers :** si vos rapports sont triés dans une arborescence de sous-dossiers (par client, projet, rack ou machine), le panneau latéral **📁 Dossiers** et le menu déroulant affichent la hiérarchie complète avec le décompte des rapports, fichiers et alertes par dossier. Vous pouvez filtrer avec ou sans les sous-dossiers, trier par la colonne **Dossier** ou cocher **Grouper par dossier**, et les KPI / exports CSV / Catalogue HTML s'adaptent automatiquement au dossier actif.
- **1 ligne = 1 rapport, avec un onglet dédié par rapport :** chaque ligne de la liste principale correspond à un rapport unique (même si plusieurs serveurs/nœuds partagent un même numéro de série châssis). Cliquez sur un rapport pour ouvrir son propre onglet contenant **uniquement les fichiers de ce rapport** (`.json`, `.html`, `.pdf`, `.csv`, `dmesg`), avec aperçu intégré sans jamais mélanger les fichiers. Si un dossier ne contient qu'un rapport `.html` (sans son `.json` à côté), ses métadonnées et courbes embarquées sont quand même indexées automatiquement.
- **Tri et recherche instantanés :** cliquez sur n'importe quel en-tête de colonne (`Date`, `Dossier`, `Machine / Modèle`, `N° Série / Client`, `Verdict`, `Chauffe & Erreurs`, `Tests / Fichiers`, `Ouvrir`) ou utilisez le menu `Tri : …` pour classer vos rapports dans l'ordre souhaité.
- **Priorité chauffe / stabilité / erreurs :** les serveurs `NON CONFORME` / `À VÉRIFIER`, pannes matérielles, throttling GPU, anomalies PCIe et écarts d'inventaire sont mis en avant dans la liste et triables d'un clic.
- **Base de données SQLite relationnelle v2 (`benchsuite.db`, mode `WAL` + recherche plein texte `FTS5`) :** indexation incrémentale et migration automatique sans perte depuis `v1`, avec tables normalisées (`reports`, `benchmarks`, `gpu_telemetry`, `sensors_summary`, `alerts`, `files`) et vues SQL prêtes à l'emploi (`v_reports_health`, `v_gpu_thermal`, `v_top_alerts`, `v_sensors_overview`), exploitables aussi dans **DB Browser for SQLite**, PowerBI ou Excel.
- **🗄 Explorateur SQL intégré (lecture seule) :** lancez vos requêtes `SELECT` / `WITH` / `EXPLAIN` directement dans l'interface web (avec liste cliquable des tables/vues/colonnes, requêtes rapides R&D pré-remplies — *GPU les plus chauds*, *Throttling*, *Alertes & erreurs*, *CPU0/CPU1 & disques*, *Comparatif par modèle*, *Modifs physiques* —, raccourci `Ctrl+Entrée`, délai de protection 3 s et export CSV / JSON).
- **Tous les fichiers visibles et ouvrables au même endroit :**
  - `.html` et `.pdf` : ouverture directe dans le navigateur ;
  - `.csv` : aperçu tabulaire avec détection automatique d'encodage (`UTF-8` / `Windows-1252`) et de séparateur (`;`, `,`, tabulation) ;
  - `dmesg_*.txt` : visionneuse de journal avec surlignage rouge des erreurs noyau (`Xid`, `MCE`, `AER`, `ECC`, `NVMe`, `I/O error`, `OOM`…) ;
  - `.json` complets : lecture du verdict, synthèse thermique GPU, commandes exactes des tests, courbes complètes (si `third_party/chartjs/` est présent) et JSON formaté ;
  - **📈 Comparateur libre de courbes multi-fichiers :** piochez des courbes précises dans plusieurs rapports différents (indexés dans le dossier ou importés depuis des `.json`/`.html` externes, ou même deux tests distincts d'un même rapport), renommez/colorez chaque courbe, basculez entre axe temps réel (`s`) et durée normalisée (`0–100 %`), utilisez un **double axe Y** (gauche/droite) pour superposer des unités différentes (ex. `°C` + `W`), zoomez/filtrez et exportez le comparatif en **PNG** ou **CSV** (`;`, UTF-8 BOM) avec tableau Min / Moy / Max et alertes matérielles ;
  - **Export CSV parc (`;`, UTF-8 BOM)** prêt pour Excel, et **Export Catalogue HTML autonome**.
