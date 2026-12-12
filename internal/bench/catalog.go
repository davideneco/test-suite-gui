// Package bench implémente les moteurs d'exécution de benchmarks de BenchSuite-Go :
// stress-ng (CPU/RAM), fio (SSD/HDD), gpu-burn / gpu-fryer / OpenCL / DCGM (GPU),
// iperf3 client & boucle physique port-à-port netns (Réseau), ainsi que le moteur de séquences.
//
// Règle transversale : tout benchmark surveille les pannes matérielles (faults.Monitor),
// collecte les capteurs en parallèle (sensors.Poller), et conserve TOUJOURS les séries
// et scores partiels en cas d'erreur ou d'arrêt anticipé.
package bench

import (
	"context"
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	benchsuitego "github.com/davideneco/benchsuite-go"
	"github.com/davideneco/benchsuite-go/internal/faults"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/sensors"
)

// CatalogEntry décrit un test disponible dans le catalogue BenchSuite-Go.
type CatalogEntry struct {
	ID          string         `json:"id"`
	Name        string         `json:"name"`
	Category    string         `json:"category"`
	Description string         `json:"description"`
	DefaultS    int            `json:"default_time_s"`
	Tool        string         `json:"tool"`
	Params      map[string]any `json:"params,omitempty"`
}

// RunCallbacks regroupe les callbacks temps réel optionnels (UI Web SSE ou CLI).
type RunCallbacks struct {
	OnLog       func(line string)
	OnProgress  func(pct float64, msg string)
	OnTelemetry func(t float64, values map[string]float64, labels map[string]string)
	OnFault     func(ev model.FaultEvent)
}

// RunRequest décrit une demande d'exécution d'un test unitaire.
type RunRequest struct {
	BenchID     string         `json:"bench_id"`
	ProfileID   string         `json:"profile_id,omitempty"`
	TimeS       int            `json:"time_s,omitempty"`
	Targets     []string       `json:"targets,omitempty"`      // disques pour FIO
	GPUIDs      []int          `json:"gpu_ids,omitempty"`      // GPU cibles
	IfaceA      string         `json:"iface_a,omitempty"`      // Port A boucle réseau
	IfaceB      string         `json:"iface_b,omitempty"`      // Port B boucle réseau
	Host        string         `json:"host,omitempty"`         // Hôte iperf3 distant
	NetMode     string         `json:"net_mode,omitempty"`     // "bidir", "tcp", "udp"
	CustomArgs  string         `json:"custom_args,omitempty"`  // Options avancées CLI
	MediaFilter string         `json:"media_filter,omitempty"` // "SSD", "HDD", ""
	Params      map[string]any `json:"params,omitempty"`
}

// Catalog retourne la liste des benchmarks natifs de BenchSuite-Go (classés chauffe/stabilité/erreurs d'abord).
func Catalog() []CatalogEntry {
	return []CatalogEntry{
		// CPU + RAM (chauffe / stabilité)
		{ID: "cpu_stress", Name: "CPU / RAM — stress-ng", Category: "CPU + RAM", Description: "Chauffe thermique et stabilité CPU, RAM ou mixte (profils 5 min / 30 min / 4 h).", DefaultS: 300, Tool: "stress-ng"},
		// Stockage (SSD & HDD séparés)
		{ID: "storage_fio_ssd", Name: "Stockage SSD / NVMe — fio", Category: "Stockage", Description: "Chauffe aléatoire mixte, saturation lien PCIe ou intégrité CRC sur SSD/NVMe.", DefaultS: 1800, Tool: "fio"},
		{ID: "storage_fio_hdd", Name: "Stockage HDD — fio", Category: "Stockage", Description: "Chauffe soutenue et intégrité CRC adaptées aux disques mécaniques HDD.", DefaultS: 1800, Tool: "fio"},
		// GPU (chauffe / stabilité / erreurs)
		{ID: "gpu_burn", Name: "GPU — gpu-burn (CUDA vérifié)", Category: "GPU", Description: "Stress thermique CUDA avec vérification matricielle de calcul multi-GPU.", DefaultS: 300, Tool: "gpu-burn"},
		{ID: "gpu_fryer", Name: "GPU — gpu-fryer (puissance max)", Category: "GPU", Description: "Charge soutenue de puissance thermique sur GPU NVIDIA / ROCm.", DefaultS: 300, Tool: "gpu-fryer"},
		{ID: "gpu_oclburn", Name: "GPU — OpenCL Burn vérifié (toutes marques)", Category: "GPU", Description: "Burn thermique universel OpenCL (NVIDIA, AMD, Intel) avec contrôle d'erreurs.", DefaultS: 300, Tool: "gcc"},
		{ID: "gpu_dcgm", Name: "GPU — Diagnostic NVIDIA DCGM", Category: "GPU", Description: "Diagnostic matériel complet NVIDIA (dcgmi diag -r 3).", DefaultS: 300, Tool: "dcgmi"},
		// Réseau
		{ID: "net_iperf_loopback", Name: "Réseau — Boucle port-à-port (2 ports locaux)", Category: "Réseau", Description: "Burn physique entre 2 ports de la machine via double network namespace (TCP bidir/TCP/UDP).", DefaultS: 60, Tool: "iperf3"},
		{ID: "net_iperf_tcp", Name: "Réseau — iperf3 client (TCP / UDP)", Category: "Réseau", Description: "Test de stabilité réseau vers un serveur iperf3 distant avec compteurs d'erreurs NIC.", DefaultS: 60, Tool: "iperf3"},
	}
}

