// Package benchsuitego expose les ressources statiques embarquées dans le binaire BenchSuite-Go
// (moteur graphique uPlot, interface Web temps réel et séquences suites/*.json).
package benchsuitego

import "embed"

// Version courante de l'édition BenchSuite-Go.
const (
	AppName    = "BenchSuite-Go"
	AppVersion = "2.0.0-go.1"
)

// UPlotJS contient le script uPlot v1.6.32 minifié (MIT), embarqué pour fonctionner 100 % hors-ligne.
//
//go:embed third_party/uplot/uPlot.iife.min.js
var UPlotJS string

// UPlotCSS contient la feuille de style uPlot v1.6.32 minifiée (MIT).
//
//go:embed third_party/uplot/uPlot.min.css
var UPlotCSS string

// SuitesFS embarque les séquences JSON livrées dans suites/.
//
//go:embed suites/*.json
var SuitesFS embed.FS

// WebFS embarque les fichiers statiques de l'interface Web locale BenchSuite-Go.
//
//go:embed web/index.html web/style.css web/app.js
var WebFS embed.FS
