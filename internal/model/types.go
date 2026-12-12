// Package model définit les structures de données centrales de BenchSuite-Go.
// Le format JSON produit reste rétrocompatible avec BenchSuite Python et le viewer Windows.
package model

import "time"

// BenchmarkResult représente le résultat d'un benchmark individuel ou d'une étape de séquence.
type BenchmarkResult struct {
	Name      string         `json:"name"`
	Category  string         `json:"category"`
	Score     *float64       `json:"score"`
	Unit      string         `json:"unit"`
	DurationS float64        `json:"duration_s"`
	RawOutput string         `json:"raw_output"`
	Status    string         `json:"status"` // "ok", "error", "stopped", "skipped"
	Notes     string         `json:"notes"`
	Timestamp string         `json:"timestamp"`
	Metrics   map[string]any `json:"metrics"`
}

// NewResult crée un BenchmarkResult horodaté avec sa map Metrics initialisée.
func NewResult(name, category, unit string) *BenchmarkResult {
	return &BenchmarkResult{
		Name:      name,
		Category:  category,
		Unit:      unit,
		Status:    "ok",
		Timestamp: time.Now().Format(time.RFC3339),
		Metrics:   make(map[string]any),
	}
}

// ReportMetadata porte la traçabilité opérateur / machine d'un rapport.
type ReportMetadata struct {
	SystemName  string `json:"system_name"`
	Operator    string `json:"operator"`
	Client      string `json:"client"`
	AmbientTemp string `json:"ambient_temp"`
	FanSpeed    string `json:"fan_speed"`
	OrderNo     string `json:"order_no"`
	Serial      string `json:"serial"`
	Model       string `json:"model"`
}

// ReportSummary synthétise les statuts des résultats d'un rapport.
type ReportSummary struct {
	BenchCount int `json:"bench_count"`
	OK         int `json:"ok"`
	Failed     int `json:"failed"`
	Stopped    int `json:"stopped"`
	Skipped    int `json:"skipped"`
}

// VerdictRule décrit une règle évaluée par le verdict automatique.
type VerdictRule struct {
	ID     string `json:"id"`
	Label  string `json:"label"`
	Level  string `json:"level"` // "pass", "warn", "fail", "unknown"
	Detail string `json:"detail,omitempty"`
}

// Verdict représente le verdict global automatique d'un rapport.
type Verdict struct {
	Status  string        `json:"status"` // "pass", "warn", "fail", "unknown"
	Label   string        `json:"label"`  // "CONFORME", "AVERTISSEMENT", "NON CONFORME", "NON ÉVALUÉ"
	Summary string        `json:"summary"`
	Rules   []VerdictRule `json:"rules"`
}

// SystemBlock regroupe l'identité et l'instantané matériel au démarrage du rapport.
type SystemBlock struct {
	Name            string         `json:"name"`
	SnapshotAtStart map[string]any `json:"snapshot_at_start"`
}

// ReportPayload est la structure racine sérialisée dans benchsuite_report_*.json
// et embarquée dans <script id="payload"> des rapports HTML BenchSuite-Go.
type ReportPayload struct {
	BenchSuiteVersion string             `json:"benchsuite_version"`
	Engine            string             `json:"engine"`
	ExportedAt        string             `json:"exported_at"`
	Metadata          ReportMetadata     `json:"metadata"`
	System            SystemBlock        `json:"system"`
	Summary           ReportSummary      `json:"summary"`
	TelemetrySummary  map[string]any     `json:"telemetry_summary,omitempty"`
	Verdict           *Verdict           `json:"verdict,omitempty"`
	Results           []*BenchmarkResult `json:"results"`
}

// FaultEvent décrit une panne matérielle captée dans journalctl/dmesg ou ECC nvidia-smi.
type FaultEvent struct {
	T        float64 `json:"t"`
	Severity string  `json:"severity"` // "critical" ou "warning"
	Category string  `json:"category"`
	Xid      int     `json:"xid,omitempty"`
	Device   string  `json:"device,omitempty"`
	Line     string  `json:"line"`
}

