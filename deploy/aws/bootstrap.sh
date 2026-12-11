#!/bin/bash
# One-server AWS demo: OrderRestro (the till) + the Xero connector, both on HTTPS.
#
# Paste this whole file into "User data" when launching an Ubuntu 24.04 EC2
# instance (see README.md next to it). It runs once, as root, on first boot and
# takes about 15 minutes (most of it building the OrderRestro images).
# It is safe to run again by hand:  sudo bash /opt/poc/bootstrap.sh
#
# Progress:      sudo tail -f /var/log/poc-bootstrap.log
# Logins/URLs:   sudo cat /root/poc-credentials.txt
set -euo pipefail

# ---- Optional settings (edit before pasting) --------------------------------
# Leave DOMAIN empty to get free hostnames from sslip.io based on the server's
# IP (pos-1-2-3-4.sslip.io). If you own a domain, put e.g. "demo.example.com"
# and point pos.demo.example.com and xero.demo.example.com at the server's IP.
DOMAIN=""
OWNER_EMAIL="owner@demo.local"
POS_REPO="https://github.com/Harry-Kwesi/orderrestro.git"
POS_BRANCH="poc/xero-accounting-feed"
CONNECTOR_REPO="https://github.com/Harry-Kwesi/micros-xero-poc.git"
CONNECTOR_BRANCH="main"
# -----------------------------------------------------------------------------

POC=/opt/poc
STATE=$POC/state
CREDS=/root/poc-credentials.txt
mkdir -p "$POC" "$STATE"
exec > >(tee -a /var/log/poc-bootstrap.log) 2>&1
echo "=== bootstrap started $(date -u) ==="

# Keep a copy of this script so it can be re-run.
# (When piped in with "curl ... | bash" there is no file to copy, so fetch it.)
if [ -f "$0" ]; then
  [ "$(readlink -f "$0")" = "$POC/bootstrap.sh" ] || cp "$0" "$POC/bootstrap.sh"
else
  curl -fsSL https://raw.githubusercontent.com/Harry-Kwesi/micros-xero-poc/main/deploy/aws/bootstrap.sh -o "$POC/bootstrap.sh" || true
fi

rand() { openssl rand -hex "${1:-24}"; }
# Secrets are created once and reused on re-runs.
secret() { local f="$STATE/$1"; [ -s "$f" ] || rand "${2:-24}" > "$f"; chmod 600 "$f"; cat "$f"; }

# ---- Disk space ---------------------------------------------------------------
FREE_GB=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
if [ "${FREE_GB:-0}" -lt 12 ]; then
  echo "Only ${FREE_GB}G free on /. The build needs about 12G: give the instance a 30 GiB disk"
  echo "(EC2 > Volumes > Modify volume), then run: sudo growpart /dev/nvme0n1 1 && sudo resize2fs /dev/nvme0n1p1"
  exit 1
fi

MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "${MEM_MB:-0}" -lt 3000 ]; then
  echo "This server has ${MEM_MB} MB of memory; building the till needs about 4 GB."
  echo "Stop the instance, change its type to t3.medium (Actions > Instance settings > Change instance type), start it and run this again."
  exit 1
fi

# ---- Packages ---------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
# Mirrors sometimes answer 503 for a moment; retry instead of giving up.
echo 'Acquire::Retries "10";' > /etc/apt/apt.conf.d/80-retries
# Install only what is needed; if the AWS mirror keeps failing, switch to
# Ubuntu's main server and try again.
apt_install() {
  apt-get install -y --no-install-recommends "$@" && return 0
  echo "AWS Ubuntu mirror failed; switching to archive.ubuntu.com"
  sed -i -E 's#http://[a-z0-9-]+\.ec2\.archive\.ubuntu\.com#http://archive.ubuntu.com#g' \
    /etc/apt/sources.list.d/ubuntu.sources /etc/apt/sources.list 2>/dev/null || true
  apt-get update -y
  apt-get install -y --no-install-recommends "$@"
}
if ! command -v docker >/dev/null || ! command -v caddy >/dev/null; then
  apt-get update -y
  apt_install ca-certificates curl git python3 jq debian-keyring debian-archive-keyring apt-transport-https gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" > /etc/apt/sources.list.d/docker.list
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y
  apt_install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin caddy
