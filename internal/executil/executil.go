// Package executil fournit l'exécution sécurisée des commandes externes :
// isolation en groupe de processus (Setpgid), arrêt propre SIGTERM -> SIGKILL
// de tout l'arbre, tampons de sortie bornés et liste blanche stricte pour sudo -n.
package executil

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"syscall"
	"time"
)

// DefaultMaxOutputBytes borne la sortie mémoire capturée par commande (4 Mio).
const DefaultMaxOutputBytes = 4 * 1024 * 1024

// AllowedPrivilegedBinaries limite strictement les binaires pouvant être lancés via sudo -n.
var AllowedPrivilegedBinaries = map[string]bool{
	"fio":        true,
	"smartctl":   true,
	"nvme":       true,
	"dmidecode":  true,
	"ipmitool":   true,
	"ip":         true,
	"nmcli":      true,
	"iperf3":     true,
	"stress-ng":  true,
	"dcgmi":      true,
	"xpu-smi":    true,
	"ethtool":    true,
	"kill":       true,
}

// LimitedBuffer est un tampon borné thread-safe évitant toute explosion mémoire
// lorsqu'un outil (ex. fio en erreur) produit une sortie massive.
type LimitedBuffer struct {
	mu        sync.Mutex
	buf       bytes.Buffer
	limit     int
	truncated bool
}

// NewLimitedBuffer crée un tampon limité à limit octets.
func NewLimitedBuffer(limit int) *LimitedBuffer {
	if limit <= 0 {
		limit = DefaultMaxOutputBytes
	}
	return &LimitedBuffer{limit: limit}
}

// Write implémente io.Writer en tronquant au-delà de la limite sans erreur.
func (b *LimitedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	rem := b.limit - b.buf.Len()
	if rem > 0 {
		if len(p) > rem {
			b.buf.Write(p[:rem])
			b.truncated = true
		} else {
			b.buf.Write(p)
		}
	} else {
		b.truncated = true
	}
	return len(p), nil
}

// String renvoie le contenu capturé (avec indication si tronqué).
func (b *LimitedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.truncated {
		return b.buf.String() + "\n[… sortie tronquée au-delà de la limite mémoire …]"
	}
	return b.buf.String()
}

// ToolCache mémorise les recherches de binaires dans le PATH.
var (
	toolMu    sync.RWMutex
	toolCache = make(map[string]string)
)

// FindTool recherche un binaire dans le PATH et les dossiers système courants.
func FindTool(name string) string {
	toolMu.RLock()
	if p, ok := toolCache[name]; ok {
		toolMu.RUnlock()
		return p
	}
	toolMu.RUnlock()

	p, err := exec.LookPath(name)
	if err != nil {
		for _, dir := range []string{"/usr/local/bin", "/usr/sbin", "/sbin", "/usr/bin", "/bin"} {
			cand := filepath.Join(dir, name)
			if st, e := os.Stat(cand); e == nil && !st.IsDir() && st.Mode()&0111 != 0 {
				p = cand
				break
			}
		}
	}
	toolMu.Lock()
	toolCache[name] = p
	toolMu.Unlock()
	return p
}

// ToolExists indique si un binaire est disponible sur la machine.
func ToolExists(name string) bool {
	return FindTool(name) != ""
}

// ForgetToolCache vide le cache de détection (utile après une installation d'outil).
func ForgetToolCache() {
	toolMu.Lock()
	toolCache = make(map[string]string)
	toolMu.Unlock()
}

// IsRoot indique si le processus courant tourne en UID 0.
func IsRoot() bool {
	return os.Geteuid() == 0
}

// CanSudoNonInteractive vérifie si sudo -n true réussit sans mot de passe.
func CanSudoNonInteractive(ctx context.Context) bool {
	if IsRoot() {
		return true
	}
	if !ToolExists("sudo") {
		return false
	}
	cctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	cmd := exec.CommandContext(cctx, "sudo", "-n", "true")
	return cmd.Run() == nil
}

// CommandResult contient le résultat complet d'une exécution bornée.
type CommandResult struct {
	ExitCode int
	Stdout   string
	Stderr   string
	Canceled bool
	TimedOut bool
	Err      error
}