// GPUInfo décrit un GPU détecté sur le système (NVIDIA, AMD ou Intel).
type GPUInfo struct {
	Index      int    `json:"index"`
	Vendor     string `json:"fabricant"`
	Name       string `json:"modele"`
	PCIBus     string `json:"pci_bus"`
	VRAMMiB    int    `json:"vram_mib,omitempty"`
	Driver     string `json:"pilote,omitempty"`
	UUID       string `json:"uuid,omitempty"`
	PowerMaxW  float64 `json:"power_max_w,omitempty"`
	TempMaxC   float64 `json:"temp_max_c,omitempty"`
}

// DiskInfo décrit un périphérique bloc (NVMe, SATA SSD ou HDD) avec son statut de sécurité.
type DiskInfo struct {
	Path        string   `json:"path"`
	Name        string   `json:"name"`
	Model       string   `json:"model"`
	Serial      string   `json:"serial,omitempty"`
	SizeGB      float64  `json:"size_gb"`
	Media       string   `json:"media"` // "SSD" ou "HDD"
	Bus         string   `json:"bus"`   // "NVMe", "SATA/SAS", "VirtIO", etc.
	Rotational  bool     `json:"rotational"`
	IsOSDisk    bool     `json:"is_os_disk"`
	Mounted     bool     `json:"mounted"`
	MountPoints []string `json:"mount_points,omitempty"`
	SafeWrite   bool     `json:"safe_write"`
	SafetyNote  string   `json:"safety_note,omitempty"`
}

// NICInfo décrit une interface réseau physique détectée.
type NICInfo struct {
	Name        string `json:"name"`
	Driver      string `json:"driver,omitempty"`
	PCIBus      string `json:"pci_bus,omitempty"`
	MAC         string `json:"mac,omitempty"`
	OperState   string `json:"operstate"`
	SpeedMbps   int    `json:"speed_mbps,omitempty"`
	IPv4        string `json:"ipv4,omitempty"`
	Protected   bool   `json:"protected"`
	ProtectNote string `json:"protect_note,omitempty"`
}

// ToolInfo décrit un outil système/benchmark externe et sa commande d'installation Ubuntu.
type ToolInfo struct {
	ID          string `json:"id"`
	Name        string `json:"name"`
	Category    string `json:"category"`
	Role        string `json:"role"`
	Found       bool   `json:"found"`
	Path        string `json:"path,omitempty"`
	InstallCmd  string `json:"install_cmd"`
}

// SuiteStep décrit une étape d'une séquence suites/*.json (série, parallèle ou pause).
type SuiteStep struct {
	Stress   string         `json:"stress,omitempty"`
	Fio      string         `json:"fio,omitempty"`
	Bench    string         `json:"bench,omitempty"`
	Pause    int            `json:"pause,omitempty"`
	TimeS    int            `json:"time_s,omitempty"`
	Params   map[string]any `json:"params,omitempty"`
	Parallel []SuiteStep    `json:"parallel,omitempty"`
}

// SuiteSpec décrit une séquence complète chargée depuis suites/*.json.
type SuiteSpec struct {
	ID          string      `json:"id"`
	Name        string      `json:"name"`
	Description string      `json:"description"`
	CooldownS   int         `json:"cooldown_s"`
	Steps       []SuiteStep `json:"steps"`
}

// LiveEvent est un événement diffusé en temps réel vers l'interface Web via SSE.
type LiveEvent struct {
	Type      string         `json:"type"` // "status", "log", "telemetry", "progress", "fault", "result", "done"
	Timestamp string         `json:"ts"`
	RunID     string         `json:"run_id,omitempty"`
	StepName  string         `json:"step_name,omitempty"`
	Progress  float64        `json:"progress,omitempty"`
	Message   string         `json:"message,omitempty"`
	T         float64        `json:"t,omitempty"`
	Values    map[string]float64 `json:"values,omitempty"`
	Labels    map[string]string  `json:"labels,omitempty"`
	Fault     *FaultEvent    `json:"fault,omitempty"`
	Result    *BenchmarkResult `json:"result,omitempty"`
}
