# Pi AIS station (`ferrydot`)

The Pi receives AIS around the clock and publishes every message, with acknowledgements, to the
ingest service on Google Cloud Run ([irtlab/ais_retriever](https://github.com/irtlab/ais_retriever):
FastAPI + Firestore). The dashboard is [irtlab/ais_retriever_ui](https://github.com/irtlab/ais_retriever_ui).
Design: `docs/superpowers/specs/2026-11-21-pi-ais-station-design.md`.

```
RTL-SDR -> AIS-catcher --JSON NMEA, UDP 127.0.0.1:10110--> ais-uplink -> SQLite spool -> HTTPS POST /ingest
           (systemd)                                       (systemd)     /var/lib/...     Cloud Run (private)
```

- **AIS-catcher** v0.71-3830, from the `.deb` in `aiscatcher/` (SHA256 checked, `apt-mark hold`).
  Config `aiscatcher/config.json`: dongle serial 35894960, tuner 32.8 dB, RTL AGC off, 1536 kS/s,
  default decoder model, JSON NMEA to UDP 127.0.0.1:10110 only. No web server, no community sharing.
- **ais-uplink** (`uplink/ais_uplink.py` v1.1.0-https-wif, by a friend from our v1.0.0): stores
  each message in a SQLite spool (WAL, `synchronous=FULL`, commit every second) with a persistent
  per-kind `seq`, sends the oldest unsent first in batches of up to 500 every 5 s, and deletes
  nothing until the service acknowledges the whole batch. Offline: retries with backoff (2, 4, ...
  60 s). Keeps unsent data up to 30 days or 20 GB, then drops the oldest and counts them
  (`dropped`). A health record every 60 s. If AIS-catcher is silent for 10 min it restarts it
  (polkit rule allows only that). `Type=notify`, `WatchdogSec=120`. Runs in a pinned venv
  (`uplink/requirements.txt`: google-auth, requests, cryptography, pyopenssl).
- If a secret is missing, ais-uplink still receives and spools; it only logs
  `publish failed: ... not configured` until the secret is in place.

## Wire format

`POST https://ais-retriever-640968561225.us-east4.run.app/ingest` with two headers:
- `Authorization: Bearer <INGEST_API_KEY>`: the service's shared ingest key.
- `X-Serverless-Authorization: Bearer <Google ID token>`: Cloud Run lets only the service account
  `ais-client@ethereal-reef-515618-b8.iam.gserviceaccount.com` in. The Pi gets the token without a
  stored service-account key: workload identity federation with an X.509 certificate
  (`/etc/ais-auth/wif-direct.json`, `certificate_config.json`) → `iamcredentials generateIdToken`.
  Tokens are cached until 5 min before expiry; a 401 drops the cached token.

Body: `{"kind":"ais"|"health","stationId":"ferrydot-01","firstSeq":1,"lastSeq":3,"records":[...]}`.
AIS record: `{"seq":123,"time":"2026-11-21T18:00:00.123Z","clockSynced":true,"channel":"A","signalLevelDb":-41.8,"ppm":0.4,"nmea":["!AIVDM,..."]}`
(`time` is AIS-catcher's receive time; multi-sentence messages are one record.) Health record:
uptime, boot count, clock sync, messages and mean level per channel in the last minute, seconds
since the reference base station 003669982, spool backlog and oldest unsent age, dropped, free
disk, CPU temperature, AIS-catcher restarts, publish errors, versions.

Success is any 2xx with `{"ack": lastSeq}`. Anything else (4xx/5xx, a redirect, a different ack,
a timeout) keeps the whole batch for retry with the same `seq` numbers; the service overwrites
re-sent records (document IDs include `seq` and `time`).

## Files on the Pi

| Path | From | Notes |
|---|---|---|
| `/etc/ais-uplink/config.json` | `etc/uplink-config.json` | target URL, intervals, caps |
| `/etc/ais-uplink/uplink.env` | `etc/uplink.env` | Google project, service account, credential paths (not secret) |
| `/etc/ais-uplink/token` | **by hand** | `INGEST_API_KEY`, 0640 root:aisuplink |
| `/etc/ais-auth/pi.key` | made on the Pi (`openssl genrsa`), never leaves it | 0640 root:aisuplink |
| `/etc/ais-auth/pi.crt` | CSR (`CN=ais-pi-01`) signed by the pool's `AIS-Root-CA` | client cert; **expires 2027-02-28**: renew with a new CSR from the same key |
| `/etc/ais-auth/wif-direct.json`, `certificate_config.json` | GCP console "client library config" (pool `ais-devices`, provider `ais-certificates`) | see the two fixes below |

Check the certificate's validity (`/etc/ais-auth` is root-only, hence `sudo`; `setup.sh` prints it too):

```
sudo openssl x509 \
    -in /etc/ais-auth/pi.crt \
    -noout -dates
```

The console's `credential_config.json` needs two edits before it is installed as `wif-direct.json`:
remove `service_account_impersonation_url` (the uplink calls `generateIdToken` directly as the
federated identity, which holds Token Creator on `ais-client`), and make
`certificate_config_location` absolute (`/etc/ais-auth/certificate_config.json`), because a
relative path is resolved from the service's working directory `/`.
| `/opt/ais-uplink/venv` | `uplink/requirements.txt` | rebuilt when the pins change |
| `/var/lib/ais-uplink/spool.db` | created | the spool; survives reinstalls |

## Install or update

From the PC (repo root):

```
tar czf - pi | ssh ferrydot@100.78.122.20 "rm -rf ~/ais-station/pi; mkdir -p ~/ais-station; tar xzf - -C ~/ais-station"
ssh -t ferrydot@100.78.122.20 "sudo ~/ais-station/pi/setup.sh"
```

Setup ends with `MISSING ...` lines until the secrets are in place. To put the ingest key in place
without it landing in shell history (paste it, Enter, then Ctrl-D):

```
ssh -t ferrydot@100.78.122.20 "sudo sh -c 'umask 027; cat > /etc/ais-uplink/token' && sudo ~/ais-station/pi/setup.sh"
```

Copy the WIF files into `/etc/ais-auth/` the same way (or `scp` them to the Pi and `sudo mv`), then
rerun setup.

## Looking at the Pi

```
ssh ferrydot@100.78.122.20
systemctl status ais-catcher ais-uplink
journalctl -u ais-uplink -f            # health line a minute; "publish failed: ..." on errors
```

## Recovery

| Problem | What happens |
|---|---|
| Network or Cloud Run down | Pi spools; the backlog is sent oldest first when it is back. |
| Power cut | Both services start at boot; the spool keeps everything committed before the cut (at most the last second is lost). Until the clock syncs, records carry `clockSynced:false`. |
| AIS-catcher crashes / dongle unplugged | systemd restarts it every 10 s until the dongle is back. |
| No AIS for 10 min | ais-uplink restarts AIS-catcher (`silentRestarts`). |
| ais-uplink hangs or a worker thread dies | systemd restarts it (watchdog 2 min). |
| Secret missing or wrong | AIS is kept; `publish failed` in the journal says what is wrong. |

Not done yet (spec section 5): read-only root, hardware watchdog, USB power-cycle and reboot
escalation, cellular.

## Tests

On the Pi: `cd ~/ais-station/pi/uplink && /opt/ais-uplink/venv/bin/python -m unittest -v test_ais_uplink`
(27 tests; the HTTPS ones use a fake session, so they never contact Google).
