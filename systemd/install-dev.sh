#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
QS_DIR="${HOME}/.config/quickshell"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
CHAMPO_CFG_DIR="${HOME}/.config/champo"

mkdir -p "${QS_DIR}" "${SYSTEMD_USER_DIR}" "${CHAMPO_CFG_DIR}"

# 1. Symlink ChampoCore QML module into Quickshell config
ln -sfn "${REPO_DIR}/frontend/ChampoCore" "${QS_DIR}/ChampoCore"
echo "Linked ${QS_DIR}/ChampoCore -> ${REPO_DIR}/frontend/ChampoCore"

# 2. Install user systemd socket & native Rust services with resolved repo paths
rm -f "${SYSTEMD_USER_DIR}/champo.service" "${SYSTEMD_USER_DIR}/champo.socket" "${SYSTEMD_USER_DIR}/champo-ear.service"

if [ -f "${REPO_DIR}/systemd/champo.socket" ]; then
    cp "${REPO_DIR}/systemd/champo.socket" "${SYSTEMD_USER_DIR}/champo.socket"
    echo "Installed ${SYSTEMD_USER_DIR}/champo.socket"
fi

sed "s|ExecStart=.*|ExecStart=${REPO_DIR}/rust/target/release/champo-daemon|" \
    "${REPO_DIR}/systemd/champo.service" > "${SYSTEMD_USER_DIR}/champo.service"
echo "Installed ${SYSTEMD_USER_DIR}/champo.service (ExecStart=${REPO_DIR}/rust/target/release/champo-daemon)"

if [ -f "${REPO_DIR}/systemd/champo-ear.service" ]; then
    sed "s|ExecStart=.*|ExecStart=${REPO_DIR}/rust/target/release/champo-ear|" \
        "${REPO_DIR}/systemd/champo-ear.service" > "${SYSTEMD_USER_DIR}/champo-ear.service"
    echo "Installed ${SYSTEMD_USER_DIR}/champo-ear.service (ExecStart=${REPO_DIR}/rust/target/release/champo-ear)"
fi

# Clean up legacy Python wake unit if previously installed
if [ -f "${SYSTEMD_USER_DIR}/champo-wake.service" ]; then
    systemctl --user disable --now champo-wake.service 2>/dev/null || true
    rm -f "${SYSTEMD_USER_DIR}/champo-wake.service"
    echo "Removed legacy ${SYSTEMD_USER_DIR}/champo-wake.service"
fi

# 3. Create chmod 600 secrets.env template if absent
if [ ! -f "${CHAMPO_CFG_DIR}/secrets.env" ]; then
    cat > "${CHAMPO_CFG_DIR}/secrets.env" <<'EOF'
# Optional fallback API keys (keyring is checked first).
# File permissions MUST remain 600.
# CHAMPO_GROQ_API_KEY=
# CHAMPO_GEMINI_API_KEY=
# CHAMPO_OPENROUTER_API_KEY=
# CHAMPO_NVIDIA_API_KEY=
# CHAMPO_CLOUDFLARE_ACCOUNT_ID=
# CHAMPO_CLOUDFLARE_API_KEY=
EOF
    chmod 600 "${CHAMPO_CFG_DIR}/secrets.env"
    echo "Created chmod 600 template at ${CHAMPO_CFG_DIR}/secrets.env"
fi

systemctl --user daemon-reload
echo "Reloaded systemd --user. Enable & start with:"
echo "  systemctl --user enable --now champo.socket champo-ear.service"
