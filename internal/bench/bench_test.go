package bench

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
)

func TestLoadEmbeddedSuites(t *testing.T) {
	suites := LoadSuites("")
	if len(suites) < 10 {
		t.Fatalf("attendu >= 10 séquences embarquées, reçu %d", len(suites))
	}
	foundProto := false
	for _, s := range suites {
		if s.ID == "qualification_proto_complet" {
			foundProto = true
			if len(s.Steps) == 0 || len(s.Steps[0].Parallel) != 3 {
				t.Fatalf("groupe parallel attendu dans qualification_proto_complet, reçu %+v", s.Steps)
			}
		}
	}
	if !foundProto {
		t.Fatal("séquence embarquée qualification_proto_complet introuvable")
	}
}

func TestParseFioJSONPreservesHealthyDisksOnPartialError(t *testing.T) {
	// 1 disque en erreur (error: 5), 2 disques sains avec débits complets
	sample := `fio: warning: disk2 failed
{
  "jobs": [
    {"jobname":"disk0_nvme0n1","error":0,"job options":{"filename":"/dev/nvme0n1"},"read":{"bw_bytes":1048576000,"iops":256000,"lat_ns":{"mean":120000}},"write":{"bw_bytes":524288000,"iops":128000,"lat_ns":{"mean":210000}}},
    {"jobname":"disk1_nvme1n1","error":0,"job options":{"filename":"/dev/nvme1n1"},"read":{"bw_bytes":1048576000,"iops":256000,"lat_ns":{"mean":130000}},"write":{"bw_bytes":524288000,"iops":128000,"lat_ns":{"mean":220000}}},
    {"jobname":"disk2_nvme2n1","error":5,"job options":{"filename":"/dev/nvme2n1"},"read":{"bw_bytes":0,"iops":0},"write":{"bw_bytes":0,"iops":0}}
  ]
}`
	parsed := ParseFioJSON(sample)
	if parsed == nil {
		t.Fatal("ParseFioJSON doit réussir même avec des avertissements texte avant le JSON")
	}
	if parsed.ReadMiBs != 2000.0 || parsed.WriteMiBs != 1000.0 {
		t.Fatalf("débits agrégés inattendus : read=%.1f write=%.1f", parsed.ReadMiBs, parsed.WriteMiBs)
	}
	if len(parsed.Jobs) != 3 {
		t.Fatalf("attendu 3 détails jobs, reçu %d", len(parsed.Jobs))
	}
}

func TestParseIperfJSONPreservesPartialIntervalsOnError(t *testing.T) {
	sample := `{
		"intervals": [
			{"sum": {"end": 1.0, "bits_per_second": 9400000000, "retransmits": 0}},
			{"sum": {"end": 2.0, "bits_per_second": 9600000000, "retransmits": 2}}
		],
		"error": "the client has unexpectedly closed the connection"
	}`
	p := ParseIperfJSON(sample)
	if p == nil {
		t.Fatal("ParseIperfJSON a renvoyé nil")
	}
	if p.AvgMbps != 9500.0 {
		t.Fatalf("attendu 9500.0 Mbit/s, reçu %.1f", p.AvgMbps)
	}
	if len(p.SeriesMbps) != 2 || p.Retransmits != 2 || p.ErrorMsg == "" {
		t.Fatalf("parsing partiel incomplet : %+v", p)
	}
}

func TestStressEarlyStopMarksStoppedNotErrorAndKeepsSeries(t *testing.T) {
	tmp := t.TempDir()
	fakeStress := filepath.Join(tmp, "stress-ng")
	script := "#!/bin/sh\ntrap 'echo \"stress-ng: info: cpu 4 1.0 1.0 1.0 1234.5\"; exit 0' TERM INT\nsleep 20\n"
	if err := os.WriteFile(fakeStress, []byte(script), 0755); err != nil {
		t.Fatal(err)
	}

	origPath := os.Getenv("PATH")
	t.Setenv("PATH", tmp+string(os.PathListSeparator)+origPath)
	executil.ForgetToolCache()
	defer executil.ForgetToolCache()

	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		time.Sleep(1300 * time.Millisecond)
		cancel()
	}()

	res := RunStress(ctx, RunRequest{BenchID: "cpu_stress", ProfileID: "cpu_all_5m", TimeS: 30}, RunCallbacks{})
	if res.Status != "stopped" {
		t.Fatalf("un arrêt manuel doit produire status=stopped (jamais error), reçu %q (%s)", res.Status, res.Notes)
	}
	if _, ok := res.Metrics["series"]; !ok {
		t.Fatalf("les séries collectées jusqu'à l'arrêt doivent être conservées : %+v", res.Metrics)
	}
}
