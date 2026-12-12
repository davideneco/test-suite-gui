package bench

import (
	"context"
	"fmt"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/sensors"
)

// StressProfile décrit un profil stress-ng orienté chauffe et stabilité.
type StressProfile struct {
	ID          string   `json:"id"`
	Name        string   `json:"name"`
	Category    string   `json:"category"` // "CPU + RAM"
	Kind        sensors.Kind
	DefaultS    int      `json:"default_time_s"`
	Description string   `json:"description"`
	Args        []string `json:"args"`
}

// StressProfiles retourne la grille de profils stress-ng compatibles avec suites/*.json.
func StressProfiles() []StressProfile {
	nCPU := runtime.NumCPU()
	if nCPU < 1 {
		nCPU = 1
	}
	nStr := strconv.Itoa(nCPU)
	return []StressProfile{
		{
			ID: "cpu_all_5m", Name: "CPU · Tous les threads — Chauffe 5 min",
			Category: "CPU + RAM", Kind: sensors.KindCPU, DefaultS: 300,
			Description: "Charge soutenue FPU/matrice sur tous les threads logiques (5 min).",
			Args:        []string{"--cpu", nStr, "--cpu-method", "matrixprod", "--metrics-brief"},
		},
		{
			ID: "cpu_all_30m", Name: "CPU · Tous les threads — Chauffe 30 min",
			Category: "CPU + RAM", Kind: sensors.KindCPU, DefaultS: 1800,
			Description: "Validation thermique CPU longue durée (30 min).",
			Args:        []string{"--cpu", nStr, "--cpu-method", "matrixprod", "--metrics-brief"},
		},
		{
			ID: "cpu_all_4h", Name: "CPU · Tous les threads — Burn-in 4 h",
			Category: "CPU + RAM", Kind: sensors.KindCPU, DefaultS: 14400,
			Description: "Burn-in thermique et stabilité CPU 4 heures.",
			Args:        []string{"--cpu", nStr, "--cpu-method", "matrixprod", "--metrics-brief"},
		},
		{
			ID: "ram_burn_5m", Name: "RAM · Burn mémoire 75 % — 5 min",
			Category: "CPU + RAM", Kind: sensors.KindRAM, DefaultS: 300,
			Description: "Stress bande passante et stabilité RAM avec vérification (75 % RAM, 5 min).",
			Args:        []string{"--vm", "4", "--vm-bytes", "75%", "--vm-keep", "--verify", "--metrics-brief"},
		},
		{
			ID: "ram_burn_30m", Name: "RAM · Burn mémoire 80 % — 30 min",
			Category: "CPU + RAM", Kind: sensors.KindRAM, DefaultS: 1800,
			Description: "Burn mémoire prolongé avec vérification d'intégrité (30 min).",
			Args:        []string{"--vm", "4", "--vm-bytes", "80%", "--vm-keep", "--verify", "--metrics-brief"},
		},
		{
			ID: "mix_30m", Name: "CPU + RAM · Mixte chauffe — 30 min",
			Category: "CPU + RAM", Kind: sensors.KindCPU, DefaultS: 1800,
			Description: "Charge combinée CPU (matrice) + RAM (70 % vérifiée) pendant 30 min.",
			Args:        []string{"--cpu", nStr, "--cpu-method", "matrixprod", "--vm", "2", "--vm-bytes", "70%", "--vm-keep", "--verify", "--metrics-brief"},
		},
		{
			ID: "mix_4h", Name: "CPU + RAM · Mixte burn-in — 4 h",
			Category: "CPU + RAM", Kind: sensors.KindCPU, DefaultS: 14400,
			Description: "Burn-in combiné CPU + RAM longue durée (4 h).",
			Args:        []string{"--cpu", nStr, "--cpu-method", "matrixprod", "--vm", "2", "--vm-bytes", "70%", "--vm-keep", "--verify", "--metrics-brief"},
		},
	}
}

