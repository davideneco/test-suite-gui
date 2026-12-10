#!/usr/bin/env python3
"""
priv_helper.py — Assistant privilégié persistant pour une session BenchSuite.

Lancé une seule fois par session (via pkexec ou sudo) quand des commandes root
sont nécessaires (fio sur périphérique brut /dev/..., réglages matériel, SMART).
Communique uniquement via stdin/stdout (JSON par ligne) avec le processus parent
BenchSuite : aucun socket ni fichier temporaire accessible à un autre utilisateur.

S'arrête proprement à la réception de « shutdown » ou dès la fermeture de stdin
(fin normale ou crash de BenchSuite), en terminant les processus fils encore actifs.
"""

import json
import os
import signal
import subprocess
import sys
import threading


_WRITE_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_JOBS: dict = {}
_SHUTDOWN = threading.Event()

# Plafonds mémoire pour la capture stdout/stderr d'un processus fils (évite une OOM sur sortie bavarde)
_MAX_STDOUT_BYTES = 32 * 1024 * 1024   # 32 MiB (large pour un JSON fio multi-disques / longue suite)
_MAX_STDERR_BYTES = 2 * 1024 * 1024    # 2 MiB

# Variables d'environnement sûres pouvant être transmises aux commandes exécutées en root
# (bloque LD_PRELOAD, LD_LIBRARY_PATH, PYTHONPATH, PATH, BASH_ENV…)
_ALLOWED_ENV_KEYS = frozenset({
    "CUDA_DEVICE_ORDER",
    "CUDA_VISIBLE_DEVICES",
    "NVIDIA_VISIBLE_DEVICES",
    "ZE_AFFINITY_MASK",
    "ONEAPI_DEVICE_SELECTOR",
    "LANG",
    "LC_ALL",
    "LC_NUMERIC",
    "TZ",
    "NO_COLOR",
    "BENCHSUITE_READ_ONLY",
    "BENCHSUITE_ALLOW_MOUNTED",
})

# Liste blanche des exécutables autorisés par BenchSuite dans l'assistant privilégié
_ALLOWED_BINARIES = frozenset({
    "fio",
    "smartctl",
    "nvme",
    "dmesg",
    "journalctl",
    "dmidecode",
    "ipmitool",
    "nvidia-smi",
    "xpu-smi",
    "lspci",
    "ethtool",
    "ip",
    "iperf3",
    "nmcli",
    "modprobe",
    "systemctl",
    "turbostat",
    "powerstat",
    "rdmsr",
    "wrmsr",
    "sh",
    "python",
    "python3",
    "python3.10",
    "python3.11",
    "python3.12",
    "python3.13",
    os.path.basename(sys.executable or "python3"),
})


def _validate_cmd(cmd) -> tuple:
    """Vérifie que la commande est une liste non vide dont le binaire figure dans la liste blanche."""
    if not isinstance(cmd, list) or not cmd:
        return False, "Commande vide"
    exe = str(cmd[0] or "").strip()
    if not exe:
        return False, "Exécutable vide"
    base = os.path.basename(exe)
    if base not in _ALLOWED_BINARIES:
        return False, f"Commande non autorisée par l'assistant privilégié : {base}"
    return True, ""


def _sanitize_env(env_extra) -> "dict | None":
    """Ne fusionne que les variables d'environnement explicitement autorisées."""
    if not isinstance(env_extra, dict) or not env_extra:
        return None
    filtered = {str(k): str(v) for k, v in env_extra.items() if str(k) in _ALLOWED_ENV_KEYS}
    if not filtered:
        return None
    env = os.environ.copy()
    env.update(filtered)
    return env


def _drain_stream(stream, limit: int, result_box: list, idx: int) -> None:
    """Lit un flux jusqu'à EOF en conservant au plus `limit` octets (draine le reste sans bloquer le fils)."""
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if len(buf) < limit:
                take = limit - len(buf)
                buf.extend(chunk[:take])
                if len(chunk) > take:
                    truncated = True
            else:
                truncated = True
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass
    if truncated:
        buf.extend(b"\n[... sortie tronquee au-dela de la limite memoire ...]")
    result_box[idx] = bytes(buf)


def _communicate_bounded(proc: subprocess.Popen, timeout=None) -> tuple:
    """Attend la fin de `proc` en lisant stdout/stderr avec plafonds mémoire et sans deadlock pipe."""
    box = [b"", b""]
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, _MAX_STDOUT_BYTES, box, 0), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, _MAX_STDERR_BYTES, box, 1), daemon=True)
    t_out.start()
    t_err.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout if timeout else None)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_proc_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except Exception:
            _kill_proc_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
    t_out.join(timeout=3)
    t_err.join(timeout=3)
    return box[0], box[1], timed_out


def _send(obj: dict) -> None:
    """Envoie un objet JSON sur stdout de façon atomique et immédiatement vidée."""
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _WRITE_LOCK:
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except BrokenPipeError:
            _SHUTDOWN.set()
        except Exception:
            pass


