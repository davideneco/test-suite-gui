// Package faults surveille le journal noyau en continu (journalctl -k -f, repli dmesg --follow)
// et les erreurs ECC GPU (nvidia-smi) pendant l'exécution d'un benchmark.
// Sur panne matérielle critique (Xid critique, MCE/AER/ECC non corrigée, GPU tombé du bus, OOM,
// surchauffe critique, reset amdgpu), il déclenche l'annulation immédiate du test tout en
// conservant l'historique des événements et les données déjà mesurées.
package faults

import (
	"bufio"
	"context"
	"fmt"
	"os/exec"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
	"github.com/davideneco/benchsuite-go/internal/model"
)

const MaxEvents = 50

// CriticalXids répertorie les codes Xid NVIDIA critiques (documentation NVIDIA).
var CriticalXids = map[int]bool{
	48: true, 62: true, 64: true, 74: true, 79: true,
	94: true, 95: true, 119: true, 120: true, 140: true,
}

type patternRule struct {
	rx       *regexp.Regexp
	severity string
	category string
}

var (
	xidRe    = regexp.MustCompile(`NVRM: Xid \(([^)]*)\):\s*(\d+)`)
	patterns = []patternRule{
		{regexp.MustCompile(`(?i)GPU has fallen off the bus|fallen off the bus`), "critical", "GPU tombé du bus PCIe"},
		{regexp.MustCompile(`(?i)\[Hardware Error\].*(uncorrected|fatal)|Machine Check.*(uncorrected|fatal)|mce:.*uncorrected`), "critical", "Erreur machine check (MCE) non corrigée"},
		{regexp.MustCompile(`(?i)\[Hardware Error\]|Machine Check|mce:`), "warning", "Erreur machine check (MCE)"},
		{regexp.MustCompile(`(?i)AER:.*(uncorrected|fatal)|PCIe Bus Error:.*(Uncorrected|Fatal)`), "critical", "Erreur PCIe AER non corrigée"},
		{regexp.MustCompile(`(?i)AER:.*corrected|PCIe Bus Error:.*Corrected`), "warning", "Erreur PCIe AER corrigée"},
		{regexp.MustCompile(`(?i)EDAC.*\bUE\b|EDAC.*uncorrectable|Uncorrected error`), "critical", "Erreur mémoire ECC non corrigée (UE)"},
		{regexp.MustCompile(`(?i)EDAC.*\bCE\b|EDAC.*correctable`), "warning", "Erreur mémoire ECC corrigée (CE)"},
		{regexp.MustCompile(`(?i)amdgpu.*(ring .* timeout|GPU reset|fault)`), "critical", "Blocage / reset GPU AMD"},
		{regexp.MustCompile(`(?i)thermal.*(shutdown|critical)|Critical temperature reached|Temperature above threshold`), "critical", "Surchauffe critique"},
		{regexp.MustCompile(`(?i)(?:nvme\s+)?nvme\d+: .*(controller is down|I/O .*timeout|resetting controller|aborting)`), "warning", "Problème NVMe (timeout / reset)"},
		{regexp.MustCompile(`(?i)blk_update_request: I/O error|Buffer I/O error|I/O error, dev `), "warning", "Erreur d'E/S disque"},
		{regexp.MustCompile(`(?i)Out of memory:|oom-kill|Killed process`), "critical", "Manque de mémoire (OOM killer)"},
		{regexp.MustCompile(`(?i)NVLink.*(error|fail)|nvidia-nvswitch.*(error|fail|fatal)`), "warning", "Erreur NVLink / NVSwitch"},
	}
)

// ClassifyLine classe une ligne de journal noyau ; renvoie nil si sans intérêt.
func ClassifyLine(line string) *model.FaultEvent {
	trimmed := strings.TrimSpace(line)
	if trimmed == "" {
		return nil
	}
	if len(trimmed) > 300 {
		trimmed = trimmed[:300]
	}
	if m := xidRe.FindStringSubmatch(trimmed); len(m) == 3 {
		code, _ := strconv.Atoi(m[2])
		sev := "warning"
		if CriticalXids[code] {
			sev = "critical"
		}
		return &model.FaultEvent{
			Severity: sev,
			Category: fmt.Sprintf("NVIDIA Xid %d", code),
			Xid:      code,
			Device:   m[1],
			Line:     trimmed,
		}
	}
	for _, r := range patterns {
		if r.rx.MatchString(trimmed) {
			return &model.FaultEvent{
				Severity: r.severity,
				Category: r.category,
				Line:     trimmed,
			}
		}
	}
	return nil
}

// Monitor observe le matériel en arrière-plan pendant un test.
type Monitor struct {
	mu              sync.Mutex
	events          []model.FaultEvent
	critical        bool
	source          string
	t0              time.Time
	abortFn         context.CancelFunc
	onEvent         func(model.FaultEvent)
	abortOnCritical bool
	pollNvidia      bool
	eccBase         map[string]int

	stopCh chan struct{}
	wg     sync.WaitGroup
}

