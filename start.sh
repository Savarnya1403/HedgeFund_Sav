#!/bin/bash
# Start the full stack locally:
#   backend  (FastAPI)          → http://localhost:8001
#   timesfm  (optional, ML)     → http://localhost:8002
#   frontend (Next.js)          → http://localhost:3002
set -e

ROOT="$(cd "$(dirname "$0")" && pwd)"
BACKEND="$ROOT/backend"
FRONTEND="$ROOT/frontend"
VENV="$ROOT/.venv"
PY="$VENV/bin/python"

echo "=== Indian Hedge Fund Intelligence System ==="

# Free our ports (listening processes only)
for p in 8001 8002 3002; do lsof -ti:$p -sTCP:LISTEN | xargs kill 2>/dev/null || true; done

# 1. Python env (pinned deps need Python 3.10–3.12; 3.11 recommended)
if [ ! -x "$PY" ]; then
  PYBIN="$(command -v python3.11 || command -v python3.12 || command -v python3.10 || true)"
  if [ -z "$PYBIN" ]; then
    echo "ERROR: Python 3.10–3.12 is required (e.g. brew install python@3.11)"; exit 1
  fi
  echo "[1/4] Creating virtualenv with $PYBIN …"
  "$PYBIN" -m venv "$VENV"
  "$PY" -m pip install -q --upgrade pip
fi
echo "[1/4] Installing backend dependencies…"
"$PY" -m pip install -q -r "$BACKEND/requirements.txt"
if [ "${WITH_TIMESFM:-1}" = "1" ] && ! "$PY" -c "import timesfm" 2>/dev/null; then
  echo "      Installing TimesFM (PyTorch, ~1 GB incl. model on first run; set WITH_TIMESFM=0 to skip)…"
  "$PY" -m pip install -q -r "$BACKEND/requirements-timesfm.txt" || echo "      TimesFM install failed — forecasting page will be unavailable"
fi

# 2. Backend
echo "[2/4] Starting FastAPI backend on :8001…"
cd "$BACKEND"
"$PY" -m uvicorn main:app --port 8001 --log-level warning &
BACKEND_PID=$!

# 3. TimesFM forecasting service (optional)
TIMESFM_PID=""
if "$PY" -c "import timesfm" 2>/dev/null; then
  echo "[3/4] Starting TimesFM service on :8002…"
  "$PY" timesfm_service.py > "$ROOT/timesfm.log" 2>&1 &
  TIMESFM_PID=$!
else
  echo "[3/4] TimesFM not installed — skipping (forecast page will show 'unavailable')"
fi

for i in $(seq 1 30); do
  curl -s http://localhost:8001/health > /dev/null 2>&1 && { echo "      Backend ready ✓"; break; }
  sleep 1
done

# 4. Frontend
echo "[4/4] Starting Next.js frontend on :3002…"
cd "$FRONTEND"
[ -d node_modules ] || npm install --silent
PORT=3002 npm run dev &
FRONTEND_PID=$!

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  Frontend:  http://localhost:3002"
echo "  Backend:   http://localhost:8001   (docs: /docs, status: /health)"
[ -n "$TIMESFM_PID" ] && echo "  TimesFM:   http://localhost:8002"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "Press Ctrl+C to stop all services"

cleanup() {
  echo ""; echo "Stopping services…"
  kill $BACKEND_PID $FRONTEND_PID $TIMESFM_PID 2>/dev/null || true
  for p in 8001 8002 3002; do lsof -ti:$p -sTCP:LISTEN | xargs kill 2>/dev/null || true; done
  exit 0
}
trap cleanup INT TERM
wait
