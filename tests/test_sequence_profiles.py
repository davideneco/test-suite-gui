# -*- coding: utf-8 -*-
"""Tests des profils de séquences automatiques (CPU+RAM+GPU+SSD, CPU+RAM+GPU, CPU+RAM+SSD)."""

import unittest

from core import campaign as cp
from core.runner import list_suites, load_suite, parallel_conflicts, validate_steps


class TestSequenceProfiles(unittest.TestCase):
    def test_shipped_profile_suites_exist_and_validate(self):
        ids = {s["id"] for s in list_suites()}
        for sid in (
            "cpu_ram_gpu_ssd", "cpu_ram_gpu", "cpu_ram_ssd",
            "qualification_proto_complet", "qualification_proto_gpu", "qualification_proto_ssd",
        ):
            self.assertIn(sid, ids)
            suite = load_suite(sid)
            errs = validate_steps(suite["steps"])
            self.assertEqual(errs, [], msg=f"Suite {sid} invalide : {errs}")

    def test_proto_8h_tier_duration_and_reference_comparison(self):
        import os
        import shutil
        import tempfile
        from unittest.mock import patch
        from core.result import BenchmarkResult
        from core import verdict as vd

        gpu_nv = cp.select_gpu_tools(
            tool_check=lambda t: t in ("gpu-fryer", "gpu-burn", "nvbandwidth"),
            has_nvidia=True,
        )
        spec = cp.build_profile_blocks(
            "cpu_ram_gpu_ssd", tier="proto_8h", mode="par", include_perf=False, gpu_tools=gpu_nv
        )
        est = cp.estimate_blocks_s(spec["blocks"])
        # 6 h (21600) + 60 s pause + 30 min gpu-burn (1800) + 30 min VRAM (1800) + 1 h CRC (3600) + peak_suite_all (~264 s)
        self.assertGreaterEqual(est["seconds"], 28860)
        self.assertLessEqual(est["seconds"], 30000)

        tmp = tempfile.mkdtemp(prefix="benchsuite_ref_test_")
        try:
            ref_results = [
                BenchmarkResult("GPU gpu-fryer", "GPU", 40.0, "TFLOPS", 21600.0, "", status="ok",
                                metrics={"gpu0_temp_hotspot_max_c": 78.0, "gpu0_delta_hotspot_moy_c": 8.0}),
            ]
            ref = vd.build_reference("proto_srv_a", ref_results, snapshot={}, meta={"model": "ProtoA"}, tolerance_pct=5.0)
            with patch.object(vd, "REF_DIR", tmp):
                saved_path = vd.save_reference(ref)
                self.assertTrue(os.path.isfile(saved_path))
                self.assertIn("proto_srv_a", vd.list_references())
                loaded = vd.load_reference("proto_srv_a")

            # Serveur suivant plus lent (-25 %) -> doit échouer face à la référence
            test_results = [
                BenchmarkResult("GPU gpu-fryer", "GPU", 30.0, "TFLOPS", 21600.0, "", status="ok",
                                metrics={"gpu0_temp_hotspot_max_c": 79.0, "gpu0_delta_hotspot_moy_c": 8.5}),
            ]
            run_dir = os.path.join(tmp, "run")
            os.makedirs(run_dir, exist_ok=True)
            meta = {"system_name": "srv_prod_01"}
            fin = cp.finalize_campaign(test_results, run_dir, meta, sysinfo={}, inv_before=None, reference=loaded)
            v = fin["verdict"]
            self.assertIsNotNone(v)
            self.assertEqual(meta.get("reference_name"), "proto_srv_a")
            self.assertTrue(any("référence" in s for s in v["sources"]))
            self.assertEqual(v["status"], "NON_CONFORME")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_select_gpu_tools_fallback_chain(self):
        # NVIDIA complet : gpu-fryer (température) + gpu-burn (stabilité) + VRAM
        nv_full = cp.select_gpu_tools(
            tool_check=lambda t: t in ("gpu-fryer", "gpu-burn", "nvbandwidth"),
            has_nvidia=True,
        )
        self.assertEqual(nv_full["stress"]["id"], "gpu_fryer")
        self.assertEqual(nv_full["stability"]["id"], "gpu_burn")
        self.assertEqual(nv_full["vram"]["id"], "gpu_vram_test")
        self.assertEqual(nv_full["perf"]["id"], "gpu_nvbandwidth")
        self.assertIn("gpu-fryer", nv_full["label"])
        self.assertIn("gpu-burn", nv_full["label"])

        # NVIDIA sans gpu-fryer -> repli gpu-burn (pas de doublon dans stability)
        nv_burn = cp.select_gpu_tools(
            tool_check=lambda t: t in ("gpu-burn",),
            has_nvidia=True,
        )
        self.assertEqual(nv_burn["stress"]["id"], "gpu_burn")
        self.assertIsNone(nv_burn["stability"])
        self.assertEqual(nv_burn["vram"]["id"], "gpu_vram_test")

        # Intel / AMD (pas de NVIDIA) -> OpenCL oclburn puissance + VRAM
        ocl = cp.select_gpu_tools(
            tool_check=lambda t: t in ("gcc", "clpeak"),
            has_nvidia=False,
        )
        self.assertEqual(ocl["stress"]["id"], "gpu_oclburn")
        self.assertIsNone(ocl["stability"])
        self.assertEqual(ocl["stress"]["params"]["mode"], "power")
        self.assertEqual(ocl["vram"]["id"], "gpu_oclburn")
        self.assertEqual(ocl["vram"]["params"]["mode"], "memory")
        self.assertEqual(ocl["perf"]["id"], "gpu_vram_bw")

        # Repli Vulkan seul
        vk = cp.select_gpu_tools(
            tool_check=lambda t: t == "vkpeak",
            has_nvidia=False,
        )
        self.assertEqual(vk["stress"]["id"], "gpu_vkpeak")
        self.assertIsNone(vk["stability"])
        self.assertIsNone(vk["vram"])

    def test_all_profiles_tiers_modes_and_perf_option_validate(self):
        gpu_nv = cp.select_gpu_tools(
            tool_check=lambda t: t in ("gpu-fryer", "gpu-burn", "nvbandwidth"),
            has_nvidia=True,
        )
        opt_perf_ids = {"ram_stream", "gpu_nvbandwidth", "gpu_vram_bw"}
        disk_peak_ids = {"peak_suite_all", "hdd_peak_suite"}

        for prof in cp.SEQUENCE_PROFILES:
            pid = prof["id"]
            for tier in cp.DURATION_TIERS:
                tid = tier["id"]
                for mode in ("par", "seq"):
                    for include_perf in (False, True):
                        spec = cp.build_profile_blocks(
                            pid, tier=tid, mode=mode, include_perf=include_perf, gpu_tools=gpu_nv
                        )
                        steps = cp.blocks_to_steps(
                            spec["blocks"],
                            fio_path="/dev/nvme0n1,/dev/nvme1n1",
                            target_gpus="0,1",
                            ssd_path="/dev/nvme0n1,/dev/nvme1n1",
                        )
                        errs = validate_steps(steps)
                        self.assertEqual(
                            errs, [], msg=f"{pid}/{tid}/{mode}/perf={include_perf} invalide : {errs}"
                        )
                        flat = [s for st in steps for s in (st.get("parallel") or [st])]
                        ids_used = {s.get("bench") or s.get("stress") or s.get("fio") for s in flat}

                        # Vérifier absence / présence des composants selon le profil
                        if pid == "cpu_ram_gpu":
                            self.assertFalse(any("fio" in s for s in flat))
                            self.assertTrue(any(str(s.get("bench", "")).startswith("gpu_") for s in flat))
                            self.assertIn("gpu_fryer", ids_used)
                            self.assertIn("gpu_burn", ids_used)
                        elif pid == "cpu_ram_ssd":
                            self.assertFalse(any(str(s.get("bench", "")).startswith("gpu_") for s in flat))
                            self.assertTrue(any("fio" in s for s in flat))
                            self.assertIn("peak_suite_all", ids_used)
                        elif pid == "cpu_ram_gpu_ssd":
                            self.assertTrue(any("fio" in s for s in flat))
                            self.assertIn("gpu_fryer", ids_used)
                            self.assertIn("gpu_burn", ids_used)
                            self.assertIn("peak_suite_all", ids_used)

                        # Peak disque et perf RAM/GPU toujours dans le DERNIER bloc (jamais avant chauffe/stabilité)
                        earlier_ids = {i.get("id") for b in spec["blocks"][:-1] for i in b["items"]}
                        self.assertEqual(earlier_ids & (opt_perf_ids | disk_peak_ids), set())
                        if not include_perf:
                            self.assertEqual(ids_used & opt_perf_ids, set())
                        else:
                            last_ids = {i.get("id") for i in spec["blocks"][-1]["items"]}
                            self.assertTrue(bool(last_ids & opt_perf_ids))

                        # Mode parallèle : 1er bloc en parallèle avec 2+ tests
                        if mode == "par":
                            self.assertIn("parallel", steps[0])
                            self.assertGreaterEqual(len(steps[0]["parallel"]), 2)
                        else:
                            self.assertNotIn("parallel", steps[0])

    def test_ssd_and_hdd_separated_burn_crc_and_peak(self):
        gpu_nv = cp.select_gpu_tools(
            tool_check=lambda t: t in ("gpu-fryer", "gpu-burn", "nvbandwidth"),
            has_nvidia=True,
        )
        # Serveur mixte : 1 NVMe SSD + 3 HDD (cas réel)
        spec = cp.build_profile_blocks(
            "cpu_ram_gpu_ssd",
            tier="proto_8h",
            mode="par",
            include_perf=False,
            gpu_tools=gpu_nv,
            has_ssd=True,
            has_hdd=True,
        )
        steps = cp.blocks_to_steps(
            spec["blocks"],
            fio_path="/dev/nvme0n1,/dev/sda,/dev/sdb,/dev/sdc",
            target_gpus="0",
            ssd_path="/dev/nvme0n1",
            hdd_path="/dev/sda,/dev/sdb,/dev/sdc",
        )
        self.assertEqual(validate_steps(steps), [])

        # Bloc 1 (parallèle) : CPU/RAM + gpu_fryer + burn SSD (/dev/nvme0n1) + burn HDD (/dev/sda,/dev/sdb,/dev/sdc)
        self.assertIn("parallel", steps[0])
        self.assertEqual(parallel_conflicts(steps[0]), [])
        par_fio = {s["fio"]: s.get("path") for s in steps[0]["parallel"] if "fio" in s}
        self.assertEqual(par_fio.get("heat_rand_mixed_1h"), "/dev/nvme0n1")
        self.assertEqual(par_fio.get("hdd_burn_in_2h"), "/dev/sda,/dev/sdb,/dev/sdc")

        # Bloc 2 (séquentiel après pause) : gpu_burn (stabilité) + gpu_vram_test + CRC SSD + CRC HDD
        flat = [s for st in steps for s in (st.get("parallel") or [st])]
        benches = [s["bench"] for s in flat if "bench" in s]
        self.assertIn("gpu_fryer", benches)
        self.assertIn("gpu_burn", benches)
        self.assertIn("gpu_vram_test", benches)
        crc_paths = [s.get("path") for s in flat if s.get("fio") == "stab_verify_crc_30m"]
        self.assertEqual(crc_paths, ["/dev/nvme0n1", "/dev/sda,/dev/sdb,/dev/sdc"])

        # Dernier bloc : Peak SSD sur /dev/nvme0n1 + Peak HDD sur /dev/sda,/dev/sdb,/dev/sdc
        peak_steps = {s["fio"]: s.get("path") for s in flat if s.get("fio") in ("peak_suite_all", "hdd_peak_suite")}
        self.assertEqual(peak_steps.get("peak_suite_all"), "/dev/nvme0n1")
        self.assertEqual(peak_steps.get("hdd_peak_suite"), "/dev/sda,/dev/sdb,/dev/sdc")

        # Cas HDD seul : jamais de profil SSD
        spec_hdd = cp.build_profile_blocks(
            "cpu_ram_ssd", tier="standard", mode="par", gpu_tools=gpu_nv, has_ssd=False, has_hdd=True
        )
        steps_hdd = cp.blocks_to_steps(spec_hdd["blocks"], fio_path="/dev/sda", hdd_path="/dev/sda")
        self.assertEqual(validate_steps(steps_hdd), [])
        flat_hdd = [s for st in steps_hdd for s in (st.get("parallel") or [st])]
        fio_hdd_ids = {s["fio"] for s in flat_hdd if "fio" in s}
        self.assertIn("hdd_burn_in_2h", fio_hdd_ids)
        self.assertIn("hdd_peak_suite", fio_hdd_ids)
        self.assertNotIn("heat_rand_mixed_1h", fio_hdd_ids)
        self.assertNotIn("peak_suite_all", fio_hdd_ids)

    def test_lsblk_classifies_ssd_and_hdd(self):
        import json
        from unittest.mock import MagicMock, patch
        from core import fio_profiles as fp

        fake_lsblk = {
            "blockdevices": [
                {"name": "nvme0n1", "size": "7T", "type": "disk", "mountpoint": None, "mountpoints": [None],
                 "model": "HWE62P447T6L00LN", "rota": False, "tran": "nvme", "fstype": None, "label": None,
                 "path": "/dev/nvme0n1", "serial": "S1"},
                {"name": "sda", "size": "16.4T", "type": "disk", "mountpoint": None, "mountpoints": [None],
                 "model": "WDC WD181KRYZ", "rota": True, "tran": "sata", "fstype": None, "label": None,
                 "path": "/dev/sda", "serial": "S2"},
                {"name": "sdb", "size": "1.8T", "type": "disk", "mountpoint": None, "mountpoints": [None],
                 "model": "Hitachi HUA722020ALA330", "rota": "1", "tran": "sata", "fstype": None, "label": None,
                 "path": "/dev/sdb", "serial": "S3"},
            ]
        }
        mock_res = MagicMock(returncode=0, stdout=json.dumps(fake_lsblk))
        with patch("subprocess.run", return_value=mock_res):
            disks = fp._get_mounted_disks_now()
        by_dev = {d["dev"]: d for d in disks}
        self.assertEqual(by_dev["/dev/nvme0n1"]["media"], "SSD")
        self.assertFalse(by_dev["/dev/nvme0n1"]["rota"])
        self.assertIn("[SSD]", by_dev["/dev/nvme0n1"]["label"])
        self.assertEqual(by_dev["/dev/sda"]["media"], "HDD")
        self.assertTrue(by_dev["/dev/sda"]["rota"])
        self.assertIn("[HDD]", by_dev["/dev/sda"]["label"])
        self.assertEqual(by_dev["/dev/sdb"]["media"], "HDD")
        self.assertTrue(by_dev["/dev/sdb"]["rota"])

    def test_multidisk_paths_and_conflict_detection(self):
        step_conflict = {
            "parallel": [
                {"fio": "heat_rand_mixed_1h", "path": "/dev/nvme0n1,/dev/nvme1n1"},
                {"fio": "stab_verify_crc_30m", "path": "/dev/nvme1n1,/dev/nvme2n1"},
            ]
        }
        warns = parallel_conflicts(step_conflict)
        self.assertTrue(any("même disque" in w for w in warns))

        step_ok = {
            "parallel": [
                {"fio": "heat_rand_mixed_1h", "path": "/dev/nvme0n1,/dev/nvme1n1"},
                {"fio": "stab_verify_crc_30m", "path": "/dev/nvme2n1"},
            ]
        }
        self.assertEqual(parallel_conflicts(step_ok), [])

    def test_campaign_folder_includes_profile_slug(self):
        d = cp.make_run_dir("/tmp/out", {"system_name": "srv01"}, "cpu_ram_gpu_ssd")
        self.assertIn("cpu_ram_gpu_ssd", d)


if __name__ == "__main__":
    unittest.main()
