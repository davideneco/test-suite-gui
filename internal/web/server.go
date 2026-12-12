// Package web expose le serveur HTTP local BenchSuite-Go (interface Web embarquée via go:embed,
// API REST JSON et flux temps réel Server-Sent Events /api/events pour les courbes uPlot et logs).
package web

import (
	"context"
	"encoding/json"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"time"

	benchsuitego "github.com/davideneco/benchsuite-go"
	"github.com/davideneco/benchsuite-go/internal/bench"
	"github.com/davideneco/benchsuite-go/internal/export"
	"github.com/davideneco/benchsuite-go/internal/model"
	"github.com/davideneco/benchsuite-go/internal/sysinfo"
	"github.com/davideneco/benchsuite-go/internal/verdict"
)

// Server gère l'état d'exécution courant, les abonnés SSE et les exports.
type Server struct {
	outDir string

	mu         sync.RWMutex
	sysInfo    *sysinfo.FullInfo
	running    bool
	runID      string
	runLabel   string
	cancelRun  context.CancelFunc
	results    []*model.BenchmarkResult
	meta       model.ReportMetadata
	lastExport map[string]string
	logs       []string

	sseMu   sync.Mutex
	clients map[chan model.LiveEvent]struct{}
}

// NewServer instancie un serveur Web BenchSuite-Go avec inventaire initial.
func NewServer(outDir string) *Server {
	if outDir == "" {
		home, _ := os.UserHomeDir()
		outDir = filepath.Join(home, "BenchmarkResults")
	}
	_ = os.MkdirAll(outDir, 0755)
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()
	info := sysinfo.Collect(ctx)
	return &Server{
		outDir:     outDir,
		sysInfo:    info,
		lastExport: make(map[string]string),
		clients:    make(map[chan model.LiveEvent]struct{}),
		meta: model.ReportMetadata{
			SystemName: info.Hostname,
			Model:      info.DMI["modele"],
			Serial:     info.DMI["serie"],
		},
	}
}

// Handler retourne le routeur HTTP complet (UI statique + uPlot + API + SSE).
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()

	// Assets statiques embarqués
	webSub, _ := fs.Sub(benchsuitego.WebFS, "web")
	fileSrv := http.FileServer(http.FS(webSub))
	mux.Handle("/", fileSrv)

	mux.HandleFunc("/vendor/uPlot.iife.min.js", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/javascript; charset=utf-8")
		_, _ = w.Write([]byte(benchsuitego.UPlotJS))
	})
	mux.HandleFunc("/vendor/uPlot.min.css", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/css; charset=utf-8")
		_, _ = w.Write([]byte(benchsuitego.UPlotCSS))
	})

	// API REST
	mux.HandleFunc("/api/info", s.handleInfo)
	mux.HandleFunc("/api/refresh", s.handleRefresh)
	mux.HandleFunc("/api/catalog", s.handleCatalog)
	mux.HandleFunc("/api/state", s.handleState)
	mux.HandleFunc("/api/run", s.handleRunBench)
	mux.HandleFunc("/api/run-suite", s.handleRunSuite)
	mux.HandleFunc("/api/stop", s.handleStop)
	mux.HandleFunc("/api/clear", s.handleClear)
	mux.HandleFunc("/api/export", s.handleExport)
	mux.HandleFunc("/api/report/latest.html", s.handleLatestHTML)
	mux.HandleFunc("/api/events", s.handleSSE)

	return mux
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Server) broadcast(ev model.LiveEvent) {
	if ev.Timestamp == "" {
		ev.Timestamp = time.Now().Format("15:04:05")
	}
	if ev.Type == "log" && ev.Message != "" {
		s.mu.Lock()
		s.logs = append(s.logs, fmt.Sprintf("[%s] %s", ev.Timestamp, ev.Message))
		if len(s.logs) > 400 {
			s.logs = s.logs[len(s.logs)-400:]
		}
		s.mu.Unlock()
	}
	s.sseMu.Lock()
	for ch := range s.clients {
		select {
		case ch <- ev:
		default:
			// Client lent : on évite tout blocage de la boucle capteurs
		}
	}
	s.sseMu.Unlock()
}

func (s *Server) handleInfo(w http.ResponseWriter, r *http.Request) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	writeJSON(w, http.StatusOK, map[string]any{
		"app_name":    benchsuitego.AppName,
		"app_version": benchsuitego.AppVersion,
		"out_dir":     s.outDir,
		"system":      s.sysInfo,
		"metadata":    s.meta,
	})
}