fi

# The Next.js build wants more memory than a small instance has.
if ! swapon --show | grep -q /swapfile; then
  rm -f /swapfile
  if fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile; then
    grep -q /swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  else
    rm -f /swapfile; echo "Could not create swap; continuing without it"
  fi
fi
mkdir -p /dev/bus/usb   # the compose file mounts this for USB printers; EC2 has none

# ---- Hostnames ----------------------------------------------------------------
TOKEN=$(curl -s -X PUT http://169.254.169.254/latest/api/token -H "X-aws-ec2-metadata-token-ttl-seconds: 300" || true)
PUBLIC_IP=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/public-ipv4 || true)
[ -n "$PUBLIC_IP" ] || PUBLIC_IP=$(curl -s https://checkip.amazonaws.com)
if [ -n "$DOMAIN" ]; then
  POS_HOST="pos.$DOMAIN"; XERO_HOST="xero.$DOMAIN"
else
  DASHED=${PUBLIC_IP//./-}
  POS_HOST="pos-$DASHED.sslip.io"; XERO_HOST="xero-$DASHED.sslip.io"
fi
echo "POS: https://$POS_HOST   Connector: https://$XERO_HOST"

# ---- Code -----------------------------------------------------------------------
fetch() { # repo branch dir
  if [ -d "$3/.git" ]; then git -C "$3" fetch -q origin "$2" && git -C "$3" checkout -q -B "$2" "origin/$2"
  else git clone -q --branch "$2" "$1" "$3"; fi
}
fetch "$POS_REPO" "$POS_BRANCH" "$POC/orderrestro"
fetch "$CONNECTOR_REPO" "$CONNECTOR_BRANCH" "$POC/micros-xero-poc"

# ---- OrderRestro ------------------------------------------------------------
SETUP_TOKEN=$(secret setup-token)
OWNER_PASSWORD=$(secret owner-password 9)   # 18 hex chars
cat > "$POC/orderrestro/.env" <<EOF
POSTGRES_PASSWORD=$(secret pg-password)
JWT_SECRET=$(secret jwt-secret 32)
SETUP_TOKEN=$SETUP_TOKEN
FRONTEND_ORIGIN=https://$POS_HOST
COOKIE_SECURE=true
# Only Caddy may reach the till; it is not published on the server's public IP.
HOST_PORT=127.0.0.1:1995
# Caddy -> web container -> backend
TRUST_PROXY=2
UPDATER_TOKEN=$(secret updater-token)
EOF
chmod 600 "$POC/orderrestro/.env"

cd "$POC/orderrestro"
# Not the "updater" service: its "Update now" would swap this build for the
# upstream image, which does not have the accounting feed.
# Build one image at a time (both at once overloads a small server and pnpm
# times out), and retry a failed build once: most failures are network blips.
for svc in backend web; do
  docker compose build "$svc" || { echo "Build of $svc failed; retrying once"; sleep 20; docker compose build "$svc"; }
done
docker compose up -d postgres backend web

echo "Waiting for OrderRestro..."
for i in $(seq 1 90); do
  curl -sf http://127.0.0.1:1995/api/v1/auth/setup-status >/dev/null 2>&1 && break
  sleep 5
done

if [ ! -f "$STATE/registered" ]; then
  BODY=$(jq -n --arg email "$OWNER_EMAIL" --arg pw "$OWNER_PASSWORD" --arg tok "$SETUP_TOKEN" '{
    email:$email, password:$pw, setupToken:$tok, ownerName:"Demo Owner",
    restaurantName:"Sample Dining Group", branchName:"Tanjong Pagar",
    regionalSettings:{country:"SG", currency:"SGD", timezone:"Asia/Singapore",
                      taxRegime:"CUSTOM", taxMode:"EXCLUSIVE", taxLabel:"GST"}}')
  for i in $(seq 1 30); do
    CODE=$(curl -s -o /tmp/register.out -w '%{http_code}' -X POST http://127.0.0.1:1995/api/v1/auth/register \
           -H 'Content-Type: application/json' -d "$BODY" || true)
    case "$CODE" in 200|201) touch "$STATE/registered"; break;; esac
    echo "register attempt $i: HTTP $CODE $(head -c 300 /tmp/register.out)"; sleep 10
  done
  [ -f "$STATE/registered" ] || { echo "Could not create the owner account"; exit 1; }
fi

if [ ! -s "$STATE/api-key" ]; then
  # Two Singapore outlets, an SG menu with 9% GST and a day of paid bills; prints an API key.
  docker exec -i -w /repo/apps/backend -e PORT=4000 -e POC_EMAIL="$OWNER_EMAIL" -e POC_PASSWORD="$OWNER_PASSWORD" \
    nodedr-restaurant-backend node --input-type=module - < "$POC/orderrestro/scripts/poc/setup-singapore.mjs" \
    | tee /tmp/setup-singapore.out
  grep -o 'ordr_staff_[A-Za-z0-9_-]*' /tmp/setup-singapore.out | tail -1 > "$STATE/api-key"
  rm -f /tmp/setup-singapore.out
  chmod 600 "$STATE/api-key"
  [ -s "$STATE/api-key" ] || { echo "Setup script did not print an API key"; exit 1; }
fi

# ---- Connector ----------------------------------------------------------------
ENVF=/etc/micros-xero-poc.env
if [ ! -f "$ENVF" ]; then
  cat > "$ENVF" <<EOF
ORDERRESTRO_URL=http://127.0.0.1:1995
ORDERRESTRO_API_KEY=$(cat "$STATE/api-key")
# To post to a real Xero company: create a "Web app" at developer.xero.com with
# redirect URI https://$XERO_HOST/xero/callback, fill in its ID and secret, set
# XERO_LIVE=1, run: sudo systemctl restart micros-xero-poc
# then click "Connect to Xero" on the connector page.
XERO_CLIENT_ID=
XERO_CLIENT_SECRET=
XERO_REDIRECT_URI=https://$XERO_HOST/xero/callback
XERO_LIVE=0
EOF
  chmod 600 "$ENVF"
fi
id poc >/dev/null 2>&1 || useradd --system --home "$POC" --shell /usr/sbin/nologin poc
mkdir -p "$POC/micros-xero-poc/out" && chown -R poc:poc "$POC/micros-xero-poc"
cat > /etc/systemd/system/micros-xero-poc.service <<EOF
[Unit]
Description=Xero connector POC
After=network-online.target docker.service

[Service]
User=poc
WorkingDirectory=$POC/micros-xero-poc
EnvironmentFile=$ENVF
# XERO_LIVE=1 in the env file switches from dry run to real posting.
ExecStart=/usr/bin/python3 -m poc.server --host 127.0.0.1 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable micros-xero-poc
systemctl restart micros-xero-poc

# ---- HTTPS (Caddy gets the certificates) ----------------------------------------
CONNECTOR_USER=demo
CONNECTOR_PASSWORD=$(secret connector-password 9)
HASH=$(caddy hash-password --plaintext "$CONNECTOR_PASSWORD")
cat > /etc/caddy/Caddyfile <<EOF
$POS_HOST {
	encode gzip
	reverse_proxy 127.0.0.1:1995
}

# The connector has no login of its own, so it sits behind a password.
$XERO_HOST {
	encode gzip
	basic_auth {
		$CONNECTOR_USER $HASH
	}
	redir / /connector
	reverse_proxy 127.0.0.1:8000
}
EOF
systemctl reload caddy || systemctl restart caddy

# ---- Done -------------------------------------------------------------------------
cat > "$CREDS" <<EOF
Till (OrderRestro)    https://$POS_HOST
  login               $OWNER_EMAIL / $OWNER_PASSWORD

Xero connector        https://$XERO_HOST
  login               $CONNECTOR_USER / $CONNECTOR_PASSWORD

Connector settings    /etc/micros-xero-poc.env  (Xero keys go here)
Re-run setup          sudo bash $POC/bootstrap.sh
EOF
chmod 600 "$CREDS"
echo "=== bootstrap finished $(date -u) ==="
cat "$CREDS"
