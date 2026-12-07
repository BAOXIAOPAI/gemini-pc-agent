#!/usr/bin/env bash
# =============================================================================
#  Gemini PC Agent - 1-Line Linux / macOS Installer / Updater
#
#  Run directly from terminal:
#      curl -fsSL https://raw.githubusercontent.com/AmajinXLab/gemini-pc-agent/main/install.sh | bash
#
#  Optional env vars:
#      GPA_DIR="$HOME/my-agent"  GPA_BRANCH="main"
# =============================================================================
set -euo pipefail

REPO_OWNER="AmajinXLab"
REPO_NAME="gemini-pc-agent"
BRANCH="${GPA_BRANCH:-main}"
TARGET_DIR="${GPA_DIR:-$HOME/gemini-pc-agent}"
REPO_URL="https://github.com/${REPO_OWNER}/${REPO_NAME}.git"
TAR_URL="https://github.com/${REPO_OWNER}/${REPO_NAME}/archive/refs/heads/${BRANCH}.tar.gz"

OS_LABEL="Linux"
if [[ "$(uname -s)" == "Darwin" ]]; then
  OS_LABEL="macOS"
fi
echo "=== Gemini PC Agent Installer ($OS_LABEL) ==="
echo "Target directory: $TARGET_DIR (branch: $BRANCH)"
if [[ "$OS_LABEL" == "macOS" ]]; then
  echo "Requires Python 3.11+ (python.org or brew install python); no system Python changes are made."
  echo "setup.sh checks native macOS tools and optional Tailscale/cloudflared, and explains GUI permissions."
fi

if [[ -d "$TARGET_DIR/.git" ]] && command -v git >/dev/null 2>&1; then
  echo "[1/2] Existing git repository found — pulling latest changes..."
  git -C "$TARGET_DIR" pull --ff-only origin "$BRANCH"
elif command -v git >/dev/null 2>&1 && [[ ! -e "$TARGET_DIR" ]]; then
  echo "[1/2] Cloning repository via git..."
  mkdir -p "$(dirname "$TARGET_DIR")"
  git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$TARGET_DIR"
else
  echo "[1/2] Downloading release tarball from GitHub..."
  TMP_DIR="$(mktemp -d)"
  trap 'rm -rf "$TMP_DIR"' EXIT
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$TAR_URL" -o "$TMP_DIR/repo.tar.gz"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$TMP_DIR/repo.tar.gz" "$TAR_URL"
  else
    echo "ERROR: Neither curl nor wget is installed." >&2
    exit 1
  fi
  tar -xzf "$TMP_DIR/repo.tar.gz" -C "$TMP_DIR"
  SRC_DIR="$(find "$TMP_DIR" -mindepth 1 -maxdepth 1 -type d | head -n1)"
  if [[ -z "$SRC_DIR" ]]; then
    echo "ERROR: Failed to extract tarball." >&2
    exit 1
  fi
  mkdir -p "$TARGET_DIR"
  cp -a "$SRC_DIR"/. "$TARGET_DIR"/
fi

echo "[2/2] Running setup.sh..."
cd "$TARGET_DIR"
chmod +x setup.sh start.sh new-token.sh
./setup.sh
