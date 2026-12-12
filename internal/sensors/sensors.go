// Package sensors assure le relevé parallèle non bloquant des capteurs matériels pendant un test :
// CPU multi-socket (CPU0/CPU1 température, puissance RAPL, fréquence, charge), RAM DIMM,
// GPU (NVIDIA/AMD/Intel), disques (hwmon strictement rattaché au périphérique + repli smartctl)
// et NIC (hwmon PCI résolu avant déplacement netns + compteurs d'erreurs matérielles).
package sensors

import (
	"bufio"
	"context"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/davideneco/benchsuite-go/internal/executil"
)

// Kind précise quels capteurs activer en priorité selon la catégorie du benchmark.
type Kind string

const (
	KindCPU     Kind = "cpu"
	KindRAM     Kind = "ram"
	KindStorage Kind = "storage"
	KindGPU     Kind = "gpu"
	KindNetwork Kind = "network"
)

// SampleCallback reçoit chaque échantillon en direct pour l'UI Web (SSE / uPlot temps réel).
type SampleCallback func(t float64, values map[string]float64, labels map[string]string)

// Poller collecte les séries temporelles dans une goroutine dédiée sans jamais bloquer le test.
type Poller struct {
	kind       Kind
	interval   time.Duration
	diskPaths  []string
	gpuIDs     []int
	nicHwmon   map[string]string // iface -> chemin temp*_input résolu avant netns
	onSample   SampleCallback

	mu           sync.Mutex
	t0           time.Time
	seriesT      []float64
	series       map[string][]float64
	seriesLabels map[string]string
	gpuThrottled map[int]int

	prevCPUIdle  uint64
	prevCPUTotal uint64
	prevRAPL     map[int]raplPrev

	stopCh chan struct{}
	wg     sync.WaitGroup
}

type raplPrev struct {
	uj uint64
	ts time.Time
}

// NewPoller crée un collecteur de capteurs configuré pour le test en cours.
func NewPoller(kind Kind, interval time.Duration, diskPaths []string, gpuIDs []int, nicNames []string, cb SampleCallback) *Poller {
	if interval <= 0 {
		interval = time.Second
	}
	nicHw := make(map[string]string)
	for _, n := range nicNames {
		if p := ResolveNICHwmonTemp(n); p != "" {
			nicHw[n] = p
		}
	}
	return &Poller{
		kind:         kind,
		interval:     interval,
		diskPaths:    diskPaths,
		gpuIDs:       gpuIDs,
		nicHwmon:     nicHw,
		onSample:     cb,
		series:       make(map[string][]float64),
		seriesLabels: make(map[string]string),
		gpuThrottled: make(map[int]int),
		prevRAPL:     make(map[int]raplPrev),
		stopCh:       make(chan struct{}),
	}
}

// Start démarre la boucle d'échantillonnage en arrière-plan.
func (p *Poller) Start() {
	p.mu.Lock()
	p.t0 = time.Now()
	p.prevCPUIdle, p.prevCPUTotal = readCPUStat()
	p.mu.Unlock()

	p.wg.Add(1)
	go p.loop()
}

// Stop arrête proprement le collecteur et attend la fin de la goroutine.
func (p *Poller) Stop() {
	select {
	case <-p.stopCh:
		return
	default:
		close(p.stopCh)
	}
	p.wg.Wait()
}

func (p *Poller) loop() {
	defer p.wg.Done()
	p.collectOnce()
	tk := time.NewTicker(p.interval)
	defer tk.Stop()
	for {
		select {
		case <-p.stopCh:
			return
		case <-tk.C:
			p.collectOnce()
		}
	}
}

func (p *Poller) collectOnce() {
	t := math.Round(time.Since(p.t0).Seconds()*10) / 10
	vals := make(map[string]float64)
	labels := make(map[string]string)

	switch p.kind {
	case KindCPU, KindRAM:
		p.sampleCPU(vals, labels)
		p.sampleRAM(vals, labels)
	case KindStorage:
		p.sampleDisks(vals, labels)
	case KindGPU:
		p.sampleGPUs(vals, labels)
	case KindNetwork:
		p.sampleNICs(vals, labels)
		p.sampleCPU(vals, labels)
	default:
		p.sampleCPU(vals, labels)
	}

	p.mu.Lock()
	n := len(p.seriesT)
	p.seriesT = append(p.seriesT, t)
	for k, v := range vals {
		arr := p.series[k]
		for len(arr) < n {
			arr = append(arr, math.NaN())
		}
		p.series[k] = append(arr, v)
	}
	// Compléter les séries existantes absentes de ce tick
	for k, arr := range p.series {
		if len(arr) < n+1 {
			p.series[k] = append(arr, math.NaN())
		}
	}
	for k, lbl := range labels {
		p.seriesLabels[k] = lbl
	}
	cb := p.onSample
	p.mu.Unlock()

	if cb != nil && len(vals) > 0 {
		cb(t, vals, labels)
	}
}

