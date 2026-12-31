#!/usr/bin/env bash
set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/electron"

echo "Starting RAG Workstation..."
# Electron will detect no backend running and spawn it automatically.
# To run the backend standalone for debugging:
#   cd backend && PYTHONPATH=. python3 -m uvicorn main:app --reload
npx electron .
