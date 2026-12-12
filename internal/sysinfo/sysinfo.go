// Package sysinfo collecte en parallèle (avec budgets de temps stricts) l'inventaire matériel
// complet de la machine : identité DMI, CPU, RAM, GPU (NVIDIA/AMD/Intel), disques SSD/HDD avec
// état de protection système, interfaces réseau physiques et catalogue des outils Ubuntu (apt).
package sysinfo

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/safety"
)

// FullInfo regroupe l'inventaire matériel structuré utilisé par l'UI Web, le CLI et les exports.
type FullInfo struct {
	Hostname   string           `json:"hostname"`
	OS         string           `json:"os"`
	Kernel     string           `json:"kernel"`
	Arch       string           `json:"arch"`
	DMI        map[string]string `json:"dmi"`
	CPU        map[string]any   `json:"cpu"`
	RAM        map[string]any   `json:"ram"`
	GPUs       []model.GPUInfo  `json:"gpu"`
	Disks      []model.DiskInfo `json:"disks"`
	NICs       []model.NICInfo  `json:"network"`
	Tools      []model.ToolInfo `json:"tools"`
	IsRoot     bool             `json:"is_root"`
	CanSudo    bool             `json:"can_sudo"`
	CollectedAt string          `json:"collected_at"`
}

// ToSnapshotMap convertit FullInfo en map JSON compatible avec snapshot_at_start de BenchSuite et windows_viewer.
func (f *FullInfo) ToSnapshotMap() map[string]any {
	return map[string]any{
		"hostname": f.Hostname,
		"os": map[string]any{
			"distro":   f.OS,
			"kernel":   f.Kernel,
			"arch":     f.Arch,
			"hostname": f.Hostname,
		},
		"kernel":  f.Kernel,
		"arch":    f.Arch,
		"dmi":     f.DMI,
		"cpu":     f.CPU,
		"ram":     f.RAM,
		"gpu":     f.GPUs,
		"disks":   f.Disks,
		"network": f.NICs,
	}
}

// Collect lance la collecte matérielle en parallèle en mode best-effort (zéro crash).
func Collect(ctx context.Context) *FullInfo {
	info := &FullInfo{
		Arch:        runtime.GOARCH,
		DMI:         make(map[string]string),
		CPU:         make(map[string]any),
		RAM:         make(map[string]any),
		IsRoot:      executil.IsRoot(),
		CollectedAt: time.Now().Format(time.RFC3339),
	}
	if h, err := os.Hostname(); err == nil {
		info.Hostname = h
	}
	info.OS = readOSPrettyName()
	info.Kernel = readTrim("/proc/sys/kernel/osrelease")

	var wg sync.WaitGroup
	wg.Add(7)
	go func() { defer wg.Done(); info.DMI = collectDMI() }()
	go func() { defer wg.Done(); info.CPU = collectCPU() }()
	go func() { defer wg.Done(); info.RAM = collectRAM() }()
	go func() { defer wg.Done(); info.GPUs = CollectGPUs(ctx) }()
	go func() { defer wg.Done(); info.Disks = CollectDisks() }()
	go func() { defer wg.Done(); info.NICs = CollectNICs(ctx) }()
	go func() {
		defer wg.Done()
		info.Tools = CollectTools()
		info.CanSudo = executil.CanSudoNonInteractive(ctx)
	}()
	wg.Wait()
	return info
}

