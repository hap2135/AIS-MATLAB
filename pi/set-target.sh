#!/bin/bash
# Switch where ais-uplink sends its batches. The spool and seq numbers are kept: whatever is not
# yet acknowledged goes to the new target, oldest first.
#   sudo ./set-target.sh https https://SERVICE.run.app/ingest   # then paste the ingest key, Enter
#   sudo ./set-target.sh tcp                                    # back to the PC (SSH tunnel, port 5000)
# The choice lives in /etc/ais-uplink/target.json (+ ingest-key); setup.sh leaves both alone.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run with sudo" >&2; exit 1; }
DIR=/etc/ais-uplink
case "${1:-}" in
https)
    URL="${2:?usage: set-target.sh https https://host/ingest}"
    [[ "$URL" =~ ^https://[^/@?#]+/.*ingest$ ]] || { echo "expected https://host/.../ingest" >&2; exit 1; }
    if [ -t 0 ]; then read -r -s -p "Ingest key (INGEST_API_KEY): " KEY; echo; else read -r KEY; fi
    [ -n "$KEY" ] || { echo "empty key" >&2; exit 1; }
    umask 027
    printf '%s\n' "$KEY" > "$DIR/ingest-key"
    chown root:aisuplink "$DIR/ingest-key"; chmod 0640 "$DIR/ingest-key"
    printf '{"type": "https", "url": "%s", "timeout": 15, "tokenFile": "%s/ingest-key"}\n' "$URL" "$DIR" > "$DIR/target.json"
    chmod 0644 "$DIR/target.json"
    ;;
tcp)
    rm -f "$DIR/target.json"
    ;;
*)
    echo "usage: set-target.sh https URL | tcp" >&2; exit 1 ;;
esac
systemctl restart ais-uplink
sleep 2
journalctl -u ais-uplink -n 1 --no-pager -o cat