// AttachMetrics injecte les séries collectées et statistiques agrégées dans result.Metrics.
// Respecte les conventions BenchSuite (CPU0/CPU1 uniformes, ssd0_temp par disque, stats GPU stabilisées).
func (p *Poller) AttachMetrics(metrics map[string]any) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.seriesT) == 0 {
		return
	}
	ser := make(map[string]any, len(p.series)+1)
	ser["t"] = append([]float64(nil), p.seriesT...)
	for k, arr := range p.series {
		clean := sanitizeSeries(arr)
		if !hasPositiveOrFinite(clean, k) {
			continue
		}
		ser[k] = clean
	}
	metrics["series"] = ser
	if len(p.seriesLabels) > 0 {
		sl := make(map[string]string, len(p.seriesLabels))
		for k, v := range p.seriesLabels {
			sl[k] = v
		}
		metrics["series_labels"] = sl
	}

	// Synthèses scalaires utiles pour les tableaux et le verdict
	if temps, ok := p.series["temp"]; ok {
		if mx, avg, ok := finiteStats(temps); ok {
			metrics["temp_max_c"] = round1(mx)
			metrics["temp_moy_c"] = round1(avg)
		}
	}
	if pwr, ok := p.series["power"]; ok {
		if mx, avg, ok := finiteStats(pwr); ok && mx > 0 {
			metrics["power_max_w"] = round1(mx)
			metrics["power_moy_w"] = round1(avg)
		}
	}
	for k, arr := range p.series {
		if strings.HasPrefix(k, "temp_s") {
			if mx, avg, ok := finiteStats(arr); ok {
				suf := strings.TrimPrefix(k, "temp_s")
				metrics["cpu"+suf+"_temp_max_c"] = round1(mx)
				metrics["cpu"+suf+"_temp_moy_c"] = round1(avg)
			}
		}
	}

	// Stats GPU en charge stabilisée (puissance >= 50 % du max, 10 premières secondes ignorées)
	p.attachGPUStabilizedStats(metrics)
}

func (p *Poller) attachGPUStabilizedStats(metrics map[string]any) {
	gpuSet := make(map[int]bool)
	for k := range p.series {
		if strings.HasPrefix(k, "gpu") {
			rest := k[3:]
			if idx := strings.Index(rest, "_"); idx > 0 {
				if id, err := strconv.Atoi(rest[:idx]); err == nil {
					gpuSet[id] = true
				}
			}
		}
	}
	for gid := range gpuSet {
		pfx := fmt.Sprintf("gpu%d_", gid)
		temps := p.series[pfx+"temp"]
		pwrs := p.series[pfx+"power"]
		hs := p.series[pfx+"temp_hotspot"]
		vram := p.series[pfx+"temp_vram"]

		var maxPwr float64
		for _, v := range pwrs {
			if !math.IsNaN(v) && v > maxPwr {
				maxPwr = v
			}
		}
		var stabTemps, stabPwrs, stabHS, stabVRAM, deltas []float64
		for i, t := range p.seriesT {
			if len(p.seriesT) > 15 && t < 10.0 {
				continue
			}
			if maxPwr > 10 && i < len(pwrs) && !math.IsNaN(pwrs[i]) && pwrs[i] < 0.5*maxPwr {
				continue
			}
			if i < len(temps) && !math.IsNaN(temps[i]) && temps[i] > 0 {
				stabTemps = append(stabTemps, temps[i])
			}
			if i < len(pwrs) && !math.IsNaN(pwrs[i]) && pwrs[i] > 0 {
				stabPwrs = append(stabPwrs, pwrs[i])
			}
			if i < len(hs) && !math.IsNaN(hs[i]) && hs[i] > 0 {
				stabHS = append(stabHS, hs[i])
				if i < len(temps) && !math.IsNaN(temps[i]) && temps[i] > 0 {
					deltas = append(deltas, hs[i]-temps[i])
				}
			}
			if i < len(vram) && !math.IsNaN(vram[i]) && vram[i] > 0 {
				stabVRAM = append(stabVRAM, vram[i])
			}
		}
		// Repli sur toute la série si le test était trop court pour 10 s de stabilisation
		if len(stabTemps) == 0 {
			stabTemps = finiteOnly(temps)
		}
		if len(stabPwrs) == 0 {
			stabPwrs = finiteOnly(pwrs)
		}
		if mx, avg, ok := finiteStats(stabTemps); ok {
			metrics[pfx+"temp_max_c"] = round1(mx)
			metrics[pfx+"temp_moy_c"] = round1(avg)
		}
		if mx, avg, ok := finiteStats(stabPwrs); ok {
			metrics[pfx+"power_max_w"] = round1(mx)
			metrics[pfx+"power_moy_w"] = round1(avg)
		}
		if mx, avg, ok := finiteStats(stabHS); ok {
			metrics[pfx+"temp_hotspot_max_c"] = round1(mx)
			metrics[pfx+"temp_hotspot_moy_c"] = round1(avg)
		}
		if mx, _, ok := finiteStats(stabVRAM); ok {
			metrics[pfx+"temp_vram_max_c"] = round1(mx)
		}
		if mx, avg, ok := finiteStats(deltas); ok {
			metrics[pfx+"delta_hotspot_max_c"] = round1(mx)
			metrics[pfx+"delta_hotspot_moy_c"] = round1(avg)
			metrics[pfx+"delta_hotspot_p95_c"] = round1(percentile(deltas, 95))
		}
		if p.gpuThrottled[gid] > 0 {
			metrics[pfx+"throttle_thermal_detected"] = true
			metrics[pfx+"throttle_thermal_samples"] = p.gpuThrottled[gid]
		}
	}
}

