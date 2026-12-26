# -*- coding: utf-8 -*-
"""
cpu_tuning.py — Lecture et application des paramètres CPU cpufreq (Intel / AMD).

Gère en particulier la contrainte noyau des pilotes EPP actifs (`amd-pstate-epp`
et `intel_pstate`) : lorsque le gouverneur `performance` est actif, le noyau
impose automatiquement le profil EPP `performance` (0) et renvoie `-EBUSY`
(`[Errno 16] Device or resource busy`) si l'on tente d'écrire une autre valeur
dans `energy_performance_preference`.
"""

from __future__ import annotations

import glob
import json
import os
import sys

from core.privileged import run_elevated

SYSFS_CPU_ROOT = "/sys/devices/system/cpu"


def governor_locks_epp(governor: str) -> bool:
    """Retourne True si le gouverneur sélectionné impose le profil EPP `performance`."""
    return (governor or "").strip() == "performance"


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read().strip()


def _find_first_cpufreq_dir(sysfs_root: str) -> str:
    """Retourne le dossier cpufreq de cpu0 ou, à défaut, du premier CPU disponible."""
    cpu0 = os.path.join(sysfs_root, "cpu0", "cpufreq")
    if os.path.isdir(cpu0):
        return cpu0
    candidates = []
    for path in glob.glob(os.path.join(sysfs_root, "cpu[0-9]*", "cpufreq")):
        cpu_name = os.path.basename(os.path.dirname(path))
        suffix = cpu_name[3:]
        if suffix.isdigit() and os.path.isdir(path):
            candidates.append((int(suffix), path))
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1] if candidates else ""


def get_cpu_topology_details(sysfs_root: str = SYSFS_CPU_ROOT) -> dict:
    """Récupère l'état actuel de la configuration CPU depuis sysfs."""
    details = {
        "driver": "Inconnu",
        "governors": ["performance", "powersave"],
        "cur_governor": "powersave",
        "epp_available": [],
        "cur_epp": "",
        "min_freq_mhz": 0,
        "max_freq_mhz": 0,
        "hardware_min_mhz": 0,
        "hardware_max_mhz": 0,
        "turbo_enabled": True,
        "turbo_supported": False,
        "turbo_path": "",
    }

    cpufreq_dir = _find_first_cpufreq_dir(sysfs_root)
    if cpufreq_dir:
        def _safe_read(filename: str) -> str:
            p = os.path.join(cpufreq_dir, filename)
            if not os.path.exists(p):
                return ""
            try:
                return _read_text(p)
            except Exception:
                return ""

        drv = _safe_read("scaling_driver")
        if drv:
            details["driver"] = drv

        govs = _safe_read("scaling_available_governors")
        if govs:
            details["governors"] = govs.split()

        cur_gov = _safe_read("scaling_governor")
        if cur_gov:
            details["cur_governor"] = cur_gov

        for key, fname in (
            ("hardware_min_mhz", "cpuinfo_min_freq"),
            ("hardware_max_mhz", "cpuinfo_max_freq"),
            ("min_freq_mhz", "scaling_min_freq"),
            ("max_freq_mhz", "scaling_max_freq"),
        ):
            raw = _safe_read(fname)
            if raw:
                try:
                    details[key] = int(raw) // 1000
                except ValueError:
                    pass

        epp_avail = _safe_read("energy_performance_available_preferences")
        if epp_avail:
            details["epp_available"] = epp_avail.split()
            cur_epp = _safe_read("energy_performance_preference")
            if cur_epp:
                details["cur_epp"] = cur_epp

    # Détection Turbo Boost
    intel_turbo = os.path.join(sysfs_root, "intel_pstate", "no_turbo")
    amd_boost = os.path.join(sysfs_root, "cpufreq", "boost")

    if os.path.exists(intel_turbo):
        details["turbo_supported"] = True
        details["turbo_path"] = intel_turbo
        try:
            details["turbo_enabled"] = _read_text(intel_turbo) == "0"
        except Exception:
            pass
    elif os.path.exists(amd_boost):
        details["turbo_supported"] = True
        details["turbo_path"] = amd_boost
        try:
            details["turbo_enabled"] = _read_text(amd_boost) == "1"
        except Exception:
            pass

    return details


