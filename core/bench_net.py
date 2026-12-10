# -*- coding: utf-8 -*-
"""Benchmarks réseau iperf3 (TCP et UDP) avec détection de boucle locale."""

import json
import os
import re
import signal
import subprocess
import threading
import time

from core.bench_utils import (
    BenchmarkResult,
    ProgressCb,
    _run,
    get_system_info,
    tool_exists,
    with_fault_watch,
)

def _iperf3_common_metrics(data: dict, udp: bool = False) -> tuple[dict, float | None, str]:
    metrics = {}
    end = data.get("end") or {}
    start = data.get("start") or {}
    connected = start.get("connected") or []
    if connected:
        c0 = connected[0]
        for src, dst in [("local_host", "local_host"), ("remote_host", "remote_host"),
                         ("local_port", "local_port"), ("remote_port", "remote_port")]:
            if src in c0:
                metrics[dst] = c0[src]
    if "system_info" in start:
        metrics["iperf_system_info"] = start.get("system_info")

    if udp:
        s = end.get("sum") or end.get("sum_received") or end.get("sum_sent") or {}
        bps = s.get("bits_per_second")
        if bps is not None:
            metrics["debit_Mbit_s"] = round(float(bps) / 1e6, 2)
        for src, dst in [("jitter_ms", "jitter_ms"), ("lost_packets", "lost_packets"),
                         ("packets", "packets"), ("lost_percent", "lost_percent")]:
            if src in s:
                metrics[dst] = round(float(s[src]), 3) if isinstance(s[src], float) else s[src]
        score = metrics.get("debit_Mbit_s")
        unit = "Mbit/s"
    else:
        s = end.get("sum_received") or end.get("sum") or end.get("sum_sent") or {}
        s_rev = end.get("sum_received_bidir_reverse") or end.get("sum_sent_bidir_reverse") or {}
        bps = s.get("bits_per_second")
        bps_rev = s_rev.get("bits_per_second") if isinstance(s_rev, dict) else None
        if bps is not None and bps_rev is not None:
            tx_mbps = round(float(bps) / 1e6, 2)
            rx_mbps = round(float(bps_rev) / 1e6, 2)
            metrics["debit_tx_Mbit_s"] = tx_mbps
            metrics["debit_rx_Mbit_s"] = rx_mbps
            metrics["debit_Mbit_s"] = round(tx_mbps + rx_mbps, 2)
        elif bps is not None:
            metrics["debit_Mbit_s"] = round(float(bps) / 1e6, 2)
        rt = s.get("retransmits")
        if rt is None:                                   # TCP : les retransmissions sont côté émetteur (sum_sent)
            rt = (end.get("sum_sent") or {}).get("retransmits")
        rt_rev = (end.get("sum_sent_bidir_reverse") or {}).get("retransmits")
        if rt is not None or rt_rev is not None:
            metrics["retransmits"] = int(rt or 0) + int(rt_rev or 0)
            if rt_rev is not None:
                metrics["retransmits_tx"] = int(rt or 0)
                metrics["retransmits_rx"] = int(rt_rev or 0)
        cpu = end.get("cpu_utilization_percent") or {}
        for src, dst in [("host_total", "cpu_host_total_pct"), ("remote_total", "cpu_remote_total_pct")]:
            if src in cpu:
                metrics[dst] = round(float(cpu[src]), 2)
        score = metrics.get("debit_Mbit_s")
        unit = "Mbit/s"
    intervals = data.get("intervals") or []
    t_pts, bw_pts = [], []
    for idx, iv in enumerate(intervals):
        if not isinstance(iv, dict):
            continue
        sm = iv.get("sum")
        sm_rev = iv.get("sum_bidir_reverse")
        if not isinstance(sm, dict) and not isinstance(sm_rev, dict):
            continue
        bps_i = 0.0
        has_bps = False
        if isinstance(sm, dict) and sm.get("bits_per_second") is not None:
            bps_i += float(sm["bits_per_second"])
            has_bps = True
        if isinstance(sm_rev, dict) and sm_rev.get("bits_per_second") is not None:
            bps_i += float(sm_rev["bits_per_second"])
            has_bps = True
        if not has_bps:
            continue
        ref_sm = sm if isinstance(sm, dict) else sm_rev
        t_val = ref_sm.get("end", idx + 1)
        try:
            t_pts.append(round(float(t_val), 2))
            bw_pts.append(round(bps_i / 1e6, 2))
        except (TypeError, ValueError):
            continue
    if t_pts and bw_pts:
        metrics["series"] = {"t": t_pts, "net_mbps": bw_pts}
        metrics["series_t"] = t_pts
        metrics["intervals_count"] = len(bw_pts)
        if score is None:
            avg_bw = round(sum(bw_pts) / len(bw_pts), 2)
            metrics["debit_Mbit_s"] = avg_bw
            score = avg_bw
    return metrics, score, unit


