# -*- coding: utf-8 -*-
"""live_sensors.py — Collecte à la demande des capteurs matériels en temps réel.

Conçu spécifiquement pour l'onglet GTK4 « Capteurs temps réel » :
- **Strictement inactif tant que ``start()`` n'est pas appelé** (zéro thread, zéro sous-processus au démarrage).
- **Arrêt immédiat dès ``stop()``** (changement d'onglet ou fermeture fenêtre) : tout relevé déjà en vol
  est ignoré grâce au compteur de génération ``_gen``.
- **Multi-sources best-effort (sans root en priorité) :**
  - CPU par socket (``CPU0``, ``CPU1``…) : température, puissance RAPL/hwmon, fréquence, charge.
  - RAM : utilisation (Go / %) et températures DIMM (``jc42`` / ``spd5118``).
  - GPU multi-marques : NVIDIA (``nvidia-smi``), Intel (``xpu-smi`` / sysfs), AMD (sysfs ``drm/hwmon``),
    sans jamais confondre la température CPU avec celle d'un GPU.
  - Stockage : températures NVMe / SATA / HDD lues strictement sur ``/sys/block/<dev>/device/hwmon*``
    (un HDD ne lit jamais la sonde d'un NVMe).
  - Carte mère / Ventilateurs / Tensions : ``hwmon`` (RPM, tensions, courants, VRM/PSU/inlet).
  - BMC / IPMI / Redfish (optionnel, désactivé par défaut) : cadence douce (≥ 5 s) pour ménager le BMC.
"""

from __future__ import annotations

import csv
import glob
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple


# Ordre d'affichage des groupes dans l'UI (chauffe / puissance / composants critiques en tête)
GROUP_ORDER = ("cpu", "gpu", "storage", "ram", "board")
GROUP_LABELS = {
    "cpu": "CPU",
    "gpu": "GPU",
    "storage": "Stockage (SSD / HDD)",
    "ram": "Mémoire RAM",
    "board": "Carte mère / Ventilateurs / Tensions",
}

CAT_LABELS = {
    "temperature": ("Températures", "°C"),
    "power": ("Puissances", "W"),
    "fan": ("Ventilateurs", "RPM"),
    "load": ("Charge", "%"),
    "frequency": ("Fréquences", "MHz"),
    "voltage": ("Tensions", "V"),
    "current": ("Courants", "A"),
    "memory": ("Mémoire", "Go"),
}

_BOARD_TEMP_RE = re.compile(
    r"vrm|psu|ps\d|inlet|outlet|ambient|board|system|pch|mos|chipset|exhaust|front|rear|motherboard",
    re.I,
)
_CPU_CHIP_NAMES = {"coretemp", "k10temp", "zenpower", "fam15h_power", "cpu_thermal"}
_DIMM_CHIP_NAMES = {"jc42", "spd5118", "ee1004"}


@dataclass
class LiveSensorReading:
    """Relevé instantané d'un capteur avec suivi Min / Max sur la session d'observation."""

    key: str
    label: str
    group: str          # cpu | gpu | storage | ram | board
    category: str       # temperature | power | fan | load | frequency | voltage | current | memory
    value: float
    unit: str
    source: str
    min_val: float = 0.0
    max_val: float = 0.0
    alert: str = ""     # "" | "warn" | "crit"
    detail: str = ""


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except Exception:
        return ""


def _read_float(path: str) -> Optional[float]:
    txt = _read_text(path)
    if not txt:
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def _read_milli_c(path: str) -> Optional[float]:
    v = _read_float(path)
    if v is None:
        return None
    c = v / 1000.0 if abs(v) > 200.0 else v
    if 2.0 <= c <= 145.0:
        return round(c, 1)
    return None


def _fmt_value(val: float, unit: str) -> str:
    """Formate proprement une mesure selon son unité."""
    if unit in ("RPM", "MHz"):
        return f"{val:.0f} {unit}"
    if unit == "V":
        return f"{val:.3f} V"
    if unit in ("A",):
        return f"{val:.2f} A"
    return f"{val:.1f} {unit}".strip()


