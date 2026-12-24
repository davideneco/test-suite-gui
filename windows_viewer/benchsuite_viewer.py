#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
windows_viewer/benchsuite_viewer.py — Visionneuse et base SQLite locale pour Windows/Linux.

Scanne un dossier unique contenant les rapports BenchSuite (.json, .html, .pdf, .csv,
dmesg_*.txt, fleet_summary.*, state.json...), alimente une base SQLite (benchsuite.db)
sans dépendance externe (bibliothèque standard Python 3.10+ uniquement) et ouvre une
interface web locale sur 127.0.0.1 pour consulter, filtrer, comparer et ouvrir tous les fichiers.
"""

import argparse
import contextlib
import csv
import datetime as _dt
import hashlib
import html as _html
import io
import json
import mimetypes
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


VIEWER_VERSION = "1.0.49"
DB_SCHEMA_VERSION = 2
IGNORED_FILES = {"benchsuite.db", "benchsuite.db-wal", "benchsuite.db-shm", "benchsuite.db-journal"}
IGNORED_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules"}

# Motifs d'erreurs critiques/avertissements pour le surlignage des journaux dmesg
DMESG_ERR_RE = re.compile(
    r"(NVRM:\s*Xid|MCE|Hardware Error|AER:|PCIe Bus Error|ECC|Uncorrected|"
    r"nvme\d*.*(?:error|timeout|reset|I/O)|I/O error,\s*dev|"
    r"Out of memory|oom-killer|Call Trace|BUG:|Oops:|panic|EDAC|"
    r"thermal throttling|critical temperature|segfault)",
    re.IGNORECASE,
)


def _norm_rel(path: Path, root: Path) -> str:
    """Chemin relatif POSIX (avec /) pour stockage portable Windows/Linux en BDD."""
    return path.resolve().relative_to(root.resolve()).as_posix()


def _safe_resolve(root: Path, rel_path: str) -> Optional[Path]:
    """Résout un chemin relatif en garantissant qu'il reste strictement dans `root`."""
    if not rel_path or "\x00" in rel_path:
        return None
    clean = rel_path.replace("\\", "/").lstrip("/")
    try:
        root_res = root.resolve()
        target = (root_res / clean).resolve()
        if target == root_res or not target.is_relative_to(root_res):
            return None
        if not target.is_file():
            return None
        return target
    except Exception:
        return None


def _read_text_auto(path: Path, max_bytes: int = 2_000_000) -> Tuple[str, str]:
    """Lit un fichier texte avec détection d'encodage (UTF-8, BOM, UTF-16, Windows-1252)."""
    with open(path, "rb") as f:
        raw = f.read(max_bytes)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or (b"\x00" in raw[:512]):
        try:
            return raw.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8(lossy)"


def _parse_csv_preview(path: Path, max_rows: int = 300) -> Dict[str, Any]:
    """Lit et normalise un CSV BenchSuite/Windows (détection séparateur et encodage)."""
    text, enc = _read_text_auto(path, max_bytes=1_500_000)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {"encoding": enc, "delimiter": ",", "headers": [], "rows": [], "truncated": False}
    sample = "\n".join(lines[:20])
    delim = ","
    for cand in (";", ",", "\t", "|"):
        counts = [ln.count(cand) for ln in lines[:10] if ln.strip()]
        if counts and min(counts) >= 1:
            delim = cand
            break
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
        delim = dialect.delimiter
    except Exception:
        pass
    reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delim)
    all_rows = []
    truncated = False
    for idx, row in enumerate(reader):
        if idx > max_rows:
            truncated = True
            break
        all_rows.append(row)
    headers = all_rows[0] if all_rows else []
    body = all_rows[1:] if len(all_rows) > 1 else []
    return {"encoding": enc, "delimiter": delim, "headers": headers, "rows": body, "truncated": truncated}


def _classify_file(path: Path, is_report_json: Optional[bool] = None) -> str:
    """Classe un fichier généré par BenchSuite selon son nom et son extension."""
    name = path.name.lower()
    ext = path.suffix.lower()
    if name.startswith("fleet_summary"):
        return "fleet"
    if (name.startswith("dmesg") or "_dmesg_" in name or name.endswith("_dmesg.txt") or name.endswith("_dmesg.log")) and ext in (".txt", ".log", ""):
        return "dmesg"
    if name in ("state.json", "benchsuite_history.json") or "history" in name and ext == ".json":
        return "session_state"
    if ext == ".json":
        if is_report_json is True:
            return "report_json"
        if is_report_json is False:
            return "json_other"
        return "report_json" if name.startswith("benchsuite_report") else "json_other"
    if ext in (".html", ".htm"):
        return "report_html"
    if ext == ".pdf":
        return "report_pdf"
    if ext == ".csv":
        return "report_csv"
    if ext in (".txt", ".log"):
        return "log_text"
    return "other"


def _is_benchsuite_report_json(data: Any) -> bool:
    """Vérifie qu'un objet JSON correspond à un rapport BenchSuite (actuel ou ancien)."""
    if not isinstance(data, dict):
        return False
    return (
        "results" in data and isinstance(data.get("results"), list)
        and ("benchsuite_version" in data or "system" in data or "summary" in data or "verdict" in data)
    )