// NewMonitor initialise un moniteur matériel (sans démarrer les goroutines).
func NewMonitor(abortFn context.CancelFunc, onEvent func(model.FaultEvent)) *Monitor {
	return &Monitor{
		abortFn:         abortFn,
		onEvent:         onEvent,
		abortOnCritical: true,
		pollNvidia:      executil.ToolExists("nvidia-smi"),
		eccBase:         make(map[string]int),
		stopCh:          make(chan struct{}),
	}
}

// Start lance le suivi journalctl/dmesg et le polling ECC en arrière-plan (best-effort).
func (m *Monitor) Start() {
	m.mu.Lock()
	m.t0 = time.Now()
	m.mu.Unlock()

	m.wg.Add(1)
	go m.watchKernelLog()

	if m.pollNvidia {
		m.wg.Add(1)
		go m.watchNvidiaECC()
	}
}

// Stop arrête proprement les goroutines et les sous-processus de surveillance.
func (m *Monitor) Stop() {
	select {
	case <-m.stopCh:
		return
	default:
		close(m.stopCh)
	}
	m.wg.Wait()
}

// Events renvoie une copie des événements capturés.
func (m *Monitor) Events() []model.FaultEvent {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := make([]model.FaultEvent, len(m.events))
	copy(out, m.events)
	return out
}

// Critical indique si au moins une panne critique a été relevée.
func (m *Monitor) Critical() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.critical
}

// Source renvoie la source utilisée pour la surveillance noyau.
func (m *Monitor) Source() string {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.source
}

// Record ajoute un événement détecté et déclenche l'arrêt si critique.
func (m *Monitor) Record(ev model.FaultEvent) {
	m.mu.Lock()
	if !m.t0.IsZero() {
		ev.T = float64(int(time.Since(m.t0).Seconds()*10)) / 10
	}
	if len(m.events) < MaxEvents {
		m.events = append(m.events, ev)
	}
	triggerAbort := false
	if ev.Severity == "critical" {
		m.critical = true
		if m.abortOnCritical && m.abortFn != nil {
			triggerAbort = true
		}
	}
	cb := m.onEvent
	m.mu.Unlock()

	if cb != nil {
		cb(ev)
	}
	if triggerAbort {
		m.abortFn()
	}
}

func (m *Monitor) watchKernelLog() {
	defer m.wg.Done()
	var cmd *exec.Cmd
	if executil.ToolExists("journalctl") {
		cmd = exec.Command("journalctl", "-k", "-f", "-n", "0", "--no-pager", "-o", "short")
		m.mu.Lock()
		m.source = "journalctl -k"
		m.mu.Unlock()
	} else if executil.ToolExists("dmesg") {
		cmd = exec.Command("dmesg", "--follow", "--level=err,crit,alert,emerg,warn")
		m.mu.Lock()
		m.source = "dmesg --follow"
		m.mu.Unlock()
	} else {
		return
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return
	}
	if err := cmd.Start(); err != nil {
		return
	}

	go func() {
		<-m.stopCh
		if cmd.Process != nil {
			executil.KillProcessGroup(cmd.Process.Pid, false)
		}
	}()

	sc := bufio.NewScanner(stdout)
	buf := make([]byte, 0, 16*1024)
	sc.Buffer(buf, 256*1024)
	for sc.Scan() {
		select {
		case <-m.stopCh:
			return
		default:
		}
		if ev := ClassifyLine(sc.Text()); ev != nil {
			m.Record(*ev)
		}
	}
	_ = cmd.Wait()
}

func (m *Monitor) watchNvidiaECC() {
	defer m.wg.Done()
	poll := func(baseline bool) {
		ctx, cancel := context.WithTimeout(context.Background(), 4*time.Second)
		defer cancel()
		res := executil.Run(ctx, 4*time.Second, "nvidia-smi",
			"--query-gpu=index,pci.bus_id,ecc.errors.uncorrected.volatile.total",
			"--format=csv,noheader,nounits")
		if res.ExitCode != 0 {
			return
		}
		for _, line := range strings.Split(res.Stdout, "\n") {
			parts := strings.Split(line, ",")
			if len(parts) < 3 {
				continue
			}
			idx := strings.TrimSpace(parts[0])
			bus := strings.TrimSpace(parts[1])
			val, err := strconv.Atoi(strings.TrimSpace(parts[2]))
			if err != nil {
				continue
			}
			m.mu.Lock()
			prev, seen := m.eccBase[idx]
			if baseline || !seen {
				m.eccBase[idx] = val
				m.mu.Unlock()
				continue
			}
			if val > prev {
				delta := val - prev
				m.eccBase[idx] = val
				m.mu.Unlock()
				m.Record(model.FaultEvent{
					Severity: "critical",
					Category: "Erreur VRAM ECC non corrigée (NVIDIA)",
					Device:   fmt.Sprintf("GPU %s (%s)", idx, bus),
					Line:     fmt.Sprintf("+%d erreur(s) ECC VRAM non corrigée(s) sur GPU %s (total volatile : %d)", delta, idx, val),
				})
				continue
			}
			m.mu.Unlock()
		}
	}

	poll(true)
	tk := time.NewTicker(10 * time.Second)
	defer tk.Stop()
	for {
		select {
		case <-m.stopCh:
			return
		case <-tk.C:
			poll(false)
		}
	}
}
