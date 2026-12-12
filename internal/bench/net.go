package bench

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/sensors"
	"github.com/davideneco/benchsuite-go/internal/sysinfo"
)

// RunNetClient exécute iperf3 TCP/UDP vers un serveur distant et conserve les intervalles sur erreur.
func RunNetClient(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	durS := req.TimeS
	if durS <= 0 {
		durS = 60
	}
	host := strings.TrimSpace(req.Host)
	mode := strings.ToLower(strings.TrimSpace(req.NetMode))
	if mode == "" {
		if req.BenchID == "net_iperf_udp" {
			mode = "udp"
		} else {
			mode = "tcp"
		}
	}
	name := fmt.Sprintf("Réseau — iperf3 %s (%s, %d s)", strings.ToUpper(mode), host, durS)
	if !executil.ToolExists("iperf3") {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		res.Status = "skipped"
		res.Notes = "Outil iperf3 absent. Installer : sudo apt update && sudo apt install -y iperf3"
		res.Metrics["erreur"] = res.Notes
		return res
	}
	if host == "" {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		res.Status = "error"
		res.Notes = "Adresse IP ou nom d'hôte du serveur iperf3 manquant."
		res.Metrics["erreur"] = res.Notes
		return res
	}

	return runWatched(parentCtx, sensors.KindNetwork, nil, nil, nil, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		args := []string{"-c", host, "-t", strconvI(durS), "-P", "4", "-J"}
		if mode == "udp" {
			args = append(args, "-u", "-b", "0")
		} else if mode == "bidir" {
			args = append(args, "--bidir")
		}
		res.Metrics["host"] = host
		res.Metrics["mode"] = mode
		res.Metrics["time_s"] = durS
		res.Metrics["commande"] = "iperf3 " + strings.Join(args, " ")
		if cb.OnLog != nil {
			cb.OnLog("▶ " + res.Metrics["commande"].(string))
		}
		cr := executil.Run(ctx, time.Duration(durS+40)*time.Second, "iperf3", args...)
		res.RawOutput = strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		applyIperfParsed(res, ParseIperfJSON(cr.Stdout))

		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "iperf3 arrêté avant terme — intervalles mesurés conservés."
		} else if cr.ExitCode != 0 || cr.TimedOut {
			res.Status = "error"
			if errStr, _ := res.Metrics["erreur"].(string); errStr == "" {
				res.Metrics["erreur"] = fmt.Sprintf("iperf3 terminé avec code %d", cr.ExitCode)
			}
			res.Notes = fmt.Sprint(res.Metrics["erreur"])
		} else {
			res.Status = "ok"
		}
		return res
	})
}

