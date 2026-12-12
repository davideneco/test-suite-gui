package bench

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strings"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/safety"
	"github.com/davideneco/benchsuite-go/internal/sensors"
	"github.com/davideneco/benchsuite-go/internal/sysinfo"
)

// FioProfile décrit un profil fio orienté chauffe/stabilité SSD ou HDD.
type FioProfile struct {
	ID          string   `json:"id"`
	Name        string   `json:"name"`
	Media       string   `json:"media"` // "SSD", "HDD", "ALL"
	RW          string   `json:"rw"`
	BS          string   `json:"bs"`
	IODepth     int      `json:"iodepth"`
	NumJobs     int      `json:"numjobs"`
	RWMixRead   int      `json:"rwmixread,omitempty"`
	Verify      string   `json:"verify,omitempty"`
	DefaultS    int      `json:"default_time_s"`
	Description string   `json:"description"`
	ExtraArgs   []string `json:"extra_args,omitempty"`
}

// FioProfiles retourne tous les profils FIO (y compris tous les IDs utilisés dans suites/*.json).
func FioProfiles() []FioProfile {
	return []FioProfile{
		// SSD / NVMe — Chauffe & Stabilité en priorité
		{
			ID: "heat_rand_mixed_1h", Name: "fio — Chauffe — Aléatoire mixte soutenu (4K 70/30)",
			Media: "SSD", RW: "randrw", BS: "4k", IODepth: 32, NumJobs: 2, RWMixRead: 70, DefaultS: 3600,
			Description: "Chauffe thermique maximale contrôleur + NAND SSD/NVMe (4K aléatoire 70 % lecture / 30 % écriture).",
		},
		{
			ID: "heat_seq_write_30m", Name: "fio — Chauffe — Écriture séquentielle soutenue (1M)",
			Media: "SSD", RW: "write", BS: "1m", IODepth: 16, NumJobs: 1, DefaultS: 1800,
			Description: "Sature le cache SLC et mesure la tenue thermique en écriture continue.",
		},
		{
			ID: "stab_verify_crc_30m", Name: "fio — Stabilité — Intégrité des données CRC32C",
			Media: "ALL", RW: "randwrite", BS: "16k", IODepth: 16, NumJobs: 1, Verify: "crc32c", DefaultS: 1800,
			Description: "Écriture + relecture avec vérification CRC32C de chaque bloc (détecte les corruptions silencieuses).",
		},
		{
			ID: "stab_small_io_flood_30m", Name: "fio — Stabilité — Flood petits blocs 4K",
			Media: "SSD", RW: "randrw", BS: "4k", IODepth: 64, NumJobs: 4, RWMixRead: 50, DefaultS: 1800,
			Description: "Charge IOPS extrême sur contrôleur NVMe et interruptions système.",
		},
		{
			ID: "stab_link_saturation_30m", Name: "fio — Stabilité — Saturation lien PCIe (128K)",
			Media: "SSD", RW: "randrw", BS: "128k", IODepth: 32, NumJobs: 2, RWMixRead: 50, DefaultS: 1800,
			Description: "Sollicite le lien PCIe en continu pour révéler d'éventuelles erreurs AER.",
		},
		{
			ID: "stress_nvme_1h", Name: "fio — Stress NVMe soutenu (4K/128K, 1 h)",
			Media: "SSD", RW: "randrw", BS: "4k", IODepth: 32, NumJobs: 2, RWMixRead: 70, DefaultS: 3600,
			Description: "Stress NVMe longue durée compatible suites existantes.",
		},
		// HDD — profils adaptés mécanique (file modérée, blocs plus gros)
		{
			ID: "hdd_heat_mixed_30m", Name: "fio — HDD Chauffe — Mixte soutenu (64K 70/30)",
			Media: "HDD", RW: "randrw", BS: "64k", IODepth: 8, NumJobs: 1, RWMixRead: 70, DefaultS: 1800,
			Description: "Chauffe mécanique + plateaux/têtes adaptée aux disques HDD.",
		},
		{
			ID: "hdd_stab_crc_30m", Name: "fio — HDD Stabilité — Intégrité CRC32C (128K)",
			Media: "HDD", RW: "write", BS: "128k", IODepth: 4, NumJobs: 1, Verify: "crc32c", DefaultS: 1800,
			Description: "Vérification CRC32C sur disque mécanique HDD.",
		},
		// Lecture seule (sans écriture, sans danger)
		{
			ID: "peak_seq1m_q8t1_read", Name: "fio — Lecture séquentielle 1M Q8T1 (lecture seule)",
			Media: "ALL", RW: "read", BS: "1m", IODepth: 8, NumJobs: 1, DefaultS: 60,
			Description: "Test en lecture seule non destructif (1M Q8T1).",
		},
		{
			ID: "ocp_cto3_qd1", Name: "fio — Latence QD1 4K lecture (lecture seule)",
			Media: "SSD", RW: "randread", BS: "4k", IODepth: 1, NumJobs: 1, DefaultS: 120,
			Description: "Mesure de latence à profondeur de file QD1 en lecture aléatoire 4K.",
		},
	}
}

