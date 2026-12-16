"""openbmc_fan.py — Moteur de controle ventilation OpenBMC via SSH (hwmon PWM + phosphor-pid-control).

Fonctionne sans dependance Python externe (stdlib uniquement) :
- Transport SSH avec ControlMaster persistant pour des appels rapides (< 50 ms)
- Authentification par cle SSH (BatchMode) ou mot de passe via sshpass / pty stdlib
- Decouverte automatique des controleurs hwmon (nct7362, aspeed_pwm_tachometer, max31785, etc.)
- Mapping automatique tachymetres <-> sorties PWM (ex. nct7362 : fan9/10->pwm9, fan13/14->pwm11...)
- Gestion propre Manuel / Prereglages / Auto (arret ou redemarrage phosphor-pid-control + remise 255)
"""

from __future__ import annotations

import dataclasses
import os
import pty
import re
import select
import shutil
import subprocess
import threading
import time
from typing import Optional


@dataclasses.dataclass
class BMCConfig:
    """Parametres de connexion SSH au controleur OpenBMC."""

    host: str = "10.5.13.177"
    user: str = "root"
    password: str = "0penBmc"
    port: int = 22
    pid_service: str = "phosphor-pid-control"
    control_dir: str = os.path.expanduser("~/.openbmc_fan_control")


def pct_to_pwm(pct: int | float) -> int:
    """Convertit un pourcentage (0..100) en valeur PWM 8-bit (0..255)."""
    clamped = max(0.0, min(100.0, float(pct)))
    return int(round((clamped / 100.0) * 255.0))


def pwm_to_pct(pwm: int | float) -> int:
    """Convertit une valeur PWM 8-bit (0..255) en pourcentage arrondi (0..100)."""
    clamped = max(0.0, min(255.0, float(pwm)))
    return int(round((clamped / 255.0) * 100.0))


