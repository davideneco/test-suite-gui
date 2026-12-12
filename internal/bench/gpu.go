package bench

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/sensors"
)

var (
	gpuBurnGflopsRe = regexp.MustCompile(`(\d+(?:\.\d+)?)\s*Gflop/s`)
	gpuBurnErrRe    = regexp.MustCompile(`errors:\s*(\d+)`)
	oclStatRe       = regexp.MustCompile(`(?:STAT|RESULT).*?(\d+(?:\.\d+)?)\s*GFLOP`)
)

func formatGPUEnv(gpuIDs []int) string {
	if len(gpuIDs) == 0 {
		return ""
	}
	parts := make([]string, len(gpuIDs))
	for i, id := range gpuIDs {
		parts[i] = strconv.Itoa(id)
	}
	return strings.Join(parts, ",")
}

// RunGPUBurn exécute gpu-burn (CUDA vérifié) sur les GPU sélectionnés.
func RunGPUBurn(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	durS := req.TimeS
	if durS <= 0 {
		durS = 300
	}
	name := fmt.Sprintf("GPU — gpu-burn vérifié (%d s)", durS)
	bin := executil.FindTool("gpu-burn")
	if bin == "" {
		bin = executil.FindTool("gpu_burn")
	}
	if bin == "" {
		res := model.NewResult(name, "GPU", "GFLOPS")
		res.Status = "skipped"
		res.Notes = "Outil gpu-burn absent. Installer depuis https://github.com/wilicc/gpu-burn dans /usr/local/bin/gpu-burn."
		res.Metrics["erreur"] = res.Notes
		return res
	}

	return runWatched(parentCtx, sensors.KindGPU, nil, req.GPUIDs, nil, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, "GPU", "GFLOPS")
		res.Metrics["time_s"] = durS
		args := []string{strconv.Itoa(durS)}
		if len(req.GPUIDs) == 1 {
			args = append([]string{"-i", strconv.Itoa(req.GPUIDs[0])}, args...)
		}
		res.Metrics["commande"] = filepath.Base(bin) + " " + strings.Join(args, " ")
		if cb.OnLog != nil {
			cb.OnLog("▶ " + res.Metrics["commande"].(string))
		}

		// Exécution avec CUDA_VISIBLE_DEVICES si plusieurs GPU ciblés
		cr := runWithEnv(ctx, time.Duration(durS+90)*time.Second, gpuEnvVars(req.GPUIDs), bin, args...)
		combined := strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		res.RawOutput = combined

		// Extraction GFLOPS & erreurs de calcul même en cas d'arrêt ou d'erreur
		var lastGflops float64
		for _, m := range gpuBurnGflopsRe.FindAllStringSubmatch(combined, -1) {
			if v, err := strconv.ParseFloat(m[1], 64); err == nil && v > 0 {
				lastGflops = v
			}
		}
		if lastGflops > 0 {
			res.Score = &lastGflops
			res.Metrics["gflops"] = lastGflops
		}
		totalErr := 0
		for _, m := range gpuBurnErrRe.FindAllStringSubmatch(combined, -1) {
			if v, err := strconv.Atoi(m[1]); err == nil && v > totalErr {
				totalErr = v
			}
		}
		res.Metrics["calcul_erreurs"] = totalErr

		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "gpu-burn arrêté avant terme — données thermiques conservées."
		} else if totalErr > 0 {
			res.Status = "error"
			res.Notes = fmt.Sprintf("Erreurs de calcul détectées par gpu-burn : %d", totalErr)
			res.Metrics["erreur"] = res.Notes
		} else if cr.TimedOut {
			res.Status = "error"
			res.Notes = fmt.Sprintf("Délai dépassé (%d s)", durS+90)
			res.Metrics["erreur"] = res.Notes
		} else if cr.ExitCode != 0 {
			res.Status = "error"
			res.Notes = fmt.Sprintf("gpu-burn terminé avec code %d", cr.ExitCode)
			res.Metrics["erreur"] = res.Notes
		} else {
			res.Status = "ok"
		}
		return res
	})
}

