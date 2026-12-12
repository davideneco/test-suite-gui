package bench

import (
	"context"
	"fmt"
	"sync"
	"time"

	"github.com/davideneco/benchsuite-go/internal/model"
)

// RunSuite exécute une séquence complète suites/*.json (étapes en série, groupes "parallel" en goroutines, pauses).
func RunSuite(ctx context.Context, suite model.SuiteSpec, baseReq RunRequest, cb RunCallbacks) []*model.BenchmarkResult {
	var results []*model.BenchmarkResult
	totalSteps := len(suite.Steps)

	for i, step := range suite.Steps {
		if ctx.Err() != nil {
			break
		}
		if step.Pause > 0 {
			if cb.OnLog != nil {
				cb.OnLog(fmt.Sprintf("⏸ Pause refroidissement %d s (étape %d/%d)…", step.Pause, i+1, totalSteps))
			}
			select {
			case <-ctx.Done():
				break
			case <-time.After(time.Duration(step.Pause) * time.Second):
			}
			continue
		}

		if len(step.Parallel) > 0 {
			if cb.OnLog != nil {
				cb.OnLog(fmt.Sprintf("⚡ Groupe parallèle (%d tests simultanés — étape %d/%d)…", len(step.Parallel), i+1, totalSteps))
			}
			groupRes := make([]*model.BenchmarkResult, len(step.Parallel))
			var wg sync.WaitGroup
			for j, sub := range step.Parallel {
				wg.Add(1)
				go func(idx int, st model.SuiteStep) {
					defer wg.Done()
					groupRes[idx] = Dispatch(ctx, stepToRequest(st, baseReq), cb)
				}(j, sub)
			}
			wg.Wait()
			for _, r := range groupRes {
				if r != nil {
					results = append(results, r)
				}
			}
		} else {
			if cb.OnProgress != nil && totalSteps > 0 {
				cb.OnProgress(float64(i)/float64(totalSteps), fmt.Sprintf("Séquence %s — étape %d/%d", suite.Name, i+1, totalSteps))
			}
			r := Dispatch(ctx, stepToRequest(step, baseReq), cb)
			if r != nil {
				results = append(results, r)
			}
		}

		// Pause inter-étapes si configurée
		if suite.CooldownS > 0 && i < totalSteps-1 && ctx.Err() == nil {
			if cb.OnLog != nil {
				cb.OnLog(fmt.Sprintf("❄ Refroidissement inter-étapes (%d s)…", suite.CooldownS))
			}
			select {
			case <-ctx.Done():
			case <-time.After(time.Duration(suite.CooldownS) * time.Second):
			}
		}
	}

	if cb.OnProgress != nil && ctx.Err() == nil {
		cb.OnProgress(1.0, fmt.Sprintf("Séquence %s terminée (%d résultats)", suite.Name, len(results)))
	}
	return UniqueResultNames(results)
}

func stepToRequest(st model.SuiteStep, base RunRequest) RunRequest {
	req := base
	req.TimeS = st.TimeS
	req.Params = st.Params
	switch {
	case st.Stress != "":
		req.BenchID = "cpu_stress"
		req.ProfileID = st.Stress
	case st.Fio != "":
		req.BenchID = "storage_fio_ssd"
		req.ProfileID = st.Fio
	case st.Bench != "":
		req.BenchID = st.Bench
	}
	return req
}

// UniqueResultNames dédoublonne les noms identiques au sein d'un même rapport (ex. #2, #3).
func UniqueResultNames(results []*model.BenchmarkResult) []*model.BenchmarkResult {
	counts := make(map[string]int)
	for _, r := range results {
		if r != nil {
			counts[r.Name]++
		}
	}
	seen := make(map[string]int)
	for _, r := range results {
		if r == nil || counts[r.Name] <= 1 {
			continue
		}
		seen[r.Name]++
		r.Name = fmt.Sprintf("%s #%d", r.Name, seen[r.Name])
	}
	return results
}