def _collect_cpu_readings(prev_state: dict) -> List[LiveSensorReading]:
    """Relève températures, puissances, fréquences et charges CPU par socket (CPU0, CPU1…)."""
    out: List[LiveSensorReading] = []
    try:
        from core import bench_sensors as bs
    except Exception:
        bs = None

    # 1. Températures par socket
    temps: List[float] = []
    if bs is not None:
        try:
            temps = [t for t in (bs._read_cpu_temps_per_socket() or []) if t and t > 0]
        except Exception:
            temps = []
    if not temps:
        for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            nm = _read_text(os.path.join(hw, "name")).lower()
            if nm in _CPU_CHIP_NAMES:
                tc = _read_milli_c(os.path.join(hw, "temp1_input"))
                if tc is not None:
                    temps.append(tc)
    for idx, tc in enumerate(temps):
        alert = "crit" if tc >= 95.0 else ("warn" if tc >= 85.0 else "")
        out.append(LiveSensorReading(
            key=f"cpu{idx}_temp",
            label=f"CPU{idx} — Température",
            group="cpu",
            category="temperature",
            value=round(float(tc), 1),
            unit="°C",
            source="hwmon",
            alert=alert,
        ))

    # 2. Puissances par socket (RAPL / hwmon)
    powers: List[float] = []
    if bs is not None:
        try:
            powers = [p for p in (bs._read_cpu_powers_per_socket(prev_state) or []) if p and p > 0]
        except Exception:
            powers = []
    for idx, pw in enumerate(powers):
        if 0.1 <= pw <= 5000.0:
            out.append(LiveSensorReading(
                key=f"cpu{idx}_power",
                label=f"CPU{idx} — Puissance",
                group="cpu",
                category="power",
                value=round(float(pw), 1),
                unit="W",
                source="rapl",
            ))

    # 3. Fréquences par socket
    freqs: List[float] = []
    if bs is not None:
        try:
            freqs = [f for f in (bs._read_cpu_freqs_per_socket() or []) if f and f > 0]
        except Exception:
            freqs = []
    for idx, fr in enumerate(freqs):
        out.append(LiveSensorReading(
            key=f"cpu{idx}_freq",
            label=f"CPU{idx} — Fréquence",
            group="cpu",
            category="frequency",
            value=round(float(fr), 0),
            unit="MHz",
            source="cpufreq",
        ))

    # 4. Charge CPU globale via /proc/stat (delta entre deux ticks, sans appel bloquant)
    try:
        line = _read_text("/proc/stat").splitlines()[0]
        parts = line.split()
        if parts and parts[0] == "cpu" and len(parts) >= 5:
            nums = [int(x) for x in parts[1:]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
            total = sum(nums)
            prev_cpu = prev_state.get("proc_stat")
            prev_state["proc_stat"] = (idle, total)
            if prev_cpu is not None and total > prev_cpu[1]:
                d_idle = idle - prev_cpu[0]
                d_tot = total - prev_cpu[1]
                pct = max(0.0, min(100.0, (1.0 - d_idle / float(d_tot)) * 100.0))
                out.append(LiveSensorReading(
                    key="cpu_load_total",
                    label="CPU — Charge globale",
                    group="cpu",
                    category="load",
                    value=round(pct, 1),
                    unit="%",
                    source="proc",
                ))
    except Exception:
        pass

    return out


def _collect_ram_readings() -> List[LiveSensorReading]:
    """Relève l'utilisation RAM (/proc/meminfo) et les températures DIMM (hwmon)."""
    out: List[LiveSensorReading] = []
    try:
        info: Dict[str, float] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                    info[parts[0]] = float(parts[1])
        tot_kb = info.get("MemTotal:", 0.0)
        avail_kb = info.get("MemAvailable:", 0.0)
        if tot_kb > 0:
            used_gb = (tot_kb - avail_kb) / (1024.0 * 1024.0)
            tot_gb = tot_kb / (1024.0 * 1024.0)
            pct = (used_gb / tot_gb) * 100.0 if tot_gb > 0 else 0.0
            out.append(LiveSensorReading(
                key="ram_used_gb",
                label="RAM — Utilisée",
                group="ram",
                category="memory",
                value=round(used_gb, 1),
                unit="Go",
                source="meminfo",
                detail=f"{pct:.0f} % sur {tot_gb:.1f} Go",
                alert="warn" if pct >= 92.0 else "",
            ))
    except Exception:
        pass

    dimm_idx = 0
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        nm = _read_text(os.path.join(hw, "name")).lower()
        if nm not in _DIMM_CHIP_NAMES and "dimm" not in nm:
            continue
        tc = _read_milli_c(os.path.join(hw, "temp1_input"))
        if tc is not None:
            lbl = _read_text(os.path.join(hw, "temp1_label")) or f"DIMM {dimm_idx}"
            out.append(LiveSensorReading(
                key=f"ram_dimm_{dimm_idx}_temp",
                label=f"RAM — {lbl}",
                group="ram",
                category="temperature",
                value=tc,
                unit="°C",
                source="hwmon",
                alert="warn" if tc >= 75.0 else "",
            ))
            dimm_idx += 1
    return out


def _collect_gpu_readings() -> List[LiveSensorReading]:
    """Relève tous les GPU (NVIDIA, Intel xpu-smi, AMD/Intel sysfs) sans jamais lire le CPU comme GPU."""
    out: List[LiveSensorReading] = []
    seen_bus = set()

    # 1. NVIDIA via nvidia-smi (un seul appel rapide pour tous les GPU)
    try:
        from core.safety import nvidia_smi_usable
        has_nv = nvidia_smi_usable()
    except Exception:
        has_nv = False

    if has_nv:
        try:
            r = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=index,pci.bus_id,temperature.gpu,power.draw,utilization.gpu,clocks.gr,clocks.mem,fan.speed,clocks_throttle_reasons.hw_thermal_slowdown",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True, text=True, timeout=3,
            )
            if r.returncode == 0 and r.stdout.strip():
                for line in r.stdout.strip().splitlines():
                    p = [x.strip() for x in line.split(",")]
                    if len(p) < 7:
                        continue
                    try:
                        gid = int(p[0])
                    except ValueError:
                        continue
                    bus = p[1].lower().replace("00000000:", "0000:")
                    seen_bus.add(bus)
                    throttled = len(p) >= 9 and p[8].lower() == "active"

                    def _pf(s: str) -> Optional[float]:
                        try:
                            return float(s)
                        except Exception:
                            return None

                    t_core = _pf(p[2])
                    if t_core is not None and 2.0 <= t_core <= 140.0:
                        out.append(LiveSensorReading(
                            key=f"gpu{gid}_temp",
                            label=f"GPU {gid} — Cœur",
                            group="gpu",
                            category="temperature",
                            value=round(t_core, 1),
                            unit="°C",
                            source="nvidia",
                            alert="crit" if (throttled or t_core >= 90.0) else ("warn" if t_core >= 82.0 else ""),
                            detail="Throttling thermique actif !" if throttled else "",
                        ))
                    pw = _pf(p[3])
                    if pw is not None and pw > 0:
                        out.append(LiveSensorReading(
                            key=f"gpu{gid}_power",
                            label=f"GPU {gid} — Puissance",
                            group="gpu",
                            category="power",
                            value=round(pw, 1),
                            unit="W",
                            source="nvidia",
                        ))
                    ut = _pf(p[4])
                    if ut is not None and 0.0 <= ut <= 100.0:
                        out.append(LiveSensorReading(
                            key=f"gpu{gid}_util",
                            label=f"GPU {gid} — Charge",
                            group="gpu",
                            category="load",
                            value=round(ut, 0),
                            unit="%",
                            source="nvidia",
                        ))
                    fgr = _pf(p[5])
                    if fgr is not None and fgr > 0:
                        out.append(LiveSensorReading(
                            key=f"gpu{gid}_freq_gr",
                            label=f"GPU {gid} — Fréq. GPU",
                            group="gpu",
                            category="frequency",
                            value=round(fgr, 0),
                            unit="MHz",
                            source="nvidia",
                        ))
        except Exception:
            pass

    # 2. Intel via core/intel_gpu.py si présent
    try:
        from core.intel_gpu import poll_intel_gpu_live
        intel_rows = poll_intel_gpu_live() or []
    except Exception:
        intel_rows = []
    for row in intel_rows:
        gid = row.get("index", 0)
        bus = str(row.get("pci_bus", "")).lower()
        if bus and bus in seen_bus:
            continue
        if bus:
            seen_bus.add(bus)
        if row.get("temp_c"):
            out.append(LiveSensorReading(
                key=f"gpu{gid}_intel_temp",
                label=f"GPU {gid} Intel — Cœur",
                group="gpu",
                category="temperature",
                value=round(float(row["temp_c"]), 1),
                unit="°C",
                source="xpu-smi",
            ))
        if row.get("power_w"):
            out.append(LiveSensorReading(
                key=f"gpu{gid}_intel_power",
                label=f"GPU {gid} Intel — Puissance",
                group="gpu",
                category="power",
                value=round(float(row["power_w"]), 1),
                unit="W",
                source="xpu-smi",
            ))

    # 3. AMD / Intel repli sysfs (/sys/class/drm/card*/device/hwmon*)
    idx = len(seen_bus)
    for card in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
        base = os.path.basename(card)
        if "-" in base:
            continue
        dev_dir = os.path.join(card, "device")
        vendor = _read_text(os.path.join(dev_dir, "vendor")).lower()
        if vendor not in ("0x1002", "0x8086", "0x10de"):
            continue
        try:
            bus = os.path.basename(os.path.realpath(dev_dir)).lower()
        except Exception:
            bus = ""
        if bus and bus in seen_bus:
            continue
        if bus:
            seen_bus.add(bus)
        for hw in sorted(glob.glob(os.path.join(dev_dir, "hwmon", "hwmon*"))):
            tc = _read_milli_c(os.path.join(hw, "temp1_input"))
            if tc is not None:
                out.append(LiveSensorReading(
                    key=f"gpu{idx}_sys_temp",
                    label=f"GPU {idx} — Cœur",
                    group="gpu",
                    category="temperature",
                    value=tc,
                    unit="°C",
                    source="hwmon",
                    alert="warn" if tc >= 85.0 else "",
                ))
            hs = _read_milli_c(os.path.join(hw, "temp2_input"))
            if hs is not None:
                out.append(LiveSensorReading(
                    key=f"gpu{idx}_sys_hotspot",
                    label=f"GPU {idx} — Hotspot",
                    group="gpu",
                    category="temperature",
                    value=hs,
                    unit="°C",
                    source="hwmon",
                    alert="crit" if hs >= 105.0 else ("warn" if hs >= 95.0 else ""),
                ))
            pw_uw = _read_float(os.path.join(hw, "power1_average")) or _read_float(os.path.join(hw, "power1_input"))
            if pw_uw is not None and pw_uw > 0:
                pw = pw_uw / 1e6 if pw_uw > 10000 else pw_uw
                if 0.5 <= pw <= 2000.0:
                    out.append(LiveSensorReading(
                        key=f"gpu{idx}_sys_power",
                        label=f"GPU {idx} — Puissance",
                        group="gpu",
                        category="power",
                        value=round(pw, 1),
                        unit="W",
                        source="hwmon",
                    ))
            rpm = _read_float(os.path.join(hw, "fan1_input"))
            if rpm is not None and 0 < rpm <= 25000:
                out.append(LiveSensorReading(
                    key=f"gpu{idx}_sys_fan",
                    label=f"GPU {idx} — Ventilateur",
                    group="gpu",
                    category="fan",
                    value=round(rpm, 0),
                    unit="RPM",
                    source="hwmon",
                ))
        idx += 1

    return out