func (p *Poller) sampleCPU(vals map[string]float64, labels map[string]string) {
	// Charge CPU globale via /proc/stat
	idle, total := readCPUStat()
	p.mu.Lock()
	dIdle := idle - p.prevCPUIdle
	dTotal := total - p.prevCPUTotal
	p.prevCPUIdle, p.prevCPUTotal = idle, total
	p.mu.Unlock()
	if dTotal > 0 {
		pct := (1.0 - float64(dIdle)/float64(dTotal)) * 100.0
		if pct < 0 {
			pct = 0
		}
		vals["cpu_pct"] = round1(pct)
		labels["cpu_pct"] = "CPU0 — charge"
	}

	// Fréquence moyenne CPU (MHz)
	if freq := readAvgCPUFreqMHz(); freq > 0 {
		vals["freq"] = round1(freq)
		labels["freq"] = "CPU0 — fréquence"
	}

	// Températures par socket (coretemp / k10temp / zenpower / acpitz repli)
	sockTemps := readCPUSocketTemps()
	for i, tc := range sockTemps {
		if tc <= 0 {
			continue
		}
		if i == 0 {
			vals["temp"] = round1(tc)
			labels["temp"] = "CPU0 — température"
		} else {
			k := fmt.Sprintf("temp_s%d", i)
			vals[k] = round1(tc)
			labels[k] = fmt.Sprintf("CPU%d — température", i)
		}
	}

	// Puissance RAPL par package
	raplWatts := p.readRAPLWatts()
	for i, w := range raplWatts {
		if w <= 0 {
			continue
		}
		if i == 0 {
			vals["power"] = round1(w)
			labels["power"] = "CPU0 — puissance"
		} else {
			k := fmt.Sprintf("power_s%d", i)
			vals[k] = round1(w)
			labels[k] = fmt.Sprintf("CPU%d — puissance", i)
		}
	}
}

func (p *Poller) sampleRAM(vals map[string]float64, labels map[string]string) {
	if usedGB := readRAMUsedGB(); usedGB > 0 {
		vals["ram_used_gb"] = round1(usedGB)
		labels["ram_used_gb"] = "RAM utilisée (Go)"
	}
	if dimmTemp := readMaxDIMMTemp(); dimmTemp > 0 {
		vals["ram_temp"] = round1(dimmTemp)
		labels["ram_temp"] = "RAM — température (DIMM le plus chaud)"
	}
}

func (p *Poller) sampleDisks(vals map[string]float64, labels map[string]string) {
	for i, path := range p.diskPaths {
		dev := strings.TrimPrefix(strings.TrimSpace(path), "/dev/")
		if dev == "" {
			continue
		}
		temp := ReadDiskTempStrict(dev)
		if temp > 0 {
			k := fmt.Sprintf("ssd%d_temp", i)
			vals[k] = round1(temp)
			labels[k] = fmt.Sprintf("%s — Température", dev)
		}
	}
}

