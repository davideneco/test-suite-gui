// Package verdict calcule le verdict automatique orienté chauffe / stabilité / erreurs matérielles.
// Règle d'or : une limite constructeur inconnue n'est jamais inventée (critère « non évalué »),
// et un test arrêté manuellement (« stopped ») génère un avertissement, jamais un faux échec.
package verdict

import (
	"fmt"
	"strings"

	"github.com/davideneco/benchsuite-go/internal/model"
)

// Compute évalue les résultats d'une campagne et retourne le Verdict global.
func Compute(results []*model.BenchmarkResult) *model.Verdict {
	if len(results) == 0 {
		return nil
	}

	v := &model.Verdict{
		Status: "pass",
		Label:  "CONFORME",
	}

	var failedTests []string
	var stoppedTests []string
	var faultCrit []string
	var faultWarn []string
	var throttled []string
	var nicErrors []string

	for _, r := range results {
		if r == nil {
			continue
		}
		switch r.Status {
		case "error", "failed":
			failedTests = append(failedTests, r.Name)
		case "stopped":
			stoppedTests = append(stoppedTests, r.Name)
		}
		if r.Metrics == nil {
			continue
		}
		if aborted, ok := r.Metrics["fault_aborted"].(bool); ok && aborted {
			faultCrit = append(faultCrit, r.Name)
		}
		if rawEvs, ok := r.Metrics["fault_events"]; ok {
			switch evs := rawEvs.(type) {
			case []model.FaultEvent:
				for _, ev := range evs {
					if ev.Severity == "critical" {
						faultCrit = appendUnique(faultCrit, fmt.Sprintf("%s (%s)", r.Name, ev.Category))
					} else {
						faultWarn = appendUnique(faultWarn, fmt.Sprintf("%s (%s)", r.Name, ev.Category))
					}
				}
			}
		}
		for k, val := range r.Metrics {
			if strings.HasSuffix(k, "_throttle_thermal_detected") {
				if b, ok := val.(bool); ok && b {
					throttled = appendUnique(throttled, fmt.Sprintf("%s (%s)", r.Name, strings.TrimSuffix(k, "_throttle_thermal_detected")))
				}
			}
			if k == "nic_hw_errors" {
				if n := toFloat(val); n > 0 {
					nicErrors = appendUnique(nicErrors, fmt.Sprintf("%s (%.0f erreurs NIC)", r.Name, n))
				}
			}
		}
	}

	// Règle 1 : Pannes matérielles critiques (Xid, MCE, AER, ECC UE, OOM, surchauffe)
	if len(faultCrit) > 0 {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:     "hardware_faults",
			Label:  "Pannes matérielles critiques (Xid / MCE / AER / ECC / OOM)",
			Level:  "fail",
			Detail: strings.Join(faultCrit, " ; "),
		})
	} else if len(faultWarn) > 0 {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:     "hardware_faults",
			Label:  "Événements matériels mineurs (journal noyau)",
			Level:  "warn",
			Detail: strings.Join(faultWarn, " ; "),
		})
	} else {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:    "hardware_faults",
			Label: "Aucune panne matérielle critique détectée (Xid / MCE / AER / ECC / OOM)",
			Level: "pass",
		})
	}

	// Règle 2 : Exécution des tests
	if len(failedTests) > 0 {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:     "test_execution",
			Label:  "Exécution des benchmarks",
			Level:  "fail",
			Detail: fmt.Sprintf("%d test(s) en erreur : %s", len(failedTests), strings.Join(failedTests, ", ")),
		})
	} else if len(stoppedTests) > 0 {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:     "test_execution",
			Label:  "Exécution des benchmarks",
			Level:  "warn",
			Detail: fmt.Sprintf("%d test(s) arrêté(s) avant terme : %s", len(stoppedTests), strings.Join(stoppedTests, ", ")),
		})
	} else {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:     "test_execution",
			Label:  "Exécution des benchmarks",
			Level:  "pass",
			Detail: fmt.Sprintf("%d test(s) terminé(s) sans erreur", len(results)),
		})
	}

	// Règle 3 : Throttling thermique GPU
	if len(throttled) > 0 {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:     "thermal_throttling",
			Label:  "Throttling thermique matériel",
			Level:  "warn",
			Detail: strings.Join(throttled, " ; "),
		})
	}

	// Règle 4 : Erreurs matérielles réseau (CRC / drops / frame)
	if len(nicErrors) > 0 {
		v.Rules = append(v.Rules, model.VerdictRule{
			ID:     "nic_hw_errors",
			Label:  "Compteurs d'erreurs matérielles NIC",
			Level:  "warn",
			Detail: strings.Join(nicErrors, " ; "),
		})
	}

	hasFail, hasWarn := false, false
	for _, r := range v.Rules {
		switch r.Level {
		case "fail":
			hasFail = true
		case "warn":
			hasWarn = true
		}
	}
	switch {
	case hasFail:
		v.Status = "fail"
		v.Label = "NON CONFORME"
		v.Summary = "Au moins un critère critique a échoué (erreur de test ou panne matérielle)."
	case hasWarn:
		v.Status = "warn"
		v.Label = "AVERTISSEMENT"
		v.Summary = "Tests terminés avec avertissement(s) à vérifier (arrêt anticipé, throttling ou événement mineur)."
	default:
		v.Status = "pass"
		v.Label = "CONFORME"
		v.Summary = "Tous les contrôles chauffe / stabilité / erreurs matérielles sont conformes."
	}
	return v
}

func appendUnique(list []string, s string) []string {
	for _, x := range list {
		if x == s {
			return list
		}
	}
	return append(list, s)
}

func toFloat(v any) float64 {
	switch x := v.(type) {
	case float64:
		return x
	case int:
		return float64(x)
	case int64:
		return float64(x)
	case uint64:
		return float64(x)
	default:
		return 0
	}
}
