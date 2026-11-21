#!/bin/bash
# Install or update the AIS station on the Pi. Idempotent; run from a copy of the repo's pi/ folder:
#   sudo ./setup.sh
# Installs the pinned AIS-catcher .deb (held), the service users, configs, systemd units, the polkit
# rule that lets ais-uplink restart AIS-catcher, and an sshd keep-alive for the PC's reverse tunnel.
# The token in /etc/ais-uplink/token is created once and never overwritten.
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
if [ ! -s /etc/ais-uplink/token ]; then
    python3 -c 'import secrets; print(secrets.token_hex(24))' > /etc/ais-uplink/token
    echo "   new token created"
fi
chown root:aisuplink /etc/ais-uplink/token
chmod 0640 /etc/ais-uplink/token
install -m 0644 systemd/ais-catcher.service systemd/ais-uplink.service /etc/systemd/system/
install -d -m 0755 /etc/polkit-1/rules.d
install -m 0644 etc/50-ais-uplink.rules /etc/polkit-1/rules.d/50-ais-uplink.rules
install -m 0644 etc/sshd-ais-tunnel.conf /etc/ssh/sshd_config.d/50-ais-tunnel.conf
sshd -t && systemctl reload ssh

echo "== services"
systemctl daemon-reload
systemctl enable ais-catcher.service ais-uplink.service
systemctl restart ais-catcher.service ais-uplink.service
sleep 3
systemctl --no-pager --lines=0 status ais-catcher.service ais-uplink.service | grep -E "●|Active:"
echo "done. Token for the PC: sudo cat /etc/ais-uplink/token"