def _iperf3_loopback(host: str, parsed: dict) -> str:
    """Raison pour laquelle un test iperf3 n'a PAS traversé le réseau (chaîne vide sinon) : l'adresse visée est celle de cette machine.
    Linux envoie alors le trafic par l'interface interne (lo) sans passer par le câble : le débit mesuré (souvent supérieur à la vitesse du lien)
    est celui de la machine, pas celui du réseau. Détecté par : adresse de bouclage, adresse locale = adresse distante (réponse d'iperf3), ou
    adresse visée portée par une interface de cette machine."""
    h = (host or "").strip().lower()
    local = str((parsed or {}).get("local_host") or "").strip()
    remote = str((parsed or {}).get("remote_host") or "").strip()
    mine = False
    if h == "localhost" or h.startswith("127.") or h == "::1":
        mine = True
    elif local and remote and local == remote:
        mine = True
    else:
        try:
            from core.iperf_server import local_addresses
            mine = h in {a["ip"] for a in local_addresses()}
        except Exception:
            pass
    if not mine:
        return ""
    return (f"l'adresse visée ({host}) est une adresse de CETTE machine : le trafic est passé par l'interface interne (lo), pas par le câble ; "
            "le débit mesuré n'est PAS celui du lien réseau. Lancez le client sur l'autre machine, avec l'adresse du serveur.")


def _iperf3_run(cmd: list, time_s: int, kill_event=None) -> tuple:
    """Lance un client iperf3 (JSON) sans blocage sur tampon pipe (>64 Ko) ; arrêt propre sur `kill_event`.
    Retourne (rc, stdout, stderr, arrêté_par_l_utilisateur)."""
    import tempfile
    f_out = f_err = None
    try:
        f_out = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
        f_err = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(cmd, stdout=f_out, stderr=f_err, text=True, start_new_session=True)
    except Exception as e:
        for fh in (f_out, f_err):
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
        return -1, "", str(e), False

    t0, killed, timed_out = time.time(), False, False
    try:
        while proc.poll() is None:
            if kill_event is not None and kill_event.is_set():
                killed = True
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    proc.kill()
                break
            if time.time() - t0 > time_s + 40:               # garde-fou : serveur muet / réseau coupé
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                break
            time.sleep(0.3)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        f_out.seek(0); out = f_out.read()
        f_err.seek(0); err = f_err.read()
    finally:
        for fh in (f_out, f_err):
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
    if timed_out:
        return -2, out, f"délai dépassé ({time_s + 40} s) : pas de réponse du serveur iperf3", False
    return (proc.returncode if proc.returncode is not None else -1), out, err, killed


def _iperf3_error_text(out: str, err: str) -> str:
    """Message lisible d'un échec iperf3 : champ « error » du JSON, sinon dernière ligne de stderr."""
    try:
        e = json.loads(out).get("error")
        if e:
            return str(e)
    except Exception:
        pass
    lines = [l.strip() for l in (err or "").splitlines() if l.strip()]
    return lines[-1] if lines else "échec d'iperf3"


def _iperf3_hint(msg: str, host: str, port: int) -> str:
    """Piste de diagnostic pour les erreurs de connexion les plus courantes (serveur absent, pare-feu)."""
    m = (msg or "").lower()
    if "refused" in m:
        return (f"Connexion refusée par {host}:{port} : lancez le serveur sur l'autre machine (page « Serveur iperf3 » de BenchSuite "
                "ou `iperf3 -s`) et vérifiez que le port est ouvert dans le pare-feu.")
    if "unable to connect" in m or "no route" in m or "unreachable" in m or "timed out" in m or "délai" in m:
        return f"{host}:{port} injoignable : vérifiez l'adresse IP, le câblage / le switch et le pare-feu (ufw) du serveur."
    if "busy" in m:
        return "Le serveur fait déjà un test avec un autre client : attendez la fin ou relancez."
    return ""


