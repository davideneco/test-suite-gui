package web

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestWebServerEndpointsAndEmbeddedAssets(t *testing.T) {
	srv := NewServer(t.TempDir())
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	// 1. Page d'accueil HTML et assets uPlot embarqués
	for _, path := range []string{"/", "/style.css", "/app.js", "/vendor/uPlot.iife.min.js", "/vendor/uPlot.min.css"} {
		resp, err := http.Get(ts.URL + path)
		if err != nil {
			t.Fatalf("GET %s échoué : %v", path, err)
		}
		b, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK || len(b) == 0 {
			t.Fatalf("GET %s : code=%d taille=%d", path, resp.StatusCode, len(b))
		}
	}

	// 2. API /api/info & /api/catalog & /api/state
	resp, err := http.Get(ts.URL + "/api/info")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var info map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&info); err != nil {
		t.Fatal(err)
	}
	if info["app_name"] != "BenchSuite-Go" {
		t.Fatalf("app_name attendu BenchSuite-Go, reçu %v", info["app_name"])
	}

	// 3. Export + rapport HTML uPlot à la volée
	expResp, err := http.Post(ts.URL+"/api/export", "application/json", strings.NewReader(`{"operator":"TestGo"}`))
	if err != nil {
		t.Fatal(err)
	}
	defer expResp.Body.Close()
	if expResp.StatusCode != http.StatusOK {
		t.Fatalf("POST /api/export code=%d", expResp.StatusCode)
	}

	htmlResp, err := http.Get(ts.URL + "/api/report/latest.html")
	if err != nil {
		t.Fatal(err)
	}
	defer htmlResp.Body.Close()
	hb, _ := io.ReadAll(htmlResp.Body)
	if htmlResp.StatusCode != http.StatusOK || !strings.Contains(string(hb), "uPlot") {
		t.Fatalf("GET /api/report/latest.html invalide (code=%d)", htmlResp.StatusCode)
	}
}