_HTML_PAYLOAD_RE = re.compile(rb'<script[^>]*\bid=["\']payload["\'][^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)


def _extract_payload_from_html(raw_bytes: bytes) -> Optional[bytes]:
    """Extrait le JSON embarqué (<script id="payload">) d'un rapport HTML BenchSuite."""
    m = _HTML_PAYLOAD_RE.search(raw_bytes)
    if not m:
        return None
    inner = m.group(1).strip()
    if not inner:
        return None
    return inner.replace(b"<\\/", b"</")


def _norm_dir(dir_rel: Optional[str]) -> str:
    """Normalise un chemin relatif de dossier ('.' pour la racine, POSIX sans slash final)."""
    d = str(dir_rel or ".").replace("\\", "/").strip("/")
    return d or "."


def _match_folder(dir_rel: Optional[str], folder: str, include_subfolders: bool = True) -> bool:
    """Indique si `dir_rel` correspond au dossier `folder` (avec ou sans ses sous-dossiers)."""
    f = str(folder or "").replace("\\", "/").strip("/")
    if not f:
        return True
    d = _norm_dir(dir_rel)
    if f == ".":
        return d == "."
    if include_subfolders:
        return d == f or d.startswith(f + "/")
    return d == f


def _folder_sort_key(path: str) -> Tuple:
    """Clé de tri hiérarchique naturel pour les dossiers ('.' d'abord, puis arbre par segments)."""
    if path == ".":
        return (0,)
    parts = []
    for seg in path.split("/"):
        toks = tuple(
            (0, int(tok)) if tok.isdigit() else (1, tok.lower())
            for tok in re.split(r"(\d+)", seg) if tok
        )
        parts.append(toks)
    return (1, tuple(parts))


def _extract_gpu_metrics(data: dict) -> Dict[str, Any]:
    """Extrait les métriques GPU/thermiques clés en tolérant les anciens schémas."""
    snap = ((data.get("system") or {}).get("snapshot_at_start") or {})
    gpu_list = snap.get("gpus") or snap.get("gpu") or []
    if not isinstance(gpu_list, list):
        gpu_list = []
    compute_gpus = [
        g for g in gpu_list
        if isinstance(g, dict) and not any(
            x in str(g.get("nom") or g.get("modele") or "").lower()
            for x in ("aspeed", "matrox", "vga compatible")
        )
    ]

    tel_gpus = ((data.get("telemetry_summary") or {}).get("gpus") or [])
    core_vals = [float(g["temp_core_max_c"]) for g in tel_gpus if isinstance(g, dict) and g.get("temp_core_max_c") is not None]
    hs_vals = [float(g["temp_hotspot_max_c"]) for g in tel_gpus if isinstance(g, dict) and g.get("temp_hotspot_max_c") is not None]
    throttled = any(bool(g.get("throttle_detected")) for g in tel_gpus if isinstance(g, dict))

    # Repli sur les résultats individuels si telemetry_summary est absent (anciens rapports)
    if not core_vals or not throttled:
        for r in data.get("results", []):
            if not isinstance(r, dict):
                continue
            m = r.get("metrics") or {}
            for k, v in m.items():
                if not isinstance(v, (int, float)):
                    continue
                lk = str(k).lower()
                if lk.endswith("temp_max_c") or lk in ("gpu_temp_max_c", "temp_gpu_max_c"):
                    core_vals.append(float(v))
                elif "hotspot" in lk and "max" in lk:
                    hs_vals.append(float(v))
                elif "throttle" in lk and "sample" in lk and v > 0:
                    throttled = True
            if m.get("throttle_detected"):
                throttled = True

    return {
        "gpu_count": max(len(compute_gpus), len(tel_gpus)),
        "gpu_temp_max_c": round(max(core_vals), 1) if core_vals else None,
        "gpu_hotspot_max_c": round(max(hs_vals), 1) if hs_vals else None,
        "throttle_detected": 1 if throttled else 0,
    }


def _to_float_opt(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return round(f, 2) if f == f else None
    if isinstance(val, str):
        m = re.search(r"-?\d+(?:[.,]\d+)?", val.strip())
        if m:
            try:
                return round(float(m.group(0).replace(",", ".")), 2)
            except ValueError:
                return None
    return None


def _extract_gpu_rows_for_db(data: dict) -> List[Dict[str, Any]]:
    """Extrait une ligne par GPU pour la table relationnelle `gpu_telemetry`."""
    rows: List[Dict[str, Any]] = []
    seen_idx = set()
    tel_gpus = ((data.get("telemetry_summary") or {}).get("gpus") or [])
    if isinstance(tel_gpus, list):
        for pos, g in enumerate(tel_gpus):
            if not isinstance(g, dict):
                continue
            try:
                gi = int(g.get("gpu_index", pos))
            except (TypeError, ValueError):
                gi = pos
            seen_idx.add(gi)
            rows.append({
                "gpu_index": gi,
                "label": str(g.get("label") or f"GPU {gi}"),
                "temp_core_max_c": _to_float_opt(g.get("temp_core_max_c")),
                "temp_core_moy_c": _to_float_opt(g.get("temp_core_moy_c")),
                "temp_hotspot_max_c": _to_float_opt(g.get("temp_hotspot_max_c")),
                "temp_hotspot_moy_c": _to_float_opt(g.get("temp_hotspot_moy_c")),
                "temp_vram_max_c": _to_float_opt(g.get("temp_vram_max_c")),
                "delta_hotspot_moy_c": _to_float_opt(g.get("delta_hotspot_moy_c")),
                "delta_hotspot_p95_c": _to_float_opt(g.get("delta_hotspot_p95_c")),
                "delta_status": str(g.get("delta_hotspot_status") or g.get("delta_status") or ""),
                "power_moy_w": _to_float_opt(g.get("power_moy_w")),
                "power_max_w": _to_float_opt(g.get("power_max_w")),
                "freq_min_mhz": _to_float_opt(g.get("freq_min_mhz")),
                "freq_max_mhz": _to_float_opt(g.get("freq_max_mhz")),
                "throttle_detected": 1 if (g.get("throttle_detected") or (_to_float_opt(g.get("throttle_samples")) or 0) > 0) else 0,
                "throttle_samples": int(_to_float_opt(g.get("throttle_samples")) or 0),
            })

    # Repli : compléter depuis les métriques scalaires gpu{i}_* si telemetry_summary est absent
    by_idx: Dict[int, Dict[str, Any]] = {}
    for r in data.get("results") or []:
        if not isinstance(r, dict):
            continue
        m = r.get("metrics") or {}
        if not isinstance(m, dict):
            continue
        for k, v in m.items():
            fv = _to_float_opt(v)
            if fv is None:
                continue
            mg = re.match(r"^gpu(\d+)_(.+)$", str(k).lower())
            if not mg:
                continue
            gi, sub = int(mg.group(1)), mg.group(2)
            if gi in seen_idx:
                continue
            d = by_idx.setdefault(gi, {
                "gpu_index": gi, "label": f"GPU {gi}",
                "temp_core_max_c": None, "temp_core_moy_c": None,
                "temp_hotspot_max_c": None, "temp_hotspot_moy_c": None,
                "temp_vram_max_c": None, "delta_hotspot_moy_c": None,
                "delta_hotspot_p95_c": None, "delta_status": "",
                "power_moy_w": None, "power_max_w": None,
                "freq_min_mhz": None, "freq_max_mhz": None,
                "throttle_detected": 0, "throttle_samples": 0,
            })
            if "hotspot" in sub and "max" in sub:
                if d["temp_hotspot_max_c"] is None or fv > d["temp_hotspot_max_c"]:
                    d["temp_hotspot_max_c"] = fv
            elif ("vram" in sub or "mem_temp" in sub) and "max" in sub:
                if d["temp_vram_max_c"] is None or fv > d["temp_vram_max_c"]:
                    d["temp_vram_max_c"] = fv
            elif ("temp_core" in sub or "temp_max" in sub) and "limit" not in sub:
                if d["temp_core_max_c"] is None or fv > d["temp_core_max_c"]:
                    d["temp_core_max_c"] = fv
            elif "power_moy" in sub or "power_avg" in sub:
                if d["power_moy_w"] is None or fv > d["power_moy_w"]:
                    d["power_moy_w"] = fv
            elif "power_max" in sub:
                if d["power_max_w"] is None or fv > d["power_max_w"]:
                    d["power_max_w"] = fv
            elif "throttle_samples" in sub and fv > 0:
                d["throttle_detected"] = 1
                d["throttle_samples"] = max(d["throttle_samples"], int(fv))
    rows.extend(by_idx[i] for i in sorted(by_idx))
    rows.sort(key=lambda x: x["gpu_index"])
    return rows


def _extract_sensors_for_db(data: dict) -> List[Dict[str, Any]]:
    """Extrait les résumés de capteurs CPU/stockage/puissance pour la table `sensors_summary`."""
    agg: Dict[str, Dict[str, Any]] = {}

    def _rec(key: str, label: str, cat: str, unit: str, val_max: Optional[float], val_avg: Optional[float] = None) -> None:
        if val_max is None and val_avg is None:
            return
        cur = agg.get(key)
        if not cur:
            agg[key] = {
                "sensor_key": key, "sensor_label": label, "category": cat,
                "value_max": val_max, "value_avg": val_avg, "unit": unit,
            }
            return
        if val_max is not None and (cur["value_max"] is None or val_max > cur["value_max"]):
            cur["value_max"] = val_max
        if val_avg is not None and (cur["value_avg"] is None or val_avg > cur["value_avg"]):
            cur["value_avg"] = val_avg

    for r in data.get("results") or []:
        if not isinstance(r, dict):
            continue
        m = r.get("metrics") or {}
        if not isinstance(m, dict):
            continue
        cat_l = str(r.get("category") or "").lower()
        ser = m.get("series") if isinstance(m.get("series"), dict) else {}
        for rk, arr in ser.items():
            if not isinstance(arr, list) or not arr:
                continue
            vals = [fv for fv in (_to_float_opt(x) for x in arr) if fv is not None]
            if not vals:
                continue
            mx, avg = round(max(vals), 2), round(sum(vals) / len(vals), 2)
            k = str(rk).lower().strip()
            mc = re.match(r"^cpu(\d+).*temp", k)
            if mc:
                i = mc.group(1)
                _rec(f"cpu{i}_temp", f"CPU{i}", "cpu_temp", "°C", mx, avg)
                continue
            if ("cpu_temp" in k or "package_temp" in k or "tctl" in k or "tdie" in k) and "limit" not in k:
                _rec("cpu_temp", "CPU", "cpu_temp", "°C", mx, avg)
                continue
            if ("cpu" in k and ("power" in k or "watt" in k)) or k == "rapl_power_w":
                _rec("cpu_power", "Puissance CPU", "power", "W", mx, avg)
                continue
            ms = re.match(r"^(ssd|hdd)(\d+).*temp", k)
            if ms:
                _rec(f"{ms.group(1)}{ms.group(2)}_temp", f"{ms.group(1).upper()} {ms.group(2)}", "storage_temp", "°C", mx, avg)
                continue
            if ("disk" in k or "nvme" in k or "drive" in k) and "temp" in k and "limit" not in k:
                _rec("disk_temp_max", "Stockage (max)", "storage_temp", "°C", mx, avg)

        for mk, mv in m.items():
            if mk == "series":
                continue
            fv = _to_float_opt(mv)
            if fv is None:
                continue
            kl = str(mk).lower()
            mc = re.match(r"^cpu(\d+)_temp(?:_max)?(?:_c)?$", kl)
            if mc:
                _rec(f"cpu{mc.group(1)}_temp", f"CPU{mc.group(1)}", "cpu_temp", "°C", fv)
            elif kl in ("cpu_temp_max_c", "cpu_temp_max", "package_temp_max_c"):
                _rec("cpu_temp", "CPU", "cpu_temp", "°C", fv)
            elif kl in ("disk_temp_max_c", "ssd_temp_max_c", "hdd_temp_max_c"):
                _rec("disk_temp_max", "Stockage (max)", "storage_temp", "°C", fv)
            elif kl in ("cpu_power_moy_w", "cpu_power_avg_w", "power_moy_w"):
                _rec("cpu_power", "Puissance CPU", "power", "W", None, fv)
            elif kl == "temp_max_c":
                if "cpu" in cat_l:
                    _rec("cpu_temp", "CPU", "cpu_temp", "°C", fv)
                elif any(x in cat_l for x in ("stockage", "storage", "ssd", "hdd", "nvme")):
                    _rec("disk_temp_max", "Stockage (max)", "storage_temp", "°C", fv)

    return [agg[k] for k in sorted(agg)]


def _extract_report_summary(path: Path, root: Path, raw_bytes: bytes, payload_bytes: Optional[bytes] = None) -> Optional[Dict[str, Any]]:
    """Parse un rapport JSON BenchSuite (ou payload extrait d'un HTML) et extrait les champs SQLite."""
    src_bytes = payload_bytes if payload_bytes is not None else raw_bytes
    try:
        data = json.loads(src_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not _is_benchsuite_report_json(data):
        return None

    meta = data.get("metadata") or {}
    sys_blk = data.get("system") or {}
    snap = sys_blk.get("snapshot_at_start") or {}
    cpu_blk = snap.get("cpu") or {}
    ram_blk = snap.get("ram") or {}
    os_blk = snap.get("os") or {}
    verdict = data.get("verdict") or {}
    summary = data.get("summary") or {}
    results = [r for r in (data.get("results") or []) if isinstance(r, dict)]

    crit_faults = 0
    warn_faults = 0
    pcie_anomalies = 0
    inv_diffs = 0
    alerts = []
    alerts_rows: List[Dict[str, str]] = []

    def _add_alert_row(bench_name: str, severity: str, category: str, title: str, description: str, device: str = "") -> None:
        sev = str(severity or "warn").lower()
        if sev in ("error", "critical", "crit", "fail", "fatal"):
            sev = "critical"
        elif sev in ("warning", "warn"):
            sev = "warn"
        else:
            sev = "info"
        alerts_rows.append({
            "bench_name": str(bench_name or ""),
            "severity": sev,
            "category": str(category or ""),
            "title": str(title or ""),
            "description": str(description or ""),
            "device": str(device or ""),
        })

    for r in verdict.get("rules") or []:
        if isinstance(r, dict) and r.get("level") in ("fail", "warn"):
            alerts.append({"source": "verdict", "level": r.get("level"), "label": r.get("label", ""), "detail": r.get("detail", "")})
            _add_alert_row("", r.get("level", "warn"), "verdict", r.get("label", ""), r.get("detail", ""))

    for da in data.get("diagnostic_alerts") or []:
        if isinstance(da, dict):
            devs = ", ".join(str(x) for x in (da.get("devices") or []) if x)
            _add_alert_row("", da.get("type", "warn"), da.get("category", "diagnostic"), da.get("title", ""), da.get("desc", ""), devs)

    camp = data.get("inventory_campaign")
    if isinstance(camp, dict):
        findings = camp.get("findings") or []
        sel_new = camp.get("sel_new") or []
        inv_diffs += len(findings) + len(sel_new)
        for fnd in findings:
            if isinstance(fnd, dict):
                alerts.append({"source": "inventaire", "level": fnd.get("level", "warn"), "label": fnd.get("label", ""), "detail": fnd.get("detail", "")})
                _add_alert_row("", fnd.get("level", "warn"), "inventaire", fnd.get("label", ""), fnd.get("detail", ""))

    benches = []
    for r in results:
        rname = str(r.get("name") or "")
        m = r.get("metrics") or {}
        if not isinstance(m, dict):
            m = {}
        evs = []
        for ek in ("hardware_events", "fault_events"):
            if isinstance(m.get(ek), list):
                evs.extend(e for e in m[ek] if isinstance(e, dict))
        r_crit = sum(1 for e in evs if str(e.get("severity") or e.get("level") or "critical").lower() in ("critical", "crit", "fail", "error", "fatal"))
        r_warn = len(evs) - r_crit
        crit_faults += r_crit
        warn_faults += r_warn
        for e in evs:
            _add_alert_row(
                rname,
                str(e.get("severity") or e.get("level") or "critical"),
                str(e.get("category") or e.get("type") or "hardware"),
                str(e.get("category") or e.get("type") or "Événement matériel"),
                str(e.get("line") or e.get("message") or e.get("detail") or ""),
                str(e.get("device") or ""),
            )

        pl = m.get("pcie_links") if isinstance(m.get("pcie_links"), dict) else {}
        for dev in pl.get("periphériques") or pl.get("peripheriques") or []:
            if isinstance(dev, dict) and dev.get("anomalies"):
                pcie_anomalies += len(dev["anomalies"])
                for an in dev["anomalies"]:
                    if isinstance(an, dict):
                        _add_alert_row(
                            rname,
                            str(an.get("level") or "warn"),
                            "pcie",
                            str(an.get("label") or an.get("code") or "Anomalie PCIe"),
                            str(dev.get("nom") or ""),
                            str(dev.get("bus") or ""),
                        )

        idiff = m.get("inventory_diff") if isinstance(m.get("inventory_diff"), dict) else {}
        if idiff:
            inv_diffs += len(idiff.get("findings") or []) + len(idiff.get("sel_new") or [])
            for fnd in idiff.get("findings") or []:
                if isinstance(fnd, dict):
                    _add_alert_row(rname, str(fnd.get("level") or "warn"), "inventaire", str(fnd.get("label") or ""), str(fnd.get("detail") or ""))

        benches.append({
            "bench_name": rname,
            "category": str(r.get("category") or ""),
            "status": str(r.get("status") or ""),
            "score": float(r["score"]) if isinstance(r.get("score"), (int, float)) else None,
            "unit": str(r.get("unit") or ""),
            "duration_s": float(r["duration_s"]) if isinstance(r.get("duration_s"), (int, float)) else None,
            "timestamp": str(r.get("timestamp") or ""),
            "notes": str(r.get("notes") or ""),
            "command": str(r.get("command") or m.get("command") or ""),
            "fault_count": r_crit + r_warn,
        })

    gpu_info = _extract_gpu_metrics(data)
    gpu_rows = _extract_gpu_rows_for_db(data)
    sensor_rows = _extract_sensors_for_db(data)
    incomplete_list = snap.get("sections_incompletes") or []
    st = path.stat()

    ram_val = ram_blk.get("total_go") or ram_blk.get("total_gb")
    try:
        ram_gb = round(float(ram_val), 1) if ram_val is not None else None
    except (TypeError, ValueError):
        ram_gb = None

    alerts_text = " ".join(
        " ".join(x for x in (a["category"], a["title"], a["description"], a["device"]) if x)
        for a in alerts_rows[:60]
    )

    return {
        "rel_path": _norm_rel(path, root),
        "dir_rel_path": _norm_rel(path.parent, root) if path.parent.resolve() != root.resolve() else ".",
        "file_name": path.name,
        "file_size": st.st_size,
        "mtime": st.st_mtime,
        "sha1": hashlib.sha1(raw_bytes).hexdigest(),
        "exported_at": str(data.get("exported_at") or ""),
        "benchsuite_version": str(data.get("benchsuite_version") or ""),
        "system_name": str(meta.get("system_name") or sys_blk.get("name") or path.parent.name),
        "model": str(meta.get("model") or ""),
        "board_product": str(meta.get("board_product") or ""),
        "serial": str(meta.get("serial") or ""),
        "chassis_serial": str(meta.get("chassis_serial") or ""),
        "board_serial": str(meta.get("board_serial") or ""),
        "order_no": str(meta.get("order_no") or ""),
        "operator": str(meta.get("operator") or ""),
        "client": str(meta.get("client") or ""),
        "ambient_temp": str(meta.get("ambient_temp") or ""),
        "fan_speed": str(meta.get("fan_speed") or ""),
        "chassis_cover": str(meta.get("chassis_cover") or ""),
        "hw_changes": str(meta.get("hw_changes") or ""),
        "verdict_status": str(verdict.get("status") or ("NON_EVALUE" if results else "INFO_SEULE")),
        "verdict_label": str(verdict.get("label") or ("Non évalué" if results else "Infos système")),
        "critical_faults_count": crit_faults,
        "warn_faults_count": warn_faults,
        "bench_count": int(summary.get("bench_count") if summary.get("bench_count") is not None else len(results)),
        "ok_count": int(summary.get("ok") or sum(1 for r in results if r.get("status") == "ok")),
        "failed_count": int(summary.get("failed") or sum(1 for r in results if r.get("status") in ("error", "failed"))),
        "stopped_count": int(summary.get("stopped") or sum(1 for r in results if r.get("status") == "stopped")),
        "skipped_count": int(summary.get("skipped") or sum(1 for r in results if r.get("status") == "skipped")),
        "cpu_model": str(cpu_blk.get("modele") or cpu_blk.get("model") or ""),
        "ram_total_gb": ram_gb,
        "os_info": str(os_blk.get("distro") or os_blk.get("os") or os_blk.get("nom") or ""),
        "gpu_count": gpu_info["gpu_count"],
        "gpu_temp_max_c": gpu_info["gpu_temp_max_c"],
        "gpu_hotspot_max_c": gpu_info["gpu_hotspot_max_c"],
        "throttle_detected": gpu_info["throttle_detected"],
        "pcie_anomalies_count": pcie_anomalies,
        "inventory_diffs_count": inv_diffs,
        "incomplete_sections_count": len(incomplete_list) if isinstance(incomplete_list, list) else 0,
        "alerts_summary": json.dumps(alerts[:30], ensure_ascii=False),
        "alerts_text": alerts_text,
        "benchmarks": benches,
        "gpu_telemetry": gpu_rows,
        "sensors_summary": sensor_rows,
        "alerts_rows": alerts_rows,
    }


def _dmesg_error_count(path: Path) -> int:
    """Compte rapidement les erreurs dans un fichier dmesg_*.txt."""
    try:
        text, _ = _read_text_auto(path, max_bytes=1_000_000)
    except Exception:
        return 0
    m = re.search(r"Erreurs dmesg detectees:\s*(\d+)", text)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return sum(1 for ln in text.splitlines() if DMESG_ERR_RE.search(ln))


class BenchSuiteDB:
    """Gestion de la base SQLite relationnelle locale `benchsuite.db` (schéma v2, vues SQL, FTS5, indexation incrémentale)."""

    def __init__(self, root_dir: Path, db_path: Optional[Path] = None):
        self.root_dir = root_dir.resolve()
        self.db_path = (db_path or (self.root_dir / "benchsuite.db")).resolve()
        self._lock = threading.Lock()
        self._has_fts5 = False
        self._needs_v2_backfill = False
        self._journal_mode = "delete"
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._connect() as conn:
            try:
                mode_row = conn.execute("PRAGMA journal_mode = WAL;").fetchone()
                self._journal_mode = str(mode_row[0]).lower() if mode_row else "delete"
                conn.execute("PRAGMA synchronous = NORMAL;")
            except sqlite3.Error:
                self._journal_mode = "delete"

            conn.execute("CREATE TABLE IF NOT EXISTS meta_db (key TEXT PRIMARY KEY, value TEXT)")
            prev_row = conn.execute("SELECT value FROM meta_db WHERE key = 'schema_version'").fetchone()
            try:
                prev_ver = int(prev_row["value"]) if prev_row and prev_row["value"] is not None else 0
            except (TypeError, ValueError):
                prev_ver = 0
            self._needs_v2_backfill = (prev_ver < DB_SCHEMA_VERSION)

            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rel_path TEXT UNIQUE NOT NULL,
                    dir_rel_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    sha1 TEXT NOT NULL,
                    exported_at TEXT,
                    benchsuite_version TEXT,
                    system_name TEXT,
                    model TEXT,
                    board_product TEXT,
                    serial TEXT,
                    chassis_serial TEXT,
                    board_serial TEXT,
                    order_no TEXT,
                    operator TEXT,
                    client TEXT,
                    ambient_temp TEXT,
                    fan_speed TEXT,
                    chassis_cover TEXT,
                    hw_changes TEXT,
                    verdict_status TEXT,
                    verdict_label TEXT,
                    critical_faults_count INTEGER DEFAULT 0,
                    warn_faults_count INTEGER DEFAULT 0,
                    bench_count INTEGER DEFAULT 0,
                    ok_count INTEGER DEFAULT 0,
                    failed_count INTEGER DEFAULT 0,
                    stopped_count INTEGER DEFAULT 0,
                    skipped_count INTEGER DEFAULT 0,
                    cpu_model TEXT,
                    ram_total_gb REAL,
                    os_info TEXT,
                    gpu_count INTEGER DEFAULT 0,
                    gpu_temp_max_c REAL,
                    gpu_hotspot_max_c REAL,
                    throttle_detected INTEGER DEFAULT 0,
                    pcie_anomalies_count INTEGER DEFAULT 0,
                    inventory_diffs_count INTEGER DEFAULT 0,
                    incomplete_sections_count INTEGER DEFAULT 0,
                    dmesg_rel_path TEXT,
                    html_rel_path TEXT,
                    pdf_rel_path TEXT,
                    csv_rel_path TEXT,
                    alerts_summary TEXT
                );
                CREATE TABLE IF NOT EXISTS benchmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                    bench_name TEXT,
                    category TEXT,
                    status TEXT,
                    score REAL,
                    unit TEXT,
                    duration_s REAL,
                    timestamp TEXT,
                    notes TEXT,
                    command TEXT,
                    fault_count INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS gpu_telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                    gpu_index INTEGER NOT NULL,
                    label TEXT,
                    temp_core_max_c REAL,
                    temp_core_moy_c REAL,
                    temp_hotspot_max_c REAL,
                    temp_hotspot_moy_c REAL,
                    temp_vram_max_c REAL,
                    delta_hotspot_moy_c REAL,
                    delta_hotspot_p95_c REAL,
                    delta_status TEXT,
                    power_moy_w REAL,
                    power_max_w REAL,
                    freq_min_mhz REAL,
                    freq_max_mhz REAL,
                    throttle_detected INTEGER DEFAULT 0,
                    throttle_samples INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sensors_summary (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                    sensor_key TEXT NOT NULL,
                    sensor_label TEXT,
                    category TEXT,
                    value_max REAL,
                    value_avg REAL,
                    unit TEXT
                );
                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                    bench_name TEXT,
                    severity TEXT NOT NULL,
                    category TEXT,
                    title TEXT,
                    description TEXT,
                    device TEXT
                );
                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rel_path TEXT UNIQUE NOT NULL,
                    dir_rel_path TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    ext TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    report_id INTEGER REFERENCES reports(id) ON DELETE SET NULL,
                    dmesg_error_count INTEGER DEFAULT 0
                );
                """
            )
            existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(reports)")}
            for col in ("board_product", "chassis_serial", "board_serial", "chassis_cover", "hw_changes"):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE reports ADD COLUMN {col} TEXT")

            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_reports_verdict ON reports(verdict_status);
                CREATE INDEX IF NOT EXISTS idx_reports_serial ON reports(serial);
                CREATE INDEX IF NOT EXISTS idx_reports_chassis_serial ON reports(chassis_serial);
                CREATE INDEX IF NOT EXISTS idx_reports_board_serial ON reports(board_serial);
                CREATE INDEX IF NOT EXISTS idx_reports_board_product ON reports(board_product);
                CREATE INDEX IF NOT EXISTS idx_reports_client ON reports(client);
                CREATE INDEX IF NOT EXISTS idx_reports_dir ON reports(dir_rel_path);
                CREATE INDEX IF NOT EXISTS idx_reports_exported ON reports(exported_at);
                CREATE INDEX IF NOT EXISTS idx_benchmarks_report ON benchmarks(report_id);
                CREATE INDEX IF NOT EXISTS idx_gpu_report ON gpu_telemetry(report_id);
                CREATE INDEX IF NOT EXISTS idx_gpu_hotspot ON gpu_telemetry(temp_hotspot_max_c);
                CREATE INDEX IF NOT EXISTS idx_gpu_throttle ON gpu_telemetry(throttle_detected);
                CREATE INDEX IF NOT EXISTS idx_sensors_report ON sensors_summary(report_id);
                CREATE INDEX IF NOT EXISTS idx_sensors_key ON sensors_summary(sensor_key);
                CREATE INDEX IF NOT EXISTS idx_alerts_report ON alerts(report_id);
                CREATE INDEX IF NOT EXISTS idx_alerts_severity ON alerts(severity);
                CREATE INDEX IF NOT EXISTS idx_alerts_category ON alerts(category);
                CREATE INDEX IF NOT EXISTS idx_files_kind ON files(kind);
                CREATE INDEX IF NOT EXISTS idx_files_dir ON files(dir_rel_path);

                DROP VIEW IF EXISTS v_reports_health;
                CREATE VIEW v_reports_health AS
                SELECT
                    r.id,
                    r.exported_at,
                    r.dir_rel_path,
                    r.system_name,
                    r.model,
                    r.board_product,
                    r.serial,
                    r.chassis_serial,
                    r.board_serial,
                    r.client,
                    r.operator,
                    r.ambient_temp,
                    r.fan_speed,
                    r.chassis_cover,
                    r.hw_changes,
                    r.verdict_status,
                    r.verdict_label,
                    r.bench_count,
                    r.ok_count,
                    r.failed_count,
                    r.critical_faults_count,
                    r.warn_faults_count,
                    r.gpu_count,
                    r.gpu_temp_max_c,
                    r.gpu_hotspot_max_c,
                    r.throttle_detected,
                    r.pcie_anomalies_count,
                    r.inventory_diffs_count,
                    (SELECT COUNT(*) FROM alerts a WHERE a.report_id = r.id) AS alerts_count,
                    r.rel_path
                FROM reports r;

                DROP VIEW IF EXISTS v_gpu_thermal;
                CREATE VIEW v_gpu_thermal AS
                SELECT
                    r.exported_at,
                    r.system_name,
                    r.model,
                    r.client,
                    r.ambient_temp,
                    r.fan_speed,
                    r.chassis_cover,
                    r.hw_changes,
                    g.gpu_index,
                    g.label AS gpu_label,
                    g.temp_core_max_c,
                    g.temp_core_moy_c,
                    g.temp_hotspot_max_c,
                    g.temp_hotspot_moy_c,
                    g.temp_vram_max_c,
                    g.delta_hotspot_moy_c,
                    g.delta_hotspot_p95_c,
                    g.delta_status,
                    g.power_moy_w,
                    g.power_max_w,
                    g.freq_min_mhz,
                    g.freq_max_mhz,
                    g.throttle_detected,
                    g.throttle_samples,
                    r.id AS report_id,
                    r.dir_rel_path
                FROM gpu_telemetry g
                JOIN reports r ON r.id = g.report_id;

                DROP VIEW IF EXISTS v_top_alerts;
                CREATE VIEW v_top_alerts AS
                SELECT
                    r.exported_at,
                    r.system_name,
                    r.model,
                    r.serial,
                    r.verdict_status,
                    a.bench_name,
                    a.severity,
                    a.category,
                    a.title,
                    a.description,
                    a.device,
                    r.id AS report_id,
                    r.dir_rel_path
                FROM alerts a
                JOIN reports r ON r.id = a.report_id;

                DROP VIEW IF EXISTS v_sensors_overview;
                CREATE VIEW v_sensors_overview AS
                SELECT
                    r.exported_at,
                    r.system_name,
                    r.model,
                    r.ambient_temp,
                    r.fan_speed,
                    r.chassis_cover,
                    r.hw_changes,
                    s.sensor_key,
                    s.sensor_label,
                    s.category,
                    s.value_max,
                    s.value_avg,
                    s.unit,
                    r.id AS report_id,
                    r.dir_rel_path
                FROM sensors_summary s
                JOIN reports r ON r.id = s.report_id;
                """
            )

            # Recherche plein texte FTS5 (repli automatique si la compilation SQLite locale n'a pas FTS5)
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS reports_fts USING fts5(
                        report_id UNINDEXED,
                        system_name, model, board_product, serial, chassis_serial, board_serial,
                        client, order_no, operator, chassis_cover, hw_changes,
                        cpu_model, verdict_label, alerts_text, dir_rel_path, rel_path,
                        tokenize='unicode61 remove_diacritics 2'
                    )
                    """
                )
                self._has_fts5 = True
            except sqlite3.OperationalError:
                self._has_fts5 = False

            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('schema_version', ?)", (str(DB_SCHEMA_VERSION),))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('viewer_version', ?)", (VIEWER_VERSION,))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('root_dir', ?)", (str(self.root_dir),))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('fts5_enabled', ?)", ("1" if self._has_fts5 else "0",))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('journal_mode', ?)", (self._journal_mode,))

    def scan(self) -> Dict[str, Any]:
        """Scanne récursivement `root_dir` et met à jour la BDD SQLite de façon incrémentale."""
        t0 = time.monotonic()
        discovered_files: List[Path] = []
        for dirpath, dirnames, filenames in os.walk(self.root_dir):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
            for fname in filenames:
                if fname in IGNORED_FILES or fname.startswith("."):
                    continue
                p = Path(dirpath) / fname
                if p.resolve() == self.db_path:
                    continue
                discovered_files.append(p)

        seen_rels = set()
        updated_reports = 0
        updated_files = 0
        skipped_corrupt = []

        # Traiter les .json avant les .html afin de donner toujours priorité au .json s'il existe
        discovered_files.sort(key=lambda p: (0 if p.suffix.lower() == ".json" else 1, str(p)))
        json_report_stems = set()

        with self._lock, self._connect() as conn:
            existing_reports = {
                row["rel_path"]: (row["id"], row["file_size"], row["mtime"])
                for row in conn.execute("SELECT id, rel_path, file_size, mtime FROM reports")
            }
            existing_files = {
                row["rel_path"]: (row["id"], row["size"], row["mtime"], row["kind"])
                for row in conn.execute("SELECT id, rel_path, size, mtime, kind FROM files")
            }

            def _upsert_report(rel_p: str, rec: Dict[str, Any]) -> None:
                conn.execute(
                    """
                    INSERT INTO reports (
                        rel_path, dir_rel_path, file_name, file_size, mtime, sha1,
                        exported_at, benchsuite_version, system_name, model, board_product, serial,
                        chassis_serial, board_serial, order_no,
                        operator, client, ambient_temp, fan_speed, chassis_cover, hw_changes,
                        verdict_status, verdict_label,
                        critical_faults_count, warn_faults_count, bench_count, ok_count,
                        failed_count, stopped_count, skipped_count, cpu_model, ram_total_gb,
                        os_info, gpu_count, gpu_temp_max_c, gpu_hotspot_max_c, throttle_detected,
                        pcie_anomalies_count, inventory_diffs_count, incomplete_sections_count,
                        alerts_summary
                    ) VALUES (
                        :rel_path, :dir_rel_path, :file_name, :file_size, :mtime, :sha1,
                        :exported_at, :benchsuite_version, :system_name, :model, :board_product, :serial,
                        :chassis_serial, :board_serial, :order_no,
                        :operator, :client, :ambient_temp, :fan_speed, :chassis_cover, :hw_changes,
                        :verdict_status, :verdict_label,
                        :critical_faults_count, :warn_faults_count, :bench_count, :ok_count,
                        :failed_count, :stopped_count, :skipped_count, :cpu_model, :ram_total_gb,
                        :os_info, :gpu_count, :gpu_temp_max_c, :gpu_hotspot_max_c, :throttle_detected,
                        :pcie_anomalies_count, :inventory_diffs_count, :incomplete_sections_count,
                        :alerts_summary
                    )
                    ON CONFLICT(rel_path) DO UPDATE SET
                        dir_rel_path=excluded.dir_rel_path, file_name=excluded.file_name,
                        file_size=excluded.file_size, mtime=excluded.mtime, sha1=excluded.sha1,
                        exported_at=excluded.exported_at, benchsuite_version=excluded.benchsuite_version,
                        system_name=excluded.system_name, model=excluded.model,
                        board_product=excluded.board_product, serial=excluded.serial,
                        chassis_serial=excluded.chassis_serial, board_serial=excluded.board_serial,
                        order_no=excluded.order_no, operator=excluded.operator, client=excluded.client,
                        ambient_temp=excluded.ambient_temp, fan_speed=excluded.fan_speed,
                        chassis_cover=excluded.chassis_cover, hw_changes=excluded.hw_changes,
                        verdict_status=excluded.verdict_status, verdict_label=excluded.verdict_label,
                        critical_faults_count=excluded.critical_faults_count,
                        warn_faults_count=excluded.warn_faults_count, bench_count=excluded.bench_count,
                        ok_count=excluded.ok_count, failed_count=excluded.failed_count,
                        stopped_count=excluded.stopped_count, skipped_count=excluded.skipped_count,
                        cpu_model=excluded.cpu_model, ram_total_gb=excluded.ram_total_gb,
                        os_info=excluded.os_info, gpu_count=excluded.gpu_count,
                        gpu_temp_max_c=excluded.gpu_temp_max_c,
                        gpu_hotspot_max_c=excluded.gpu_hotspot_max_c,
                        throttle_detected=excluded.throttle_detected,
                        pcie_anomalies_count=excluded.pcie_anomalies_count,
                        inventory_diffs_count=excluded.inventory_diffs_count,
                        incomplete_sections_count=excluded.incomplete_sections_count,
                        alerts_summary=excluded.alerts_summary
                    """,
                    rec,
                )
                rid = conn.execute("SELECT id FROM reports WHERE rel_path = ?", (rel_p,)).fetchone()["id"]
                conn.execute("DELETE FROM benchmarks WHERE report_id = ?", (rid,))
                for b in rec["benchmarks"]:
                    conn.execute(
                        """
                        INSERT INTO benchmarks (
                            report_id, bench_name, category, status, score, unit,
                            duration_s, timestamp, notes, command, fault_count
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rid, b["bench_name"], b["category"], b["status"], b["score"],
                            b["unit"], b["duration_s"], b["timestamp"], b["notes"],
                            b["command"], b["fault_count"],
                        ),
                    )
                conn.execute("DELETE FROM gpu_telemetry WHERE report_id = ?", (rid,))
                for g in rec.get("gpu_telemetry") or []:
                    conn.execute(
                        """
                        INSERT INTO gpu_telemetry (
                            report_id, gpu_index, label, temp_core_max_c, temp_core_moy_c,
                            temp_hotspot_max_c, temp_hotspot_moy_c, temp_vram_max_c,
                            delta_hotspot_moy_c, delta_hotspot_p95_c, delta_status,
                            power_moy_w, power_max_w, freq_min_mhz, freq_max_mhz,
                            throttle_detected, throttle_samples
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rid, g["gpu_index"], g["label"], g["temp_core_max_c"], g["temp_core_moy_c"],
                            g["temp_hotspot_max_c"], g["temp_hotspot_moy_c"], g["temp_vram_max_c"],
                            g["delta_hotspot_moy_c"], g["delta_hotspot_p95_c"], g["delta_status"],
                            g["power_moy_w"], g["power_max_w"], g["freq_min_mhz"], g["freq_max_mhz"],
                            g["throttle_detected"], g["throttle_samples"],
                        ),
                    )
                conn.execute("DELETE FROM sensors_summary WHERE report_id = ?", (rid,))
                for sn in rec.get("sensors_summary") or []:
                    conn.execute(
                        """
                        INSERT INTO sensors_summary (
                            report_id, sensor_key, sensor_label, category, value_max, value_avg, unit
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rid, sn["sensor_key"], sn["sensor_label"], sn["category"],
                            sn["value_max"], sn["value_avg"], sn["unit"],
                        ),
                    )
                conn.execute("DELETE FROM alerts WHERE report_id = ?", (rid,))
                for al in rec.get("alerts_rows") or []:
                    conn.execute(
                        """
                        INSERT INTO alerts (
                            report_id, bench_name, severity, category, title, description, device
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rid, al["bench_name"], al["severity"], al["category"],
                            al["title"], al["description"], al["device"],
                        ),
                    )
                if self._has_fts5:
                    conn.execute("DELETE FROM reports_fts WHERE report_id = ?", (rid,))
                    conn.execute(
                        """
                        INSERT INTO reports_fts (
                            report_id, system_name, model, board_product, serial, chassis_serial, board_serial,
                            client, order_no, operator, chassis_cover, hw_changes,
                            cpu_model, verdict_label, alerts_text, dir_rel_path, rel_path
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rid, rec.get("system_name", ""), rec.get("model", ""), rec.get("board_product", ""),
                            rec.get("serial", ""), rec.get("chassis_serial", ""), rec.get("board_serial", ""),
                            rec.get("client", ""), rec.get("order_no", ""), rec.get("operator", ""),
                            rec.get("chassis_cover", ""), rec.get("hw_changes", ""),
                            rec.get("cpu_model", ""), rec.get("verdict_label", ""), rec.get("alerts_text", ""),
                            rec.get("dir_rel_path", ""), rec.get("rel_path", ""),
                        ),
                    )

            force_backfill = self._needs_v2_backfill
            for p in discovered_files:
                try:
                    st = p.stat()
                    rel = _norm_rel(p, self.root_dir)
                except OSError:
                    continue
                seen_rels.add(rel)
                dir_rel = _norm_rel(p.parent, self.root_dir) if p.parent.resolve() != self.root_dir else "."
                ext = p.suffix.lower()

                rep_cached = existing_reports.get(rel)
                file_cached = existing_files.get(rel)
                same_file = bool(file_cached and file_cached[1] == st.st_size and abs(file_cached[2] - st.st_mtime) < 1e-6)
                same_rep = bool(rep_cached and rep_cached[1] == st.st_size and abs(rep_cached[2] - st.st_mtime) < 1e-6)

                if ext == ".json":
                    if (not force_backfill) and same_file and (same_rep or file_cached[3] != "report_json"):
                        if file_cached and file_cached[3] == "report_json":
                            json_report_stems.add((dir_rel, p.stem))
                        continue
                elif ext in (".html", ".htm"):
                    has_json_sib = (dir_rel, p.stem) in json_report_stems
                    if has_json_sib and rep_cached:
                        if self._has_fts5:
                            conn.execute("DELETE FROM reports_fts WHERE report_id = ?", (rep_cached[0],))
                        conn.execute("DELETE FROM reports WHERE rel_path = ?", (rel,))
                        existing_reports.pop(rel, None)
                    sib_json_rel = f"{p.stem}.json" if dir_rel == "." else f"{dir_rel}/{p.stem}.json"
                    sib_was_rep_and_removed = (not has_json_sib) and (sib_json_rel in existing_reports)
                    if (not force_backfill) and same_file and not sib_was_rep_and_removed and (has_json_sib or same_rep or not rep_cached):
                        continue
                elif same_file:
                    continue

                is_rep = None
                dmesg_errs = 0
                if ext == ".json" and st.st_size <= 150_000_000:
                    try:
                        raw = p.read_bytes()
                    except OSError:
                        raw = b""
                    rec = _extract_report_summary(p, self.root_dir, raw) if raw else None
                    if rec is not None:
                        is_rep = True
                        json_report_stems.add((dir_rel, p.stem))
                        updated_reports += 1
                        _upsert_report(rel, rec)
                    else:
                        is_rep = False
                        if p.name.lower().startswith("benchsuite_report"):
                            skipped_corrupt.append(rel)
                elif ext in (".html", ".htm") and (dir_rel, p.stem) not in json_report_stems and st.st_size <= 150_000_000:
                    try:
                        raw = p.read_bytes()
                    except OSError:
                        raw = b""
                    payload_bytes = _extract_payload_from_html(raw) if raw else None
                    rec = _extract_report_summary(p, self.root_dir, raw, payload_bytes=payload_bytes) if payload_bytes else None
                    if rec is not None:
                        updated_reports += 1
                        _upsert_report(rel, rec)

                kind = _classify_file(p, is_report_json=is_rep)
                if kind == "dmesg":
                    dmesg_errs = _dmesg_error_count(p)

                conn.execute(
                    """
                    INSERT INTO files (rel_path, dir_rel_path, file_name, ext, kind, size, mtime, dmesg_error_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rel_path) DO UPDATE SET
                        dir_rel_path=excluded.dir_rel_path, file_name=excluded.file_name,
                        ext=excluded.ext, kind=excluded.kind, size=excluded.size,
                        mtime=excluded.mtime, dmesg_error_count=excluded.dmesg_error_count
                    """,
                    (rel, dir_rel, p.name, ext, kind, st.st_size, st.st_mtime, dmesg_errs),
                )
                updated_files += 1

            # Supprimer les entrées disparues du disque
            removed_reports = 0
            for rel in list(existing_reports):
                if rel not in seen_rels:
                    if self._has_fts5:
                        conn.execute("DELETE FROM reports_fts WHERE report_id = ?", (existing_reports[rel][0],))
                    conn.execute("DELETE FROM reports WHERE rel_path = ?", (rel,))
                    removed_reports += 1
            for rel in list(existing_files):
                if rel not in seen_rels:
                    conn.execute("DELETE FROM files WHERE rel_path = ?", (rel,))

            # Associer à chaque rapport ses fichiers compagnons (.html, .pdf, .csv, dmesg) du même dossier
            conn.execute("UPDATE files SET report_id = NULL")
            reports_rows = conn.execute(
                "SELECT id, rel_path, dir_rel_path, file_name, system_name, serial FROM reports ORDER BY exported_at DESC, mtime DESC"
            ).fetchall()
            files_by_dir: Dict[str, List[sqlite3.Row]] = {}
            for frow in conn.execute("SELECT id, rel_path, dir_rel_path, file_name, kind FROM files ORDER BY mtime DESC"):
                files_by_dir.setdefault(frow["dir_rel_path"], []).append(frow)

            # Compter le nombre de RAPPORTS distincts par dossier (et non de n° de série,
            # car un même châssis SN-CHASSIS-01 peut avoir plusieurs rapports différents dans le dossier)
            dir_reports_count: Dict[str, int] = {}
            dir_single_rid: Dict[str, int] = {}
            for rrow in reports_rows:
                drel = rrow["dir_rel_path"]
                dir_reports_count[drel] = dir_reports_count.get(drel, 0) + 1
                dir_single_rid[drel] = rrow["id"]

            for rrow in reports_rows:
                rid = rrow["id"]
                drel = rrow["dir_rel_path"]
                dfiles = files_by_dir.get(drel, [])
                stem = Path(rrow["file_name"]).stem  # ex: Proto_Pad_3mm_20261224_120000 ou benchsuite_report_20261116_120000
                _m_ts = re.search(r"(\d{8}_\d{6})", stem)
                ts_suffix = f"_{_m_ts.group(1)}" if _m_ts else stem.replace("benchsuite_report", "", 1)
                is_single_report_dir = (dir_reports_count.get(drel, 0) == 1)

                def _pick(target_kind: str) -> Optional[str]:
                    cands = [f["rel_path"] for f in dfiles if f["kind"] == target_kind]
                    if not cands:
                        return None
                    # 1. Même préfixe exact (ex. benchsuite_report.json <-> benchsuite_report.html)
                    for c in cands:
                        if Path(c).stem == stem:
                            return c
                    # 2. Même suffixe horaire (ex. _20261116_120000)
                    if ts_suffix:
                        for c in cands:
                            if ts_suffix in Path(c).name:
                                return c
                    # 3. Repli uniquement si le dossier ne contient qu'un seul rapport
                    if is_single_report_dir:
                        return cands[0]
                    return None

                html_rel = _pick("report_html")
                pdf_rel = _pick("report_pdf")
                csv_rel = _pick("report_csv")
                dmesg_rel = _pick("dmesg")
                conn.execute(
                    """
                    UPDATE reports SET html_rel_path=?, pdf_rel_path=?, csv_rel_path=?, dmesg_rel_path=?
                    WHERE id=?
                    """,
                    (html_rel, pdf_rel, csv_rel, dmesg_rel, rid),
                )
                exact_rels = {rrow["rel_path"]}
                for rel_comp in (html_rel, pdf_rel, csv_rel, dmesg_rel):
                    if rel_comp:
                        exact_rels.add(rel_comp)
                for f in dfiles:
                    fname = f["file_name"]
                    match_ts = bool(ts_suffix and len(ts_suffix) >= 4 and ts_suffix in fname)
                    if f["rel_path"] in exact_rels or match_ts:
                        conn.execute("UPDATE files SET report_id=? WHERE id=? AND report_id IS NULL", (rid, f["id"]))

            # Les fichiers annexes (state.json, logs...) d'un dossier ne contenant qu'un seul rapport lui sont rattachés
            for drel, cnt in dir_reports_count.items():
                if cnt == 1 and drel in dir_single_rid:
                    conn.execute(
                        "UPDATE files SET report_id=? WHERE dir_rel_path=? AND report_id IS NULL",
                        (dir_single_rid[drel], drel),
                    )

            now_iso = _dt.datetime.now().isoformat(timespec="seconds")
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('last_scan', ?)", (now_iso,))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('viewer_version', ?)", (VIEWER_VERSION,))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('schema_version', ?)", (str(DB_SCHEMA_VERSION),))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('fts5_enabled', ?)", ("1" if self._has_fts5 else "0",))
            conn.execute("INSERT OR REPLACE INTO meta_db(key, value) VALUES('journal_mode', ?)", (self._journal_mode,))

        self._needs_v2_backfill = False
        return {
            "last_scan": now_iso,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "updated_reports": updated_reports,
            "updated_files": updated_files,
            "removed_reports": removed_reports,
            "skipped_corrupt": skipped_corrupt,
            "schema_version": DB_SCHEMA_VERSION,
            "fts5_enabled": self._has_fts5,
            "journal_mode": self._journal_mode,
        }

    @staticmethod
    def _machine_key(r: Dict[str, Any]) -> str:
        """Identifiant d'une machine (n° de série si connu, sinon nom système, sinon dossier)."""
        return (
            str(r.get("serial") or "").strip()
            or str(r.get("system_name") or "").strip()
            or str(r.get("dir_rel_path") or "").strip()
            or str(r.get("rel_path") or "")
        )

    def _machine_files_map(self, reports: List[Dict[str, Any]], files: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
        """Associe chaque fichier à sa machine sans jamais mélanger deux machines distinctes."""
        rid_to_mkey = {r["id"]: self._machine_key(r) for r in reports}
        dir_to_mkeys: Dict[str, set] = {}
        for r in reports:
            dir_to_mkeys.setdefault(r["dir_rel_path"], set()).add(self._machine_key(r))

        out: Dict[str, List[Dict[str, Any]]] = {}
        for f in files:
            mkey = rid_to_mkey.get(f.get("report_id"))
            if not mkey:
                d_keys = dir_to_mkeys.get(f.get("dir_rel_path"), set())
                if len(d_keys) == 1:
                    mkey = next(iter(d_keys))
            f["machine_key"] = mkey or ""
            if mkey:
                out.setdefault(mkey, []).append(f)
        return out

    def _build_folders_summary(
        self,
        reports: List[Dict[str, Any]],
        files: List[Dict[str, Any]],
        include_subfolders: bool = True,
    ) -> List[Dict[str, Any]]:
        """Construit la liste hiérarchique des dossiers présents et leurs indicateurs matériels."""
        all_dirs = set()
        direct_reports: Dict[str, int] = {}
        direct_files: Dict[str, int] = {}

        def _add_ancestors(d: str) -> None:
            nd = _norm_dir(d)
            all_dirs.add(nd)
            if nd == ".":
                return
            parts = nd.split("/")
            for i in range(1, len(parts)):
                all_dirs.add("/".join(parts[:i]))

        for r in reports:
            d = _norm_dir(r.get("dir_rel_path"))
            direct_reports[d] = direct_reports.get(d, 0) + 1
            _add_ancestors(d)
        for f in files:
            d = _norm_dir(f.get("dir_rel_path"))
            direct_files[d] = direct_files.get(d, 0) + 1
            _add_ancestors(d)

        # Masquer "." s'il ne contient aucun élément direct et qu'il existe des sous-dossiers
        if "." in all_dirs and direct_reports.get(".", 0) == 0 and direct_files.get(".", 0) == 0 and len(all_dirs) > 1:
            all_dirs.discard(".")

        folders: List[Dict[str, Any]] = []
        for d in sorted(all_dirs, key=_folder_sort_key):
            sub_rep = [r for r in reports if _match_folder(r.get("dir_rel_path"), d, include_subfolders)]
            sub_files = [f for f in files if _match_folder(f.get("dir_rel_path"), d, include_subfolders)]
            non_conf = sum(
                1 for r in sub_rep
                if r.get("verdict_status") == "NON_CONFORME" or int(r.get("critical_faults_count") or 0) > 0
            )
            a_verif = sum(
                1 for r in sub_rep
                if r.get("verdict_status") == "A_VERIFIER" or r.get("throttle_detected") or int(r.get("pcie_anomalies_count") or 0) > 0
            )
            conforme = sum(1 for r in sub_rep if r.get("verdict_status") == "CONFORME")
            crit_faults = sum(int(r.get("critical_faults_count") or 0) for r in sub_rep)
            throttled = sum(1 for r in sub_rep if r.get("throttle_detected"))
            temps = [
                float(r.get("gpu_hotspot_max_c") if r.get("gpu_hotspot_max_c") is not None else r.get("gpu_temp_max_c"))
                for r in sub_rep
                if r.get("gpu_hotspot_max_c") is not None or r.get("gpu_temp_max_c") is not None
            ]
            depth = 0 if (d == "." or "/" not in d) else d.count("/")
            parent = "" if (d == "." or "/" not in d) else d.rsplit("/", 1)[0]
            name = "Racine (.)" if d == "." else d.rsplit("/", 1)[-1]
            folders.append({
                "path": d,
                "name": name,
                "parent": parent,
                "depth": depth,
                "direct_report_count": direct_reports.get(d, 0),
                "direct_file_count": direct_files.get(d, 0),
                "report_count": len(sub_rep),
                "file_count": len(sub_files),
                "non_conforme": non_conf,
                "a_verifier": a_verif,
                "conforme": conforme,
                "critical_faults_count": crit_faults,
                "throttle_count": throttled,
                "gpu_temp_max_c": round(max(temps), 1) if temps else None,
            })
        return folders

    def get_overview(
        self,
        q: str = "",
        verdict: str = "",
        anomaly: str = "",
        folder: str = "",
        include_subfolders: bool = True,
    ) -> Dict[str, Any]:
        """Retourne les KPI, l'arborescence des dossiers, chaque rapport et tous les fichiers filtrés."""
        with self._lock, self._connect() as conn:
            reports = [dict(r) for r in conn.execute("SELECT * FROM reports ORDER BY exported_at DESC, mtime DESC")]
            files = [dict(f) for f in conn.execute("SELECT * FROM files ORDER BY mtime DESC, file_name ASC")]
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta_db")}

        mfiles_map = self._machine_files_map(reports, files)
        reports_by_id: Dict[int, Dict[str, Any]] = {}
        files_by_rid: Dict[int, List[Dict[str, Any]]] = {}
        mkey_to_name: Dict[str, str] = {}
        for r in reports:
            rid = int(r["id"])
            r["dir_rel_path"] = _norm_dir(r.get("dir_rel_path"))
            reports_by_id[rid] = r
            mk = self._machine_key(r)
            r["machine_key"] = mk
            mkey_to_name.setdefault(mk, r.get("system_name") or mk)

        for f in files:
            f["dir_rel_path"] = _norm_dir(f.get("dir_rel_path"))
            rid = f.get("report_id")
            if rid is not None:
                files_by_rid.setdefault(int(rid), []).append(f)
                rep = reports_by_id.get(int(rid))
                f["report_name"] = (rep.get("system_name") or rep.get("file_name") or "") if rep else ""
                f["report_exported_at"] = (rep.get("exported_at") or "") if rep else ""
            else:
                f["report_name"] = ""
                f["report_exported_at"] = ""
            f["machine_name"] = mkey_to_name.get(f.get("machine_key") or "", "")

        for r in reports:
            r["file_count"] = len(files_by_rid.get(int(r["id"]), []))

        folders = self._build_folders_summary(reports, files, include_subfolders=include_subfolders)

        folder_norm = str(folder or "").replace("\\", "/").strip("/")
        scoped_reports = [r for r in reports if _match_folder(r.get("dir_rel_path"), folder_norm, include_subfolders)] if folder_norm else reports
        scoped_files = [f for f in files if _match_folder(f.get("dir_rel_path"), folder_norm, include_subfolders)] if folder_norm else files

        total_reports = len(scoped_reports)
        non_conf = sum(1 for r in scoped_reports if r["verdict_status"] == "NON_CONFORME" or r["critical_faults_count"] > 0)
        to_check = sum(1 for r in scoped_reports if r["verdict_status"] == "A_VERIFIER" or r["throttle_detected"] or r["pcie_anomalies_count"] > 0)
        distinct_machines = len({r["machine_key"] for r in scoped_reports})

        ql = q.strip().lower()
        fts_ids = None
        if ql and self._has_fts5:
            tokens = [t for t in re.findall(r"[\w-]+", ql) if t]
            if tokens:
                match_expr = " AND ".join('"' + t.replace('"', '""') + '"*' for t in tokens)
                try:
                    with self._lock, self._connect() as conn:
                        fts_ids = {
                            int(row["report_id"])
                            for row in conn.execute("SELECT report_id FROM reports_fts WHERE reports_fts MATCH ?", (match_expr,))
                        }
                except sqlite3.Error:
                    fts_ids = None

        filtered = []
        for r in scoped_reports:
            if verdict and r["verdict_status"] != verdict:
                continue
            if anomaly == "throttle" and not r["throttle_detected"]:
                continue
            if anomaly == "faults" and not (r["critical_faults_count"] or r["warn_faults_count"] or r["failed_count"]):
                continue
            if anomaly == "hw" and not (r["pcie_anomalies_count"] or r["inventory_diffs_count"] or r["incomplete_sections_count"]):
                continue
            if ql:
                rid_i = int(r["id"])
                if fts_ids is not None and rid_i in fts_ids:
                    pass
                else:
                    hay = " ".join([
                        str(r.get("system_name") or ""),
                        str(r.get("serial") or ""),
                        str(r.get("chassis_serial") or ""),
                        str(r.get("board_serial") or ""),
                        str(r.get("model") or ""),
                        str(r.get("board_product") or ""),
                        str(r.get("client") or ""),
                        str(r.get("order_no") or ""),
                        str(r.get("operator") or ""),
                        str(r.get("chassis_cover") or ""),
                        str(r.get("hw_changes") or ""),
                        str(r.get("cpu_model") or ""),
                        str(r.get("verdict_label") or ""),
                        str(r.get("alerts_summary") or ""),
                        str(r.get("dir_rel_path") or ""),
                        str(r.get("rel_path") or ""),
                    ]).lower()
                    if ql not in hay:
                        continue
            filtered.append(r)

        # Synthèse optionnelle par clé machine (conservée pour compatibilité /api/machine)
        verdict_rank = {"NON_CONFORME": 4, "A_VERIFIER": 3, "CONFORME": 2, "NON_EVALUE": 1, "INFO_SEULE": 0}
        machines_map: Dict[str, Dict[str, Any]] = {}
        for r in filtered:
            mk = r["machine_key"]
            m = machines_map.get(mk)
            if not m:
                m = {
                    "machine_key": mk,
                    "system_name": r.get("system_name") or mk,
                    "model": r.get("model") or "",
                    "serial": r.get("serial") or "",
                    "client": r.get("client") or "",
                    "order_no": r.get("order_no") or "",
                    "cpu_model": r.get("cpu_model") or "",
                    "ram_total_gb": r.get("ram_total_gb"),
                    "os_info": r.get("os_info") or "",
                    "latest_exported_at": r.get("exported_at") or "",
                    "latest_mtime": r.get("mtime") or 0,
                    "latest_report_id": r["id"],
                    "verdict_status": r.get("verdict_status") or "NON_EVALUE",
                    "verdict_label": r.get("verdict_label") or "Non évalué",
                    "report_count": 0,
                    "file_count": len(mfiles_map.get(mk, [])),
                    "ok_count": 0,
                    "bench_count": 0,
                    "failed_count": 0,
                    "critical_faults_count": 0,
                    "throttle_detected": 0,
                    "pcie_anomalies_count": 0,
                    "inventory_diffs_count": 0,
                    "incomplete_sections_count": 0,
                    "gpu_temp_max_c": None,
                    "gpu_hotspot_max_c": None,
                }
                machines_map[mk] = m
            m["report_count"] += 1
            m["ok_count"] += int(r.get("ok_count") or 0)
            m["bench_count"] += int(r.get("bench_count") or 0)
            m["failed_count"] += int(r.get("failed_count") or 0)
            m["critical_faults_count"] += int(r.get("critical_faults_count") or 0)
            m["throttle_detected"] = 1 if (m["throttle_detected"] or r.get("throttle_detected")) else 0
            m["pcie_anomalies_count"] += int(r.get("pcie_anomalies_count") or 0)
            m["inventory_diffs_count"] += int(r.get("inventory_diffs_count") or 0)
            m["incomplete_sections_count"] += int(r.get("incomplete_sections_count") or 0)
            for tkey in ("gpu_temp_max_c", "gpu_hotspot_max_c"):
                if r.get(tkey) is not None:
                    m[tkey] = r[tkey] if m[tkey] is None else max(float(m[tkey]), float(r[tkey]))
            if verdict_rank.get(r.get("verdict_status"), 0) > verdict_rank.get(m["verdict_status"], 0):
                m["verdict_status"] = r.get("verdict_status") or m["verdict_status"]
                m["verdict_label"] = r.get("verdict_label") or m["verdict_label"]

        filtered_files = scoped_files
        if ql:
            filtered_files = [
                f for f in scoped_files
                if ql in f["file_name"].lower() or ql in f["rel_path"].lower()
                or ql in (f.get("dir_rel_path") or "").lower()
                or ql in f["kind"].lower() or ql in (f.get("report_name") or "").lower()
                or ql in (f.get("machine_name") or "").lower()
            ]

        return {
            "meta": meta,
            "viewer_version": VIEWER_VERSION,
            "schema_version": DB_SCHEMA_VERSION,
            "db_path": str(self.db_path),
            "root_dir": str(self.root_dir),
            "active_folder": folder_norm,
            "include_subfolders": bool(include_subfolders),
            "folders": folders,
            "stats": {
                "total_reports": total_reports,
                "global_total_reports": len(reports),
                "distinct_machines": distinct_machines,
                "non_conforme": non_conf,
                "a_verifier": to_check,
                "total_files": len(scoped_files),
                "global_total_files": len(files),
                "total_folders": len(folders),
            },
            "machines": list(machines_map.values()),
            "reports": filtered,
            "files": filtered_files,
        }

    def get_machine_detail(self, machine_key: str, report_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Retourne uniquement les rapports et les fichiers appartenant à `machine_key`."""
        with self._lock, self._connect() as conn:
            reports = [dict(r) for r in conn.execute("SELECT * FROM reports ORDER BY exported_at DESC, mtime DESC")]
            files = [dict(f) for f in conn.execute("SELECT * FROM files ORDER BY dir_rel_path ASC, kind ASC, file_name ASC")]

        mfiles_map = self._machine_files_map(reports, files)
        m_reports = [r for r in reports if self._machine_key(r) == machine_key]
        if not m_reports:
            return None
        for r in m_reports:
            r["machine_key"] = machine_key
        m_files = mfiles_map.get(machine_key, [])

        chosen_id = report_id if (report_id and any(r["id"] == report_id for r in m_reports)) else m_reports[0]["id"]
        active_detail = self.get_report_detail(chosen_id)

        latest = m_reports[0]
        return {
            "machine": {
                "machine_key": machine_key,
                "system_name": latest.get("system_name") or machine_key,
                "model": latest.get("model") or "",
                "serial": latest.get("serial") or "",
                "client": latest.get("client") or "",
                "order_no": latest.get("order_no") or "",
                "cpu_model": latest.get("cpu_model") or "",
                "ram_total_gb": latest.get("ram_total_gb"),
                "os_info": latest.get("os_info") or "",
                "report_count": len(m_reports),
                "file_count": len(m_files),
            },
            "reports": m_reports,
            "files": m_files,
            "active_report_id": chosen_id,
            "active_detail": active_detail,
        }

    def get_report_detail(self, report_id: int) -> Optional[Dict[str, Any]]:
        """Retourne le détail complet d'un rapport, ses benchmarks, télémétrie GPU, capteurs, alertes, JSON brut et dmesg."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
            if not row:
                return None
            rep = dict(row)
            benches = [dict(b) for b in conn.execute("SELECT * FROM benchmarks WHERE report_id = ? ORDER BY id ASC", (report_id,))]
            gpu_rows = [dict(g) for g in conn.execute("SELECT * FROM gpu_telemetry WHERE report_id = ? ORDER BY gpu_index ASC", (report_id,))]
            sensor_rows = [dict(s) for s in conn.execute("SELECT * FROM sensors_summary WHERE report_id = ? ORDER BY category, sensor_key", (report_id,))]
            alert_rows = [dict(a) for a in conn.execute("SELECT * FROM alerts WHERE report_id = ? ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, id ASC", (report_id,))]
            comp_files = [
                dict(f) for f in conn.execute(
                    "SELECT * FROM files WHERE report_id = ? ORDER BY kind, file_name", (report_id,)
                )
            ]

        json_data = None
        p_json = _safe_resolve(self.root_dir, rep["rel_path"])
        if p_json:
            try:
                if p_json.suffix.lower() in (".html", ".htm"):
                    pb = _extract_payload_from_html(p_json.read_bytes())
                    if pb:
                        json_data = json.loads(pb.decode("utf-8", errors="replace"))
                else:
                    json_data = json.loads(p_json.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                json_data = None

        dmesg_lines = []
        if rep.get("dmesg_rel_path"):
            p_dm = _safe_resolve(self.root_dir, rep["dmesg_rel_path"])
            if p_dm:
                txt, _ = _read_text_auto(p_dm, max_bytes=1_000_000)
                for ln in txt.splitlines()[:1500]:
                    dmesg_lines.append({"text": ln, "is_err": bool(DMESG_ERR_RE.search(ln))})

        return {
            "report": rep,
            "benchmarks": benches,
            "gpu_telemetry": gpu_rows,
            "sensors_summary": sensor_rows,
            "alerts": alert_rows,
            "files": comp_files,
            "payload": json_data,
            "dmesg": dmesg_lines,
        }

    def get_sql_schema(self) -> Dict[str, Any]:
        """Liste les tables, vues SQL, leurs colonnes et leur nombre de lignes."""
        objects: List[Dict[str, Any]] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT name, type FROM sqlite_master "
                "WHERE type IN ('table', 'view') "
                "AND name NOT LIKE 'sqlite_%' "
                "AND name NOT LIKE 'reports_fts_%' "
                "ORDER BY CASE type WHEN 'view' THEN 0 ELSE 1 END, name ASC"
            ).fetchall()
            for r in rows:
                name = str(r["name"])
                kind = str(r["type"])
                cols = []
                try:
                    for ci in conn.execute(f'PRAGMA table_info("{name}")'):
                        cols.append({"name": ci[1], "type": ci[2] or "", "pk": bool(ci[5])})
                except sqlite3.Error:
                    cols = []
                count = None
                try:
                    count = int(conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
                except sqlite3.Error:
                    count = None
                objects.append({"name": name, "type": kind, "row_count": count, "columns": cols})
        return {
            "schema_version": DB_SCHEMA_VERSION,
            "fts5_enabled": self._has_fts5,
            "journal_mode": self._journal_mode,
            "db_path": str(self.db_path),
            "objects": objects,
        }

    @staticmethod
    def _clean_sql_for_check(sql: str) -> str:
        """Retire commentaires et chaînes SQL pour vérifier proprement qu'il n'y a qu'une seule instruction."""
        out: List[str] = []
        i, n = 0, len(sql)
        while i < n:
            ch = sql[i]
            nxt = sql[i + 1] if i + 1 < n else ""
            if ch == "-" and nxt == "-":
                end = sql.find("\n", i + 2)
                i = n if end == -1 else end + 1
                out.append(" ")
            elif ch == "/" and nxt == "*":
                end = sql.find("*/", i + 2)
                i = n if end == -1 else end + 2
                out.append(" ")
            elif ch in ("'", '"', "`"):
                quote = ch
                i += 1
                while i < n:
                    if sql[i] == quote:
                        if i + 1 < n and sql[i + 1] == quote:
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                out.append("''")
            else:
                out.append(ch)
                i += 1
        return "".join(out).strip()

    def execute_readonly_sql(self, query: str, max_rows: int = 500, timeout_s: float = 3.0) -> Dict[str, Any]:
        """Exécute une requête SQL strictement en lecture seule (SELECT / WITH / EXPLAIN)."""
        raw_q = str(query or "").strip()
        if not raw_q:
            raise ValueError("Requête SQL vide.")
        cleaned = self._clean_sql_for_check(raw_q)
        if not cleaned:
            raise ValueError("Requête SQL vide (commentaires uniquement).")
        # Autoriser un unique point-virgule final, refuser plusieurs instructions chaînées
        body = cleaned[:-1].strip() if cleaned.endswith(";") else cleaned
        if ";" in body:
            raise ValueError("Une seule instruction SQL par exécution est autorisée.")
        first_tok = body.split(None, 1)[0].upper() if body else ""
        if first_tok not in ("SELECT", "WITH", "EXPLAIN"):
            raise ValueError("Mode lecture seule : seules les requêtes SELECT, WITH et EXPLAIN sont autorisées.")

        limit = max(1, min(int(max_rows or 500), 2000))
        uri = f"{self.db_path.as_uri()}?mode=ro"
        t0 = time.monotonic()
        deadline = t0 + max(0.5, float(timeout_s or 3.0))

        allowed_actions = {
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
        }
        if hasattr(sqlite3, "SQLITE_RECURSIVE"):
            allowed_actions.add(sqlite3.SQLITE_RECURSIVE)

        def _authorizer(action, _arg1, _arg2, _dbname, _source):
            if action in allowed_actions:
                return sqlite3.SQLITE_OK
            # FTS5 interroge en interne PRAGMA data_version à la connexion de la table virtuelle
            if action == sqlite3.SQLITE_PRAGMA and str(_arg1 or "").lower() == "data_version" and _arg2 is None:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        def _progress():
            return 1 if time.monotonic() > deadline else 0

        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.execute("PRAGMA query_only = ON;")
            conn.set_authorizer(_authorizer)
            conn.set_progress_handler(_progress, 10000)
            cur = conn.execute(raw_q)
            cols = [d[0] for d in (cur.description or [])]
            fetched = cur.fetchmany(limit + 1)
            truncated = len(fetched) > limit
            rows_raw = fetched[:limit]
            rows = []
            for r in rows_raw:
                out_row = []
                for v in r:
                    if isinstance(v, bytes):
                        out_row.append(f"<BLOB {len(v)} o>")
                    else:
                        out_row.append(v)
                rows.append(out_row)
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return {
                "query": raw_q,
                "columns": cols,
                "rows": rows,
                "row_count": len(rows),
                "truncated": truncated,
                "limit": limit,
                "elapsed_ms": elapsed_ms,
            }
        except sqlite3.OperationalError as exc:
            msg = str(exc)
            if "interrupted" in msg.lower():
                raise ValueError(f"Requête interrompue (délai dépassé : {timeout_s:.1f} s).") from exc
            if "not authorized" in msg.lower():
                raise ValueError("Opération interdite : l'explorateur SQL est strictement en lecture seule.") from exc
            raise ValueError(f"Erreur SQL : {msg}") from exc
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"Erreur SQL : {exc}") from exc
        finally:
            conn.close()


def _load_chartjs_scripts_inline() -> str:
    """Charge Chart.js + zoom depuis third_party/chartjs/ si disponible (100 % hors ligne)."""
    base = Path(__file__).resolve().parent.parent / "third_party" / "chartjs"
    tags = []
    for fname in ("chart.umd.min.js", "hammer.min.js", "chartjs-plugin-zoom.min.js"):
        fpath = base / fname
        if fpath.is_file():
            try:
                js = fpath.read_text(encoding="utf-8")
                js = re.sub(r"</script", r"<\/script", js, flags=re.IGNORECASE)
                tags.append(f"<script>\n{js}\n</script>")
            except Exception:
                pass
    return "\n".join(tags)


def build_viewer_html() -> str:
    """Construit la page HTML de l'interface locale BenchSuite Windows Viewer."""
    chart_scripts = _load_chartjs_scripts_inline()
    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>BenchSuite Viewer — Base locale &amp; Rapports</title>
<style>
:root {{
  --bg: #0d0d0d; --card: #141414; --card2: #1b1b1b; --border: #2a2a2a;
  --text: #ececec; --muted: #9ca3af; --accent: #f97316; --accent2: #ff6600;
  --ok: #a6e3a1; --warn: #f9e2af; --err: #f38ba8; --info: #89b4fa;
}}
body.light {{
  --bg: #f4f5f7; --card: #ffffff; --card2: #eef0f4; --border: #d4d7dd;
  --text: #18181b; --muted: #52525b; --accent: #ea580c; --accent2: #f97316;
  --ok: #15803d; --warn: #b45309; --err: #b91c1c; --info: #1d4ed8;
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: "Segoe UI", system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); font-size: 13px; }}
header {{
  position: sticky; top: 0; z-index: 20; background: var(--card); border-bottom: 1px solid var(--border);
  padding: 12px 20px; display: flex; flex-wrap: wrap; align-items: center; gap: 12px; justify-content: space-between;
}}
.brand {{ display: flex; flex-direction: column; gap: 2px; }}
.brand h1 {{ margin: 0; font-size: 17px; color: var(--accent); }}
.brand small {{ color: var(--muted); font-size: 11px; }}
.actions {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
button, .btn {{
  background: var(--card2); color: var(--text); border: 1px solid var(--border); border-radius: 7px;
  padding: 7px 12px; cursor: pointer; font-size: 12px; font-weight: 600; text-decoration: none; display: inline-flex; align-items: center; gap: 5px;
}}
button:hover, .btn:hover {{ border-color: var(--accent); }}
.btn-accent {{ background: var(--accent); color: #fff; border-color: var(--accent); }}
.btn-accent:hover {{ opacity: 0.92; }}
main {{ padding: 18px 20px 36px; max-width: 1520px; margin: 0 auto; }}
.kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; margin-bottom: 16px; }}
.kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 15px; }}
.kpi .lbl {{ color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.7px; }}
.kpi .val {{ font-size: 24px; font-weight: 800; margin-top: 4px; }}
.tabs {{ display: flex; gap: 8px; border-bottom: 1px solid var(--border); margin-bottom: 14px; padding-bottom: 8px; flex-wrap: wrap; align-items: center; }}
.tab {{ background: transparent; border: 1px solid transparent; padding: 7px 12px; border-radius: 7px; color: var(--muted); display: inline-flex; align-items: center; gap: 7px; }}
.tab.active {{ background: var(--card2); border-color: var(--accent); color: var(--text); }}
.tab-close {{ font-size: 11px; opacity: 0.75; padding: 0 3px; border-radius: 4px; }}
.tab-close:hover {{ opacity: 1; background: rgba(243, 139, 168, 0.25); color: var(--err); }}
.subtabs {{ display: flex; gap: 8px; margin-bottom: 12px; flex-wrap: wrap; }}
.subtab {{ background: var(--card2); border: 1px solid var(--border); padding: 6px 12px; border-radius: 7px; color: var(--muted); }}
.subtab.active {{ border-color: var(--accent); color: var(--text); background: rgba(249, 115, 22, 0.14); }}
.toolbar {{ display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }}
input[type="text"], select {{
  background: var(--card); color: var(--text); border: 1px solid var(--border); border-radius: 7px;
  padding: 7px 10px; font-size: 12px;
}}
input[type="text"] {{ min-width: 280px; flex: 1; max-width: 480px; }}
.card {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-bottom: 14px; overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
th, td {{ text-align: left; padding: 8px 9px; border-bottom: 1px solid var(--border); vertical-align: middle; }}
th {{ color: var(--accent); font-size: 11px; text-transform: uppercase; letter-spacing: 0.5px; cursor: pointer; user-select: none; white-space: nowrap; }}
th:hover {{ color: var(--text); }}
.sort-ind {{ font-size: 10px; margin-left: 4px; opacity: 0.9; }}
tr:hover {{ background: rgba(249, 115, 22, 0.06); }}
tr.row-click {{ cursor: pointer; }}
.mach-link {{ background: none; border: none; padding: 0; color: var(--text); font-weight: 700; font-size: 13px; text-align: left; cursor: pointer; }}
.mach-link:hover {{ color: var(--accent); text-decoration: underline; }}
.pill {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-weight: 700; font-size: 11px; border: 1px solid currentColor; }}
.p-ok {{ color: var(--ok); }} .p-warn {{ color: var(--warn); }} .p-err {{ color: var(--err); }} .p-info {{ color: var(--info); }} .p-muted {{ color: var(--muted); }}
.links {{ display: flex; flex-wrap: wrap; gap: 5px; }}
.links a, .links button {{ padding: 4px 8px; font-size: 11px; }}
.hidden {{ display: none !important; }}
pre.logbox {{
  background: #0a0a0a; color: #d4d4d8; border: 1px solid var(--border); border-radius: 8px;
  padding: 12px; max-height: 460px; overflow: auto; font-family: Consolas, monospace; font-size: 11.5px; line-height: 1.45;
}}
body.light pre.logbox {{ background: #1e1e2e; color: #e2e8f0; }}
.log-err {{ color: #fda4af; background: rgba(243, 139, 168, 0.16); display: block; padding: 1px 4px; border-radius: 3px; }}
.grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px; }}
.chart-box {{ height: 320px; position: relative; }}
iframe.doc-frame {{ width: 100%; height: 680px; border: 1px solid var(--border); border-radius: 8px; background: #fff; }}
.explorer-layout {{ display: grid; grid-template-columns: 275px minmax(0, 1fr); gap: 14px; align-items: start; }}
@media (max-width: 980px) {{ .explorer-layout {{ grid-template-columns: 1fr; }} }}
.folder-sidebar {{
  background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px;
  position: sticky; top: 76px; max-height: calc(100vh - 96px); overflow-y: auto;
}}
.folder-sidebar h3 {{ margin: 0 0 8px; font-size: 13px; color: var(--accent); display: flex; justify-content: space-between; align-items: center; }}
.folder-item {{
  width: 100%; text-align: left; justify-content: space-between; padding: 6px 8px; border-radius: 6px;
  border: 1px solid transparent; background: transparent; color: var(--text); font-weight: 500;
  margin-bottom: 3px; font-size: 12px; gap: 6px;
}}
.folder-item:hover {{ background: rgba(249, 115, 22, 0.08); border-color: var(--border); }}
.folder-item.active {{ background: rgba(249, 115, 22, 0.16); border-color: var(--accent); font-weight: 700; }}
.folder-name {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; min-width: 0; }}
.folder-meta {{ display: inline-flex; align-items: center; gap: 4px; flex-shrink: 0; font-size: 11px; color: var(--muted); }}
.folder-pill {{
  background: var(--card2); border: 1px solid var(--border); border-radius: 6px; padding: 2px 7px;
  font-size: 11px; color: var(--text); cursor: pointer; display: inline-flex; align-items: center; gap: 4px; font-weight: 600;
}}
.folder-pill:hover {{ border-color: var(--accent); color: var(--accent); }}
.check-inline {{
  display: inline-flex; align-items: center; gap: 6px; color: var(--muted); font-size: 12px;
  cursor: pointer; user-select: none; padding: 6px 9px; border: 1px solid var(--border);
  border-radius: 7px; background: var(--card);
}}
.group-row td {{
  background: var(--card2); font-weight: 700; padding: 9px 10px;
  border-top: 2px solid var(--border); border-bottom: 1px solid var(--border); cursor: pointer;
}}
.group-row:hover td {{ background: rgba(249, 115, 22, 0.10); }}
.folder-banner {{
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px;
  margin-bottom: 10px; padding: 8px 11px; border-radius: 8px;
  background: rgba(249, 115, 22, 0.10); border: 1px solid rgba(249, 115, 22, 0.35); font-size: 12px;
}}
.cmp-dropzone {{
  display: inline-flex; align-items: center; gap: 8px; padding: 7px 12px;
  border: 1px dashed var(--border); border-radius: 7px; background: var(--card2);
  cursor: pointer; font-size: 12px; font-weight: 600; color: var(--text);
}}
.cmp-dropzone.dragover, .cmp-dropzone:hover {{ border-color: var(--accent); background: rgba(249, 115, 22, 0.10); }}
.cmp-sources-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 12px; margin-bottom: 14px; }}
.cmp-source-card {{
  background: var(--card2); border: 1px solid var(--border); border-left: 4px solid var(--accent);
  border-radius: 9px; padding: 11px 12px; display: flex; flex-direction: column; gap: 8px;
}}
.cmp-source-head {{ display: flex; align-items: center; gap: 8px; justify-content: space-between; }}
.cmp-source-head input[type="text"] {{ min-width: 0; max-width: none; width: 100%; padding: 5px 8px; font-weight: 700; }}
.cmp-curve-list {{
  max-height: 195px; overflow-y: auto; border: 1px solid var(--border); border-radius: 7px;
  background: var(--card); padding: 6px; display: flex; flex-direction: column; gap: 4px;
}}
.cmp-curve-opt {{
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 4px 6px; border-radius: 5px; cursor: pointer; font-size: 12px;
}}
.cmp-curve-opt:hover {{ background: rgba(249, 115, 22, 0.09); }}
.cmp-curve-opt label {{ display: flex; align-items: center; gap: 6px; cursor: pointer; flex: 1; min-width: 0; }}
.cmp-curve-opt span.cmp-cname {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.cmp-active-list {{ display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }}
.cmp-active-row {{
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 6px 9px;
  background: var(--card2); border: 1px solid var(--border); border-radius: 7px;
}}
.cmp-active-row input[type="text"] {{ min-width: 180px; max-width: none; flex: 1; padding: 4px 8px; }}
.cmp-active-row input[type="color"] {{ width: 28px; height: 26px; padding: 1px; border: 1px solid var(--border); border-radius: 5px; background: var(--card); cursor: pointer; }}
.cmp-legend {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 10px 0; align-items: center; }}
.cmp-legend-item {{
  display: inline-flex; align-items: center; gap: 6px; padding: 4px 9px; border-radius: 6px;
  background: var(--card2); border: 1px solid var(--border); cursor: pointer; font-size: 12px; user-select: none;
}}
.cmp-legend-item.muted {{ opacity: 0.42; text-decoration: line-through; }}
.cmp-legend-line {{ width: 18px; height: 0; border-top: 3px solid var(--accent); display: inline-block; }}
.cmp-chart-box {{ height: 430px; position: relative; }}
.cmp-toast {{
  position: fixed; right: 20px; bottom: 20px; z-index: 50;
  background: var(--card); color: var(--text); border: 1px solid var(--accent);
  border-radius: 9px; padding: 10px 14px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
  display: flex; align-items: center; gap: 10px; font-size: 12px;
}}
.sql-layout {{ display: grid; grid-template-columns: 270px 1fr; gap: 14px; align-items: start; }}
@media (max-width: 960px) {{ .sql-layout {{ grid-template-columns: 1fr; }} }}
.sql-schema-item {{
  display: flex; justify-content: space-between; align-items: center; gap: 6px;
  padding: 6px 8px; border-radius: 7px; cursor: pointer; font-size: 12px;
  border: 1px solid transparent; margin-bottom: 3px;
}}
.sql-schema-item:hover {{ background: var(--card2); border-color: var(--border); }}
.sql-schema-item.active {{ background: rgba(249,115,22,0.14); border-color: var(--accent); }}
.sql-schema-cols {{
  padding: 4px 8px 8px 16px; font-size: 11px; color: var(--muted);
  font-family: ui-monospace, Consolas, monospace; line-height: 1.5;
}}
.sql-editor {{
  width: 100%; min-height: 130px; resize: vertical;
  background: var(--card2); color: var(--text); border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 12px; font-family: ui-monospace, Consolas, monospace;
  font-size: 13px; line-height: 1.45;
}}
.sql-editor:focus {{ outline: none; border-color: var(--accent); }}
.sql-presets {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }}
.sql-presets button {{ font-size: 11px; padding: 5px 9px; }}
.sql-table-wrap {{ overflow: auto; max-height: 460px; margin-top: 10px; border: 1px solid var(--border); border-radius: 8px; }}
.sql-table-wrap th {{ position: sticky; top: 0; background: var(--card2); z-index: 1; }}
</style>
{chart_scripts}
</head>
<body>
<header>
  <div class="brand">
    <h1>⚡ BenchSuite Viewer — Explorateur Windows &amp; BDD SQLite <span class="pill p-info" id="versionBadge" style="font-size:11px;vertical-align:middle;margin-left:6px">v{_html.escape(VIEWER_VERSION)} · BDD v{DB_SCHEMA_VERSION}</span></h1>
    <small id="metaInfo">Chargement…</small>
  </div>
  <div class="actions">
    <button id="btnRescan" class="btn-accent" onclick="rescanDir()">↻ Réindexer</button>
    <a class="btn" id="btnExportCsv" href="/api/export_fleet_csv">⬇ Export CSV (Excel)</a>
    <a class="btn" id="btnExportCatalog" href="/api/export_catalog_html">📄 Catalogue HTML autonome</a>
    <button onclick="toggleTheme()" id="btnTheme">☀ Clair</button>
  </div>
