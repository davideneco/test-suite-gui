# -*- coding: utf-8 -*-
"""Comparaison A/B (et multi-rapports) et conclusions automatiques « Qui est mieux ? ».

Priorité métier BenchSuite (AGENTS.md §1 bis) :
1. Fiabilité / erreurs matérielles (Xid, MCE, AER, ECC, NVMe, CRC, tests en échec, inventaire fail)
2. Stabilité thermique (throttling GPU/CPU, avertissements matériels)
3. Températures clés (GPU cœur / hotspot / VRAM, CPU0 / CPU1, stockage) avec zone neutre
   (< 1,0 °C = « équivalent » pour éviter de désigner un faux vainqueur sur du bruit de capteur).

Aucune dépendance GTK ou externe : fonctionne en CLI, dans l'UI GTK4, dans les tests et en export HTML.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
from datetime import datetime
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

NEUTRAL_TEMP_DELTA_C = 1.0      # sous 1,0 °C : écart jugé non significatif (bruit capteur / ambiante)
NEUTRAL_POWER_DELTA_W = 5.0     # sous 5,0 W : puissance jugée équivalente
AMBIENT_WARN_DELTA_C = 2.0      # alerte si la température ambiante varie de plus de 2 °C entre deux essais

_STATUS_FR = {
    "ok": "OK",
    "failed": "Échec",
    "error": "Erreur",
    "stopped": "Interrompu",
    "skipped": "Ignoré",
}

_VERDICT_FR = {
    "PASS": "CONFORME",
    "WARN": "À VÉRIFIER",
    "FAIL": "NON CONFORME",
    "NA": "NON ÉVALUÉ",
}


class _PayloadScriptParser(HTMLParser):
    """Extrait le contenu de <script type="application/json" id="payload">…</script> d'un HTML BenchSuite."""

    def __init__(self) -> None:
        super().__init__()
        self._in_payload = False
        self.chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "script":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            if attr_map.get("id") == "payload":
                self._in_payload = True

    def handle_endtag(self, tag: str) -> None:
        if self._in_payload and tag.lower() == "script":
            self._in_payload = False

    def handle_data(self, data: str) -> None:
        if self._in_payload:
            self.chunks.append(data)


def load_report_payload(path: str) -> dict:
    """Charge un rapport BenchSuite depuis un fichier ``.json`` ou ``.html``."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    ext = os.path.splitext(path)[1].lower()
    if ext in (".html", ".htm") or "<script" in raw[:4096].lower() or 'id="payload"' in raw:
        parser = _PayloadScriptParser()
        parser.feed(raw)
        if parser.chunks:
            data = json.loads("".join(parser.chunks))
            if isinstance(data, dict):
                return data
        m = re.search(r'<script[^>]*\bid=["\']payload["\'][^>]*>(.*?)</script>', raw, re.S | re.I)
        if m:
            data = json.loads(m.group(1))
            if isinstance(data, dict):
                return data
        raise ValueError(f"Données BenchSuite (<script id=\"payload\">) introuvables dans {path}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Format JSON inattendu dans {path} (objet attendu)")
    return data


_IGNORED_DIR_FILES = {
    "state.json",
    "session.json",
    "inventaire_avant.json",
    "inventaire_apres.json",
    "inventaire_diff.json",
    "report_meta.json",
}


def _is_benchsuite_payload(data: dict) -> bool:
    if not isinstance(data, dict):
        return False
    return bool(data.get("benchsuite_version") or ("results" in data and isinstance(data.get("results"), list)))


def collect_reports_from_dir(folder: str, dedupe_by_name: bool = True) -> List[Tuple[str, str, dict]]:
    """Collecte récursivement les rapports BenchSuite (``.json`` prioritaires, sinon ``.html``) dans ``folder``.

    Ignore les fichiers techniques (``state.json``, ``session.json``, ``inventaire_*.json``),
    les comparaisons déjà générées (``comparaison_*.html``) et, si ``dedupe_by_name`` est vrai,
    conserve le rapport le plus récent par ``system_name``.

    Retourne une liste triée ``[(label, path, payload), ...]``.
    """
    candidates: List[Tuple[str, float, str, str, dict]] = []
    # 1. Parcourir les dossiers : .json prioritaires sur .html dans le même dossier/horodatage
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "__pycache__")
        json_stems = set()
        for fname in sorted(filenames):
            low = fname.lower()
            if fname.startswith(".") or low in _IGNORED_DIR_FILES:
                continue
            if low.startswith("comparaison_") and low.endswith(".html"):
                continue
            if low.startswith("inventaire_") and low.endswith(".json"):
                continue
            if low.endswith(".json"):
                fpath = os.path.join(dirpath, fname)
                try:
                    data = load_report_payload(fpath)
                except Exception:
                    continue
                if not _is_benchsuite_payload(data):
                    continue
                meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
                sys_obj = data.get("system") if isinstance(data.get("system"), dict) else {}
                label = (
                    str(meta.get("system_name") or "").strip()
                    or str(sys_obj.get("name") or "").strip()
                    or os.path.splitext(fname)[0]
                )
                exp = str(data.get("exported_at") or "")
                try:
                    mt = os.path.getmtime(fpath)
                except OSError:
                    mt = 0.0
                json_stems.add(os.path.splitext(low)[0])
                candidates.append((exp, mt, label, fpath, data))
        for fname in sorted(filenames):
            low = fname.lower()
            if not low.endswith((".html", ".htm")) or fname.startswith("."):
                continue
            if low.startswith(("comparaison_", "rapport_alimentation_")):
                continue
            stem = os.path.splitext(low)[0]
            if stem in json_stems or (stem.endswith("_modifie") and stem[:-8] in json_stems):
                continue
            fpath = os.path.join(dirpath, fname)
            try:
                data = load_report_payload(fpath)
            except Exception:
                continue
            if not _is_benchsuite_payload(data):
                continue
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            sys_obj = data.get("system") if isinstance(data.get("system"), dict) else {}
            label = (
                str(meta.get("system_name") or "").strip()
                or str(sys_obj.get("name") or "").strip()
                or os.path.splitext(fname)[0]
            )
            exp = str(data.get("exported_at") or "")
            try:
                mt = os.path.getmtime(fpath)
            except OSError:
                mt = 0.0
            candidates.append((exp, mt, label, fpath, data))

    if dedupe_by_name:
        latest: Dict[str, Tuple[str, float, str, str, dict]] = {}
        for item in candidates:
            key = item[2].lower()
            prev = latest.get(key)
            if prev is None or (item[0], item[1]) > (prev[0], prev[1]):
                latest[key] = item
        candidates = list(latest.values())

    candidates.sort(key=lambda x: (x[2].lower(), x[0]))
    return [(label, fpath, data) for _, _, label, fpath, data in candidates]


def _to_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if f == f else None
    if isinstance(val, str):
        m = re.search(r"-?\d+(?:[.,]\d+)?", val.strip())
        if m:
            try:
                return float(m.group(0).replace(",", "."))
            except ValueError:
                return None
    return None


def _fmt_num(val: Optional[float], nd: int = 1) -> str:
    if val is None:
        return "—"
    return f"{val:.{nd}f}".replace(".", ",")


def _fmt_delta(val: float, unit: str = "°C", nd: int = 1) -> str:
    sign = "+" if val > 0 else ("−" if val < 0 else "")
    return f"{sign}{abs(val):.{nd}f} {unit}".replace(".", ",")


def _safe_filename_part(text: str, max_len: int = 28) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", (text or "").strip())
    return s.strip("._-")[:max_len] or "essai"


def _set_max(target: Dict[str, float], key: str, value: Optional[float]) -> None:
    if value is None or value <= -50 or value > 10000:
        return
    if key not in target or value > target[key]:
        target[key] = round(value, 2)


def _max_of_series(arr: Any) -> Optional[float]:
    if not isinstance(arr, list) or not arr:
        return None
    vals = []
    for item in arr:
        fv = _to_float(item)
        if fv is not None:
            vals.append(fv)
    return max(vals) if vals else None


def _mean_of_series(arr: Any) -> Optional[float]:
    if not isinstance(arr, list) or not arr:
        return None
    vals = []
    for item in arr:
        fv = _to_float(item)
        if fv is not None:
            vals.append(fv)
    return (sum(vals) / len(vals)) if vals else None


def _nice_sensor_label(key: str) -> str:
    """Transforme une clé interne de capteur en libellé lisible en français."""
    m = re.match(r"^gpu(\d+)_(core|hotspot|vram|power)$", key)
    if m:
        idx = m.group(1)
        kind = {
            "core": "cœur",
            "hotspot": "hotspot",
            "vram": "VRAM",
            "power": "puissance",
        }[m.group(2)]
        return f"GPU {idx} {kind}"
    m = re.match(r"^cpu(\d+)$", key)
    if m:
        return f"CPU{m.group(1)}"
    if key == "cpu":
        return "CPU"
    if key == "cpu_power":
        return "Puissance CPU"
    if key == "disk_max":
        return "Stockage (max)"
    m = re.match(r"^(ssd|hdd)(\d+)$", key)
    if m:
        return f"{m.group(1).upper()} {m.group(2)}"
    return key


def _sensor_priority(key: str) -> Tuple[int, str]:
    """Ordre d'affichage des capteurs (GPU hotspot/cœur/VRAM, CPU0/CPU1, stockage, puissance)."""
    if re.match(r"^gpu\d+_hotspot$", key):
        return (0, key)
    if re.match(r"^gpu\d+_core$", key):
        return (1, key)
    if re.match(r"^gpu\d+_vram$", key):
        return (2, key)
    if re.match(r"^cpu\d*$", key):
        return (3, key)
    if key.startswith(("ssd", "hdd", "disk")):
        return (4, key)
    if "power" in key:
        return (5, key)
    return (6, key)