def _collect_storage_readings() -> List[LiveSensorReading]:
    """Relève la température des disques NVMe/SATA/HDD strictement sur /sys/block/<dev>/device/hwmon*."""
    out: List[LiveSensorReading] = []
    if not os.path.isdir("/sys/block"):
        return out
    for dev in sorted(os.listdir("/sys/block")):
        if dev.startswith(("loop", "ram", "dm-", "sr", "zram", "md")):
            continue
        bdir = os.path.join("/sys/block", dev)
        rot = _read_text(os.path.join(bdir, "queue", "rotational")) == "1"
        media = "HDD" if (rot and not dev.startswith("nvme")) else "SSD"
        tc = None
        for pat in (
            os.path.join(bdir, "device", "hwmon", "hwmon*", "temp1_input"),
            os.path.join(bdir, "device", "hwmon*", "temp1_input"),
        ):
            for p in sorted(glob.glob(pat)):
                tc = _read_milli_c(p)
                if tc is not None:
                    break
            if tc is not None:
                break
        if tc is not None:
            warn_th = 50.0 if media == "HDD" else 70.0
            crit_th = 60.0 if media == "HDD" else 80.0
            out.append(LiveSensorReading(
                key=f"disk_{dev}_temp",
                label=f"[{media}] {dev} — Température",
                group="storage",
                category="temperature",
                value=tc,
                unit="°C",
                source="hwmon",
                alert="crit" if tc >= crit_th else ("warn" if tc >= warn_th else ""),
            ))
    return out


