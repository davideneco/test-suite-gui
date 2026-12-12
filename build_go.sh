#!/usr/bin/env bash
set -euo pipefail

# Compile le binaire unique autonome BenchSuite-Go (zéro dépendance externe)
echo "▶ Compilation de BenchSuite-Go…"
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o benchsuite-go ./cmd/benchsuite-go
ls -lh ./benchsuite-go
echo "✅ Binaire prêt : ./benchsuite-go"
echo "   Interface Web locale : ./benchsuite-go"
echo "   Inventaire CLI       : ./benchsuite-go info"