func (s *Server) handleRefresh(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 12*time.Second)
	defer cancel()
	info := sysinfo.Collect(ctx)
	s.mu.Lock()
	s.sysInfo = info
	s.mu.Unlock()
	writeJSON(w, http.StatusOK, info)
}

func (s *Server) handleCatalog(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{
		"benchmarks":      bench.Catalog(),
		"stress_profiles": bench.StressProfiles(),
		"fio_profiles":    bench.FioProfiles(),
		"suites":          bench.LoadSuites("suites"),
	})
}

func (s *Server) handleState(w http.ResponseWriter, r *http.Request) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	writeJSON(w, http.StatusOK, map[string]any{
		"running":     s.running,
		"run_id":      s.runID,
		"run_label":   s.runLabel,
		"results":     s.results,
		"verdict":     verdict.Compute(s.results),
		"last_export": s.lastExport,
		"logs":        s.logs,
	})
}

func (s *Server) handleRunBench(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "POST requis"})
		return
	}
	var req bench.RunRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}

	s.mu.Lock()
	if s.running {
		s.mu.Unlock()
		writeJSON(w, http.StatusConflict, map[string]string{"error": "Un test ou une séquence est déjà en cours."})
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	s.running = true
	s.runID = fmt.Sprintf("run_%d", time.Now().Unix())
	s.runLabel = req.BenchID
	s.cancelRun = cancel
	runID := s.runID
	s.mu.Unlock()

	s.broadcast(model.LiveEvent{Type: "status", RunID: runID, StepName: req.BenchID, Message: "Démarrage : " + req.BenchID})

	go func() {
		defer func() {
			s.mu.Lock()
			s.running = false
			s.cancelRun = nil
			s.mu.Unlock()
			s.broadcast(model.LiveEvent{Type: "done", RunID: runID, Message: "Exécution terminée"})
		}()
		cb := s.makeCallbacks(runID, req.BenchID)
		res := bench.Dispatch(ctx, req, cb)
		s.mu.Lock()
		s.results = append(s.results, res)
		s.mu.Unlock()
		s.broadcast(model.LiveEvent{Type: "result", RunID: runID, Result: res, Message: fmt.Sprintf("Terminé : %s (%s)", res.Name, res.Status)})
	}()

	writeJSON(w, http.StatusAccepted, map[string]string{"status": "started", "run_id": runID})
}