// LoadSuites charge toutes les séquences embarquées (suites/*.json) et les éventuelles suites locales du disque.
func LoadSuites(extraDir string) []model.SuiteSpec {
	byID := make(map[string]model.SuiteSpec)

	// 1. Séquences embarquées dans le binaire
	entries, _ := fs.ReadDir(benchsuitego.SuitesFS, "suites")
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".json") {
			continue
		}
		b, err := fs.ReadFile(benchsuitego.SuitesFS, "suites/"+e.Name())
		if err != nil {
			continue
		}
		var s model.SuiteSpec
		if err := json.Unmarshal(b, &s); err != nil {
			continue
		}
		s.ID = strings.TrimSuffix(e.Name(), ".json")
		if s.Name == "" {
			s.Name = s.ID
		}
		byID[s.ID] = s
	}

	// 2. Surcharges / ajouts depuis un dossier local si présent
	if extraDir != "" {
		if diskEntries, err := os.ReadDir(extraDir); err == nil {
			for _, e := range diskEntries {
				if e.IsDir() || !strings.HasSuffix(e.Name(), ".json") {
					continue
				}
				b, err := os.ReadFile(filepath.Join(extraDir, e.Name()))
				if err != nil {
					continue
				}
				var s model.SuiteSpec
				if err := json.Unmarshal(b, &s); err != nil {
					continue
				}
				s.ID = strings.TrimSuffix(e.Name(), ".json")
				if s.Name == "" {
					s.Name = s.ID
				}
				byID[s.ID] = s
			}
		}
	}

	out := make([]model.SuiteSpec, 0, len(byID))
	for _, s := range byID {
		out = append(out, s)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}

// attachFaults enregistre les événements matériels relevés par le moniteur dans result.Metrics.
func attachFaults(res *model.BenchmarkResult, fm *faults.Monitor) {
	if res == nil || fm == nil {
		return
	}
	evs := fm.Events()
	if len(evs) > 0 {
		res.Metrics["fault_events"] = evs
		res.Metrics["fault_source"] = fm.Source()
	}
	if fm.Critical() {
		res.Metrics["fault_aborted"] = true
		res.Status = "error"
		msg := "Test interrompu : panne matérielle critique détectée"
		if len(evs) > 0 {
			for _, ev := range evs {
				if ev.Severity == "critical" {
					msg = fmt.Sprintf("Panne matérielle critique : %s (%s)", ev.Category, ev.Line)
					break
				}
			}
		}
		res.Metrics["erreur"] = msg
		if res.Notes == "" {
			res.Notes = msg
		}
	}
}

// runWatched encadre un benchmark avec le moniteur de pannes et le collecteur de capteurs.
// En cas d'annulation utilisateur (parentCtx) -> status "stopped" ; en cas de panne critique -> status "error".
// Dans TOUS les cas, les séries collectées sont attachées au résultat final.
func runWatched(
	parentCtx context.Context,
	kind sensors.Kind,
	diskPaths []string,
	gpuIDs []int,
	nicNames []string,
	cb RunCallbacks,
	fn func(ctx context.Context) *model.BenchmarkResult,
) *model.BenchmarkResult {
	watchCtx, cancel := context.WithCancel(parentCtx)
	defer cancel()

	fm := faults.NewMonitor(cancel, func(ev model.FaultEvent) {
		if cb.OnFault != nil {
			cb.OnFault(ev)
		}
		if cb.OnLog != nil {
			cb.OnLog(fmt.Sprintf("[SURVEILLANCE %s] %s : %s", strings.ToUpper(ev.Severity), ev.Category, ev.Line))
		}
	})
	fm.Start()
	defer fm.Stop()

	poller := sensors.NewPoller(kind, time.Second, diskPaths, gpuIDs, nicNames, cb.OnTelemetry)
	poller.Start()

	t0 := time.Now()
	res := fn(watchCtx)
	poller.Stop()
	fm.Stop()

	if res == nil {
		res = model.NewResult("Benchmark", "Autre", "")
		res.Status = "error"
	}
	if res.DurationS <= 0 {
		res.DurationS = float64(int(time.Since(t0).Seconds()*10)) / 10
	}
	if res.Metrics == nil {
		res.Metrics = make(map[string]any)
	}
	poller.AttachMetrics(res.Metrics)
	attachFaults(res, fm)

	// Si l'utilisateur a stoppé manuellement (parentCtx annulé) et qu'il n'y a pas de panne critique,
	// ne jamais classer l'arrêt volontaire en erreur.
	if parentCtx.Err() != nil && !fm.Critical() && res.Status != "ok" {
		res.Status = "stopped"
		if res.Notes == "" {
			res.Notes = "Test arrêté par l'utilisateur — données relevées jusqu'à l'arrêt conservées."
		}
		delete(res.Metrics, "erreur")
	}
	return res
}

// Dispatch exécute un benchmark unitaire à partir d'une RunRequest.
func Dispatch(ctx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	switch req.BenchID {
	case "cpu_stress", "stress":
		return RunStress(ctx, req, cb)
	case "storage_fio_ssd", "storage_fio_hdd", "fio":
		return RunFio(ctx, req, cb)
	case "gpu_burn":
		return RunGPUBurn(ctx, req, cb)
	case "gpu_fryer":
		return RunGPUFryer(ctx, req, cb)
	case "gpu_oclburn":
		return RunGPUOpenCLBurn(ctx, req, cb)
	case "gpu_dcgm":
		return RunGPUDCGM(ctx, req, cb)
	case "net_iperf_loopback":
		return RunNetLoopback(ctx, req, cb)
	case "net_iperf_tcp", "net_iperf_udp":
		return RunNetClient(ctx, req, cb)
	default:
		r := model.NewResult(req.BenchID, "Autre", "")
		r.Status = "error"
		r.Notes = fmt.Sprintf("Benchmark inconnu : %s", req.BenchID)
		r.Metrics["erreur"] = r.Notes
		return r
	}
}