// RunNetLoopback exécute un burn physique port-à-port entre deux interfaces locales (ex. ens1f2np2 <-> ens1f3np3)
// en isolant les deux ports dans deux network namespaces dédiés (ns_a / ns_b) afin d'éviter tout conflit
// NetworkManager, puis en rapatriant de manière synchrone chaque interface vers netns 1 avant ip netns del.
func RunNetLoopback(parentCtx context.Context, req RunRequest, cb RunCallbacks) *model.BenchmarkResult {
	durS := req.TimeS
	if durS <= 0 {
		durS = 60
	}
	ifaceA := strings.TrimSpace(req.IfaceA)
	ifaceB := strings.TrimSpace(req.IfaceB)
	mode := strings.ToLower(strings.TrimSpace(req.NetMode))
	if mode == "" {
		mode = "bidir"
	}
	name := fmt.Sprintf("Réseau port-à-port %s (%s ↔ %s)", strings.ToUpper(mode), ifaceA, ifaceB)

	if !executil.ToolExists("iperf3") || !executil.ToolExists("ip") {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		res.Status = "skipped"
		res.Notes = "Outils iperf3 et iproute2 requis. Installer : sudo apt update && sudo apt install -y iperf3 iproute2"
		res.Metrics["erreur"] = res.Notes
		return res
	}
	if ifaceA == "" || ifaceB == "" || ifaceA == ifaceB {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		res.Status = "error"
		res.Notes = "Sélectionner deux ports réseau physiques distincts (Port A et Port B)."
		res.Metrics["erreur"] = res.Notes
		return res
	}
	protected := sysinfo.ProtectedNICs(parentCtx)
	if reason, ok := protected[ifaceB]; ok {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		res.Status = "error"
		res.Notes = fmt.Sprintf("Refus sécurité : %s est protégé (%s) et ne peut pas être isolé en namespace.", ifaceB, reason)
		res.Metrics["erreur"] = res.Notes
		return res
	}
	if !executil.IsRoot() && !executil.CanSudoNonInteractive(parentCtx) {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		res.Status = "error"
		res.Notes = "Privilèges root (ou sudo sans mot de passe) requis pour créer les network namespaces."
		res.Metrics["erreur"] = res.Notes
		return res
	}

	// Compteurs matériels NIC avant le test (les sondes hwmon sont résolues par NewPoller avant le déplacement netns)
	errBeforeA := sensors.ReadNICErrorCounters(ifaceA)
	errBeforeB := sensors.ReadNICErrorCounters(ifaceB)

	return runWatched(parentCtx, sensors.KindNetwork, nil, nil, []string{ifaceA, ifaceB}, cb, func(ctx context.Context) *model.BenchmarkResult {
		res := model.NewResult(name, "Réseau", "Mbit/s")
		res.Metrics["iface_a"] = ifaceA
		res.Metrics["iface_b"] = ifaceB
		res.Metrics["mode"] = mode
		res.Metrics["time_s"] = durS

		tag := fmt.Sprintf("bs_go_%d_%d", os.Getpid(), time.Now().Unix()%10000)
		nsB := tag + "_b"
		nsA := tag + "_a"
		isolateA := false
		if _, protA := protected[ifaceA]; !protA {
			isolateA = true
		}

		const (
			ipA = "198.18.250.1"
			ipB = "198.18.250.2"
		)

		nmManagedA := false
		var srvCmd *exec.Cmd

		// Nettoyage garanti et rapatriement synchrone vers netns 1
		defer func() {
			cleanCtx := context.Background()
			if srvCmd != nil && srvCmd.Process != nil {
				executil.KillProcessGroup(srvCmd.Process.Pid, !executil.IsRoot())
			}
			// Rapatriement synchrone de ifaceB puis suppression de nsB
			returnIfaceFromNetns(cleanCtx, nsB, ifaceB)
			_ = executil.RunPrivileged(cleanCtx, 10*time.Second, "ip", "netns", "del", nsB)

			if isolateA {
				returnIfaceFromNetns(cleanCtx, nsA, ifaceA)
				_ = executil.RunPrivileged(cleanCtx, 10*time.Second, "ip", "netns", "del", nsA)
			} else {
				_ = executil.RunPrivileged(cleanCtx, 8*time.Second, "ip", "addr", "del", ipA+"/30", "dev", ifaceA)
				if nmManagedA && executil.ToolExists("nmcli") {
					_ = executil.RunPrivileged(cleanCtx, 8*time.Second, "nmcli", "dev", "set", ifaceA, "managed", "yes")
				}
			}

			// Delta erreurs matérielles NIC après retour dans init_net
			errAfterA := sensors.ReadNICErrorCounters(ifaceA)
			errAfterB := sensors.ReadNICErrorCounters(ifaceB)
			var totalDelta uint64
			for k, after := range errAfterA {
				if after > errBeforeA[k] {
					totalDelta += after - errBeforeA[k]
				}
			}
			for k, after := range errAfterB {
				if after > errBeforeB[k] {
					totalDelta += after - errBeforeB[k]
				}
			}
			res.Metrics["nic_hw_errors"] = totalDelta
		}()

		// 1. Préparer nsB + ifaceB
		if cb.OnLog != nil {
			cb.OnLog(fmt.Sprintf("▶ Isolation de %s dans namespace %s (%s/30)…", ifaceB, nsB, ipB))
		}
		if r := executil.RunPrivileged(ctx, 10*time.Second, "ip", "netns", "add", nsB); r.ExitCode != 0 {
			res.Status = "error"
			res.Notes = "Impossible de créer le namespace " + nsB + " : " + strings.TrimSpace(r.Stderr)
			res.Metrics["erreur"] = res.Notes
			return res
		}
		if r := executil.RunPrivileged(ctx, 10*time.Second, "ip", "link", "set", ifaceB, "netns", nsB); r.ExitCode != 0 {
			res.Status = "error"
			res.Notes = "Impossible de déplacer " + ifaceB + " dans " + nsB + " : " + strings.TrimSpace(r.Stderr)
			res.Metrics["erreur"] = res.Notes
			return res
		}
		_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsB, "link", "set", "lo", "up")
		_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsB, "addr", "flush", "dev", ifaceB)
		_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsB, "addr", "add", ipB+"/30", "dev", ifaceB)
		_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsB, "link", "set", ifaceB, "up")

		// 2. Préparer ifaceA (double netns idéal, sinon nmcli managed no en repli)
		if isolateA {
			if cb.OnLog != nil {
				cb.OnLog(fmt.Sprintf("▶ Isolation de %s dans namespace %s (%s/30 — évite tout conflit NetworkManager)…", ifaceA, nsA, ipA))
			}
			if r := executil.RunPrivileged(ctx, 10*time.Second, "ip", "netns", "add", nsA); r.ExitCode != 0 {
				res.Status = "error"
				res.Notes = "Impossible de créer le namespace " + nsA + " : " + strings.TrimSpace(r.Stderr)
				res.Metrics["erreur"] = res.Notes
				return res
			}
			if r := executil.RunPrivileged(ctx, 10*time.Second, "ip", "link", "set", ifaceA, "netns", nsA); r.ExitCode != 0 {
				res.Status = "error"
				res.Notes = "Impossible de déplacer " + ifaceA + " dans " + nsA + " : " + strings.TrimSpace(r.Stderr)
				res.Metrics["erreur"] = res.Notes
				return res
			}
			_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsA, "link", "set", "lo", "up")
			_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsA, "addr", "flush", "dev", ifaceA)
			_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsA, "addr", "add", ipA+"/30", "dev", ifaceA)
			_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsA, "link", "set", ifaceA, "up")
		} else {
			if executil.ToolExists("nmcli") {
				st := executil.Run(ctx, 5*time.Second, "nmcli", "-t", "-f", "DEVICE,STATE", "dev")
				if strings.Contains(st.Stdout, ifaceA+":") && !strings.Contains(st.Stdout, ifaceA+":unmanaged") {
					if r := executil.RunPrivileged(ctx, 8*time.Second, "nmcli", "dev", "set", ifaceA, "managed", "no"); r.ExitCode == 0 {
						nmManagedA = true
					}
				}
			}
			_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "addr", "replace", ipA+"/30", "dev", ifaceA)
			_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "link", "set", ifaceA, "up")
		}

		// Petite attente négociation lien physique (carrier)
		time.Sleep(2 * time.Second)

		// 3. Démarrer iperf3 -s dans nsB
		if executil.IsRoot() {
			srvCmd = exec.Command("ip", "netns", "exec", nsB, "iperf3", "-s", "-B", ipB, "-p", "5201")
		} else {
			srvCmd = exec.Command("sudo", "-n", "ip", "netns", "exec", nsB, "iperf3", "-s", "-B", ipB, "-p", "5201")
		}
		srvCmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
		if err := srvCmd.Start(); err != nil {
			res.Status = "error"
			res.Notes = "Impossible de démarrer iperf3 -s dans " + nsB + " : " + err.Error()
			res.Metrics["erreur"] = res.Notes
			return res
		}
		time.Sleep(600 * time.Millisecond)

		// 4. Exécuter le client iperf3 depuis nsA (ou init_net)
		clientArgs := []string{"-c", ipB, "-B", ipA, "-p", "5201", "-t", strconvI(durS), "-P", "4", "-J"}
		if mode == "udp" {
			clientArgs = append(clientArgs, "-u", "-b", "0")
		} else if mode == "bidir" {
			clientArgs = append(clientArgs, "--bidir")
		}

		var cr executil.CommandResult
		if isolateA {
			full := append([]string{"netns", "exec", nsA, "iperf3"}, clientArgs...)
			res.Metrics["commande"] = "ip " + strings.Join(full, " ")
			if cb.OnLog != nil {
				cb.OnLog("▶ " + res.Metrics["commande"].(string))
			}
			cr = executil.RunPrivileged(ctx, time.Duration(durS+40)*time.Second, "ip", full...)
		} else {
			res.Metrics["commande"] = "iperf3 " + strings.Join(clientArgs, " ")
			if cb.OnLog != nil {
				cb.OnLog("▶ " + res.Metrics["commande"].(string))
			}
			cr = executil.Run(ctx, time.Duration(durS+40)*time.Second, "iperf3", clientArgs...)
		}

		res.RawOutput = strings.TrimSpace(cr.Stdout + "\n" + cr.Stderr)
		applyIperfParsed(res, ParseIperfJSON(cr.Stdout))

		if cr.Canceled {
			res.Status = "stopped"
			res.Notes = "Burn réseau port-à-port arrêté avant terme — intervalles conservés."
		} else if cr.TimedOut {
			res.Status = "error"
			res.Notes = fmt.Sprintf("Délai dépassé (%d s) : vérifier le câble DAC/fibre entre %s et %s.", durS+40, ifaceA, ifaceB)
			res.Metrics["erreur"] = res.Notes
		} else if cr.ExitCode != 0 {
			res.Status = "error"
			if errStr, _ := res.Metrics["erreur"].(string); errStr == "" {
				res.Metrics["erreur"] = fmt.Sprintf("iperf3 terminé avec code %d", cr.ExitCode)
			}
			res.Notes = fmt.Sprint(res.Metrics["erreur"])
		} else {
			res.Status = "ok"
		}
		return res
	})
}

