#!/usr/bin/env bash
set -Eeuo pipefail

# Configuration
REPO="getsops/sops"
INSTALL_PATH="/usr/local/bin/sops"

echo "==> Detecting system architecture..."

OS=$(uname -s)
ARCH=$(uname -m)

if [[ "$OS" != "Linux" ]]; then
    echo "ERROR: Only Linux is supported."
    exit 1
fi

case "$ARCH" in
    x86_64)
        SOPS_ARCH="amd64"
        ;;
    aarch64|arm64)
        SOPS_ARCH="arm64"
        ;;
    *)
        echo "ERROR: Unsupported architecture: $ARCH"
        exit 1
        ;;
esac

echo "==> Architecture: linux.${SOPS_ARCH}"

# Get latest release
echo "==> Fetching latest SOPS release..."

LATEST=$(curl -fsSL \
    "https://api.github.com/repos/getsops/sops/releases/latest" |
    sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' |
    head -n 1)

if [[ -z "$LATEST" ]]; then
    echo "ERROR: Could not determine latest SOPS version."
    exit 1
fi

echo "==> Installing SOPS ${LATEST}"

# Download binary
BINARY="sops-${LATEST}.linux.${SOPS_ARCH}"
URL="https://github.com/${REPO}/releases/download/${LATEST}/${BINARY}"

TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

curl -fL "$URL" -o "${TMP_DIR}/sops"

# Validate downloaded binary
if ! file "${TMP_DIR}/sops" | grep -q "ELF"; then
    echo "ERROR: Downloaded file is not a valid Linux binary."
    exit 1
fi

# Install
chmod +x "${TMP_DIR}/sops"
sudo install -m 0755 "${TMP_DIR}/sops" "$INSTALL_PATH"

# Install Age
echo "==> Installing Age..."

sudo apt-get update
sudo apt-get install -y age

# Verify
echo
echo "==> Installation completed!"
sops --version
age --version

echo "==> SOPS and Age are ready."