// RunGPUFryer exécute gpu-fryer pour charger la puissance thermique GPU au maximum.
func RunGPUFryer(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	durS := req.TimeS
	if durS <= 0 {
		durS = 300
	}
	name := fmt.Sprintf("GPU — gpu-fryer (%d s)", durS)
	bin := executil.FindTool("gpu-fryer")
	if bin == "" {
		res := model.NewResult(name, "GPU", "W")
		res.Status = "skipped"
		res.Notes = "Outil gpu-fryer absent (/usr/local/bin/gpu-fryer)."
		res.Metrics["erreur"] = res.Notes
		return res
	}

	return runWatched(parentCtx, sensors.KindGPU, nil, req.GPUIDs, nil, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, "GPU", "W")
		res.Metrics["time_s"] = durS
		args := []string{strconv.Itoa(durS)}
		res.Metrics["commande"] = "gpu-fryer " + strings.Join(args, " ")
		if cb.OnLog != nil {
			cb.OnLog("▶ " + res.Metrics["commande"].(string))
		}
		cr := runWithEnv(ctx, time.Duration(durS+90)*time.Second, gpuEnvVars(req.GPUIDs), bin, args...)
		res.RawOutput = strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "gpu-fryer arrêté avant terme — courbes thermiques conservées."
		} else if cr.ExitCode != 0 || cr.TimedOut {
			res.Status = "error"
			res.Notes = fmt.Sprintf("gpu-fryer en erreur (code %d)", cr.ExitCode)
			res.Metrics["erreur"] = res.Notes
		} else {
			res.Status = "ok"
		}
		return res
	})
}

// RunGPUOpenCLBurn compile (si nécessaire) et lance third_party/benchsuite_oclburn/oclburn.c (NVIDIA, AMD, Intel).
func RunGPUOpenCLBurn(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	durS := req.TimeS
	if durS <= 0 {
		durS = 300
	}
	mode := "power"
	if req.Params != nil {
		if m, ok := req.Params["mode"].(string); ok && m != "" {
			mode = m
		}
	}
	name := fmt.Sprintf("GPU — OpenCL Burn vérifié (%s, %d s)", mode, durS)
	bin, err := ensureOclBurnBinary(parentCtx)
	if err != nil {
		res := model.NewResult(name, "GPU", "GFLOPS")
		res.Status = "skipped"
		res.Notes = fmt.Sprintf("OpenCL Burn indisponible : %v (installer : sudo apt update && sudo apt install -y gcc ocl-icd-opencl-dev)", err)
		res.Metrics["erreur"] = res.Notes
		return res
	}

	return runWatched(parentCtx, sensors.KindGPU, nil, req.GPUIDs, nil, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, "GPU", "GFLOPS")
		res.Metrics["time_s"] = durS
		res.Metrics["mode"] = mode
		args := []string{strconv.Itoa(durS)}
		if len(req.GPUIDs) > 0 {
			args = append(args, "--devices", formatGPUEnv(req.GPUIDs))
		}
		res.Metrics["commande"] = filepath.Base(bin) + " " + strings.Join(args, " ")
		if cb.OnLog != nil {
			cb.OnLog("▶ " + res.Metrics["commande"].(string))
		}
		cr := executil.Run(ctx, time.Duration(durS+90)*time.Second, bin, args...)
		combined := strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		res.RawOutput = combined

		// Récupère le dernier relevé STAT/RESULT même sur arrêt ou erreur
		var lastVal float64
		for _, m := range oclStatRe.FindAllStringSubmatch(combined, -1) {
			if v, err := strconv.ParseFloat(m[1], 64); err == nil && v > 0 {
				lastVal = v
			}
		}
		if lastVal > 0 {
			res.Score = &lastVal
			res.Metrics["gflops"] = lastVal
		}
		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "OpenCL Burn arrêté avant terme — données conservées."
		} else if cr.ExitCode != 0 || cr.TimedOut {
			res.Status = "error"
			res.Notes = fmt.Sprintf("OpenCL Burn en erreur (code %d)", cr.ExitCode)
			res.Metrics["erreur"] = res.Notes
		} else {
			res.Status = "ok"
		}
		return res
	})
}