def _decode(data) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _kill_proc_group(proc: subprocess.Popen, sig: int) -> None:
    """Envoie un signal au groupe de processus du fils (tue fio et ses workers)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        return
    except Exception:
        try:
            proc.send_signal(sig)
        except Exception:
            pass


def _handle_run(req: dict) -> None:
    """Exécute une commande synchrone (dans son thread) et renvoie rc/stdout/stderr."""
    req_id = req.get("id")
    cmd = req.get("cmd")
    timeout = req.get("timeout")
    env_extra = req.get("env")
    ok_cmd, err_cmd = _validate_cmd(cmd)
    if not ok_cmd:
        _send({"id": req_id, "ok": False, "rc": 126, "stdout": "", "stderr": err_cmd, "timed_out": False})
        return

    env = _sanitize_env(env_extra)

    try:
        proc = subprocess.Popen(
            [str(x) for x in cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    except FileNotFoundError as e:
        _send({"id": req_id, "ok": False, "rc": -1, "stdout": "", "stderr": str(e), "timed_out": False, "not_found": True})
        return
    except Exception as e:
        _send({"id": req_id, "ok": False, "rc": -3, "stdout": "", "stderr": str(e), "timed_out": False})
        return

    out_b, err_b, timed_out = _communicate_bounded(proc, timeout=timeout if timeout else None)

    _send({
        "id": req_id,
        "ok": not timed_out,
        "rc": proc.returncode if proc.returncode is not None else -2,
        "stdout": _decode(out_b),
        "stderr": _decode(err_b),
        "timed_out": timed_out,
    })


def _wait_job(job_id: str, proc: subprocess.Popen) -> None:
    """Attend la fin d'un job asynchrone avec lecture bornée et émet l'événement « exit »."""
    try:
        out_b, err_b, _ = _communicate_bounded(proc, timeout=None)
        rc = proc.returncode if proc.returncode is not None else -1
    except Exception as e:
        out_b, err_b = b"", str(e).encode("utf-8", errors="replace")
        rc = -3
    finally:
        with _JOBS_LOCK:
            if _JOBS.get(job_id) is proc:
                _JOBS.pop(job_id, None)

    _send({
        "event": "exit",
        "job_id": job_id,
        "rc": rc,
        "stdout": _decode(out_b),
        "stderr": _decode(err_b),
    })


def _handle_start(req: dict) -> None:
    """Démarre une commande longue (ex. fio) suivie par job_id (refuse les doublons actifs)."""
    req_id = req.get("id")
    job_id = str(req.get("job_id") or "")
    cmd = req.get("cmd")
    env_extra = req.get("env")
    if not job_id:
        _send({"id": req_id, "ok": False, "error": "Paramètres start invalides (job_id vide)"})
        return
    ok_cmd, err_cmd = _validate_cmd(cmd)
    if not ok_cmd:
        _send({"id": req_id, "ok": False, "error": err_cmd})
        return

    with _JOBS_LOCK:
        if job_id in _JOBS:
            _send({"id": req_id, "ok": False, "error": f"job_id déjà actif : {job_id}"})
            return
        # Réserver l'emplacement atomiquement avant le démarrage du processus
        _JOBS[job_id] = None

    env = _sanitize_env(env_extra)

    try:
        proc = subprocess.Popen(
            [str(x) for x in cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    except FileNotFoundError as e:
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        _send({"id": req_id, "ok": False, "error": f"Introuvable : {cmd[0]} ({e})", "not_found": True})
        return
    except Exception as e:
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        _send({"id": req_id, "ok": False, "error": str(e)})
        return

    with _JOBS_LOCK:
        _JOBS[job_id] = proc

    _send({"id": req_id, "ok": True, "job_id": job_id, "pid": proc.pid})
    t = threading.Thread(target=_wait_job, args=(job_id, proc), daemon=True)
    t.start()


def _handle_kill(req: dict) -> None:
    """Envoie SIGTERM ou SIGKILL au groupe de processus d'un job actif."""
    req_id = req.get("id")
    job_id = str(req.get("job_id") or "")
    sig_name = str(req.get("sig") or "TERM").upper()
    sig = signal.SIGKILL if sig_name == "KILL" else signal.SIGTERM

    with _JOBS_LOCK:
        proc = _JOBS.get(job_id)

    if proc is not None:
        _kill_proc_group(proc, sig)
    _send({"id": req_id, "ok": True})


def _cleanup_all_jobs() -> None:
    """Arrête tous les jobs encore en cours avant de quitter l'assistant."""
    with _JOBS_LOCK:
        active = [p for p in _JOBS.values() if p is not None]
    for proc in active:
        _kill_proc_group(proc, signal.SIGTERM)
    for proc in active:
        try:
            proc.wait(timeout=1.5)
        except Exception:
            _kill_proc_group(proc, signal.SIGKILL)


def main() -> int:
    # Ne pas mourir sur SIGPIPE si le parent se ferme brusquement
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    except Exception:
        pass

    _send({"event": "ready", "euid": os.geteuid()})

    while not _SHUTDOWN.is_set():
        try:
            line = sys.stdin.readline()
        except Exception:
            break
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue

        op = req.get("op")
        if op == "ping":
            _send({"id": req.get("id"), "ok": True, "euid": os.geteuid()})
        elif op == "run":
            threading.Thread(target=_handle_run, args=(req,), daemon=True).start()
        elif op == "start":
            _handle_start(req)
        elif op == "kill":
            _handle_kill(req)
        elif op == "shutdown":
            _send({"id": req.get("id"), "ok": True})
            break

    _cleanup_all_jobs()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
