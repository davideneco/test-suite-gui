// Package export génère les rapports BenchSuite-Go aux formats JSON (100 % compatible
// avec BenchSuite et le viewer Windows), CSV et HTML autonome propulsé par uPlot.
package export

import (
	"encoding/csv"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	benchsuitego "github.com/davideneco/benchsuite-go"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/sysinfo"
	"github.com/davideneco/benchsuite-go/internal/verdict"
)

// BuildPayload assemble le ReportPayload standardisé (compatible windows_viewer).
func BuildPayload(results []*model.BenchmarkResult, meta model.ReportMetadata, sys *sysinfo.FullInfo) *model.ReportPayload {
	sysName := strings.TrimSpace(meta.SystemName)
	if sysName == "" && sys != nil && sys.Hostname != "" {
		sysName = sys.Hostname
	}
	if sysName == "" {
		sysName, _ = os.Hostname()
	}
	if sysName == "" {
		sysName = "serveur"
	}
	meta.SystemName = sysName

	var snap map[string]any
	if sys != nil {
		snap = sys.ToSnapshotMap()
	} else {
		snap = map[string]any{"hostname": sysName}
	}

	sum := model.ReportSummary{BenchCount: len(results)}
	for _, r := range results {
		if r == nil {
			continue
		}
		switch r.Status {
		case "ok":
			sum.OK++
		case "error", "failed":
			sum.Failed++
		case "stopped":
			sum.Stopped++
		case "skipped":
			sum.Skipped++
		}
	}

	return &model.ReportPayload{
		BenchSuiteVersion: benchsuitego.AppVersion,
		Engine:            benchsuitego.AppName,
		ExportedAt:        time.Now().Format(time.RFC3339),
		Metadata:          meta,
		System: model.SystemBlock{
			Name:            sysName,
			SnapshotAtStart: snap,
		},
		Summary: sum,
		Verdict: verdict.Compute(results),
		Results: results,
	}
}

func timestampTag() string {
	return time.Now().Format("20060102_150405")
}

// ExportJSON écrit le rapport JSON complet dans outDir.
func ExportJSON(payload *model.ReportPayload, outDir string) (string, error) {
	if err := os.MkdirAll(outDir, 0755); err != nil {
		return "", err
	}
	path := filepath.Join(outDir, fmt.Sprintf("benchsuite_report_%s.json", timestampTag()))
	b, err := json.MarshalIndent(payload, "", "  ")
	if err != nil {
		return "", err
	}
	if err := os.WriteFile(path, b, 0644); err != nil {
		return "", err
	}
	return path, nil
}

// ExportCSV écrit une synthèse tabulaire CSV des métadonnées, du verdict et des résultats.
func ExportCSV(payload *model.ReportPayload, outDir string) (string, error) {
	if err := os.MkdirAll(outDir, 0755); err != nil {
		return "", err
	}
	path := filepath.Join(outDir, fmt.Sprintf("benchsuite_report_%s.csv", timestampTag()))
	f, err := os.Create(path)
	if err != nil {
		return "", err
	}
	defer f.Close()

	w := csv.NewWriter(f)
	_ = w.Write([]string{"section", "item", "key", "value"})
	_ = w.Write([]string{"metadata", "engine", "", payload.Engine})
	_ = w.Write([]string{"metadata", "system_name", "", payload.System.Name})
	_ = w.Write([]string{"metadata", "exported_at", "", payload.ExportedAt})
	_ = w.Write([]string{"metadata", "benchsuite_version", "", payload.BenchSuiteVersion})
	if payload.Metadata.Model != "" {
		_ = w.Write([]string{"metadata", "model", "", payload.Metadata.Model})
	}
	if payload.Metadata.Serial != "" {
		_ = w.Write([]string{"metadata", "serial", "", payload.Metadata.Serial})
	}
	if payload.Metadata.Operator != "" {
		_ = w.Write([]string{"metadata", "operator", "", payload.Metadata.Operator})
	}
	if payload.Verdict != nil {
		_ = w.Write([]string{"verdict", "status", "", payload.Verdict.Label})
		for _, r := range payload.Verdict.Rules {
			_ = w.Write([]string{"verdict", r.Level, r.Label, r.Detail})
		}
	}
	for _, r := range payload.Results {
		if r == nil {
			continue
		}
		_ = w.Write([]string{"result", r.Name, "category", r.Category})
		_ = w.Write([]string{"result", r.Name, "status", r.Status})
		_ = w.Write([]string{"result", r.Name, "duration_s", fmt.Sprintf("%.1f", r.DurationS)})
		if r.Score != nil {
			_ = w.Write([]string{"result", r.Name, "score", fmt.Sprintf("%.2f %s", *r.Score, r.Unit)})
		}
		keys := make([]string, 0, len(r.Metrics))
		for k := range r.Metrics {
			if k == "series" || k == "series_t" || k == "series_labels" || k == "jobs_details" || strings.HasPrefix(k, "series_") {
				continue
			}
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			v := r.Metrics[k]
			switch v.(type) {
			case map[string]any, []any, []float64, []model.FaultEvent:
				continue
			}
			_ = w.Write([]string{"result", r.Name, k, fmt.Sprint(v)})
		}
	}
	w.Flush()
	return path, w.Error()
}

// ExportAll génère en une passe JSON + CSV + HTML (uPlot) dans outDir.
func ExportAll(results []*model.BenchmarkResult, meta model.ReportMetadata, sys *sysinfo.FullInfo, outDir string) (map[string]string, error) {
	payload := BuildPayload(results, meta, sys)
	files := make(map[string]string)

	jp, err := ExportJSON(payload, outDir)
	if err != nil {
		return nil, err
	}
	files["json"] = jp

	cp, err := ExportCSV(payload, outDir)
	if err != nil {
		return nil, err
	}
	files["csv"] = cp

	hp, err := ExportHTML(payload, outDir)
	if err != nil {
		return nil, err
	}
	files["html"] = hp
	return files, nil
}