def _extract_context(payload: dict) -> Dict[str, str]:
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    snap = (payload.get("system") or {}).get("snapshot_at_start") or {}
    if not isinstance(snap, dict):
        snap = {}

    bios_ver = ""
    bios = snap.get("bios")
    if isinstance(bios, dict):
        bios_ver = str(bios.get("version") or bios.get("bios_version") or "").strip()
    elif isinstance(bios, str):
        bios_ver = bios.strip()

    cpu_model = ""
    cpu = snap.get("cpu")
    if isinstance(cpu, dict):
        cpu_model = str(cpu.get("modele") or cpu.get("model") or cpu.get("name") or "").strip()
    elif isinstance(cpu, str):
        cpu_model = cpu.strip()

    gpu_driver = ""
    gpus = snap.get("gpus") or snap.get("gpu")
    if isinstance(gpus, list) and gpus:
        for g in gpus:
            if isinstance(g, dict):
                drv = str(g.get("pilote") or g.get("driver") or g.get("driver_version") or "").strip()
                if drv:
                    gpu_driver = drv
                    break

    return {
        "ambient_temp": str(meta.get("ambient_temp") or "").strip(),
        "fan_speed": str(meta.get("fan_speed") or "").strip(),
        "chassis_cover": str(meta.get("chassis_cover") or "").strip(),
        "hw_changes": str(meta.get("hw_changes") or "").strip(),
        "model": str(meta.get("model") or "").strip(),
        "board_product": str(meta.get("board_product") or "").strip(),
        "serial": str(meta.get("serial") or "").strip(),
        "operator": str(meta.get("operator") or "").strip(),
        "client": str(meta.get("client") or "").strip(),
        "bios": bios_ver,
        "cpu_model": cpu_model,
        "gpu_driver": gpu_driver,
    }


def _collect_series_sensors(series: dict, temps: Dict[str, float], powers: Dict[str, float]) -> None:
    if not isinstance(series, dict):
        return
    for raw_k, arr in series.items():
        if not isinstance(arr, list) or not arr:
            continue
        k = str(raw_k).lower().strip()
        if k in ("t", "time", "series_t"):
            continue
        # GPU
        mg = re.match(r"^gpu(\d+)_(.+)$", k)
        if mg:
            gi, sub = mg.group(1), mg.group(2)
            mx = _max_of_series(arr)
            if mx is None:
                continue
            if "hotspot" in sub or "junction" in sub:
                _set_max(temps, f"gpu{gi}_hotspot", mx)
            elif "vram" in sub or "mem_temp" in sub or "memory_temp" in sub:
                _set_max(temps, f"gpu{gi}_vram", mx)
            elif "temp" in sub or "core" in sub:
                _set_max(temps, f"gpu{gi}_core", mx)
            elif "power" in sub or "watt" in sub:
                mn = _mean_of_series(arr)
                _set_max(powers, f"gpu{gi}_power", mn if mn is not None else mx)
            continue
        # CPU0 / CPU1 / CPU
        mc = re.match(r"^cpu(\d+).*temp", k)
        if mc:
            _set_max(temps, f"cpu{mc.group(1)}", _max_of_series(arr))
            continue
        if ("cpu_temp" in k or "package_temp" in k or "tctl" in k or "tdie" in k) and "limit" not in k:
            _set_max(temps, "cpu", _max_of_series(arr))
            continue
        if ("cpu" in k and ("power" in k or "watt" in k)) or k == "rapl_power_w":
            mn = _mean_of_series(arr)
            _set_max(powers, "cpu_power", mn if mn is not None else _max_of_series(arr))
            continue
        # Stockage (SSD / HDD / NVMe)
        ms = re.match(r"^(ssd|hdd)(\d+).*temp", k)
        if ms:
            _set_max(temps, f"{ms.group(1)}{ms.group(2)}", _max_of_series(arr))
            continue
        if ("disk" in k or "nvme" in k or "drive" in k) and "temp" in k and "limit" not in k:
            _set_max(temps, "disk_max", _max_of_series(arr))