func findFioProfile(id string, mediaHint string) FioProfile {
	for _, p := range FioProfiles() {
		if p.ID == id {
			return p
		}
	}
	if strings.EqualFold(mediaHint, "HDD") {
		for _, p := range FioProfiles() {
			if p.ID == "hdd_heat_mixed_30m" {
				return p
			}
		}
	}
	return FioProfiles()[0]
}

// RunFio exécute fio sur les disques cibles après validation fail-closed safety.CheckTargets.
// Conserve les résultats et températures des disques sains même si 1 disque échoue (rc != 0).
func RunFio(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	mediaHint := req.MediaFilter
	if mediaHint == "" {
		if req.BenchID == "storage_fio_hdd" {
			mediaHint = "HDD"
		} else if req.BenchID == "storage_fio_ssd" {
			mediaHint = "SSD"
		}
	}
	prof := findFioProfile(req.ProfileID, mediaHint)
	durS := req.TimeS
	if durS <= 0 {
		durS = prof.DefaultS
	}
	mediaTag := mediaHint
	if mediaTag == "" && prof.Media != "ALL" {
		mediaTag = prof.Media
	}

	name := prof.Name
	if mediaTag == "HDD" && !strings.Contains(strings.ToUpper(name), "HDD") {
		name = "[HDD] " + name
	} else if mediaTag == "SSD" && !strings.Contains(strings.ToUpper(name), "SSD") && !strings.Contains(strings.ToUpper(name), "NVME") {
		name = "[SSD] " + name
	}

	if !executil.ToolExists("fio") {
		res := model.NewResult(name, "Stockage", "MiB/s")
		res.Status = "skipped"
		res.Notes = "Outil fio absent. Installer : sudo apt update && sudo apt install -y fio"
		res.Metrics["erreur"] = res.Notes
		return res
	}

	// Résoudre les cibles disques si non spécifiées (uniquement disques SafeWrite du média demandé)
	targets := req.Targets
	if len(targets) == 0 {
		for _, d := range sysinfo.CollectDisks() {
			if !d.SafeWrite {
				continue
			}
			if mediaTag != "" && !strings.EqualFold(d.Media, mediaTag) {
				continue
			}
			targets = append(targets, d.Path)
		}
	}
	if len(targets) == 0 {
		res := model.NewResult(name, "Stockage", "MiB/s")
		res.Status = "error"
		res.Notes = fmt.Sprintf("Aucun disque cible %s sûr (non monté, hors disque OS) détecté ou sélectionné.", mediaTag)
		res.Metrics["erreur"] = res.Notes
		return res
	}

	writeMode := safety.IsWriteMode(prof.RW)
	okSafe, checks := safety.CheckTargets(targets, writeMode)
	if !okSafe {
		var blocked []string
		for _, c := range checks {
			if c.Status == "block" {
				blocked = append(blocked, fmt.Sprintf("%s (%s)", c.Target, c.Reason))
			}
		}
		res := model.NewResult(name, "Stockage", "MiB/s")
		res.Status = "error"
		res.Notes = "Sécurité disque — écriture refusée : " + strings.Join(blocked, " ; ")
		res.Metrics["erreur"] = res.Notes
		return res
	}

	// Construire les arguments fio (1 job par disque pour isoler les métriques et erreurs)
	args := []string{
		"--output-format=json",
		"--ioengine=libaio",
		"--direct=1",
		"--time_based",
		fmt.Sprintf("--runtime=%d", durS),
		fmt.Sprintf("--rw=%s", prof.RW),
		fmt.Sprintf("--bs=%s", prof.BS),
		fmt.Sprintf("--iodepth=%d", prof.IODepth),
		fmt.Sprintf("--numjobs=%d", prof.NumJobs),
		"--group_reporting=0",
	}
	if prof.RWMixRead > 0 {
		args = append(args, fmt.Sprintf("--rwmixread=%d", prof.RWMixRead))
	}
	if prof.Verify != "" {
		args = append(args, "--verify="+prof.Verify, "--verify_fatal=1", "--do_verify=1")
	}
	args = append(args, prof.ExtraArgs...)

	needPriv := false
	for i, t := range targets {
		if strings.HasPrefix(t, "/dev/") {
			needPriv = true
			if st, err := os.OpenFile(t, os.O_RDWR, 0); err == nil {
				st.Close()
				needPriv = false
			}
		}
		devShort := filepath.Base(t)
		args = append(args, fmt.Sprintf("--name=disk%d_%s", i, devShort), "--filename="+t)
		if !strings.HasPrefix(t, "/dev/") {
			args = append(args, "--size=1G")
		}
	}

	return runWatched(parentCtx, sensors.KindStorage, targets, nil, nil, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, "Stockage", "MiB/s")
		res.Metrics["profile_id"] = prof.ID
		res.Metrics["media"] = mediaTag
		res.Metrics["path"] = strings.Join(targets, ",")
		res.Metrics["mode"] = prof.RW
		res.Metrics["taille_bloc"] = prof.BS
		res.Metrics["time_s"] = durS
		res.Metrics["commande"] = "fio " + strings.Join(args, " ")

		if cb.OnLog != nil {
			cb.OnLog("▶ " + res.Metrics["commande"].(string))
		}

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

		timeout := time.Duration(durS+90) * time.Second
		var cr executil.CommandResult
		if needPriv && !executil.IsRoot() {
			cr = executil.RunPrivileged(ctx, timeout, "fio", args...)
		} else {
			cr = executil.Run(ctx, timeout, "fio", args...)
		}
		close(progDone)

		res.RawOutput = strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)

		// Parser le JSON fio même si cr.ExitCode != 0 (conservation des données des disques sains !)
		parsed := ParseFioJSON(cr.Stdout)
		if parsed != nil {
			res.Metrics["lecture_MiB_s"] = parsed.ReadMiBs
			res.Metrics["ecriture_MiB_s"] = parsed.WriteMiBs
			res.Metrics["lecture_IOPS"] = parsed.ReadIOPS
			res.Metrics["ecriture_IOPS"] = parsed.WriteIOPS
			if parsed.ReadLatMs > 0 {
				res.Metrics["lat_lect_moy_ms"] = parsed.ReadLatMs
			}
			if parsed.WriteLatMs > 0 {
				res.Metrics["lat_ecr_moy_ms"] = parsed.WriteLatMs
			}
			if len(parsed.Jobs) > 0 {
				res.Metrics["jobs_details"] = parsed.Jobs
			}
			total := math.Round((parsed.ReadMiBs+parsed.WriteMiBs)*10) / 10
			if total > 0 {
				res.Score = &total
			}
		}

		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "Test FIO arrêté avant terme — données et températures conservées."
		} else if cr.TimedOut {
			res.Status = "error"
			res.Notes = fmt.Sprintf("Délai FIO dépassé (%d s)", durS+90)
			res.Metrics["erreur"] = res.Notes
		} else if cr.ExitCode != 0 {
			res.Status = "error"
			errMsg := strings.TrimSpace(cr.Stderr)
			if errMsg == "" {
				errMsg = fmt.Sprintf("fio terminé avec code %d", cr.ExitCode)
			}
			if len(errMsg) > 300 {
				errMsg = errMsg[:300]
			}
			res.Notes = errMsg
			res.Metrics["erreur"] = errMsg
		} else {
			res.Status = "ok"
			if cb.OnProgress != nil {
				cb.OnProgress(1.0, name+" — terminé")
			}
		}
		return res
	})
}

