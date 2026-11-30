# Pi AIS station (`ferrydot`)

Phase 1 of `docs/superpowers/specs/2026-11-21-pi-ais-station-design.md`: the Pi receives AIS
around the clock and forwards every message, with acknowledgements, to MATLAB on the PC.

```
RTL-SDR -> AIS-catcher --JSON NMEA, UDP 127.0.0.1:10110--> ais-uplink -> SQLite spool -> TCP 127.0.0.1:5000 on the Pi
           (systemd)                                       (systemd)     /var/lib/...      |
                                                                                           | ssh -R (started by the PC)
                                                                                           v
                                                       aisStationServer (MATLAB) on PC 127.0.0.1:5000 -> logs\
```

- **AIS-catcher** v0.71-3830, from the `.deb` in `aiscatcher/` (SHA256 checked, `apt-mark hold`).
  Config `aiscatcher/config.json`: dongle serial 35894960, tuner 32.8 dB, RTL AGC off, 1536 kS/s,
  default decoder model, JSON NMEA to UDP 127.0.0.1:10110 only. No web server, no community sharing.
- **ais-uplink** (`uplink/ais_uplink.py`, standard-library Python): stores each message in a SQLite
  spool (WAL, `synchronous=FULL`, commit every second) with a persistent `seq`, sends the oldest
  unsent first in batches of up to 500 every 5 s, and deletes nothing until the PC acknowledges it.
  Offline: retries with backoff (2, 4, ... 60 s). Keeps unsent data up to 30 days or 20 GB, then
  drops the oldest and counts them (`dropped`). Sent rows are removed after 2 days. A health record
  every 60 s. If AIS-catcher is silent for 10 min it restarts it (polkit rule allows only that).
  `Type=notify` with `WatchdogSec=120`: systemd restarts it if it hangs.
- **Link to the PC**: the PC opens `ssh -R 5000:127.0.0.1:5000 ferrydot@100.78.122.20`, so the Pi
  sends to its own localhost. Nothing listens on the tailnet except SSH; the PC keeps Tailscale
  Shields Up. sshd drops dead sessions after 90 s (`etc/sshd-ais-tunnel.conf`), so the forward can
  be re-made after the PC sleeps.
- **Token**: `/etc/ais-uplink/token` on the Pi (created by setup, mode 0640 root:aisuplink) and
  `%USERPROFILE%\.ais-station\token` on the PC. Not in git.

## Wire format (phase 1)

One line of JSON per batch, Pi to PC:
`{"kind":"ais"|"health","stationId":"ferrydot-01","token":"...","firstSeq":1,"lastSeq":3,"records":[...]}`

AIS record: `{"seq":123,"time":"2026-11-21T18:00:00.123Z","clockSynced":true,"channel":"A","signalLevelDb":-41.8,"ppm":0.4,"nmea":["!AIVDM,..."]}`
(`time` is AIS-catcher's receive time; multi-sentence messages are one record.) Health record:
uptime, boot count, clock sync, messages per channel in the last minute and their mean level,
seconds since the reference base station 003669982, spool backlog and oldest unsent age, dropped,
free disk, CPU temperature, AIS-catcher restarts, publish errors, versions.

The PC replies `{"ack":lastSeq}` after writing the batch to disk, or `{"error":"..."}`. `seq` is
per kind; the PC de-duplicates on (stationId, kind, seq) and reports gaps.

## HTTPS target (ingest service)

`ais-uplink` can POST batches to the ingest service instead
([irtlab/ais_retriever](https://github.com/irtlab/ais_retriever): FastAPI on Cloud Run, writes
Firestore; dashboard [irtlab/ais_retriever_ui](https://github.com/irtlab/ais_retriever_ui)).
Same batch JSON as above, without `token` in the body: `POST .../ingest` with
`Authorization: Bearer <INGEST_API_KEY>`. Success is any 2xx with `{"ack": lastSeq}`. Anything else
(4xx, 5xx, a different ack, a redirect, a timeout) leaves the batch spooled for retry. Batches
are capped at 500 records (the Firestore batch limit). TLS certificates are verified; plain `http`
is accepted only for loopback.

Switch on the Pi (the spool and seq numbers carry over; unsent data goes to the new target):

```
ssh -t ferrydot@100.78.122.20 sudo ~/ais-station/pi/set-target.sh https https://SERVICE.run.app/ingest
#   (asks for the ingest key; stored in /etc/ais-uplink/ingest-key, 0640 root:aisuplink)
ssh -t ferrydot@100.78.122.20 sudo ~/ais-station/pi/set-target.sh tcp     # back to the PC
```

The choice is `/etc/ais-uplink/target.json` (example: `etc/target.https.example.json`), which
`setup.sh` never overwrites. With HTTPS, `aisStationServer` on the PC receives nothing.

## Install or update

From the PC (repo root), copy the folder and run setup (asks for the Pi password):

```
tar czf - pi | ssh ferrydot@100.78.122.20 "rm -rf ~/ais-station/pi; mkdir -p ~/ais-station; tar xzf - -C ~/ais-station"
ssh -t ferrydot@100.78.122.20 "cd ~/ais-station/pi/uplink && python3 -m unittest test_ais_uplink && sudo ../setup.sh"
```

First time only, copy the token to the PC:

```
ssh -t ferrydot@100.78.122.20 sudo cat /etc/ais-uplink/token > %USERPROFILE%\.ais-station\token
```

## On the PC

```matlab
setup
srv = aisStationServer;        % tunnel + server + window; the prompt stays free
srv.Gaps, srv.LatestHealth     % seq gaps, last Pi health record
delete(srv)                    % or close the window
```

Logs go to `logs\` in the `aisReceive` format (`ais_<stamp>.nmea/.jsonl`, `vessels_<stamp>.csv`)
plus `station_health_<stamp>.jsonl` and `station_state.mat` (last seq, gaps). `snrDb` is null:
AIS-catcher reports signal level, not noise; `plotVesselTrack` then plots signal level instead.

## Looking at the Pi

```
ssh ferrydot@100.78.122.20
systemctl status ais-catcher ais-uplink
journalctl -u ais-uplink -f            # one health line a minute: counts, backlog, link errors
sqlite3 /var/lib/ais-uplink/spool.db   # (needs sudo; sqlite3 not installed by default)
```

## Recovery

| Problem | What happens / what to do |
|---|---|
| PC off or MATLAB closed | Pi spools; everything arrives when `aisStationServer` runs again. |
| Network down | Same; the backlog is sent oldest first when the link returns. |
| Power cut | Both services start at boot; the spool keeps everything committed before the cut (at most the last second is lost). |
| AIS-catcher crashes | systemd restarts it after 10 s. |
| No AIS for 10 min | ais-uplink restarts AIS-catcher (counted as `silentRestarts`). |
| ais-uplink hangs | systemd watchdog restarts it after 2 min. |
| Dongle unplugged | AIS-catcher exits and is restarted every 10 s until it is back. |

Not in phase 1 (spec section 5): read-only root, hardware watchdog, USB power-cycle and reboot
escalation, Pub/Sub target, cellular.

## Tests

`cd uplink && python3 -m unittest -v test_ais_uplink` on the Pi (19 tests). MATLAB side:
`runtests('testAisStationServer')`.