def summarize_report(payload: dict, custom_name: str = "") -> Dict[str, Any]:
    """Extrait une synthèse homogène (erreurs, throttling, températures, puissance, contexte) d'un rapport."""
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    sys_info = payload.get("system") if isinstance(payload.get("system"), dict) else {}
    name = (
        str(custom_name or "").strip()
        or str(meta.get("system_name") or "").strip()
        or str(sys_info.get("name") or "").strip()
        or "Rapport"
    )

    results = payload.get("results") if isinstance(payload.get("results"), list) else []
    temps: Dict[str, float] = {}
    powers: Dict[str, float] = {}

    failed_tests: List[str] = []
    stopped_tests: List[str] = []
    ok_tests = 0
    critical_hw_faults = 0
    warning_hw_faults = 0
    throttle_events = 0
    nic_hw_errors = 0
    inv_fail = 0
    inv_warn = 0
    fault_details: List[str] = []
    seen_fault_keys = set()

    def _add_fault_detail(key: str, text: str) -> None:
        if key not in seen_fault_keys and len(fault_details) < 6:
            seen_fault_keys.add(key)
            fault_details.append(text)

    # 1. Synthèse GPU stabilisée (source la plus fiable quand disponible)
    t_sum = payload.get("telemetry_summary") if isinstance(payload.get("telemetry_summary"), dict) else {}
    for g in (t_sum.get("gpus") or []):
        if not isinstance(g, dict):
            continue
        gi = g.get("gpu_index", 0)
        _set_max(temps, f"gpu{gi}_core", _to_float(g.get("temp_core_max_c")))
        _set_max(temps, f"gpu{gi}_hotspot", _to_float(g.get("temp_hotspot_max_c")))
        _set_max(temps, f"gpu{gi}_vram", _to_float(g.get("temp_vram_max_c")))
        pw = _to_float(g.get("power_moy_w"))
        if pw is None:
            pw = _to_float(g.get("power_max_w"))
        _set_max(powers, f"gpu{gi}_power", pw)
        if g.get("throttle_detected") or ((_to_float(g.get("throttle_samples")) or 0) > 0):
            throttle_events += 1
            _add_fault_detail(f"throttle_gpu{gi}", f"throttling GPU {gi}")

    # 2. Parcours de chaque résultat de benchmark
    test_durations: Dict[str, float] = {}
    for r in results:
        if not isinstance(r, dict):
            continue
        rname = str(r.get("name") or "Test")
        dur_v = _to_float(r.get("duration_s"))
        rk = rname.strip().lower()
        if rk:
            if dur_v is not None and dur_v > 0:
                test_durations[rk] = max(test_durations.get(rk, 0.0), round(dur_v, 1))
            else:
                test_durations.setdefault(rk, 0.0)
        st = str(r.get("status") or "").lower().strip()
        if st in ("error", "failed"):
            failed_tests.append(rname)
            _add_fault_detail(f"fail_{rname}", f"échec « {rname} »")
        elif st == "stopped":
            stopped_tests.append(rname)
        elif st == "ok":
            ok_tests += 1

        m = r.get("metrics") if isinstance(r.get("metrics"), dict) else {}
        if m.get("fault_aborted"):
            critical_hw_faults += 1
            _add_fault_detail(f"abort_{rname}", f"arrêt sur panne « {rname} »")

        for ev_key in ("hardware_events", "fault_events"):
            evs = m.get(ev_key)
            if isinstance(evs, list):
                for ev in evs:
                    if not isinstance(ev, dict):
                        continue
                    sev = str(ev.get("severity") or ev.get("level") or "critical").lower()
                    cat = str(ev.get("category") or ev.get("type") or "panne matérielle")
                    dev = str(ev.get("device") or "")
                    label = f"{cat} {dev}".strip()
                    if sev in ("critical", "crit", "fail", "error", "fatal"):
                        critical_hw_faults += 1
                        _add_fault_detail(f"ev_crit_{label}", label)
                    else:
                        warning_hw_faults += 1
                        _add_fault_detail(f"ev_warn_{label}", label)

        nic_err = _to_float(m.get("nic_hw_errors"))
        if nic_err and nic_err > 0:
            nic_hw_errors += int(nic_err)
            _add_fault_detail("nic_hw_errors", f"{int(nic_err)} erreur(s) NIC")

        if m.get("throttle_detected") or m.get("cpu_throttle_detected"):
            throttle_events += 1
            _add_fault_detail(f"throttle_{rname}", f"throttling sur « {rname} »")

        # Capteurs scalaires et séries
        for mk, mv in m.items():
            kl = str(mk).lower()
            if kl == "series" and isinstance(mv, dict):
                _collect_series_sensors(mv, temps, powers)
                continue
            fv = _to_float(mv)
            if fv is None:
                continue
            mg = re.match(r"^gpu(\d+)_(.+)$", kl)
            if mg:
                gi, sub = mg.group(1), mg.group(2)
                if "throttle_samples" in sub and fv > 0:
                    throttle_events += 1
                    _add_fault_detail(f"throttle_gpu{gi}", f"throttling GPU {gi}")
                elif "hotspot" in sub and "max" in sub:
                    _set_max(temps, f"gpu{gi}_hotspot", fv)
                elif ("vram" in sub or "mem_temp" in sub) and "max" in sub:
                    _set_max(temps, f"gpu{gi}_vram", fv)
                elif ("temp_core" in sub or "temp_max" in sub) and "limit" not in sub:
                    _set_max(temps, f"gpu{gi}_core", fv)
                elif "power_moy" in sub or "power_avg" in sub:
                    _set_max(powers, f"gpu{gi}_power", fv)
                continue
            mc = re.match(r"^cpu(\d+)_temp(?:_max)?(?:_c)?$", kl)
            if mc:
                _set_max(temps, f"cpu{mc.group(1)}", fv)
            elif kl in ("cpu_temp_max_c", "cpu_temp_max", "package_temp_max_c"):
                _set_max(temps, "cpu", fv)
            elif kl in ("disk_temp_max_c", "ssd_temp_max_c", "hdd_temp_max_c"):
                _set_max(temps, "disk_max", fv)
            elif kl in ("cpu_power_moy_w", "cpu_power_avg_w", "power_moy_w"):
                _set_max(powers, "cpu_power", fv)
            elif kl == "temp_max_c":
                cat_l = str(r.get("category") or "").lower()
                if "cpu" in cat_l:
                    _set_max(temps, "cpu", fv)
                elif any(x in cat_l for x in ("stockage", "storage", "ssd", "hdd", "nvme")):
                    _set_max(temps, "disk_max", fv)

        # Détail par disque (fio / stockage)
        for dk_key in ("per_disk", "disks"):
            dk_map = m.get(dk_key)
            if isinstance(dk_map, dict):
                for d_idx, (_, d_val) in enumerate(dk_map.items()):
                    if isinstance(d_val, dict):
                        dt = _to_float(d_val.get("temp_max_c") or d_val.get("temp_max") or d_val.get("temp_c"))
                        if dt is not None:
                            _set_max(temps, "disk_max", dt)
                            _set_max(temps, f"ssd{d_idx}" if "nvme" in str(d_val).lower() else f"hdd{d_idx}", dt)

        # Différentiel d'inventaire par test
        inv_d = m.get("inventory_diff")
        if isinstance(inv_d, dict) and isinstance(inv_d.get("findings"), list):
            for fi in inv_d["findings"]:
                if not isinstance(fi, dict):
                    continue
                lvl = str(fi.get("level") or "").lower()
                if lvl == "fail":
                    inv_fail += 1
                    _add_fault_detail(f"inv_fail_{fi.get('label', '')}", str(fi.get("label") or "anomalie inventaire"))
                elif lvl == "warn":
                    inv_warn += 1

    # 3. Différentiel d'inventaire de campagne
    inv_camp = payload.get("inventory_campaign")
    if isinstance(inv_camp, dict) and isinstance(inv_camp.get("findings"), list):
        for fi in inv_camp["findings"]:
            if not isinstance(fi, dict):
                continue
            lvl = str(fi.get("level") or "").lower()
            lbl = str(fi.get("label") or "anomalie inventaire")
            if lvl == "fail" and f"inv_fail_{lbl}" not in seen_fault_keys:
                inv_fail += 1
                _add_fault_detail(f"inv_fail_{lbl}", lbl)
            elif lvl == "warn":
                inv_warn += 1

    # 4. Décompte total fiabilité (strict : une panne ou erreur passe toujours après un run propre)
    critical_errors = len(failed_tests) + critical_hw_faults + (1 if nic_hw_errors > 0 else 0) + inv_fail
    warning_errors = warning_hw_faults + inv_warn

    verdict_obj = payload.get("verdict") if isinstance(payload.get("verdict"), dict) else {}
    verdict_status = str(verdict_obj.get("status") or "").upper()
    if verdict_status == "FAIL" and critical_errors == 0:
        critical_errors = 1
        _add_fault_detail("verdict_fail", "verdict global NON CONFORME")

    if not verdict_status:
        if critical_errors > 0:
            verdict_status = "FAIL"
        elif throttle_events > 0 or warning_errors > 0:
            verdict_status = "WARN"
        elif ok_tests > 0:
            verdict_status = "PASS"
        else:
            verdict_status = "NA"

    ctx = _extract_context(payload)
    amb_c = _to_float(ctx.get("ambient_temp"))
    return {
        "name": name,
        "exported_at": str(payload.get("exported_at") or ""),
        "bench_count": len(results),
        "ok_count": ok_tests,
        "failed_tests": failed_tests,
        "stopped_tests": stopped_tests,
        "critical_errors": critical_errors,
        "warning_errors": warning_errors,
        "throttle_events": throttle_events,
        "nic_hw_errors": nic_hw_errors,
        "fault_details": fault_details,
        "verdict_status": verdict_status,
        "verdict_label": str(verdict_obj.get("label") or _VERDICT_FR.get(verdict_status, verdict_status)),
        "temps": temps,
        "powers": powers,
        "ambient_temp_c": amb_c,
        "test_durations": test_durations,
        "context": ctx,
    }