def _bench_net_iperf(udp: bool, host, port, time_s, parallel, reverse, bandwidth, cb, kill_event, bind: str = "") -> BenchmarkResult:
    """Corps commun des tests iperf3 TCP / UDP (client)."""
    t0 = time.time()
    name = "Réseau iperf3 UDP" if udp else "Réseau iperf3 TCP"
    if not tool_exists("iperf3"):
        return BenchmarkResult(name, "Réseau", None, "Mbit/s", 0, "", status="skipped",
                               metrics={"erreur": "iperf3 non installé : sudo apt install -y iperf3"})
    host = (host or "127.0.0.1").strip()
    try:
        port = int(port or 5201); time_s = max(1, int(time_s or 10)); parallel = max(1, int(parallel or 1))
    except Exception:
        port, time_s, parallel = 5201, 10, 1
    cmd = ["iperf3", "-J", "-c", host, "-p", str(port), "-t", str(time_s), "-P", str(parallel)]
    metrics = {"host": host, "port": port, "time_s": time_s, "parallel": parallel}
    bind = (bind or "").strip()
    if bind:       # port d'envoi : adresse IPv4 d'une interface de CETTE machine (iperf3 -B) — force le test sur une carte précise
        if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", bind):
            return BenchmarkResult(name, "Réseau", None, "Mbit/s", 0, "", status="error", metrics={**metrics, "erreur": f"port d'envoi invalide : « {bind} » (adresse IPv4 d'une interface de cette machine attendue)"})
        cmd += ["-B", bind]
        metrics["bind"] = bind
    if udp:
        bandwidth = (bandwidth or "100M").strip()
        cmd[2:2] = ["-u", "-b", bandwidth]
        metrics["bandwidth"] = bandwidth
    elif reverse:
        cmd.append("-R")
        metrics["reverse"] = True
    metrics["command"] = " ".join(cmd)
    if cb: cb(10, f"iperf3 {'UDP' if udp else 'TCP'} → {host}:{port} ({time_s} s)…")
    rc, out, err, killed = _iperf3_run(cmd, time_s, kill_event)
    dur = time.time() - t0
    raw = out or err
    partial_score, partial_unit = None, "Mbit/s"
    if out and "{" in out:
        try:
            j_start = out.find("{")
            j_end = out.rfind("}")
            parsed_part, sc_part, u_part = _iperf3_common_metrics(
                json.loads(out[j_start:j_end + 1] if j_end > j_start else out),
                udp=udp,
            )
            metrics.update(parsed_part)
            partial_score, partial_unit = sc_part, u_part
        except Exception:
            pass
    if killed:
        return BenchmarkResult(name, "Réseau", partial_score, partial_unit, dur, raw, status="stopped",
                               notes="arrêté avant la fin", metrics=metrics,
                               system_info=get_system_info(), command=metrics["command"])
    if rc != 0:
        msg = _iperf3_error_text(out, err)
        metrics["erreur"] = msg
        hint = _iperf3_hint(msg, host, port)
        if hint:
            metrics["piste"] = hint
        if cb: cb(100, "Erreur iperf3")
        return BenchmarkResult(name, "Réseau", partial_score, partial_unit, dur, raw, status="error",
                               notes=(hint or msg)[:200], metrics=metrics,
                               system_info=get_system_info(), command=metrics["command"])
    try:
        parsed, score, unit = _iperf3_common_metrics(json.loads(out), udp=udp)
        metrics.update(parsed)
        status = "ok" if score is not None else "error"
        loop = _iperf3_loopback(host, parsed)
        if loop and status == "ok":
            metrics["boucle_locale"] = True
            metrics["avertissement"] = loop
    except Exception as e:
        score, unit, status = partial_score, partial_unit, "error"
        metrics["erreur"] = f"JSON iperf3 invalide : {e}"
    if cb: cb(100, "Terminé")
    return BenchmarkResult(name, "Réseau", score, unit, dur, raw, status=status, metrics=metrics,
                           notes=("⚠ " + metrics["avertissement"]) if metrics.get("avertissement") else "",
                           system_info=get_system_info(), command=metrics["command"])


@with_fault_watch
def bench_net_iperf_tcp(
    host: str = "127.0.0.1",
    port: int = 5201,
    time_s: int = 10,
    parallel: int = 1,
    reverse: bool = False,
    bind: str = "",
    cb: ProgressCb = None,
    kill_event: "threading.Event | None" = None,
) -> BenchmarkResult:
    """Débit TCP vers un serveur iperf3 (autre machine : `iperf3 -s` ou page « Serveur iperf3 »). `bind` = IP locale d'envoi (port précis)."""
    return _bench_net_iperf(False, host, port, time_s, parallel, reverse, None, cb, kill_event, bind)


@with_fault_watch
def bench_net_iperf_udp(
    host: str = "127.0.0.1",
    port: int = 5201,
    time_s: int = 10,
    bandwidth: str = "100M",
    parallel: int = 1,
    bind: str = "",
    cb: ProgressCb = None,
    kill_event: "threading.Event | None" = None,
) -> BenchmarkResult:
    """Débit, gigue et pertes UDP vers un serveur iperf3. `bind` = IP locale d'envoi (port précis)."""
    return _bench_net_iperf(True, host, port, time_s, parallel, False, bandwidth, cb, kill_event, bind)


# ─────────────────────────────────────────────────────────────────────────────
# Boucle physique port-à-port entre deux ports Ethernet locaux (network namespace)
# ─────────────────────────────────────────────────────────────────────────────

_IFACE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,32}$")
_NIC_STAT_KEYS = (
    "rx_errors",
    "tx_errors",
    "rx_crc_errors",
    "rx_dropped",
    "tx_dropped",
    "carrier_changes",
)


def _is_valid_iface_name(iface: str) -> bool:
    """Vérifie qu'un nom d'interface est sûr (non vide, syntaxe noyau Linux, hors loopback `lo`)."""
    s = (iface or "").strip()
    return bool(s and s != "lo" and _IFACE_NAME_RE.fullmatch(s))


def _default_route_ifaces() -> set:
    """Retourne les interfaces portant une route par défaut (gestion / internet), à ne jamais déplacer dans un netns."""
    out = set()
    try:
        r = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True, timeout=4)
        for line in (r.stdout or "").splitlines():
            m = re.search(r"\bdev\s+(\S+)", line)
            if m:
                out.add(m.group(1))
    except Exception:
        pass
    return out


def _ssh_connection_ifaces() -> set:
    """Retourne l'interface portant l'adresse locale de la session SSH active (si présente)."""
    out = set()
    ssh_conn = os.environ.get("SSH_CONNECTION", "").strip()
    if not ssh_conn:
        return out
    parts = ssh_conn.split()
    local_ip = parts[2] if len(parts) >= 3 else ""
    if not local_ip:
        return out
    try:
        from core.iperf_server import local_addresses
        for item in local_addresses():
            if item.get("ip") == local_ip and item.get("iface") and item["iface"] != "?":
                out.add(item["iface"])
    except Exception:
        pass
    return out


