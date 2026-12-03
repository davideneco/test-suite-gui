# -*- coding: utf-8 -*-
"""Tests unitaires pour le mode puissance constante (-M power) de oclburn et sa suite dédiée."""

import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from tests._mock_deps import ensure_psutil_stub

ensure_psutil_stub()

import core.bench_compute as bc
from core.runner import load_suite


class TestOclburnPowerMode(unittest.TestCase):
    """Vérifie la compilation d'oclburn, le mode -M power et les métriques de stabilité."""

    def test_oclburn_source_compiles_cleanly(self):
        gcc = shutil.which("gcc") or shutil.which("cc")
        if not gcc:
            self.skipTest("gcc absent de l'environnement")
        with tempfile.TemporaryDirectory() as td:
            out_bin = os.path.join(td, "oclburn_test")
            p = subprocess.run(
                [gcc, "-Wall", "-Wextra", "-O2", "-pthread", bc._OCLBURN_SRC, "-o", out_bin, "-ldl"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(p.returncode, 0, f"Échec compilation oclburn.c : {p.stderr}")
            self.assertEqual(p.stderr.strip(), "", f"Avertissements gcc inattendus : {p.stderr}")
            self.assertTrue(os.path.isfile(out_bin))

    def test_bench_gpu_oclburn_power_mode_and_stability_metrics(self):
        fake_devs = [{"idx": "0", "name": "Intel(R) Arc(TM) Pro B70 Graphics", "pci": "0000:43:00.0"}]
        fake_out = (
            'START dev=0 name="Intel(R) Arc(TM) Pro B70 Graphics" mode=power duration=30 vram_pct=90 pci=0000:43:00.0\n'
            'STAT t=5.0 dev=0 fp32_gflops=21500.0 fp16_gflops=0.0 giops=0.0 mem_gbs=0.0 compute_errors=0 memory_errors=0\n'
            'STAT t=10.0 dev=0 fp32_gflops=21480.0 fp16_gflops=0.0 giops=0.0 mem_gbs=0.0 compute_errors=0 memory_errors=0\n'
            'STAT t=15.0 dev=0 fp32_gflops=21510.0 fp16_gflops=0.0 giops=0.0 mem_gbs=0.0 compute_errors=0 memory_errors=0\n'
            'STAT t=20.0 dev=0 fp32_gflops=21495.0 fp16_gflops=0.0 giops=0.0 mem_gbs=0.0 compute_errors=0 memory_errors=0\n'
            'RESULT dev=0 name="Intel(R) Arc(TM) Pro B70 Graphics" t=30.0 fp32_gflops=21500.0 fp16_gflops=0.0 '
            'giops=0.0 mem_gbs=0.0 mem_tested_mb=0 compute_errors=0 memory_errors=0 launches=200 passes=0\n'
            'SUMMARY status=PASS errors=0 devices=1 duration=30.0\n'
        )
        fake_series = {
            "t": [0, 5, 10, 12, 14, 16, 18, 20],
            "gpu0_power": [60.0, 290.0, 292.0, 293.0, 291.5, 292.5, 292.0, 293.0],
            "gpu0_temp": [35.0, 55.0, 60.0, 61.0, 61.5, 62.0, 62.0, 62.0],
        }
        fake_gpu_info = [{"index": "0", "pci_bus": "0000:43:00.0", "puissance_max_w": "290"}]

        captured_cmd = []

        def fake_stream(cmd, *args, **kwargs):
            captured_cmd.extend(cmd)
            return 0, fake_out, fake_series, 30.0, False

        with mock.patch.dict(os.environ, {"BENCHSUITE_NO_FAULT_WATCH": "1"}), \
             mock.patch.object(bc, "_oclburn_binary", return_value=("/fake/oclburn", "")), \
             mock.patch.object(bc, "_opencl_icd_present", return_value=True), \
             mock.patch.object(bc, "_oclburn_devices", return_value=fake_devs), \
             mock.patch.object(bc, "_stream_peak_tool", side_effect=fake_stream), \
             mock.patch.object(bc, "_gpu_power_limit_w", return_value=290.0), \
             mock.patch("core.system_info.get_gpu_info", return_value=fake_gpu_info), \
             mock.patch.object(bc, "get_system_info", return_value={}):
            res = bc.bench_gpu_oclburn(time_s=30, mode="power")

        self.assertEqual(res.status, "ok")
        self.assertEqual(res.name, "GPU — Burn OpenCL puissance constante")
        self.assertIn("-M", captured_cmd)
        self.assertEqual(captured_cmd[captured_cmd.index("-M") + 1], "power")
        self.assertEqual(res.metrics["compute_errors"], 0)
        self.assertEqual(res.metrics["oclburn_mode"], "power")
        self.assertEqual(res.metrics["gpu0_power_cap_w"], 290.0)
        self.assertAlmostEqual(res.metrics["gpu0_power_med_w"], 292.2, delta=0.5)
        self.assertEqual(res.metrics["gpu0_power_min_load_w"], 291.5)
        self.assertLess(res.metrics["gpu0_power_variation_pct"], 1.0)

    def test_suite_burn_gpu_puissance_stable_valid(self):
        suite = load_suite("burn_gpu_puissance_stable")
        self.assertEqual(suite["steps"][0]["bench"], "gpu_oclburn")
        self.assertEqual(suite["steps"][0]["params"]["mode"], "power")

    def test_oclburn_dynamic_extensions_and_pcie_dedup_with_fake_opencl(self):
        """Compile oclburn + une fausse libOpenCL.so.1 exposant > 6 Ko d'extensions et 2 ICD sur le même bus PCIe."""
        gcc = shutil.which("gcc") or shutil.which("cc")
        if not gcc:
            self.skipTest("gcc absent de l'environnement")
        fake_cl_c = r"""
#include <stdint.h>
#include <stddef.h>
#include <string.h>
typedef int32_t cl_int; typedef uint32_t cl_uint; typedef uint64_t cl_ulong; typedef cl_ulong cl_bitfield;
typedef void *cl_platform_id, *cl_device_id, *cl_context, *cl_command_queue, *cl_mem, *cl_program, *cl_kernel, *cl_event;
static int P0 = 1, P1 = 2, D0 = 10, D1 = 11, D2 = 12;

cl_int clGetPlatformIDs(cl_uint n, cl_platform_id *p, cl_uint *out) {
    if (out) *out = 2;
    if (p && n >= 2) { p[0] = &P0; p[1] = &P1; }
    return 0;
}
cl_int clGetPlatformInfo(cl_platform_id pl, cl_uint param, size_t sz, void *val, size_t *ret) {
    const char *s = (pl == &P0) ? "rusticl" : "Intel(R) OpenCL Graphics";
    (void)param;
    if (ret) *ret = strlen(s) + 1;
    if (val && sz) { strncpy((char*)val, s, sz - 1); ((char*)val)[sz - 1] = 0; }
    return 0;
}
cl_int clGetDeviceIDs(cl_platform_id pl, cl_bitfield tp, cl_uint n, cl_device_id *d, cl_uint *out) {
    (void)tp;
    if (pl == &P0) {
        if (out) *out = 1;
        if (d && n >= 1) d[0] = &D0;
    } else {
        if (out) *out = 2;
        if (d && n >= 2) { d[0] = &D1; d[1] = &D2; }
    }
    return 0;
}
cl_int clGetDeviceInfo(cl_device_id dev, cl_uint param, size_t sz, void *val, size_t *ret) {
    static char long_ext[7000];
    if (!long_ext[0]) {
        memset(long_ext, ' ', sizeof(long_ext) - 1);
        const char *pad = "cl_khr_byte_addressable_store ";
        size_t pos = 0;
        while (pos + 64 < 6200) { memcpy(long_ext + pos, pad, strlen(pad)); pos += strlen(pad); }
        strcpy(long_ext + pos, "cl_khr_fp16 cl_khr_pci_bus_info");
    }
    if (param == 0x1030) { /* CL_DEVICE_EXTENSIONS > 6 Ko */
        size_t need = strlen(long_ext) + 1;
        if (ret) *ret = need;
        if (val) {
            if (sz < need) return -30; /* CL_INVALID_VALUE si buffer trop petit ! */
            memcpy(val, long_ext, need);
        }
        return 0;
    }
    if (param == 0x102B) { /* NAME */
        const char *nm = (dev == &D2) ? "Intel Arc Pro B70 #2" : "Intel Arc Pro B70 #1";
        if (ret) *ret = strlen(nm) + 1;
        if (val && sz) { strncpy((char*)val, nm, sz - 1); ((char*)val)[sz - 1] = 0; }
        return 0;
    }
    if (param == 0x102C) { /* VENDOR */
        const char *vn = "Intel(R) Corporation";
        if (ret) *ret = strlen(vn) + 1;
        if (val && sz) { strncpy((char*)val, vn, sz - 1); ((char*)val)[sz - 1] = 0; }
        return 0;
    }
    if (param == 0x1000) { cl_bitfield t = 4ULL; if (val) memcpy(val, &t, sizeof t); return 0; }
    if (param == 0x1002) { cl_uint v = 32; if (val) memcpy(val, &v, sizeof v); return 0; }
    if (param == 0x1004) { size_t v = 1024; if (val) memcpy(val, &v, sizeof v); return 0; }
    if (param == 0x100C) { cl_uint v = 2400; if (val) memcpy(val, &v, sizeof v); return 0; }
    if (param == 0x101F) { cl_ulong v = 24ULL << 30; if (val) memcpy(val, &v, sizeof v); return 0; }
    if (param == 0x1010) { cl_ulong v = 4ULL << 30; if (val) memcpy(val, &v, sizeof v); return 0; }
    if (param == 0x1023) { cl_ulong v = 65536; if (val) memcpy(val, &v, sizeof v); return 0; }
    if (param == 0x1035) { cl_uint v = 0; if (val) memcpy(val, &v, sizeof v); return 0; }
    if (param == 0x410F) { /* CL_DEVICE_PCI_BUS_INFO_KHR */
        cl_uint bus[4] = {0, (dev == &D2) ? 0x81u : 0x43u, 0, 0};
        if (val) memcpy(val, bus, sizeof bus);
        return 0;
    }
    return -30;
}
cl_context clCreateContext(const intptr_t *a, cl_uint b, const cl_device_id *c, void *d, void *e, cl_int *err) { (void)a;(void)b;(void)c;(void)d;(void)e; if (err) *err = 0; return (void*)1; }
cl_command_queue clCreateCommandQueue(cl_context a, cl_device_id b, cl_bitfield c, cl_int *err) { (void)a;(void)b;(void)c; if (err) *err = 0; return (void*)1; }
cl_mem clCreateBuffer(cl_context a, cl_bitfield b, size_t c, void *d, cl_int *err) { (void)a;(void)b;(void)c;(void)d; if (err) *err = 0; return (void*)1; }
cl_program clCreateProgramWithSource(cl_context a, cl_uint b, const char **c, const size_t *d, cl_int *err) { (void)a;(void)b;(void)c;(void)d; if (err) *err = 0; return (void*)1; }
cl_int clBuildProgram(cl_program a, cl_uint b, const cl_device_id *c, const char *d, void *e, void *f) { (void)a;(void)b;(void)c;(void)d;(void)e;(void)f; return 0; }
cl_int clGetProgramBuildInfo(cl_program a, cl_device_id b, cl_uint c, size_t d, void *e, size_t *f) { (void)a;(void)b;(void)c;(void)d;(void)e;(void)f; return 0; }
cl_kernel clCreateKernel(cl_program a, const char *b, cl_int *err) { (void)a;(void)b; if (err) *err = 0; return (void*)1; }
cl_int clSetKernelArg(cl_kernel a, cl_uint b, size_t c, const void *d) { (void)a;(void)b;(void)c;(void)d; return 0; }
cl_int clEnqueueNDRangeKernel(cl_command_queue a, cl_kernel b, cl_uint c, const size_t *d, const size_t *e, const size_t *f, cl_uint g, const cl_event *h, cl_event *i) { (void)a;(void)b;(void)c;(void)d;(void)e;(void)f;(void)g;(void)h;(void)i; return 0; }
cl_int clEnqueueReadBuffer(cl_command_queue a, cl_mem b, cl_uint c, size_t d, size_t e, void *f, cl_uint g, const cl_event *h, cl_event *i) { (void)a;(void)b;(void)c;(void)d;(void)e;(void)f;(void)g;(void)h;(void)i; return 0; }
cl_int clEnqueueWriteBuffer(cl_command_queue a, cl_mem b, cl_uint c, size_t d, size_t e, const void *f, cl_uint g, const cl_event *h, cl_event *i) { (void)a;(void)b;(void)c;(void)d;(void)e;(void)f;(void)g;(void)h;(void)i; return 0; }
cl_int clFlush(cl_command_queue a) { (void)a; return 0; }
cl_int clFinish(cl_command_queue a) { (void)a; return 0; }
cl_int clWaitForEvents(cl_uint a, const cl_event *b) { (void)a;(void)b; return 0; }
cl_int clGetEventInfo(cl_event a, cl_uint b, size_t c, void *d, size_t *e) { (void)a;(void)b;(void)c;(void)d;(void)e; return 0; }
cl_int clReleaseEvent(cl_event a) { (void)a; return 0; }
cl_int clReleaseMemObject(cl_mem a) { (void)a; return 0; }
cl_int clReleaseKernel(cl_kernel a) { (void)a; return 0; }
cl_int clReleaseProgram(cl_program a) { (void)a; return 0; }
cl_int clReleaseCommandQueue(cl_command_queue a) { (void)a; return 0; }
cl_int clReleaseContext(cl_context a) { (void)a; return 0; }
cl_int clGetKernelWorkGroupInfo(cl_kernel a, cl_device_id b, cl_uint c, size_t d, void *e, size_t *f) {
    (void)a;(void)b;(void)d;(void)f;
    if (c == 0x11B0 && e) { size_t v = 512; memcpy(e, &v, sizeof v); return 0; }
    if (c == 0x11B3 && e) { size_t v = 32; memcpy(e, &v, sizeof v); return 0; }
    return -30;
}
"""
        with tempfile.TemporaryDirectory() as td:
            ocl_bin = os.path.join(td, "oclburn")
            fake_src = os.path.join(td, "fake_cl.c")
            fake_so = os.path.join(td, "libOpenCL.so.1")
            with open(fake_src, "w", encoding="utf-8") as fh:
                fh.write(fake_cl_c)
            p1 = subprocess.run([gcc, "-O2", "-pthread", bc._OCLBURN_SRC, "-o", ocl_bin, "-ldl"], capture_output=True, text=True, timeout=60)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            p2 = subprocess.run([gcc, "-shared", "-fPIC", "-O2", fake_src, "-o", fake_so], capture_output=True, text=True, timeout=60)
            self.assertEqual(p2.returncode, 0, p2.stderr)

            env = os.environ.copy()
            env["LD_LIBRARY_PATH"] = td + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")

            # Avec déduplication par défaut : rusticl (43:00.0) remplacé par Intel(R) OpenCL Graphics (43:00.0) -> 2 GPU uniques
            r = subprocess.run([ocl_bin, "-l"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r.returncode, 0, r.stderr)
            dev_lines = [l for l in r.stdout.splitlines() if l.startswith("DEVICE ")]
            self.assertEqual(len(dev_lines), 2, r.stdout)
            self.assertIn('DEDUP pci=0000:43:00.0 kept="Intel(R) OpenCL Graphics" dropped="rusticl"', r.stdout)
            d0 = bc._oclburn_kv(dev_lines[0])
            d1 = bc._oclburn_kv(dev_lines[1])
            self.assertEqual(d0["fp16"], "1")
            self.assertEqual(d0["pci"], "0000:43:00.0")
            self.assertEqual(d0["platform"], "Intel(R) OpenCL Graphics")
            self.assertEqual(d0["max_wg"], "1024")
            self.assertEqual(d1["pci"], "0000:81:00.0")

            # Avec --no-dedup : les 3 entrées OpenCL sont listées
            r2 = subprocess.run([ocl_bin, "-l", "--no-dedup"], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            dev_lines2 = [l for l in r2.stdout.splitlines() if l.startswith("DEVICE ")]
            self.assertEqual(len(dev_lines2), 3, r2.stdout)

    def test_discover_selectable_gpus_and_dropdown_summary(self):
        """Vérifie la découverte multi-marques (exclusion BMC, mapping PCIe OpenCL) et le résumé du menu déroulant."""
        import ast
        from pathlib import Path

        fake_sys_gpus = [
            {"index": "0", "nom": "ASPEED Technology, Inc. ASPEED Graphics Family", "fabricant": "Autre", "pci_bus": "0000:04:00.0", "vram_total_mo": ""},
            {"index": "1", "nom": "Intel(R) Arc(TM) Pro B70 Graphics", "fabricant": "Intel", "pci_bus": "0000:43:00.0", "vram_total_mo": "24576"},
            {"index": "2", "nom": "AMD Radeon PRO W7900", "fabricant": "AMD", "pci_bus": "0000:81:00.0", "vram_total_mo": "49152"},
        ]
        fake_ocl_devs = [
            {"idx": "0", "name": "Intel(R) Arc(TM) Pro B70 Graphics", "vendor": "Intel", "pci": "0000:43:00.0", "mem_mb": "24576"},
            {"idx": "1", "name": "AMD Radeon PRO W7900", "vendor": "AMD", "pci": "0000:81:00.0", "mem_mb": "49152"},
        ]
        with mock.patch("core.system_info.get_gpu_info", return_value=fake_sys_gpus), \
             mock.patch.object(bc, "_opencl_icd_present", return_value=True), \
             mock.patch.object(bc, "_oclburn_binary", return_value=("/fake/oclburn", "")), \
             mock.patch.object(bc, "_oclburn_devices", return_value=fake_ocl_devs):
            # kind='all' exclut ASPEED et garde les index 1 et 2 cohérents avec get_gpu_info
            all_g = bc.discover_selectable_gpus("all")
            self.assertEqual([g["id"] for g in all_g], ["1", "2"])
            self.assertEqual([g["vendor"] for g in all_g], ["Intel", "AMD"])

            # kind='oclburn' mappe les périphériques OpenCL sur les index 1 et 2 via le bus PCIe
            ocl_g = bc.discover_selectable_gpus("oclburn")
            self.assertEqual([g["id"] for g in ocl_g], ["1", "2"])
            self.assertIn("43:00.0", ocl_g[0]["label"])
            self.assertIn("24 Go", ocl_g[0]["label"])

        # Tester format_gpu_selection_summary extrait de main.py sans dépendre de GTK
        main_path = Path(bc.__file__).resolve().parent.parent / "main.py"
        src = main_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename="main.py")
        fn_node = next(
            (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "format_gpu_selection_summary"),
            None,
        )
        self.assertIsNotNone(fn_node)
        ns = {}
        exec(compile(ast.Module(body=[fn_node], type_ignores=[]), "main.py", "exec"), ns)
        fmt = ns["format_gpu_selection_summary"]

        self.assertEqual(fmt([], [], loading=True), "Détection des GPU…")
        self.assertEqual(fmt(ocl_g, []), "Tous les GPU (2)")
        self.assertIn("Intel", fmt(ocl_g, ["1"]))
        self.assertEqual(fmt(ocl_g, ["1", "2"]), "Tous les GPU (2 / 2)")
        items3 = ocl_g + [{"id": "3", "label": "GPU 3 — NVIDIA RTX 6000 Ada"}]
        self.assertEqual(fmt(items3, ["1", "3"]), "2 / 3 GPU : GPU 1, GPU 3")


if __name__ == "__main__":
    unittest.main()
