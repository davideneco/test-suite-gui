# -*- coding: utf-8 -*-
"""
identity.py — Identité de la machine testée (serveur, châssis, carte mère, numéros de série).

Enchaîne plusieurs sources par ordre de fiabilité (best-effort, jamais d'exception) :
1. `/sys/class/dmi/id/*` (lecture sans privilège).
2. `dmidecode -s <champ>` (`sudo -n` ou session privilégiée active, sinon direct).
3. `ipmitool fru print` (EEPROM FRU BMC — très fiable en R&D quand le DMI est vierge).
4. `hostnamectl` / `socket.gethostname()` pour le nom d'hôte.

Les valeurs génériques des constructeurs (« To Be Filled By O.E.M. », « Default string »…)
sont systématiquement filtrées.
"""

import os
import re
import shutil
import socket
import subprocess
from typing import Dict, List, Tuple

_JUNK = {
    "", "default string", "to be filled by o.e.m.", "to be filled by oem",
    "not specified", "none", "n/a", "na", "0", "system serial number",
    "system product name", "unknown", "not applicable", "serial number",
    "base board serial number", "chassis serial number", "product serial",
    "product name", "chassis serial", "board serial", "board product",
    "123456789", "0123456789", "xxxxxxxxxx", "unspecified", "null", "oem",
    "system manufacturer", "base board manufacturer", "chassis manufacturer",
    "empty", "filled by o.e.m.", "tbd",
}
_DMI = "/sys/class/dmi/id"

_FRU_FIELD_MAP = {
    "chassis serial": "chassis_serial",
    "chassis type": "chassis_type",
    "board mfg": "board_vendor",
    "board product": "board_product",
    "board serial": "board_serial",
    "product manufacturer": "vendor",
    "product name": "model",
    "product serial": "serial",
}


def _clean(v: str) -> str:
    """Nettoie une chaîne DMI/FRU et rejette les valeurs factices ou vides."""
    v = (v or "").strip()
    if not v or v.lower() in _JUNK:
        return ""
    if re.fullmatch(r"[0 ._\-xX*]+", v):
        return ""
    return v


def _read_dmi(name: str) -> str:
    try:
        with open(os.path.join(_DMI, name), encoding="utf-8", errors="ignore") as f:
            return _clean(f.read())
    except Exception:
        return ""


def _run_cmd_variants(args: List[str], timeout: int = 6) -> Tuple[int, str]:
    """Essaie une commande via sudo -n (si disponible), puis directement."""
    cmds = [args]
    if shutil.which("sudo"):
        cmds.insert(0, ["sudo", "-n"] + args)
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0 and (r.stdout or "").strip():
                return 0, r.stdout
        except Exception:
            continue
    return -1, ""


def _dmidecode(keyword: str) -> str:
    if not shutil.which("dmidecode"):
        return ""
    rc, out = _run_cmd_variants(["dmidecode", "-s", keyword], timeout=6)
    if rc == 0:
        lines = [l for l in out.splitlines() if l.strip() and not l.startswith("#")]
        if lines:
            return _clean(lines[0])
    return ""