def format_single_conclusion(payload: dict, custom_name: str = "") -> str:
    """Rédige une conclusion courte et actionnable pour un rapport unique, en citant le nom donné par l'utilisateur."""
    s = summarize_report(payload, custom_name=custom_name)
    name = s["name"]
    parts: List[str] = []

    if s["critical_errors"] > 0:
        det = ", ".join(s["fault_details"][:3])
        parts.append(
            f"Essai « {name} » : NON FIABLE ({s['critical_errors']} erreur(s) / anomalie(s)"
            + (f" : {det}" if det else "") + ")."
        )
    elif s["throttle_events"] > 0 or s["warning_errors"] > 0:
        issues = []
        if s["throttle_events"] > 0:
            issues.append(f"{s['throttle_events']} événement(s) de throttling")
        if s["warning_errors"] > 0:
            issues.append(f"{s['warning_errors']} avertissement(s) matériel(s)")
        parts.append(f"Essai « {name} » : À VÉRIFIER ({', '.join(issues)}).")
    elif s["ok_count"] > 0:
        parts.append(
            f"Essai « {name} » : STABLE — {s['ok_count']}/{s['bench_count']} test(s) OK, "
            "0 erreur matérielle, 0 throttling."
        )
    else:
        parts.append(f"Essai « {name} » : non évalué (aucun test terminé).")

    # Températures les plus marquantes (max 4 capteurs)
    temp_items = sorted(s["temps"].items(), key=lambda kv: _sensor_priority(kv[0]))
    if temp_items:
        t_txt = ", ".join(f"{_nice_sensor_label(k)} {_fmt_num(v)} °C" for k, v in temp_items[:4])
        parts.append(f"Temp. max : {t_txt}.")

    # Puissances marquantes (max 3)
    pwr_items = sorted(s["powers"].items(), key=lambda kv: _sensor_priority(kv[0]))
    if pwr_items:
        p_txt = ", ".join(f"{_nice_sensor_label(k)} {_fmt_num(v, 0)} W" for k, v in pwr_items[:3])
        parts.append(f"Puissance : {p_txt}.")

    ctx = s["context"]
    ctx_bits = []
    if ctx.get("ambient_temp"):
        ctx_bits.append(f"ambiante {ctx['ambient_temp']}")
    if ctx.get("fan_speed"):
        ctx_bits.append(f"ventilation {ctx['fan_speed']}")
    if ctx.get("chassis_cover"):
        ctx_bits.append(f"capot {ctx['chassis_cover']}")
    if ctx_bits:
        parts.append("Conditions : " + ", ".join(ctx_bits) + ".")
    if ctx.get("hw_changes"):
        short_hw = ctx["hw_changes"].replace("\n", " / ").strip()
        if len(short_hw) > 140:
            short_hw = short_hw[:137] + "…"
        parts.append(f"Modifs matériel : {short_hw}.")

    return " ".join(parts)