func (p *Poller) sampleGPUs(vals map[string]float64, labels map[string]string) {
	allowed := make(map[int]bool)
	for _, id := range p.gpuIDs {
		allowed[id] = true
	}

	if executil.ToolExists("nvidia-smi") {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		res := executil.Run(ctx, 3*time.Second, "nvidia-smi",
			"--query-gpu=index,temperature.gpu,power.draw,utilization.gpu,clocks.gr,clocks.mem,clocks_throttle_reasons.hw_thermal_slowdown",
			"--format=csv,noheader,nounits")
		cancel()
		if res.ExitCode == 0 {
			for _, line := range strings.Split(strings.TrimSpace(res.Stdout), "\n") {
				parts := strings.Split(line, ",")
				if len(parts) < 6 {
					continue
				}
				gid, err := strconv.Atoi(strings.TrimSpace(parts[0]))
				if err != nil {
					continue
				}
				if len(allowed) > 0 && !allowed[gid] {
					continue
				}
				pfx := fmt.Sprintf("gpu%d_", gid)
				if v, err := strconv.ParseFloat(strings.TrimSpace(parts[1]), 64); err == nil && v > 0 {
					vals[pfx+"temp"] = round1(v)
					labels[pfx+"temp"] = fmt.Sprintf("GPU %d — Cœur", gid)
				}
				if v, err := strconv.ParseFloat(strings.TrimSpace(parts[2]), 64); err == nil && v > 0 {
					vals[pfx+"power"] = round1(v)
					labels[pfx+"power"] = fmt.Sprintf("GPU %d — Puissance", gid)
				}
				if v, err := strconv.ParseFloat(strings.TrimSpace(parts[3]), 64); err == nil {
					vals[pfx+"util"] = round1(v)
					labels[pfx+"util"] = fmt.Sprintf("GPU %d — Charge GPU (%%)", gid)
				}
				if v, err := strconv.ParseFloat(strings.TrimSpace(parts[4]), 64); err == nil && v > 0 {
					vals[pfx+"freq_graphics"] = round1(v)
					labels[pfx+"freq_graphics"] = fmt.Sprintf("GPU %d — Fréq. GPU", gid)
				}
				if v, err := strconv.ParseFloat(strings.TrimSpace(parts[5]), 64); err == nil && v > 0 {
					vals[pfx+"freq_memory"] = round1(v)
					labels[pfx+"freq_memory"] = fmt.Sprintf("GPU %d — Fréq. VRAM", gid)
				}
				if len(parts) >= 7 && strings.EqualFold(strings.TrimSpace(parts[6]), "Active") {
					p.mu.Lock()
					p.gpuThrottled[gid]++
					p.mu.Unlock()
				}
			}
			return
		}
	}

	// Repli générique AMD / Intel via /sys/class/drm/card*/device/hwmon/hwmon*
	cards, _ := filepath.Glob("/sys/class/drm/card[0-9]*")
	sort.Strings(cards)
	idx := 0
	for _, card := range cards {
		if strings.Contains(filepath.Base(card), "-") {
			continue
		}
		if len(allowed) > 0 && !allowed[idx] {
			idx++
			continue
		}
		hwDirs, _ := filepath.Glob(filepath.Join(card, "device/hwmon/hwmon*"))
		for _, hw := range hwDirs {
			if tc := readMilliC(filepath.Join(hw, "temp1_input")); tc > 0 {
				k := fmt.Sprintf("gpu%d_temp", idx)
				vals[k] = round1(tc)
				labels[k] = fmt.Sprintf("GPU %d — Cœur", idx)
			}
			if tc := readMilliC(filepath.Join(hw, "temp2_input")); tc > 0 {
				k := fmt.Sprintf("gpu%d_temp_hotspot", idx)
				vals[k] = round1(tc)
				labels[k] = fmt.Sprintf("GPU %d — Hotspot", idx)
			}
			if uw, err := strconv.ParseFloat(readTrim(filepath.Join(hw, "power1_average")), 64); err == nil && uw > 0 {
				k := fmt.Sprintf("gpu%d_power", idx)
				vals[k] = round1(uw / 1e6)
				labels[k] = fmt.Sprintf("GPU %d — Puissance", idx)
			}
		}
		idx++
	}
}