def parse_ipmi_fru(raw_output: str) -> Dict[str, str]:
    """Parse la sortie de `ipmitool fru print` en privilégiant le FRU principal (ID 0 / Builtin).

    Retourne un dictionnaire contenant les clés reconnues :
    vendor, model, serial, chassis_serial, board_vendor, board_product, board_serial.
    """
    sections: List[Tuple[str, Dict[str, str]]] = []
    cur_header = ""
    cur_data: Dict[str, str] = {}

    for raw_line in (raw_output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith("fru device description"):
            if cur_data:
                sections.append((cur_header, cur_data))
            cur_header = line.split(":", 1)[1].strip() if ":" in line else line
            cur_data = {}
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        target = _FRU_FIELD_MAP.get(key.strip().lower())
        if not target:
            continue
        cleaned = _clean(val)
        if cleaned and target not in cur_data:
            cur_data[target] = cleaned

    if cur_data:
        sections.append((cur_header, cur_data))

    if not sections:
        return {}

    # Priorité : Builtin FRU Device (ID 0), puis premier ID 0, puis sections non-PSU/non-ventilateur, puis le reste
    def _rank(item: Tuple[str, Dict[str, str]]) -> Tuple[int, int]:
        hdr = item[0].lower()
        if "builtin" in hdr and "id 0" in hdr:
            return (0, 0)
        if "(id 0)" in hdr or hdr.startswith("id 0"):
            return (1, 0)
        if any(w in hdr for w in ("psu", "pwr", "power", "fan", "dimm", "riser", "nvme", "hdd", "ssd", "nic")):
            return (3, 0)
        return (2, 0)

    ordered = sorted(sections, key=_rank)
    merged: Dict[str, str] = {}
    for hdr, data in ordered:
        hdr_low = hdr.lower()
        is_aux = any(w in hdr_low for w in ("psu", "pwr", "power", "fan", "dimm", "riser", "nvme", "hdd", "ssd", "nic"))
        # Ne jamais récupérer le numéro de série d'une alimentation/riser comme identité serveur
        for k, v in data.items():
            if is_aux and k in ("vendor", "model", "serial", "chassis_serial", "board_vendor", "board_product", "board_serial"):
                continue
            if k not in merged:
                merged[k] = v
    return merged


def _collect_ipmi_fru() -> Dict[str, str]:
    """Lit `ipmitool fru print` en best-effort (sans bloquer si BMC absent ou non autorisé)."""
    if not shutil.which("ipmitool"):
        return {}
    rc, out = _run_cmd_variants(["ipmitool", "fru", "print"], timeout=8)
    if rc != 0 or not out:
        return {}
    return parse_ipmi_fru(out)


def _collect_hostname() -> str:
    try:
        h = _clean(socket.gethostname())
        if h and h.lower() != "localhost":
            return h
    except Exception:
        pass
    if shutil.which("hostnamectl"):
        try:
            r = subprocess.run(["hostnamectl", "--static"], capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                return _clean(r.stdout)
        except Exception:
            pass
    return ""


def collect_identity(include_fru: bool = True) -> Dict:
    """Collecte l'identité complète de la machine et indique la source de chaque champ.

    Retourne :
        {
            "vendor", "model", "serial",
            "chassis_serial", "board_vendor", "board_product", "board_serial",
            "bios", "hostname",
            "sources": {champ: "DMI" | "dmidecode" | "IPMI FRU" | "hostname"},
        }
    """
    sources: Dict[str, str] = {}
    ident: Dict = {
        "vendor": "",
        "model": "",
        "serial": "",
        "chassis_serial": "",
        "board_vendor": "",
        "board_product": "",
        "board_serial": "",
        "bios": "",
        "hostname": "",
        "sources": sources,
    }

    def _fill(field: str, value: str, src: str) -> None:
        if not ident.get(field) and value:
            ident[field] = value
            sources[field] = src

    # 1. sysfs DMI (rapide, sans root)
    dmi_map = (
        ("vendor", "sys_vendor"),
        ("model", "product_name"),
        ("serial", "product_serial"),
        ("board_vendor", "board_vendor"),
        ("board_product", "board_name"),
        ("board_serial", "board_serial"),
        ("chassis_serial", "chassis_serial"),
        ("bios", "bios_version"),
    )
    for field, fname in dmi_map:
        _fill(field, _read_dmi(fname), "DMI")

    # 2. dmidecode uniquement pour les champs encore manquants
    dmi_cmd_map = (
        ("vendor", "system-manufacturer"),
        ("model", "system-product-name"),
        ("serial", "system-serial-number"),
        ("board_vendor", "baseboard-manufacturer"),
        ("board_product", "baseboard-product-name"),
        ("board_serial", "baseboard-serial-number"),
        ("chassis_serial", "chassis-serial-number"),
        ("bios", "bios-version"),
    )
    for field, kw in dmi_cmd_map:
        if not ident.get(field):
            _fill(field, _dmidecode(kw), "dmidecode")

    # 3. IPMI FRU (EEPROM BMC) si au moins une info clé manque encore
    key_fields = ("vendor", "model", "serial", "chassis_serial", "board_product", "board_serial")
    if include_fru and any(not ident.get(k) for k in key_fields):
        fru = _collect_ipmi_fru()
        for field in key_fields:
            _fill(field, fru.get(field, ""), "IPMI FRU")

    # 4. Nom d'hôte (toujours renseigné séparément)
    hn = _collect_hostname()
    if hn:
        _fill("hostname", hn, "hostname")

    return ident


def best_serial(ident: Dict) -> str:
    """Numéro de série le plus pertinent : système, sinon châssis, sinon carte mère."""
    if not isinstance(ident, dict):
        return ""
    return ident.get("serial") or ident.get("chassis_serial") or ident.get("board_serial") or ""


def format_identity_sources(ident: Dict) -> str:
    """Résumé lisible des sources utilisées (ex. « DMI, IPMI FRU »)."""
    if not isinstance(ident, dict):
        return ""
    srcs = ident.get("sources") or {}
    uniq = []
    for v in srcs.values():
        if v and v not in uniq:
            uniq.append(v)
    return ", ".join(uniq)