def _check_context_warnings(summaries: List[Dict[str, Any]]) -> List[str]:
    """Détecte les différences de contexte qui peuvent fausser une comparaison A/B."""
    warnings: List[str] = []
    if len(summaries) < 2:
        return warnings

    # Température ambiante
    amb_vals = []
    for s in summaries:
        raw = s["context"].get("ambient_temp", "")
        if raw:
            amb_vals.append((s["name"], raw, _to_float(raw)))
    if len(amb_vals) >= 2:
        nums = [x[2] for x in amb_vals if x[2] is not None]
        if len(nums) >= 2 and (max(nums) - min(nums)) > AMBIENT_WARN_DELTA_C:
            desc = " vs ".join(f"{n} ({r})" for n, r, _ in amb_vals)
            warnings.append(
                f"Température ambiante différente (> {AMBIENT_WARN_DELTA_C:.0f} °C) : {desc}."
            )
        elif len({x[1].lower() for x in amb_vals}) > 1 and len(nums) < 2:
            desc = " vs ".join(f"{n} ({r})" for n, r, _ in amb_vals)
            warnings.append(f"Température ambiante différente : {desc}.")

    # Autres champs de contexte
    checks = (
        ("fan_speed", "Ventilation / courbe ventilateur différente"),
        ("chassis_cover", "État du capot châssis différent"),
        ("model", "Modèle de serveur différent"),
        ("board_product", "Carte mère différente"),
        ("bios", "Version BIOS différente"),
        ("cpu_model", "Modèle de CPU différent"),
        ("gpu_driver", "Version du pilote GPU différente"),
    )
    for field, title in checks:
        seen = {}
        for s in summaries:
            val = (s["context"].get(field) or "").strip()
            if val:
                seen[s["name"]] = val
        if len(set(v.lower() for v in seen.values())) > 1:
            desc = " vs ".join(f"{n} (« {v} »)" for n, v in seen.items())
            warnings.append(f"{title} : {desc}.")

    # Tests différents ou durées fortement hétérogènes (ex. chauffe 5 min vs 30 min)
    all_tests = [set((s.get("test_durations") or {}).keys()) for s in summaries if s.get("test_durations")]
    if len(all_tests) >= 2:
        union_t = set().union(*all_tests)
        common_t = set.intersection(*all_tests)
        if union_t != common_t:
            missing_parts = []
            for s in summaries:
                s_keys = set((s.get("test_durations") or {}).keys())
                diff_missing = sorted(union_t - s_keys)
                if diff_missing:
                    missing_parts.append(f"{s['name']} sans {', '.join(diff_missing[:3])}")
            if missing_parts:
                warnings.append("Tests exécutés différents : " + " ; ".join(missing_parts) + ".")
        for tk in sorted(common_t):
            durs = [(s["name"], s["test_durations"][tk]) for s in summaries if s["test_durations"].get(tk, 0) > 0]
            if len(durs) >= 2:
                lo = min(d for _, d in durs)
                hi = max(d for _, d in durs)
                if lo > 0 and (hi - lo) > 30.0 and (hi - lo) / lo > 0.20:
                    desc = " vs ".join(f"{n} ({d:.0f} s)" for n, d in durs)
                    warnings.append(f"Durée différente pour « {tk} » : {desc}.")

    return warnings


def _mean_temp_delta(a: Dict[str, Any], b: Dict[str, Any]) -> Tuple[Optional[float], List[str]]:
    """Écart thermique moyen (a - b) sur les capteurs communs. Négatif = a est plus froid."""
    common = sorted(set(a["temps"]) & set(b["temps"]), key=_sensor_priority)
    if not common:
        return None, []
    diffs = [a["temps"][k] - b["temps"][k] for k in common]
    return (sum(diffs) / len(diffs)), common


def _pairwise_cmp(a: Dict[str, Any], b: Dict[str, Any]) -> Tuple[int, str]:
    """Compare deux résumés. Retourne (-1, raison) si a est meilleur, (+1, raison) si b, (0, 'équivalent')."""
    # 1. Erreurs critiques / tests en échec
    if a["critical_errors"] != b["critical_errors"]:
        if a["critical_errors"] < b["critical_errors"]:
            return (-1, "fiabilité")
        return (1, "fiabilité")

    # 2. Throttling / avertissements matériels
    ta = a["throttle_events"]
    tb = b["throttle_events"]
    if ta != tb:
        return (-1, "throttling") if ta < tb else (1, "throttling")

    wa = a["warning_errors"]
    wb = b["warning_errors"]
    if wa != wb:
        return (-1, "avertissements") if wa < wb else (1, "avertissements")

    # 3. Températures communes (avec zone neutre)
    avg_dt, common = _mean_temp_delta(a, b)
    if avg_dt is not None and common:
        max_abs = max(abs(a["temps"][k] - b["temps"][k]) for k in common)
        if abs(avg_dt) >= NEUTRAL_TEMP_DELTA_C or max_abs >= (NEUTRAL_TEMP_DELTA_C * 1.5):
            if avg_dt <= -NEUTRAL_TEMP_DELTA_C:
                return (-1, "température")
            if avg_dt >= NEUTRAL_TEMP_DELTA_C:
                return (1, "température")
            # Cas mixte : moyenne proche de 0 mais écart franc sur au moins un capteur → léger avantage au max plus bas
            if avg_dt < -0.5:
                return (-1, "température")
            if avg_dt > 0.5:
                return (1, "température")

    return (0, "équivalent")