func readTrim(path string) string {
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

func readOSPrettyName() string {
	f, err := os.Open("/etc/os-release")
	if err != nil {
		return runtime.GOOS
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := sc.Text()
		if strings.HasPrefix(line, "PRETTY_NAME=") {
			return strings.Trim(strings.TrimPrefix(line, "PRETTY_NAME="), `"`)
		}
	}
	return runtime.GOOS
}

func collectDMI() map[string]string {
	out := make(map[string]string)
	fields := map[string]string{
		"fabricant":   "sys_vendor",
		"modele":      "product_name",
		"serie":       "product_serial",
		"carte_mere":  "board_name",
		"bios_vendor": "bios_vendor",
		"bios_ver":    "bios_version",
		"bios_date":   "bios_date",
	}
	for k, fn := range fields {
		v := readTrim(filepath.Join("/sys/class/dmi/id", fn))
		if v != "" && !strings.EqualFold(v, "To be filled by O.E.M.") && !strings.EqualFold(v, "Default string") {
			out[k] = v
		}
	}
	return out
}

func collectCPU() map[string]any {
	out := map[string]any{
		"threads": runtime.NumCPU(),
	}
	f, err := os.Open("/proc/cpuinfo")
	if err == nil {
		defer f.Close()
		sockets := make(map[string]bool)
		coresPerSocket := make(map[string]map[string]bool)
		var curPhys, curCore string
		sc := bufio.NewScanner(f)
		for sc.Scan() {
			line := sc.Text()
			if strings.TrimSpace(line) == "" {
				if curPhys != "" {
					sockets[curPhys] = true
					if curCore != "" {
						if coresPerSocket[curPhys] == nil {
							coresPerSocket[curPhys] = make(map[string]bool)
						}
						coresPerSocket[curPhys][curCore] = true
					}
				}
				curPhys, curCore = "", ""
				continue
			}
			parts := strings.SplitN(line, ":", 2)
			if len(parts) != 2 {
				continue
			}
			k := strings.TrimSpace(parts[0])
			v := strings.TrimSpace(parts[1])
			switch k {
			case "model name", "Model":
				if _, ok := out["modele"]; !ok && v != "" {
					out["modele"] = v
				}
			case "physical id":
				curPhys = v
			case "core id":
				curCore = v
			}
		}
		if curPhys != "" {
			sockets[curPhys] = true
			if curCore != "" {
				if coresPerSocket[curPhys] == nil {
					coresPerSocket[curPhys] = make(map[string]bool)
				}
				coresPerSocket[curPhys][curCore] = true
			}
		}
		if len(sockets) > 0 {
			out["sockets"] = len(sockets)
		} else {
			out["sockets"] = 1
		}
		physCores := 0
		for _, cset := range coresPerSocket {
			physCores += len(cset)
		}
		if physCores > 0 {
			out["coeurs_physiques"] = physCores
		}
	}
	if gov := readTrim("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"); gov != "" {
		out["gouverneur"] = gov
	}
	return out
}

func collectRAM() map[string]any {
	out := make(map[string]any)
	f, err := os.Open("/proc/meminfo")
	if err != nil {
		return out
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fields := strings.Fields(sc.Text())
		if len(fields) < 2 {
			continue
		}
		kb, err := strconv.ParseFloat(fields[1], 64)
		if err != nil {
			continue
		}
		switch fields[0] {
		case "MemTotal:":
			out["total_go"] = float64(int(kb/1024/1024*10)) / 10
		case "MemAvailable:":
			out["disponible_go"] = float64(int(kb/1024/1024*10)) / 10
		}
	}
	return out
}

// CollectGPUs détecte les GPU NVIDIA (nvidia-smi), AMD et Intel (/sys/class/drm) sans blocage.
func CollectGPUs(ctx context.Context) []model.GPUInfo {
	var gpus []model.GPUInfo
	seenPCI := make(map[string]bool)

	if executil.ToolExists("nvidia-smi") {
		res := executil.Run(ctx, 5*time.Second, "nvidia-smi",
			"--query-gpu=index,name,pci.bus_id,memory.total,driver_version,uuid,power.max_limit",
			"--format=csv,noheader,nounits")
		if res.ExitCode == 0 {
			for _, line := range strings.Split(strings.TrimSpace(res.Stdout), "\n") {
				if strings.TrimSpace(line) == "" {
					continue
				}
				p := strings.Split(line, ",")
				if len(p) < 6 {
					continue
				}
				idx, _ := strconv.Atoi(strings.TrimSpace(p[0]))
				vram, _ := strconv.Atoi(strings.TrimSpace(p[3]))
				var pmax float64
				if len(p) >= 7 {
					pmax, _ = strconv.ParseFloat(strings.TrimSpace(p[6]), 64)
				}
				bus := normalizePCI(strings.TrimSpace(p[2]))
				seenPCI[bus] = true
				gpus = append(gpus, model.GPUInfo{
					Index:     idx,
					Vendor:    "NVIDIA",
					Name:      strings.TrimSpace(p[1]),
					PCIBus:    bus,
					VRAMMiB:   vram,
					Driver:    strings.TrimSpace(p[4]),
					UUID:      strings.TrimSpace(p[5]),
					PowerMaxW: pmax,
				})
			}
		}
	}

	// Détection complémentaire AMD / Intel via /sys/class/drm/card*
	cards, _ := filepath.Glob("/sys/class/drm/card[0-9]*")
	sort.Strings(cards)
	for _, card := range cards {
		base := filepath.Base(card)
		if strings.Contains(base, "-") {
			continue
		}
		devDir := filepath.Join(card, "device")
		vendorHex := strings.ToLower(readTrim(filepath.Join(devDir, "vendor")))
		if vendorHex != "0x1002" && vendorHex != "0x8086" && vendorHex != "0x10de" {
			continue
		}
		realDev, err := filepath.EvalSymlinks(devDir)
		if err != nil {
			continue
		}
		bus := normalizePCI(filepath.Base(realDev))
		if seenPCI[bus] {
			continue
		}
		seenPCI[bus] = true
		vendor := "Autre"
		switch vendorHex {
		case "0x1002":
			vendor = "AMD"
		case "0x8086":
			vendor = "Intel"
		case "0x10de":
			vendor = "NVIDIA"
		}
		name := readTrim(filepath.Join(devDir, "product_name"))
		if name == "" {
			devHex := readTrim(filepath.Join(devDir, "device"))
			name = fmt.Sprintf("GPU %s (%s)", vendor, devHex)
		}
		driver := ""
		if drvLink, err := filepath.EvalSymlinks(filepath.Join(devDir, "driver")); err == nil {
			driver = filepath.Base(drvLink)
		}
		vramMiB := 0
		if v := readTrim(filepath.Join(devDir, "mem_info_vram_total")); v != "" {
			if bytesVal, err := strconv.ParseInt(v, 10, 64); err == nil {
				vramMiB = int(bytesVal / (1024 * 1024))
			}
		}
		gpus = append(gpus, model.GPUInfo{
			Index:   len(gpus),
			Vendor:  vendor,
			Name:    name,
			PCIBus:  bus,
			VRAMMiB: vramMiB,
			Driver:  driver,
		})
	}
	return gpus
}

func normalizePCI(s string) string {
	s = strings.ToLower(strings.TrimSpace(s))
	if strings.HasPrefix(s, "00000000:") {
		return "0000:" + s[len("00000000:"):]
	}
	return s
}

// CollectDisks liste les périphériques bloc réels (NVMe, SATA SSD, HDD) en distinguant SSD/HDD
// et en renseignant l'état de protection OS / partitions montées.
func CollectDisks() []model.DiskInfo {
	entries, err := os.ReadDir("/sys/block")
	if err != nil {
		return nil
	}
	osDisks, osErr := safety.OSDisks("", "")
	mounted, _ := safety.MountedDisks("", "")

	var disks []model.DiskInfo
	for _, e := range entries {
		name := e.Name()
		if strings.HasPrefix(name, "loop") || strings.HasPrefix(name, "ram") ||
			strings.HasPrefix(name, "dm-") || strings.HasPrefix(name, "sr") ||
			strings.HasPrefix(name, "zram") || strings.HasPrefix(name, "md") {
			continue
		}
		bdir := filepath.Join("/sys/block", name)
		sectors, _ := strconv.ParseFloat(readTrim(filepath.Join(bdir, "size")), 64)
		if sectors <= 0 {
			continue
		}
		sizeGB := float64(int((sectors*512.0)/(1e9)*10)) / 10
		rotStr := readTrim(filepath.Join(bdir, "queue/rotational"))
		rotational := rotStr == "1"
		media := "SSD"
		if rotational {
			media = "HDD"
		}
		bus := "SATA/SAS"
		if strings.HasPrefix(name, "nvme") {
			bus = "NVMe"
			media = "SSD"
			rotational = false
		} else if strings.HasPrefix(name, "vd") {
			bus = "VirtIO"
		}

		modelName := readTrim(filepath.Join(bdir, "device/model"))
		serial := readTrim(filepath.Join(bdir, "device/serial"))
		path := "/dev/" + name
		isOS := osErr == nil && osDisks[name]
		mps := mounted[name]
		isMounted := len(mps) > 0

		chk := safety.CheckWriteTarget(path, true, "", "")
		disks = append(disks, model.DiskInfo{
			Path:        path,
			Name:        name,
			Model:       modelName,
			Serial:      serial,
			SizeGB:      sizeGB,
			Media:       media,
			Bus:         bus,
			Rotational:  rotational,
			IsOSDisk:    isOS,
			Mounted:     isMounted,
			MountPoints: mps,
			SafeWrite:   chk.Status == "ok",
			SafetyNote:  chk.Reason,
		})
	}
	sort.Slice(disks, func(i, j int) bool { return disks[i].Name < disks[j].Name })
	return disks
}

// CollectNICs détecte les interfaces réseau physiques et marque celles à ne pas isoler
// (route par défaut ou connexion SSH active).
func CollectNICs(ctx context.Context) []model.NICInfo {
	entries, err := os.ReadDir("/sys/class/net")
	if err != nil {
		return nil
	}
	protected := ProtectedNICs(ctx)
	var nics []model.NICInfo
	for _, e := range entries {
		name := e.Name()
		if name == "lo" || strings.HasPrefix(name, "docker") || strings.HasPrefix(name, "br-") ||
			strings.HasPrefix(name, "veth") || strings.HasPrefix(name, "virbr") {
			continue
		}
		ndir := filepath.Join("/sys/class/net", name)
		// Ne garder que les interfaces ayant un périphérique matériel sous-jacent.
		if _, err := os.Stat(filepath.Join(ndir, "device")); err != nil {
			continue
		}
		driver := ""
		if drv, err := filepath.EvalSymlinks(filepath.Join(ndir, "device/driver")); err == nil {
			driver = filepath.Base(drv)
		}
		pciBus := ""
		if dev, err := filepath.EvalSymlinks(filepath.Join(ndir, "device")); err == nil {
			pciBus = normalizePCI(filepath.Base(dev))
		}
		speed, _ := strconv.Atoi(readTrim(filepath.Join(ndir, "speed")))
		if speed < 0 {
			speed = 0
		}
		ipv4 := ifaceIPv4(name)
		protReason, isProt := protected[name]
		nics = append(nics, model.NICInfo{
			Name:        name,
			Driver:      driver,
			PCIBus:      pciBus,
			MAC:         readTrim(filepath.Join(ndir, "address")),
			OperState:   readTrim(filepath.Join(ndir, "operstate")),
			SpeedMbps:   speed,
			IPv4:        ipv4,
			Protected:   isProt,
			ProtectNote: protReason,
		})
	}
	sort.Slice(nics, func(i, j int) bool { return nics[i].Name < nics[j].Name })
	return nics
}

func ifaceIPv4(name string) string {
	iface, err := net.InterfaceByName(name)
	if err != nil {
		return ""
	}
	addrs, err := iface.Addrs()
	if err != nil {
		return ""
	}
	for _, a := range addrs {
		if ipn, ok := a.(*net.IPNet); ok && ipn.IP.To4() != nil {
			return ipn.IP.String()
		}
	}
	return ""
}

// ProtectedNICs identifie les interfaces portant la route par défaut ou la session SSH courante.
func ProtectedNICs(ctx context.Context) map[string]string {
	out := make(map[string]string)
	if executil.ToolExists("ip") {
		res := executil.Run(ctx, 3*time.Second, "ip", "-4", "route", "show", "default")
		for _, line := range strings.Split(res.Stdout, "\n") {
			fields := strings.Fields(line)
			for i := 0; i < len(fields)-1; i++ {
				if fields[i] == "dev" {
					out[fields[i+1]] = "route par défaut"
				}
			}
		}
	}
	if sshConn := os.Getenv("SSH_CONNECTION"); sshConn != "" {
		fields := strings.Fields(sshConn)
		if len(fields) >= 3 {
			localIP := fields[2]
			ifaces, _ := net.Interfaces()
			for _, ifc := range ifaces {
				addrs, _ := ifc.Addrs()
				for _, a := range addrs {
					if ipn, ok := a.(*net.IPNet); ok && ipn.IP.String() == localIP {
						out[ifc.Name] = "session SSH active"
					}
				}
			}
		}
	}
	return out
}

// CollectTools vérifie les outils système/benchmark disponibles et fournit les commandes apt Ubuntu.
func CollectTools() []model.ToolInfo {
	catalog := []struct {
		id, name, cat, role, install string
	}{
		{"stress-ng", "stress-ng", "CPU + RAM", "Stress thermique et stabilité CPU / RAM / mixte", "sudo apt update && sudo apt install -y stress-ng"},
		{"fio", "fio", "Stockage", "Chauffe, stabilité CRC et débits SSD/NVMe/HDD", "sudo apt update && sudo apt install -y fio"},
		{"iperf3", "iperf3", "Réseau", "Burn réseau TCP/UDP et boucle port-à-port", "sudo apt update && sudo apt install -y iperf3"},
		{"ip", "iproute2 (ip)", "Réseau", "Isolation network namespaces (port-à-port local)", "sudo apt update && sudo apt install -y iproute2"},
		{"nvidia-smi", "nvidia-smi", "GPU", "Capteurs, ECC et inventaire GPU NVIDIA", "sudo apt update && sudo apt install -y nvidia-utils-550"},
		{"gpu-burn", "gpu-burn", "GPU", "Stress thermique CUDA vérifié NVIDIA", "git clone https://github.com/wilicc/gpu-burn && make -C gpu-burn && sudo cp gpu-burn/gpu_burn /usr/local/bin/gpu-burn"},
		{"gpu-fryer", "gpu-fryer", "GPU", "Stress puissance GPU NVIDIA/ROCm", "Installer gpu-fryer dans /usr/local/bin/gpu-fryer"},
		{"dcgmi", "DCGM (dcgmi)", "GPU", "Diagnostic matériel NVIDIA (paquet apt cudaNN, pas snap)", "sudo apt update && sudo apt install -y datacenter-gpu-manager-4-cuda12"},
		{"smartctl", "smartmontools", "Stockage", "Santé SMART et températures disques SATA/HDD", "sudo apt update && sudo apt install -y smartmontools"},
		{"nvme", "nvme-cli", "Stockage", "Infos NVMe, température et compteurs d'erreurs", "sudo apt update && sudo apt install -y nvme-cli"},
		{"ipmitool", "ipmitool", "Matériel", "Capteurs BMC / IPMI et journal SEL", "sudo apt update && sudo apt install -y ipmitool"},
		{"gcc", "gcc (OpenCL burn)", "GPU", "Compilation automatique de benchsuite_oclburn (OpenCL)", "sudo apt update && sudo apt install -y gcc ocl-icd-opencl-dev"},
	}
	var out []model.ToolInfo
	for _, c := range catalog {
		p := executil.FindTool(c.id)
		out = append(out, model.ToolInfo{
			ID:         c.id,
			Name:       c.name,
			Category:   c.cat,
			Role:       c.role,
			Found:      p != "",
			Path:       p,
			InstallCmd: c.install,
		})
	}
	return out
}
