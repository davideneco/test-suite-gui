"""Tests unitaires et fonctionnels (outils factices) pour l'intégration Axelera AI (Metis AIPU)."""

import json
import os
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import axelera_aipu as ax
from core.bench_axelera import bench_axelera_stress, build_axelera_command, parse_axrunmodel_output, parse_inference_output
from core.fault_monitor import classify_line
from core.result import BenchmarkResult
from core.system_info import _is_gpu_pci_line
from core.verdict import FAIL, PASS, WARN, compute_verdict
from exporters.common import _series_for_result


class TestAxeleraParsing(unittest.TestCase):
    def test_parse_axdevice_single_and_multi(self):
        out = (
            "Device 0: metis-0:1:0 130p 4GiB flver=1.3.0 bcver=1.4 clock=800MHz(0-3:800MHz) mvm=0-3:100%\n"
            "Device 1: metis-0:6c:0 part of 150p 4GiB flver=1.3.0 bcver=1.4 clock=600MHz(0-3:600MHz) mvm=0:100%,1-3:50%\n"
            "Device 2: metis-0:2:0 113m std 8GiB flver=1.6.0 bcver=1.4 clock=800MHz(0-3:800MHz) mvm=0-3:100%\n"
        )
        devs = ax.parse_axdevice_output(out)
        self.assertEqual(len(devs), 3)
        self.assertEqual(devs[0]["model"], "130p")
        self.assertEqual(devs[0]["mem_mb"], 4096)
        self.assertEqual(devs[0]["bdf"], "0000:01:00.0")
        self.assertEqual(devs[0]["clock_mhz"], 800)
        self.assertEqual(devs[0]["mvm_pct"], 100.0)
        self.assertEqual(devs[1]["model"], "part of 150p")
        self.assertEqual(devs[1]["bdf"], "0000:6c:00.0")
        self.assertEqual(devs[1]["clock_mhz"], 600)
        self.assertEqual(devs[1]["mvm_pct"], 62.5)
        self.assertEqual(devs[2]["model"], "113m std")
        self.assertEqual(devs[2]["mem_mb"], 8192)

    def test_parse_axmonitor_and_axlogdevice(self):
        mon = (
            "=== DEV0 (metis-0:1:0) ===\n"
            "Core Temp: 54.5 C\n"
            "Power: 11.4 W\n"
            "Clock: 800 MHz\n"
            "MVM utilization: 97.5 %\n"
            "Total KPS: 642.0\n"
            "DDR: 1024 MB / 4096 MB\n"
            "PCIe DMA: 1850.5 MB/s\n"
        )
        parsed = ax.parse_axmonitor_print(mon)
        self.assertIn(0, parsed)
        self.assertAlmostEqual(parsed[0]["temp_c"], 54.5)
        self.assertAlmostEqual(parsed[0]["power_w"], 11.4)
        self.assertEqual(parsed[0]["clock_mhz"], 800.0)
        self.assertAlmostEqual(parsed[0]["mvm_pct"], 97.5)
        self.assertAlmostEqual(parsed[0]["kps"], 642.0)
        self.assertAlmostEqual(parsed[0]["ddr_used_mb"], 1024.0)
        self.assertAlmostEqual(parsed[0]["pcie_bw_mbs"], 1850.5)

        log_pt = ax.parse_axlogdevice_line("[04:58:54.012,603] <inf> collector: core_temps=[35,41,39,40,38]")
        self.assertEqual(log_pt["temp_c"], 41.0)
        self.assertEqual(log_pt["board_temp_c"], 35.0)

    def test_parse_axrunmodel_and_inference(self):
        r1 = parse_axrunmodel_output("Device FPS: 1245.50\nHost FPS: 980.10\nSystem FPS: 975.40\n")
        self.assertEqual(r1["device_fps"], 1245.5)
        self.assertEqual(r1["host_fps"], 980.1)
        self.assertEqual(r1["system_fps"], 975.4)

        r2 = parse_inference_output("INFO : Core Temp : 48.5°C\nSystem FPS: 181.2\nDevice FPS: 220.0\nCPU usage: 14.5%\n")
        self.assertEqual(r2["core_temp_c"], 48.5)
        self.assertEqual(r2["system_fps"], 181.2)
        self.assertEqual(r2["cpu_usage_pct"], 14.5)

    def test_pci_detection_and_fault_monitor(self):
        self.assertTrue(_is_gpu_pci_line("01:00.0 Processing accelerators [1200]: Axelera AI Metis AIPU [1f9d:1100] (rev 02)"))
        self.assertFalse(_is_gpu_pci_line("00:01.0 Co-processor [0b40]: Intel Corporation QAT [8086:4940]"))

        ev_dma = classify_line("axl 0000:01:00.0: Fail to dma alloc 400000")
        self.assertIsNotNone(ev_dma)
        self.assertEqual(ev_dma["severity"], "critical")

        ev_sd = classify_line("metis 0000:01:00.0: thermal shutdown triggered at 120C")
        self.assertIsNotNone(ev_sd)
        self.assertEqual(ev_sd["severity"], "critical")

        ev_w = classify_line("axl 0000:01:00.0: thermal warning threshold reached")
        self.assertIsNotNone(ev_w)
        self.assertEqual(ev_w["severity"], "warning")