def compare_reports(items: List[Tuple[str, dict]]) -> Dict[str, Any]:
    """Compare 2 rapports ou plus ``[(nom_affiché, payload), ...]`` et désigne le meilleur essai."""
    if not items:
        raise ValueError("Aucun rapport fourni pour la comparaison.")
    summaries = [summarize_report(payload, custom_name=label) for label, payload in items]
    ref = summaries[0]

    # Classement par tri strict (fiabilité -> throttling -> avertissements -> ΔT moyen)
    def _sort_key(s: Dict[str, Any]) -> Tuple[int, int, int, float, str]:
        avg_dt, _ = _mean_temp_delta(s, ref)
        # Si aucun capteur commun avec ref, moyenne absolue des capteurs du rapport
        if avg_dt is None:
            t_vals = list(s["temps"].values())
            avg_t = (sum(t_vals) / len(t_vals)) if t_vals else 999.0
        else:
            avg_t = avg_dt
        return (
            s["critical_errors"],
            s["throttle_events"],
            s["warning_errors"],
            round(avg_t, 2),
            s["name"].lower(),
        )

    ranking = sorted(summaries, key=_sort_key)
    winner = ranking[0]
    runner_up = ranking[1] if len(ranking) >= 2 else None

    tied = False
    win_reason = ""
    if runner_up is not None:
        c_res, win_reason = _pairwise_cmp(winner, runner_up)
        if c_res == 0:
            tied = True

    # Détail des deltas par capteur (référence = summaries[0], ou runner_up s'il s'agit d'un duel A/B)
    base_for_deltas = runner_up if (len(ranking) == 2 and winner is ref and runner_up is not None) else ref
    if len(ranking) >= 2 and winner is base_for_deltas:
        base_for_deltas = runner_up

    temp_deltas: List[Dict[str, Any]] = []
    power_deltas: List[Dict[str, Any]] = []
    amb_w = winner.get("ambient_temp_c") if base_for_deltas is not None else None
    amb_b = base_for_deltas.get("ambient_temp_c") if base_for_deltas is not None else None
    ambient_norm_available = (amb_w is not None and amb_b is not None)
    if base_for_deltas is not None and winner is not base_for_deltas:
        for k in sorted(set(winner["temps"]) | set(base_for_deltas["temps"]), key=_sensor_priority):
            va = winner["temps"].get(k)
            vb = base_for_deltas["temps"].get(k)
            delta = (va - vb) if (va is not None and vb is not None) else None
            w_rise = (va - amb_w) if (va is not None and amb_w is not None) else None
            b_rise = (vb - amb_b) if (vb is not None and amb_b is not None) else None
            delta_norm = (w_rise - b_rise) if (w_rise is not None and b_rise is not None) else None
            if delta is None:
                status = "na"
            elif delta <= -NEUTRAL_TEMP_DELTA_C:
                status = "better"
            elif delta >= NEUTRAL_TEMP_DELTA_C:
                status = "worse"
            else:
                status = "neutral"
            temp_deltas.append({
                "key": k,
                "label": _nice_sensor_label(k),
                "unit": "°C",
                "winner_val": va,
                "ref_val": vb,
                "delta": round(delta, 2) if delta is not None else None,
                "winner_rise": round(w_rise, 2) if w_rise is not None else None,
                "ref_rise": round(b_rise, 2) if b_rise is not None else None,
                "delta_norm": round(delta_norm, 2) if delta_norm is not None else None,
                "status": status,
            })

        for k in sorted(set(winner["powers"]) | set(base_for_deltas["powers"]), key=_sensor_priority):
            va = winner["powers"].get(k)
            vb = base_for_deltas["powers"].get(k)
            delta = (va - vb) if (va is not None and vb is not None) else None
            if delta is None:
                status = "na"
            elif abs(delta) < NEUTRAL_POWER_DELTA_W:
                status = "neutral"
            else:
                status = "info"
            power_deltas.append({
                "key": k,
                "label": _nice_sensor_label(k),
                "unit": "W",
                "winner_val": va,
                "ref_val": vb,
                "delta": round(delta, 2) if delta is not None else None,
                "status": status,
            })

    context_warnings = _check_context_warnings(summaries)

    # Texte de conclusion humain et lisible
    bullet_lines: List[str] = []
    if runner_up is None:
        conclusion_text = (
            f"Un seul essai chargé (« {winner['name']} ») — ajoutez au moins un autre rapport pour comparer."
        )
    elif tied:
        conclusion_text = (
            f"Résultat équivalent entre « {winner['name']} » et « {runner_up['name']} » "
            f"(écarts thermiques < {_fmt_num(NEUTRAL_TEMP_DELTA_C)} °C, même niveau de fiabilité)."
        )
        bullet_lines.append(
            f"Aucune différence significative (< {_fmt_num(NEUTRAL_TEMP_DELTA_C)} °C) sur les capteurs communs."
        )
    else:
        detail_bits: List[str] = []
        if win_reason == "fiabilité":
            detail_bits.append(
                f"{winner['critical_errors']} erreur(s) contre {runner_up['critical_errors']} pour « {runner_up['name']} »"
            )
            bullet_lines.append(
                f"Priorité fiabilité : « {runner_up['name']} » est classé derrière malgré ses températures "
                f"({', '.join(runner_up['fault_details'][:3]) or 'erreur critique'})."
            )
        elif win_reason == "throttling":
            detail_bits.append(
                f"{winner['throttle_events']} throttling contre {runner_up['throttle_events']} pour « {runner_up['name']} »"
            )
            bullet_lines.append(
                f"Priorité stabilité thermique : « {runner_up['name']} » a subi du throttling."
            )
        elif win_reason == "avertissements":
            detail_bits.append(
                f"{winner['warning_errors']} avertissement(s) contre {runner_up['warning_errors']} pour « {runner_up['name']} »"
            )

        sig_temps = [d for d in temp_deltas if d["delta"] is not None and d["status"] in ("better", "worse")]
        for d in sig_temps[:4]:
            detail_bits.append(f"{_fmt_delta(d['delta'], '°C')} sur {d['label']}")
            bullet_lines.append(
                f"{d['label']} : {_fmt_num(d['winner_val'])} °C vs {_fmt_num(d['ref_val'])} °C ({_fmt_delta(d['delta'], '°C')})."
            )

        if winner["critical_errors"] == 0:
            detail_bits.append("0 erreur")
        if winner["throttle_events"] == 0:
            detail_bits.append("0 throttling")

        conclusion_text = (
            f"Meilleur essai : {winner['name']} (vs {runner_up['name']})"
            + (f" — {', '.join(detail_bits)}" if detail_bits else "")
            + "."
        )

    return {
        "generated_at": datetime.now().isoformat(),
        "neutral_temp_delta_c": NEUTRAL_TEMP_DELTA_C,
        "neutral_power_delta_w": NEUTRAL_POWER_DELTA_W,
        "winner": winner,
        "runner_up": runner_up,
        "base": base_for_deltas,
        "tied": tied,
        "win_reason": win_reason,
        "ranking": ranking,
        "temp_deltas": temp_deltas,
        "power_deltas": power_deltas,
        "ambient_norm_available": ambient_norm_available,
        "context_warnings": context_warnings,
        "conclusion_text": conclusion_text,
        "bullet_lines": bullet_lines,
    }


def render_comparison_text(comp: Dict[str, Any]) -> str:
    """Rendu texte lisible en terminal pour ``./cli.py --diff``."""
    lines = [
        "=== Conclusion comparative BenchSuite (Qui est mieux ?) ===",
        comp["conclusion_text"],
        "",
        "Classement :",
    ]
    for i, s in enumerate(comp["ranking"], 1):
        flag = "OK" if s["critical_errors"] == 0 else f"{s['critical_errors']} err."
        thr = "0 thr." if s["throttle_events"] == 0 else f"{s['throttle_events']} thr."
        hw = f" | modifs: {s['context']['hw_changes']}" if s["context"].get("hw_changes") else ""
        lines.append(f"  {i}. {s['name']} — {s['verdict_label']} ({flag}, {thr}){hw}")

    if comp["temp_deltas"]:
        base_name = comp["base"]["name"] if comp.get("base") else "Référence"
        lines.append("")
        lines.append(f"Écarts thermiques ({comp['winner']['name']} vs {base_name}, neutre < {_fmt_num(NEUTRAL_TEMP_DELTA_C)} °C) :")
        for d in comp["temp_deltas"]:
            if d["delta"] is None:
                continue
            tag = {"better": "MIEUX", "worse": "PLUS CHAUD", "neutral": "équivalent"}.get(d["status"], "")
            norm_txt = ""
            if d.get("delta_norm") is not None:
                norm_txt = f" | ramené à l'ambiante : {_fmt_delta(d['delta_norm'], '°C')}"
            lines.append(
                f"  - {d['label']:<20} {_fmt_num(d['winner_val'])} °C vs {_fmt_num(d['ref_val'])} °C  "
                f"({_fmt_delta(d['delta'], '°C')})  [{tag}]{norm_txt}"
            )

    if comp["power_deltas"]:
        base_name = comp["base"]["name"] if comp.get("base") else "Référence"
        lines.append("")
        lines.append(f"Puissance ({comp['winner']['name']} vs {base_name}) :")
        for d in comp["power_deltas"]:
            if d["delta"] is None:
                continue
            lines.append(
                f"  - {d['label']:<20} {_fmt_num(d['winner_val'], 0)} W vs {_fmt_num(d['ref_val'], 0)} W  "
                f"({_fmt_delta(d['delta'], 'W', 0)})"
            )

    if comp["context_warnings"]:
        lines.append("")
        lines.append("⚠ Avertissements de contexte :")
        for w in comp["context_warnings"]:
            lines.append(f"  - {w}")

    return "\n".join(lines)