def _pick_loopback_subnet() -> tuple:
    """Choisit un sous-réseau /30 RFC 2544 (198.18.240.x – 198.18.254.x) inutilisé sur cette machine."""
    used_prefixes = set()
    try:
        from core.iperf_server import local_addresses
        for item in local_addresses():
            ip = str(item.get("ip") or "")
            p = ip.split(".")
            if len(p) == 4:
                used_prefixes.add(".".join(p[:3]))
    except Exception:
        pass
    for third in range(250, 239, -1):
        pref = f"198.18.{third}"
        if pref not in used_prefixes:
            return f"{pref}.1", f"{pref}.2", 30
    return "198.18.254.1", "198.18.254.2", 30


def _read_iface_counters(iface: str, netns: str = "", run_priv_fn=None) -> dict:
    """Lit les compteurs matériels d'erreurs et de lien d'une interface (sysfs ou `ip -n <netns> -j -s link`)."""
    stats = {}
    if not netns:
        base = f"/sys/class/net/{iface}"
        for k in _NIC_STAT_KEYS:
            path = f"{base}/carrier_changes" if k == "carrier_changes" else f"{base}/statistics/{k}"
            try:
                with open(path, encoding="utf-8") as f:
                    stats[k] = int(f.read().strip())
            except Exception:
                pass
        return stats
    try:
        runner = run_priv_fn or _run_net_priv
        r = runner(["ip", "-n", netns, "-j", "-s", "link", "show", "dev", iface], timeout=6)
        if r and getattr(r, "returncode", 1) == 0 and getattr(r, "stdout", ""):
            arr = json.loads(r.stdout)
            if isinstance(arr, list) and arr:
                st64 = arr[0].get("stats64") or arr[0].get("stats") or {}
                rx = st64.get("rx") or {}
                tx = st64.get("tx") or {}
                for dst, src_d, key in [
                    ("rx_errors", rx, "errors"),
                    ("tx_errors", tx, "errors"),
                    ("rx_crc_errors", rx, "crc_errors"),
                    ("rx_dropped", rx, "dropped"),
                    ("tx_dropped", tx, "dropped"),
                ]:
                    if key in src_d:
                        stats[dst] = int(src_d[key])
                if "carrier_changes" in arr[0]:
                    stats["carrier_changes"] = int(arr[0]["carrier_changes"])
    except Exception:
        pass
    return stats


def _resolve_nic_hwmon_dirs(ifaces: list) -> dict:
    """Résout les répertoires `/sys/bus/pci/.../hwmon` avant déplacement en netns (restent lisibles dans init_net)."""
    out = {}
    for iface in ifaces:
        hw_root = f"/sys/class/net/{iface}/device/hwmon"
        if os.path.isdir(hw_root):
            try:
                out[iface] = os.path.realpath(hw_root)
            except Exception:
                out[iface] = hw_root
    return out


def _read_nic_temps(ifaces: list, hwmon_dirs: "dict | None" = None) -> dict:
    """Relève les températures hwmon exposées directement par les cartes réseau cibles (jamais le CPU)."""
    temps = {}
    for iface in ifaces:
        hw_root = (hwmon_dirs or {}).get(iface) or f"/sys/class/net/{iface}/device/hwmon"
        if not hw_root or not os.path.isdir(hw_root):
            continue
        vals = []
        try:
            for hdir in sorted(os.listdir(hw_root)):
                full = os.path.join(hw_root, hdir)
                if not os.path.isdir(full):
                    continue
                for fname in sorted(os.listdir(full)):
                    if re.fullmatch(r"temp\d+_input", fname):
                        try:
                            with open(os.path.join(full, fname), encoding="utf-8") as f:
                                v = int(f.read().strip()) / 1000.0
                            if 0.0 < v < 150.0:
                                vals.append(v)
                        except Exception:
                            pass
        except Exception:
            continue
        if vals:
            temps[iface] = round(max(vals), 1)
    return temps


def _read_iface_speed_mbps(iface: str) -> int:
    """Lit la vitesse négociée d'une interface via sysfs (0 si inconnue)."""
    try:
        with open(f"/sys/class/net/{iface}/speed", encoding="utf-8") as f:
            val = int(f.read().strip())
        return val if val > 0 else 0
    except Exception:
        return 0


def _read_iface_carrier(iface: str, netns: str = "", run_priv_fn=None) -> "bool | None":
    """Indique si le câble physique est détecté (`carrier == 1` / `LOWER_UP`) sur une interface (init_net ou netns)."""
    if not netns:
        try:
            with open(f"/sys/class/net/{iface}/carrier", encoding="utf-8") as f:
                v = f.read().strip()
            return (v == "1") if v in ("0", "1") else None
        except Exception:
            return None
    try:
        runner = run_priv_fn or _run_net_priv
        r = runner(["ip", "-n", netns, "-j", "link", "show", "dev", iface], timeout=5)
        if r and getattr(r, "returncode", 1) == 0 and getattr(r, "stdout", ""):
            arr = json.loads(r.stdout)
            if isinstance(arr, list) and arr:
                flags = arr[0].get("flags") or []
                oper = str(arr[0].get("operstate") or "").upper()
                if "LOWER_UP" in flags or oper == "UP":
                    return True
                return False
    except Exception:
        pass
    return None