</header>

<main>
  <div class="kpi-grid">
    <div class="kpi"><div class="lbl">Rapports indexés</div><div class="val" id="kpiReports">0</div></div>
    <div class="kpi"><div class="lbl">Non conformes / Pannes</div><div class="val p-err" id="kpiFail">0</div></div>
    <div class="kpi"><div class="lbl">À vérifier / Throttling / PCIe</div><div class="val p-warn" id="kpiWarn">0</div></div>
    <div class="kpi"><div class="lbl">Fichiers suivis dans le dossier</div><div class="val p-info" id="kpiFiles">0</div></div>
  </div>

  <div class="tabs" id="tabBar">
    <button class="tab active" data-tab="reports" onclick="switchTab('reports')">📋 Rapports</button>
    <button class="tab" data-tab="files" onclick="switchTab('files')">📁 Tous les fichiers du dossier</button>
    <button class="tab" id="tabCompareBtn" data-tab="compare" onclick="switchTab('compare')">📈 Comparateur <span id="compareCountBadge" class="pill p-info" style="font-size:10px;padding:1px 6px">0</span></button>
    <button class="tab" id="tabSqlBtn" data-tab="sql" onclick="switchTab('sql')">🗄 Explorateur SQL</button>
    <span id="reportTabsContainer" style="display:inline-flex;gap:8px;flex-wrap:wrap"></span>
    <button class="tab hidden" id="tabPreviewBtn" data-tab="preview" onclick="switchTab('preview')">👁️ Aperçu fichier</button>
  </div>

  <div class="toolbar" id="filterBar">
    <input type="text" id="searchBox" placeholder="Rechercher : machine, n° série, modèle, client, dossier, alerte, fichier…" oninput="debouncedLoad()">
    <select id="folderFilter" onchange="onFolderSelectChange()">
      <option value="">📁 Tous les dossiers</option>
    </select>
    <label class="check-inline" title="Inclure les rapports et fichiers des sous-dossiers">
      <input type="checkbox" id="subfoldersChk" checked onchange="loadOverview()"> Sous-dossiers
    </label>
    <select id="verdictFilter" onchange="loadOverview()">
      <option value="">Tous les verdicts</option>
      <option value="NON_CONFORME">NON CONFORME</option>
      <option value="A_VERIFIER">À VÉRIFIER</option>
      <option value="CONFORME">CONFORME</option>
      <option value="NON_EVALUE">Non évalué</option>
      <option value="INFO_SEULE">Infos système seules</option>
    </select>
    <select id="anomalyFilter" onchange="loadOverview()">
      <option value="">Toutes anomalies</option>
      <option value="faults">Pannes / Tests en erreur</option>
      <option value="throttle">Throttling détecté</option>
      <option value="hw">Alertes PCIe / Inventaire / Incomplet</option>
    </select>
    <select id="sortSelect" onchange="applySortPreset(this.value)">
      <option value="date:desc">Tri : Date (récent d'abord)</option>
      <option value="date:asc">Tri : Date (ancien d'abord)</option>
      <option value="folder:asc">Tri : Dossier (A → Z)</option>
      <option value="folder:desc">Tri : Dossier (Z → A)</option>
      <option value="verdict:desc">Tri : Verdict (critique d'abord)</option>
      <option value="heat:desc">Tri : Chauffe &amp; Pannes (max)</option>
      <option value="machine:asc">Tri : Machine (A → Z)</option>
      <option value="serial:asc">Tri : N° Série (A → Z)</option>
      <option value="files:desc">Tri : Nb fichiers (max)</option>
    </select>
    <label class="check-inline" title="Regrouper visuellement les rapports par dossier">
      <input type="checkbox" id="groupFolderChk" onchange="renderReports()"> Grouper par dossier
    </label>
    <button id="btnClearFolder" class="hidden" onclick="selectFolder('')">✕ Tout afficher</button>
  </div>

  <div class="explorer-layout" id="explorerLayout">
    <aside class="folder-sidebar" id="folderSidebar">
      <h3><span>📁 Dossiers</span><span id="foldersTotalBadge" class="pill p-info">0</span></h3>
      <div id="foldersTree"></div>
    </aside>

    <div style="min-width:0">
      <div id="activeFolderBanner" class="folder-banner hidden"></div>

      <section id="view-reports" class="card">
        <p style="margin:0 0 10px;color:var(--muted)"><b>1 ligne = 1 rapport.</b> Clique sur une ligne pour ouvrir son onglet dédié contenant <b>uniquement les fichiers de ce rapport</b>, ou clique sur un badge <b>📁 Dossier</b> pour filtrer.</p>
        <table>
          <thead>
            <tr>
              <th onclick="sortReports('date')">Date <span class="sort-ind" id="s-date">▼</span></th>
              <th onclick="sortReports('folder')">Dossier <span class="sort-ind" id="s-folder"></span></th>
              <th onclick="sortReports('machine')">Machine / Modèle <span class="sort-ind" id="s-machine"></span></th>
              <th onclick="sortReports('serial')">N° Série / Client <span class="sort-ind" id="s-serial"></span></th>
              <th onclick="sortReports('verdict')">Verdict <span class="sort-ind" id="s-verdict"></span></th>
              <th onclick="sortReports('heat')">Chauffe &amp; Erreurs <span class="sort-ind" id="s-heat"></span></th>
              <th onclick="sortReports('tests')">Tests / Fichiers <span class="sort-ind" id="s-tests"></span></th>
              <th onclick="sortReports('files')">Ouvrir <span class="sort-ind" id="s-files"></span></th>
            </tr>
          </thead>
          <tbody id="reportsTbody"></tbody>
        </table>
      </section>

      <section id="view-files" class="card hidden">
        <div class="toolbar">
          <select id="reportFilter" onchange="renderFiles()">
            <option value="">Tous les rapports</option>
          </select>
          <select id="kindFilter" onchange="renderFiles()">
            <option value="">Tous les types</option>
            <option value="report_json">Rapports JSON</option>
            <option value="report_html">Rapports HTML</option>
            <option value="report_pdf">Rapports PDF</option>
            <option value="report_csv">Tableaux CSV</option>
            <option value="dmesg">Journaux dmesg</option>
            <option value="fleet">Synthèses de lot (fleet)</option>
            <option value="session_state">États / Historique JSON</option>
          </select>
          <span id="filesCount" style="color:var(--muted)"></span>
        </div>
        <table>
          <thead>
            <tr>
              <th onclick="sortFiles('report')">Rapport / Machine <span class="sort-ind" id="fs-report"></span></th>
              <th onclick="sortFiles('name')">Fichier <span class="sort-ind" id="fs-name"></span></th>
              <th onclick="sortFiles('dir')">Dossier <span class="sort-ind" id="fs-dir"></span></th>
              <th onclick="sortFiles('kind')">Type <span class="sort-ind" id="fs-kind"></span></th>
              <th onclick="sortFiles('size')">Taille <span class="sort-ind" id="fs-size"></span></th>
              <th onclick="sortFiles('mtime')">Modifié <span class="sort-ind" id="fs-mtime">▼</span></th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody id="filesTbody"></tbody>
        </table>
      </section>
    </div>
  </div>

  <section id="view-report" class="hidden"></section>
  <section id="view-preview" class="hidden"></section>
  <section id="view-compare" class="hidden"></section>
  <section id="view-sql" class="hidden"></section>
</main>
<div id="cmpToast" class="cmp-toast hidden"></div>

<script>
let STATE = {{ machines: [], reports: [], files: [], folders: [], stats: {{}}, meta: {{}} }};
let OPEN_REPORTS = []; // [{{ id, label, title, data, subtab, inlinePreview }}]
let ACTIVE_TAB = "reports";
let ACTIVE_REPORT_ID = null;
let ACTIVE_FOLDER = "";
let COLLAPSED_GROUPS = new Set();
let REPORT_SORT = {{ col: "date", dir: "desc" }};
let FILE_SORT = {{ col: "mtime", dir: "desc" }};
let CURRENT_CHART = null;
let COMPARE_CHART = null;
let COMPARE_SOURCES = []; // [{{ uid, reportId, label, customName, sourceInfo, tests, selectedTestKey, metricFilter }}]
let COMPARE_CURVES = [];  // [{{ cid, sourceUid, testKey, curveKey, label, color, dash, axis, hidden }}]
let COMPARE_OPT = {{ xMode: "seconds", yZero: false, smooth: false, xMin: null, xMax: null }};
let COMPARE_UID_SEQ = 1;
let SEARCH_TIMER = null;

const VERDICT_RANK = {{ NON_CONFORME: 4, A_VERIFIER: 3, CONFORME: 2, NON_EVALUE: 1, INFO_SEULE: 0 }};
const CMP_PALETTE = ["#f97316", "#38bdf8", "#a6e3a1", "#f38ba8", "#f9e2af", "#c084fc", "#2dd4bf", "#fb7185", "#60a5fa", "#34d399", "#fbbf24", "#e879f9"];
const CMP_DASHES = {{ solid: [], dashed: [7, 4], dotted: [2, 3], dashdot: [10, 4, 2, 4] }};

function esc(s) {{
  return String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;");
}}
function escJs(s) {{
  return esc(JSON.stringify(String(s ?? "")));
}}
function fmtSize(n) {{
  if (n < 1024) return n + " o";
  if (n < 1048576) return (n/1024).toFixed(1) + " Ko";
  return (n/1048576).toFixed(2) + " Mo";
}}
function fmtDate(ts) {{
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString("fr-FR");
}}
function reportDisplayDate(r) {{
  return (r.exported_at || "").slice(0, 16).replace("T", " ") || fmtDate(r.mtime);
}}
function reportDateTs(r) {{
  if (r.exported_at) {{
    const t = Date.parse(r.exported_at);
    if (!Number.isNaN(t)) return t;
  }}
  return Number(r.mtime || 0) * 1000;
}}
function verdictBadge(status, label) {{
  const cls = status === "CONFORME" ? "p-ok" : status === "A_VERIFIER" ? "p-warn" : status === "NON_CONFORME" ? "p-err" : "p-muted";
  return `<span class="pill ${{cls}}">${{esc(label || status)}}</span>`;
}}
function toggleTheme() {{
  const isLight = document.body.classList.toggle("light");
  localStorage.setItem("bs_viewer_theme", isLight ? "light" : "dark");
  document.getElementById("btnTheme").textContent = isLight ? "🌙 Sombre" : "☀ Clair";
  if (ACTIVE_TAB === "compare" && COMPARE_CHART) drawCompareChart();
}}
if (localStorage.getItem("bs_viewer_theme") === "light") toggleTheme();

function renderReportTabsBar() {{
  const box = document.getElementById("reportTabsContainer");
  box.innerHTML = OPEN_REPORTS.map((slot, idx) => {{
    const isAct = (ACTIVE_TAB === "report" && ACTIVE_REPORT_ID === slot.id);
    return `<button class="tab ${{isAct ? "active" : ""}}" title="${{esc(slot.title)}}" onclick="activateReportTab(${{idx}})">
      <span>🖥️ ${{esc(slot.label)}}</span>
      <span class="tab-close" title="Fermer cet onglet" onclick="event.stopPropagation(); closeReportTab(${{idx}})">✕</span>
    </button>`;
  }}).join("");
}}

function switchTab(name) {{
  ACTIVE_TAB = name;
  if (name !== "report") ACTIVE_REPORT_ID = null;
  for (const id of ["reports", "files", "report", "preview", "compare", "sql"]) {{
    document.getElementById("view-" + id).classList.toggle("hidden", id !== name);
  }}
  document.querySelectorAll("#tabBar > .tab").forEach(b => b.classList.toggle("active", b.dataset.tab === name));
  renderReportTabsBar();
  const hideExplorer = (name === "report" || name === "preview" || name === "compare" || name === "sql");
  document.getElementById("filterBar").classList.toggle("hidden", hideExplorer);
  const lay = document.getElementById("explorerLayout");
  if (lay) lay.classList.toggle("hidden", hideExplorer);
  if (name === "compare") renderCompareView();
  if (name === "sql") renderSqlExplorer();
}}

function debouncedLoad() {{
  clearTimeout(SEARCH_TIMER);
  SEARCH_TIMER = setTimeout(loadOverview, 180);
}}

function selectFolder(folderPath) {{
  ACTIVE_FOLDER = String(folderPath || "");
  const sel = document.getElementById("folderFilter");
  if (sel) sel.value = ACTIVE_FOLDER;
  loadOverview();
}}

function onFolderSelectChange() {{
  const sel = document.getElementById("folderFilter");
  ACTIVE_FOLDER = sel ? String(sel.value || "") : "";
  loadOverview();
}}

function toggleFolderGroup(dirKey) {{
  if (COLLAPSED_GROUPS.has(dirKey)) COLLAPSED_GROUPS.delete(dirKey);
  else COLLAPSED_GROUPS.add(dirKey);
  renderReports();
}}

function folderDisplayLabel(p) {{
  return (!p || p === ".") ? "Racine (.)" : p;
}}

function renderFolderSidebar() {{
  const tree = document.getElementById("foldersTree");
  const badge = document.getElementById("foldersTotalBadge");
  const fSel = document.getElementById("folderFilter");
  const banner = document.getElementById("activeFolderBanner");
  const clearBtn = document.getElementById("btnClearFolder");
  const folders = STATE.folders || [];
  if (badge) badge.textContent = String(folders.length);

  if (fSel) {{
    fSel.innerHTML = '<option value="">📁 Tous les dossiers</option>'
      + folders.map(f => {{
          const indent = "\\u00A0\\u00A0".repeat(Number(f.depth || 0));
          const lbl = `${{indent}}${{f.path === "." ? "Racine (.)" : f.name}} (${{f.report_count}} rap. · ${{f.file_count}} fich.)`;
          return `<option value="${{esc(f.path)}}">${{esc(lbl)}}</option>`;
        }}).join("");
    fSel.value = ACTIVE_FOLDER;
  }}

  if (clearBtn) clearBtn.classList.toggle("hidden", !ACTIVE_FOLDER);
  if (banner) {{
    if (ACTIVE_FOLDER) {{
      const cur = folders.find(f => f.path === ACTIVE_FOLDER);
      const subTxt = document.getElementById("subfoldersChk")?.checked ? " (avec sous-dossiers)" : " (dossier seul)";
      const extra = cur
        ? ` — <b>${{cur.report_count}}</b> rapport(s), <b>${{cur.file_count}}</b> fichier(s)`
          + (cur.non_conforme ? ` · <span class="p-err">${{cur.non_conforme}} non conforme(s)</span>` : "")
          + (cur.a_verifier ? ` · <span class="p-warn">${{cur.a_verifier}} à vérifier</span>` : "")
          + (cur.gpu_temp_max_c != null ? ` · T° max GPU ${{cur.gpu_temp_max_c}} °C` : "")
        : "";
      banner.innerHTML = `<span>📁 Dossier actif : <b>${{esc(folderDisplayLabel(ACTIVE_FOLDER))}}</b>${{esc(subTxt)}}${{extra}}</span>
        <button onclick="selectFolder('')">✕ Tous les dossiers</button>`;
      banner.classList.remove("hidden");
    }} else {{
      banner.classList.add("hidden");
      banner.innerHTML = "";
    }}
  }}

  if (!tree) return;
  const gRep = (STATE.stats && STATE.stats.global_total_reports != null) ? STATE.stats.global_total_reports : (STATE.stats.total_reports || 0);
  const gFiles = (STATE.stats && STATE.stats.global_total_files != null) ? STATE.stats.global_total_files : (STATE.stats.total_files || 0);
  const allBtn = `<button class="folder-item ${{ACTIVE_FOLDER === "" ? "active" : ""}}" onclick="selectFolder('')">
    <span class="folder-name">📂 Tous les dossiers</span>
    <span class="folder-meta"><span>${{gRep}}</span><span style="opacity:.7">(${{gFiles}}f)</span></span>
  </button>`;

  const itemsHtml = folders.map(f => {{
    const pad = 8 + Math.min(Number(f.depth || 0), 5) * 14;
    const isAct = ACTIVE_FOLDER === f.path;
    const icon = f.path === "." ? "🏠" : "📁";
    const statusPills = [];
    if (f.non_conforme > 0) statusPills.push(`<span class="p-err" title="Non conformes">●${{f.non_conforme}}</span>`);
    if (f.a_verifier > 0) statusPills.push(`<span class="p-warn" title="À vérifier">●${{f.a_verifier}}</span>`);
    return `<button class="folder-item ${{isAct ? "active" : ""}}" style="padding-left:${{pad}}px" title="${{esc(f.path)}} — ${{f.report_count}} rapport(s), ${{f.file_count}} fichier(s)" onclick="selectFolder(${{escJs(f.path)}})">
      <span class="folder-name">${{icon}} ${{esc(f.name)}}</span>
      <span class="folder-meta">${{statusPills.join("")}}<span>${{f.report_count}}</span><span style="opacity:.65">(${{f.file_count}}f)</span></span>
    </button>`;
  }}).join("");

  tree.innerHTML = allBtn + (itemsHtml || '<p style="color:var(--muted);font-size:12px;margin:6px 0 0">Aucun sous-dossier.</p>');
}}

function sortReports(col) {{
  if (REPORT_SORT.col === col) {{
    REPORT_SORT.dir = (REPORT_SORT.dir === "asc") ? "desc" : "asc";
  }} else {{
    REPORT_SORT.col = col;
    REPORT_SORT.dir = (col === "machine" || col === "serial" || col === "folder") ? "asc" : "desc";
  }}
  const preset = `${{REPORT_SORT.col}}:${{REPORT_SORT.dir}}`;
  const sel = document.getElementById("sortSelect");
  if ([...sel.options].some(o => o.value === preset)) sel.value = preset;
  renderReports();
}}

function applySortPreset(val) {{
  const [col, dir] = String(val || "date:desc").split(":");
  REPORT_SORT = {{ col: col || "date", dir: dir || "desc" }};
  renderReports();
}}

function sortFiles(col) {{
  if (FILE_SORT.col === col) {{
    FILE_SORT.dir = (FILE_SORT.dir === "asc") ? "desc" : "asc";
  }} else {{
    FILE_SORT.col = col;
    FILE_SORT.dir = (col === "mtime" || col === "size") ? "desc" : "asc";
  }}
  renderFiles();
}}

async function loadOverview() {{
  const q = encodeURIComponent(document.getElementById("searchBox").value || "");
  const v = encodeURIComponent(document.getElementById("verdictFilter").value || "");
  const a = encodeURIComponent(document.getElementById("anomalyFilter").value || "");
  const sub = document.getElementById("subfoldersChk")?.checked ? "1" : "0";
  const flt = encodeURIComponent(ACTIVE_FOLDER || "");
  const qs = `q=${{q}}&verdict=${{v}}&anomaly=${{a}}&folder=${{flt}}&subfolders=${{sub}}`;
  document.getElementById("btnExportCsv").href = `/api/export_fleet_csv?${{qs}}`;
  const catBtn = document.getElementById("btnExportCatalog");
  if (catBtn) catBtn.href = `/api/export_catalog_html?${{qs}}`;
  const resp = await fetch(`/api/overview?${{qs}}`);
  STATE = await resp.json();

  const vViewer = STATE.viewer_version || (STATE.meta && STATE.meta.viewer_version) || "—";
  const vDbSchema = STATE.schema_version || (STATE.meta && STATE.meta.schema_version) || "—";
  const vDbIndexed = (STATE.meta && STATE.meta.viewer_version) || vViewer;
  document.getElementById("versionBadge").textContent = `v${{vViewer}} · BDD v${{vDbSchema}}`;
  document.getElementById("metaInfo").textContent =
    `Viewer v${{vViewer}} · BDD schéma v${{vDbSchema}} (indexée par v${{vDbIndexed}})  |  Dossier : ${{STATE.root_dir}}  |  BDD SQLite : ${{STATE.db_path}}  |  Dernier scan : ${{(STATE.meta && STATE.meta.last_scan) || "—"}}`;
  document.getElementById("kpiReports").textContent = STATE.stats.total_reports || 0;
  document.getElementById("kpiFail").textContent = STATE.stats.non_conforme || 0;
  document.getElementById("kpiWarn").textContent = STATE.stats.a_verifier || 0;
  document.getElementById("kpiFiles").textContent = STATE.stats.total_files || 0;

  const rSel = document.getElementById("reportFilter");
  const prevVal = rSel.value;
  rSel.innerHTML = '<option value="">Tous les rapports</option>'
    + (STATE.reports || []).map(r => {{
        const dt = reportDisplayDate(r);
        return `<option value="${{r.id}}">${{esc(r.system_name || r.file_name)}} — ${{esc(dt)}} (${{r.file_count || 0}} fich.)</option>`;
      }}).join("");
  if ([...rSel.options].some(o => o.value === prevVal)) rSel.value = prevVal;

  renderFolderSidebar();
  renderReports();
  renderFiles();
  if (ACTIVE_TAB === "compare") renderCompareView();
}}

function getSortedReports() {{
  const rows = [...(STATE.reports || [])];
  const col = REPORT_SORT.col;
  const mul = REPORT_SORT.dir === "asc" ? 1 : -1;
  const cmpStr = (a, b) => String(a || "").localeCompare(String(b || ""), "fr", {{ numeric: true, sensitivity: "base" }});

  rows.sort((a, b) => {{
    let d = 0;
    if (col === "date") {{
      d = reportDateTs(a) - reportDateTs(b);
    }} else if (col === "folder") {{
      d = cmpStr(a.dir_rel_path, b.dir_rel_path) || cmpStr(a.system_name, b.system_name);
    }} else if (col === "machine") {{
      d = cmpStr(a.system_name, b.system_name) || cmpStr(a.dir_rel_path, b.dir_rel_path);
    }} else if (col === "serial") {{
      d = cmpStr(a.serial, b.serial) || cmpStr(a.client, b.client);
    }} else if (col === "verdict") {{
      d = (VERDICT_RANK[a.verdict_status] ?? 0) - (VERDICT_RANK[b.verdict_status] ?? 0);
    }} else if (col === "heat") {{
      const score = r => (Number(r.critical_faults_count || 0) * 10000)
        + (r.throttle_detected ? 1000 : 0)
        + Number(r.pcie_anomalies_count || 0) * 50
        + Number(r.gpu_hotspot_max_c ?? r.gpu_temp_max_c ?? -1);
      d = score(a) - score(b);
    }} else if (col === "tests") {{
      const sa = Number(a.failed_count || 0) * 1000 + Number(a.bench_count || 0);
      const sb = Number(b.failed_count || 0) * 1000 + Number(b.bench_count || 0);
      d = sa - sb;
    }} else if (col === "files") {{
      d = Number(a.file_count || 0) - Number(b.file_count || 0);
    }}
    if (d === 0) d = reportDateTs(a) - reportDateTs(b);
    return d * mul;
  }});

  for (const k of ["date", "folder", "machine", "serial", "verdict", "heat", "tests", "files"]) {{
    const el = document.getElementById("s-" + k);
    if (el) el.textContent = (k === col) ? (REPORT_SORT.dir === "asc" ? "▲" : "▼") : "";
  }}
  return rows;
}}

function _renderReportRow(r) {{
  const dt = reportDisplayDate(r);
  const hwTags = [];
  if (r.gpu_hotspot_max_c != null) hwTags.push(`Hotspot ${{r.gpu_hotspot_max_c}} °C`);
  else if (r.gpu_temp_max_c != null) hwTags.push(`GPU ${{r.gpu_temp_max_c}} °C`);
  if (r.throttle_detected) hwTags.push('<span class="p-warn">⚠ Throttling</span>');
  if (r.critical_faults_count) hwTags.push(`<span class="p-err">✘ ${{r.critical_faults_count}} panne(s)</span>`);
  if (r.pcie_anomalies_count) hwTags.push(`<span class="p-warn">PCIe (${{r.pcie_anomalies_count}})</span>`);
  if (r.inventory_diffs_count) hwTags.push(`<span class="p-warn">Inventaire (${{r.inventory_diffs_count}})</span>`);
  if (r.incomplete_sections_count) hwTags.push(`<span class="p-warn">Incomplet (${{r.incomplete_sections_count}})</span>`);

  const dirTxt = r.dir_rel_path || ".";
  const subModel = r.model || r.cpu_model || "";
  const fc = Number(r.file_count || 0);
  const inCmp = COMPARE_SOURCES.some(s => Number(s.reportId) === Number(r.id));
  const countsTxt = `${{r.ok_count}}/${{r.bench_count}} tests OK`
    + (r.failed_count ? ` · <span class="p-err">${{r.failed_count}} échec</span>` : "")
    + `<br><small style="color:var(--muted)"><b>${{fc}} fichier(s)</b></small>`;

  return `<tr class="row-click" onclick="openReportTab(${{r.id}})">
    <td style="white-space:nowrap">${{esc(dt)}}</td>
    <td><button class="folder-pill" title="Filtrer sur ce dossier : ${{esc(dirTxt)}}" onclick="event.stopPropagation(); selectFolder(${{escJs(dirTxt)}})">📁 ${{esc(folderDisplayLabel(dirTxt))}}</button></td>
    <td><button class="mach-link" onclick="event.stopPropagation(); openReportTab(${{r.id}})">${{esc(r.system_name || r.file_name || "—")}}</button><br>
        <small style="color:var(--muted)">${{esc(subModel)}}</small></td>
    <td>${{esc(r.serial || "—")}}<br><small style="color:var(--muted)">${{esc(r.client || "")}} ${{r.order_no ? "· " + esc(r.order_no) : ""}}</small></td>
    <td>${{verdictBadge(r.verdict_status, r.verdict_label)}}</td>
    <td>${{hwTags.join(" · ") || '<span style="color:var(--muted)">RAS</span>'}}</td>
    <td>${{countsTxt}}</td>
    <td><div class="links">
      <button class="btn-accent" onclick="event.stopPropagation(); openReportTab(${{r.id}})">Ouvrir (${{fc}})</button>
      <button title="Ajouter ce rapport au comparateur de courbes" onclick="event.stopPropagation(); addReportToCompare(${{r.id}})">${{inCmp ? "✓ Comp." : "📈 +Comp."}}</button>
    </div></td>
  </tr>`;
}}

function renderReports() {{
  const tb = document.getElementById("reportsTbody");
  const rows = getSortedReports();
  if (!rows.length) {{
    tb.innerHTML = '<tr><td colspan="8" style="color:var(--muted);padding:18px">Aucun rapport correspondant dans ce dossier.</td></tr>';
    return;
  }}
  const grouped = !!document.getElementById("groupFolderChk")?.checked;
  if (!grouped) {{
    tb.innerHTML = rows.map(_renderReportRow).join("");
    return;
  }}
  const groups = new Map();
  for (const r of rows) {{
    const d = r.dir_rel_path || ".";
    if (!groups.has(d)) groups.set(d, []);
    groups.get(d).push(r);
  }}
  const cmpDir = (a, b) => String(a || "").localeCompare(String(b || ""), "fr", {{ numeric: true, sensitivity: "base" }});
  const dirKeys = Array.from(groups.keys()).sort((a, b) => (a === "." ? -1 : b === "." ? 1 : cmpDir(a, b)));
  let html = "";
  for (const d of dirKeys) {{
    const items = groups.get(d);
    const collapsed = COLLAPSED_GROUPS.has(d);
    const nFail = items.filter(x => x.verdict_status === "NON_CONFORME" || x.critical_faults_count > 0).length;
    const nWarn = items.filter(x => x.verdict_status === "A_VERIFIER" || x.throttle_detected || x.pcie_anomalies_count > 0).length;
    const nOk = items.filter(x => x.verdict_status === "CONFORME").length;
    const temps = items.map(x => x.gpu_hotspot_max_c ?? x.gpu_temp_max_c).filter(x => x != null);
    const maxT = temps.length ? ` · T° max GPU ${{Math.max(...temps)}} °C` : "";
    const pills = [
      `${{items.length}} rapport(s)`,
      nOk ? `<span class="p-ok">${{nOk}} conforme(s)</span>` : "",
      nWarn ? `<span class="p-warn">${{nWarn}} à vérifier</span>` : "",
      nFail ? `<span class="p-err">${{nFail}} non conforme(s)</span>` : "",
    ].filter(Boolean).join(" · ");
    html += `<tr class="group-row" onclick="toggleFolderGroup(${{escJs(d)}})">
      <td colspan="8">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
          <span>${{collapsed ? "▶" : "▼"}} 📁 ${{esc(folderDisplayLabel(d))}} — <span style="font-weight:500">${{pills}}${{esc(maxT)}}</span></span>
          <button class="folder-pill" onclick="event.stopPropagation(); selectFolder(${{escJs(d)}})">Filtrer ce dossier</button>
        </div>
      </td>
    </tr>`;
    if (!collapsed) html += items.map(_renderReportRow).join("");
  }}
  tb.innerHTML = html;
}}

function makeTabLabel(r) {{
  const name = String(r.system_name || r.file_name || ("Rapport #" + r.id));
  const shortName = name.length > 22 ? (name.slice(0, 21) + "…") : name;
  const dt = reportDisplayDate(r);
  const shortDt = dt.length >= 16 ? dt.slice(5, 16) : dt;
  return `${{shortName}} · ${{shortDt}}`;
}}

async function openReportTab(reportId) {{
  const rid = Number(reportId);
  if (!rid) return;
  const resp = await fetch(`/api/report/${{rid}}`);
  if (!resp.ok) return;
  const det = await resp.json();
  const r = det.report || {{}};
  const label = makeTabLabel(r);
  const title = `${{r.system_name || ""}} | S/N: ${{r.serial || "—"}} | ${{r.rel_path || ""}}`;

  let slotIdx = OPEN_REPORTS.findIndex(x => x.id === rid);
  if (slotIdx === -1) {{
    OPEN_REPORTS.push({{
      id: rid,
      label,
      title,
      data: det,
      subtab: "files",
      inlinePreview: null,
    }});
    slotIdx = OPEN_REPORTS.length - 1;
  }} else {{
    OPEN_REPORTS[slotIdx].data = det;
    OPEN_REPORTS[slotIdx].label = label;
    OPEN_REPORTS[slotIdx].title = title;
  }}
  activateReportTab(slotIdx);
}}

function activateReportTab(slotIdx) {{
  const slot = OPEN_REPORTS[slotIdx];
  if (!slot) return;
  ACTIVE_REPORT_ID = slot.id;
  switchTab("report");
  renderActiveReportView(slotIdx);
}}

function closeReportTab(slotIdx) {{
  const wasActive = OPEN_REPORTS[slotIdx] && ACTIVE_REPORT_ID === OPEN_REPORTS[slotIdx].id && ACTIVE_TAB === "report";
  OPEN_REPORTS.splice(slotIdx, 1);
  if (wasActive) {{
    if (OPEN_REPORTS.length) {{
      activateReportTab(Math.max(0, slotIdx - 1));
    }} else {{
      switchTab("reports");
    }}
  }} else {{
    renderReportTabsBar();
  }}
}}

function setReportSubtab(slotIdx, subtab) {{
  const slot = OPEN_REPORTS[slotIdx];
  if (!slot) return;
  slot.subtab = subtab;
  renderActiveReportView(slotIdx);
}}

async function previewInReport(slotIdx, relPath, modeHint) {{
  const slot = OPEN_REPORTS[slotIdx];
  if (!slot) return;
  if (modeHint === "embed_html" || modeHint === "embed_pdf") {{
    slot.inlinePreview = {{ path: relPath, kind: modeHint }};
    renderActiveReportView(slotIdx);
    return;
  }}
  const resp = await fetch(`/api/preview?path=${{encodeURIComponent(relPath)}}`);
  if (!resp.ok) return;
  const prev = await resp.json();
  slot.inlinePreview = {{ path: relPath, kind: "api", data: prev }};
  renderActiveReportView(slotIdx);
}}

function closeReportInlinePreview(slotIdx) {{
  const slot = OPEN_REPORTS[slotIdx];
  if (!slot) return;
  slot.inlinePreview = null;
  renderActiveReportView(slotIdx);
}}

function renderPreviewHtmlBlock(prevData) {{
  if (prevData.mode === "csv") {{
    const th = (prevData.headers || []).map(h => `<th>${{esc(h)}}</th>`).join("");
    const tr = (prevData.rows || []).map(r => "<tr>" + r.map(c => `<td>${{esc(c)}}</td>`).join("") + "</tr>").join("");
    return `<p style="color:var(--muted)">Encodage : ${{esc(prevData.encoding)}} · Séparateur : <code>${{esc(prevData.delimiter)}}</code>${{prevData.truncated ? " · Aperçu limité aux 300 premières lignes" : ""}}</p>
            <div style="overflow-x:auto"><table><thead><tr>${{th}}</tr></thead><tbody>${{tr}}</tbody></table></div>`;
  }}
  if (prevData.mode === "dmesg") {{
    return `<p style="color:var(--muted)">${{prevData.error_count}} erreur(s) détectée(s) · <label><input type="checkbox" onchange="filterDmesgBlock(this)"> Afficher seulement les erreurs</label></p>
            <pre class="logbox">${{prevData.lines.map(l => l.is_err ? `<span class="log-err">${{esc(l.text)}}</span>` : `<span class="log-ok">${{esc(l.text)}}</span>`).join("\\n")}}</pre>`;
  }}
  return `<pre class="logbox">${{esc(prevData.text || "")}}</pre>`;
}}

function filterDmesgBlock(chk) {{
  const box = chk.closest(".card").querySelector("pre.logbox");
  if (!box) return;
  box.querySelectorAll(".log-ok").forEach(el => el.style.display = chk.checked ? "none" : "inline");
}}

function renderActiveReportView(slotIdx) {{
  const slot = OPEN_REPORTS[slotIdx];
  if (!slot) return;
  const det = slot.data || {{}};
  const r = det.report || {{}};
  const p = det.payload || {{}};
  const rfiles = det.files || [];
  const sub = slot.subtab || "files";
  const dt = reportDisplayDate(r);

  // 1) Sous-vue : Fichiers strictement liés à CE rapport unique
  const filesRows = rfiles.map(f => {{
    const isHtml = (f.kind === "report_html" || f.ext === ".html" || f.ext === ".htm");
    const isPdf = (f.kind === "report_pdf" || f.ext === ".pdf");
    const errNote = (f.kind === "dmesg" && f.dmesg_error_count > 0)
      ? ` <span class="pill p-err">${{f.dmesg_error_count}} erreur(s)</span>` : "";
    const actions = [];
    if (isHtml || isPdf) {{
      actions.push(`<button class="btn-accent" onclick="previewInReport(${{slotIdx}}, ${{escJs(f.rel_path)}}, '${{isHtml ? "embed_html" : "embed_pdf"}}')">👁️ Voir ici</button>`);
      actions.push(`<a class="btn" target="_blank" href="/api/file?path=${{encodeURIComponent(f.rel_path)}}">↗ Nouvel onglet</a>`);
    }} else {{
      actions.push(`<button class="btn-accent" onclick="previewInReport(${{slotIdx}}, ${{escJs(f.rel_path)}}, 'api')">👁️ Aperçu ici</button>`);
    }}
    actions.push(`<a class="btn" download href="/api/file?path=${{encodeURIComponent(f.rel_path)}}">⬇ Télécharger</a>`);
    return `<tr>
      <td><b>${{esc(f.file_name)}}</b>${{errNote}}</td>
      <td style="color:var(--muted)">${{esc(f.dir_rel_path)}}</td>
      <td><span class="pill p-info">${{esc(f.kind)}}</span></td>
      <td>${{fmtSize(f.size)}}</td>
      <td>${{fmtDate(f.mtime)}}</td>
      <td><div class="links">${{actions.join("")}}</div></td>
    </tr>`;
  }}).join("");

  let inlinePrevHtml = "";
  if (slot.inlinePreview) {{
    const ip = slot.inlinePreview;
    let content = "";
    if (ip.kind === "embed_html" || ip.kind === "embed_pdf") {{
      content = `<iframe class="doc-frame" src="/api/file?path=${{encodeURIComponent(ip.path)}}"></iframe>`;
    }} else {{
      content = renderPreviewHtmlBlock(ip.data);
    }}
    inlinePrevHtml = `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px">
          <h3 style="margin:0">Aperçu : ${{esc(ip.path)}}</h3>
          <div class="links">
            <a class="btn" target="_blank" href="/api/file?path=${{encodeURIComponent(ip.path)}}">↗ Ouvrir seul</a>
            <button onclick="closeReportInlinePreview(${{slotIdx}})">✕ Fermer l'aperçu</button>
          </div>
        </div>
        ${{content}}
      </div>`;
  }}

  const filesSubHtml = `
    <div class="card">
      <p style="margin:0 0 10px;color:var(--muted)">Fichiers isolés de ce rapport uniquement : <b>${{esc(r.file_name)}}</b> (${{rfiles.length}} fichier(s)).</p>
      <table>
        <thead><tr><th>Fichier</th><th>Dossier</th><th>Type</th><th>Taille</th><th>Modifié</th><th>Actions</th></tr></thead>
        <tbody>${{filesRows || '<tr><td colspan="6">Aucun fichier associé à ce rapport.</td></tr>'}}</tbody>
      </table>
    </div>
    ${{inlinePrevHtml}}`;

  // 2) Sous-vue : Verdict, Thermique & Graphiques
  const alerts = JSON.parse(r.alerts_summary || "[]");
  const telGpus = (p.telemetry_summary || {{}}).gpus || [];
  const alertHtml = alerts.length
    ? alerts.map(a => `<div class="${{a.level === "fail" || a.level === "critical" || a.level === "error" ? "p-err" : "p-warn"}}" style="margin:4px 0">
        • [${{esc(a.source)}}] <b>${{esc(a.label)}}</b> ${{a.detail ? "— " + esc(a.detail) : ""}}</div>`).join("")
    : '<div class="p-ok">Aucune alerte relevée.</div>';
  const gpuHtml = telGpus.length
    ? `<table><thead><tr><th>GPU</th><th>Cœur max</th><th>Hotspot max</th><th>VRAM max</th><th>ΔT moy</th><th>Puissance max</th><th>Fréq min</th><th>Throttling</th></tr></thead><tbody>`
      + telGpus.map(g => `<tr>
          <td>${{esc(g.label || "GPU " + g.gpu_index)}}</td>
          <td>${{g.temp_core_max_c ?? "—"}} °C</td>
          <td>${{g.temp_hotspot_max_c ?? "—"}} °C</td>
          <td>${{g.temp_vram_max_c ?? "—"}} °C</td>
          <td>${{g.delta_hotspot_moy_c ?? "—"}} °C</td>
          <td>${{g.power_max_w ?? "—"}} W</td>
          <td>${{g.freq_min_mhz ?? "—"}} MHz</td>
          <td>${{g.throttle_detected ? '<span class="p-warn">Oui (' + (g.throttle_samples || 0) + ')</span>' : '<span class="p-ok">Non</span>'}}</td>
        </tr>`).join("") + "</tbody></table>"
    : '<p style="color:var(--muted)">Aucune synthèse télémétrique GPU.</p>';
  const benchHtml = (det.benchmarks || []).map(b => {{
    const stCls = b.status === "ok" ? "p-ok" : (b.status === "stopped" || b.status === "skipped") ? "p-warn" : "p-err";
    return `<tr>
      <td><b>${{esc(b.bench_name)}}</b><br><small style="color:var(--muted)">${{esc(b.category)}}</small></td>
      <td><span class="pill ${{stCls}}">${{esc(b.status)}}</span></td>
      <td>${{b.score != null ? esc(b.score + " " + (b.unit || "")) : "—"}}</td>
      <td>${{b.duration_s != null ? b.duration_s.toFixed(1) + " s" : "—"}}</td>
      <td>${{b.fault_count ? '<span class="p-err">' + b.fault_count + '</span>' : '0'}}</td>
      <td><small style="font-family:Consolas,monospace">${{esc(b.command || b.notes || "—")}}</small></td>
    </tr>`;
  }}).join("");
  const chartCard = (typeof Chart !== "undefined")
    ? `<div class="card"><h3>Courbes complètes (JSON source)</h3>
        <div class="toolbar"><select id="chartBenchSelect" onchange="drawDetailChart()"></select></div>
        <div class="chart-box"><canvas id="detailCanvas"></canvas></div></div>`
    : "";
  const reportSubHtml = `
    <div class="grid-2">
      <div class="card"><h3>Alertes &amp; Verdict</h3>${{alertHtml}}</div>
      <div class="card"><h3>Synthèse thermique &amp; GPU</h3>${{gpuHtml}}</div>
    </div>
    ${{chartCard}}
    <div class="card">
      <h3>Tests exécutés (${{(det.benchmarks || []).length}})</h3>
      <table><thead><tr><th>Test</th><th>Statut</th><th>Score</th><th>Durée</th><th>Erreurs</th><th>Commande / Notes</th></tr></thead>
      <tbody>${{benchHtml || '<tr><td colspan="6">Aucun test dans ce rapport.</td></tr>'}}</tbody></table>
    </div>`;

  // 3) Sous-vue : Journal dmesg lié
  const dmesgSubHtml = (det.dmesg && det.dmesg.length)
    ? `<div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
          <h3 style="margin:0">Journal noyau (${{esc(r.dmesg_rel_path || "dmesg")}})</h3>
          <label><input type="checkbox" onchange="filterDmesgBlock(this)"> Afficher seulement les erreurs</label>
        </div>
        <pre class="logbox">${{det.dmesg.map(l => l.is_err ? `<span class="log-err">${{esc(l.text)}}</span>` : `<span class="log-ok">${{esc(l.text)}}</span>`).join("\\n")}}</pre>
      </div>`
    : `<div class="card"><p style="color:var(--muted)">Aucun fichier dmesg lié à ce rapport.</p></div>`;

  const activeSubHtml = sub === "report" ? reportSubHtml : sub === "dmesg" ? dmesgSubHtml : filesSubHtml;

  document.getElementById("view-report").innerHTML = `
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <button onclick="switchTab('reports')">← Retour aux rapports</button>
          <div>
            <h2 style="margin:0">🖥️ ${{esc(r.system_name || r.file_name)}} ${{verdictBadge(r.verdict_status, r.verdict_label)}}</h2>
            <p style="margin:4px 0 0;color:var(--muted)">
              Date : <b>${{esc(dt)}}</b> · Dossier : <b>${{esc(r.dir_rel_path)}}</b> ·
              Modèle : <b>${{esc(r.model || "—")}}</b>${{r.board_product ? ` · CM : <b>${{esc(r.board_product)}}</b>` : ""}} ·
              N° série : <b>${{esc(r.serial || "—")}}</b>${{r.chassis_serial ? ` · S/N châssis : <b>${{esc(r.chassis_serial)}}</b>` : ""}}${{r.board_serial ? ` · S/N CM : <b>${{esc(r.board_serial)}}</b>` : ""}} ·
              Client : <b>${{esc(r.client || "—")}}</b> · CPU : <b>${{esc(r.cpu_model || "—")}}</b> · RAM : <b>${{r.ram_total_gb ?? "—"}} Go</b>${{r.chassis_cover ? ` · Capot : <b>${{esc(r.chassis_cover)}}</b>` : ""}}
            </p>
            ${{r.hw_changes ? `<p style="margin:5px 0 0;color:var(--text);font-size:12px">🔧 Modifications physiques : <b>${{esc(r.hw_changes)}}</b></p>` : ""}}
            ${{renderViewerSingleConclusion(p, r.system_name || r.file_name)}}
          </div>
        </div>
        <div class="links">
          <button title="Ajouter ce rapport au comparateur de courbes" onclick="addReportToCompare(${{r.id}}, true)">📈 Comparer</button>
          ${{r.html_rel_path ? `<a class="btn btn-accent" target="_blank" href="/api/file?path=${{encodeURIComponent(r.html_rel_path)}}">↗ HTML</a>` : ""}}
          ${{r.pdf_rel_path ? `<a class="btn" target="_blank" href="/api/file?path=${{encodeURIComponent(r.pdf_rel_path)}}">↗ PDF</a>` : ""}}
          <button onclick="closeReportTab(${{slotIdx}})">✕ Fermer l'onglet</button>
        </div>
      </div>
    </div>

    <div class="subtabs">
      <button class="subtab ${{sub === "files" ? "active" : ""}}" onclick="setReportSubtab(${{slotIdx}}, 'files')">📂 Fichiers de ce rapport (${{rfiles.length}})</button>
      <button class="subtab ${{sub === "report" ? "active" : ""}}" onclick="setReportSubtab(${{slotIdx}}, 'report')">📊 Verdict, Thermique &amp; Graphiques</button>
      <button class="subtab ${{sub === "dmesg" ? "active" : ""}}" onclick="setReportSubtab(${{slotIdx}}, 'dmesg')">📜 Journal dmesg (${{(det.dmesg || []).length}} l.)</button>
    </div>

    ${{activeSubHtml}}
  `;

  window._DETAIL_PAYLOAD = p;
  if (sub === "report" && typeof Chart !== "undefined") populateChartChoices(p);
}}

function renderFiles() {{
  const kind = document.getElementById("kindFilter").value;
  const rFilter = document.getElementById("reportFilter").value;
  let rows = (STATE.files || []).filter(f => (!kind || f.kind === kind) && (!rFilter || String(f.report_id || "") === rFilter));

  const fcol = FILE_SORT.col;
  const mul = FILE_SORT.dir === "asc" ? 1 : -1;
  const cmpStr = (a, b) => String(a || "").localeCompare(String(b || ""), "fr", {{ numeric: true, sensitivity: "base" }});
  rows.sort((a, b) => {{
    let d = 0;
    if (fcol === "report") d = cmpStr(a.report_name, b.report_name);
    else if (fcol === "name") d = cmpStr(a.file_name, b.file_name);
    else if (fcol === "dir") d = cmpStr(a.dir_rel_path, b.dir_rel_path);
    else if (fcol === "kind") d = cmpStr(a.kind, b.kind);
    else if (fcol === "size") d = Number(a.size || 0) - Number(b.size || 0);
    else d = Number(a.mtime || 0) - Number(b.mtime || 0);
    if (d === 0) d = cmpStr(a.file_name, b.file_name);
    return d * mul;
  }});
  for (const k of ["report", "name", "dir", "kind", "size", "mtime"]) {{
    const el = document.getElementById("fs-" + k);
    if (el) el.textContent = (k === fcol) ? (FILE_SORT.dir === "asc" ? "▲" : "▼") : "";
  }}

  document.getElementById("filesCount").textContent = `${{rows.length}} fichier(s)`;
  const tb = document.getElementById("filesTbody");
  tb.innerHTML = rows.map(f => {{
    const directOpen = (f.kind === "report_html" || f.kind === "report_pdf" || f.ext === ".html" || f.ext === ".pdf");
    const errNote = (f.kind === "dmesg" && f.dmesg_error_count > 0)
      ? ` <span class="pill p-err">${{f.dmesg_error_count}} erreur(s)</span>` : "";
    const repBtn = f.report_id
      ? `<button class="mach-link" onclick="openReportTab(${{f.report_id}})">${{esc(f.report_name || ("Rapport #" + f.report_id))}}</button><br><small style="color:var(--muted)">${{esc((f.report_exported_at || "").slice(0, 16).replace("T", " "))}}</small>`
      : '<span style="color:var(--muted)">Global / Lot</span>';
    const actions = [];
    if (directOpen) {{
      actions.push(`<a class="btn btn-accent" target="_blank" href="/api/file?path=${{encodeURIComponent(f.rel_path)}}">Ouvrir dans le navigateur</a>`);
    }} else {{
      actions.push(`<button onclick="previewFile(${{escJs(f.rel_path)}})">Aperçu</button>`);
    }}
    actions.push(`<a class="btn" download href="/api/file?path=${{encodeURIComponent(f.rel_path)}}">Télécharger</a>`);
    return `<tr>
      <td>${{repBtn}}</td>
      <td><b>${{esc(f.file_name)}}</b>${{errNote}}</td>
      <td><button class="folder-pill" onclick="selectFolder(${{escJs(f.dir_rel_path || '.')}})">📁 ${{esc(folderDisplayLabel(f.dir_rel_path))}}</button></td>
      <td><span class="pill p-info">${{esc(f.kind)}}</span></td>
      <td>${{fmtSize(f.size)}}</td>
      <td>${{fmtDate(f.mtime)}}</td>
      <td><div class="links">${{actions.join("")}}</div></td>
    </tr>`;
  }}).join("");
}}

const CMP_GROUPS = {{
  all: {{ label: "Toutes", unit: "" }},
  temp: {{ label: "Température", unit: "°C" }},
  power: {{ label: "Puissance", unit: "W" }},
  freq: {{ label: "Fréquence", unit: "MHz" }},
  load: {{ label: "Charge", unit: "%" }},
  throughput: {{ label: "Débit / IOPS", unit: "MiB/s" }},
  latency: {{ label: "Latence", unit: "ms" }},
  network: {{ label: "Réseau", unit: "Mbps" }},
  ram: {{ label: "RAM / VRAM", unit: "Go" }},
  fan: {{ label: "Ventilateurs", unit: "RPM" }},
  voltage: {{ label: "Tension", unit: "V" }},
  errors: {{ label: "Erreurs", unit: "err." }},
  other: {{ label: "Autres", unit: "" }},
}};

function classifyViewerSeries(key, unitHint) {{
  const k = String(key || "").toLowerCase();
  const u = String(unitHint || "").trim();
  if (/delta_hotspot|(^|_)temp($|_|\\d|erature)|temperature|hotspot/.test(k) || u === "°C") return {{ group: "temp", unit: u || "°C" }};
  if (/(^|_)power($|_|\\d)|watt|puissance|pin|pout/.test(k) || u === "W") return {{ group: "power", unit: u || "W" }};
  if (/freq|clock|mhz/.test(k) || u === "MHz") return {{ group: "freq", unit: u || "MHz" }};
  if (/cpu_pct|util($|_)|eu_active|eu_stall|charge/.test(k) || u === "%") return {{ group: "load", unit: u || "%" }};
  if (/fan\\d*_rpm/.test(k) || u === "RPM") return {{ group: "fan", unit: u || "RPM" }};
  if (/voltage/.test(k) || u === "V") return {{ group: "voltage", unit: u || "V" }};
  if (/net_mbps|iperf|bitrate|mbps|jitter|retrans/.test(k) || u === "Mbps") return {{ group: "network", unit: u || "Mbps" }};
  if (/iops/.test(k) || u === "IOPS") return {{ group: "throughput", unit: u || "IOPS" }};
  if (/(^|_)lat|clat|slat|await|_ms$/.test(k) || u === "ms") return {{ group: "latency", unit: u || "ms" }};
  if (/mib|mb_s|mo_s|go_s|gb_s|bandwidth|throughput|read|write|lecture|ecriture/.test(k) || /\\/s$/i.test(u)) {{
    if (/mem_used|memory_used/.test(k)) return {{ group: "ram", unit: u || "MiB" }};
    return {{ group: "throughput", unit: u || "MiB/s" }};
  }}
  if (/ram_|mem_used|memory_used/.test(k)) return {{ group: "ram", unit: u || (/mib/i.test(k) ? "MiB" : "Go") }};
  if (/error|erreur|ecc|ras_|throttle/.test(k)) return {{ group: "errors", unit: u || "err." }};
  return {{ group: "other", unit: u || "" }};
}}

function niceViewerSeriesLabel(rawKey, res, payload) {{
  const m = (res && res.metrics) || {{}};
  const customMap = (m.series_labels && typeof m.series_labels === "object") ? m.series_labels : {{}};
  const kNoPrefix = String(rawKey || "").replace(/^series\\./, "");
  if (customMap[kNoPrefix]) return String(customMap[kNoPrefix]);
  if (customMap[rawKey]) return String(customMap[rawKey]);

  const staticMap = {{
    ram_used_gb: "RAM utilisée (Go)", series_ram_used_gb: "RAM utilisée (Go)",
    ram_temp: "RAM — température (DIMM max)", series_ram_temp: "RAM — température (DIMM max)",
    ram_power: "RAM — puissance", series_ram_power: "RAM — puissance",
    net_mbps: "Réseau — débit (Mbps)",
  }};
  if (staticMap[kNoPrefix]) return staticMap[kNoPrefix];

  const cat = String((res && res.category) || "").toLowerCase();
  const isCpuOrRam = /cpu|ram|stress/.test(cat) && !/gpu/.test(cat);
  if (isCpuOrRam) {{
    const cpuStatic = {{
      temp: "CPU0 — température", series_temp: "CPU0 — température",
      power: "CPU0 — puissance", series_power: "CPU0 — puissance",
      freq: "CPU0 — fréquence", series_freq: "CPU0 — fréquence",
      cpu_pct: "CPU0 — charge", series_cpu_pct: "CPU0 — charge",
    }};
    if (cpuStatic[kNoPrefix]) return cpuStatic[kNoPrefix];
  }}

  const mg = kNoPrefix.match(/^gpu(\\d+)_(.+)$/i);
  if (mg) {{
    const gi = mg[1];
    const sub = mg[2].toLowerCase();
    const gMap = {{
      temp: "Cœur", temp_c: "Cœur", temp_hotspot: "Hotspot", hotspot: "Hotspot",
      temp_vram: "VRAM", vram: "VRAM", power: "Puissance", voltage_v: "Tension (V)",
      freq_graphics: "Fréq. GPU", freq_memory: "Fréq. VRAM", freq_request: "Fréq. demandée",
      util: "Charge GPU (%)", mem_util: "VRAM utilisée (%)", mem_used_mib: "VRAM utilisée (MiB)",
      fan_rpm: "Ventilateur 1 (RPM)", fan2_rpm: "Ventilateur 2 (RPM)",
    }};
    return `GPU ${{gi}} — ${{gMap[sub] || sub.replace(/_/g, " ")}}`;
  }}

  const msoc = kNoPrefix.match(/^(?:series_)?(temp|freq|power|cpu_pct)_s(\\d+)$/i);
  if (msoc) {{
    const kindMap = {{ temp: "température", freq: "fréquence", power: "puissance", cpu_pct: "charge" }};
    return `CPU${{msoc[2]}} — ${{kindMap[msoc[1].toLowerCase()] || msoc[1]}}`;
  }}

  const mcpu = kNoPrefix.match(/^cpu(\\d+)_(temp|freq|power|cpu_pct)/i);
  if (mcpu) {{
    const kindMap = {{ temp: "température", freq: "fréquence", power: "puissance", cpu_pct: "charge" }};
    return `CPU${{mcpu[1]}} — ${{kindMap[mcpu[2].toLowerCase()] || mcpu[2]}}`;
  }}

  const paths = String(m.path || "").split(",").map(s => s.trim()).filter(Boolean);
  const mssd = kNoPrefix.match(/^ssd(\\d+)_(temp|power)$/i);
  if (mssd) {{
    const dev = (paths[+mssd[1]] || "").replace(/^\\/dev\\//, "") || ("Disque " + mssd[1]);
    return `${{dev}} — ${{mssd[2].toLowerCase() === "power" ? "Puissance" : "Température"}}`;
  }}
  if (/^(series_)?(disk_)?(temp|power)$/i.test(kNoPrefix) && (/stock|fio|ssd|hdd/.test(cat))) {{
    const dev = paths.length === 1 ? paths[0].replace(/^\\/dev\\//, "") : "Disque";
    return `${{dev}} — ${{/power/i.test(kNoPrefix) ? "Puissance" : "Température"}}`;
  }}
  return kNoPrefix.replace(/^series_/, "").replace(/_/g, " ");
}}

function extractPayloadTests(payload) {{
  if (!payload || typeof payload !== "object") return [];
  const tests = [];

  // 1) Séquence complète (capteurs continus)
  const seq = payload.sequence_series;
  if (seq && Array.isArray(seq.channels) && seq.channels.length) {{
    const tRaw = Array.isArray(seq.t) ? seq.t : [];
    const maxLen = Math.max(tRaw.length, ...seq.channels.map(c => (c.v || c.values || []).length), 0);
    const tArr = tRaw.length >= 2 ? tRaw.map(Number) : Array.from({{ length: maxLen }}, (_, i) => i);
    const curves = [];
    seq.channels.forEach((c, ci) => {{
      const vals = c.v || c.values || [];
      if (!Array.isArray(vals) || vals.length < 2) return;
      const numVals = vals.map(v => (v == null || v === "" || !Number.isFinite(+v)) ? null : +v);
      if (!numVals.some(v => v != null)) return;
      const cls = classifyViewerSeries(c.key || c.label || "", c.unit || "");
      curves.push({{
        key: "seq:" + String(c.key || ci),
        label: String(c.label || c.key || ("Canal " + (ci + 1))),
        unit: String(c.unit || cls.unit || ""),
        group: cls.group,
        t: tArr.slice(0, numVals.length),
        y: numVals,
      }});
    }});
    if (curves.length) {{
      tests.push({{ key: "seq", label: "📈 Séquence complète (capteurs)", status: "ok", duration_s: tArr.length ? tArr[tArr.length - 1] : null, curves }});
    }}
  }}

  // 2) Chaque résultat individuel de payload.results
  (payload.results || []).forEach((res, idx) => {{
    if (!res || typeof res !== "object") return;
    const m = (res.metrics && typeof res.metrics === "object") ? res.metrics : {{}};
    const nested = (m.series && typeof m.series === "object") ? m.series : {{}};
    const nKeys = Object.keys(nested);
    const nestedHasGpu = nKeys.some(k => /^gpu\\d+_/i.test(k));
    const nestedHasDiskTemp = nKeys.some(k => /^ssd\\d+_temp$/i.test(k));
    const nestedHasDiskPower = nKeys.some(k => /^ssd\\d+_power$/i.test(k));

    let tRaw = nested.t || m.series_t || m.t || m.time || m.secs || [];
    const candidateArrays = [];
    const seenKeys = new Set();

    const pushCandidate = (k, arr, prefix) => {{
      if (["t", "series_t", "time", "secs"].includes(k)) return;
      if (!Array.isArray(arr) || arr.length < 2) return;
      if (nestedHasGpu && /^(series_)?(temp|power|freq_graphics|freq_memory)$/i.test(k)) return;
      if (prefix === "series." && k === "disk_temp" && nestedHasDiskTemp) return;
      if (prefix === "series." && k === "disk_power" && nestedHasDiskPower) return;
      const numVals = arr.map(v => (v == null || v === "" || !Number.isFinite(+v)) ? null : +v);
      if (!numVals.some(v => v != null)) return;
      const fullKey = prefix + k;
      if (seenKeys.has(fullKey) || seenKeys.has(k.replace(/^series_/, ""))) return;
      seenKeys.add(fullKey);
      seenKeys.add(k.replace(/^series_/, ""));
      candidateArrays.push({{ key: fullKey, rawKey: k, values: numVals }});
    }};

    for (const [k, v] of Object.entries(nested)) pushCandidate(k, v, "series.");
    for (const [k, v] of Object.entries(m)) {{
      if (k !== "series") pushCandidate(k, v, "");
    }}
    if (!candidateArrays.length) return;

    const maxLen = Math.max(Array.isArray(tRaw) ? tRaw.length : 0, ...candidateArrays.map(c => c.values.length), 0);
    const tArr = (Array.isArray(tRaw) && tRaw.length >= 2)
      ? tRaw.map(Number)
      : Array.from({{ length: maxLen }}, (_, i) => i);

    const curves = candidateArrays.map(c => {{
      const cls = classifyViewerSeries(c.rawKey, "");
      return {{
        key: c.key,
        label: niceViewerSeriesLabel(c.key, res, payload),
        unit: cls.unit,
        group: cls.group,
        t: tArr.slice(0, c.values.length),
        y: c.values,
      }};
    }});
    tests.push({{
      key: "res:" + idx,
      label: `${{idx + 1}} — ${{res.name || ("Test #" + (idx + 1))}}`,
      status: res.status || "ok",
      duration_s: res.duration_s ?? (tArr.length ? tArr[tArr.length - 1] : null),
      curves,
    }});
  }});

  return tests;
}}

function populateChartChoices(p) {{
  const sel = document.getElementById("chartBenchSelect");
  if (!sel) return;
  const opts = extractPayloadTests(p);
  if (!opts.length) {{
    sel.innerHTML = "<option value=''>Aucune série temporelle dans ce JSON</option>";
    return;
  }}
  window._CHART_OPTS = opts;
  sel.innerHTML = opts.map((o, i) => `<option value="${{i}}">${{esc(o.label)}} (${{o.curves.length}} courbes)</option>`).join("");
  drawDetailChart();
}}

function drawDetailChart() {{
  const sel = document.getElementById("chartBenchSelect");
  if (!sel || !window._CHART_OPTS || sel.value === "") return;
  const item = window._CHART_OPTS[Number(sel.value)];
  const ctx = document.getElementById("detailCanvas");
  if (!ctx || !item) return;
  if (CURRENT_CHART) CURRENT_CHART.destroy();

  const datasets = item.curves.slice(0, 16).map((c, i) => ({{
    label: c.unit ? `${{c.label}} (${{c.unit}})` : c.label,
    data: c.t.slice(0, c.y.length).map((x, j) => ({{ x: +x, y: c.y[j] }})),
    borderColor: CMP_PALETTE[i % CMP_PALETTE.length],
    borderWidth: 1.8, pointRadius: 0, tension: 0.15, spanGaps: true,
  }}));

  CURRENT_CHART = new Chart(ctx, {{
    type: "line",
    data: {{ datasets }},
    options: {{
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: {{ mode: "nearest", intersect: false }},
      plugins: {{
        legend: {{ labels: {{ color: "#9ca3af" }} }},
        zoom: {{
          pan: {{ enabled: true, mode: "x", modifierKey: "shift" }},
          zoom: {{ drag: {{ enabled: true, threshold: 5 }}, wheel: {{ enabled: true, modifierKey: "ctrl" }}, mode: "x" }}
        }}
      }},
      scales: {{
        x: {{ type: "linear", title: {{ display: true, text: "Temps (s)", color: "#9ca3af" }}, ticks: {{ color: "#9ca3af", maxTicksLimit: 12 }} }},
        y: {{ ticks: {{ color: "#9ca3af" }} }}
      }}
    }}
  }});
  ctx.ondblclick = () => {{ if (CURRENT_CHART && typeof CURRENT_CHART.resetZoom === "function") CURRENT_CHART.resetZoom(); }};
}}

/* ======================== COMPARATEUR MULTI-FICHIERS ======================== */

function updateCompareBadge() {{
  const b = document.getElementById("compareCountBadge");
  if (b) b.textContent = String(COMPARE_CURVES.length || COMPARE_SOURCES.length || 0);
}}

let _CMP_TOAST_TIMER = null;
function showCompareToast(msg) {{
  const box = document.getElementById("cmpToast");
  if (!box) return;
  box.innerHTML = `<span>${{esc(msg)}}</span>
    <button class="btn-accent" onclick="switchTab('compare'); document.getElementById('cmpToast').classList.add('hidden')">Ouvrir Comparateur</button>
    <button onclick="document.getElementById('cmpToast').classList.add('hidden')">✕</button>`;
  box.classList.remove("hidden");
  clearTimeout(_CMP_TOAST_TIMER);
  _CMP_TOAST_TIMER = setTimeout(() => box.classList.add("hidden"), 4500);
}}

function _extractSourceSummaryFromPayload(payload, reportMeta) {{
  const r = reportMeta || {{}};
  const meta = (payload && payload.metadata) || {{}};
  const sys = (payload && payload.system) || {{}};
  const verd = (payload && payload.verdict) || {{}};
  const telGpus = ((payload && payload.telemetry_summary) || {{}}).gpus || [];
  let throttle = Boolean(r.throttle_detected || telGpus.some(g => g && g.throttle_detected));
  let critFaults = r.critical_faults_count != null ? Number(r.critical_faults_count || 0) : null;
  if (Array.isArray(payload && payload.results)) {{
    let countedCrit = 0;
    payload.results.forEach(res => {{
      const m = (res && res.metrics) || {{}};
      if (m.throttle_detected) throttle = true;
      (m.hardware_events || []).forEach(ev => {{
        if (ev && ev.severity === "critical") countedCrit += 1;
      }});
    }});
    if (critFaults == null) critFaults = countedCrit;
  }}
  if (critFaults == null) critFaults = 0;
  const sysName = r.system_name || meta.system_name || sys.name || "Rapport";
  const dt = (r.exported_at || payload.exported_at || "").slice(0, 16).replace("T", " ");
  return {{
    systemName: sysName,
    serial: r.serial || meta.serial || "",
    dirPath: r.dir_rel_path || "",
    fileName: r.file_name || "",
    exportedAt: dt,
    verdictStatus: r.verdict_status || verd.status || "NON_EVALUE",
    verdictLabel: r.verdict_label || verd.label || "Non évalué",
    throttleDetected: throttle,
    criticalFaults: critFaults,
  }};
}}

function addCompareSourceFromPayload(payload, reportMeta, customLabel, openAfter = false) {{
  const tests = extractPayloadTests(payload);
  if (!tests.length) {{
    showCompareToast("Aucune courbe temporelle exploitable dans ce fichier.");
    return null;
  }}
  const info = _extractSourceSummaryFromPayload(payload, reportMeta);
  const uid = "S" + (COMPARE_UID_SEQ++);
  const defaultName = customLabel || `${{info.systemName}}${{info.exportedAt ? " · " + info.exportedAt.slice(5, 16) : ""}}`;
  const color = CMP_PALETTE[(COMPARE_SOURCES.length) % CMP_PALETTE.length];
  const src = {{
    uid,
    reportId: reportMeta ? Number(reportMeta.id || 0) : 0,
    color,
    label: defaultName,
    customName: defaultName,
    sourceInfo: info,
    payload,
    tests,
    selectedTestKey: tests[0].key,
    metricFilter: "all",
  }};
  COMPARE_SOURCES.push(src);
  updateCompareBadge();
  renderReports();
  if (openAfter) {{
    switchTab("compare");
  }} else if (ACTIVE_TAB === "compare") {{
    renderCompareView();
  }} else {{
    showCompareToast(`${{defaultName}} ajouté (${{tests.length}} test(s) avec courbes)`);
  }}
  return src;
}}

async function addReportToCompare(reportId, openAfter = false) {{
  const rid = Number(reportId);
  if (!rid) return;
  let det = null;
  const openSlot = OPEN_REPORTS.find(s => s.id === rid);
  if (openSlot && openSlot.data) {{
    det = openSlot.data;
  }} else {{
    const resp = await fetch(`/api/report/${{rid}}`);
    if (!resp.ok) return;
    det = await resp.json();
  }}
  if (!det || !det.payload) {{
    showCompareToast("Impossible de lire les séries JSON de ce rapport.");
    return;
  }}
  addCompareSourceFromPayload(det.payload, det.report, null, openAfter);
}}

async function addSelectedIndexedReportToCompare() {{
  const sel = document.getElementById("cmpReportPicker");
  if (!sel || !sel.value) return;
  await addReportToCompare(Number(sel.value), false);
}}

function duplicateCompareSource(uid) {{
  const src = COMPARE_SOURCES.find(s => s.uid === uid);
  if (!src) return;
  const nextTest = src.tests.find(t => t.key !== src.selectedTestKey) || src.tests[0];
  const clone = addCompareSourceFromPayload(src.payload, {{
    id: src.reportId,
    system_name: src.sourceInfo.systemName,
    serial: src.sourceInfo.serial,
    dir_rel_path: src.sourceInfo.dirPath,
    file_name: src.sourceInfo.fileName,
    exported_at: src.sourceInfo.exportedAt,
    verdict_status: src.sourceInfo.verdictStatus,
    verdict_label: src.sourceInfo.verdictLabel,
    throttle_detected: src.sourceInfo.throttleDetected ? 1 : 0,
    critical_faults_count: src.sourceInfo.criticalFaults,
  }}, `${{src.customName}} (copie)`);
  if (clone && nextTest) {{
    clone.selectedTestKey = nextTest.key;
    renderCompareView();
  }}
}}

async function parseBenchSuiteInputFile(file) {{
  const text = await file.text();
  const low = file.name.toLowerCase();
  if (low.endsWith(".html") || low.endsWith(".htm") || text.trimStart().startsWith("<")) {{
    const doc = new DOMParser().parseFromString(text, "text/html");
    const el = doc.getElementById("payload");
    if (!el || !el.textContent) throw new Error(`Payload BenchSuite introuvable dans ${{file.name}}`);
    return JSON.parse(el.textContent);
  }}
  return JSON.parse(text);
}}

async function importExternalCompareFiles(fileList) {{
  const files = Array.from(fileList || []);
  if (!files.length) return;
  let added = 0;
  for (const f of files) {{
    try {{
      const payload = await parseBenchSuiteInputFile(f);
      const res = addCompareSourceFromPayload(payload, {{ file_name: f.name }}, f.name.replace(/\\.(json|html?)$/i, ""), false);
      if (res) added += 1;
    }} catch (err) {{
      alert(`Erreur lecture ${{f.name}} : ${{err.message || err}}`);
    }}
  }}
  if (added && ACTIVE_TAB === "compare") renderCompareView();
}}

function removeCompareSource(uid) {{
  COMPARE_SOURCES = COMPARE_SOURCES.filter(s => s.uid !== uid);
  COMPARE_CURVES = COMPARE_CURVES.filter(c => c.sourceUid !== uid);
  updateCompareBadge();
  renderReports();
  renderCompareView();
}}

function clearCompareAll() {{
  COMPARE_SOURCES = [];
  COMPARE_CURVES = [];
  COMPARE_OPT.xMin = null;
  COMPARE_OPT.xMax = null;
  updateCompareBadge();
  renderReports();
  renderCompareView();
}}

function setCompareSourceName(uid, val) {{
  const src = COMPARE_SOURCES.find(s => s.uid === uid);
  if (!src) return;
  const oldPrefix = src.customName + " · ";
  src.customName = String(val || "").trim() || src.label;
  COMPARE_CURVES.forEach(c => {{
    if (c.sourceUid === uid && c.label.startsWith(oldPrefix)) {{
      c.label = src.customName + " · " + c.label.slice(oldPrefix.length);
    }}
  }});
  drawCompareChart();
  renderCompareActiveRows();
  renderCompareSummary();
  renderCompareConclusionPanel();
}}

function setCompareSourceTest(uid, testKey) {{
  const src = COMPARE_SOURCES.find(s => s.uid === uid);
  if (!src) return;
  src.selectedTestKey = testKey;
  renderCompareView();
}}

function setCompareSourceMetricFilter(uid, grp) {{
  const src = COMPARE_SOURCES.find(s => s.uid === uid);
  if (!src) return;
  src.metricFilter = grp || "all";
  renderCompareView();
}}

function _suggestAxisForCurve(curveUnit) {{
  if (!COMPARE_CURVES.length) return "y";
  const y1Curve = COMPARE_CURVES.find(c => c.axis === "y");
  if (!y1Curve) return "y";
  const u1 = String(y1Curve.unit || "").trim();
  const uNew = String(curveUnit || "").trim();
  if (!u1 || !uNew || u1 === uNew) return "y";
  return "y1";
}}

function toggleCompareCurve(uid, testKey, curveKey, checked) {{
  const src = COMPARE_SOURCES.find(s => s.uid === uid);
  if (!src) return;
  const test = src.tests.find(t => t.key === testKey);
  if (!test) return;
  const curve = test.curves.find(c => c.key === curveKey);
  if (!curve) return;

  const existingIdx = COMPARE_CURVES.findIndex(c => c.sourceUid === uid && c.testKey === testKey && c.curveKey === curveKey);
  if (checked && existingIdx === -1) {{
    const cid = "C" + (COMPARE_UID_SEQ++);
    const color = CMP_PALETTE[COMPARE_CURVES.length % CMP_PALETTE.length];
    COMPARE_CURVES.push({{
      cid,
      sourceUid: uid,
      testKey,
      curveKey,
      label: `${{src.customName}} · ${{curve.label}}`,
      unit: curve.unit || "",
      group: curve.group || "other",
      color,
      dash: "solid",
      axis: _suggestAxisForCurve(curve.unit),
      hidden: false,
    }});
  }} else if (!checked && existingIdx !== -1) {{
    COMPARE_CURVES.splice(existingIdx, 1);
  }}
  updateCompareBadge();
  renderCompareView();
}}

function checkAllCompareSourceCurves(uid, checkFlag) {{
  const src = COMPARE_SOURCES.find(s => s.uid === uid);
  if (!src) return;
  const test = src.tests.find(t => t.key === src.selectedTestKey) || src.tests[0];
  if (!test) return;
  const grp = src.metricFilter || "all";
  const targets = test.curves.filter(c => grp === "all" || c.group === grp);
  targets.forEach(c => {{
    const idx = COMPARE_CURVES.findIndex(x => x.sourceUid === uid && x.testKey === test.key && x.curveKey === c.key);
    if (checkFlag && idx === -1) {{
      COMPARE_CURVES.push({{
        cid: "C" + (COMPARE_UID_SEQ++),
        sourceUid: uid,
        testKey: test.key,
        curveKey: c.key,
        label: `${{src.customName}} · ${{c.label}}`,
        unit: c.unit || "",
        group: c.group || "other",
        color: CMP_PALETTE[COMPARE_CURVES.length % CMP_PALETTE.length],
        dash: "solid",
        axis: _suggestAxisForCurve(c.unit),
        hidden: false,
      }});
    }} else if (!checkFlag && idx !== -1) {{
      COMPARE_CURVES.splice(idx, 1);
    }}
  }});
  updateCompareBadge();
  renderCompareView();
}}

function updateCompareCurve(cid, field, val) {{
  const c = COMPARE_CURVES.find(x => x.cid === cid);
  if (!c) return;
  c[field] = val;
  drawCompareChart();
  renderCompareLegend();
  renderCompareSummary();
}}

function toggleCompareCurveVisibility(cid) {{
  const c = COMPARE_CURVES.find(x => x.cid === cid);
  if (!c) return;
  c.hidden = !c.hidden;
  drawCompareChart();
  renderCompareLegend();
  renderCompareActiveRows();
  renderCompareSummary();
}}

function isolateCompareCurve(cid) {{
  const othersHidden = COMPARE_CURVES.every(x => x.cid === cid || x.hidden);
  COMPARE_CURVES.forEach(x => {{ x.hidden = othersHidden ? false : (x.cid !== cid); }});
  drawCompareChart();
  renderCompareLegend();
  renderCompareActiveRows();
  renderCompareSummary();
}}

function removeCompareCurve(cid) {{
  COMPARE_CURVES = COMPARE_CURVES.filter(x => x.cid !== cid);
  updateCompareBadge();
  renderCompareView();
}}

function setCompareOpt(field, val) {{
  COMPARE_OPT[field] = val;
  if (field === "xMode") {{
    COMPARE_OPT.xMin = null;
    COMPARE_OPT.xMax = null;
  }}
  drawCompareChart();
  renderCompareSummary();
}}

function resetCompareZoom() {{
  COMPARE_OPT.xMin = null;
  COMPARE_OPT.xMax = null;
  if (COMPARE_CHART && typeof COMPARE_CHART.resetZoom === "function") COMPARE_CHART.resetZoom();
  const btn = document.getElementById("cmpResetZoomBtn");
  if (btn) btn.classList.add("hidden");
  renderCompareSummary();
}}

function _resolveCurveSeries(c) {{
  const src = COMPARE_SOURCES.find(s => s.uid === c.sourceUid);
  if (!src) return null;
  const test = src.tests.find(t => t.key === c.testKey);
  if (!test) return null;
  const curve = test.curves.find(k => k.key === c.curveKey);
  if (!curve) return null;
  return {{ src, test, curve }};
}}

function _buildPointsForCurve(curve, xMode) {{
  const t = curve.t || [];
  const y = curve.y || [];
  const n = Math.min(t.length, y.length);
  if (!n) return [];
  const t0 = Number(t[0] || 0);
  const tEnd = Number(t[n - 1] || t0);
  const span = tEnd - t0;
  const pts = [];
  for (let i = 0; i < n; i++) {{
    const yv = y[i];
    if (yv == null || !Number.isFinite(yv)) continue;
    let xv = Number(t[i]);
    if (xMode === "percent") {{
      xv = span > 0 ? ((xv - t0) / span) * 100 : (n > 1 ? (i / (n - 1)) * 100 : 0);
    }}
    pts.push({{ x: xv, y: yv }});
  }}
  return pts;
}}

function renderCompareView() {{
  const root = document.getElementById("view-compare");
  if (!root) return;

  const repOpts = (STATE.reports || []).map(r => {{
    const dt = reportDisplayDate(r);
    const dir = r.dir_rel_path && r.dir_rel_path !== "." ? `[${{r.dir_rel_path}}] ` : "";
    return `<option value="${{r.id}}">${{esc(dir)}}${{esc(r.system_name || r.file_name)}} — ${{esc(dt)}} (${{esc(r.serial || "sans S/N")}})</option>`;
  }}).join("");

  const sourcesHtml = COMPARE_SOURCES.length
    ? COMPARE_SOURCES.map(src => {{
        const test = src.tests.find(t => t.key === src.selectedTestKey) || src.tests[0];
        const groupsPresent = ["all", ...Array.from(new Set((test ? test.curves : []).map(c => c.group)))];
        const grp = groupsPresent.includes(src.metricFilter) ? src.metricFilter : "all";
        const visibleCurves = (test ? test.curves : []).filter(c => grp === "all" || c.group === grp);
        const info = src.sourceInfo || {{}};
        const badges = [verdictBadge(info.verdictStatus, info.verdictLabel)];
        if (info.throttleDetected) badges.push('<span class="pill p-warn">⚠ Throttling</span>');
        if (info.criticalFaults) badges.push(`<span class="pill p-err">✘ ${{info.criticalFaults}} panne(s)</span>`);
        if (info.serial) badges.push(`<span class="pill p-muted">S/N ${{esc(info.serial)}}</span>`);

        const testOpts = src.tests.map(t => `<option value="${{esc(t.key)}}" ${{t.key === test.key ? "selected" : ""}}>${{esc(t.label)}} (${{t.curves.length}})</option>`).join("");
        const grpOpts = groupsPresent.map(g => `<option value="${{g}}" ${{g === grp ? "selected" : ""}}>${{esc((CMP_GROUPS[g] || {{ label: g }}).label)}}</option>`).join("");
        const curveRows = visibleCurves.map(c => {{
          const checked = COMPARE_CURVES.some(x => x.sourceUid === src.uid && x.testKey === test.key && x.curveKey === c.key);
          const uTxt = c.unit ? ` (${{esc(c.unit)}})` : "";
          return `<div class="cmp-curve-opt">
            <label title="${{esc(c.label)}}">
              <input type="checkbox" ${{checked ? "checked" : ""}} onchange="toggleCompareCurve(${{escJs(src.uid)}}, ${{escJs(test.key)}}, ${{escJs(c.key)}}, this.checked)">
              <span class="cmp-cname">${{esc(c.label)}}${{uTxt}}</span>
            </label>
            <span style="color:var(--muted);font-size:11px;flex-shrink:0">${{c.t.length}} pts</span>
          </div>`;
        }}).join("");

        return `<div class="cmp-source-card" style="border-left-color:${{src.color}}">
          <div class="cmp-source-head">
            <span class="pill p-info" style="flex-shrink:0">${{esc(src.uid)}}</span>
            <input type="text" value="${{esc(src.customName)}}" oninput="setCompareSourceName(${{escJs(src.uid)}}, this.value)" title="Nom affiché de cette source">
            <button title="Dupliquer cette source pour sélectionner un autre test du même fichier" onclick="duplicateCompareSource(${{escJs(src.uid)}})">➕ Test</button>
            <button title="Retirer cette source" onclick="removeCompareSource(${{escJs(src.uid)}})">✕</button>
          </div>
          <div class="links">${{badges.join("")}}</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <select style="flex:2;min-width:160px" onchange="setCompareSourceTest(${{escJs(src.uid)}}, this.value)">${{testOpts}}</select>
            <select style="flex:1;min-width:110px" onchange="setCompareSourceMetricFilter(${{escJs(src.uid)}}, this.value)">${{grpOpts}}</select>
          </div>
          <div class="links">
            <button onclick="checkAllCompareSourceCurves(${{escJs(src.uid)}}, true)">☑ Tout cocher (filtre)</button>
            <button onclick="checkAllCompareSourceCurves(${{escJs(src.uid)}}, false)">☐ Tout décocher</button>
          </div>
          <div class="cmp-curve-list">${{curveRows || '<span style="color:var(--muted)">Aucune courbe dans ce filtre.</span>'}}</div>
        </div>`;
      }}).join("")
    : `<p style="color:var(--muted);margin:6px 0 0">Ajoutez au moins deux rapports (via le menu ci-dessus, le bouton <b>📈 +Comp.</b> dans <i>Rapports</i>, ou en important des fichiers <code>.json</code> / <code>.html</code>) puis cochez les courbes à superposer.</p>`;

  root.innerHTML = `
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:10px">
        <div>
          <h2 style="margin:0;font-size:16px">📈 Comparateur libre de courbes multi-fichiers</h2>
          <small style="color:var(--muted)">Piochez des courbes précises dans différents rapports (.json ou .html), comparez deux tests d'un même serveur ou plusieurs machines ensemble.</small>
        </div>
        <div class="links">
          ${{COMPARE_SOURCES.length ? '<button onclick="clearCompareAll()">🗑 Tout vider</button>' : ""}}
        </div>
      </div>

      <div class="toolbar" style="margin-bottom:10px">
        <select id="cmpReportPicker" style="flex:1;min-width:260px">
          <option value="">-- Choisir un rapport indexé (${{(STATE.reports || []).length}}) --</option>
          ${{repOpts}}
        </select>
        <button class="btn-accent" onclick="addSelectedIndexedReportToCompare()">➕ Ajouter ce rapport</button>
        <label class="cmp-dropzone" id="cmpDropzone" title="Glisser-déposer ou sélectionner des fichiers .json / .html externes">
          📂 Importer .json / .html
          <input type="file" id="cmpFileInput" multiple accept=".json,.html,.htm,application/json,text/html" style="display:none" onchange="importExternalCompareFiles(this.files); this.value='';">
        </label>
      </div>

      <div class="cmp-sources-grid">${{sourcesHtml}}</div>
    </div>

    <div class="card ${{COMPARE_SOURCES.length >= 2 ? "" : "hidden"}}" id="cmpConclusionCard"></div>

    <div class="card ${{COMPARE_CURVES.length ? "" : "hidden"}}" id="cmpChartCard">
      <div class="toolbar" style="justify-content:space-between;margin-bottom:8px">
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center">
          <select onchange="setCompareOpt('xMode', this.value)">
            <option value="seconds" ${{COMPARE_OPT.xMode === "seconds" ? "selected" : ""}}>Axe X : Temps réel (secondes)</option>
            <option value="percent" ${{COMPARE_OPT.xMode === "percent" ? "selected" : ""}}>Axe X : Durée normalisée (0–100 %)</option>
          </select>
          <label class="check-inline"><input type="checkbox" ${{COMPARE_OPT.yZero ? "checked" : ""}} onchange="setCompareOpt('yZero', this.checked)"> Axe Y à 0</label>
          <label class="check-inline"><input type="checkbox" ${{COMPARE_OPT.smooth ? "checked" : ""}} onchange="setCompareOpt('smooth', this.checked)"> Lissage</label>
          <button id="cmpResetZoomBtn" class="hidden" onclick="resetCompareZoom()">↺ Réinitialiser zoom</button>
        </div>
        <div class="links">
          <button onclick="exportComparePng(false)">📷 Copier PNG</button>
          <button onclick="exportComparePng(true)">💾 Télécharger PNG</button>
          <button onclick="exportCompareCsv()">⬇ CSV courbes</button>
          <button onclick="exportCompareSummaryCsv()">⬇ CSV synthèse</button>
        </div>
      </div>
      <div id="cmpLegend" class="cmp-legend"></div>
      <div class="cmp-chart-box"><canvas id="compareCanvas"></canvas></div>
      <details style="margin-top:12px" open>
        <summary style="cursor:pointer;font-weight:700;color:var(--accent)">⚙ Personnaliser les courbes actives (${{COMPARE_CURVES.length}})</summary>
        <div id="cmpActiveRows" class="cmp-active-list"></div>
      </details>
    </div>

    <div class="card ${{COMPARE_CURVES.length ? "" : "hidden"}}" id="cmpSummaryBox"></div>
  `;

  const dz = document.getElementById("cmpDropzone");
  if (dz) {{
    dz.addEventListener("dragover", e => {{ e.preventDefault(); dz.classList.add("dragover"); }});
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", e => {{
      e.preventDefault();
      dz.classList.remove("dragover");
      if (e.dataTransfer && e.dataTransfer.files) importExternalCompareFiles(e.dataTransfer.files);
    }});
  }}

  if (COMPARE_CURVES.length) {{
    renderCompareLegend();
    renderCompareActiveRows();
    drawCompareChart();
    renderCompareSummary();
  }} else if (COMPARE_CHART) {{
    COMPARE_CHART.destroy();
    COMPARE_CHART = null;
  }}
  renderCompareConclusionPanel();
}}

function renderCompareLegend() {{
  const box = document.getElementById("cmpLegend");
  if (!box) return;
  const ctrl = `<button onclick="COMPARE_CURVES.forEach(c=>c.hidden=false); drawCompareChart(); renderCompareLegend(); renderCompareActiveRows(); renderCompareSummary()">Tout afficher</button>
    <button onclick="COMPARE_CURVES.forEach(c=>c.hidden=true); drawCompareChart(); renderCompareLegend(); renderCompareActiveRows(); renderCompareSummary()">Tout masquer</button>
    <span style="color:var(--muted);font-size:11px">(Clic = masquer · Alt+Clic = isoler · Glisser sur le graphe = zoomer · Double-clic = reset)</span>`;
  const items = COMPARE_CURVES.map(c => {{
    const sty = c.dash === "dashed" ? "dashed" : c.dash === "dotted" ? "dotted" : "solid";
    const ax = c.axis === "y1" ? " [Y2]" : "";
    return `<span class="cmp-legend-item ${{c.hidden ? "muted" : ""}}" title="Clic: masquer/afficher · Alt+Clic: isoler"
      onclick="if(event.altKey||event.shiftKey||event.ctrlKey){{isolateCompareCurve(${{escJs(c.cid)}})}}else{{toggleCompareCurveVisibility(${{escJs(c.cid)}})}}">
      <span class="cmp-legend-line" style="border-top-style:${{sty}};border-top-color:${{c.color}}"></span>
      <span>${{esc(c.label)}}${{c.unit ? " (" + esc(c.unit) + ")" : ""}}${{ax}}</span>
    </span>`;
  }}).join("");
  box.innerHTML = items + `<div style="width:100%;display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:4px">${{ctrl}}</div>`;
}}

function renderCompareActiveRows() {{
  const box = document.getElementById("cmpActiveRows");
  if (!box) return;
  box.innerHTML = COMPARE_CURVES.map(c => `
    <div class="cmp-active-row">
      <input type="color" value="${{esc(c.color)}}" onchange="updateCompareCurve(${{escJs(c.cid)}}, 'color', this.value)" title="Couleur">
      <input type="text" value="${{esc(c.label)}}" oninput="updateCompareCurve(${{escJs(c.cid)}}, 'label', this.value)" title="Libellé de la courbe">
      <select onchange="updateCompareCurve(${{escJs(c.cid)}}, 'dash', this.value)" title="Style de trait">
        <option value="solid" ${{c.dash === "solid" ? "selected" : ""}}>Trait plein</option>
        <option value="dashed" ${{c.dash === "dashed" ? "selected" : ""}}>Tirets</option>
        <option value="dotted" ${{c.dash === "dotted" ? "selected" : ""}}>Pointillés</option>
        <option value="dashdot" ${{c.dash === "dashdot" ? "selected" : ""}}>Tiret-point</option>
      </select>
      <select onchange="updateCompareCurve(${{escJs(c.cid)}}, 'axis', this.value)" title="Axe Y">
        <option value="y" ${{c.axis === "y" ? "selected" : ""}}>Axe Y1 (gauche)</option>
        <option value="y1" ${{c.axis === "y1" ? "selected" : ""}}>Axe Y2 (droite)</option>
      </select>
      <button onclick="toggleCompareCurveVisibility(${{escJs(c.cid)}})" title="Afficher / Masquer">${{c.hidden ? "👁‍🗨" : "👁"}}</button>
      <button onclick="removeCompareCurve(${{escJs(c.cid)}})" title="Retirer cette courbe">✕</button>
    </div>`).join("");
}}

function drawCompareChart() {{
  const canvas = document.getElementById("compareCanvas");
  if (!canvas) return;
  if (typeof Chart === "undefined") {{
    if (canvas.parentElement) canvas.parentElement.innerHTML = '<p style="color:var(--muted)">Chart.js non disponible (vérifiez <code>third_party/chartjs/</code>).</p>';
    return;
  }}
  if (COMPARE_CHART) {{
    COMPARE_CHART.destroy();
    COMPARE_CHART = null;
  }}

  const isLight = document.body.classList.contains("light");
  const txtCol = isLight ? "#334155" : "#9ca3af";
  const gridCol = isLight ? "rgba(0,0,0,0.08)" : "rgba(255,255,255,0.07)";

  const datasets = [];
  const y1Units = new Set();
  const y2Units = new Set();

  COMPARE_CURVES.forEach(c => {{
    const res = _resolveCurveSeries(c);
    if (!res) return;
    const pts = _buildPointsForCurve(res.curve, COMPARE_OPT.xMode);
    if (!pts.length) return;
    if (!c.hidden) {{
      if (c.axis === "y1") {{ if (c.unit) y2Units.add(c.unit); }}
      else {{ if (c.unit) y1Units.add(c.unit); }}
    }}
    datasets.push({{
      label: c.unit ? `${{c.label}} (${{c.unit}})` : c.label,
      data: pts,
      yAxisID: c.axis === "y1" ? "y1" : "y",
      borderColor: c.color,
      backgroundColor: c.color,
      borderWidth: 2,
      borderDash: CMP_DASHES[c.dash] || [],
      pointRadius: 0,
      pointHoverRadius: 4,
      tension: COMPARE_OPT.smooth ? 0.2 : 0,
      spanGaps: true,
      hidden: !!c.hidden,
    }});
  }});

  const hasY2 = COMPARE_CURVES.some(c => !c.hidden && c.axis === "y1");
  const onZoomDone = ({{ chart }}) => {{
    const sx = chart.scales && chart.scales.x;
    if (sx) {{
      COMPARE_OPT.xMin = sx.min;
      COMPARE_OPT.xMax = sx.max;
    }}
    const btn = document.getElementById("cmpResetZoomBtn");
    if (btn) btn.classList.remove("hidden");
    renderCompareSummary();
  }};

  COMPARE_CHART = new Chart(canvas, {{
    type: "line",
    data: {{ datasets }},
    options: {{
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      parsing: false,
      normalized: true,
      interaction: {{ mode: "nearest", intersect: false }},
      plugins: {{
        legend: {{ display: false }},
        tooltip: {{
          callbacks: {{
            title: items => items.length ? (COMPARE_OPT.xMode === "percent" ? `${{Number(items[0].parsed.x).toFixed(1)}} %` : `${{Number(items[0].parsed.x).toFixed(1)}} s`) : "",
            label: item => `${{item.dataset.label}} : ${{Number(item.parsed.y).toFixed(2)}}`,
          }}
        }},
        zoom: {{
          limits: {{ x: {{ min: "original", max: "original", minRange: 0.5 }} }},
          pan: {{ enabled: true, mode: "x", modifierKey: "shift", onPanComplete: onZoomDone }},
          zoom: {{
            drag: {{ enabled: true, threshold: 5, backgroundColor: "rgba(249,115,22,0.16)", borderColor: "rgba(249,115,22,0.5)", borderWidth: 1 }},
            wheel: {{ enabled: true, modifierKey: "ctrl" }},
            pinch: {{ enabled: true }},
            mode: "x",
            onZoomComplete: onZoomDone,
          }}
        }}
      }},
      scales: {{
        x: {{
          type: "linear",
          min: COMPARE_OPT.xMin != null ? COMPARE_OPT.xMin : undefined,
          max: COMPARE_OPT.xMax != null ? COMPARE_OPT.xMax : undefined,
          title: {{ display: true, text: COMPARE_OPT.xMode === "percent" ? "Progression (% durée)" : "Temps (secondes)", color: txtCol }},
          ticks: {{ color: txtCol, maxTicksLimit: 12 }},
          grid: {{ color: gridCol }},
        }},
        y: {{
          position: "left",
          beginAtZero: !!COMPARE_OPT.yZero,
          title: {{ display: true, text: y1Units.size ? `Axe Y1 (${{Array.from(y1Units).join(" / ")}})` : "Axe Y1", color: txtCol }},
          ticks: {{ color: txtCol }},
          grid: {{ color: gridCol }},
        }},
        y1: {{
          position: "right",
          display: hasY2,
          beginAtZero: !!COMPARE_OPT.yZero,
          title: {{ display: true, text: y2Units.size ? `Axe Y2 (${{Array.from(y2Units).join(" / ")}})` : "Axe Y2", color: txtCol }},
          ticks: {{ color: txtCol }},
          grid: {{ drawOnChartArea: false }},
        }}
      }}
    }}
  }});
  canvas.ondblclick = () => resetCompareZoom();
}}

function _computeCompareSummaryRows() {{
  const rows = [];
  COMPARE_CURVES.forEach(c => {{
    const res = _resolveCurveSeries(c);
    if (!res) return;
    let pts = _buildPointsForCurve(res.curve, COMPARE_OPT.xMode);
    if (COMPARE_OPT.xMin != null && COMPARE_OPT.xMax != null) {{
      pts = pts.filter(p => p.x >= COMPARE_OPT.xMin && p.x <= COMPARE_OPT.xMax);
    }}
    const ys = pts.map(p => p.y);
    const minV = ys.length ? Math.min(...ys) : null;
    const maxV = ys.length ? Math.max(...ys) : null;
    const avgV = ys.length ? (ys.reduce((a, b) => a + b, 0) / ys.length) : null;
    const lastV = ys.length ? ys[ys.length - 1] : null;
    const dur = (res.curve.t && res.curve.t.length > 1)
      ? (Number(res.curve.t[res.curve.t.length - 1]) - Number(res.curve.t[0]))
      : null;
    const inf = res.src.sourceInfo || {{}};
    const hwAlerts = [];
    if (inf.throttleDetected) hwAlerts.push("⚠ Throttling");
    if (inf.criticalFaults) hwAlerts.push(`✘ ${{inf.criticalFaults}} panne(s)`);
    rows.push({{
      cid: c.cid,
      hidden: !!c.hidden,
      color: c.color,
      label: c.label,
      source: `${{res.src.customName}}${{inf.dirPath && inf.dirPath !== "." ? " (" + inf.dirPath + ")" : ""}}`,
      test: res.test.label,
      unit: c.unit || "—",
      axis: c.axis === "y1" ? "Y2" : "Y1",
      points: ys.length,
      duration_s: dur != null ? dur.toFixed(1) : "—",
      min: minV != null ? minV.toFixed(2) : "—",
      avg: avgV != null ? avgV.toFixed(2) : "—",
      max: maxV != null ? maxV.toFixed(2) : "—",
      last: lastV != null ? lastV.toFixed(2) : "—",
      verdict: inf.verdictLabel || inf.verdictStatus || "—",
      verdictStatus: inf.verdictStatus || "",
      hwAlerts: hwAlerts.join(" · ") || "RAS",
    }});
  }});
  return rows;
}}

const VCMP_NEUTRAL_TEMP_C = 1.0;
const VCMP_AMBIENT_WARN_C = 2.0;

function _vcmpToNum(v) {{
  if (typeof v === "boolean" || v === null || v === undefined) return null;
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v === "string") {{
    const m = v.trim().match(/-?\\d+(?:[.,]\\d+)?/);
    if (m) {{
      const n = parseFloat(m[0].replace(",", "."));
      return Number.isFinite(n) ? n : null;
    }}
  }}
  return null;
}}

function _vcmpFmtNum(v, nd) {{
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return v.toFixed(nd === undefined ? 1 : nd).replace(".", ",");
}}

function _vcmpFmtDelta(v, unit, nd) {{
  const sign = v > 0 ? "+" : (v < 0 ? "−" : "");
  const d = nd === undefined ? 1 : nd;
  return (sign + Math.abs(v).toFixed(d) + " " + unit).replace(".", ",");
}}

function _vcmpSensorLabel(k) {{
  let m = k.match(/^gpu(\\d+)_(core|hotspot|vram|power)$/);
  if (m) {{
    const map = {{ core: "cœur", hotspot: "hotspot", vram: "VRAM", power: "puissance" }};
    return "GPU " + m[1] + " " + map[m[2]];
  }}
  m = k.match(/^cpu(\\d+)$/);
  if (m) return "CPU" + m[1];
  if (k === "cpu") return "CPU";
  if (k === "cpu_power") return "Puissance CPU";
  if (k === "disk_max") return "Stockage (max)";
  m = k.match(/^(ssd|hdd)(\\d+)$/);
  if (m) return m[1].toUpperCase() + " " + m[2];
  return k;
}}

function _vcmpSensorPriority(k) {{
  if (/^gpu\\d+_hotspot$/.test(k)) return 0;
  if (/^gpu\\d+_core$/.test(k)) return 1;
  if (/^gpu\\d+_vram$/.test(k)) return 2;
  if (/^cpu\\d*$/.test(k)) return 3;
  if (/^(ssd|hdd|disk)/.test(k)) return 4;
  if (/power/.test(k)) return 5;
  return 6;
}}

function _vcmpSetMax(obj, k, v) {{
  if (v === null || !Number.isFinite(v) || v <= -50 || v > 10000) return;
  if (!(k in obj) || v > obj[k]) obj[k] = Math.round(v * 100) / 100;
}}

function _vcmpArrMax(arr) {{
  if (!Array.isArray(arr) || !arr.length) return null;
  let mx = null;
  arr.forEach(x => {{ const n = _vcmpToNum(x); if (n !== null && (mx === null || n > mx)) mx = n; }});
  return mx;
}}

function _vcmpArrMean(arr) {{
  if (!Array.isArray(arr) || !arr.length) return null;
  let sum = 0, cnt = 0;
  arr.forEach(x => {{ const n = _vcmpToNum(x); if (n !== null) {{ sum += n; cnt++; }} }});
  return cnt ? sum / cnt : null;
}}

function viewerSummarizePayload(p, customName, color) {{
  const payload = (p && typeof p === "object") ? p : {{}};
  const meta = payload.metadata || {{}};
  const sys = payload.system || {{}};
  const snap = sys.snapshot_at_start || {{}};
  const name = String(customName || meta.system_name || sys.name || "Essai").trim();
  const temps = {{}}, powers = {{}};
  const faultDetails = [], seenFault = {{}};
  let okCount = 0, failed = 0, critHw = 0, warnHw = 0, throttle = 0, nicErr = 0, invFail = 0, invWarn = 0;
  const addFault = (k, t) => {{ if (!seenFault[k] && faultDetails.length < 6) {{ seenFault[k] = true; faultDetails.push(t); }} }};

  const tsum = (payload.telemetry_summary && Array.isArray(payload.telemetry_summary.gpus)) ? payload.telemetry_summary.gpus : [];
  tsum.forEach(g => {{
    if (!g || typeof g !== "object") return;
    const gi = (g.gpu_index !== undefined && g.gpu_index !== null) ? g.gpu_index : 0;
    _vcmpSetMax(temps, "gpu" + gi + "_core", _vcmpToNum(g.temp_core_max_c));
    _vcmpSetMax(temps, "gpu" + gi + "_hotspot", _vcmpToNum(g.temp_hotspot_max_c));
    _vcmpSetMax(temps, "gpu" + gi + "_vram", _vcmpToNum(g.temp_vram_max_c));
    const pw = _vcmpToNum(g.power_moy_w);
    _vcmpSetMax(powers, "gpu" + gi + "_power", pw !== null ? pw : _vcmpToNum(g.power_max_w));
    if (g.throttle_detected || (_vcmpToNum(g.throttle_samples) || 0) > 0) {{ throttle++; addFault("thr_g" + gi, "throttling GPU " + gi); }}
  }});

  const results = Array.isArray(payload.results) ? payload.results : [];
  const testDurations = {{}};
  results.forEach(r => {{
    if (!r || typeof r !== "object") return;
    const rname = String(r.name || "Test");
    const rk = rname.trim().toLowerCase();
    const durV = _vcmpToNum(r.duration_s);
    if (rk) {{ if (durV !== null && durV > 0) testDurations[rk] = Math.max(testDurations[rk] || 0, Math.round(durV * 10) / 10); else if (!(rk in testDurations)) testDurations[rk] = 0; }}
    const st = String(r.status || "").toLowerCase().trim();
    if (st === "ok") okCount++;
    else if (st === "error" || st === "failed") {{ failed++; addFault("fail_" + rname, "échec « " + rname + " »"); }}
    const m = (r.metrics && typeof r.metrics === "object") ? r.metrics : {{}};
    if (m.fault_aborted) {{ critHw++; addFault("abort_" + rname, "arrêt sur panne « " + rname + " »"); }}
    ["hardware_events", "fault_events"].forEach(ek => {{
      if (Array.isArray(m[ek])) m[ek].forEach(ev => {{
        if (!ev || typeof ev !== "object") return;
        const sev = String(ev.severity || ev.level || "critical").toLowerCase();
        const lbl = (String(ev.category || ev.type || "panne matérielle") + " " + String(ev.device || "")).trim();
        if (["critical", "crit", "fail", "error", "fatal"].includes(sev)) {{ critHw++; addFault("ec_" + lbl, lbl); }}
        else {{ warnHw++; addFault("ew_" + lbl, lbl); }}
      }});
    }});
    const ne = _vcmpToNum(m.nic_hw_errors);
    if (ne && ne > 0) {{ nicErr += Math.round(ne); addFault("nic", Math.round(ne) + " erreur(s) NIC"); }}
    if (m.throttle_detected || m.cpu_throttle_detected) {{ throttle++; addFault("thr_" + rname, "throttling sur « " + rname + " »"); }}

    if (m.series && typeof m.series === "object") {{
      Object.entries(m.series).forEach(([rk, arr]) => {{
        if (!Array.isArray(arr) || !arr.length) return;
        const k = rk.toLowerCase().trim();
        if (k === "t" || k === "time" || k === "series_t") return;
        let mg = k.match(/^gpu(\\d+)_(.+)$/);
        if (mg) {{
          const gi = mg[1], sub = mg[2], mx = _vcmpArrMax(arr);
          if (mx === null) return;
          if (sub.includes("hotspot") || sub.includes("junction")) _vcmpSetMax(temps, "gpu" + gi + "_hotspot", mx);
          else if (sub.includes("vram") || sub.includes("mem_temp") || sub.includes("memory_temp")) _vcmpSetMax(temps, "gpu" + gi + "_vram", mx);
          else if (sub.includes("temp") || sub.includes("core")) _vcmpSetMax(temps, "gpu" + gi + "_core", mx);
          else if (sub.includes("power") || sub.includes("watt")) {{ const mn = _vcmpArrMean(arr); _vcmpSetMax(powers, "gpu" + gi + "_power", mn !== null ? mn : mx); }}
          return;
        }}
        let mc = k.match(/^cpu(\\d+).*temp/);
        if (mc) {{ _vcmpSetMax(temps, "cpu" + mc[1], _vcmpArrMax(arr)); return; }}
        if ((k.includes("cpu_temp") || k.includes("package_temp") || k.includes("tctl") || k.includes("tdie")) && !k.includes("limit")) {{ _vcmpSetMax(temps, "cpu", _vcmpArrMax(arr)); return; }}
        if ((k.includes("cpu") && (k.includes("power") || k.includes("watt"))) || k === "rapl_power_w") {{ const mn = _vcmpArrMean(arr); _vcmpSetMax(powers, "cpu_power", mn !== null ? mn : _vcmpArrMax(arr)); return; }}
        let ms = k.match(/^(ssd|hdd)(\\d+).*temp/);
        if (ms) {{ _vcmpSetMax(temps, ms[1] + ms[2], _vcmpArrMax(arr)); return; }}
        if ((k.includes("disk") || k.includes("nvme") || k.includes("drive")) && k.includes("temp") && !k.includes("limit")) _vcmpSetMax(temps, "disk_max", _vcmpArrMax(arr));
      }});
    }}

    Object.entries(m).forEach(([mk, mv]) => {{
      if (mk === "series") return;
      const fv = _vcmpToNum(mv);
      if (fv === null) return;
      const kl = mk.toLowerCase();
      let mg = kl.match(/^gpu(\\d+)_(.+)$/);
      if (mg) {{
        const gi = mg[1], sub = mg[2];
        if (sub.includes("throttle_samples") && fv > 0) {{ throttle++; addFault("thr_g" + gi, "throttling GPU " + gi); }}
        else if (sub.includes("hotspot") && sub.includes("max")) _vcmpSetMax(temps, "gpu" + gi + "_hotspot", fv);
        else if ((sub.includes("vram") || sub.includes("mem_temp")) && sub.includes("max")) _vcmpSetMax(temps, "gpu" + gi + "_vram", fv);
        else if ((sub.includes("temp_core") || sub.includes("temp_max")) && !sub.includes("limit")) _vcmpSetMax(temps, "gpu" + gi + "_core", fv);
        else if (sub.includes("power_moy") || sub.includes("power_avg")) _vcmpSetMax(powers, "gpu" + gi + "_power", fv);
        return;
      }}
      let mc = kl.match(/^cpu(\\d+)_temp(?:_max)?(?:_c)?$/);
      if (mc) _vcmpSetMax(temps, "cpu" + mc[1], fv);
      else if (["cpu_temp_max_c", "cpu_temp_max", "package_temp_max_c"].includes(kl)) _vcmpSetMax(temps, "cpu", fv);
      else if (["disk_temp_max_c", "ssd_temp_max_c", "hdd_temp_max_c"].includes(kl)) _vcmpSetMax(temps, "disk_max", fv);
      else if (["cpu_power_moy_w", "cpu_power_avg_w", "power_moy_w"].includes(kl)) _vcmpSetMax(powers, "cpu_power", fv);
    }});

    if (m.inventory_diff && Array.isArray(m.inventory_diff.findings)) {{
      m.inventory_diff.findings.forEach(fi => {{
        if (!fi || typeof fi !== "object") return;
        const lvl = String(fi.level || "").toLowerCase();
        if (lvl === "fail") {{ invFail++; addFault("if_" + String(fi.label || ""), String(fi.label || "anomalie inventaire")); }}
        else if (lvl === "warn") invWarn++;
      }});
    }}
  }});

  if (payload.inventory_campaign && Array.isArray(payload.inventory_campaign.findings)) {{
    payload.inventory_campaign.findings.forEach(fi => {{
      if (!fi || typeof fi !== "object") return;
      const lvl = String(fi.level || "").toLowerCase();
      const lbl = String(fi.label || "anomalie inventaire");
      if (lvl === "fail" && !seenFault["if_" + lbl]) {{ invFail++; addFault("if_" + lbl, lbl); }}
      else if (lvl === "warn") invWarn++;
    }});
  }}

  let crit = failed + critHw + (nicErr > 0 ? 1 : 0) + invFail;
  const warn = warnHw + invWarn;
  const vObj = (payload.verdict && typeof payload.verdict === "object") ? payload.verdict : {{}};
  const vStatus = String(vObj.status || "").toUpperCase();
  if (vStatus === "FAIL" && crit === 0) {{ crit = 1; addFault("vfail", "verdict global NON CONFORME"); }}
  const bios = snap.bios;
  const biosVer = (bios && typeof bios === "object") ? String(bios.version || bios.bios_version || "") : String(bios || "");
  const cpuS = snap.cpu;
  const cpuModel = (cpuS && typeof cpuS === "object") ? String(cpuS.modele || cpuS.model || cpuS.name || "") : String(cpuS || "");
  let gpuDrv = "";
  const gl = snap.gpus || snap.gpu;
  if (Array.isArray(gl)) {{ for (const g of gl) {{ if (g && typeof g === "object" && (g.pilote || g.driver || g.driver_version)) {{ gpuDrv = String(g.pilote || g.driver || g.driver_version); break; }} }} }}

  const ambRaw = String(meta.ambient_temp || "").trim();
  return {{
    name,
    color: color || "#ff6600",
    benchCount: results.length,
    okCount,
    verdictLabel: String(vObj.label || (crit > 0 ? "NON CONFORME" : ((throttle > 0 || warn > 0) ? "À VÉRIFIER" : (okCount > 0 ? "CONFORME" : "NON ÉVALUÉ")))),
    criticalErrors: crit,
    warningErrors: warn,
    throttleEvents: throttle,
    faultDetails,
    temps,
    powers,
    ambientTempC: _vcmpToNum(ambRaw),
    testDurations,
    context: {{
      ambient_temp: ambRaw,
      fan_speed: String(meta.fan_speed || "").trim(),
      chassis_cover: String(meta.chassis_cover || "").trim(),
      hw_changes: String(meta.hw_changes || "").trim(),
      model: String(meta.model || "").trim(),
      board_product: String(meta.board_product || "").trim(),
      bios: biosVer.trim(),
      cpu_model: cpuModel.trim(),
      gpu_driver: gpuDrv.trim(),
    }},
  }};
}}

function renderViewerSingleConclusion(payload, fallbackName) {{
  if (!payload || typeof payload !== "object") return "";
  const s = viewerSummarizePayload(payload, fallbackName);
  let text = "";
  let cls = "p-muted", icon = "ℹ";
  if (s.criticalErrors > 0) {{
    cls = "p-bad"; icon = "⛔";
    text = "Essai « " + s.name + " » : NON FIABLE (" + s.criticalErrors + " erreur(s) / anomalie(s)" + (s.faultDetails.length ? " : " + s.faultDetails.slice(0, 3).join(", ") : "") + ").";
  }} else if (s.throttleEvents > 0 || s.warningErrors > 0) {{
    cls = "p-warn"; icon = "⚠";
    const bits = [];
    if (s.throttleEvents > 0) bits.push(s.throttleEvents + " throttling");
    if (s.warningErrors > 0) bits.push(s.warningErrors + " avertissement(s)");
    text = "Essai « " + s.name + " » : À VÉRIFIER (" + bits.join(", ") + ").";
  }} else if (s.okCount > 0) {{
    cls = "p-ok"; icon = "✓";
    text = "Essai « " + s.name + " » : STABLE — " + s.okCount + "/" + s.benchCount + " test(s) OK, 0 erreur, 0 throttling.";
  }} else {{
    return "";
  }}
  const tKeys = Object.keys(s.temps).sort((a, b) => _vcmpSensorPriority(a) - _vcmpSensorPriority(b) || a.localeCompare(b));
  if (tKeys.length) {{
    text += " Temp. max : " + tKeys.slice(0, 4).map(k => _vcmpSensorLabel(k) + " " + _vcmpFmtNum(s.temps[k]) + " °C").join(", ") + ".";
  }}
  return '<div style="margin-top:8px;padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:rgba(255,255,255,0.03);font-size:12px">'
    + '<span class="pill ' + cls + '" style="margin-right:6px">' + icon + ' Conclusion</span>'
    + esc(text) + '</div>';
}}

function _vcmpMeanDelta(a, b) {{
  const common = Object.keys(a.temps).filter(k => k in b.temps);
  if (!common.length) return {{ avg: null, common: [] }};
  return {{ avg: common.reduce((acc, k) => acc + (a.temps[k] - b.temps[k]), 0) / common.length, common }};
}}

function renderCompareConclusionPanel() {{
  const card = document.getElementById("cmpConclusionCard");
  if (!card) return;
  if (COMPARE_SOURCES.length < 2) {{
    card.classList.add("hidden");
    card.innerHTML = "";
    return;
  }}
  card.classList.remove("hidden");
  const sums = COMPARE_SOURCES.map(src => viewerSummarizePayload(src.payload, src.customName || src.label, src.color));
  const ref = sums[0];
  const ranking = sums.slice().sort((a, b) => {{
    if (a.criticalErrors !== b.criticalErrors) return a.criticalErrors - b.criticalErrors;
    if (a.throttleEvents !== b.throttleEvents) return a.throttleEvents - b.throttleEvents;
    if (a.warningErrors !== b.warningErrors) return a.warningErrors - b.warningErrors;
    const da = _vcmpMeanDelta(a, ref).avg, db = _vcmpMeanDelta(b, ref).avg;
    const va = da !== null ? da : (Object.values(a.temps).length ? Object.values(a.temps).reduce((x, y) => x + y, 0) / Object.values(a.temps).length : 999);
    const vb = db !== null ? db : (Object.values(b.temps).length ? Object.values(b.temps).reduce((x, y) => x + y, 0) / Object.values(b.temps).length : 999);
    if (Math.abs(va - vb) > 0.01) return va - vb;
    return a.name.toLowerCase().localeCompare(b.name.toLowerCase());
  }});
  const winner = ranking[0], runnerUp = ranking[1];
  let tied = false, reason = "";
  if (winner.criticalErrors !== runnerUp.criticalErrors) reason = "fiabilité";
  else if (winner.throttleEvents !== runnerUp.throttleEvents) reason = "throttling";
  else if (winner.warningErrors !== runnerUp.warningErrors) reason = "avertissements";
  else {{
    const md = _vcmpMeanDelta(winner, runnerUp);
    if (md.avg !== null && md.common.length) {{
      const maxAbs = Math.max(...md.common.map(k => Math.abs(winner.temps[k] - runnerUp.temps[k])));
      if (Math.abs(md.avg) >= VCMP_NEUTRAL_TEMP_C || maxAbs >= VCMP_NEUTRAL_TEMP_C * 1.5) {{
        if (Math.abs(md.avg) > 0.5) reason = "température";
        else tied = true;
      }} else tied = true;
    }} else tied = true;
  }}

  const base = (ranking.length === 2 && winner === ref) ? runnerUp : (winner === ref ? runnerUp : ref);
  const hasAmbNorm = (winner.ambientTempC !== null && base.ambientTempC !== null);
  const tKeys = Array.from(new Set(Object.keys(winner.temps).concat(Object.keys(base.temps)))).sort((a, b) => _vcmpSensorPriority(a) - _vcmpSensorPriority(b) || a.localeCompare(b));
  const tDeltas = tKeys.map(k => {{
    const va = (k in winner.temps) ? winner.temps[k] : null;
    const vb = (k in base.temps) ? base.temps[k] : null;
    const d = (va !== null && vb !== null) ? (va - vb) : null;
    const dn = (hasAmbNorm && va !== null && vb !== null) ? ((va - winner.ambientTempC) - (vb - base.ambientTempC)) : null;
    const st = d === null ? "na" : (d <= -VCMP_NEUTRAL_TEMP_C ? "better" : (d >= VCMP_NEUTRAL_TEMP_C ? "worse" : "neutral"));
    return {{ label: _vcmpSensorLabel(k), va, vb, d, dn, st }};
  }}).filter(x => x.d !== null);

  const bits = [];
  if (!tied) {{
    if (reason === "fiabilité") bits.push(winner.criticalErrors + " erreur(s) vs " + runnerUp.criticalErrors + " pour « " + runnerUp.name + " »");
    else if (reason === "throttling") bits.push(winner.throttleEvents + " throttling vs " + runnerUp.throttleEvents + " pour « " + runnerUp.name + " »");
    else if (reason === "avertissements") bits.push(winner.warningErrors + " avertissement(s) vs " + runnerUp.warningErrors + " pour « " + runnerUp.name + " »");
    tDeltas.filter(x => x.st === "better" || x.st === "worse").slice(0, 4).forEach(x => bits.push(_vcmpFmtDelta(x.d, "°C") + " sur " + x.label));
    if (winner.criticalErrors === 0) bits.push("0 erreur");
    if (winner.throttleEvents === 0) bits.push("0 throttling");
  }}
  const headline = tied
    ? "Essais équivalents entre « " + winner.name + " » et « " + runnerUp.name + " » (écarts thermiques < " + _vcmpFmtNum(VCMP_NEUTRAL_TEMP_C) + " °C, même fiabilité)."
    : "Meilleur essai : " + winner.name + " (vs " + runnerUp.name + ")" + (bits.length ? " — " + bits.join(", ") : "") + ".";

  const warns = [];
  const amb = sums.filter(s => s.context.ambient_temp).map(s => ({{ n: s.name, raw: s.context.ambient_temp, num: _vcmpToNum(s.context.ambient_temp) }}));
  if (amb.length >= 2) {{
    const nums = amb.filter(x => x.num !== null).map(x => x.num);
    if (nums.length >= 2 && (Math.max(...nums) - Math.min(...nums)) > VCMP_AMBIENT_WARN_C) {{
      warns.push("Température ambiante différente (> " + VCMP_AMBIENT_WARN_C + " °C) : " + amb.map(x => x.n + " (" + x.raw + ")").join(" vs ") + ".");
    }}
  }}
  [["fan_speed", "Ventilation différente"], ["chassis_cover", "État du capot châssis différent"], ["model", "Modèle de serveur différent"], ["board_product", "Carte mère différente"], ["bios", "Version BIOS différente"], ["cpu_model", "Modèle CPU différent"], ["gpu_driver", "Pilote GPU différent"]].forEach(([fld, ttl]) => {{
    const vals = sums.filter(s => s.context[fld]).map(s => ({{ n: s.name, v: s.context[fld] }}));
    if (new Set(vals.map(x => x.v.toLowerCase())).size > 1) warns.push(ttl + " : " + vals.map(x => x.n + " (« " + x.v + " »)").join(" vs ") + ".");
  }});
  const testSets = sums.map(s => Object.keys(s.testDurations || {{}})).filter(a => a.length > 0);
  if (testSets.length >= 2) {{
    const unionT = Array.from(new Set(testSets.flat())).sort();
    const commonT = unionT.filter(k => testSets.every(ts => ts.includes(k)));
    if (commonT.length !== unionT.length) {{
      const mp = [];
      sums.forEach(s => {{
        const sk = Object.keys(s.testDurations || {{}});
        const miss = unionT.filter(k => !sk.includes(k));
        if (miss.length) mp.push(s.name + " sans " + miss.slice(0, 3).join(", "));
      }});
      if (mp.length) warns.push("Tests exécutés différents : " + mp.join(" ; ") + ".");
    }}
    commonT.forEach(tk => {{
      const durs = sums.map(s => ({{ n: s.name, d: (s.testDurations || {{}})[tk] || 0 }})).filter(x => x.d > 0);
      if (durs.length >= 2) {{
        const lo = Math.min(...durs.map(x => x.d)), hi = Math.max(...durs.map(x => x.d));
        if (lo > 0 && (hi - lo) > 30 && (hi - lo) / lo > 0.2) warns.push("Durée différente pour « " + tk + " » : " + durs.map(x => x.n + " (" + Math.round(x.d) + " s)").join(" vs ") + ".");
      }}
    }});
  }}

  let html = '<h3 style="margin:0 0 8px">' + (tied ? "⚖ Essais équivalents" : "🏆 Conclusion comparative : Qui est mieux ?") + '</h3>';
  html += '<p style="margin:0 0 10px;line-height:1.5">' + esc(headline) + '</p>';
  if (warns.length) {{
    html += '<div style="margin:8px 0 12px;padding:9px 12px;border-radius:8px;border:1px solid #f59e0b;background:rgba(245,158,11,0.1)"><b>⚠ Avertissements de contexte</b><ul style="margin:6px 0 0 18px">' + warns.map(w => '<li>' + esc(w) + '</li>').join("") + '</ul></div>';
  }}
  html += '<table><thead><tr><th>Rang</th><th>Essai</th><th>Verdict</th><th>Erreurs</th><th>Throttling</th><th>Modifs matériel</th></tr></thead><tbody>';
  ranking.forEach((s, i) => {{
    const pcls = s.criticalErrors > 0 ? "p-bad" : (s.throttleEvents > 0 ? "p-warn" : "p-ok");
    const medal = tied ? (i + 1) + "." : (i === 0 ? "🥇" : (i === 1 ? "🥈" : (i + 1) + "."));
    html += '<tr><td><b>' + medal + '</b></td><td><span style="display:inline-block;width:10px;height:10px;border-radius:999px;background:' + esc(s.color) + ';margin-right:6px"></span><b>' + esc(s.name) + '</b></td><td><span class="pill ' + pcls + '">' + esc(s.verdictLabel) + '</span></td><td>' + s.criticalErrors + '</td><td>' + s.throttleEvents + '</td><td>' + esc(s.context.hw_changes || "—") + '</td></tr>';
  }});
  html += '</tbody></table>';
  if (tDeltas.length) {{
    const ambNote = hasAmbNorm ? " · colonne « ramené à l'ambiante » = (Tmax − Tamb) comparé (indicatif)" : "";
    html += '<p style="margin:12px 0 6px;color:var(--muted);font-size:12px">Écarts thermiques : <b>' + esc(winner.name) + '</b> vs <b>' + esc(base.name) + '</b> (zone neutre &lt; ' + _vcmpFmtNum(VCMP_NEUTRAL_TEMP_C) + ' °C' + ambNote + ')</p>';
    html += '<table><thead><tr><th>Capteur</th><th>' + esc(winner.name) + '</th><th>' + esc(base.name) + '</th><th>Écart (ΔT)</th>' + (hasAmbNorm ? "<th>ΔT ramené à l'ambiante</th>" : "") + '</tr></thead><tbody>';
    tDeltas.forEach(x => {{
      const pcls = x.st === "better" ? "p-ok" : (x.st === "worse" ? "p-bad" : "p-muted");
      const tag = x.st === "better" ? "plus froid" : (x.st === "worse" ? "plus chaud" : "équivalent");
      html += '<tr><td>' + esc(x.label) + '</td><td>' + _vcmpFmtNum(x.va) + ' °C</td><td>' + _vcmpFmtNum(x.vb) + ' °C</td><td><span class="pill ' + pcls + '">' + esc(_vcmpFmtDelta(x.d, "°C")) + '</span> <small style="color:var(--muted)">' + tag + '</small></td>' + (hasAmbNorm ? '<td>' + (x.dn !== null ? esc(_vcmpFmtDelta(x.dn, "°C")) : "—") + '</td>' : "") + '</tr>';
    }});
    html += '</tbody></table>';
  }}
  card.innerHTML = html;
}}

function renderCompareSummary() {{
  const box = document.getElementById("cmpSummaryBox");
  if (!box) return;
  const rows = _computeCompareSummaryRows();
  const zoomNote = (COMPARE_OPT.xMin != null && COMPARE_OPT.xMax != null)
    ? ` <span class="pill p-info">Fenêtre zoomée : ${{Number(COMPARE_OPT.xMin).toFixed(1)}} → ${{Number(COMPARE_OPT.xMax).toFixed(1)}}</span>`
    : "";
  box.innerHTML = `
    <h3 style="margin:0 0 8px">Synthèse comparative${{zoomNote}}</h3>
    <table>
      <thead>
        <tr>
          <th>Courbe</th><th>Source</th><th>Test</th><th>Axe</th>
          <th>Points</th><th>Durée (s)</th><th>Min</th><th>Moy</th><th>Max</th><th>Dernier</th><th>Matériel &amp; Verdict</th>
        </tr>
      </thead>
      <tbody>
        ${{rows.map(r => `<tr style="${{r.hidden ? "opacity:0.45" : ""}}">
          <td><span style="display:inline-block;width:10px;height:10px;border-radius:999px;background:${{esc(r.color)}};margin-right:6px"></span><b>${{esc(r.label)}}</b></td>
          <td>${{esc(r.source)}}</td>
          <td>${{esc(r.test)}}</td>
          <td><span class="pill p-muted">${{esc(r.axis)}} (${{esc(r.unit)}})</span></td>
          <td>${{r.points}}</td>
          <td>${{esc(r.duration_s)}}</td>
          <td>${{esc(r.min)}}</td>
          <td><b>${{esc(r.avg)}}</b></td>
          <td><b>${{esc(r.max)}}</b></td>
          <td>${{esc(r.last)}}</td>
          <td>${{verdictBadge(r.verdictStatus, r.verdict)}} <small style="color:var(--muted)">${{esc(r.hwAlerts)}}</small></td>
        </tr>`).join("")}}
      </tbody>
    </table>`;
}}

function exportComparePng(downloadFlag) {{
  const canvas = document.getElementById("compareCanvas");
  if (!canvas || !canvas.width) return;
  const isLight = document.body.classList.contains("light");
  const bg = isLight ? "#ffffff" : "#141414";
  const fg = isLight ? "#18181b" : "#ececec";
  const mu = isLight ? "#52525b" : "#9ca3af";
  const pad = 22;
  const vis = COMPARE_CURVES.filter(c => !c.hidden);
  const rowH = 20;
  const legendRows = Math.max(1, Math.ceil(vis.length / 2));
  const headH = 52 + legendRows * rowH + 10;

  const out = document.createElement("canvas");
  out.width = canvas.width + 2 * pad;
  out.height = canvas.height + headH + pad;
  const ctx = out.getContext("2d");
  ctx.fillStyle = bg;
  ctx.fillRect(0, 0, out.width, out.height);
  ctx.textBaseline = "top";
  ctx.fillStyle = fg;
  ctx.font = "700 18px 'Segoe UI', sans-serif";
  ctx.fillText("BenchSuite Viewer — Comparaison de courbes", pad, pad);
  ctx.fillStyle = mu;
  ctx.font = "400 12px 'Segoe UI', sans-serif";
  ctx.fillText(`${{vis.length}} courbe(s) · Axe X : ${{COMPARE_OPT.xMode === "percent" ? "Durée (%)" : "Temps (s)"}}`, pad, pad + 24);

  let lx = pad;
  let ly = pad + 48;
  ctx.font = "600 12px 'Segoe UI', sans-serif";
  vis.forEach(c => {{
    const txt = `${{c.label}}${{c.unit ? " (" + c.unit + ")" : ""}}`;
    const itemW = 30 + ctx.measureText(txt).width + 18;
    if (lx > pad && lx + itemW > out.width - pad) {{
      lx = pad;
      ly += rowH;
    }}
    ctx.fillStyle = c.color;
    ctx.fillRect(lx, ly + 6, 20, 3);
    ctx.fillStyle = fg;
    ctx.fillText(txt, lx + 26, ly);
    lx += itemW;
  }});
  ctx.drawImage(canvas, pad, Math.max(headH, ly + rowH + 6));

  out.toBlob(blob => {{
    if (!blob) return;
    const dl = () => {{
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "benchsuite_comparaison.png";
      document.body.appendChild(a);
      a.click();
      setTimeout(() => {{ URL.revokeObjectURL(a.href); a.remove(); }}, 0);
    }};
    if (downloadFlag || !(navigator.clipboard && window.ClipboardItem)) {{
      dl();
      return;
    }}
    navigator.clipboard.write([new ClipboardItem({{ "image/png": blob }})]).then(
      () => showCompareToast("Graphique copié dans le presse-papiers !"),
      () => dl()
    );
  }}, "image/png");
}}

function _downloadCsvText(filename, csvText) {{
  const blob = new Blob(["\\ufeff" + csvText], {{ type: "text/csv;charset=utf-8" }});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  setTimeout(() => {{ URL.revokeObjectURL(a.href); a.remove(); }}, 0);
}}

function _csvCell(v) {{
  const s = String(v ?? "");
  return /[;"\\r\\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}}

function exportCompareSummaryCsv() {{
  const rows = _computeCompareSummaryRows();
  if (!rows.length) return;
  const header = ["Courbe", "Source", "Test", "Axe", "Unité", "Points", "Durée (s)", "Min", "Moy", "Max", "Dernier", "Verdict", "Matériel"];
  const lines = [header.map(_csvCell).join(";")];
  rows.forEach(r => {{
    lines.push([r.label, r.source, r.test, r.axis, r.unit, r.points, r.duration_s, r.min, r.avg, r.max, r.last, r.verdict, r.hwAlerts].map(_csvCell).join(";"));
  }});
  _downloadCsvText("benchsuite_comparaison_synthese.csv", lines.join("\\r\\n"));
}}

function exportCompareCsv() {{
  const active = COMPARE_CURVES.filter(c => !c.hidden);
  if (!active.length) return;
  const seriesPts = active.map(c => {{
    const res = _resolveCurveSeries(c);
    const pts = res ? _buildPointsForCurve(res.curve, COMPARE_OPT.xMode) : [];
    return {{ curve: c, pts }};
  }});
  const maxRows = Math.max(...seriesPts.map(s => s.pts.length), 0);
  const xHdr = COMPARE_OPT.xMode === "percent" ? "x_pct" : "t_s";
  const header = [];
  seriesPts.forEach(s => {{
    header.push(`${{s.curve.label}} [${{xHdr}}]`);
    header.push(`${{s.curve.label}}${{s.curve.unit ? " (" + s.curve.unit + ")" : ""}}`);
  }});
  const lines = [header.map(_csvCell).join(";")];
  for (let i = 0; i < maxRows; i++) {{
    const row = [];
    seriesPts.forEach(s => {{
      const p = s.pts[i];
      row.push(p ? p.x.toFixed(3) : "");
      row.push(p ? p.y : "");
    }});
    lines.push(row.map(_csvCell).join(";"));
  }}
  _downloadCsvText("benchsuite_comparaison_courbes.csv", lines.join("\\r\\n"));
}}

async function previewFile(relPath) {{
  const resp = await fetch(`/api/preview?path=${{encodeURIComponent(relPath)}}`);
  if (!resp.ok) return;
  const d = await resp.json();
  const body = renderPreviewHtmlBlock(d);
  document.getElementById("view-preview").innerHTML = `
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px">
        <div style="display:flex;align-items:center;gap:10px">
          <button onclick="switchTab('files')">← Retour aux fichiers</button>
          <h3 style="margin:0">${{esc(relPath)}}</h3>
        </div>
        <a class="btn" download href="/api/file?path=${{encodeURIComponent(relPath)}}">⬇ Télécharger le fichier</a>
      </div>
      ${{body}}
    </div>`;
  document.getElementById("tabPreviewBtn").classList.remove("hidden");
  switchTab("preview");
}}

let SQL_SCHEMA = null;
let SQL_LAST_RESULT = null;
let SQL_ACTIVE_OBJ = "";
const SQL_PRESETS = [
  {{ label: "Synthèse santé", sql: "SELECT exported_at, system_name, model, verdict_label, critical_faults_count, throttle_detected, gpu_hotspot_max_c, alerts_count, chassis_cover, hw_changes FROM v_reports_health ORDER BY exported_at DESC LIMIT 100;" }},
  {{ label: "GPU les plus chauds", sql: "SELECT system_name, gpu_label, temp_core_max_c, temp_hotspot_max_c, delta_hotspot_moy_c, temp_vram_max_c, power_moy_w, throttle_detected, ambient_temp, hw_changes FROM v_gpu_thermal ORDER BY temp_hotspot_max_c DESC LIMIT 100;" }},
  {{ label: "Throttling GPU", sql: "SELECT exported_at, system_name, gpu_label, temp_core_max_c, temp_hotspot_max_c, throttle_samples, fan_speed, chassis_cover, hw_changes FROM v_gpu_thermal WHERE throttle_detected = 1 ORDER BY exported_at DESC;" }},
  {{ label: "Alertes & erreurs", sql: "SELECT exported_at, system_name, severity, category, bench_name, title, device, description FROM v_top_alerts ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END, exported_at DESC LIMIT 200;" }},
  {{ label: "CPU0/CPU1 & disques", sql: "SELECT exported_at, system_name, sensor_label, category, value_max, value_avg, unit, ambient_temp, hw_changes FROM v_sensors_overview ORDER BY value_max DESC LIMIT 150;" }},
  {{ label: "Comparatif par modèle", sql: "SELECT COALESCE(NULLIF(model,''), '(non renseigné)') AS modele, COUNT(*) AS nb_rapports, SUM(CASE WHEN critical_faults_count > 0 OR failed_count > 0 THEN 1 ELSE 0 END) AS nb_en_erreur, SUM(throttle_detected) AS nb_throttle, ROUND(AVG(gpu_hotspot_max_c), 1) AS hotspot_moy_c, ROUND(MAX(gpu_hotspot_max_c), 1) AS hotspot_max_c FROM reports GROUP BY modele ORDER BY nb_rapports DESC;" }},
  {{ label: "Modifs physiques R&D", sql: "SELECT exported_at, system_name, model, board_product, chassis_cover, ambient_temp, fan_speed, hw_changes, verdict_label, gpu_hotspot_max_c FROM reports WHERE COALESCE(TRIM(hw_changes),'') <> '' ORDER BY exported_at DESC;" }},
];

async function renderSqlExplorer(forceSchema = false) {{
  const root = document.getElementById("view-sql");
  if (!root) return;
  if (!root.dataset.built) {{
    root.dataset.built = "1";
    const presetBtns = SQL_PRESETS.map((p, i) =>
      `<button type="button" onclick="applySqlPreset(${{i}})">${{esc(p.label)}}</button>`
    ).join("");
    root.innerHTML = `
      <div class="sql-layout">
        <aside class="card" style="padding:12px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
            <b style="font-size:13px">🗄 Tables &amp; vues SQL</b>
            <button type="button" style="font-size:11px;padding:3px 7px" onclick="loadSqlSchema(true)">↻</button>
          </div>
          <div id="sqlSchemaMeta" style="font-size:11px;color:var(--muted);margin-bottom:8px">Chargement…</div>
          <div id="sqlSchemaList"></div>
        </aside>
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:8px">
            <div>
              <h2 style="margin:0;font-size:16px">🗄 Explorateur SQL (lecture seule)</h2>
              <small style="color:var(--muted)">Requêtes <tt>SELECT</tt> / <tt>WITH</tt> / <tt>EXPLAIN</tt> directement sur <tt>benchsuite.db</tt> (protégé en lecture seule, délai 3 s).</small>
            </div>
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
              <label style="font-size:12px;color:var(--muted)">Limite :
                <select id="sqlLimitSel" style="padding:4px 6px">
                  <option value="100">100</option>
                  <option value="500" selected>500</option>
                  <option value="1000">1000</option>
                  <option value="2000">2000</option>
                </select>
              </label>
              <button type="button" class="btn-accent" onclick="runSqlQuery()">▶ Exécuter (Ctrl+Entrée)</button>
            </div>
          </div>
          <div class="sql-presets">${{presetBtns}}</div>
          <textarea id="sqlEditor" class="sql-editor" spellcheck="false" onkeydown="if((event.ctrlKey||event.metaKey)&&event.key==='Enter'){{event.preventDefault();runSqlQuery();}}">${{esc(SQL_PRESETS[0].sql)}}</textarea>
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-top:8px">
            <span id="sqlStatus" style="font-size:12px;color:var(--muted)">Prêt.</span>
            <div class="links">
              <button type="button" id="sqlExportCsvBtn" disabled onclick="exportSqlResult('csv')">⬇ Export CSV</button>
              <button type="button" id="sqlExportJsonBtn" disabled onclick="exportSqlResult('json')">⬇ Export JSON</button>
            </div>
          </div>
          <div id="sqlResultBox"></div>
        </div>
      </div>`;
  }}
  if (!SQL_SCHEMA || forceSchema) {{
    await loadSqlSchema(forceSchema);
  }}
  if (!SQL_LAST_RESULT) {{
    runSqlQuery();
  }}
}}

async function loadSqlSchema(force = false) {{
  const list = document.getElementById("sqlSchemaList");
  const meta = document.getElementById("sqlSchemaMeta");
  if (!list || !meta) return;
  if (force || !SQL_SCHEMA) {{
    try {{
      const res = await fetch("/api/sql_schema");
      SQL_SCHEMA = await res.json();
    }} catch (e) {{
      meta.textContent = "Erreur de lecture du schéma : " + e;
      return;
    }}
  }}
  meta.textContent = `Schéma v${{SQL_SCHEMA.schema_version}} · ${{SQL_SCHEMA.fts5_enabled ? "FTS5 actif" : "FTS5 indisponible"}} · journal ${{SQL_SCHEMA.journal_mode}}`;
  const objs = SQL_SCHEMA.objects || [];
  list.innerHTML = objs.map(o => {{
    const icon = o.type === "view" ? "👁" : (o.name === "reports_fts" ? "🔎" : "📋");
    const active = (SQL_ACTIVE_OBJ === o.name);
    const colsHtml = active && (o.columns || []).length
      ? `<div class="sql-schema-cols">${{o.columns.map(c => `${{esc(c.name)}} <span style="opacity:.6">${{esc(c.type || "")}}</span>`).join("<br>")}}</div>`
      : "";
    return `<div class="sql-schema-item ${{active ? "active" : ""}}" onclick="selectSqlObject(${{escJs(o.name)}})" title="Cliquer pour voir les colonnes et charger un aperçu">
      <span>${{icon}} <b>${{esc(o.name)}}</b></span>
      <span class="pill p-muted" style="font-size:10px;padding:1px 6px">${{o.row_count ?? "?"}}</span>
    </div>${{colsHtml}}`;
  }}).join("");
}}

function selectSqlObject(name) {{
  SQL_ACTIVE_OBJ = (SQL_ACTIVE_OBJ === name) ? "" : name;
  loadSqlSchema(false);
  const ed = document.getElementById("sqlEditor");
  if (ed && SQL_ACTIVE_OBJ) {{
    ed.value = `SELECT * FROM "${{name}}" LIMIT 100;`;
    runSqlQuery();
  }}
}}

function applySqlPreset(idx) {{
  const p = SQL_PRESETS[idx];
  const ed = document.getElementById("sqlEditor");
  if (!p || !ed) return;
  ed.value = p.sql;
  runSqlQuery();
}}

async function runSqlQuery() {{
  const ed = document.getElementById("sqlEditor");
  const st = document.getElementById("sqlStatus");
  const box = document.getElementById("sqlResultBox");
  const limEl = document.getElementById("sqlLimitSel");
  const bCsv = document.getElementById("sqlExportCsvBtn");
  const bJson = document.getElementById("sqlExportJsonBtn");
  if (!ed || !st || !box) return;
  const query = ed.value.trim();
  const limit = Number((limEl && limEl.value) || 500);
  st.textContent = "Exécution…";
  st.style.color = "var(--muted)";
  try {{
    const res = await fetch("/api/sql", {{
      method: "POST",
      headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ query, limit }}),
    }});
    const data = await res.json();
    if (!res.ok || data.error) {{
      SQL_LAST_RESULT = null;
      if (bCsv) bCsv.disabled = true;
      if (bJson) bJson.disabled = true;
      st.textContent = "⛔ " + (data.error || "Erreur SQL");
      st.style.color = "#f38ba8";
      box.innerHTML = "";
      return;
    }}
    SQL_LAST_RESULT = data;
    if (bCsv) bCsv.disabled = false;
    if (bJson) bJson.disabled = false;
    const trunc = data.truncated ? ` (tronqué à ${{data.limit}} lignes)` : "";
    st.textContent = `✓ ${{data.row_count}} ligne(s)${{trunc}} · ${{data.elapsed_ms}} ms`;
    st.style.color = "#a6e3a1";
    const cols = data.columns || [];
    if (!cols.length) {{
      box.innerHTML = `<p style="color:var(--muted);font-size:12px;margin-top:10px">Aucune colonne retournée.</p>`;
      return;
    }}
    const head = cols.map(c => `<th>${{esc(c)}}</th>`).join("");
    const body = (data.rows || []).map(row =>
      "<tr>" + row.map(v => `<td>${{v === null || v === undefined ? '<span style="color:var(--muted)">NULL</span>' : esc(String(v))}}</td>`).join("") + "</tr>"
    ).join("");
    box.innerHTML = `<div class="sql-table-wrap"><table><thead><tr>${{head}}</tr></thead><tbody>${{body}}</tbody></table></div>`;
  }} catch (e) {{
    st.textContent = "⛔ Erreur réseau : " + e;
    st.style.color = "#f38ba8";
  }}
}}

function exportSqlResult(fmt) {{
  const ed = document.getElementById("sqlEditor");
  const limEl = document.getElementById("sqlLimitSel");
  if (!ed) return;
  const q = encodeURIComponent(ed.value.trim());
  const lim = encodeURIComponent((limEl && limEl.value) || 500);
  window.location.href = `/api/sql_export?format=${{encodeURIComponent(fmt)}}&limit=${{lim}}&q=${{q}}`;
}}

async function rescanDir() {{
  const btn = document.getElementById("btnRescan");
  btn.disabled = true; btn.textContent = "⏳ Scan…";
  try {{
    await fetch("/api/rescan", {{ method: "POST" }});
    await loadOverview();
    SQL_SCHEMA = null;
    if (ACTIVE_TAB === "sql") await loadSqlSchema(true);
  }} finally {{
    btn.disabled = false; btn.textContent = "↻ Réindexer";
  }}
}}

loadOverview();
</script>
</body>
</html>"""


def export_static_catalog_html(
    db: BenchSuiteDB,
    q: str = "",
    verdict: str = "",
    anomaly: str = "",
    folder: str = "",
    include_subfolders: bool = True,
) -> str:
    """Génère un catalogue HTML autonome exportable (ouvrable sans serveur ni Python)."""
    ov = db.get_overview(q=q, verdict=verdict, anomaly=anomaly, folder=folder, include_subfolders=include_subfolders)
    rows_html = []
    for r in ov["reports"]:
        st = r["verdict_status"]
        col = "#a6e3a1" if st == "CONFORME" else "#f9e2af" if st == "A_VERIFIER" else "#f38ba8" if st == "NON_CONFORME" else "#9ca3af"
        rows_html.append(
            f"<tr><td>{_html.escape((r.get('exported_at') or '')[:16].replace('T', ' '))}</td>"
            f"<td><code>{_html.escape(r.get('dir_rel_path') or '.')}</code></td>"
            f"<td><b>{_html.escape(r.get('system_name') or '')}</b><br><small>{_html.escape(r.get('model') or '')}</small></td>"
            f"<td>{_html.escape(r.get('serial') or '—')}</td>"
            f"<td>{_html.escape(r.get('client') or '—')}</td>"
            f"<td style='color:{col};font-weight:700'>{_html.escape(r.get('verdict_label') or st)}</td>"
            f"<td>{r.get('gpu_hotspot_max_c') or r.get('gpu_temp_max_c') or '—'}</td>"
            f"<td>{r.get('critical_faults_count', 0)}</td>"
            f"<td>{r.get('ok_count', 0)}/{r.get('bench_count', 0)}</td>"
            f"<td><code>{_html.escape(r.get('rel_path') or '')}</code></td></tr>"
        )
    meta = ov.get("meta") or {}
    db_schema = _html.escape(str(meta.get("schema_version") or DB_SCHEMA_VERSION))
    db_viewer = _html.escape(str(meta.get("viewer_version") or VIEWER_VERSION))
    folder_note = f" · Dossier filtré : {_html.escape(folder)}" if folder else ""
    return (
        "<!DOCTYPE html><html lang='fr'><head><meta charset='utf-8'><title>Catalogue BenchSuite</title>"
        "<style>body{background:#0d0d0d;color:#ececec;font:13px 'Segoe UI',sans-serif;padding:24px}"
        "h1{color:#f97316}table{width:100%;border-collapse:collapse}th,td{border-bottom:1px solid #2a2a2a;padding:7px 9px;text-align:left}"
        "th{color:#f97316;background:#141414}</style></head><body>"
        f"<h1>Catalogue BenchSuite ({len(ov['reports'])} rapports)</h1>"
        f"<p>Viewer v{_html.escape(VIEWER_VERSION)} · BDD schéma v{db_schema} (indexée par v{db_viewer}) · "
        f"Source : {_html.escape(str(db.root_dir))}{folder_note} · Généré le {_dt.datetime.now():%Y-%m-%d %H:%M}</p>"
        "<table><thead><tr><th>Date</th><th>Dossier</th><th>Machine</th><th>N° Série</th><th>Client</th><th>Verdict</th>"
        "<th>T° max GPU</th><th>Pannes</th><th>Tests OK</th><th>Fichier source</th></tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody></table></body></html>"
    )


def make_handler(db: BenchSuiteDB):
    """Fabrique le gestionnaire HTTP lié strictement à `db`."""

    class ViewerHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(self, data: bytes, ctype: str, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, obj: Any, status: int = 200) -> None:
            self._send_bytes(json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            q1 = lambda k: (qs.get(k) or [""])[0]

            if parsed.path == "/":
                self._send_bytes(build_viewer_html().encode("utf-8"), "text/html; charset=utf-8")
                return

            if parsed.path == "/api/overview":
                self._send_json(db.get_overview(
                    q=q1("q"), verdict=q1("verdict"), anomaly=q1("anomaly"),
                    folder=q1("folder"), include_subfolders=(q1("subfolders") != "0"),
                ))
                return

            if parsed.path == "/api/machine":
                mkey = q1("key")
                rid_raw = q1("report_id")
                rid = int(rid_raw) if rid_raw.isdigit() else None
                det = db.get_machine_detail(mkey, report_id=rid)
                if not det:
                    self._send_json({"error": "Machine introuvable"}, 404)
                    return
                self._send_json(det)
                return

            if parsed.path.startswith("/api/report/"):
                try:
                    rid = int(parsed.path.rsplit("/", 1)[-1])
                except ValueError:
                    self._send_json({"error": "ID invalide"}, 400)
                    return
                det = db.get_report_detail(rid)
                if not det:
                    self._send_json({"error": "Rapport introuvable"}, 404)
                    return
                self._send_json(det)
                return

            if parsed.path == "/api/preview":
                rel = q1("path")
                target = _safe_resolve(db.root_dir, rel)
                if not target:
                    self._send_json({"error": "Fichier inaccessible"}, 404)
                    return
                ext = target.suffix.lower()
                kind = _classify_file(target)
                if ext == ".csv":
                    prev = _parse_csv_preview(target)
                    prev["mode"] = "csv"
                    self._send_json(prev)
                elif kind == "dmesg" or ext == ".log":
                    txt, _ = _read_text_auto(target, max_bytes=1_000_000)
                    lines = [{"text": ln, "is_err": bool(DMESG_ERR_RE.search(ln))} for ln in txt.splitlines()[:2500]]
                    self._send_json({"mode": "dmesg", "error_count": sum(1 for l in lines if l["is_err"]), "lines": lines})
                else:
                    txt, _ = _read_text_auto(target, max_bytes=1_000_000)
                    if ext == ".json":
                        try:
                            txt = json.dumps(json.loads(txt), indent=2, ensure_ascii=False)[:400_000]
                        except Exception:
                            pass
                    self._send_json({"mode": "text", "text": txt[:400_000]})
                return

            if parsed.path == "/api/file":
                rel = q1("path")
                target = _safe_resolve(db.root_dir, rel)
                if not target:
                    self._send_bytes(b"Fichier introuvable ou interdit", "text/plain; charset=utf-8", 404)
                    return
                ctype, _ = mimetypes.guess_type(target.name)
                if not ctype:
                    ctype = "application/octet-stream"
                elif ctype.startswith("text/") or ctype == "application/json":
                    ctype += "; charset=utf-8"
                self._send_bytes(target.read_bytes(), ctype)
                return

            if parsed.path == "/api/export_fleet_csv":
                ov = db.get_overview(
                    q=q1("q"), verdict=q1("verdict"), anomaly=q1("anomaly"),
                    folder=q1("folder"), include_subfolders=(q1("subfolders") != "0"),
                )
                buf = io.StringIO()
                cols = ["exported_at", "dir_rel_path", "system_name", "model", "serial", "client", "order_no", "operator",
                        "verdict_label", "bench_count", "ok_count", "failed_count", "critical_faults_count",
                        "gpu_temp_max_c", "gpu_hotspot_max_c", "throttle_detected", "pcie_anomalies_count",
                        "inventory_diffs_count", "rel_path"]
                w = csv.writer(buf, delimiter=";")
                w.writerow(cols)
                for r in ov["reports"]:
                    w.writerow([r.get(c, "") for c in cols])
                data = ("\ufeff" + buf.getvalue()).encode("utf-8")
                self._send_bytes(
                    data, "text/csv; charset=utf-8",
                    extra_headers={"Content-Disposition": 'attachment; filename="benchsuite_parc.csv"'},
                )
                return

            if parsed.path == "/api/export_catalog_html":
                doc = export_static_catalog_html(
                    db, q=q1("q"), verdict=q1("verdict"), anomaly=q1("anomaly"),
                    folder=q1("folder"), include_subfolders=(q1("subfolders") != "0"),
                )
                self._send_bytes(
                    doc.encode("utf-8"), "text/html; charset=utf-8",
                    extra_headers={"Content-Disposition": 'attachment; filename="benchsuite_catalogue.html"'},
                )
                return

            if parsed.path == "/api/sql_schema":
                try:
                    self._send_json(db.get_sql_schema())
                except Exception as exc:
                    self._send_json({"error": str(exc)}, 500)
                return

            if parsed.path == "/api/sql_export":
                fmt = (q1("format") or "csv").lower()
                query = q1("q")
                try:
                    lim = int(q1("limit") or 500)
                except ValueError:
                    lim = 500
                try:
                    res = db.execute_readonly_sql(query, max_rows=lim)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                if fmt == "json":
                    objs = [dict(zip(res["columns"], row)) for row in res["rows"]]
                    body = json.dumps(objs, ensure_ascii=False, indent=2).encode("utf-8")
                    self._send_bytes(
                        body, "application/json; charset=utf-8",
                        extra_headers={"Content-Disposition": 'attachment; filename="benchsuite_sql.json"'},
                    )
                else:
                    buf = io.StringIO()
                    w = csv.writer(buf, delimiter=";")
                    w.writerow(res["columns"])
                    for row in res["rows"]:
                        w.writerow(["" if v is None else v for v in row])
                    body = ("\ufeff" + buf.getvalue()).encode("utf-8")
                    self._send_bytes(
                        body, "text/csv; charset=utf-8",
                        extra_headers={"Content-Disposition": 'attachment; filename="benchsuite_sql.csv"'},
                    )
                return

            self._send_bytes(b"Not found", "text/plain; charset=utf-8", 404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/rescan":
                res = db.scan()
                self._send_json(res)
                return
            if parsed.path == "/api/sql":
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > 65536:
                    self._send_json({"error": "Requête invalide (taille hors limites)."}, 400)
                    return
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
                    query = str(payload.get("query") or "")
                    limit = int(payload.get("limit") or 500)
                except Exception:
                    self._send_json({"error": "Corps JSON invalide."}, 400)
                    return
                try:
                    self._send_json(db.execute_readonly_sql(query, max_rows=limit))
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                return
            self._send_json({"error": "Not found"}, 404)

    return ViewerHandler


def _config_file() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"))
    return base / "BenchSuiteViewer" / "config.json"


def _remember_dir(path: Path) -> None:
    try:
        cfg = _config_file()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"last_dir": str(path)}, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _choose_directory(arg_dir: Optional[str]) -> Optional[Path]:
    """Résout le dossier cible via CLI, sélecteur graphique Tkinter (Windows) ou saisie console."""
    if arg_dir:
        p = Path(arg_dir).expanduser()
        return p if p.is_dir() else None

    last = ""
    try:
        cfg = _config_file()
        if cfg.is_file():
            last = json.loads(cfg.read_text(encoding="utf-8")).get("last_dir", "")
    except Exception:
        last = ""

    # Boîte de dialogue native Windows/Linux si un affichage est disponible
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(
            title="Choisir le dossier contenant les rapports BenchSuite",
            initialdir=last if (last and os.path.isdir(last)) else os.path.expanduser("~"),
        )
        root.destroy()
        if chosen:
            return Path(chosen)
        return None
    except Exception:
        pass

    default_dir = last if (last and os.path.isdir(last)) else os.getcwd()
    try:
        entered = input(f"Dossier des rapports BenchSuite [{default_dir}] : ").strip()
    except EOFError:
        entered = ""
    target = Path(entered or default_dir).expanduser()
    return target if target.is_dir() else None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="BenchSuite Viewer — Indexeur SQLite et visionneuse web locale pour Windows/Linux"
    )
    parser.add_argument("dossier", nargs="?", help="Dossier contenant les rapports BenchSuite")
    parser.add_argument("--db", help="Chemin du fichier SQLite (défaut : <dossier>/benchsuite.db)")
    parser.add_argument("--port", type=int, default=0, help="Port HTTP local sur 127.0.0.1 (0 = automatique)")
    parser.add_argument("--scan-only", action="store_true", help="Met à jour benchsuite.db sans lancer le serveur")
    parser.add_argument("--export-html", metavar="FICHIER", help="Exporte un catalogue HTML autonome et quitte")
    parser.add_argument("--no-browser", action="store_true", help="Ne pas ouvrir automatiquement le navigateur")
    args = parser.parse_args(argv)

    root_dir = _choose_directory(args.dossier)
    if not root_dir or not root_dir.is_dir():
        print("Aucun dossier valide sélectionné. Arrêt.", file=sys.stderr)
        return 1

    _remember_dir(root_dir)
    db_path = Path(args.db).expanduser() if args.db else None
    try:
        db = BenchSuiteDB(root_dir, db_path=db_path)
    except (OSError, sqlite3.Error):
        fallback_db = _config_file().parent / "benchsuite.db"
        print(f"Dossier en lecture seule pour la BDD ; utilisation de : {fallback_db}")
        db = BenchSuiteDB(root_dir, db_path=fallback_db)
    stats = db.scan()
    print(
        f"BenchSuite Viewer v{VIEWER_VERSION} — BDD : {db.db_path} | "
        f"{stats['updated_reports']} rapport(s) mis à jour, {stats['updated_files']} fichier(s) indexé(s) en {stats['duration_ms']} ms."
    )

    if args.export_html:
        out = Path(args.export_html).expanduser()
        out.write_text(export_static_catalog_html(db), encoding="utf-8")
        print(f"Catalogue HTML autonome écrit : {out}")
        return 0

    if args.scan_only:
        return 0

    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(db))
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print(f"Interface locale disponible sur : {url}")
    print("Appuyez sur Ctrl+C pour fermer.")
    if not args.no_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nFermeture de BenchSuite Viewer.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(1)