func (p *Poller) sampleNICs(vals map[string]float64, labels map[string]string) {
	for iface, tempPath := range p.nicHwmon {
		if tc := readMilliC(tempPath); tc > 0 {
			k := fmt.Sprintf("nic_%s_temp", iface)
			vals[k] = round1(tc)
			labels[k] = fmt.Sprintf("NIC %s — Température", iface)
		}
	}
}

// ResolveNICHwmonTemp résout le chemin sysfs PCI d'une sonde thermique NIC avant un éventuel netns.
func ResolveNICHwmonTemp(iface string) string {
	devLink := filepath.Join("/sys/class/net", iface, "device")
	realDev, err := filepath.EvalSymlinks(devLink)
	if err != nil {
		return ""
	}
	matches, _ := filepath.Glob(filepath.Join(realDev, "hwmon/hwmon*/temp*_input"))
	sort.Strings(matches)
	if len(matches) > 0 {
		return matches[0]
	}
	return ""
}

// ReadDiskTempStrict lit la température d'un disque STRICTEMENT sur son propre contrôleur hwmon
// (/sys/block/<dev>/device/hwmon*) ou via smartctl. Ne lit jamais un hwmon NVMe sans lien pour un HDD.
func ReadDiskTempStrict(devName string) float64 {
	devName = strings.TrimPrefix(strings.TrimSpace(devName), "/dev/")
	if devName == "" {
		return 0
	}
	// 1. Chemin hwmon directement rattaché à /sys/block/<dev>/device/hwmon* (drivetemp ou nvme)
	patterns := []string{
		filepath.Join("/sys/block", devName, "device/hwmon/hwmon*/temp1_input"),
		filepath.Join("/sys/block", devName, "device/hwmon*/temp1_input"),
	}
	for _, pat := range patterns {
		matches, _ := filepath.Glob(pat)
		for _, m := range matches {
			if tc := readMilliC(m); tc > 0 && tc < 125 {
				return tc
			}
		}
	}
	return 0
}

// ReadNICErrorCounters lit les compteurs matériels d'erreurs d'une interface réseau via sysfs.
func ReadNICErrorCounters(iface string) map[string]uint64 {
	statsDir := filepath.Join("/sys/class/net", iface, "statistics")
	keys := []string{"rx_errors", "tx_errors", "rx_crc_errors", "rx_dropped", "tx_dropped", "rx_frame_errors"}
	out := make(map[string]uint64, len(keys))
	for _, k := range keys {
		if v, err := strconv.ParseUint(readTrim(filepath.Join(statsDir, k)), 10, 64); err == nil {
			out[k] = v
		}
	}
	return out
}

func readCPUStat() (idle, total uint64) {
	f, err := os.Open("/proc/stat")
	if err != nil {
		return 0, 0
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	if !sc.Scan() {
		return 0, 0
	}
	fields := strings.Fields(sc.Text())
	if len(fields) < 5 || fields[0] != "cpu" {
		return 0, 0
	}
	for i := 1; i < len(fields); i++ {
		v, _ := strconv.ParseUint(fields[i], 10, 64)
		total += v
		if i == 4 || i == 5 { // idle + iowait
			idle += v
		}
	}
	return idle, total
}

func readAvgCPUFreqMHz() float64 {
	files, _ := filepath.Glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")
	var sum float64
	var n int
	for _, f := range files {
		if khz, err := strconv.ParseFloat(readTrim(f), 64); err == nil && khz > 0 {
			sum += khz / 1000.0
			n++
		}
	}
	if n == 0 {
		return 0
	}
	return sum / float64(n)
}

func readCPUSocketTemps() []float64 {
	hwDirs, _ := filepath.Glob("/sys/class/hwmon/hwmon*")
	sort.Strings(hwDirs)
	var temps []float64
	for _, hw := range hwDirs {
		name := strings.ToLower(readTrim(filepath.Join(hw, "name")))
		if name != "coretemp" && name != "k10temp" && name != "zenpower" && name != "fam15h_power" {
			continue
		}
		// Prendre temp1_input (Package id / Tctl) en priorité
		if tc := readMilliC(filepath.Join(hw, "temp1_input")); tc > 0 && tc < 130 {
			temps = append(temps, tc)
		}
	}
	if len(temps) == 0 {
		// Repli zone thermique x86_pkg_temp / acpitz
		zones, _ := filepath.Glob("/sys/class/thermal/thermal_zone*")
		for _, z := range zones {
			zt := strings.ToLower(readTrim(filepath.Join(z, "type")))
			if strings.Contains(zt, "pkg") || strings.Contains(zt, "cpu") {
				if tc := readMilliC(filepath.Join(z, "temp")); tc > 0 && tc < 130 {
					temps = append(temps, tc)
					break
				}
			}
		}
	}
	return temps
}

func (p *Poller) readRAPLWatts() []float64 {
	pkgs, _ := filepath.Glob("/sys/class/powercap/intel-rapl:[0-9]*")
	sort.Strings(pkgs)
	now := time.Now()
	var watts []float64
	p.mu.Lock()
	defer p.mu.Unlock()
	for i, pkg := range pkgs {
		if strings.Count(filepath.Base(pkg), ":") > 1 {
			continue // ignorer les sous-domaines (:0:0)
		}
		uj, err := strconv.ParseUint(readTrim(filepath.Join(pkg, "energy_uj")), 10, 64)
		if err != nil {
			continue
		}
		prev, ok := p.prevRAPL[i]
		p.prevRAPL[i] = raplPrev{uj: uj, ts: now}
		if !ok || uj <= prev.uj {
			watts = append(watts, 0)
			continue
		}
		dt := now.Sub(prev.ts).Seconds()
		if dt <= 0.05 {
			watts = append(watts, 0)
			continue
		}
		w := (float64(uj-prev.uj) / 1e6) / dt
		if w > 0 && w < 2000 {
			watts = append(watts, w)
		} else {
			watts = append(watts, 0)
		}
	}
	return watts
}

func readRAMUsedGB() float64 {
	f, err := os.Open("/proc/meminfo")
	if err != nil {
		return 0
	}
	defer f.Close()
	var totalKB, availKB float64
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fields := strings.Fields(sc.Text())
		if len(fields) < 2 {
			continue
		}
		v, _ := strconv.ParseFloat(fields[1], 64)
		switch fields[0] {
		case "MemTotal:":
			totalKB = v
		case "MemAvailable:":
			availKB = v
		}
	}
	if totalKB <= 0 {
		return 0
	}
	return (totalKB - availKB) / (1024 * 1024)
}