_APPLY_CPU_SCRIPT = """import glob, json, os, sys

cfg = json.loads(sys.argv[1])
sysfs_root = cfg.get("sysfs_root") or "/sys/devices/system/cpu"
governor = (cfg.get("governor") or "").strip()
epp = (cfg.get("epp") or "").strip()
min_freq_mhz = int(cfg.get("min_freq_mhz") or 0)
max_freq_mhz = int(cfg.get("max_freq_mhz") or 0)
turbo_path = cfg.get("turbo_path") or ""
turbo_val = cfg.get("turbo_val") or ""

writes = 0
errors = []
seen_labels = set()


def record_error(label, exc):
    if label not in seen_labels:
        seen_labels.add(label)
        errors.append(f"{label} : {exc}")


def read_str(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except Exception:
        return None


def read_int(path):
    txt = read_str(path)
    if txt is None:
        return None
    try:
        return int(txt)
    except ValueError:
        return None


def write_if_changed(path, value, label):
    global writes
    cur = read_str(path)
    if cur == value:
        return True
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(value)
        writes += 1
        return True
    except Exception as exc:
        record_error(label, exc)
        return False


cpu_dirs = []
for cpufreq_dir in glob.glob(os.path.join(sysfs_root, "cpu[0-9]*", "cpufreq")):
    cpu_dir = os.path.dirname(cpufreq_dir)
    cpu_name = os.path.basename(cpu_dir)
    suffix = cpu_name[3:]
    if not suffix.isdigit() or not os.path.isdir(cpufreq_dir):
        continue
    online_path = os.path.join(cpu_dir, "online")
    if os.path.exists(online_path) and read_str(online_path) == "0":
        continue
    cpu_dirs.append((int(suffix), cpufreq_dir))

cpu_dirs.sort(key=lambda item: item[0])
cpufreq_dirs = [item[1] for item in cpu_dirs]

# 1. Gouverneur CPU (toujours en premier : passer de performance -> powersave déverrouille EPP)
if governor:
    for d in cpufreq_dirs:
        p = os.path.join(d, "scaling_governor")
        if os.path.exists(p):
            avail = read_str(os.path.join(d, "scaling_available_governors"))
            if avail is not None and governor not in avail.split():
                record_error(f"Gouverneur ({governor})", "non disponible dans scaling_available_governors")
                continue
            write_if_changed(p, governor, f"Gouverneur ({governor})")

# 2. Profil d'énergie EPP (uniquement hors gouverneur performance, qui force EPP=performance et renvoie EBUSY sinon)
epp_forced_by_governor = False
if epp:
    if governor == "performance":
        epp_forced_by_governor = True
    else:
        for d in cpufreq_dirs:
            p = os.path.join(d, "energy_performance_preference")
            if os.path.exists(p):
                avail_epp = read_str(os.path.join(d, "energy_performance_available_preferences"))
                if avail_epp is not None and epp not in avail_epp.split():
                    record_error(f"Profil EPP ({epp})", "non disponible dans energy_performance_available_preferences")
                    continue
                write_if_changed(p, epp, f"Profil EPP ({epp})")

# 3. Bornes de fréquence (respecter min <= max pendant la transition pour éviter EINVAL)
if min_freq_mhz > 0 and max_freq_mhz > 0:
    for d in cpufreq_dirs:
        p_min = os.path.join(d, "scaling_min_freq")
        p_max = os.path.join(d, "scaling_max_freq")
        if not (os.path.exists(p_min) and os.path.exists(p_max)):
            continue
        t_min = min_freq_mhz * 1000
        t_max = max_freq_mhz * 1000
        hw_min = read_int(os.path.join(d, "cpuinfo_min_freq"))
        hw_max = read_int(os.path.join(d, "cpuinfo_max_freq"))
        if hw_min is not None and hw_max is not None and hw_min <= hw_max:
            t_min = max(hw_min, min(t_min, hw_max))
            t_max = max(hw_min, min(t_max, hw_max))
        if t_min > t_max:
            t_min = t_max

        cur_max = read_int(p_max)
        if cur_max is not None and t_min > cur_max:
            write_if_changed(p_max, str(t_max), "Fréquence maximale")
            write_if_changed(p_min, str(t_min), "Fréquence minimale")
        else:
            write_if_changed(p_min, str(t_min), "Fréquence minimale")
            write_if_changed(p_max, str(t_max), "Fréquence maximale")

# 4. Turbo Boost — liste blanche stricte (jamais d'écriture arbitraire hors intel_pstate/no_turbo ou cpufreq/boost)
if turbo_path:
    allowed_turbo = {
        os.path.realpath(os.path.join(sysfs_root, "intel_pstate", "no_turbo")),
        os.path.realpath(os.path.join(sysfs_root, "cpufreq", "boost")),
    }
    real_turbo = os.path.realpath(turbo_path)
    if real_turbo not in allowed_turbo:
        record_error("Turbo Boost", f"chemin non autorisé : {turbo_path}")
    elif turbo_val not in ("0", "1"):
        record_error("Turbo Boost", f"valeur non autorisée : {turbo_val}")
    elif os.path.exists(real_turbo):
        write_if_changed(real_turbo, turbo_val, "Turbo Boost")

print(json.dumps({
    "success": len(errors) == 0,
    "writes": writes,
    "errors": errors,
    "epp_forced_by_governor": epp_forced_by_governor,
}))
"""


