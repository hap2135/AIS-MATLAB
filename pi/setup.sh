#!/bin/bash
# Install or update the AIS station on the Pi. Idempotent; run from a copy of the repo's pi/ folder:
#   sudo ./setup.sh
# Installs the pinned AIS-catcher .deb (held), the service users, configs, systemd units, the polkit
# rule that lets ais-uplink restart AIS-catcher, and a pinned Python venv for ais-uplink (HTTPS to
# Cloud Run). Secrets are never installed from the repo: /etc/ais-uplink/token (INGEST_API_KEY) and
# /etc/ais-auth/* (workload identity federation) are put on the Pi by hand; setup only fixes their
# permissions and reports what is missing.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }

echo "== AIS-catcher (pinned)"
(cd aiscatcher && sha256sum -c SHA256SUMS)
DEB=$(readlink -f aiscatcher/ais-catcher_*_trixie_arm64.deb)
WANT=$(dpkg-deb -f "$DEB" Version)
HAVE=$(dpkg-query -W -f='${Version}' ais-catcher 2>/dev/null || true)
if [ "$HAVE" != "$WANT" ]; then
    apt-mark unhold ais-catcher >/dev/null 2>&1 || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q --allow-downgrades "$DEB"
fi
apt-mark hold ais-catcher >/dev/null
# The .deb ships no service of its own; make sure the installer script's one is not around.
if systemctl list-unit-files aiscatcher.service >/dev/null 2>&1 && systemctl is-enabled aiscatcher.service >/dev/null 2>&1; then
    systemctl disable --now aiscatcher.service
fi

echo "== users"
id aiscatcher >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin aiscatcher
usermod -aG plugdev aiscatcher
id aisuplink >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin aisuplink

echo "== files"
install -d -m 0755 /etc/AIS-catcher /opt/ais-uplink /etc/ais-uplink
install -m 0644 aiscatcher/config.json /etc/AIS-catcher/config.json
install -m 0755 uplink/ais_uplink.py /opt/ais-uplink/ais_uplink.py
install -m 0644 etc/uplink-config.json /etc/ais-uplink/config.json
install -m 0644 etc/uplink.env /etc/ais-uplink/uplink.env
install -m 0644 systemd/ais-catcher.service systemd/ais-uplink.service /etc/systemd/system/
install -d -m 0755 /etc/polkit-1/rules.d
install -m 0644 etc/50-ais-uplink.rules /etc/polkit-1/rules.d/50-ais-uplink.rules

echo "== python venv (pinned)"
VENV=/opt/ais-uplink/venv
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
if ! cmp -s uplink/requirements.txt "$VENV/requirements.txt"; then
    "$VENV/bin/pip" install -q --disable-pip-version-check -r uplink/requirements.txt
    install -m 0644 uplink/requirements.txt "$VENV/requirements.txt"
fi
"$VENV/bin/python" -c "import google.auth, requests, OpenSSL, cryptography; print('   google-auth', google.auth.__version__)"

echo "== remove the old TCP link to the PC"
rm -f /etc/ais-uplink/target.json /etc/ais-uplink/ingest-key
if [ -f /etc/ssh/sshd_config.d/50-ais-tunnel.conf ]; then
    rm -f /etc/ssh/sshd_config.d/50-ais-tunnel.conf
    sshd -t && systemctl reload ssh
fi

echo "== secrets (never in git)"
MISSING=0
if [ -s /etc/ais-uplink/token ]; then
    chown root:aisuplink /etc/ais-uplink/token; chmod 0640 /etc/ais-uplink/token
else
    echo "   MISSING /etc/ais-uplink/token: put the ingest service's INGEST_API_KEY there"; MISSING=1
fi
if [ -d /etc/ais-auth ]; then
    chown -R root:aisuplink /etc/ais-auth
    find /etc/ais-auth -type d -exec chmod 0750 {} +
    find /etc/ais-auth -type f -exec chmod 0640 {} +
fi
for f in /etc/ais-auth/wif-direct.json /etc/ais-auth/certificate_config.json /etc/ais-auth/pi.crt /etc/ais-auth/pi.key; do
    [ -s "$f" ] || { echo "   MISSING $f (workload identity federation, from the GCP project owner)"; MISSING=1; }
done
if [ -s /etc/ais-auth/pi.crt ]; then
    openssl x509 \
        -in /etc/ais-auth/pi.crt \
        -noout -dates | sed 's/^/   pi.crt /'
    openssl x509 -in /etc/ais-auth/pi.crt -noout -checkend $((30 * 86400)) >/dev/null \
        || echo "   WARNING: pi.crt expires within 30 days: renew it (new CSR from the same key)"
fi

echo "== services"
systemctl daemon-reload
systemctl enable ais-catcher.service ais-uplink.service
systemctl restart ais-catcher.service ais-uplink.service
sleep 3
systemctl --no-pager --lines=0 status ais-catcher.service ais-uplink.service | grep -E "●|Active:"
if [ "$MISSING" -eq 1 ]; then
    echo "done, but secrets are missing: AIS is received and spooled, nothing is published yet."
else
    echo "done. Watch publishing: journalctl -u ais-uplink -f"
fi
