package faults

import (
	"context"
	"testing"
)

func TestClassifyLinePatterns(t *testing.T) {
	cases := []struct {
		line string
		sev  string
		xid  int
	}{
		{"NVRM: Xid (PCI:0000:01:00): 79, GPU has fallen off the bus", "critical", 79},
		{"NVRM: Xid (PCI:0000:01:00): 31, GPU memory page fault", "warning", 31},
		{"mce: [Hardware Error]: Machine check events logged uncorrected", "critical", 0},
		{"pcieport 0000:00:01.0: AER: Uncorrected (Fatal) error received", "critical", 0},
		{"pcieport 0000:00:01.0: AER: Corrected error received", "warning", 0},
		{"Out of memory: Killed process 1234 (stress-ng)", "critical", 0},
		{"nvme0: I/O 42 QID 3 timeout, aborting", "warning", 0},
	}
	for _, tc := range cases {
		ev := ClassifyLine(tc.line)
		if ev == nil {
			t.Fatalf("ligne attendue non détectée : %s", tc.line)
		}
		if ev.Severity != tc.sev {
			t.Fatalf("sévérité attendue %s, reçue %s pour : %s", tc.sev, ev.Severity, tc.line)
		}
		if ev.Xid != tc.xid {
			t.Fatalf("Xid attendu %d, reçu %d", tc.xid, ev.Xid)
		}
	}
	if ev := ClassifyLine("kernel: eth0: Link is Up - 10Gbps/Full"); ev != nil {
		t.Fatalf("faux positif sur ligne normale : %+v", ev)
	}
}

func TestMonitorAbortsContextOnCriticalFault(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	fm := NewMonitor(cancel, nil)
	fm.Record(*ClassifyLine("NVRM: Xid (PCI:0000:01:00): 79, GPU has fallen off the bus"))
	if !fm.Critical() {
		t.Fatal("le moniteur doit passer en état critical")
	}
	if ctx.Err() == nil {
		t.Fatal("le contexte du benchmark doit être annulé immédiatement sur panne critique")
	}
	if len(fm.Events()) != 1 {
		t.Fatalf("attendu 1 événement, reçu %d", len(fm.Events()))
	}
}