// KillProcessGroup termine proprement tout le groupe de processus (SIGTERM puis SIGKILL).
func KillProcessGroup(pid int, useSudo bool) {
	if pid <= 0 {
		return
	}
	pgid, err := syscall.Getpgid(pid)
	if err != nil || pgid <= 0 {
		pgid = pid
	}
	send := func(sig syscall.Signal, sigName string) {
		if err := syscall.Kill(-pgid, sig); err == nil {
			return
		}
		if err := syscall.Kill(pid, sig); err == nil {
			return
		}
		if useSudo && ToolExists("sudo") {
			cctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			_ = exec.CommandContext(cctx, "sudo", "-n", "kill", "-"+sigName, "--", fmt.Sprintf("-%d", pgid)).Run()
		}
	}
	send(syscall.SIGTERM, "TERM")
	time.Sleep(350 * time.Millisecond)
	send(syscall.SIGKILL, "KILL")
}

// Run exécute une commande dans un groupe de processus isolé avec timeout et arrêt propre.
func Run(ctx context.Context, timeout time.Duration, name string, args ...string) CommandResult {
	return runInternal(ctx, timeout, false, nil, name, args...)
}

// RunPrivileged exécute une commande autorisée (liste blanche stricte) en root si nécessaire via sudo -n.
func RunPrivileged(ctx context.Context, timeout time.Duration, name string, args ...string) CommandResult {
	base := filepath.Base(name)
	if !AllowedPrivilegedBinaries[base] {
		return CommandResult{
			ExitCode: -1,
			Err:      fmt.Errorf("binaire non autorisé en mode privilégié : %s", base),
		}
	}
	useSudo := !IsRoot()
	if useSudo && !ToolExists("sudo") {
		return CommandResult{
			ExitCode: -1,
			Err:      errors.New("privilèges root requis mais sudo est absent"),
		}
	}
	return runInternal(ctx, timeout, useSudo, nil, name, args...)
}

// RunStreamed exécute une commande en transférant stdout/stderr en direct vers un writer optionnel.
func RunStreamed(ctx context.Context, timeout time.Duration, privileged bool, outWriter io.Writer, name string, args ...string) CommandResult {
	useSudo := false
	if privileged {
		base := filepath.Base(name)
		if !AllowedPrivilegedBinaries[base] {
			return CommandResult{
				ExitCode: -1,
				Err:      fmt.Errorf("binaire non autorisé en mode privilégié : %s", base),
			}
		}
		useSudo = !IsRoot()
	}
	return runInternal(ctx, timeout, useSudo, outWriter, name, args...)
}

func runInternal(parentCtx context.Context, timeout time.Duration, useSudo bool, streamWriter io.Writer, name string, args ...string) CommandResult {
	ctx := parentCtx
	var cancel context.CancelFunc
	if timeout > 0 {
		ctx, cancel = context.WithTimeout(parentCtx, timeout)
		defer cancel()
	}

	bin := name
	cmdArgs := args
	if useSudo {
		bin = "sudo"
		cmdArgs = append([]string{"-n", name}, args...)
	}

	cmd := exec.Command(bin, cmdArgs...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}

	stdoutBuf := NewLimitedBuffer(DefaultMaxOutputBytes)
	stderrBuf := NewLimitedBuffer(DefaultMaxOutputBytes)
	if streamWriter != nil {
		cmd.Stdout = io.MultiWriter(stdoutBuf, streamWriter)
		cmd.Stderr = io.MultiWriter(stderrBuf, streamWriter)
	} else {
		cmd.Stdout = stdoutBuf
		cmd.Stderr = stderrBuf
	}

	if err := cmd.Start(); err != nil {
		return CommandResult{
			ExitCode: -1,
			Stdout:   stdoutBuf.String(),
			Stderr:   stderrBuf.String(),
			Err:      err,
		}
	}

	done := make(chan error, 1)
	go func() {
		done <- cmd.Wait()
	}()

	var waitErr error
	canceled := false
	timedOut := false

	select {
	case waitErr = <-done:
	case <-ctx.Done():
		if errors.Is(ctx.Err(), context.DeadlineExceeded) && parentCtx.Err() == nil {
			timedOut = true
		} else {
			canceled = true
		}
		if cmd.Process != nil {
			KillProcessGroup(cmd.Process.Pid, useSudo)
		}
		select {
		case waitErr = <-done:
		case <-time.After(2 * time.Second):
			waitErr = ctx.Err()
		}
	}

	exitCode := 0
	if waitErr != nil {
		var ee *exec.ExitError
		if errors.As(waitErr, &ee) {
			exitCode = ee.ExitCode()
		} else {
			exitCode = -1
		}
	}

	return CommandResult{
		ExitCode: exitCode,
		Stdout:   stdoutBuf.String(),
		Stderr:   stderrBuf.String(),
		Canceled: canceled,
		TimedOut: timedOut,
		Err:      waitErr,
	}
}