func (s *Server) handleRunSuite(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]string{"error": "POST requis"})
		return
	}
	var body struct {
		SuiteID string           `json:"suite_id"`
		BaseReq bench.RunRequest `json:"base_req"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	var target *model.SuiteSpec
	for _, st := range bench.LoadSuites("suites") {
		if st.ID == body.SuiteID {
			cp := st
			target = &cp
			break
		}
	}
	if target == nil {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": "Séquence introuvable : " + body.SuiteID})
		return
	}

	s.mu.Lock()
	if s.running {
		s.mu.Unlock()
		writeJSON(w, http.StatusConflict, map[string]string{"error": "Une exécution est déjà en cours."})
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	s.running = true
	s.runID = fmt.Sprintf("suite_%d", time.Now().Unix())
	s.runLabel = target.Name
	s.cancelRun = cancel
	runID := s.runID
	s.mu.Unlock()

	s.broadcast(model.LiveEvent{Type: "status", RunID: runID, StepName: target.Name, Message: "Séquence démarrée : " + target.Name})

	go func() {
		defer func() {
			s.mu.Lock()
			s.running = false
			s.cancelRun = nil
			s.mu.Unlock()
			s.broadcast(model.LiveEvent{Type: "done", RunID: runID, Message: "Séquence terminée : " + target.Name})
		}()
		cb := s.makeCallbacks(runID, target.Name)
		resList := bench.RunSuite(ctx, *target, body.BaseReq, cb)
		s.mu.Lock()
		s.results = append(s.results, resList...)
		s.mu.Unlock()
		for _, res := range resList {
			s.broadcast(model.LiveEvent{Type: "result", RunID: runID, Result: res})
		}
	}()

	writeJSON(w, http.StatusAccepted, map[string]string{"status": "started", "run_id": runID, "suite": target.Name})
}

func (s *Server) makeCallbacks(runID, label string) bench.RunCallbacks {
	return bench.RunCallbacks{
		OnLog: func(line string) {
			s.broadcast(model.LiveEvent{Type: "log", RunID: runID, StepName: label, Message: line})
		},
		OnProgress: func(pct float64, msg string) {
			s.broadcast(model.LiveEvent{Type: "progress", RunID: runID, StepName: label, Progress: pct, Message: msg})
		},
		OnTelemetry: func(t float64, values map[string]float64, labels map[string]string) {
			s.broadcast(model.LiveEvent{Type: "telemetry", RunID: runID, StepName: label, T: t, Values: values, Labels: labels})
		},
		OnFault: func(ev model.FaultEvent) {
			cp := ev
			s.broadcast(model.LiveEvent{Type: "fault", RunID: runID, StepName: label, Fault: &cp, Message: ev.Category + " : " + ev.Line})
		},
	}
}

func (s *Server) handleStop(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	cancel := s.cancelRun
	s.mu.Unlock()
	if cancel != nil {
		cancel()
		s.broadcast(model.LiveEvent{Type: "log", Message: "⏹ Arrêt demandé par l'opérateur — conservation des données en cours…"})
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "stopping"})
}

func (s *Server) handleClear(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	if s.running {
		s.mu.Unlock()
		writeJSON(w, http.StatusConflict, map[string]string{"error": "Impossible de vider pendant une exécution."})
		return
	}
	s.results = nil
	s.logs = nil
	s.lastExport = make(map[string]string)
	s.mu.Unlock()
	writeJSON(w, http.StatusOK, map[string]string{"status": "cleared"})
}

func (s *Server) handleExport(w http.ResponseWriter, r *http.Request) {
	var metaReq model.ReportMetadata
	if r.Body != nil {
		_ = json.NewDecoder(r.Body).Decode(&metaReq)
	}
	s.mu.Lock()
	if metaReq.SystemName != "" {
		s.meta.SystemName = metaReq.SystemName
	}
	if metaReq.Operator != "" {
		s.meta.Operator = metaReq.Operator
	}
	if metaReq.Client != "" {
		s.meta.Client = metaReq.Client
	}
	if metaReq.OrderNo != "" {
		s.meta.OrderNo = metaReq.OrderNo
	}
	if metaReq.AmbientTemp != "" {
		s.meta.AmbientTemp = metaReq.AmbientTemp
	}
	results := append([]*model.BenchmarkResult(nil), s.results...)
	meta := s.meta
	sys := s.sysInfo
	outDir := s.outDir
	s.mu.Unlock()

	files, err := export.ExportAll(results, meta, sys, outDir)
	if err != nil {
		writeJSON(w, http.StatusInternalServerError, map[string]string{"error": err.Error()})
		return
	}
	s.mu.Lock()
	s.lastExport = files
	s.mu.Unlock()
	writeJSON(w, http.StatusOK, map[string]any{
		"status": "ok",
		"files":  files,
	})
}

func (s *Server) handleLatestHTML(w http.ResponseWriter, r *http.Request) {
	s.mu.RLock()
	hp := s.lastExport["html"]
	results := append([]*model.BenchmarkResult(nil), s.results...)
	meta := s.meta
	sys := s.sysInfo
	s.mu.RUnlock()

	if hp != "" {
		if b, err := os.ReadFile(hp); err == nil {
			w.Header().Set("Content-Type", "text/html; charset=utf-8")
			_, _ = w.Write(b)
			return
		}
	}
	// Rendu HTML uPlot à la volée même avant export disque
	doc, err := export.RenderHTML(export.BuildPayload(results, meta, sys))
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	_, _ = w.Write([]byte(doc))
}

func (s *Server) handleSSE(w http.ResponseWriter, r *http.Request) {
	flusher, ok := w.(http.Flusher)
	if !ok {
		http.Error(w, "streaming non supporté", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")

	ch := make(chan model.LiveEvent, 64)
	s.sseMu.Lock()
	s.clients[ch] = struct{}{}
	s.sseMu.Unlock()
	defer func() {
		s.sseMu.Lock()
		delete(s.clients, ch)
		s.sseMu.Unlock()
		close(ch)
	}()

	_, _ = fmt.Fprintf(w, "event: ready\ndata: {\"ok\":true}\n\n")
	flusher.Flush()

	ping := time.NewTicker(15 * time.Second)
	defer ping.Stop()
	for {
		select {
		case <-r.Context().Done():
			return
		case <-ping.C:
			_, _ = fmt.Fprintf(w, ": ping\n\n")
			flusher.Flush()
		case ev := <-ch:
			b, err := json.Marshal(ev)
			if err != nil {
				continue
			}
			_, _ = fmt.Fprintf(w, "data: %s\n\n", b)
			flusher.Flush()
		}
	}
}