// RunGPUDCGM lance le diagnostic matériel NVIDIA DCGM (avec réessai explicite -i si nécessaire).
func RunGPUDCGM(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	name := "GPU — Diagnostic NVIDIA DCGM (r3)"
	if !executil.ToolExists("dcgmi") {
		res := model.NewResult(name, "GPU", "")
		res.Status = "skipped"
		res.Notes = "Outil dcgmi absent. Installer via apt NVIDIA (pas snap) : sudo apt install -y datacenter-gpu-manager-4-cuda12"
		res.Metrics["erreur"] = res.Notes
		return res
	}

	return runWatched(parentCtx, sensors.KindGPU, nil, req.GPUIDs, nil, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, "GPU", "")
		args := []string{"diag", "-r", "3", "-j"}
		if len(req.GPUIDs) > 0 {
			args = append(args, "-i", formatGPUEnv(req.GPUIDs))
		}
		res.Metrics["commande"] = "dcgmi " + strings.Join(args, " ")
		if cb.OnLog != nil {
			cb.OnLog("▶ " + res.Metrics["commande"].(string))
		}
		cr := executil.Run(ctx, 20*time.Minute, "dcgmi", args...)
		combined := strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		// Réessai avec -i 0 si "No available testing entities" sans -i explicite
		if cr.ExitCode != 0 && len(req.GPUIDs) == 0 && strings.Contains(combined, "No available testing entities") {
			if cb.OnLog != nil {
				cb.OnLog("⚠ DCGM : réessai avec -i 0…")
			}
			argsRetry := []string{"diag", "-r", "3", "-j", "-i", "0"}
			cr = executil.Run(ctx, 20*time.Minute, "dcgmi", argsRetry...)
			combined = strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		}
		res.RawOutput = combined
		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "DCGM arrêté avant terme."
		} else if cr.ExitCode != 0 || cr.TimedOut {
			res.Status = "error"
			res.Notes = fmt.Sprintf("DCGM terminé avec code %d (vérifier service nvidia-dcgm et paquet apt cudaNN)", cr.ExitCode)
			res.Metrics["erreur"] = res.Notes
		} else {
			res.Status = "ok"
		}
		return res
	})
}

func ensureOclBurnBinary(ctx context.Context) (string, error) {
	if p := executil.FindTool("benchsuite_oclburn"); p != "" {
		return p, nil
	}
	home, _ := os.UserHomeDir()
	cacheBin := filepath.Join(home, ".cache", "benchsuite-go", "benchsuite_oclburn")
	if st, err := os.Stat(cacheBin); err == nil && !st.IsDir() {
		return cacheBin, nil
	}
	// Chercher la source C locale
	src := "third_party/benchsuite_oclburn/oclburn.c"
	if _, err := os.Stat(src); err != nil {
		return "", fmt.Errorf("source %s introuvable", src)
	}
	if !executil.ToolExists("gcc") {
		return "", fmt.Errorf("compilateur gcc absent")
	}
	_ = os.MkdirAll(filepath.Dir(cacheBin), 0755)
	cr := executil.Run(ctx, 30*time.Second, "gcc", "-O2", src, "-o", cacheBin, "-lOpenCL", "-lm", "-lpthread")
	if cr.ExitCode != 0 {
		return "", fmt.Errorf("échec compilation OpenCL : %s", strings.TrimSpace(cr.Stderr))
	}
	return cacheBin, nil
}

func gpuEnvVars(gpuIDs []int) []string {
	if len(gpuIDs) == 0 {
		return nil
	}
	v := formatGPUEnv(gpuIDs)
	return []string{
		"CUDA_VISIBLE_DEVICES=" + v,
		"HIP_VISIBLE_DEVICES=" + v,
		"ROCR_VISIBLE_DEVICES=" + v,
	}
}

func runWithEnv(ctx context.Context, timeout time.Duration, extraEnv []string, bin string, args ...string) executil.CommandResult {
	if len(extraEnv) == 0 {
		return executil.Run(ctx, timeout, bin, args...)
	}
	cctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	cmd := exec.CommandContext(cctx, bin, args...)
	cmd.Env = append(os.Environ(), extraEnv...)
	outBuf := executil.NewLimitedBuffer(executil.DefaultMaxOutputBytes)
	errBuf := executil.NewLimitedBuffer(executil.DefaultMaxOutputBytes)
	cmd.Stdout = outBuf
	cmd.Stderr = errBuf
	err := cmd.Run()
	rc := 0
	if err != nil {
		rc = 1
		if ee, ok := err.(*exec.ExitError); ok {
			rc = ee.ExitCode()
		}
	}
	return executil.CommandResult{
		ExitCode: rc,
		Stdout:   outBuf.String(),
		Stderr:   errBuf.String(),
		Canceled: ctx.Err() != nil,
		TimedOut: cctx.Err() == context.DeadlineExceeded && ctx.Err() == nil,
		Err:      err,
	}
}
