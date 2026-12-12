package export

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/davideneco/benchsuite-go/internal/model"
)

func TestExportAllAndUPlotHTMLInNode(t *testing.T) {
	tmp := t.TempDir()
	sc := 120000.0
	cpuRes := model.NewResult("CPU · Tous les threads — Chauffe 5 min", "CPU + RAM", "bogo-ops/s")
	cpuRes.Score = &sc
	cpuRes.DurationS = 300
	cpuRes.Metrics = map[string]any{
		"series": map[string]any{
			"t":       []float64{0, 10, 20},
			"temp":    []float64{72.1, 90.5, 93.5},
			"temp_s1": []float64{70.0, 84.0, 84.8},
			"power":   []float64{180.0, 240.0, 245.0},
		},
	}

	errRes := model.NewResult("[HDD] fio — HDD Chauffe", "Stockage", "MiB/s")
	errRes.Status = "error"
	errRes.Notes = "Erreur I/O sur /dev/sdc — données des autres disques conservées"
	errRes.Metrics = map[string]any{
		"media":  "HDD",
		"path":   "/dev/sda,/dev/sdb",
		"erreur": "I/O error on /dev/sdc",
		"series": map[string]any{
			"t":         []float64{0, 10, 20},
			"ssd0_temp": []float64{32.0, 35.0, 36.2},
			"ssd1_temp": []float64{31.0, 33.5, 34.8},
		},
	}

	files, err := ExportAll([]*model.BenchmarkResult{cpuRes, errRes}, model.ReportMetadata{
		SystemName: "srv-go-test",
		Operator:   "David",
	}, nil, tmp)
	if err != nil {
		t.Fatalf("ExportAll échoué : %v", err)
	}

	for _, kind := range []string{"json", "csv", "html"} {
		if _, err := os.Stat(files[kind]); err != nil {
			t.Fatalf("fichier %s manquant : %v", kind, err)
		}
	}

	// Vérifier le JSON produit
	jb, _ := os.ReadFile(files["json"])
	var pl model.ReportPayload
	if err := json.Unmarshal(jb, &pl); err != nil {
		t.Fatalf("JSON invalide : %v", err)
	}
	if pl.Engine != "BenchSuite-Go" || pl.Summary.BenchCount != 2 || pl.Summary.Failed != 1 {
		t.Fatalf("résumé JSON inattendu : %+v", pl.Summary)
	}
	if pl.Verdict == nil || pl.Verdict.Status != "fail" {
		t.Fatalf("verdict attendu fail (1 test en erreur), reçu %+v", pl.Verdict)
	}

	// Vérifier le HTML uPlot (embarqué hors-ligne + renommage + Node.js)
	hb, _ := os.ReadFile(files["html"])
	htmlDoc := string(hb)
	for _, needle := range []string{"uPlot", `id="renameSeriesBtn"`, `id="seriesRenamePanel"`, `id="payload"`, "BenchSuite-Go"} {
		if !strings.Contains(htmlDoc, needle) {
			t.Fatalf("élément attendu %q absent du rapport HTML uPlot", needle)
		}
	}

	node, err := exec.LookPath("node")
	if err != nil {
		return
	}

	// 1. Vérifier la syntaxe JS du dernier bloc <script> du rapport HTML
	rx := regexp.MustCompile(`(?s)<script>([^<].*?)</script>`)
	matches := rx.FindAllStringSubmatch(htmlDoc, -1)
	if len(matches) < 2 {
		t.Fatalf("attendu au moins 2 blocs script (uPlot + app), reçu %d", len(matches))
	}
	appJS := matches[len(matches)-1][1]
	jsFile := filepath.Join(tmp, "report_app.js")
	_ = os.WriteFile(jsFile, []byte(appJS), 0644)
	if out, err := exec.Command(node, "--check", jsFile).CombinedOutput(); err != nil {
		t.Fatalf("erreur syntaxe JS dans le rapport HTML uPlot : %s", string(out))
	}

	// 2. Tester la logique CPU0/CPU1 + renommage interactif + réinitialisation sous Node.js
	mPay := regexp.MustCompile(`(?s)<script id="payload" type="application/json">(.*?)</script>`).FindStringSubmatch(htmlDoc)
	if len(mPay) < 2 {
		t.Fatal("bloc payload introuvable")
	}
	payJSON := strings.ReplaceAll(mPay[1], `<\/`, `</`)
	// Extraire le JS applicatif en remplaçant la lecture DOM de payload
	appNoDom := strings.Replace(appJS,
		"const payload = JSON.parse(document.getElementById('payload').textContent);",
		"const payload = "+payJSON+"; const _st={}; const localStorage={getItem:k=>_st[k]||null,setItem:(k,v)=>{_st[k]=String(v)}};",
		1,
	)
	testCode := appNoDom + `
const before = extractSeries(payload.results[0], 'temp').series.map(s => s.label);
setSeriesCustomLabel(0, 'series.temp', 'CPU Principal');
const afterRename = extractSeries(payload.results[0], 'temp').series.map(s => s.label);
delete payload.results[0].metrics.series_labels;
restoreSeriesLabels();
const afterRestore = extractSeries(payload.results[0], 'temp').series.map(s => s.label);
setSeriesCustomLabel(0, 'temp', '');
const afterReset = extractSeries(payload.results[0], 'temp').series.map(s => s.label);
console.log(JSON.stringify({before, afterRename, afterRestore, afterReset}));
`
	cmd := exec.Command(node, "-e", testCode)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("échec exécution JS Node : %v\n%s", err, string(out))
	}
	var resJS struct {
		Before       []string `json:"before"`
		AfterRename  []string `json:"afterRename"`
		AfterRestore []string `json:"afterRestore"`
		AfterReset   []string `json:"afterReset"`
	}
	if err := json.Unmarshal(out, &resJS); err != nil {
		t.Fatalf("JSON Node invalide : %v (%s)", err, string(out))
	}
	if strings.Join(resJS.Before, "|") != "CPU0 — température|CPU1 — température" {
		t.Fatalf("noms CPU0/CPU1 inattendus : %v", resJS.Before)
	}
	if resJS.AfterRename[0] != "CPU Principal" || resJS.AfterRestore[0] != "CPU Principal" {
		t.Fatalf("renommage / persistance localStorage échoué : %+v", resJS)
	}
	if resJS.AfterReset[0] != "CPU0 — température" {
		t.Fatalf("réinitialisation par défaut échouée : %+v", resJS)
	}

	// 3. Vérifier aussi la syntaxe JS de web/app.js
	if _, err := os.Stat("../../web/app.js"); err == nil {
		if out, err := exec.Command(node, "--check", "../../web/app.js").CombinedOutput(); err != nil {
			t.Fatalf("erreur syntaxe JS dans web/app.js : %s", string(out))
		}
	}
}