// FioParsed synthétise la sortie JSON de fio (compatible erreurs partielles).
type FioParsed struct {
	ReadMiBs   float64
	WriteMiBs  float64
	ReadIOPS   float64
	WriteIOPS  float64
	ReadLatMs  float64
	WriteLatMs float64
	Jobs       []map[string]any
}

type fioJSONDoc struct {
	Jobs []struct {
		JobName    string `json:"jobname"`
		Error      int    `json:"error"`
		JobOptions struct {
			Filename string `json:"filename"`
		} `json:"job options"`
		Read struct {
			BWBytes float64 `json:"bw_bytes"`
			BW      float64 `json:"bw"`
			IOPS    float64 `json:"iops"`
			LatNS   struct {
				Mean float64 `json:"mean"`
			} `json:"lat_ns"`
			ClatNS struct {
				Mean float64 `json:"mean"`
			} `json:"clat_ns"`
		} `json:"read"`
		Write struct {
			BWBytes float64 `json:"bw_bytes"`
			BW      float64 `json:"bw"`
			IOPS    float64 `json:"iops"`
			LatNS   struct {
				Mean float64 `json:"mean"`
			} `json:"lat_ns"`
			ClatNS struct {
				Mean float64 `json:"mean"`
			} `json:"clat_ns"`
		} `json:"write"`
	} `json:"jobs"`
}