def _collect_board_readings(include_bmc: bool, bmc_cache: dict, bmc_min_interval: float = 5.0) -> List[LiveSensorReading]:
    """Relève ventilateurs, tensions, courants et températures carte mère (hwmon + BMC optionnel)."""
    out: List[LiveSensorReading] = []
    seen = set()
    try:
        from core import telemetry_aggregator as ta
        from core.electrical import rail_nominal, TRUSTED_SOURCES
    except Exception:
        return out

    metrics = []
    try:
        metrics.extend(ta.collect_hwmon_telemetry() or [])
    except Exception:
        pass

    if include_bmc:
        now = time.time()
        last_t = bmc_cache.get("ts", 0.0)
        if now - last_t >= bmc_min_interval:
            bmc_items = []
            for fn in (ta.collect_ipmi_telemetry, ta.collect_dcmi_power_telemetry, ta.collect_redfish_telemetry):
                try:
                    bmc_items.extend(fn() or [])
                except Exception:
                    continue
            bmc_cache["ts"] = now
            bmc_cache["items"] = bmc_items
        metrics.extend(bmc_cache.get("items") or [])

    for m in metrics:
        if m.value is None or m.source == "nvidia":
            continue
        if m.category == "temperature" and not _BOARD_TEMP_RE.search(m.name or ""):
            continue
        if m.category not in ("fan", "voltage", "current", "power", "temperature"):
            continue
        slug = re.sub(r"[^a-z0-9]+", "_", f"{m.source}_{m.name}".lower()).strip("_")
        key = f"board_{slug}"
        if key in seen:
            continue
        seen.add(key)

        alert = ""
        detail = ""
        if m.category == "voltage":
            nom = rail_nominal(m.name, float(m.value))
            if nom and m.source in TRUSTED_SOURCES:
                dev = abs(float(m.value) - nom[0]) / nom[0] * 100.0
                if dev > 5.0:
                    alert = "warn"
                    detail = f"écart {dev:.1f} % vs {nom[0]:g} V"

        out.append(LiveSensorReading(
            key=key,
            label=m.name,
            group="board",
            category=m.category,
            value=float(m.value),
            unit=m.unit or "",
            source=m.source,
            alert=alert,
            detail=detail,
        ))
    return out