// returnIfaceFromNetns rapatrie de façon synchrone une interface physique vers init_net (PID 1)
// avant ip netns del et attend jusqu'à 5 s sa réapparition dans /sys/class/net/<iface>.
func returnIfaceFromNetns(ctx context.Context, nsName, iface string) {
	_ = executil.RunPrivileged(ctx, 6*time.Second, "ip", "-n", nsName, "addr", "flush", "dev", iface)
	_ = executil.RunPrivileged(ctx, 6*time.Second, "ip", "-n", nsName, "link", "set", iface, "down")
	_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "-n", nsName, "link", "set", iface, "netns", "1")

	sysPath := filepath.Join("/sys/class/net", iface)
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(sysPath); err == nil {
			break
		}
		time.Sleep(150 * time.Millisecond)
	}
	_ = executil.RunPrivileged(ctx, 8*time.Second, "ip", "link", "set", iface, "up")
}

// IperfParsed résume la sortie JSON iperf3 (y compris partielle sur erreur).
type IperfParsed struct {
	AvgMbps     float64
	Retransmits int
	Times       []float64
	SeriesMbps  []float64
	ErrorMsg    string
}

type iperfJSONDoc struct {
	Error     string `json:"error"`
	Intervals []struct {
		Sum struct {
			End           float64 `json:"end"`
			BitsPerSecond float64 `json:"bits_per_second"`
			Retransmits   int     `json:"retransmits"`
		} `json:"sum"`
		SumBidirReverse struct {
			BitsPerSecond float64 `json:"bits_per_second"`
		} `json:"sum_bidir_reverse"`
	} `json:"intervals"`
	End struct {
		SumSent struct {
			BitsPerSecond float64 `json:"bits_per_second"`
			Retransmits   int     `json:"retransmits"`
		} `json:"sum_sent"`
		SumReceived struct {
			BitsPerSecond float64 `json:"bits_per_second"`
		} `json:"sum_received"`
		Sum struct {
			BitsPerSecond float64 `json:"bits_per_second"`
		} `json:"sum"`
	} `json:"end"`
}

