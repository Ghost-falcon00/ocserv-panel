#!/bin/bash

#############################################################
#                                                           #
#   OCServ Panel - One-Click Installer                      #
#   اسکریپت نصب یک‌کلیکی پنل مدیریت OCServ                   #
#                                                           #
#   https://github.com/Ghost-falcon00/ocserv-panel          #
#                                                           #
#############################################################

set -e

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
PURPLE='\033[0;35m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

# Variables
PANEL_DIR="/opt/ocserv-panel"
OCSERV_PORT=4443
GITHUB_RAW="https://raw.githubusercontent.com/Ghost-falcon00/ocserv-panel/main"

# ============================== Functions ==============================
# Sections: logging/helpers | input | install steps | services | teardown

# --- Logging helpers ---
print_banner() {
    clear
    echo -e "${PURPLE}"
    echo "╔═══════════════════════════════════════════════════════════╗"
    echo "║                                                           ║"
    echo "║   ██████╗  ██████╗███████╗███████╗██████╗ ██╗   ██╗      ║"
    echo "║  ██╔═══██╗██╔════╝██╔════╝██╔════╝██╔══██╗██║   ██║      ║"
    echo "║  ██║   ██║██║     ███████╗█████╗  ██████╔╝██║   ██║      ║"
    echo "║  ██║   ██║██║     ╚════██║██╔══╝  ██╔══██╗╚██╗ ██╔╝      ║"
    echo "║  ╚██████╔╝╚██████╗███████║███████╗██║  ██║ ╚████╔╝       ║"
    echo "║   ╚═════╝  ╚═════╝╚══════╝╚══════╝╚═╝  ╚═╝  ╚═══╝        ║"
    echo "║                                                           ║"
    echo "║               OCServ Management Panel                     ║"
    echo "║                   نسخه بهینه ایران                        ║"
    echo "║                                                           ║"
    echo "╚═══════════════════════════════════════════════════════════╝"
    echo -e "${NC}"
}

log_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

log_success() {
    echo -e "${GREEN}[✓]${NC} $1"
}

log_warning() {
    echo -e "${YELLOW}[!]${NC} $1"
}

log_error() {
    echo -e "${RED}[✗]${NC} $1"
}

check_root() {
    if [[ $EUID -ne 0 ]]; then
        log_error "This script must be run as root"
        exit 1
    fi
}

check_os() {
    if [[ -f /etc/os-release ]]; then
        . /etc/os-release
        OS=$ID
        VERSION=$VERSION_ID
    else
        log_error "Cannot detect OS"
        exit 1
    fi
    
    if [[ "$OS" != "ubuntu" && "$OS" != "debian" ]]; then
        log_error "This script only supports Ubuntu and Debian"
        exit 1
    fi
    
    log_info "Detected: $OS $VERSION"
}