def render_comparison_csv(comp: Dict[str, Any], out_path: str = "") -> str:
    """Exporte la synthèse comparative (classement, écarts ΔT / ΔT_amb / ΔW, contexte) en CSV UTF-8."""
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["section", "rang_ou_capteur", "essai_ou_gagnant", "valeur_1_ou_verdict", "valeur_2_ou_erreurs", "ecart_ou_throttling", "ecart_ambiante_ou_conditions", "statut_ou_modifs"])
    for i, s in enumerate(comp["ranking"], 1):
        cond_bits = []
        if s["context"].get("ambient_temp"):
            cond_bits.append(f"amb={s['context']['ambient_temp']}")
        if s["context"].get("fan_speed"):
            cond_bits.append(f"fan={s['context']['fan_speed']}")
        if s["context"].get("chassis_cover"):
            cond_bits.append(f"capot={s['context']['chassis_cover']}")
        w.writerow([
            "classement",
            i,
            s["name"],
            s["verdict_label"],
            s["critical_errors"],
            s["throttle_events"],
            " | ".join(cond_bits),
            s["context"].get("hw_changes", ""),
        ])
    for d in comp["temp_deltas"]:
        w.writerow([
            "ecart_thermique",
            d["label"],
            comp["winner"]["name"],
            "" if d["winner_val"] is None else f"{d['winner_val']:.2f}",
            "" if d["ref_val"] is None else f"{d['ref_val']:.2f}",
            "" if d["delta"] is None else f"{d['delta']:.2f}",
            "" if d.get("delta_norm") is None else f"{d['delta_norm']:.2f}",
            d["status"],
        ])
    for d in comp["power_deltas"]:
        w.writerow([
            "puissance",
            d["label"],
            comp["winner"]["name"],
            "" if d["winner_val"] is None else f"{d['winner_val']:.1f}",
            "" if d["ref_val"] is None else f"{d['ref_val']:.1f}",
            "" if d["delta"] is None else f"{d['delta']:.1f}",
            "",
            d["status"],
        ])
    for warn in comp["context_warnings"]:
        w.writerow(["avertissement_contexte", "", "", warn, "", "", "", ""])
    txt = buf.getvalue()
    if out_path:
        parent = os.path.dirname(os.path.abspath(out_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
            f.write(txt)
    return txt


def export_comparison_json(comp: Dict[str, Any], out_path: str) -> str:
    """Enregistre la comparaison structurée en JSON UTF-8."""
    parent = os.path.dirname(os.path.abspath(out_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(comp, f, ensure_ascii=False, indent=2)
    return out_path


def default_comparison_filename(comp: Dict[str, Any], dt: Optional[datetime] = None) -> str:
    """Nom de fichier standardisé incluant les noms des essais comparés."""
    when = dt or datetime.now()
    names = [_safe_filename_part(s["name"], 20) for s in comp["ranking"][:3]]
    suffix = "_vs_".join(names)
    return f"comparaison_{suffix}_{when.strftime('%Y%m%d_%H%M%S')}.html"


def render_comparison_html(comp: Dict[str, Any], out_path: str = "") -> str:
    """Génère un rapport HTML autonome de comparaison A/B (thème sombre/orange + mode clair auto)."""
    winner = comp["winner"]
    base = comp.get("base")
    tied = comp["tied"]
    has_amb_norm = bool(comp.get("ambient_norm_available"))

    banner_color = "#f9e2af" if tied else "#a6e3a1"
    banner_icon = "⚖" if tied else "🏆"
    banner_title = "Essais équivalents" if tied else f"Meilleur essai : {winner['name']}"

    ranking_rows = []
    for i, s in enumerate(comp["ranking"], 1):
        badge_cls = "ok" if s["critical_errors"] == 0 and s["throttle_events"] == 0 else ("bad" if s["critical_errors"] > 0 else "warn")
        hw = _html.escape(s["context"].get("hw_changes") or "—")
        cond_bits = []
        if s["context"].get("ambient_temp"):
            cond_bits.append(f"Amb. {s['context']['ambient_temp']}")
        if s["context"].get("fan_speed"):
            cond_bits.append(f"Ventil. {s['context']['fan_speed']}")
        if s["context"].get("chassis_cover"):
            cond_bits.append(f"Capot {s['context']['chassis_cover']}")
        cond = _html.escape(" · ".join(cond_bits) or "—")
        medal = "🥇 " if (i == 1 and not tied) else ("🥈 " if i == 2 and not tied else f"{i}. ")
        ranking_rows.append(
            "<tr>"
            f"<td><b>{medal}{_html.escape(s['name'])}</b></td>"
            f"<td><span class='pill pill-{badge_cls}'>{_html.escape(s['verdict_label'])}</span></td>"
            f"<td>{s['critical_errors']}</td>"
            f"<td>{s['throttle_events']}</td>"
            f"<td>{cond}</td>"
            f"<td>{hw}</td>"
            "</tr>"
        )

    delta_rows = []
    for d in comp["temp_deltas"]:
        cls = {"better": "ok", "worse": "bad", "neutral": "muted"}.get(d["status"], "muted")
        d_txt = _fmt_delta(d["delta"], "°C") if d["delta"] is not None else "—"
        tag = {"better": "plus froid", "worse": "plus chaud", "neutral": "équivalent", "na": "non commun"}.get(d["status"], "")
        amb_td = ""
        if has_amb_norm:
            dn = d.get("delta_norm")
            amb_td = f"<td>{_html.escape(_fmt_delta(dn, '°C')) if dn is not None else '—'}</td>"
        delta_rows.append(
            "<tr>"
            f"<td>{_html.escape(d['label'])}</td>"
            f"<td>{_fmt_num(d['winner_val'])} °C</td>"
            f"<td>{_fmt_num(d['ref_val'])} °C</td>"
            f"<td><span class='pill pill-{cls}'>{_html.escape(d_txt)}</span> <span class='muted'>{_html.escape(tag)}</span></td>"
            f"{amb_td}"
            "</tr>"
        )

    power_rows = []
    for d in comp["power_deltas"]:
        d_txt = _fmt_delta(d["delta"], "W", 0) if d["delta"] is not None else "—"
        power_rows.append(
            "<tr>"
            f"<td>{_html.escape(d['label'])}</td>"
            f"<td>{_fmt_num(d['winner_val'], 0)} W</td>"
            f"<td>{_fmt_num(d['ref_val'], 0)} W</td>"
            f"<td>{_html.escape(d_txt)}</td>"
            "</tr>"
        )

    warn_html = ""
    if comp["context_warnings"]:
        items_html = "".join(f"<li>{_html.escape(w)}</li>" for w in comp["context_warnings"])
        warn_html = (
            "<div class='card warn-card'>"
            "<h2>⚠ Avertissements de contexte</h2>"
            f"<ul>{items_html}</ul>"
            "</div>"
        )

    bullets_html = ""
    if comp["bullet_lines"]:
        bullets_html = "<ul>" + "".join(f"<li>{_html.escape(b)}</li>" for b in comp["bullet_lines"]) + "</ul>"

    base_name = base["name"] if base else "—"
    delta_section = ""
    if delta_rows:
        amb_th = "<th>ΔT ramené à l'ambiante <span class='muted'>(indicatif)</span></th>" if has_amb_norm else ""
        amb_note = " · Colonne « ramené à l'ambiante » = (T<sub>max</sub> − T<sub>amb</sub>) comparé (indicatif, ne modifie pas le classement)." if has_amb_norm else ""
        delta_section = (
            "<div class='card'>"
            f"<h2>Écarts thermiques — {_html.escape(winner['name'])} vs {_html.escape(base_name)}</h2>"
            f"<p class='muted'>Zone neutre : &lt; {_fmt_num(NEUTRAL_TEMP_DELTA_C)} °C (traité comme équivalent).{amb_note}</p>"
            "<table><thead><tr><th>Capteur</th>"
            f"<th>{_html.escape(winner['name'])}</th>"
            f"<th>{_html.escape(base_name)}</th>"
            f"<th>Écart (ΔT)</th>{amb_th}</tr></thead>"
            f"<tbody>{''.join(delta_rows)}</tbody></table></div>"
        )
    power_section = ""
    if power_rows:
        power_section = (
            "<div class='card'>"
            f"<h2>Puissance — {_html.escape(winner['name'])} vs {_html.escape(base_name)}</h2>"
            "<table><thead><tr><th>Capteur</th>"
            f"<th>{_html.escape(winner['name'])}</th>"
            f"<th>{_html.escape(base_name)}</th>"
            "<th>Écart (ΔW)</th></tr></thead>"
            f"<tbody>{''.join(power_rows)}</tbody></table></div>"
        )

    css = (
        ":root{--bg-base:#0d0d0d;--bg-surface:#141414;--border-color:#2a2a2a;"
        "--text-main:#f0f0f0;--text-muted:#94a3b8;--accent:#ff6600;}"
        "*{box-sizing:border-box}body{background:var(--bg-base);color:var(--text-main);"
        "font-family:Inter,system-ui,-apple-system,sans-serif;margin:0;padding:28px;line-height:1.5}"
        "h1{margin:0 0 6px;font-size:24px}h2{margin:0 0 12px;font-size:17px}"
        ".muted{color:var(--text-muted);font-size:13px}"
        ".topbar{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:20px}"
        ".card{background:var(--bg-surface);border:1px solid var(--border-color);border-radius:12px;padding:18px 20px;margin-bottom:18px}"
        f".winner-card{{border-color:{banner_color};box-shadow:0 0 0 1px rgba(166,227,161,0.18)}}"
        ".warn-card{border-color:#f9e2af;background:rgba(249,226,175,0.06)}"
        ".pill{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:700}"
        ".pill-ok{background:rgba(166,227,161,0.14);color:#a6e3a1;border:1px solid rgba(166,227,161,0.4)}"
        ".pill-bad{background:rgba(243,139,168,0.14);color:#f38ba8;border:1px solid rgba(243,139,168,0.4)}"
        ".pill-warn{background:rgba(249,226,175,0.14);color:#f9e2af;border:1px solid rgba(249,226,175,0.4)}"
        ".pill-muted{background:rgba(148,163,184,0.14);color:#cbd5e1;border:1px solid rgba(148,163,184,0.3)}"
        "table{width:100%;border-collapse:collapse;font-size:13px;margin-top:8px}"
        "th,td{border-bottom:1px solid var(--border-color);padding:9px 10px;text-align:left;vertical-align:top}"
        "th{color:var(--text-muted);font-size:12px;text-transform:uppercase;letter-spacing:.03em}"
        ".theme-btn{background:var(--bg-surface);color:var(--text-main);border:1px solid var(--border-color);"
        "border-radius:8px;padding:7px 12px;cursor:pointer;font-weight:600}"
        "ul{margin:8px 0 0 18px;padding:0}"
    )

    light_css_tag = ""
    try:
        from core import theme
        light = theme.invert_css(css) + theme.HTML_LIGHT_EXTRA
        light_css_tag = f'<style id="lightCss" media="not all">{light}</style>'
    except Exception:
        light_css_tag = ""

    doc = (
        "<!DOCTYPE html><html lang='fr'><head><meta charset='UTF-8'>"
        f"<title>BenchSuite — Comparaison A/B</title><style>{css}</style>{light_css_tag}</head><body>"
        "<div class='topbar'><div>"
        "<h1>BenchSuite — Comparaison A/B</h1>"
        f"<p class='muted'>Généré le {_html.escape(comp['generated_at'])} · Priorité : fiabilité &amp; erreurs → throttling → températures (neutre &lt; {_fmt_num(NEUTRAL_TEMP_DELTA_C)} °C)</p>"
        "</div><button class='theme-btn' type='button' id='themeBtn' onclick='toggleTheme()'>🌙 Sombre</button></div>"
        "<div class='card winner-card'>"
        f"<h2>{banner_icon} {_html.escape(banner_title)}</h2>"
        f"<p>{_html.escape(comp['conclusion_text'])}</p>"
        f"{bullets_html}</div>"
        f"{warn_html}"
        "<div class='card'><h2>Classement des essais</h2>"
        "<table><thead><tr><th>Essai</th><th>Verdict</th><th>Erreurs</th><th>Throttling</th><th>Conditions</th><th>Modifications physiques</th></tr></thead>"
        f"<tbody>{''.join(ranking_rows)}</tbody></table></div>"
        f"{delta_section}{power_section}"
        "<script>function toggleTheme(){const l=document.getElementById('lightCss');const b=document.getElementById('themeBtn');if(!l)return;const on=l.media!=='all';l.media=on?'all':'not all';b.textContent=on?'☀ Clair':'🌙 Sombre';}</script>"
        "</body></html>"
    )

    if out_path:
        parent = os.path.dirname(os.path.abspath(out_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(doc)
    return doc