def _is_nm_managed(iface: str) -> bool:
    """Indique si NetworkManager gère actuellement `iface` (best-effort, False si nmcli absent)."""
    if not tool_exists("nmcli"):
        return False
    try:
        r = subprocess.run(
            ["nmcli", "-g", "GENERAL.NM-MANAGED", "dev", "show", iface],
            capture_output=True, text=True, timeout=4,
        )
        return r.returncode == 0 and (r.stdout or "").strip().lower() == "yes"
    except Exception:
        return False


def _run_net_priv(cmd: list, timeout: int = 15):
    """Exécute une commande réseau nécessitant root (direct si root, sinon via `core.privileged.run_elevated`)."""
    from core.privileged import is_root, run_elevated
    if is_root():
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return run_elevated(cmd, timeout=timeout)


def _start_net_priv_server(cmd: list):
    """Démarre un processus privilégié (iperf3 -s ou iperf3 -c dans un netns) via Popen si root ou start_elevated_job."""
    from core.privileged import is_root, start_elevated_job
    if is_root():
        return subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
    return start_elevated_job(cmd)


def _stop_net_priv_server(proc) -> None:
    """Arrête proprement un processus lancé dans un netns (Popen ou ElevatedProcess)."""
    if proc is None:
        return
    try:
        if isinstance(proc, subprocess.Popen):
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        proc.kill()
        else:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
    except Exception:
        pass


def _iperf3_run_netns(cmd: list, time_s: int, kill_event=None) -> tuple:
    """Exécute `ip netns exec <ns> iperf3 ...` avec privilèges, arrêt propre via `kill_event` et timeout explicite."""
    try:
        proc = _start_net_priv_server(cmd)
    except Exception as e:
        return -1, "", str(e), False
    deadline = time.time() + max(int(time_s) + 40, 60)
    killed = False
    timed_out = False
    while proc.poll() is None:
        if kill_event and kill_event.is_set():
            killed = True
            _stop_net_priv_server(proc)
            break
        if time.time() > deadline:
            timed_out = True
            _stop_net_priv_server(proc)
            break
        time.sleep(0.25)
    out, err = "", ""
    try:
        if isinstance(proc, subprocess.Popen):
            out, err = proc.communicate(timeout=5)
        else:
            out, err = proc.get_output()
    except Exception:
        pass
    if timed_out:
        return -2, out, f"délai dépassé ({max(int(time_s) + 40, 60)} s) : pas de réponse du serveur iperf3", False
    rc = proc.poll()
    return (rc if rc is not None else -1), out or "", err or "", killed


def _wait_iface_in_init_net(iface: str, timeout_s: float = 5.0) -> bool:
    """Attend de façon synchrone que `iface` réapparaisse dans `/sys/class/net/` (init_net)."""
    deadline = time.time() + timeout_s
    path = f"/sys/class/net/{iface}"
    while time.time() < deadline:
        if os.path.exists(path):
            return True
        time.sleep(0.1)
    return os.path.exists(path)


def _return_iface_from_netns(iface: str, ns_name: str, moved: bool) -> None:
    """Rapatrie de façon synchrone `iface` vers init_net (PID 1) avant de supprimer `ns_name`.

    Évite la disparition asynchrone de l'interface (jusqu'à >100 s lors de `cleanup_net` sur `ip netns del`).
    """
    if moved:
        for cmd, to in [
            (["ip", "-n", ns_name, "addr", "flush", "dev", iface], 8),
            (["ip", "-n", ns_name, "link", "set", iface, "down"], 8),
            (["ip", "-n", ns_name, "link", "set", iface, "netns", "1"], 10),
        ]:
            try:
                _run_net_priv(cmd, timeout=to)
            except Exception:
                pass
        _wait_iface_in_init_net(iface, timeout_s=5.0)
        try:
            _run_net_priv(["ip", "link", "set", iface, "up"], timeout=8)
        except Exception:
            pass
    try:
        _run_net_priv(["ip", "netns", "del", ns_name], timeout=10)
    except Exception:
        pass