func findStressProfile(id string) StressProfile {
	for _, p := range StressProfiles() {
		if p.ID == id {
			return p
		}
	}
	return StressProfiles()[0]
}

var stressBogoRe = regexp.MustCompile(`(?i)stress-ng:.*\b(?:cpu|vm)\s+\d+\s+[\d.]+\s+[\d.]+\s+[\d.]+\s+([\d.]+)`)

// RunStress exécute stress-ng avec surveillance pannes, capteurs CPU/RAM multi-socket et arrêt propre.
func RunStress(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	prof := findStressProfile(req.ProfileID)
	durS := req.TimeS
	if durS <= 0 {
		durS = prof.DefaultS
	}
	name := prof.Name
	if req.TimeS > 0 && req.TimeS != prof.DefaultS {
		name = fmt.Sprintf("%s (%d s)", strings.Split(prof.Name, " — ")[0], durS)
	}

	if !executil.ToolExists("stress-ng") {
		res := model.NewResult(name, prof.Category, "bogo-ops/s")
		res.Status = "skipped"
		res.Notes = "Outil stress-ng absent. Installer : sudo apt update && sudo apt install -y stress-ng"
		res.Metrics["erreur"] = res.Notes
		return res
	}

	args := append([]string(nil), prof.Args...)
	if strings.TrimSpace(req.CustomArgs) != "" {
		args = strings.Fields(req.CustomArgs)
	}
	args = append(args, "--timeout", fmt.Sprintf("%ds", durS))

	return runWatched(parentCtx, prof.Kind, nil, nil, nil, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, prof.Category, "bogo-ops/s")
		res.Metrics["profile_id"] = prof.ID
		res.Metrics["time_s"] = durS
		res.Metrics["commande"] = "stress-ng " + strings.Join(args, " ")

		if cb.OnLog != nil {
			cb.OnLog("▶ " + res.Metrics["commande"].(string))
		}

		// Goroutine de progression temporelle
		progDone := make(chan struct{})
		go func() {
			t0 := time.Now()
			tk := time.NewTicker(time.Second)
			defer tk.Stop()
			for {
				select {
				case <-progDone:
					return
				case <-ctx.Done():
					return
				case <-tk.C:
					if cb.OnProgress != nil && durS > 0 {
						pct := time.Since(t0).Seconds() / float64(durS)
						if pct > 0.99 {
							pct = 0.99
						}
						cb.OnProgress(pct, fmt.Sprintf("%s — %.0f / %d s", name, time.Since(t0).Seconds(), durS))
					}
				}
			}
		}()

		timeout := time.Duration(durS+60) * time.Second
		cr := executil.Run(ctx, timeout, "stress-ng", args...)
		close(progDone)

		combined := strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		res.RawOutput = combined

		// Extraire bogo-ops/s même sur arrêt anticipé si présent
		var totalBogo float64
		for _, m := range stressBogoRe.FindAllStringSubmatch(combined, -1) {
			if len(m) >= 2 {
				if v, err := strconv.ParseFloat(m[1], 64); err == nil {
					totalBogo += v
				}
			}
		}
		if totalBogo > 0 {
			sc := float64(int(totalBogo*10)) / 10
			res.Score = &sc
			res.Metrics["bogo_ops_s"] = sc
		}

		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "Test arrêté avant terme — données et courbes conservées."
		} else if cr.TimedOut {
			res.Status = "error"
			res.Notes = fmt.Sprintf("Délai dépassé (%d s)", durS+60)
			res.Metrics["erreur"] = res.Notes
		} else if cr.ExitCode != 0 {
			res.Status = "error"
			res.Notes = fmt.Sprintf("stress-ng terminé avec code %d", cr.ExitCode)
			res.Metrics["erreur"] = res.Notes
		} else {
			res.Status = "ok"
			if cb.OnProgress != nil {
				cb.OnProgress(1.0, name+" — terminé")
			}
		}
		return res
	})
}
