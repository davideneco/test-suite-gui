// BenchSuite-Go — Binaire unique statique (moteur Go natif + UI Web locale uPlot + CLI).
// Priorité : chauffe / stabilité / détection de pannes matérielles sur serveurs Ubuntu Linux.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	benchsuitego "github.com/davideneco/benchsuite-go"
	"github.com/davideneco/benchsuite-go/internal/bench"
	"github.com/davideneco/benchsuite-go/internal/export"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/sysinfo"
	"github.com/davideneco/benchsuite-go/internal/verdict"
	"github.com/davideneco/benchsuite-go/internal/web"
)

func main() {
	if len(os.Args) < 2 {
		runServe(nil)
		return
	}
	sub := os.Args[1]
	switch sub {
	case "serve", "web", "ui":
		runServe(os.Args[2:])
	case "info":
		runInfo(os.Args[2:])
	case "tools":
		runTools()
	case "suites":
		runListSuites()
	case "run":
		os.Exit(runSuiteCLI(os.Args[2:]))
	case "bench":
		os.Exit(runBenchCLI(os.Args[2:]))
	case "net":
		os.Exit(runNetCLI(os.Args[2:]))
	case "render-html":
		os.Exit(runRenderHTML(os.Args[2:]))
	case "version", "--version", "-v":
		fmt.Printf("%s v%s (Go natif + uPlot)\n", benchsuitego.AppName, benchsuitego.AppVersion)
	case "help", "--help", "-h":
		printUsage()
	default:
		if strings.HasPrefix(sub, "-") {
			runServe(os.Args[1:])
			return
		}
		fmt.Fprintf(os.Stderr, "Commande inconnue : %s\n\n", sub)
		printUsage()
		os.Exit(1)
	}
}

func printUsage() {
	fmt.Printf(`%s v%s — Banc de validation thermique, stabilité & pannes (moteur Go + uPlot)

Utilisation :
  benchsuite-go [serve] [--listen 127.0.0.1:8787] [--out ~/BenchmarkResults]
      Démarre l'interface Web locale temps réel (utilisable aussi via tunnel SSH).

  benchsuite-go info [--json]
      Affiche l'inventaire matériel (CPU, RAM, GPU, disques SSD/HDD, NIC, protection OS).

  benchsuite-go tools
      Vérifie les outils externes et affiche les commandes d'installation Ubuntu (apt).

  benchsuite-go suites
      Liste les séquences embarquées (suites/*.json).

  benchsuite-go run <suite_id|fichier.json> [--out DIR] [--disks /dev/nvme1n1,...] [--gpus 0,1]
      Exécute une séquence complète en CLI et exporte JSON + CSV + HTML (uPlot).
      Codes de sortie : 0 = conforme, 1 = erreur de test, 2 = panne matérielle critique.

  benchsuite-go bench <cpu_stress|storage_fio_ssd|storage_fio_hdd|gpu_burn|gpu_fryer|gpu_oclburn|gpu_dcgm> [options]
      Exécute un benchmark unitaire en CLI et exporte JSON + CSV + HTML (uPlot).

  benchsuite-go net loopback <portA> <portB> [--mode bidir|tcp|udp] [--time 60] [--out DIR]
      Exécute un burn réseau physique port-à-port en double network namespace.

  benchsuite-go render-html <rapport.json> [--out DIR]
      Regénère un rapport HTML uPlot autonome à partir d'un fichier benchsuite_report_*.json.
`, benchsuitego.AppName, benchsuitego.AppVersion)
}

func defaultOutDir() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, "BenchmarkResults")
}

func runServe(args []string) {
	fs := flag.NewFlagSet("serve", flag.ExitOnError)
	listen := fs.String("listen", "127.0.0.1:8787", "Adresse d'écoute HTTP (ex. 0.0.0.0:8787 pour accès réseau)")
	outDir := fs.String("out", defaultOutDir(), "Dossier de sortie des rapports")
	_ = fs.Parse(args)

	srv := web.NewServer(*outDir)
	httpSrv := &http.Server{
		Addr:              *listen,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	go func() {
		<-ctx.Done()
		shCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = httpSrv.Shutdown(shCtx)
	}()

	fmt.Printf("⚡ %s v%s démarré sur http://%s\n", benchsuitego.AppName, benchsuitego.AppVersion, *listen)
	fmt.Printf("   Dossier des rapports : %s\n", *outDir)
	fmt.Printf("   En SSH depuis un autre poste : ssh -L 8787:127.0.0.1:8787 <utilisateur>@<serveur>\n")
	if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		fmt.Fprintf(os.Stderr, "Erreur serveur HTTP : %v\n", err)
		os.Exit(1)
	}
}

