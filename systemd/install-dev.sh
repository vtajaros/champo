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

# 2. Install user systemd service with resolved local repo ExecStart path
rm -f "${SYSTEMD_USER_DIR}/champo.service"
sed "s|ExecStart=.*|ExecStart=${REPO_DIR}/.venv/bin/champo-daemon|" \
    "${REPO_DIR}/systemd/champo.service" > "${SYSTEMD_USER_DIR}/champo.service"
echo "Installed ${SYSTEMD_USER_DIR}/champo.service (ExecStart=${REPO_DIR}/.venv/bin/champo-daemon)"

# 3. Create chmod 600 secrets.env template if absent
if [ ! -f "${CHAMPO_CFG_DIR}/secrets.env" ]; then
    cat > "${CHAMPO_CFG_DIR}/secrets.env" <<'EOF'
# Optional fallback API keys (keyring is checked first).
# File permissions MUST remain 600.
# CHAMPO_GROQ_API_KEY=
# CHAMPO_GEMINI_API_KEY=
EOF
    chmod 600 "${CHAMPO_CFG_DIR}/secrets.env"
    echo "Created chmod 600 template at ${CHAMPO_CFG_DIR}/secrets.env"
fi

systemctl --user daemon-reload
echo "Reloaded systemd --user. Enable & start with:"
echo "  systemctl --user enable --now champo.service"
