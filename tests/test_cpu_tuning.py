# -*- coding: utf-8 -*-
"""Tests unitaires pour core/cpu_tuning.py (gouverneur, EPP amd-pstate-epp/intel_pstate, fréquences)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.cpu_tuning import (
    apply_cpu_settings,
    get_cpu_topology_details,
    governor_locks_epp,
)


def _create_fake_sysfs(
    root: str,
    n_cpus: int = 4,
    driver: str = "amd-pstate-epp",
    governor: str = "powersave",
    epp: str = "balance_performance",
    hw_min_khz: int = 600000,
    hw_max_khz: int = 5752000,
    cur_min_khz: int = 600000,
    cur_max_khz: int = 5752000,
    offline_cpus: tuple = (),
):
    for i in range(n_cpus):
        cpu_dir = os.path.join(root, f"cpu{i}")
        cpufreq = os.path.join(cpu_dir, "cpufreq")
        os.makedirs(cpufreq, exist_ok=True)
        with open(os.path.join(cpu_dir, "online"), "w", encoding="utf-8") as fh:
            fh.write("0" if i in offline_cpus else "1")
        files = {
            "scaling_driver": driver,
            "scaling_available_governors": "performance powersave",
            "scaling_governor": governor,
            "cpuinfo_min_freq": str(hw_min_khz),
            "cpuinfo_max_freq": str(hw_max_khz),
            "scaling_min_freq": str(cur_min_khz),
            "scaling_max_freq": str(cur_max_khz),
            "energy_performance_available_preferences": "default performance balance_performance balance_power power",
            "energy_performance_preference": epp,
        }
        for name, val in files.items():
            with open(os.path.join(cpufreq, name), "w", encoding="utf-8") as fh:
                fh.write(val)


def _run_script_with_kernel_rules(cmd_args, timeout=30):
    """Exécute le script d'application dans un sous-processus avec les contraintes noyau cpufreq simulées."""
    assert cmd_args[1] == "-I" and cmd_args[2] == "-c"
    script_src = cmd_args[3]
    payload_arg = cmd_args[4]

    harness = """
import builtins, errno, os, sys

_real_open = builtins.open

class _KernelSysfsWriter:
    def __init__(self, path, fh):
        self._path = path
        self._fh = fh
        self._buf = []

    def write(self, data):
        self._buf.append(data)
        return len(data)

    def _validate(self, val):
        val = val.strip()
        base = os.path.basename(self._path)
        cpufreq_dir = os.path.dirname(self._path)
        if base == "energy_performance_preference":
            with _real_open(os.path.join(cpufreq_dir, "scaling_governor"), "r", encoding="utf-8") as gf:
                gov = gf.read().strip()
            if gov == "performance":
                raise OSError(errno.EBUSY, "Device or resource busy")
        elif base == "scaling_min_freq":
            with _real_open(os.path.join(cpufreq_dir, "scaling_max_freq"), "r", encoding="utf-8") as mf:
                cur_max = int(mf.read().strip())
            if int(val) > cur_max:
                raise OSError(errno.EINVAL, "Invalid argument")
        elif base == "scaling_max_freq":
            with _real_open(os.path.join(cpufreq_dir, "scaling_min_freq"), "r", encoding="utf-8") as mf:
                cur_min = int(mf.read().strip())
            if int(val) < cur_min:
                raise OSError(errno.EINVAL, "Invalid argument")
        return val

    def close(self):
        val = "".join(self._buf)
        try:
            clean = self._validate(val)
            self._fh.seek(0)
            self._fh.truncate(0)
            self._fh.write(clean)
            # Simule le passage automatique EPP -> performance côté noyau
            if os.path.basename(self._path) == "scaling_governor" and clean == "performance":
                epp_path = os.path.join(os.path.dirname(self._path), "energy_performance_preference")
                if os.path.exists(epp_path):
                    with _real_open(epp_path, "w", encoding="utf-8") as ef:
                        ef.write("performance")
        finally:
            self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.close()
        else:
            self._fh.close()

def _guarded_open(file, mode="r", *args, **kwargs):
    fh = _real_open(file, mode, *args, **kwargs)
    if "w" in mode and isinstance(file, str) and "/cpufreq/" in file:
        return _KernelSysfsWriter(file, fh)
    return fh

builtins.open = _guarded_open
sys.argv = ["<cpu_apply>", sys.argv[1]]
exec(compile(sys.argv_script, "<cpu_apply>", "exec"), {"__name__": "__main__"})
"""
    # Transmet script_src via variable d'environnement pour garder sys.argv[1] = payload_arg
    env = os.environ.copy()
    wrapper = (
        "import os, sys\n"
        "sys_argv_script = os.environ['_CPU_APPLY_SCRIPT']\n"
        + harness.replace("sys.argv_script", "sys_argv_script")
    )
    env["_CPU_APPLY_SCRIPT"] = script_src
    return subprocess.run(
        [sys.executable, "-c", wrapper, payload_arg],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


class TestCpuTuning(unittest.TestCase):
    """Vérifie la lecture sysfs et l'application sans erreur EBUSY/EINVAL des réglages CPU."""

    def test_governor_locks_epp(self):
        self.assertTrue(governor_locks_epp("performance"))
        self.assertTrue(governor_locks_epp(" performance "))
        self.assertFalse(governor_locks_epp("powersave"))
        self.assertFalse(governor_locks_epp("schedutil"))

    def test_topology_reads_amd_pstate_epp_and_turbo(self):
        with tempfile.TemporaryDirectory() as tmp:
            _create_fake_sysfs(tmp, n_cpus=2, driver="amd-pstate-epp", governor="powersave", epp="balance_performance")
            os.makedirs(os.path.join(tmp, "cpufreq"), exist_ok=True)
            with open(os.path.join(tmp, "cpufreq", "boost"), "w", encoding="utf-8") as fh:
                fh.write("1")

            topo = get_cpu_topology_details(sysfs_root=tmp)
            self.assertEqual(topo["driver"], "amd-pstate-epp")
            self.assertEqual(topo["cur_governor"], "powersave")
            self.assertEqual(topo["cur_epp"], "balance_performance")
            self.assertEqual(topo["hardware_min_mhz"], 600)
            self.assertEqual(topo["hardware_max_mhz"], 5752)
            self.assertTrue(topo["turbo_supported"])
            self.assertTrue(topo["turbo_enabled"])

    def test_switch_powersave_to_performance_no_ebusy(self):
        """Reproduit le cas EPYC/amd-pstate-epp : passage à performance alors que EPP était balance_performance."""
        with tempfile.TemporaryDirectory() as tmp:
            _create_fake_sysfs(tmp, n_cpus=4, driver="amd-pstate-epp", governor="powersave", epp="balance_performance")
            with patch("core.cpu_tuning.run_elevated", side_effect=_run_script_with_kernel_rules):
                ok, msg = apply_cpu_settings(
                    "performance",
                    "balance_performance",
                    600,
                    5752,
                    False,
                    "",
                    sysfs_root=tmp,
                )
            self.assertTrue(ok, msg)
            self.assertIn("performance", msg)
            topo = get_cpu_topology_details(sysfs_root=tmp)
            self.assertEqual(topo["cur_governor"], "performance")
            self.assertEqual(topo["cur_epp"], "performance")

    def test_switch_performance_to_powersave_unlocks_epp(self):
        """Passage performance -> powersave + balance_performance doit réussir sans EBUSY."""
        with tempfile.TemporaryDirectory() as tmp:
            _create_fake_sysfs(tmp, n_cpus=4, driver="amd-pstate-epp", governor="performance", epp="performance")
            with patch("core.cpu_tuning.run_elevated", side_effect=_run_script_with_kernel_rules):
                ok, msg = apply_cpu_settings(
                    "powersave",
                    "balance_performance",
                    600,
                    5752,
                    False,
                    "",
                    sysfs_root=tmp,
                )
            self.assertTrue(ok, msg)
            topo = get_cpu_topology_details(sysfs_root=tmp)
            self.assertEqual(topo["cur_governor"], "powersave")
            self.assertEqual(topo["cur_epp"], "balance_performance")

    def test_frequency_lowering_and_raising_avoids_einval(self):
        """Baisser min+max en dessous de l'ancien min (ou monter au-dessus de l'ancien max) ne doit pas lever EINVAL."""
        with tempfile.TemporaryDirectory() as tmp:
            _create_fake_sysfs(
                tmp,
                n_cpus=2,
                governor="powersave",
                epp="balance_performance",
                hw_min_khz=600000,
                hw_max_khz=5752000,
                cur_min_khz=2500000,
                cur_max_khz=4500000,
            )
            with patch("core.cpu_tuning.run_elevated", side_effect=_run_script_with_kernel_rules):
                ok_down, msg_down = apply_cpu_settings(
                    "powersave", "balance_performance", 600, 1500, False, "", sysfs_root=tmp
                )
                self.assertTrue(ok_down, msg_down)
                topo1 = get_cpu_topology_details(sysfs_root=tmp)
                self.assertEqual((topo1["min_freq_mhz"], topo1["max_freq_mhz"]), (600, 1500))

                ok_up, msg_up = apply_cpu_settings(
                    "powersave", "balance_performance", 3000, 5500, False, "", sysfs_root=tmp
                )
                self.assertTrue(ok_up, msg_up)
                topo2 = get_cpu_topology_details(sysfs_root=tmp)
                self.assertEqual((topo2["min_freq_mhz"], topo2["max_freq_mhz"]), (3000, 5500))

    def test_offline_cpu_skipped_and_error_message_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            _create_fake_sysfs(tmp, n_cpus=3, offline_cpus=(2,))
            # Vérifie que le CPU hors ligne (cpu2) n'est pas modifié
            with patch("core.cpu_tuning.run_elevated", side_effect=_run_script_with_kernel_rules):
                ok, msg = apply_cpu_settings(
                    "performance", "performance", 600, 5752, False, "", sysfs_root=tmp
                )
            self.assertTrue(ok, msg)
            with open(os.path.join(tmp, "cpu2", "cpufreq", "scaling_governor"), encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "powersave")

            # Simule un refus d'écriture sur EPP et vérifie le libellé explicite
            fake_res = subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps({
                    "success": False,
                    "writes": 0,
                    "errors": ["Profil EPP (power) : [Errno 16] Device or resource busy"],
                }),
                stderr="",
            )
            with patch("core.cpu_tuning.run_elevated", return_value=fake_res):
                ok_err, err_msg = apply_cpu_settings(
                    "powersave", "power", 600, 5752, False, "", sysfs_root=tmp
                )
            self.assertFalse(ok_err)
            self.assertIn("Profil EPP (power)", err_msg)
            self.assertIn("Device or resource busy", err_msg)

    def test_turbo_path_whitelist_and_available_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            _create_fake_sysfs(tmp, n_cpus=2, governor="powersave", epp="balance_performance")
            evil_file = os.path.join(tmp, "arbitrary_root_file")
            with open(evil_file, "w", encoding="utf-8") as fh:
                fh.write("original")

            # Chemin turbo arbitraire refusé avant même run_elevated
            with patch("core.cpu_tuning.run_elevated") as m_run:
                ok_bad, msg_bad = apply_cpu_settings(
                    "powersave", "balance_performance", 600, 5752, True, evil_file, sysfs_root=tmp
                )
            self.assertFalse(ok_bad)
            self.assertIn("non autorisé", msg_bad)
            m_run.assert_not_called()
            with open(evil_file, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), "original")

            # Chemin turbo légitime (cpufreq/boost) accepté et mis à jour
            os.makedirs(os.path.join(tmp, "cpufreq"), exist_ok=True)
            boost_file = os.path.join(tmp, "cpufreq", "boost")
            with open(boost_file, "w", encoding="utf-8") as fh:
                fh.write("0")
            with patch("core.cpu_tuning.run_elevated", side_effect=_run_script_with_kernel_rules):
                ok_boost, msg_boost = apply_cpu_settings(
                    "powersave", "balance_performance", 600, 5752, True, boost_file, sysfs_root=tmp
                )
            self.assertTrue(ok_boost, msg_boost)
            with open(boost_file, encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "1")

            # Gouverneur / EPP hors listes available refusés proprement
            with patch("core.cpu_tuning.run_elevated", side_effect=_run_script_with_kernel_rules):
                ok_gov, msg_gov = apply_cpu_settings(
                    "gouverneur_inexistant", "epp_inexistant", 600, 5752, True, "", sysfs_root=tmp
                )
            self.assertFalse(ok_gov)
            self.assertIn("scaling_available_governors", msg_gov)
            self.assertIn("energy_performance_available_preferences", msg_gov)


if __name__ == "__main__":
    unittest.main()
