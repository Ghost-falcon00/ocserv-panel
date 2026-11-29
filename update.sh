#!/bin/bash
# OCServ Panel Auto-Updater Script
# Run from the repo root (the panel service spawns it there). PANEL_DIR is
# derived from this script's own location so the install path lives in one
# place; override it with the PANEL_DIR environment variable if the panel
# lives somewhere else.

export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

PANEL_DIR="${PANEL_DIR:-$(cd "$(dirname "$0")" && pwd)}"

# Ensure we are in the right directory
cd "$PANEL_DIR" || exit 1

# Fix git dubious ownership if executed as different user or root
git config --global --add safe.directory "$PANEL_DIR"

# Fetch latest from GitHub
git fetch origin main > /dev/null 2>&1

# Hard reset to ensure clean state
git reset --hard origin/main > /dev/null 2>&1

# Fix permissions
chmod +x install.sh
chmod +x update.sh
chmod +x scripts/*.py

# Apply Database Migrations safely using Python's built-in sqlite3 (avoids missing sqlite3 binary issues)
python3 -c '
import sqlite3
import os
db_path = "panel/data/panel.db"
if os.path.exists(db_path):
    try:
        conn = sqlite3.connect(db_path)
        conn.execute("ALTER TABLE user_groups ADD COLUMN blocked_categories JSON;")
        conn.commit()
        conn.close()
    except sqlite3.OperationalError as e:
        pass # Column might already exist
'

# Ensure a single "key = value" line exists in ocserv.conf. ocserv only
# honours the LAST occurrence of a key, so a setting must never be written
# twice (the old install.sh wrote connect-script twice, which silently
# dropped the blocked-IP check).
ensure_ocserv_setting() {
    local key="$1" value="$2"
    if grep -q "^${key}" /etc/ocserv/ocserv.conf; then
        sed -i "s|^${key}.*|${key} = ${value}|g" /etc/ocserv/ocserv.conf
    else
        echo "${key} = ${value}" >> /etc/ocserv/ocserv.conf
    fi
}

# Setup OCServ DNS Template Service.
# NOTE: --conf-file must point at the per-group conf (not /dev/null) and no
# servers may be hardcoded here, or per-group Category DNS never applies.
# NOTE: the port is computed arithmetically ($((53000 + %i)), systemd expands
# %i before the shell sees it) to match DNSMASQ_BASE_PORT + group.id in
# firewall_service.py — string concatenation (--port=5300%i) gives 530010
# for group id 10, which is > 65535 and dnsmasq fails to start.
cat > /etc/systemd/system/ocserv-dns@.service << 'EOF'
[Unit]
Description=OCServ per-group DNS for Group %I
After=network.target

[Service]
Type=simple
ExecStart=/bin/sh -c '/usr/sbin/dnsmasq --no-daemon --no-resolv --port=$((53000 + %i)) --conf-file=/etc/ocserv/dns/group_%i.conf --addn-hosts=/etc/ocserv/dns/group_%i.hosts'
Restart=always

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

ensure_ocserv_setting "connect-script" "$PANEL_DIR/scripts/on_connect.py"
ensure_ocserv_setting "disconnect-script" "$PANEL_DIR/scripts/on_disconnect.py"

systemctl restart ocserv

# Ensure dependencies
apt-get update -y
apt-get install -y python3-pip python3-venv sqlite3 git curl ipset > /dev/null 2>&1

# Update Python dependencies (requirements live under panel/)
./venv/bin/pip install -r panel/requirements.txt > /dev/null 2>&1

# Restart the service (this script is spawned by the service, so we use nohup style)
systemctl restart ocserv-panel