@with_fault_watch
def bench_net_iperf_loopback(
    iface_a: str = "",
    iface_b: str = "",
    mode: str = "tcp_bidir",
    port: int = 5201,
    time_s: int = 30,
    parallel: int = 4,
    bandwidth: str = "0",
    cb: ProgressCb = None,
    kill_event: "threading.Event | None" = None,
    series_cb=None,
) -> BenchmarkResult:
    """Test réseau physique port-à-port entre deux ports Ethernet locaux (ex. `ens1f2np2 ↔ ens1f3np3`).

    Isole temporairement les ports dans des network namespaces Linux (`ip netns`) afin que le trafic
    traverse réellement le câble DAC/fibre (jamais la boucle interne `lo`) et que NetworkManager ne
    réinitialise pas les IP temporaires pendant le test :
    - Si `iface_a` n'est pas protégé (cas normal) : double isolation `ns_a` (`iface_a` + client) et `ns_b` (`iface_b` + serveur).
    - Si `iface_a` porte la route par défaut ou SSH : `iface_a` reste dans `init_net` (avec `nmcli managed no` temporaire si géré par NM) et seul `iface_b` est isolé dans `ns_b`.
    Protège toujours `iface_b` contre tout déplacement s'il porte la route par défaut ou SSH, relève les
    erreurs matérielles NIC avant/après et rapatrie de façon synchrone les interfaces vers `netns 1` en `finally`.
    """
    t0 = time.time()
    mode = (mode or "tcp_bidir").strip().lower()
    if mode not in ("tcp_bidir", "tcp", "udp"):
        mode = "tcp_bidir"
    mode_lbl = {"tcp_bidir": "TCP bidir", "tcp": "TCP", "udp": "UDP"}[mode]
    iface_a = (iface_a or "").strip()
    iface_b = (iface_b or "").strip()
    name = f"Réseau port-à-port {mode_lbl} ({iface_a or '?'} ↔ {iface_b or '?'})"

    if not tool_exists("iperf3"):
        return BenchmarkResult(name, "Réseau", None, "Mbit/s", 0, "", status="skipped",
                               metrics={"erreur": "iperf3 non installé — sudo apt install -y iperf3"})
    if not tool_exists("ip"):
        return BenchmarkResult(name, "Réseau", None, "Mbit/s", 0, "", status="skipped",
                               metrics={"erreur": "iproute2 (commande `ip`) non installé — sudo apt install -y iproute2"})

    if not _is_valid_iface_name(iface_a) or not _is_valid_iface_name(iface_b):
        msg = "Sélectionnez deux ports Ethernet physiques valides (Port A et Port B)."
        return BenchmarkResult(name, "Réseau", None, "Mbit/s", 0, msg, status="error",
                               metrics={"erreur": msg}, notes=msg)
    if iface_a == iface_b:
        msg = f"Port A et Port B doivent être deux interfaces différentes (reçu : {iface_a})."
        return BenchmarkResult(name, "Réseau", None, "Mbit/s", 0, msg, status="error",
                               metrics={"erreur": msg}, notes=msg)

    # Sécurité : ne jamais déplacer l'interface de gestion / SSH dans un network namespace
    protected = _default_route_ifaces() | _ssh_connection_ifaces()
    if iface_b in protected:
        hint = (
            f"Refus de déplacer {iface_b} dans un namespace réseau : cette interface porte la route par défaut "
            f"ou votre session SSH active. Inversez Port A et Port B ou choisissez un port dédié au test."
        )
        return BenchmarkResult(name, "Réseau", None, "Mbit/s", 0, hint, status="error",
                               metrics={"erreur": hint, "iface_a": iface_a, "iface_b": iface_b}, notes=hint[:220])

    # Vérification des privilèges avant toute modification réseau
    from core.privileged import ensure_elevated_session, is_root
    if not is_root():
        ok_priv, err_priv = ensure_elevated_session()
        if not ok_priv:
            msg = f"Privilèges administrateur requis pour isoler les ports dans un network namespace : {err_priv}"
            return BenchmarkResult(name, "Réseau", None, "Mbit/s", time.time() - t0, msg, status="error",
                                   metrics={"erreur": msg, "iface_a": iface_a, "iface_b": iface_b}, notes=msg[:220])

    try:
        port = int(port)
        time_s = max(1, int(time_s))
        parallel = max(1, int(parallel))
    except (TypeError, ValueError):
        port, time_s, parallel = 5201, 30, 4

    ip_a, ip_b, prefix = _pick_loopback_subnet()
    ns_tag = f"bs_lb_{os.getpid()}_{int(time.time()) % 100000}"
    isolate_a = iface_a not in protected
    ns_a = f"{ns_tag}_a" if isolate_a else ""
    ns_b = f"{ns_tag}_b"

    metrics = {
        "iface_a": iface_a,
        "iface_b": iface_b,
        "mode": mode,
        "subnet": f"{ip_a}/{prefix} ↔ {ip_b}/{prefix}",
        "netns": f"{ns_a} ↔ {ns_b}" if isolate_a else ns_b,
        "port": port,
        "time_s": time_s,
        "parallel": parallel,
        "isolation_netns": "double" if isolate_a else "single",
    }
    speed_a = _read_iface_speed_mbps(iface_a)
    speed_b = _read_iface_speed_mbps(iface_b)
    if speed_a:
        metrics["iface_a_speed_mbps"] = speed_a
    if speed_b:
        metrics["iface_b_speed_mbps"] = speed_b

    hwmon_dirs = _resolve_nic_hwmon_dirs([iface_a, iface_b])
    before_a = _read_iface_counters(iface_a)
    before_b = _read_iface_counters(iface_b)

    ns_a_created = False
    iface_a_moved = False
    ns_b_created = False
    iface_b_moved = False
    ip_a_added_init = False
    nm_unmanaged_a = False
    srv_proc = None
    temp_series = {"t": []}
    temp_stop = threading.Event()
    temp_thread = None

    def _poll_nic_temps():
        while not temp_stop.is_set():
            dt = round(time.time() - t0, 1)
            readings = _read_nic_temps([iface_a, iface_b], hwmon_dirs=hwmon_dirs)
            if readings:
                temp_series["t"].append(dt)
                pt = {"t": dt}
                for ifn, tv in readings.items():
                    key = f"nic_{re.sub(r'[^A-Za-z0-9]+', '_', ifn)}_temp"
                    temp_series.setdefault(key, []).append(tv)
                    pt[key] = tv
                if series_cb:
                    try:
                        series_cb(pt)
                    except Exception:
                        pass
            temp_stop.wait(2.0)

    def _fail_setup(step_desc: str, res_obj) -> BenchmarkResult:
        detail = ((getattr(res_obj, "stderr", "") or getattr(res_obj, "stdout", "") or "") if res_obj else "").strip()
        msg = f"Échec configuration boucle port-à-port ({step_desc}) : {detail or 'commande refusée'}"
        metrics["erreur"] = msg
        return BenchmarkResult(name, "Réseau", None, "Mbit/s", time.time() - t0, detail or msg,
                               status="error", metrics=metrics, system_info=get_system_info(), notes=msg[:220])

    after_a = {}
    after_b = {}
    base_client_cmd = ["iperf3", "-c", ip_b, "-B", ip_a, "-p", str(port), "-t", str(time_s), "-P", str(parallel), "-J"]
    if mode == "tcp_bidir":
        base_client_cmd.append("--bidir")
    elif mode == "udp":
        bw = (bandwidth or "0").strip()
        base_client_cmd += ["-u", "-b", bw]
        metrics["bandwidth"] = bw
    client_cmd = (["ip", "netns", "exec", ns_a] + base_client_cmd) if isolate_a else base_client_cmd
    metrics["command"] = " ".join(client_cmd)

    try:
        # 1) Isolation de Port B (serveur) dans ns_b
        if cb:
            cb(5, f"Isolation de {iface_b} dans le namespace {ns_b}…")
        r = _run_net_priv(["ip", "netns", "add", ns_b], timeout=10)
        if not r or r.returncode != 0:
            return _fail_setup("ip netns add (Port B)", r)
        ns_b_created = True

        r = _run_net_priv(["ip", "link", "set", iface_b, "netns", ns_b], timeout=10)
        if not r or r.returncode != 0:
            return _fail_setup(f"déplacement de {iface_b}", r)
        iface_b_moved = True

        for step_desc, scmd in [
            ("lo up dans ns_b", ["ip", "-n", ns_b, "link", "set", "lo", "up"]),
            (f"IP {ip_b}/{prefix} sur {iface_b}", ["ip", "-n", ns_b, "addr", "add", f"{ip_b}/{prefix}", "dev", iface_b]),
            (f"{iface_b} up", ["ip", "-n", ns_b, "link", "set", iface_b, "up"]),
        ]:
            r = _run_net_priv(scmd, timeout=10)
            if not r or r.returncode != 0:
                return _fail_setup(step_desc, r)

        # 2) Configuration de Port A (client) : isolé dans ns_a (idéal, zéro conflit NetworkManager) ou init_net protégé
        if isolate_a:
            if cb:
                cb(9, f"Isolation de {iface_a} dans le namespace {ns_a}…")
            r = _run_net_priv(["ip", "netns", "add", ns_a], timeout=10)
            if not r or r.returncode != 0:
                return _fail_setup("ip netns add (Port A)", r)
            ns_a_created = True

            r = _run_net_priv(["ip", "link", "set", iface_a, "netns", ns_a], timeout=10)
            if not r or r.returncode != 0:
                return _fail_setup(f"déplacement de {iface_a}", r)
            iface_a_moved = True

            for step_desc, scmd in [
                ("lo up dans ns_a", ["ip", "-n", ns_a, "link", "set", "lo", "up"]),
                (f"IP {ip_a}/{prefix} sur {iface_a}", ["ip", "-n", ns_a, "addr", "add", f"{ip_a}/{prefix}", "dev", iface_a]),
                (f"{iface_a} up", ["ip", "-n", ns_a, "link", "set", iface_a, "up"]),
            ]:
                r = _run_net_priv(scmd, timeout=10)
                if not r or r.returncode != 0:
                    return _fail_setup(step_desc, r)
        else:
            if _is_nm_managed(iface_a):
                r_nm = _run_net_priv(["nmcli", "dev", "set", iface_a, "managed", "no"], timeout=8)
                if r_nm and r_nm.returncode == 0:
                    nm_unmanaged_a = True
            r = _run_net_priv(["ip", "addr", "add", f"{ip_a}/{prefix}", "dev", iface_a], timeout=10)
            if not r or r.returncode != 0:
                return _fail_setup(f"IP {ip_a}/{prefix} sur {iface_a}", r)
            ip_a_added_init = True

            r = _run_net_priv(["ip", "link", "set", iface_a, "up"], timeout=10)
            if not r or r.returncode != 0:
                return _fail_setup(f"{iface_a} up", r)

        # 3) Attente de la négociation du lien physique (jusqu'à 5 s)
        if cb:
            cb(12, f"Attente du lien physique {iface_a} ↔ {iface_b}…")
        deadline_link = time.time() + 5.0
        while time.time() < deadline_link:
            if kill_event and kill_event.is_set():
                break
            car = _read_iface_carrier(iface_a, netns=ns_a if isolate_a else "")
            if car is True:
                break
            time.sleep(0.25)

        if kill_event and kill_event.is_set():
            return BenchmarkResult(name, "Réseau", None, "Mbit/s", time.time() - t0, "",
                                   status="stopped", notes="arrêté avant le lancement",
                                   metrics=metrics, system_info=get_system_info(), command=metrics["command"])

        # 4) Démarrage du serveur iperf3 isolé dans ns_b
        if cb:
            cb(16, f"Démarrage de iperf3 -s dans {ns_b} ({ip_b}:{port})…")
        srv_cmd = ["ip", "netns", "exec", ns_b, "iperf3", "-s", "-B", ip_b, "-p", str(port)]
        srv_proc = _start_net_priv_server(srv_cmd)
        time.sleep(0.6)
        if srv_proc.poll() is not None:
            msg = f"Le serveur iperf3 isolé dans {ns_b} s'est arrêté immédiatement (port {port} occupé ?)."
            metrics["erreur"] = msg
            return BenchmarkResult(name, "Réseau", None, "Mbit/s", time.time() - t0, msg,
                                   status="error", metrics=metrics, system_info=get_system_info(),
                                   notes=msg, command=metrics["command"])

        # 5) Sondage thermique NIC en arrière-plan
        temp_thread = threading.Thread(target=_poll_nic_temps, daemon=True)
        temp_thread.start()

        if cb:
            cb(20, f"iperf3 {mode_lbl} : {iface_a} ({ip_a}) ↔ {iface_b} ({ip_b}) ({time_s} s)…")
        if isolate_a:
            rc, out, err, killed = _iperf3_run_netns(client_cmd, time_s, kill_event)
        else:
            rc, out, err, killed = _iperf3_run(client_cmd, time_s, kill_event)
        dur = time.time() - t0
        raw = out or err

        # 6) Relevé des compteurs matériels avant rapatriement / destruction des namespaces
        after_a = _read_iface_counters(iface_a, netns=ns_a if isolate_a else "")
        after_b = _read_iface_counters(iface_b, netns=ns_b)
    finally:
        temp_stop.set()
        if temp_thread and temp_thread.is_alive():
            temp_thread.join(timeout=2.0)
        _stop_net_priv_server(srv_proc)
        if ip_a_added_init:
            try:
                _run_net_priv(["ip", "addr", "del", f"{ip_a}/{prefix}", "dev", iface_a], timeout=8)
            except Exception:
                pass
        if nm_unmanaged_a:
            try:
                _run_net_priv(["nmcli", "dev", "set", iface_a, "managed", "yes"], timeout=8)
            except Exception:
                pass
        if ns_a_created:
            _return_iface_from_netns(iface_a, ns_a, moved=iface_a_moved)
        if ns_b_created:
            _return_iface_from_netns(iface_b, ns_b, moved=iface_b_moved)

    # Calcul des deltas d'erreurs matérielles NIC sur les deux ports
    nic_err_total = 0
    for tag, bef, aft in [("port_a", before_a, after_a), ("port_b", before_b, after_b)]:
        for k in _NIC_STAT_KEYS:
            if k in bef and k in aft:
                delta = max(0, int(aft[k]) - int(bef[k]))
                if delta > 0:
                    metrics[f"{tag}_{k}_delta"] = delta
                    if k in ("rx_errors", "tx_errors", "rx_crc_errors"):
                        nic_err_total += delta
    metrics["nic_hw_errors"] = nic_err_total

    # Parsing JSON (complet ou partiel) — toujours conservé même si erreur ou arrêt
    partial_score, partial_unit = None, "Mbit/s"
    if out and "{" in out:
        try:
            j_start = out.find("{")
            j_end = out.rfind("}")
            parsed_part, sc_part, u_part = _iperf3_common_metrics(
                json.loads(out[j_start:j_end + 1] if j_end > j_start else out),
                udp=(mode == "udp"),
            )
            metrics.update(parsed_part)
            partial_score, partial_unit = sc_part, u_part
        except Exception:
            pass

    # Fusion des températures NIC si relevées (en complément de net_mbps)
    if len(temp_series) > 1 and temp_series.get("t"):
        for k, vals in temp_series.items():
            if k == "t" or not vals:
                continue
            metrics[f"{k}_max_c"] = round(max(vals), 1)
            metrics[f"{k}_moy_c"] = round(sum(vals) / len(vals), 1)
        if "series" not in metrics:
            metrics["series"] = temp_series
            metrics["series_t"] = temp_series["t"]

    if killed:
        if cb:
            cb(100, "Arrêté")
        return BenchmarkResult(name, "Réseau", partial_score, partial_unit, dur, raw, status="stopped",
                               notes="arrêté avant la fin (namespace nettoyé)",
                               metrics=metrics, system_info=get_system_info(), command=metrics["command"])

    if rc != 0:
        msg = _iperf3_error_text(out, err)
        metrics["erreur"] = msg
        hint = (
            f"Vérifiez que le câble DAC/fibre relie bien {iface_a} à {iface_b} et que les deux ports sont UP. "
            + msg
        )
        if cb:
            cb(100, "Erreur iperf3")
        return BenchmarkResult(name, "Réseau", partial_score, partial_unit, dur, raw, status="error",
                               notes=hint[:240], metrics=metrics, system_info=get_system_info(),
                               command=metrics["command"])

    status = "ok" if partial_score is not None else "error"
    notes = ""
    if nic_err_total > 0:
        status = "error"
        notes = f"{nic_err_total} erreur(s) matérielle(s) NIC (RX/TX/CRC) détectée(s) pendant la boucle {iface_a} ↔ {iface_b}."
        metrics["erreur"] = notes
    elif status == "error":
        notes = "iperf3 n'a retourné aucune mesure exploitable (voir sortie brute)."
        metrics["erreur"] = notes

    if cb:
        cb(100, "Terminé")
    return BenchmarkResult(name, "Réseau", partial_score, partial_unit, dur, raw, status=status,
                           metrics=metrics, notes=notes, system_info=get_system_info(), command=metrics["command"])