class LiveSensorCollector:
    """Gestionnaire de collecte à la demande (thread daemon actif UNIQUEMENT entre start() et stop())."""

    def __init__(self, on_update: Optional[Callable[[List[LiveSensorReading], dict], None]] = None,
                 interval_s: float = 2.0, include_bmc: bool = False, max_points: int = 180):
        self._on_update = on_update
        self._interval_s = max(0.5, float(interval_s))
        self._include_bmc = bool(include_bmc)
        self._max_points = max(30, int(max_points))

        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active = False
        self._gen = 0
        self._t0 = 0.0

        self._prev_cpu_state: dict = {}
        self._bmc_cache: dict = {}
        self._min_max: Dict[str, Tuple[float, float]] = {}
        self._history_t: List[float] = []
        self._history_vals: Dict[str, List[Optional[float]]] = {}
        self._meta: Dict[str, Tuple[str, str, str]] = {}  # key -> (label, category, unit)
        self._latest: List[LiveSensorReading] = []

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def set_interval(self, interval_s: float) -> None:
        with self._lock:
            self._interval_s = max(0.5, float(interval_s))

    def set_include_bmc(self, enabled: bool) -> None:
        with self._lock:
            self._include_bmc = bool(enabled)
            if not enabled:
                self._bmc_cache.clear()

    def reset_stats(self) -> None:
        """Réinitialise Min/Max et l'historique des courbes en direct."""
        with self._lock:
            self._min_max.clear()
            self._history_t.clear()
            self._history_vals.clear()
            self._t0 = time.time()

    def start(self) -> None:
        """Démarre la boucle de collecte (sans effet si déjà active)."""
        with self._lock:
            if self._active:
                return
            self._active = True
            self._gen += 1
            gen = self._gen
            if self._t0 <= 0.0:
                self._t0 = time.time()
            self._stop_ev = threading.Event()
            stop_ev = self._stop_ev
            self._thread = threading.Thread(
                target=self._loop, args=(gen, stop_ev), daemon=True, name="benchsuite-live-sensors"
            )
            self._thread.start()

    def stop(self) -> None:
        """Arrête immédiatement le polling et invalide tout relevé en vol."""
        with self._lock:
            if not self._active:
                return
            self._active = False
            self._gen += 1
            self._stop_ev.set()

    def collect_once(self) -> Tuple[List[LiveSensorReading], dict]:
        """Effectue une passe de collecte synchrone et met à jour Min/Max + historique."""
        with self._lock:
            include_bmc = self._include_bmc
            if self._t0 <= 0.0:
                self._t0 = time.time()
            t_rel = round(time.time() - self._t0, 1)

        readings: List[LiveSensorReading] = []
        readings.extend(_collect_cpu_readings(self._prev_cpu_state))
        readings.extend(_collect_gpu_readings())
        readings.extend(_collect_storage_readings())
        readings.extend(_collect_ram_readings())
        readings.extend(_collect_board_readings(include_bmc, self._bmc_cache))

        with self._lock:
            n_prev = len(self._history_t)
            self._history_t.append(t_rel)
            seen_keys = set()

            for r in readings:
                seen_keys.add(r.key)
                mn, mx = self._min_max.get(r.key, (r.value, r.value))
                mn = min(mn, r.value)
                mx = max(mx, r.value)
                self._min_max[r.key] = (mn, mx)
                r.min_val = mn
                r.max_val = mx
                self._meta[r.key] = (r.label, r.category, r.unit)

                arr = self._history_vals.setdefault(r.key, [None] * n_prev)
                if len(arr) < n_prev:
                    arr.extend([None] * (n_prev - len(arr)))
                arr.append(r.value)

            # Garder toutes les séries alignées avec _history_t
            for k, arr in self._history_vals.items():
                if k not in seen_keys:
                    arr.append(None)

            # Fenêtre glissante bornée en mémoire
            if len(self._history_t) > self._max_points:
                drop = len(self._history_t) - self._max_points
                del self._history_t[:drop]
                for arr in self._history_vals.values():
                    del arr[:drop]

            self._latest = list(readings)
            history_snap = {
                "t": list(self._history_t),
                "series": {k: list(v) for k, v in self._history_vals.items()},
                "meta": dict(self._meta),
            }

        return readings, history_snap

    def _loop(self, gen: int, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            started = time.time()
            try:
                readings, hist = self.collect_once()
            except Exception:
                readings, hist = [], {"t": [], "series": {}, "meta": {}}

            with self._lock:
                valid = self._active and self._gen == gen
                cb = self._on_update
                iv = self._interval_s

            if valid and cb is not None:
                try:
                    cb(readings, hist)
                except Exception:
                    pass

            wait_s = max(0.15, iv - (time.time() - started))
            stop_ev.wait(wait_s)

    def export_snapshot(self, out_dir: str) -> Tuple[str, str]:
        """Exporte l'instantané courant + Min/Max en JSON et CSV dans out_dir."""
        os.makedirs(out_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        with self._lock:
            rows = [asdict(r) for r in self._latest]
            hist = {
                "t": list(self._history_t),
                "series": {k: list(v) for k, v in self._history_vals.items()},
            }
        json_path = os.path.join(out_dir, f"benchsuite_sensors_{ts}.json")
        csv_path = os.path.join(out_dir, f"benchsuite_sensors_{ts}.csv")

        payload = {
            "exported_at": datetime.now().isoformat(),
            "sensor_count": len(rows),
            "sensors": rows,
            "history": hist,
        }
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        with open(csv_path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["groupe", "categorie", "capteur", "valeur", "min", "max", "unite", "source", "alerte", "detail"])
            for r in rows:
                w.writerow([
                    r["group"], r["category"], r["label"], r["value"],
                    r["min_val"], r["max_val"], r["unit"], r["source"],
                    r["alert"], r["detail"],
                ])
        return json_path, csv_path