// ParseIperfJSON extrait les intervalles et le débit moyen même si iperf3 a renvoyé un champ "error".
func ParseIperfJSON(raw string) *IperfParsed {
	start := strings.Index(raw, "{")
	end := strings.LastIndex(raw, "}")
	if start < 0 || end <= start {
		return nil
	}
	var doc iperfJSONDoc
	if err := json.Unmarshal([]byte(raw[start:end+1]), &doc); err != nil {
		return nil
	}
	out := &IperfParsed{ErrorMsg: strings.TrimSpace(doc.Error)}
	var sumMbps float64
	for _, iv := range doc.Intervals {
		bps := iv.Sum.BitsPerSecond + iv.SumBidirReverse.BitsPerSecond
		mbps := math.Round((bps/1e6)*10) / 10
		out.Times = append(out.Times, math.Round(iv.Sum.End*10)/10)
		out.SeriesMbps = append(out.SeriesMbps, mbps)
		out.Retransmits += iv.Sum.Retransmits
		sumMbps += mbps
	}
	if doc.End.SumReceived.BitsPerSecond > 0 {
		out.AvgMbps = math.Round((doc.End.SumReceived.BitsPerSecond/1e6)*10) / 10
	} else if doc.End.SumSent.BitsPerSecond > 0 {
		out.AvgMbps = math.Round((doc.End.SumSent.BitsPerSecond/1e6)*10) / 10
	} else if doc.End.Sum.BitsPerSecond > 0 {
		out.AvgMbps = math.Round((doc.End.Sum.BitsPerSecond/1e6)*10) / 10
	} else if len(out.SeriesMbps) > 0 {
		out.AvgMbps = math.Round((sumMbps/float64(len(out.SeriesMbps)))*10) / 10
	}
	if doc.End.SumSent.Retransmits > out.Retransmits {
		out.Retransmits = doc.End.SumSent.Retransmits
	}
	return out
}

func applyIperfParsed(res *model.BenchmarkResult, p *IperfParsed) {
	if p == nil {
		return
	}
	if p.AvgMbps > 0 {
		sc := p.AvgMbps
		res.Score = &sc
		res.Metrics["debit_mbps"] = sc
	}
	if p.Retransmits > 0 {
		res.Metrics["retransmits"] = p.Retransmits
	}
	if len(p.SeriesMbps) > 0 {
		res.Metrics["series_t"] = p.Times
		res.Metrics["net_mbps"] = p.SeriesMbps
	}
	if p.ErrorMsg != "" {
		res.Metrics["erreur"] = p.ErrorMsg
	}
}

func strconvI(n int) string {
	return fmt.Sprintf("%d", n)
}