def _allowed_turbo_paths(sysfs_root: str = SYSFS_CPU_ROOT) -> set:
    """Retourne les deux seuls chemins sysfs autorisés pour le réglage Turbo Boost."""
    return {
        os.path.realpath(os.path.join(sysfs_root, "intel_pstate", "no_turbo")),
        os.path.realpath(os.path.join(sysfs_root, "cpufreq", "boost")),
    }


def apply_cpu_settings(
    governor: str,
    epp: str,
    min_freq_mhz: int,
    max_freq_mhz: int,
    turbo_enabled: bool,
    turbo_path: str,
    sysfs_root: str = SYSFS_CPU_ROOT,
) -> tuple[bool, str]:
    """Applique globalement les paramètres CPU via un script Python exécuté avec privilèges."""
    turbo_val = ""
    if turbo_path:
        real_turbo = os.path.realpath(turbo_path)
        if real_turbo not in _allowed_turbo_paths(sysfs_root):
            return False, f"Chemin Turbo Boost non autorisé : {turbo_path}"
        if real_turbo == os.path.realpath(os.path.join(sysfs_root, "intel_pstate", "no_turbo")):
            turbo_val = "0" if turbo_enabled else "1"
        else:
            turbo_val = "1" if turbo_enabled else "0"
        turbo_path = real_turbo

    payload = {
        "sysfs_root": sysfs_root,
        "governor": governor,
        "epp": epp,
        "min_freq_mhz": int(min_freq_mhz),
        "max_freq_mhz": int(max_freq_mhz),
        "turbo_path": turbo_path,
        "turbo_val": turbo_val,
    }

    try:
        from core.resources import get_system_python
        res = run_elevated([get_system_python(), "-I", "-c", _APPLY_CPU_SCRIPT, json.dumps(payload)], timeout=30)
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout.strip())
                errors = data.get("errors") or []
                if errors:
                    return False, "Erreur partielle : " + " | ".join(errors)
                if data.get("epp_forced_by_governor") and epp and epp != "performance":
                    return (
                        True,
                        "Configuration CPU appliquée (profil EPP fixé à « performance » par le gouverneur).",
                    )
                return True, "Configuration CPU appliquée avec succès !"
            except Exception as ex:
                return False, f"Erreur de décodage des résultats : {str(ex)}"
        else:
            err_msg = res.stderr.strip() or res.stdout.strip() or f"Code retour {res.returncode}"
            if res.returncode == 126 or "polkit" in err_msg.lower() or "not authorized" in err_msg.lower():
                return False, "Authentification refusée ou annulée."
            return False, f"Erreur d'élévation de privilèges : {err_msg}"
    except Exception as e:
        return False, f"Échec de l'exécution : {str(e)}"