func runInfo(args []string) {
	fs := flag.NewFlagSet("info", flag.ExitOnError)
	asJSON := fs.Bool("json", false, "Sortie JSON brute")
	_ = fs.Parse(args)

	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()
	info := sysinfo.Collect(ctx)
	if *asJSON {
		b, _ := json.MarshalIndent(info, "", "  ")
		fmt.Println(string(b))
		return
	}
	fmt.Printf("%s v%s — Inventaire %s\n", benchsuitego.AppName, benchsuitego.AppVersion, info.Hostname)
	fmt.Printf("OS      : %s (%s)\n", info.OS, info.Kernel)
	fmt.Printf("CPU     : %v (sockets=%v, threads=%v)\n", info.CPU["modele"], info.CPU["sockets"], info.CPU["threads"])
	fmt.Printf("RAM     : %v Go\n", info.RAM["total_go"])
	fmt.Printf("GPU     : %d détecté(s)\n", len(info.GPUs))
	for _, g := range info.GPUs {
		fmt.Printf("  - GPU %d : [%s] %s (%s, %d MiB)\n", g.Index, g.Vendor, g.Name, g.PCIBus, g.VRAMMiB)
	}
	fmt.Printf("Disques : %d détecté(s)\n", len(info.Disks))
	for _, d := range info.Disks {
		st := "OK écriture"
		if !d.SafeWrite {
			st = "VERROUILLÉ (" + d.SafetyNote + ")"
		}
		fmt.Printf("  - [%s] %s (%s, %.1f Go) — %s\n", d.Media, d.Path, d.Bus, d.SizeGB, st)
	}
	fmt.Printf("Réseau  : %d interface(s) physique(s)\n", len(info.NICs))
	for _, n := range info.NICs {
		p := "testable"
		if n.Protected {
			p = "protégée (" + n.ProtectNote + ")"
		}
		fmt.Printf("  - %s (%s, %d Mb/s, %s) — %s\n", n.Name, n.OperState, n.SpeedMbps, n.Driver, p)
	}
}

func runTools() {
	fmt.Printf("%s v%s — État des outils (Ubuntu apt)\n\n", benchsuitego.AppName, benchsuitego.AppVersion)
	for _, t := range sysinfo.CollectTools() {
		mark := "✗"
		if t.Found {
			mark = "✓"
		}
		fmt.Printf("%s %-20s [%-9s] %s\n", mark, t.Name, t.Category, t.Role)
		if !t.Found {
			fmt.Printf("    ↳ Installer : %s\n", t.InstallCmd)
		}
	}
}

func runListSuites() {
	fmt.Printf("%s v%s — Séquences disponibles\n\n", benchsuitego.AppName, benchsuitego.AppVersion)
	for _, s := range bench.LoadSuites("suites") {
		fmt.Printf("• %-30s — %s (%d étape(s))\n", s.ID, s.Name, len(s.Steps))
	}
}

func runSuiteCLI(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "Usage : benchsuite-go run <suite_id|fichier.json> [--out DIR]")
		return 1
	}
	target := args[0]
	fs := flag.NewFlagSet("run", flag.ExitOnError)
	outDir := fs.String("out", defaultOutDir(), "Dossier de sortie")
	disksStr := fs.String("disks", "", "Disques FIO séparés par des virgules")
	gpusStr := fs.String("gpus", "", "Index GPU séparés par des virgules")
	_ = fs.Parse(args[1:])

	var suite *model.SuiteSpec
	if b, err := os.ReadFile(target); err == nil {
		var s model.SuiteSpec
		if err := json.Unmarshal(b, &s); err == nil {
			s.ID = strings.TrimSuffix(filepath.Base(target), ".json")
			suite = &s
		}
	}
	if suite == nil {
		for _, s := range bench.LoadSuites("suites") {
			if s.ID == target {
				cp := s
				suite = &cp
				break
			}
		}
	}
	if suite == nil {
		fmt.Fprintf(os.Stderr, "Séquence introuvable : %s\n", target)
		return 1
	}

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	baseReq := bench.RunRequest{
		Targets: splitCSV(*disksStr),
		GPUIDs:  parseIntCSV(*gpusStr),
	}
	cb := cliCallbacks()
	fmt.Printf("▶ Démarrage séquence : %s (%d étape(s))\n", suite.Name, len(suite.Steps))
	results := bench.RunSuite(ctx, *suite, baseReq, cb)
	return finalizeCLI(results, *outDir)
}

