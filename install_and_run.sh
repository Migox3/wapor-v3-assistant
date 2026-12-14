#!/usr/bin/env bash
set -euo pipefail

# Easiest 1-Command Installer & Launcher for WaPOR v3 Assistant (macOS / Linux)
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_NAME="wapor2"
PORT="${WAPOR_PORT:-8000}"
ASCII_BASE="${HOME}/.wapor-v3-assistant"
ENV_PREFIX="${ASCII_BASE}/env"

echo "============================================================"
echo "  WaPOR v3 Assistant - One-Command Installer & Launcher"
echo "============================================================"

PYTHON_BIN=""

if command -v conda >/dev/null 2>&1; then
  CONDA_BASE="$(conda info --base)"
  if [ -x "${CONDA_BASE}/envs/${ENV_NAME}/bin/python" ]; then
    PYTHON_BIN="${CONDA_BASE}/envs/${ENV_NAME}/bin/python"
  fi
fi

if [ -z "${PYTHON_BIN}" ] && [ -x "${ENV_PREFIX}/bin/python" ]; then
  PYTHON_BIN="${ENV_PREFIX}/bin/python"
fi

if [ -z "${PYTHON_BIN}" ]; then
  echo "[1/4] Installing isolated Python 3.11 + GDAL environment..."
  mkdir -p "${ASCII_BASE}/bin"
  MM_BIN="${ASCII_BASE}/bin/micromamba"
  if [ ! -x "${MM_BIN}" ]; then
    OS="$(uname -s)"
    ARCH="$(uname -m)"
    case "${OS}-${ARCH}" in
      Linux-x86_64)  PLATFORM="linux-64" ;;
      Linux-aarch64) PLATFORM="linux-aarch64" ;;
      Darwin-arm64)  PLATFORM="osx-arm64" ;;
      Darwin-x86_64) PLATFORM="osx-64" ;;
      *) echo "Unsupported platform: ${OS}-${ARCH}"; exit 1 ;;
    esac
    echo "      Downloading standalone micromamba (${PLATFORM})..."
    curl -Ls "https://micro.mamba.pm/api/micromamba/${PLATFORM}/latest" | tar -xvj -C "${ASCII_BASE}/bin" --strip-components=1 bin/micromamba
    chmod +x "${MM_BIN}"
  fi
  export MAMBA_ROOT_PREFIX="${ASCII_BASE}/mamba_root"
  "${MM_BIN}" create -y -p "${ENV_PREFIX}" -f "${REPO_DIR}/environment.yml"
  PYTHON_BIN="${ENV_PREFIX}/bin/python"
else
  echo "[1/4] Found existing WaPOR Python environment: ${PYTHON_BIN}"
fi

echo "[2/4] Applying database migrations (alembic upgrade head)..."
cd "${REPO_DIR}"
"${PYTHON_BIN}" -m alembic upgrade head

APP_URL="http://127.0.0.1:${PORT}"
echo "[3/4] Launching WaPOR v3 Assistant at ${APP_URL} ..."
(
  for _ in $(seq 1 40); do
    if curl -fsS "${APP_URL}/health" >/dev/null 2>&1; then
      if command -v open >/dev/null 2>&1; then
        open "${APP_URL}"
      elif command -v xdg-open >/dev/null 2>&1; then
        xdg-open "${APP_URL}"
      fi
      break
    fi
    sleep 0.5
  done
) &

echo "[4/4] Server running (Press Ctrl+C to stop)"
exec "${PYTHON_BIN}" "${REPO_DIR}/api.py" --host 127.0.0.1 --port "${PORT}"