def detect_bmc_ip_ipmitool() -> str:
    """Tente de lire l'IP du BMC localement via ipmitool lan print."""
    for prefix in ([], ["sudo", "-n"]):
        try:
            proc = subprocess.run(
                prefix + ["ipmitool", "lan", "print"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if re.match(r"^IP Address\s*:", line):
                        ip = line.split(":", 1)[1].strip()
                        if ip and ip != "0.0.0.0":
                            return ip
        except Exception:
            pass
    return ""


class OpenBMCRunner:
    """Executeur SSH persistant (ControlMaster + fallback pty/sshpass)."""

    def __init__(self, config: BMCConfig):
        self.config = config
        self._lock = threading.Lock()
        self.last_error: str = ""

    def _control_path(self) -> str:
        os.makedirs(self.config.control_dir, exist_ok=True)
        safe = re.sub(r"[^a-zA-Z0-9._-]", "_", f"{self.config.user}@{self.config.host}:{self.config.port}")
        return os.path.join(self.config.control_dir, f"cm_{safe}")

    def _base_ssh_args(self) -> list[str]:
        return [
            "ssh",
            "-p",
            str(self.config.port),
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=4",
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPath={self._control_path()}",
            "-o",
            "ControlPersist=300",
        ]

    def _target(self) -> str:
        return f"{self.config.user}@{self.config.host}"

    def _run_with_pty(self, argv: list[str], password: str, timeout: float) -> tuple[int, str]:
        """Execute une commande SSH en repondant au prompt mot de passe via pty (stdlib)."""
        pid, fd = pty.fork()
        if pid == 0:
            os.execvp(argv[0], argv)

        chunks: list[bytes] = []
        sent_pw = False
        deadline = time.time() + timeout
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass
                    return 124, "Timeout connexion SSH"
                r, _, _ = select.select([fd], [], [], min(0.5, remaining))
                if not r:
                    continue
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
                tail = b"".join(chunks[-4:]).lower()
                if not sent_pw and (b"password:" in tail or b"passphrase" in tail):
                    os.write(fd, (password + "\n").encode("utf-8"))
                    sent_pw = True
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                _, status = os.waitpid(pid, 0)
                rc = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else (status >> 8)
            except OSError:
                rc = 1

        text = b"".join(chunks).decode("utf-8", errors="replace")
        # Nettoyer la ligne de prompt password eventuelle
        lines = [
            ln
            for ln in text.splitlines()
            if "password:" not in ln.lower() and not ln.startswith("Warning: Permanently added")
        ]
        return rc, "\n".join(lines).strip()

    def run(self, remote_cmd: str, timeout: float = 8.0) -> tuple[bool, str]:
        """Execute `remote_cmd` sur l'OpenBMC en reutilisant le socket ControlMaster."""
        with self._lock:
            base = self._base_ssh_args()
            target = self._target()

            # 1. Essai rapide via socket existant ou cle SSH
            argv_batch = base + ["-o", "BatchMode=yes", target, remote_cmd]
            try:
                proc = subprocess.run(argv_batch, capture_output=True, text=True, timeout=timeout)
                if proc.returncode == 0:
                    self.last_error = ""
                    return True, proc.stdout.strip()
                err = (proc.stderr or proc.stdout or "").strip()
            except subprocess.TimeoutExpired:
                self.last_error = "Timeout SSH"
                return False, self.last_error
            except FileNotFoundError:
                self.last_error = "Client ssh introuvable (sudo apt install openssh-client)"
                return False, self.last_error
            except Exception as exc:
                self.last_error = str(exc)
                return False, self.last_error

            # Si echec non lie a l'authentification (ex: reseau/port injoignable), sortir tout de suite
            low_err = err.lower()
            if any(k in low_err for k in ("timed out", "no route", "refused", "could not resolve", "unreachable")):
                self.last_error = err.splitlines()[-1] if err else "BMC injoignable"
                return False, self.last_error

            if not self.config.password:
                self.last_error = err or "Authentification SSH requise"
                return False, self.last_error

            # 2. Authentification par mot de passe (sshpass si present, sinon pty stdlib avec -f -N -M)
            if shutil.which("sshpass"):
                argv_pass = ["sshpass", "-p", self.config.password] + base + [target, remote_cmd]
                try:
                    proc = subprocess.run(argv_pass, capture_output=True, text=True, timeout=timeout)
                    if proc.returncode == 0:
                        self.last_error = ""
                        return True, proc.stdout.strip()
                    err2 = (proc.stderr or proc.stdout or "").strip()
                    self.last_error = err2.splitlines()[-1] if err2 else f"Erreur SSH ({proc.returncode})"
                    return False, self.last_error
                except Exception as exc:
                    self.last_error = str(exc)
                    return False, self.last_error

            # Ouvre d'abord le socket ControlMaster en arriere-plan (-f -N -M) via pty
            master_argv = [
                "ssh",
                "-f",
                "-N",
                "-M",
                "-p",
                str(self.config.port),
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "ConnectTimeout=4",
                "-o",
                f"ControlPath={self._control_path()}",
                "-o",
                "ControlPersist=300",
                target,
            ]
            rc, out = self._run_with_pty(master_argv, self.config.password, timeout)
            if rc != 0:
                self.last_error = out.splitlines()[-1] if out else f"Erreur SSH ({rc})"
                return False, self.last_error

            try:
                proc = subprocess.run(argv_batch, capture_output=True, text=True, timeout=timeout)
                if proc.returncode == 0:
                    self.last_error = ""
                    return True, proc.stdout.strip()
                err3 = (proc.stderr or proc.stdout or "").strip()
                self.last_error = err3.splitlines()[-1] if err3 else f"Erreur SSH ({proc.returncode})"
                return False, self.last_error
            except Exception as exc:
                self.last_error = str(exc)
                return False, self.last_error

    def close_master(self) -> None:
        cp = self._control_path()
        if os.path.exists(cp):
            subprocess.run(["ssh", "-S", cp, "-O", "exit", self._target()], capture_output=True)

    def install_ssh_key(self) -> tuple[bool, str]:
        """Genere une cle Ed25519 locale si absente et l'ajoute sur l'OpenBMC."""
        ssh_dir = os.path.expanduser("~/.ssh")
        pub_path = os.path.join(ssh_dir, "id_ed25519.pub")
        priv_path = os.path.join(ssh_dir, "id_ed25519")
        if not os.path.exists(pub_path):
            os.makedirs(ssh_dir, mode=0o700, exist_ok=True)
            proc = subprocess.run(
                ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", priv_path],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                return False, proc.stderr.strip() or "Echec ssh-keygen"

        with open(pub_path, encoding="utf-8") as f:
            pub_key = f.read().strip()
        if not pub_key:
            return False, "Cle publique vide"

        safe_key = pub_key.replace("'", "'\\''")
        cmd = (
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            f"grep -qxF '{safe_key}' ~/.ssh/authorized_keys 2>/dev/null || "
            f"echo '{safe_key}' >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
        )
        ok, msg = self.run(cmd, timeout=10.0)
        if ok:
            return True, "Clé SSH installée sur le BMC (connexions instantanées sans mot de passe)."
        return False, msg


class OpenBMCFanController:
    """Lit les sondes hwmon (PWM, RPM, temperatures) et pilote les ventilateurs."""

    _SNAPSHOT_SCRIPT = r"""
echo "__HOST__=$(hostname)"
echo "__PID__=$(systemctl is-active {pid_svc} 2>/dev/null || echo unknown)"
for h in /sys/class/hwmon/hwmon*; do
  [ -d "$h" ] || continue
  bn=$(basename "$h")
  nm=$(cat "$h/name" 2>/dev/null)
  echo "__NAME__:$bn=$nm"
  for f in "$h"/pwm[0-9]* "$h"/fan*_input "$h"/temp*_input "$h"/temp*_label; do
    [ -e "$f" ] || continue
    fn=$(basename "$f")
    val=$(cat "$f" 2>/dev/null)
    echo "__VAL__:$bn:$fn=$val"
  done
done
"""

    def __init__(self, config: BMCConfig):
        self.config = config
        self.runner = OpenBMCRunner(config)

    def update_config(self, config: BMCConfig) -> None:
        if (config.host, config.user, config.port) != (self.config.host, self.config.user, self.config.port):
            self.runner.close_master()
        self.config = config
        self.runner.config = config

    def fetch_snapshot(self) -> dict:
        """Recupere en un seul appel SSH : etat PID, canaux PWM, RPM et temperatures."""
        script = self._SNAPSHOT_SCRIPT.format(pid_svc=self.config.pid_service)
        ok, out = self.runner.run(script, timeout=8.0)
        if not ok:
            return {"ok": False, "error": out or self.runner.last_error}

        hostname = ""
        pid_state = "unknown"
        hwmon_names: dict[str, str] = {}
        raw_vals: dict[str, dict[str, str]] = {}

        for line in out.splitlines():
            if line.startswith("__HOST__="):
                hostname = line.split("=", 1)[1].strip()
            elif line.startswith("__PID__="):
                pid_state = line.split("=", 1)[1].strip()
            elif line.startswith("__NAME__:"):
                rest = line[len("__NAME__:") :]
                if "=" in rest:
                    hw, nm = rest.split("=", 1)
                    hwmon_names[hw] = nm.strip()
            elif line.startswith("__VAL__:"):
                rest = line[len("__VAL__:") :]
                parts = rest.split(":", 1)
                if len(parts) == 2 and "=" in parts[1]:
                    hw, kv = parts[0], parts[1]
                    k, v = kv.split("=", 1)
                    raw_vals.setdefault(hw, {})[k] = v.strip()

        channels = self._build_pwm_channels(hwmon_names, raw_vals)
        temps = self._build_temperatures(hwmon_names, raw_vals)
        max_temp = max((t["temp_c"] for t in temps), default=None)

        return {
            "ok": True,
            "timestamp": time.time(),
            "hostname": hostname,
            "pid_active": pid_state == "active",
            "pid_state": pid_state,
            "channels": channels,
            "temperatures": temps,
            "max_temp": max_temp,
        }

    def _build_pwm_channels(self, hwmon_names: dict[str, str], raw_vals: dict[str, dict[str, str]]) -> list[dict]:
        channels: list[dict] = []

        def _hw_sort(hw: str) -> int:
            m = re.search(r"(\d+)$", hw)
            return int(m.group(1)) if m else 999

        for hw in sorted(raw_vals.keys(), key=_hw_sort):
            vals = raw_vals[hw]
            driver = hwmon_names.get(hw, hw)
            pwm_indices: list[int] = []
            for k in vals:
                m = re.match(r"^pwm(\d+)$", k)
                if m:
                    pwm_indices.append(int(m.group(1)))
            if not pwm_indices:
                continue

            pwm_indices.sort()
            fan_nums = sorted(
                int(m.group(1))
                for k in vals
                for m in [re.match(r"^fan(\d+)_input$", k)]
                if m
            )

            # Association tachymetres <-> sorties PWM :
            # Si 2x plus de tachymetres que de PWM (ex. nct7362 : fan9..16 pour pwm9..12),
            # 2 tachymetres correspondent a 1 canal PWM.
            ratio = 2 if (fan_nums and len(fan_nums) == 2 * len(pwm_indices)) else 1

            for pos, p_idx in enumerate(pwm_indices):
                pwm_path = f"/sys/class/hwmon/{hw}/pwm{p_idx}"
                enable_path = f"/sys/class/hwmon/{hw}/pwm{p_idx}_enable"
                try:
                    pwm_val = int(vals.get(f"pwm{p_idx}", "0"))
                except ValueError:
                    pwm_val = 0

                linked_rpms: list[tuple[str, int]] = []
                if ratio == 2:
                    t_start = pos * 2
                    for fnum in fan_nums[t_start : t_start + 2]:
                        try:
                            rpm = int(vals.get(f"fan{fnum}_input", "0"))
                        except ValueError:
                            rpm = 0
                        linked_rpms.append((f"fan{fnum}", rpm))
                else:
                    # Correspondance directe fan<p_idx>_input si present
                    if f"fan{p_idx}_input" in vals:
                        try:
                            rpm = int(vals[f"fan{p_idx}_input"])
                        except ValueError:
                            rpm = 0
                        linked_rpms.append((f"fan{p_idx}", rpm))
                    elif pos < len(fan_nums):
                        fnum = fan_nums[pos]
                        try:
                            rpm = int(vals.get(f"fan{fnum}_input", "0"))
                        except ValueError:
                            rpm = 0
                        linked_rpms.append((f"fan{fnum}", rpm))

                active_rpms = [r for _, r in linked_rpms if r > 0]
                primary_rpm = max(active_rpms) if active_rpms else (linked_rpms[0][1] if linked_rpms else 0)
                tach_text = " / ".join(f"{name}:{rpm}" for name, rpm in linked_rpms) if linked_rpms else "—"

                channels.append(
                    {
                        "id": f"{hw}/pwm{p_idx}",
                        "hwmon": hw,
                        "driver": driver,
                        "pwm_num": p_idx,
                        "pwm_path": pwm_path,
                        "enable_path": enable_path if f"pwm{p_idx}_enable" in vals else "",
                        "pwm": pwm_val,
                        "pct": pwm_to_pct(pwm_val),
                        "enable": vals.get(f"pwm{p_idx}_enable", ""),
                        "rpm": primary_rpm,
                        "rpms": linked_rpms,
                        "tach_text": tach_text,
                        "is_active": primary_rpm > 0,
                    }
                )
        return channels

    _IGNORED_TEMP_LABELS = {"tcontrol", "tthrottle", "tjmax"}

    def _build_temperatures(self, hwmon_names: dict[str, str], raw_vals: dict[str, dict[str, str]]) -> list[dict]:
        temps: list[dict] = []
        for hw, vals in sorted(raw_vals.items()):
            driver = hwmon_names.get(hw, hw)
            for k, v in sorted(vals.items()):
                m = re.match(r"^temp(\d+)_input$", k)
                if not m:
                    continue
                idx = m.group(1)
                try:
                    raw_mc = int(v)
                except ValueError:
                    continue
                if raw_mc <= -100000 or raw_mc >= 200000:
                    continue
                # Les canaux non connectés des sondes w83773g renvoient <= 0 °C (0/-125)
                # ou la valeur de saturation circuit ouvert 127.875 °C (127875).
                if driver == "w83773g" and (raw_mc <= 0 or raw_mc >= 127000):
                    continue
                label = vals.get(f"temp{idx}_label") or f"{driver} temp{idx}"
                # Les seuils statiques PECI (Tcontrol, Tthrottle, Tjmax) ne sont pas des mesures.
                if label.strip().lower() in self._IGNORED_TEMP_LABELS:
                    continue
                temp_c = round(raw_mc / 1000.0, 1)
                temps.append(
                    {
                        "id": f"{hw}/temp{idx}",
                        "hwmon": hw,
                        "driver": driver,
                        "label": label,
                        "temp_c": temp_c,
                    }
                )
        return temps

    def set_manual_pwms(self, targets: dict[str, int], channels: list[dict]) -> tuple[bool, str]:
        """Passe en mode manuel (stoppe phosphor-pid-control) et ecrit les consignes PWM (0..255)."""
        if not targets:
            return False, "Aucun canal cible."

        ch_map = {c["pwm_path"]: c for c in channels}
        cmds = [f"systemctl stop {self.config.pid_service} 2>/dev/null || true"]
        for pwm_path, pwm_val in targets.items():
            val = max(0, min(255, int(pwm_val)))
            ch = ch_map.get(pwm_path)
            if ch and ch.get("enable_path"):
                cmds.append(f"echo 1 > {ch['enable_path']} 2>/dev/null || true")
            cmds.append(f"echo {val} > {pwm_path}")

        ok, msg = self.runner.run("; ".join(cmds), timeout=8.0)
        return ok, msg

    def set_auto_mode(self, channels: list[dict], reset_pwm: int = 255) -> tuple[bool, str]:
        """Remet les PWM a une valeur sure (255) et redemarre phosphor-pid-control."""
        cmds: list[str] = []
        for ch in channels:
            if ch.get("enable_path"):
                cmds.append(f"echo 1 > {ch['enable_path']} 2>/dev/null || true")
            cmds.append(f"echo {reset_pwm} > {ch['pwm_path']} 2>/dev/null || true")
        cmds.append(f"systemctl restart {self.config.pid_service}")
        ok, msg = self.runner.run("; ".join(cmds), timeout=10.0)
        return ok, msg