func readMaxDIMMTemp() float64 {
	hwDirs, _ := filepath.Glob("/sys/class/hwmon/hwmon*")
	var mx float64
	for _, hw := range hwDirs {
		name := strings.ToLower(readTrim(filepath.Join(hw, "name")))
		if name != "jc42" && name != "spd5118" && !strings.Contains(name, "dimm") {
			continue
		}
		if tc := readMilliC(filepath.Join(hw, "temp1_input")); tc > mx && tc < 120 {
			mx = tc
		}
	}
	return mx
}

func readMilliC(path string) float64 {
	v, err := strconv.ParseFloat(readTrim(path), 64)
	if err != nil {
		return 0
	}
	if v > 1000 {
		return v / 1000.0
	}
	return v
}

func readTrim(path string) string {
	b, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(b))
}

func round1(v float64) float64 {
	return math.Round(v*10) / 10
}

func sanitizeSeries(arr []float64) []any {
	out := make([]any, len(arr))
	for i, v := range arr {
		if math.IsNaN(v) || math.IsInf(v, 0) {
			out[i] = nil
		} else {
			out[i] = round1(v)
		}
	}
	return out
}

func hasPositiveOrFinite(arr []any, key string) bool {
	isTempOrPower := strings.Contains(key, "temp") || strings.Contains(key, "power")
	for _, x := range arr {
		if f, ok := x.(float64); ok {
			if !isTempOrPower || f > 0 {
				return true
			}
		}
	}
	return false
}

func finiteOnly(arr []float64) []float64 {
	var out []float64
	for _, v := range arr {
		if !math.IsNaN(v) && !math.IsInf(v, 0) {
			out = append(out, v)
		}
	}
	return out
}

func finiteStats(arr []float64) (maxV, avgV float64, ok bool) {
	vals := finiteOnly(arr)
	if len(vals) == 0 {
		return 0, 0, false
	}
	maxV = vals[0]
	var sum float64
	for _, v := range vals {
		if v > maxV {
			maxV = v
		}
		sum += v
	}
	return maxV, sum / float64(len(vals)), true
}

func percentile(vals []float64, p float64) float64 {
	if len(vals) == 0 {
		return 0
	}
	cp := append([]float64(nil), vals...)
	sort.Float64s(cp)
	idx := int(math.Ceil((p/100.0)*float64(len(cp)))) - 1
	if idx < 0 {
		idx = 0
	}
	if idx >= len(cp) {
		idx = len(cp) - 1
	}
	return cp[idx]
}