class TestAxeleraFunctionalMock(unittest.TestCase):
    def test_functional_run_with_fake_sdk_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            model_json = os.path.join(tmp, "model.json")
            with open(model_json, "w", encoding="utf-8") as f:
                json.dump({"name": "yolov8s-test"}, f)

            def _mk_script(name: str, body: str) -> str:
                p = os.path.join(bindir, name)
                with open(p, "w", encoding="utf-8") as f:
                    f.write("#!/usr/bin/env bash\n" + body)
                os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
                return p

            _mk_script(
                "axdevice",
                'echo "Device 0: metis-0:1:0 130p 4GiB flver=1.3.0 bcver=1.4 clock=800MHz(0-3:800MHz) mvm=0-3:100%"\n',
            )
            _mk_script(
                "axmonitor",
                'echo "=== DEV0 ==="\necho "Core Temp: 62.0 C"\necho "Power: 14.2 W"\necho "MVM: 99%"\necho "KPS: 810"\n',
            )
            _mk_script(
                "axrunmodel",
                'echo "Running fake axrunmodel args: $@"\nsleep 1.4\n'
                'echo "Device FPS: 910.25"\necho "Host FPS: 820.10"\necho "System FPS: 805.50"\n',
            )

            with patch.dict(os.environ, {"PATH": bindir + os.pathsep + os.environ.get("PATH", "")}):
                ax.forget_cache()
                cmd, _cwd, err = build_axelera_command(
                    "axrunmodel", model_json, time_s=2, aipu_cores=4, target_devices="0"
                )
                self.assertEqual(err, "")
                self.assertIn("--seconds", cmd)
                self.assertIn("2", cmd)
                self.assertIn("-d", cmd)
                self.assertIn("0", cmd)
                self.assertIn("--aipu-cores", cmd)

                with patch("core.bench_axelera.LOG_PRE_SECONDS", 0.0), \
                     patch("core.bench_axelera.LOG_POST_SECONDS", 0.0):
                    res = bench_axelera_stress(
                        model_path=model_json,
                        engine="axrunmodel",
                        time_s=2,
                        aipu_cores=4,
                        target_devices="0",
                    )

            self.assertEqual(res.status, "ok")
            self.assertAlmostEqual(res.score, 805.50)
            self.assertEqual(res.unit, "FPS")
            self.assertAlmostEqual(res.metrics["device_fps"], 910.25)
            self.assertIn("axrunmodel", res.command)
            self.assertGreaterEqual(res.metrics.get("temp_max_c", 0), 62.0)

            # Vérifie que les séries sont exploitables par les exports
            extracted = _series_for_result(res)
            self.assertIsNotNone(extracted)
            keys = [k for k, _lbl, _v in extracted["series"]]
            self.assertIn("series_temp", keys)
            self.assertIn("series_power", keys)

    def test_verdict_axelera_thresholds(self):
        r_ok = BenchmarkResult("Axelera AIPU (m)", "Axelera AI", 500.0, "FPS", 10.0, "",
                               metrics={"temp_max_c": 68.0}, status="ok")
        v_ok = compute_verdict([r_ok], {})
        self.assertEqual(v_ok["status"], "CONFORME")

        r_warn = BenchmarkResult("Axelera AIPU (m)", "Axelera AI", 450.0, "FPS", 10.0, "",
                                 metrics={"temp_max_c": 97.0}, status="ok")
        v_warn = compute_verdict([r_warn], {})
        self.assertEqual(v_warn["status"], "A_VERIFIER")

        r_fail = BenchmarkResult("Axelera AIPU (m)", "Axelera AI", 200.0, "FPS", 10.0, "",
                                 metrics={"temp_max_c": 120.5}, status="ok")
        v_fail = compute_verdict([r_fail], {})
        self.assertEqual(v_fail["status"], "NON_CONFORME")

    def test_multi_sdk_selection_prefers_tools_and_newer_version(self):
        with tempfile.TemporaryDirectory() as home:
            sdk_old = os.path.join(home, "voyager-sdk")
            sdk_new = os.path.join(home, "voyager-sdk-1.9.1")
            os.makedirs(sdk_old)
            with open(os.path.join(sdk_old, "VERSION.TXT"), "w") as f:
                f.write("1.5.2\n")
            os.makedirs(os.path.join(sdk_new, "venv_1.9.0", "bin"))
            with open(os.path.join(sdk_new, "VERSION.TXT"), "w") as f:
                f.write("1.9.1\n")
            axdev = os.path.join(sdk_new, "venv_1.9.0", "bin", "axdevice")
            with open(axdev, "w") as f:
                f.write("#!/bin/sh\necho 'libaxl missing' >&2\nexit 1\n")
            os.chmod(axdev, 0o755)

            with patch("core.axelera_aipu.get_config", return_value={}), \
                 patch("core.axelera_aipu._candidate_homes", return_value=[home]), \
                 patch("shutil.which", return_value=None):
                ax.forget_cache()
                self.assertEqual(ax.find_sdk_dir(), sdk_new)
                sdks = ax.list_detected_sdks()
                self.assertEqual(len(sdks), 2)
                self.assertEqual(sdks[0]["path"], sdk_new)
                self.assertTrue(sdks[0]["has_tools"])
                self.assertEqual(ax.find_tool("axdevice"), axdev)

                with patch("core.axelera_aipu.pci_devices", return_value=[
                    {"bdf": "0000:03:00.0", "vendor_id": "1f9d", "device_id": "1100",
                     "desc": "Metis AIPU", "pcie_gen": "3", "pcie_width": "4", "pcie_speed": "8.0 GT/s", "driver": ""}
                ]):
                    devs = ax.list_devices(timeout=2.0)
                    st = ax.sdk_status()
                    self.assertEqual(len(devs), 1)
                    self.assertFalse(devs[0]["axdevice_ok"])
                    self.assertIn("libaxl missing", st["axdevice_error"])

    def test_opt_runtime_bin_and_ld_library_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt_old = os.path.join(tmp, "runtime-1.5.2-1")
            rt_new = os.path.join(tmp, "runtime-1.9.1-1")
            os.makedirs(os.path.join(rt_old, "bin"))
            os.makedirs(os.path.join(rt_new, "bin"))
            os.makedirs(os.path.join(rt_new, "lib"))
            axdev = os.path.join(rt_new, "bin", "axdevice")
            with open(axdev, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(axdev, 0o755)

            with patch("core.axelera_aipu._opt_runtime_dirs", return_value=[rt_new, rt_old]), \
                 patch("core.axelera_aipu.find_sdk_dir", return_value=""), \
                 patch("core.axelera_aipu._candidate_sdk_dirs", return_value=[]), \
                 patch("core.axelera_aipu._candidate_homes", return_value=[]), \
                 patch("shutil.which", return_value=None):
                ax.forget_cache()
                self.assertEqual(ax.find_tool("axdevice"), axdev)
                env = ax.sdk_env()
                self.assertIn(os.path.join(rt_new, "bin"), env["PATH"])
                self.assertIn(os.path.join(rt_new, "lib"), env.get("LD_LIBRARY_PATH", ""))

    def test_real_axdevice_triton_warning_and_bdf(self):
        real_out = (
            "WARNING: PCI device count mismatch: lspci=6, triton=4\n"
            "Device 0: metis-0:3:0 part of 150p 16GiB flver=1.6.0 clock=800MHz mvm=100%\n"
            "Device 1: metis-0:4:0 part of 150p 16GiB flver=1.6.0 clock=800MHz mvm=100%\n"
            "Device 2: metis-0:7:0 110m 1GiB flver=1.3.2 bcver=1.4 clock=800MHz mvm=100%\n"
            "Device 3: metis-0:a:0 pcie 4GiB flver=1.9.0 bcver=7.5 clock=800MHz mvm=100%\n"
        )
        parsed = ax.parse_axdevice_output(real_out)
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[0]["bdf"], "0000:03:00.0")
        self.assertEqual(parsed[0]["model"], "part of 150p")
        self.assertEqual(parsed[0]["mem_mb"], 16384)
        self.assertEqual(parsed[0]["mvm_pct"], 100.0)
        self.assertEqual(parsed[2]["model"], "110m")
        self.assertEqual(parsed[2]["mem_mb"], 1024)
        self.assertEqual(parsed[2]["bcver"], "1.4")
        self.assertEqual(parsed[3]["bdf"], "0000:0a:00.0")
        self.assertEqual(parsed[3]["model"], "pcie")
        self.assertEqual(parsed[3]["mem_mb"], 4096)

        with patch("core.axelera_aipu.find_tool", return_value="/fake/axdevice"), \
             patch("core.axelera_aipu._run", return_value=(0, real_out, "")), \
             patch("core.axelera_aipu.driver_info", return_value={"loaded": False, "name": "", "version": "", "dev_nodes": [], "dkms_present": True}), \
             patch("core.axelera_aipu.pci_devices", return_value=[
                 {"bdf": f"0000:{b}:00.0", "vendor_id": "1f9d", "device_id": "1100", "desc": "Metis", "pcie_gen": "3", "pcie_width": "4", "pcie_speed": "8.0 GT/s", "driver": ""}
                 for b in ("03", "04", "05", "06", "07", "0a")
             ]):
            devs = ax.list_devices(timeout=2.0)
            st = ax.sdk_status()
            self.assertEqual(len(devs), 6)
            self.assertTrue(all(d["axdevice_ok"] for d in devs[:4]))
            self.assertFalse(devs[4]["axdevice_ok"])
            self.assertFalse(devs[5]["axdevice_ok"])
            self.assertIn("lspci=6, triton=4", st["axdevice_error"])

    def test_real_axdevice_verbose_and_axcmd_fallback(self):
        v_out = (
            "Device 0: metis-0:3:0 part of 150p 16GiB flver=1.6.0 clock=800MHz mvm=100%\n"
            "  device_runtime_firmware=v1.9.0\n"
            "  board_controller_board_type=N/A\n"
            "  sw_throttling: 200°C, hysteresis 5°C, throttle rate:12%\n"
            "  hw_throttling: 105°C, hysteresis 10°C\n"
            "  freq_downscaling: 110°C, hysteresis 5°C\n"
            "  pvt_warning_threshold: 95°C\n"
            "Device 2: metis-0:7:0 110m 1GiB flver=1.3.2 bcver=1.4 clock=800MHz mvm=100%\n"
            "  device_runtime_firmware=v1.9.0\n"
            "  board_controller_board_type=ortles\n"
            "Device 3: metis-0:a:0 pcie 4GiB flver=1.9.0 bcver=7.5 clock=800MHz mvm=100%\n"
            "  device_runtime_firmware=v1.9.0\n"
            "  board_controller_board_type=matterhorn\n"
        )
        v_parsed = ax.parse_axdevice_verbose(v_out)
        self.assertEqual(v_parsed[0]["runtime_fw"], "v1.9.0")
        self.assertEqual(v_parsed[0]["board_type"], "N/A")
        self.assertIn("105", v_parsed[0]["hw_throttling"])
        self.assertEqual(v_parsed[0]["pvt_warning_c"], 95.0)
        self.assertEqual(v_parsed[2]["board_type"], "ortles")
        self.assertEqual(v_parsed[3]["board_type"], "matterhorn")

        axcmd_out_110m = (
            "0: temp_sensor0@48 = 31.44\n"
            "sys_ctrl: 800MHz\n"
            "aicore0: 50MHz\naicore1: 50MHz\naicore2: 50MHz\naicore3: 50MHz\n"
            "noc: 800MHz\n"
        )
        p_110m = ax.parse_axcmd_telemetry(axcmd_out_110m)
        self.assertAlmostEqual(p_110m["temp_c"], 31.44)
        self.assertEqual(p_110m["clock_mhz"], 50.0)
        self.assertIn("noc 800MHz", p_110m["core_clocks"])

        axcmd_out_130p = (
            "0: tmp175@48 = 24.50\n"
            "1: tmp175@49 = 25.00\n"
            "aicore0: 800MHz\naicore1: 800MHz\naicore2: 800MHz\naicore3: 800MHz\n"
            "noc: 800MHz\n"
        )
        p_130p = ax.parse_axcmd_telemetry(axcmd_out_130p)
        self.assertEqual(p_130p["temp_c"], 25.0)
        self.assertEqual(p_130p["temp_cores"], [24.5, 25.0])
        self.assertEqual(p_130p["clock_mhz"], 800.0)

        ax.forget_cache()
        axdev_out = (
            "Device 0: metis-0:3:0 part of 150p 16GiB flver=1.6.0 clock=800MHz mvm=100%\n"
            "Device 2: metis-0:7:0 110m 1GiB flver=1.3.2 bcver=1.4 clock=800MHz mvm=100%\n"
        )

        def fake_run(cmd, timeout=5.0, cwd=None, env=None):
            exe = os.path.basename(cmd[0])
            if exe == "axmonitor":
                return 127, "", "axmonitor: error while loading shared libraries: libprotobuf.so.23: cannot open shared object file"
            if exe == "axdevice":
                return 0, axdev_out, ""
            if exe == "axcmd":
                self.assertFalse("--clock-all-actual" in cmd and "--board-temp" in cmd)
                if "metis-0:3:0" in cmd:
                    self.assertNotIn("--board-temp", cmd)
                    return 0, "aicore0: 50MHz\naicore1: 50MHz\n", ""
                if "--board-temp" in cmd:
                    return 0, "0: temp_sensor0@48 = 31.44\n", ""
                return 0, "sys_ctrl: 800MHz\naicore0: 50MHz\naicore1: 50MHz\naicore2: 50MHz\naicore3: 50MHz\nnoc: 800MHz\n", ""
            return 0, "", ""

        with patch("core.axelera_aipu.find_tool", side_effect=lambda n: f"/fake/{n}" if n in ("axmonitor", "axdevice", "axcmd") else ""), \
             patch("core.axelera_aipu._run", side_effect=fake_run), \
             patch("core.axelera_aipu.pci_devices", return_value=[]):
            telem = ax.poll_telemetry(timeout=2.0)
            self.assertIn("axcmd", telem["source"])
            self.assertEqual(telem["devices"][0]["clock_mhz"], 50.0)
            self.assertNotIn("temp_c", telem["devices"][0])
            self.assertAlmostEqual(telem["devices"][2]["temp_c"], 31.44)
            self.assertEqual(telem["devices"][2]["clock_mhz"], 50.0)
            st = ax.sdk_status()
            self.assertIn("libprotobuf.so.23", st["axmonitor_error"])
            ax.forget_cache()

    def test_axmonitor_1_9_real_output_and_custom_port(self):
        ax.forget_cache()
        sample = """
# Device 0: metis-0:3:0
Device Configuration:
  Board Type: 150p
  Thermal Control Loop:
    HW Throttling Temp Threshold: 105
  Power Control Loop:
    Power Limit: 0.00 W
    MVM Limit (pwr): 0 %
Sys-core:
  Temperature: 31°C
  SW Throttling Active: No
AI-core 0:
  Temperature: 31°C
  Clock Frequency: 50 MHz
  Frequency Downscaling Active: No
  Kernels Per Second (KPS): 0
  MVM Average Utilization: 0.0%
  MVM Utilization Limit: 100%
AI-core 1:
  Temperature: 31°C
  Clock Frequency: 50 MHz
  Kernels Per Second (KPS): 0
  MVM Average Utilization: 0.0%
AI-core 2:
  Temperature: 31°C
  Clock Frequency: 50 MHz
  Kernels Per Second (KPS): 0
  MVM Average Utilization: 0.0%
AI-core 3:
  Temperature: 31°C
  Clock Frequency: 50 MHz
  Kernels Per Second (KPS): 0
  MVM Average Utilization: 0.0%
AI-core 4:
  Temperature: No data
  MVM Utilization Limit: 0%
Board Sensor TMP175_1:
  Temperature: 31°C
Board Sensor TMP175_2:
  Temperature: 30°C
Board Sensor EMC1402:
  Temperature: 35°C
INA236 sensor 0:
  Average: 10.44 W
INA236 sensor 1:
  Average: 12.33 W
Memory:
  Total DDR Size: 16384 MB
  Used DDR Size: 0 MB
  DDR Total Bandwidth: 0 MB/s
PCIe DMA Info:
  Link: Gen0 x0 (max 0 MB/s)

# Device 4: metis-0:7:0
Device Configuration:
  Board Type: 110m
AI-core 0:
  Temperature: 30°C
  Clock Frequency: 50 MHz
  MVM Average Utilization: 0.0%
AI-core 1:
  Temperature: 29°C
  Clock Frequency: 50 MHz
AI-core 2:
  Temperature: 30°C
  Clock Frequency: 50 MHz
AI-core 3:
  Temperature: 31°C
  Clock Frequency: 50 MHz
Board Sensor temp_sensor0@48:
  Temperature: 31°C
Memory:
  Total DDR Size: 1024 MB
  Used DDR Size: 0 MB

# Device 5: metis-0:a:0
Device Configuration:
  Board Type: 130p
AI-core 0:
  Temperature: 25°C
  Clock Frequency: 50 MHz
AI-core 1:
  Temperature: 25°C
  Clock Frequency: 50 MHz
AI-core 2:
  Temperature: 26°C
  Clock Frequency: 50 MHz
AI-core 3:
  Temperature: 25°C
  Clock Frequency: 50 MHz
Board Sensor tmp175@48:
  Temperature: 25°C
Board Sensor tmp175@49:
  Temperature: 25°C
Memory:
  Total DDR Size: 4096 MB
  Used DDR Size: 0 MB
"""
        parsed = ax.parse_axmonitor_print(sample)
        d0 = parsed[0]
        self.assertEqual(d0["board_type"], "150p")
        self.assertAlmostEqual(d0["power_w"], 22.77)
        self.assertEqual(d0["ina236_sensors"], [10.44, 12.33])
        self.assertEqual(d0["temp_cores"], [31.0, 31.0, 31.0, 31.0])
        self.assertEqual(d0["board_temp_c"], 35.0)
        self.assertEqual(d0["temp_c"], 35.0)
        self.assertEqual(d0["clock_mhz"], 50.0)
        self.assertEqual(d0["mvm_pct"], 0.0)
        self.assertEqual(d0["kps"], 0.0)
        self.assertEqual(d0["mem_mb"], 16384)
        self.assertEqual(d0["ddr_used_mb"], 0.0)
        self.assertEqual(d0["ddr_bw_mbs"], 0.0)
        self.assertNotIn("pcie_bw_mbs", d0)
        self.assertNotIn("throttle_thermal", d0)

        d4 = parsed[4]
        self.assertEqual(d4["board_type"], "110m")
        self.assertEqual(d4["temp_cores"], [30.0, 29.0, 30.0, 31.0])
        self.assertEqual(d4["board_temp_c"], 31.0)
        self.assertEqual(d4["temp_c"], 31.0)
        self.assertEqual(d4["mem_mb"], 1024)

        d5 = parsed[5]
        self.assertEqual(d5["board_type"], "130p")
        self.assertEqual(d5["temp_cores"], [25.0, 25.0, 26.0, 25.0])
        self.assertEqual(d5["board_temp_c"], 25.0)
        self.assertEqual(d5["temp_c"], 26.0)
        self.assertEqual(d5["mem_mb"], 4096)

        with tempfile.TemporaryDirectory() as td:
            conf = os.path.join(td, "port.conf")
            with open(conf, "w", encoding="utf-8") as f:
                f.write('[Service]\nExecStart=\nExecStart=/opt/axelera/runtime-1.9.0-1/bin/axsystemserver --bind "127.0.0.1:5556"\n')
            with patch("core.axelera_aipu.get_config", return_value={}), \
                 patch("core.axelera_aipu.glob.glob", return_value=[conf]):
                self.assertEqual(ax.detect_axsystemserver_address(), "127.0.0.1:5556")

        seen_cmd = []

        def fake_run(cmd, timeout=5.0, cwd=None, env=None):
            exe = os.path.basename(cmd[0])
            if exe == "axdevice":
                return 0, (
                    "Device 0: metis-0:3:0 part of 150p 16GiB flver=1.6.0 clock=800MHz mvm=100%\n"
                    "Device 5: metis-0:a:0 pcie 4GiB flver=1.6.0 clock=800MHz mvm=100%\n"
                ), ""
            if exe == "axmonitor":
                seen_cmd.append(list(cmd))
                return 0, sample, ""
            return 0, "", ""

        with patch("core.axelera_aipu.find_tool", side_effect=lambda n: f"/fake/{n}" if n in ("axmonitor", "axdevice") else ""), \
             patch("core.axelera_aipu._run", side_effect=fake_run), \
             patch("core.axelera_aipu.detect_axsystemserver_address", return_value="127.0.0.1:5556"), \
             patch("core.axelera_aipu.pci_devices", return_value=[]):
            telem = ax.poll_telemetry(timeout=2.0)
            self.assertIn("axmonitor", telem["source"])
            self.assertTrue(telem["server_ok"])
            self.assertTrue(seen_cmd)
            cmd0 = seen_cmd[0]
            self.assertIn("--server-address", cmd0)
            self.assertEqual(cmd0[cmd0.index("--server-address") + 1], "127.0.0.1:5556")
            self.assertIn("--topics", cmd0)
            t_idx = cmd0.index("--topics")
            self.assertEqual(cmd0[t_idx + 1:t_idx + 3], ["DEV0", "DEV1"])
            self.assertAlmostEqual(telem["devices"][0]["power_w"], 22.77)
            self.assertEqual(telem["devices"][5]["board_type"], "130p")

    def test_150p_physical_board_grouping_and_targeted_bench(self):
        devs = [
            {"index": i, "name": f"metis-0:{3+i}:0", "bdf": f"0000:0{3+i}:00.0", "model": "part of 150p", "mem_mb": 16384, "axdevice_ok": True, "pcie_gen": "3", "pcie_width": "4"}
            for i in range(4)
        ] + [
            {"index": 4, "name": "metis-0:7:0", "bdf": "0000:07:00.0", "model": "110m", "mem_mb": 1024, "axdevice_ok": True},
            {"index": 5, "name": "metis-0:a:0", "bdf": "0000:0a:00.0", "model": "pcie", "mem_mb": 4096, "axdevice_ok": True},
        ]
        telem = {
            "devices": {
                0: {"temp_c": 36.0, "power_w": 22.8, "clock_mhz": 800.0, "mvm_pct": 95.0, "kps": 300.0, "ddr_used_mb": 200.0, "mem_mb": 16384},
                1: {"temp_c": 31.0, "clock_mhz": 800.0, "mvm_pct": 95.0, "kps": 300.0, "ddr_used_mb": 200.0, "mem_mb": 16384},
                2: {"temp_c": 32.0, "clock_mhz": 800.0, "mvm_pct": 95.0, "kps": 300.0, "ddr_used_mb": 200.0, "mem_mb": 16384},
                3: {"temp_c": 31.0, "clock_mhz": 800.0, "mvm_pct": 95.0, "kps": 300.0, "ddr_used_mb": 200.0, "mem_mb": 16384},
                4: {"temp_c": 88.0, "clock_mhz": 50.0, "mvm_pct": 0.0, "kps": 0.0, "mem_mb": 1024},
                5: {"board_type": "130p", "temp_c": 25.0, "mem_mb": 4096},
            }
        }
        sw_map = {f"0000:0{3+i}:00.0": "0000:01:00.0" for i in range(4)}
        with patch("core.axelera_aipu._pci_switch_parent", side_effect=lambda b: sw_map.get(b, "")):
            boards = ax.group_physical_boards(devs, telem)
        self.assertEqual(len(boards), 3)
        b150 = boards[0]
        self.assertTrue(b150["is_group"])
        self.assertEqual(b150["id"], "0,1,2,3")
        self.assertEqual(b150["mem_mb"], 65536)
        self.assertIn("4 puces · 64 Go", b150["label"])
        self.assertEqual(boards[1]["id"], "4")
        self.assertEqual(boards[2]["model"], "130p")

        agg = ax.aggregate_board_telemetry(b150, telem)
        self.assertEqual(agg["temp_c"], 36.0)
        self.assertEqual(agg["temp_detail"], "P0:36° · P1:31° · P2:32° · P3:31°")
        self.assertAlmostEqual(agg["power_w"], 22.8)
        self.assertEqual(agg["mem_mb"], 65536)
        self.assertEqual(agg["ddr_used_mb"], 800.0)
        self.assertEqual(agg["kps"], 1200.0)
        self.assertIn("4× Gen3 x4", agg["pcie_summary"])

        # Deux cartes 150p distinctes restent séparées via leur switch parent
        two_150p = devs[:4] + [
            {"index": 4 + i, "name": f"metis-0:{40+i}:0", "bdf": f"0000:4{i}:00.0", "model": "part of 150p", "mem_mb": 16384, "axdevice_ok": True}
            for i in range(4)
        ]
        sw_map2 = {**sw_map, **{f"0000:4{i}:00.0": "0000:40:00.0" for i in range(4)}}
        with patch("core.axelera_aipu._pci_switch_parent", side_effect=lambda b: sw_map2.get(b, "")):
            boards2 = ax.group_physical_boards(two_150p)
        self.assertEqual([b["id"] for b in boards2], ["0,1,2,3", "4,5,6,7"])

        # Réglage axdevice appliqué puce par puce sur une 150p
        seen_axdev = []
        with patch("core.axelera_aipu.find_tool", return_value="/fake/axdevice"), \
             patch("core.axelera_aipu._run", side_effect=lambda cmd, timeout=15.0: (seen_axdev.append(cmd), (0, "OK", ""))[1]):
            ok, msg = ax.set_clock("0,1,2,3", 800)
        self.assertTrue(ok)
        self.assertEqual(len(seen_axdev), 4)
        self.assertEqual([c[1] for c in seen_axdev], ["-d0", "-d1", "-d2", "-d3"])

        # Benchmark ciblant uniquement la 150p (-d 0,1,2,3) : l'agrégat global ignore la carte #4 à 88°C
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            tf.write('{"dummy": true}')
            mpath = tf.name
        try:
            with patch("core.bench_axelera.ax.find_tool", side_effect=lambda n: "/fake/axrunmodel" if n == "axrunmodel" else ""), \
                 patch("core.bench_axelera.ax.discover_models", return_value=[]):
                cmd, _, err = build_axelera_command("axrunmodel", mpath, time_s=10, aipu_cores=4, target_devices="0,1,2,3")
                self.assertEqual(err, "")
                self.assertIn("-d", cmd)
                self.assertEqual(cmd[cmd.index("-d") + 1], "0,1,2,3")

            class FakeSampler:
                def __init__(self, **_kw):
                    self.ready = ax.threading.Event()
                    self.ready.set()
                def start(self): pass
                def stop(self): pass
                def latest(self): return telem

            class FakeProc:
                returncode = 0
                def __init__(self):
                    import io
                    self.stdout = io.StringIO("Device FPS: 1200\nSystem FPS: 980\n")
                def poll(self): return 0

            with patch("core.bench_axelera.ax.find_tool", side_effect=lambda n: "/fake/axrunmodel" if n == "axrunmodel" else ""), \
                 patch("core.bench_axelera.ax.discover_models", return_value=[]), \
                 patch("core.bench_axelera.ax.AxeleraSampler", FakeSampler), \
                 patch("core.bench_axelera.subprocess.Popen", return_value=FakeProc()), \
                 patch("core.bench_axelera.LOG_PRE_SECONDS", 0), \
                 patch("core.bench_axelera.LOG_POST_SECONDS", 0):
                res = bench_axelera_stress.__wrapped__(model_path=mpath, engine="axrunmodel", time_s=2, target_devices="0,1,2,3")
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.metrics["temp_max_c"], 36.0)
            self.assertAlmostEqual(res.metrics["power_max_w"], 22.8)
        finally:
            os.unlink(mpath)


if __name__ == "__main__":
    unittest.main()
