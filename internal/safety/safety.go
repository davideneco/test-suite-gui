// Package safety protège les disques système et partitions montées contre toute écriture destructive.
// Comportement « fail-closed » : si le disque OS ne peut pas être identifié avec certitude
// (ex. ZFS/overlay sans source /dev), toute écriture brute sur /dev/* est bloquée.
package safety

import (
	"bufio"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// TargetCheck résume la vérification de sécurité sur une cible disque ou fichier.
type TargetCheck struct {
	Target string `json:"target"`
	Status string `json:"status"` // "ok", "warn", "block"
	Reason string `json:"reason"`
}

// MountInfo décrit une entrée pertinente de /proc/mounts.
type MountInfo struct {
	Source     string
	MountPoint string
	FSType     string
}

// ReadMounts lit /proc/mounts (ou un chemin personnalisé pour les tests).
func ReadMounts(procMountsPath string) ([]MountInfo, error) {
	if procMountsPath == "" {
		procMountsPath = "/proc/mounts"
	}
	f, err := os.Open(procMountsPath)
	if err != nil {
		return nil, err
	}
	defer f.Close()

	var out []MountInfo
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fields := strings.Fields(sc.Text())
		if len(fields) < 3 {
			continue
		}
		out = append(out, MountInfo{
			Source:     fields[0],
			MountPoint: fields[1],
			FSType:     fields[2],
		})
	}
	return out, sc.Err()
}

// BaseBlockDevice ramène une partition (nvme0n1p2, sda1) vers son disque parent (nvme0n1, sda).
func BaseBlockDevice(devName string, sysBlockRoot string) string {
	devName = strings.TrimPrefix(strings.TrimSpace(devName), "/dev/")
	if devName == "" {
		return ""
	}
	if sysBlockRoot == "" {
		sysBlockRoot = "/sys/class/block"
	}
	// Si /sys/class/block/<dev>/partition existe, le lien symbolique mène à .../block/<parent>/<dev>.
	partFile := filepath.Join(sysBlockRoot, devName, "partition")
	if _, err := os.Stat(partFile); err == nil {
		if realPath, err := filepath.EvalSymlinks(filepath.Join(sysBlockRoot, devName)); err == nil {
			parent := filepath.Base(filepath.Dir(realPath))
			if parent != "" && parent != "block" && parent != "." {
				return parent
			}
		}
	}
	// Repli syntaxique pour les noms courants Linux si sysfs indisponible.
	if strings.HasPrefix(devName, "nvme") || strings.HasPrefix(devName, "mmcblk") || strings.HasPrefix(devName, "loop") {
		if idx := strings.LastIndex(devName, "p"); idx > 0 {
			suffix := devName[idx+1:]
			if len(suffix) > 0 && isAllDigits(suffix) {
				return devName[:idx]
			}
		}
	} else {
		trimmed := strings.TrimRight(devName, "0123456789")
		if len(trimmed) > 0 && len(trimmed) < len(devName) && !strings.HasPrefix(devName, "dm-") && !strings.HasPrefix(devName, "md") {
			return trimmed
		}
	}
	return devName
}

func isAllDigits(s string) bool {
	for _, r := range s {
		if r < '0' || r > '9' {
			return false
		}
	}
	return true
}

// ExpandSlaves remonte récursivement les périphériques sous-jacents (LVM, dm-crypt, mdadm).
func ExpandSlaves(devName string, sysBlockRoot string, visited map[string]bool) []string {
	if sysBlockRoot == "" {
		sysBlockRoot = "/sys/class/block"
	}
	devName = strings.TrimPrefix(strings.TrimSpace(devName), "/dev/")
	if devName == "" || visited[devName] {
		return nil
	}
	visited[devName] = true
	base := BaseBlockDevice(devName, sysBlockRoot)
	res := []string{devName}
	if base != "" && base != devName {
		res = append(res, base)
	}
	for _, cand := range []string{devName, base} {
		if cand == "" {
			continue
		}
		entries, err := os.ReadDir(filepath.Join(sysBlockRoot, cand, "slaves"))
		if err != nil {
			continue
		}
		for _, e := range entries {
			res = append(res, ExpandSlaves(e.Name(), sysBlockRoot, visited)...)
		}
	}
	return res
}

// OSDisks détecte les disques physiques portant le système d'exploitation (/, /boot, /boot/efi, /usr, /var).
func OSDisks(procMountsPath, sysBlockRoot string) (map[string]bool, error) {
	mounts, err := ReadMounts(procMountsPath)
	if err != nil {
		return nil, err
	}
	osMountPoints := map[string]bool{
		"/": true, "/boot": true, "/boot/efi": true, "/usr": true, "/var": true,
	}
	disks := make(map[string]bool)
	visited := make(map[string]bool)
	for _, m := range mounts {
		if !osMountPoints[m.MountPoint] {
			continue
		}
		if !strings.HasPrefix(m.Source, "/dev/") {
			continue
		}
		resolved := m.Source
		if r, err := filepath.EvalSymlinks(m.Source); err == nil {
			resolved = r
		}
		devName := strings.TrimPrefix(resolved, "/dev/")
		for _, d := range ExpandSlaves(devName, sysBlockRoot, visited) {
			disks[d] = true
			if b := BaseBlockDevice(d, sysBlockRoot); b != "" {
				disks[b] = true
			}
		}
	}
	return disks, nil
}