get_public_ip() {
    PUBLIC_IP=$(curl -s https://api.ipify.org || curl -s https://ifconfig.me || curl -s https://icanhazip.com)
    log_info "Public IP: $PUBLIC_IP"
}

find_free_port() {
    # Find a free port starting from 8443
    local port=8443
    while netstat -tuln 2>/dev/null | grep -q ":$port " || ss -tuln 2>/dev/null | grep -q ":$port "; do
        port=$((port + 1))
    done
    echo $port
}

generate_random_string() {
    # Generate random string for panel URL path
    cat /dev/urandom | tr -dc 'a-zA-Z0-9' | fold -w ${1:-16} | head -n 1
}

get_user_input() {
    echo ""
    echo -e "${CYAN}═══════════════════════════════════════════════════════════${NC}"
    echo -e "${CYAN}                    تنظیمات اولیه                          ${NC}"
    echo -e "${CYAN}═══════════════════════════════════════════════════════════${NC}"
    echo ""
    
    # Domain
    while [[ -z "$DOMAIN" ]]; do
        read -p "$(echo -e ${YELLOW}Enter your domain \(required\): ${NC})" DOMAIN
        if [[ -z "$DOMAIN" ]]; then
            log_error "Domain is required for SSL certificate"
        fi
    done
    
    # Admin username
    while [[ -z "$ADMIN_USER" ]]; do
        read -p "$(echo -e ${YELLOW}Enter panel admin username: ${NC})" ADMIN_USER
        if [[ -z "$ADMIN_USER" ]]; then
            log_error "Username is required"
        fi
    done
    
    # Admin password
    while [[ -z "$ADMIN_PASS" ]]; do
        read -sp "$(echo -e ${YELLOW}Enter panel admin password: ${NC})" ADMIN_PASS
        echo ""
        if [[ ${#ADMIN_PASS} -lt 12 ]]; then
            log_error "Password must be at least 12 characters"
            ADMIN_PASS=""
        fi
    done
    
    # Confirm password
    read -sp "$(echo -e ${YELLOW}Confirm password: ${NC})" ADMIN_PASS_CONFIRM
    echo ""
    
    if [[ "$ADMIN_PASS" != "$ADMIN_PASS_CONFIRM" ]]; then
        log_error "Passwords do not match"
        exit 1
    fi
    
    # Find free port for panel
    PANEL_PORT=$(find_free_port)
    
    # Generate random path for extra security
    # NOTE: this is the secret URL path, NOT the panel's filesystem root.
    # It must NOT be called PANEL_PATH: panel/config.py's settings.PANEL_PATH
    # is the filesystem root (BASE_DIR.parent) and .env overrides it, so a
    # random string here would clobber it and break the panel.
    PANEL_URL_PATH=$(generate_random_string 12)
    
    echo ""
    log_info "Domain: $DOMAIN"
    log_info "Admin: $ADMIN_USER"
    log_info "Panel Port: $PANEL_PORT"
    log_info "Panel Secret Path: /$PANEL_URL_PATH"
    echo ""
    
    read -p "$(echo -e ${YELLOW}Continue with these settings? \[Y/n\]: ${NC})" CONFIRM
    if [[ "$CONFIRM" =~ ^[Nn]$ ]]; then
        log_warning "Installation cancelled"
        exit 0
    fi
}

install_dependencies() {
    log_info "Installing dependencies..."
    
    apt-get update -qq
    
    # Remove old broken certbot first
    apt-get remove -y certbot python3-certbot 2>/dev/null || true
    apt-get autoremove -y 2>/dev/null || true
    
    apt-get install -y -qq \
        curl \
        wget \
        git \
        python3 \
        python3-pip \
        python3-venv \
        ocserv \
        gnutls-bin \
        net-tools \
        openssl \
        psmisc \
        conntrack \
        dnsmasq \
        ipset \
        > /dev/null 2>&1
    
    log_success "Dependencies installed"
}

# Let's Encrypt auto-renewal cron. CERTBOT_CMD must be set by the caller
# (snap certbot if present, else certbot). The panel is restarted after
# renewal because uvicorn reads the certificate files at startup and
# would otherwise keep serving the old certificate after a renewal.
setup_renewal_cron() {
    cat > /etc/cron.d/certbot-ocserv << CRONEOF
0 0 1 * * root $CERTBOT_CMD renew --quiet && systemctl reload ocserv && systemctl restart ocserv-panel
CRONEOF
}

setup_ssl() {
    log_info "Setting up SSL certificate for $DOMAIN..."

    # Create SSL directory
    mkdir -p /etc/ocserv/ssl

    # Check if Let's Encrypt cert already exists
    if [[ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]]; then
        log_info "Found existing Let's Encrypt certificate"
        ln -sf /etc/letsencrypt/live/$DOMAIN/fullchain.pem /etc/ocserv/ssl/server-cert.pem
        ln -sf /etc/letsencrypt/live/$DOMAIN/privkey.pem /etc/ocserv/ssl/server-key.pem
        # The cert already exists, but auto-renewal still needs its cron:
        # without it the certificate expires and the panel keeps serving it.
        if [[ -x /snap/bin/certbot ]]; then
            CERTBOT_CMD="/snap/bin/certbot"
        else
            CERTBOT_CMD="certbot"
        fi
        setup_renewal_cron
        log_success "Using existing Let's Encrypt certificate"
        return
    fi
    
    # Actually check if port 80 is available
    PORT80_IN_USE=false
    PORT80_SERVICE=""
    
    if ss -tlnp | grep -q ':80 '; then
        PORT80_IN_USE=true
        PORT80_SERVICE=$(ss -tlnp | grep ':80 ' | awk '{print $NF}' | head -1)
        log_warning "Port 80 is currently in use by: $PORT80_SERVICE"
    else
        log_info "Port 80 is available for Let's Encrypt"
    fi
    
    USE_SELFSIGNED="n"
    
    if [[ "$PORT80_IN_USE" == "true" ]]; then
        # Port 80 is busy — ask user
        echo ""
        log_warning "Port 80 is occupied by: $PORT80_SERVICE"
        log_warning "Let's Encrypt needs port 80. We can try to free it, or use self-signed."
        read -p "$(echo -e ${YELLOW}Use self-signed certificate? \[y/N\]: ${NC})" USE_SELFSIGNED
    else
        # Port 80 is free — go directly to Let's Encrypt
        log_info "Requesting Let's Encrypt certificate automatically..."
    fi
    
    if [[ "$USE_SELFSIGNED" =~ ^[Yy]$ ]]; then
        log_info "Creating self-signed certificate..."
        create_self_signed_cert
    else
        log_info "Attempting to get Let's Encrypt certificate..."
        
        # Stop services that might use port 80
        systemctl stop nginx 2>/dev/null || true
        systemctl stop apache2 2>/dev/null || true
        systemctl stop ocserv 2>/dev/null || true
        fuser -k 80/tcp 2>/dev/null || true
        
        sleep 2
        
        # Verify port 80 is actually free now
        if ss -tlnp | grep -q ':80 '; then
            log_error "Port 80 is STILL in use after stopping services!"
            log_warning "Service still blocking: $(ss -tlnp | grep ':80 ' | awk '{print $NF}' | head -1)"
            log_info "Falling back to self-signed certificate..."
            create_self_signed_cert
            return
        fi
        
        log_info "Port 80 is now free. Requesting certificate..."
        
        # Try snap certbot first
        if command -v snap &> /dev/null; then
            snap install core 2>/dev/null || true
            snap install --classic certbot 2>/dev/null || true
            CERTBOT_CMD="/snap/bin/certbot"
        else
            CERTBOT_CMD="certbot"
        fi
        
        # Try to get certificate
        $CERTBOT_CMD certonly --standalone --non-interactive --agree-tos \
            --email admin@$DOMAIN \
            -d $DOMAIN \
            --preferred-challenges http 2>/dev/null
        
        if [[ -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem" ]]; then
            ln -sf /etc/letsencrypt/live/$DOMAIN/fullchain.pem /etc/ocserv/ssl/server-cert.pem
            ln -sf /etc/letsencrypt/live/$DOMAIN/privkey.pem /etc/ocserv/ssl/server-key.pem
            log_success "Let's Encrypt certificate obtained"

            # Setup auto-renewal (with the certbot command actually used above)
            setup_renewal_cron
        else
            log_warning "Let's Encrypt failed. Creating self-signed certificate..."
            create_self_signed_cert
        fi
    fi
}

create_self_signed_cert() {
    log_info "Generating self-signed certificate (valid for 10 years)..."
    
    openssl req -new -newkey rsa:4096 -days 3650 -nodes -x509 \
        -subj "/C=IR/ST=Tehran/L=Tehran/O=OCServ/CN=$DOMAIN" \
        -keyout /etc/ocserv/ssl/server-key.pem \
        -out /etc/ocserv/ssl/server-cert.pem \
        > /dev/null 2>&1
    
    chmod 600 /etc/ocserv/ssl/*.pem
    
    log_success "Self-signed certificate created"
    log_warning "Note: Clients will see a certificate warning (normal for self-signed)"
}

configure_ocserv() {
    log_info "Configuring OCServ with Iran-optimized settings..."
    
    # Backup original config
    if [[ -f /etc/ocserv/ocserv.conf ]]; then
        cp /etc/ocserv/ocserv.conf /etc/ocserv/ocserv.conf.backup.$(date +%Y%m%d)
    fi
    
    # Create optimized config for Iran
    cat > /etc/ocserv/ocserv.conf << EOF
# OCServ Configuration - Optimized for Iran
# Generated by OCServ Panel Installer

# Authentication
auth = "plain[passwd=/etc/ocserv/ocpasswd]"
tcp-port = ${OCSERV_PORT}
udp-port = ${OCSERV_PORT}

# Performance & Security
run-as-user = nobody
run-as-group = daemon
socket-file = /run/ocserv.socket
isolate-workers = false

# SSL Certificate
server-cert = /etc/ocserv/ssl/server-cert.pem
server-key = /etc/ocserv/ssl/server-key.pem

# Connection Limits
max-clients = 128
max-same-clients = 4

# Timeouts optimized for Iran filtering
keepalive = 32400
dpd = 90
mobile-dpd = 1800
switch-to-tcp-timeout = 25

# MTU optimization for better speed
try-mtu-discovery = true
mtu = 1400

# TLS optimization
tls-priorities = "PERFORMANCE:%SERVER_PRECEDENCE:%COMPAT:-VERS-SSL3.0:-VERS-TLS1.0"
auth-timeout = 240
idle-timeout = 1200
mobile-idle-timeout = 2400
min-reauth-time = 300
rekey-time = 172800
rekey-method = ssl

# Security
max-ban-score = 80
ban-reset-time = 1200
cookie-timeout = 300
deny-roaming = false

# System
use-occtl = true
pid-file = /run/ocserv.pid
server-stats-reset-time = 604800

# Network
device = vpns
predictable-ips = true
default-domain = ${DOMAIN}
ipv4-network = 192.168.100.0
ipv4-netmask = 255.255.255.0

# DNS - Best DNS for Iran
dns = 1.1.1.1
dns = 1.0.0.1
dns = 8.8.8.8
dns = 8.8.4.4

# Routing - Only filtered traffic goes through VPN
tunnel-all-dns = true
no-route = 192.168.0.0/255.255.0.0
no-route = 172.16.0.0/255.240.0.0
no-route = 10.0.0.0/255.0.0.0

# Iranian sites bypass VPN (faster access)
no-route = 2.144.0.0/255.254.0.0
no-route = 5.22.0.0/255.255.0.0
no-route = 5.23.0.0/255.255.0.0
no-route = 5.52.0.0/255.252.0.0
no-route = 5.56.0.0/255.248.0.0
no-route = 5.74.0.0/255.254.0.0
no-route = 5.106.0.0/255.255.0.0
no-route = 5.112.0.0/255.248.0.0
no-route = 5.120.0.0/255.248.0.0
no-route = 5.144.0.0/255.240.0.0
no-route = 5.160.0.0/255.224.0.0
no-route = 5.190.0.0/255.254.0.0
no-route = 5.198.0.0/255.254.0.0
no-route = 5.200.0.0/255.248.0.0
no-route = 31.2.0.0/255.254.0.0
no-route = 31.7.64.0/255.255.192.0
no-route = 31.14.0.0/255.254.0.0
no-route = 31.24.0.0/255.248.0.0
no-route = 31.40.0.0/255.248.0.0
no-route = 31.56.0.0/255.248.0.0
no-route = 31.130.0.0/255.254.0.0
no-route = 31.170.0.0/255.254.0.0
no-route = 31.193.192.0/255.255.192.0
no-route = 37.9.0.0/255.255.0.0
no-route = 37.32.0.0/255.224.0.0
no-route = 37.63.0.0/255.255.0.0
no-route = 37.75.0.0/255.255.0.0
no-route = 37.98.0.0/255.254.0.0
no-route = 37.114.0.0/255.254.0.0
no-route = 37.129.0.0/255.255.0.0
no-route = 37.143.0.0/255.255.0.0
no-route = 37.152.0.0/255.248.0.0
no-route = 37.191.0.0/255.255.0.0
no-route = 37.202.0.0/255.254.0.0
no-route = 37.228.0.0/255.252.0.0
no-route = 37.235.0.0/255.255.0.0

ping-leases = false

# Cisco compatibility for Iran
cisco-client-compat = true
dtls-legacy = true

# Compression (can help with speed)
compression = true
no-compress-limit = 64

# Output buffer for better performance
output-buffer = 32768

# Speed optimizations
server-drain-ms = 0
use-dbus = no

# Custom Hooks (Firewall / Blocking)
connect-script = ${PANEL_DIR}/scripts/on_connect.py
disconnect-script = ${PANEL_DIR}/scripts/on_disconnect.py
EOF

    # Create password file
    touch /etc/ocserv/ocpasswd
    chmod 600 /etc/ocserv/ocpasswd
    
    # Create blocked IPs file (read by the panel's quota service)
    touch /etc/ocserv/blocked_ips.txt
    chmod 644 /etc/ocserv/blocked_ips.txt
    
    log_success "OCServ configured with Iran-optimized settings"
}

backup_panel_data() {
    # Back up the existing database and .env (if any) before wiping PANEL_DIR.
    # Keeps only the 3 most recent backups; older ones are deleted.
    local db_file="$PANEL_DIR/panel/data/panel.db"
    local env_file="$PANEL_DIR/panel/.env"

    if [[ ! -f "$db_file" && ! -f "$env_file" ]]; then
        return 0
    fi

    local backup_dir="/root/ocserv-panel-backup-$(date +%Y%m%d-%H%M%S)"
    mkdir -p "$backup_dir"
    [[ -f "$db_file" ]] && cp -p "$db_file" "$backup_dir/panel.db"
    [[ -f "$env_file" ]] && cp -p "$env_file" "$backup_dir/.env"
    chmod 700 "$backup_dir"
    chmod 600 "$backup_dir"/* 2>/dev/null || true
    log_success "Existing panel data backed up to $backup_dir"

    # Keep only the 3 most recent backups
    ls -dt /root/ocserv-panel-backup-*/ 2>/dev/null | tail -n +4 | xargs -r rm -rf
}

setup_panel() {
    log_info "Installing OCServ Panel..."
    
    # Clean existing installation if exists (back up data first)
    if [[ -d "$PANEL_DIR" ]]; then
        backup_panel_data
        rm -rf $PANEL_DIR
    fi
    
    # Create panel directory
    mkdir -p $PANEL_DIR
    cd $PANEL_DIR
    
    # Clone from GitHub
    git clone --depth 1 https://github.com/Ghost-falcon00/ocserv-panel.git .
    
    # Create virtual environment
    python3 -m venv venv
    source venv/bin/activate
    
    # Install Python dependencies
    pip install -q --upgrade pip
    pip install -q -r panel/requirements.txt
    
    # Create .env file with settings
    cat > panel/.env << EOF
SECRET_KEY=$(generate_random_string 32)
PANEL_PORT=${PANEL_PORT}
PANEL_URL_PATH=${PANEL_URL_PATH}
ADMIN_USER=${ADMIN_USER}
DOMAIN=${DOMAIN}
EOF
    chmod 600 panel/.env
    
    # Create data directory
    mkdir -p panel/data
    
    # Create logs directory
    mkdir -p panel/logs
    chmod 755 panel/logs
    
    log_success "Panel installed"
}

create_admin_user() {
    log_info "Creating admin user..."
    
    cd $PANEL_DIR
    source venv/bin/activate
    
    # Create Python script to add admin.
    # Credentials are passed via the environment (not interpolated into the
    # Python source) so special characters in the password cannot break out
    # of the string literal or inject code. The quoted heredoc ('EOF')
    # additionally prevents any shell expansion inside the script.
    ADMIN_USER="$ADMIN_USER" ADMIN_PASS="$ADMIN_PASS" python3 << 'EOF'
import asyncio
import os
import sys
sys.path.insert(0, 'panel')

from models.database import init_db, async_session
from models.admin import Admin

async def create_admin():
    await init_db()
    async with async_session() as session:
        admin = Admin(
            username=os.environ["ADMIN_USER"],
            password_hash=Admin.hash_password(os.environ["ADMIN_PASS"]),
            is_superadmin=True
        )
        session.add(admin)
        await session.commit()

asyncio.run(create_admin())
EOF

    log_success "Admin user created"
}

create_systemd_service() {
    log_info "Creating systemd service..."
    
    cat > /etc/systemd/system/ocserv-panel.service << EOF
[Unit]
Description=OCServ Management Panel
After=network.target ocserv.service

[Service]
Type=simple
User=root
WorkingDirectory=${PANEL_DIR}/panel
Environment="PATH=${PANEL_DIR}/venv/bin:\$PATH"
ExecStart=${PANEL_DIR}/venv/bin/uvicorn app:app --host 0.0.0.0 --port ${PANEL_PORT} --workers 1 --ssl-keyfile /etc/ocserv/ssl/server-key.pem --ssl-certfile /etc/ocserv/ssl/server-cert.pem
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

    # NOTE: the port is computed arithmetically ($((53000 + %i)), systemd
    # expands %i before the shell sees it) to match DNSMASQ_BASE_PORT +
    # group.id in firewall_service.py — string concatenation (--port=5300%i)
    # gives 530010 for group id 10, which is > 65535 and dnsmasq fails
    # to start.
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
    systemctl enable ocserv-panel
    
    log_success "Systemd services created"
}

optimize_vps_network() {
    log_info "Optimizing VPS network for maximum performance..."
    
    # ═══════════════════════════════════════════════════════════
    # TCP BBR + Advanced Network Optimization
    # ═══════════════════════════════════════════════════════════
    
    cat > /etc/sysctl.d/99-ocserv-optimized.conf << 'EOF'
# ╔═══════════════════════════════════════════════════════════╗
# ║      OCServ Panel - VPS Network Optimization              ║
# ║      بهینه‌سازی شبکه برای حداکثر سرعت و پایداری            ║
# ╚═══════════════════════════════════════════════════════════╝

# ═══════════════════════════════════════════════════════════
# IP Forwarding - ضروری برای VPN
# ═══════════════════════════════════════════════════════════
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1

# ═══════════════════════════════════════════════════════════
# TCP BBR Congestion Control - بهترین الگوریتم برای سرعت
# ═══════════════════════════════════════════════════════════
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr

# ═══════════════════════════════════════════════════════════
# TCP Buffer Optimization - افزایش سرعت انتقال
# ═══════════════════════════════════════════════════════════
# افزایش بافر دریافت
net.core.rmem_default = 1048576
net.core.rmem_max = 67108864
net.ipv4.tcp_rmem = 4096 1048576 67108864

# افزایش بافر ارسال
net.core.wmem_default = 1048576
net.core.wmem_max = 67108864
net.ipv4.tcp_wmem = 4096 1048576 67108864

# کاهش latency - مهم برای سرعت
net.ipv4.tcp_notsent_lowat = 16384

# بافر عمومی
net.core.optmem_max = 65535
net.core.netdev_max_backlog = 65536

# ═══════════════════════════════════════════════════════════
# TCP Performance Tuning - بهینه‌سازی عملکرد TCP
# ═══════════════════════════════════════════════════════════
# فعال کردن TCP Fast Open - اتصال سریع‌تر
net.ipv4.tcp_fastopen = 3

# Window Scaling - پنجره بزرگ‌تر = سرعت بیشتر
net.ipv4.tcp_window_scaling = 1

# افزایش محدودیت اتصالات
net.ipv4.tcp_max_syn_backlog = 65536
net.core.somaxconn = 65535

# کاهش زمان انتظار اتصالات
net.ipv4.tcp_fin_timeout = 15
net.ipv4.tcp_tw_reuse = 1

# Keepalive بهینه
net.ipv4.tcp_keepalive_time = 600
net.ipv4.tcp_keepalive_intvl = 60
net.ipv4.tcp_keepalive_probes = 5

# غیرفعال کردن Timestamps (کاهش فیلترینگ)
net.ipv4.tcp_timestamps = 0

# غیرفعال کردن SACK (برخی فیلترها ازش استفاده میکنن)
net.ipv4.tcp_sack = 0

# MTU Probing - کشف بهترین MTU
net.ipv4.tcp_mtu_probing = 1

# ═══════════════════════════════════════════════════════════
# Anti-Filtering Settings - ضد فیلترینگ
# ═══════════════════════════════════════════════════════════
# غیرفعال کردن ECN (فیلترها ازش استفاده میکنن)
net.ipv4.tcp_ecn = 0

# افزایش تنوع پورت منبع
net.ipv4.ip_local_port_range = 1024 65535

# ═══════════════════════════════════════════════════════════
# Security Hardening - امنیت
# ═══════════════════════════════════════════════════════════
# محافظت در برابر SYN Flood
net.ipv4.tcp_syncookies = 1
net.ipv4.tcp_max_orphans = 65536

# جلوگیری از IP Spoofing
net.ipv4.conf.all.rp_filter = 1
net.ipv4.conf.default.rp_filter = 1

# غیرفعال کردن ICMP Redirect (امنیت بالاتر)
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.default.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv4.conf.default.send_redirects = 0

# ═══════════════════════════════════════════════════════════
# Memory Optimization - بهینه‌سازی حافظه
# ═══════════════════════════════════════════════════════════
net.ipv4.tcp_mem = 786432 1048576 1572864
net.ipv4.udp_mem = 786432 1048576 1572864

# ═══════════════════════════════════════════════════════════
# Connection Tracking - برای NAT بهتر
# ═══════════════════════════════════════════════════════════
net.netfilter.nf_conntrack_max = 1048576
net.nf_conntrack_max = 1048576

# VFS Cache
vm.swappiness = 10
vm.dirty_ratio = 60
vm.dirty_background_ratio = 5
EOF

    # اعمال تنظیمات
    sysctl -p /etc/sysctl.d/99-ocserv-optimized.conf > /dev/null 2>&1 || true
    
    log_success "VPS network optimized with BBR + advanced settings"
}

setup_firewall() {
    log_info "Configuring firewall (safe mode - won't break existing rules)..."
    
    # Get default interface
    DEFAULT_IF=$(ip route | grep default | awk '{print $5}' | head -1)
    
    if [[ -z "$DEFAULT_IF" ]]; then
        log_warning "Could not detect default interface, skipping firewall config"
        return
    fi
    
    # ═══════════════════════════════════════════════════════════
    # SAFE MODE: Only ADD rules, never DELETE or FLUSH
    # This prevents breaking SSH or other services
    # ═══════════════════════════════════════════════════════════
    
    # Check if MASQUERADE rule already exists before adding
    if ! iptables -t nat -C POSTROUTING -o $DEFAULT_IF -j MASQUERADE 2>/dev/null; then
        iptables -t nat -A POSTROUTING -o $DEFAULT_IF -j MASQUERADE
        log_info "Added NAT MASQUERADE rule"
    fi
    
    # Check if forwarding rules exist before adding
    if ! iptables -C FORWARD -m state --state RELATED,ESTABLISHED -j ACCEPT 2>/dev/null; then
        iptables -A FORWARD -m state --state RELATED,ESTABLISHED -j ACCEPT
    fi
    
    if ! iptables -C FORWARD -s 192.168.100.0/24 -j ACCEPT 2>/dev/null; then
        iptables -A FORWARD -s 192.168.100.0/24 -j ACCEPT
    fi
    
    # MSS Clamping (guarded like the other rules: re-running the
    # installer must not append a duplicate on every reinstall)
    if ! iptables -t mangle -C FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null; then
        iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null || true
    fi
    
    # Save iptables rules (non-interactive)
    if command -v netfilter-persistent &> /dev/null; then
        netfilter-persistent save > /dev/null 2>&1 || true
    else
        # Pre-configure answers for iptables-persistent
        echo iptables-persistent iptables-persistent/autosave_v4 boolean true | debconf-set-selections 2>/dev/null || true
        echo iptables-persistent iptables-persistent/autosave_v6 boolean true | debconf-set-selections 2>/dev/null || true
        DEBIAN_FRONTEND=noninteractive apt-get install -y iptables-persistent > /dev/null 2>&1 || true
        netfilter-persistent save > /dev/null 2>&1 || true
    fi
    
    # ═══════════════════════════════════════════════════════════
    # UFW: Only add ALLOW rules, never disable or reset
    # ═══════════════════════════════════════════════════════════
    if command -v ufw &> /dev/null; then
        # Make sure SSH is always allowed first! The host's sshd may
        # listen on a non-standard port (e.g. 9011): detect it from the
        # running sshd config, falling back to 22.
        SSH_PORT=$(sshd -T 2>/dev/null | awk '/^port /{print $2; exit}')
        SSH_PORT=${SSH_PORT:-22}
        ufw allow ${SSH_PORT}/tcp > /dev/null 2>&1 || true
        ufw allow ssh > /dev/null 2>&1 || true

        # Then allow our ports
        ufw allow ${OCSERV_PORT}/tcp > /dev/null 2>&1 || true
        ufw allow ${OCSERV_PORT}/udp > /dev/null 2>&1 || true
        ufw allow ${PANEL_PORT}/tcp > /dev/null 2>&1 || true

        log_info "UFW rules added (SSH ${SSH_PORT}: allowed, VPN: ${OCSERV_PORT}, Panel: ${PANEL_PORT})"
    fi
    
    log_success "Firewall configured (safe mode - existing rules preserved)"
}

start_services() {
    log_info "Starting services..."
    
    systemctl restart ocserv
    systemctl start ocserv-panel
    
    sleep 3
    
    if systemctl is-active --quiet ocserv; then
        log_success "OCServ is running"
    else
        log_error "OCServ failed to start"
        journalctl -u ocserv -n 10 --no-pager
    fi
    
    if systemctl is-active --quiet ocserv-panel; then
        log_success "OCServ Panel is running"
    else
        log_error "OCServ Panel failed to start"
        journalctl -u ocserv-panel -n 10 --no-pager
    fi
}

save_install_info() {
    # Save installation info for reference
    cat > /root/.ocserv-panel-info << EOF
Domain: ${DOMAIN}
Panel URL: https://${DOMAIN}:${PANEL_PORT}
Panel Secret Path: /${PANEL_URL_PATH}
Full Panel URL: https://${DOMAIN}:${PANEL_PORT}/${PANEL_URL_PATH}
Admin Username: ${ADMIN_USER}
VPN Port: ${OCSERV_PORT}
Installed: $(date)
EOF
    chmod 600 /root/.ocserv-panel-info
}

print_info() {
    echo ""
    echo -e "${GREEN}╔═══════════════════════════════════════════════════════════╗${NC}"
    echo -e "${GREEN}║        🎉 Installation Completed Successfully! 🎉         ║${NC}"
    echo -e "${GREEN}╚═══════════════════════════════════════════════════════════╝${NC}"
    echo ""
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${CYAN}                      🌐 Panel Access                        ${NC}"
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo ""
    echo -e "  ${YELLOW}Panel URL:${NC}"
    echo -e "  ${GREEN}https://${DOMAIN}:${PANEL_PORT}${NC}"
    echo ""
    echo -e "  ${YELLOW}Admin Username:${NC} ${GREEN}${ADMIN_USER}${NC}"
    echo -e "  ${YELLOW}Admin Password:${NC} ${GREEN}[your password]${NC}"
    echo ""
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${CYAN}                      🔐 VPN Server                         ${NC}"
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo ""
    echo -e "  ${YELLOW}Server:${NC} ${GREEN}${DOMAIN}${NC}"
    echo -e "  ${YELLOW}Port:${NC}   ${GREEN}${OCSERV_PORT}${NC}"
    echo ""
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${CYAN}                      📋 Commands                           ${NC}"
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo ""
    echo -e "  ${YELLOW}Panel Logs:${NC}    journalctl -u ocserv-panel -f"
    echo -e "  ${YELLOW}OCServ Logs:${NC}   journalctl -u ocserv -f"
    echo -e "  ${YELLOW}Restart Panel:${NC} systemctl restart ocserv-panel"
    echo -e "  ${YELLOW}Restart VPN:${NC}   systemctl restart ocserv"
    echo ""
    echo -e "  ${YELLOW}Install Info:${NC}  cat /root/.ocserv-panel-info"
    echo ""
    echo -e "${GREEN}═══════════════════════════════════════════════════════════${NC}"
    echo ""
}

# ============================== Main flow ==============================
# Order of steps is intentional; keep it.
main() {
    print_banner
    check_root
    check_os
    get_public_ip
    get_user_input
    
    echo ""
    log_info "Starting installation..."
    echo ""
    
    install_dependencies
    setup_ssl
    configure_ocserv
    setup_panel
    create_admin_user
    create_systemd_service
    optimize_vps_network
    setup_firewall
    start_services
    save_install_info
    print_info
}

# Uninstall function
uninstall() {
    log_warning "Uninstalling OCServ Panel..."
    
    systemctl stop ocserv-panel 2>/dev/null || true
    systemctl disable ocserv-panel 2>/dev/null || true
    rm -f /etc/systemd/system/ocserv-panel.service
    systemctl daemon-reload
    
    backup_panel_data
    rm -rf $PANEL_DIR
    rm -f /root/.ocserv-panel-info
    
    log_success "OCServ Panel uninstalled"
    log_info "OCServ VPN service was kept intact"
}

# Parse arguments
case "${1:-}" in
    uninstall)
        uninstall
        ;;
    *)
        main
        ;;
esac