// ParseFioJSON extrait le bloc JSON même entouré d'avertissements texte sur stdout.
func ParseFioJSON(raw string) *FioParsed {
	start := strings.Index(raw, "{")
	end := strings.LastIndex(raw, "}")
	if start < 0 || end <= start {
		return nil
	}
	var doc fioJSONDoc
	if err := json.Unmarshal([]byte(raw[start:end+1]), &doc); err != nil {
		return nil
	}
	if len(doc.Jobs) == 0 {
		return nil
	}
	out := &FioParsed{}
	var rLatSum, wLatSum float64
	var rLatN, wLatN int

	for _, j := range doc.Jobs {
		rMiB := j.Read.BWBytes / (1024 * 1024)
		if rMiB == 0 && j.Read.BW > 0 {
			rMiB = j.Read.BW / 1024.0
		}
		wMiB := j.Write.BWBytes / (1024 * 1024)
		if wMiB == 0 && j.Write.BW > 0 {
			wMiB = j.Write.BW / 1024.0
		}
		rLat := j.Read.LatNS.Mean / 1e6
		if rLat == 0 {
			rLat = j.Read.ClatNS.Mean / 1e6
		}
		wLat := j.Write.LatNS.Mean / 1e6
		if wLat == 0 {
			wLat = j.Write.ClatNS.Mean / 1e6
		}

		out.ReadMiBs += rMiB
		out.WriteMiBs += wMiB
		out.ReadIOPS += j.Read.IOPS
		out.WriteIOPS += j.Write.IOPS
		if rLat > 0 {
			rLatSum += rLat
			rLatN++
		}
		if wLat > 0 {
			wLatSum += wLat
			wLatN++
		}
		out.Jobs = append(out.Jobs, map[string]any{
			"name":            j.JobName,
			"file":            j.JobOptions.Filename,
			"error":           j.Error,
			"lecture_MiB_s":   math.Round(rMiB*10) / 10,
			"ecriture_MiB_s":  math.Round(wMiB*10) / 10,
			"lecture_IOPS":    math.Round(j.Read.IOPS),
			"ecriture_IOPS":   math.Round(j.Write.IOPS),
			"lat_lect_moy_ms": math.Round(rLat*100) / 100,
			"lat_ecr_moy_ms":  math.Round(wLat*100) / 100,
		})
	}
	out.ReadMiBs = math.Round(out.ReadMiBs*10) / 10
	out.WriteMiBs = math.Round(out.WriteMiBs*10) / 10
	out.ReadIOPS = math.Round(out.ReadIOPS)
	out.WriteIOPS = math.Round(out.WriteIOPS)
	if rLatN > 0 {
		out.ReadLatMs = math.Round((rLatSum/float64(rLatN))*100) / 100
	}
	if wLatN > 0 {
		out.WriteLatMs = math.Round((wLatSum/float64(wLatN))*100) / 100
	}
	return out
}