func runBenchCLI(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "Usage : benchsuite-go bench <bench_id> [--profile ID] [--time S] [--disks ...] [--gpus ...] [--out DIR]")
		return 1
	}
	benchID := args[0]
	fs := flag.NewFlagSet("bench", flag.ExitOnError)
	profile := fs.String("profile", "", "ID profil stress-ng ou fio")
	timeS := fs.Int("time", 0, "Durée en secondes (0 = défaut profil)")
	disksStr := fs.String("disks", "", "Cibles disques séparées par des virgules")
	gpusStr := fs.String("gpus", "", "Index GPU séparés par des virgules")
	host := fs.String("host", "", "Serveur iperf3")
	mode := fs.String("mode", "", "Mode réseau (bidir/tcp/udp)")
	outDir := fs.String("out", defaultOutDir(), "Dossier de sortie")
	_ = fs.Parse(args[1:])

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	req := bench.RunRequest{
		BenchID:   benchID,
		ProfileID: *profile,
		TimeS:     *timeS,
		Targets:   splitCSV(*disksStr),
		GPUIDs:    parseIntCSV(*gpusStr),
		Host:      *host,
		NetMode:   *mode,
	}
	res := bench.Dispatch(ctx, req, cliCallbacks())
	return finalizeCLI([]*model.BenchmarkResult{res}, *outDir)
}

func runNetCLI(args []string) int {
	if len(args) < 3 || args[0] != "loopback" {
		fmt.Fprintln(os.Stderr, "Usage : benchsuite-go net loopback <portA> <portB> [--mode bidir|tcp|udp] [--time 60] [--out DIR]")
		return 1
	}
	portA, portB := args[1], args[2]
	fs := flag.NewFlagSet("net", flag.ExitOnError)
	mode := fs.String("mode", "bidir", "Mode : bidir, tcp ou udp")
	timeS := fs.Int("time", 60, "Durée en secondes")
	outDir := fs.String("out", defaultOutDir(), "Dossier de sortie")
	_ = fs.Parse(args[3:])

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	req := bench.RunRequest{
		BenchID: "net_iperf_loopback",
		IfaceA:  portA,
		IfaceB:  portB,
		NetMode: *mode,
		TimeS:   *timeS,
	}
	res := bench.Dispatch(ctx, req, cliCallbacks())
	return finalizeCLI([]*model.BenchmarkResult{res}, *outDir)
}

func runRenderHTML(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "Usage : benchsuite-go render-html <rapport.json> [--out DIR]")
		return 1
	}
	src := args[0]
	fs := flag.NewFlagSet("render-html", flag.ExitOnError)
	outDir := fs.String("out", filepath.Dir(src), "Dossier de sortie HTML")
	_ = fs.Parse(args[1:])

	b, err := os.ReadFile(src)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Lecture impossible : %v\n", err)
		return 1
	}
	var payload model.ReportPayload
	if err := json.Unmarshal(b, &payload); err != nil {
		fmt.Fprintf(os.Stderr, "JSON invalide : %v\n", err)
		return 1
	}
	hp, err := export.ExportHTML(&payload, *outDir)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Erreur génération HTML uPlot : %v\n", err)
		return 1
	}
	fmt.Printf("✅ Rapport HTML uPlot généré : %s\n", hp)
	return 0
}

func cliCallbacks() bench.RunCallbacks {
	return bench.RunCallbacks{
		OnLog: func(line string) { fmt.Println(line) },
		OnFault: func(ev model.FaultEvent) {
			fmt.Fprintf(os.Stderr, "🚨 [PANNE %s] %s : %s\n", strings.ToUpper(ev.Severity), ev.Category, ev.Line)
		},
	}
}

func finalizeCLI(results []*model.BenchmarkResult, outDir string) int {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	sys := sysinfo.Collect(ctx)
	files, err := export.ExportAll(results, model.ReportMetadata{SystemName: sys.Hostname}, sys, outDir)
	if err != nil {
		fmt.Fprintf(os.Stderr, "Erreur export : %v\n", err)
	} else {
		fmt.Printf("\n✅ Rapports exportés :\n  HTML (uPlot) : %s\n  JSON         : %s\n  CSV          : %s\n", files["html"], files["json"], files["csv"])
	}

	v := verdict.Compute(results)
	if v != nil {
		fmt.Printf("\nVerdict : %s — %s\n", v.Label, v.Summary)
	}
	// Exit code 2 si panne matérielle critique (convention BenchSuite)
	for _, r := range results {
		if r != nil && r.Metrics != nil {
			if aborted, ok := r.Metrics["fault_aborted"].(bool); ok && aborted {
				return 2
			}
		}
	}
	if v != nil && v.Status == "fail" {
		return 1
	}
	return 0
}

func splitCSV(s string) []string {
	var out []string
	for _, p := range strings.Split(s, ",") {
		if t := strings.TrimSpace(p); t != "" {
			out = append(out, t)
		}
	}
	return out
}

func parseIntCSV(s string) []int {
	var out []int
	for _, p := range splitCSV(s) {
		if n, err := strconv.Atoi(p); err == nil {
			out = append(out, n)
		}
	}
	return out
}