// MountedDisks recense tous les disques (et leurs parents) ayant au moins une partition montée.
func MountedDisks(procMountsPath, sysBlockRoot string) (map[string][]string, error) {
	mounts, err := ReadMounts(procMountsPath)
	if err != nil {
		return nil, err
	}
	out := make(map[string][]string)
	for _, m := range mounts {
		if !strings.HasPrefix(m.Source, "/dev/") {
			continue
		}
		resolved := m.Source
		if r, err := filepath.EvalSymlinks(m.Source); err == nil {
			resolved = r
		}
		devName := strings.TrimPrefix(resolved, "/dev/")
		visited := make(map[string]bool)
		for _, d := range ExpandSlaves(devName, sysBlockRoot, visited) {
			out[d] = appendUnique(out[d], m.MountPoint)
			if b := BaseBlockDevice(d, sysBlockRoot); b != "" {
				out[b] = appendUnique(out[b], m.MountPoint)
			}
		}
	}
	return out, nil
}

func appendUnique(list []string, item string) []string {
	for _, x := range list {
		if x == item {
			return list
		}
	}
	return append(list, item)
}

// IsWriteMode indique si un mode FIO réalise des écritures destructives sur la cible.
func IsWriteMode(rw string) bool {
	m := strings.ToLower(strings.TrimSpace(rw))
	switch m {
	case "read", "randread":
		return false
	default:
		return true
	}
}

// CheckWriteTarget vérifie qu'une cible peut recevoir des écritures sans risque pour l'OS.
// Comportement fail-closed : toute erreur d'inspection ou ensemble OS vide bloque /dev/*.
func CheckWriteTarget(target string, writeMode bool, procMountsPath, sysBlockRoot string) TargetCheck {
	t := strings.TrimSpace(target)
	if t == "" {
		return TargetCheck{Target: t, Status: "block", Reason: "cible vide"}
	}
	if !writeMode {
		return TargetCheck{Target: t, Status: "ok", Reason: "lecture seule"}
	}

	isRawDev := strings.HasPrefix(t, "/dev/")
	if !isRawDev {
		// Fichier sur système de fichiers : vérifier que le dossier parent existe et est accessible.
		dir := t
		if st, err := os.Stat(t); err != nil || !st.IsDir() {
			dir = filepath.Dir(t)
		}
		if st, err := os.Stat(dir); err != nil || !st.IsDir() {
			return TargetCheck{Target: t, Status: "block", Reason: fmt.Sprintf("dossier parent introuvable : %s", dir)}
		}
		return TargetCheck{Target: t, Status: "ok", Reason: "fichier de test sur dossier valide"}
	}

	// Cible périphérique bloc brut (/dev/*) : vérification fail-closed.
	osDisks, err := OSDisks(procMountsPath, sysBlockRoot)
	if err != nil {
		return TargetCheck{
			Target: t,
			Status: "block",
			Reason: fmt.Sprintf("impossible de vérifier les disques système (%v) — écriture brute bloquée par sécurité", err),
		}
	}
	if len(osDisks) == 0 {
		return TargetCheck{
			Target: t,
			Status: "block",
			Reason: "disque système indétectable (ex. racine ZFS/overlay) — écriture brute sur /dev/* bloquée par sécurité",
		}
	}

	resolved := t
	if r, err := filepath.EvalSymlinks(t); err == nil {
		resolved = r
	}
	devName := strings.TrimPrefix(resolved, "/dev/")
	base := BaseBlockDevice(devName, sysBlockRoot)

	if osDisks[devName] || osDisks[base] {
		return TargetCheck{
			Target: t,
			Status: "block",
			Reason: fmt.Sprintf("BLOQUÉ : %s appartient au disque système (OS)", t),
		}
	}

	mounted, err := MountedDisks(procMountsPath, sysBlockRoot)
	if err != nil {
		return TargetCheck{
			Target: t,
			Status: "block",
			Reason: fmt.Sprintf("impossible de vérifier les points de montage (%v) — écriture brute bloquée", err),
		}
	}
	if mps := mounted[devName]; len(mps) > 0 {
		return TargetCheck{
			Target: t,
			Status: "block",
			Reason: fmt.Sprintf("BLOQUÉ : %s est monté (%s)", t, strings.Join(mps, ", ")),
		}
	}
	if mps := mounted[base]; len(mps) > 0 {
		return TargetCheck{
			Target: t,
			Status: "block",
			Reason: fmt.Sprintf("BLOQUÉ : une partition de %s est montée (%s)", t, strings.Join(mps, ", ")),
		}
	}

	return TargetCheck{Target: t, Status: "ok", Reason: "disque brut non monté hors OS"}
}

// CheckTargets vérifie une liste de cibles et retourne la liste complète ainsi qu'un booléen d'autorisation.
func CheckTargets(targets []string, writeMode bool) (bool, []TargetCheck) {
	ok := true
	var checks []TargetCheck
	for _, t := range targets {
		c := CheckWriteTarget(t, writeMode, "", "")
		if c.Status == "block" {
			ok = false
		}
		checks = append(checks, c)
	}
	return ok, checks
}
