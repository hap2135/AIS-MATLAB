#!/usr/bin/env python3
"""ais-uplink: receive AIS-catcher JSON over UDP, spool it on disk, forward it with acknowledgements.

AIS-catcher -> UDP 127.0.0.1 -> SQLite spool (survives power cuts) -> target (phase 1: TCP to the
MATLAB server through an SSH reverse tunnel; later: Pub/Sub). Rows are deleted only after the
target acknowledges them. A health record is spooled every minute alongside the AIS messages.

Standard library only. Run:  python3 ais_uplink.py --config /etc/ais-uplink/config.json
"""

import argparse
import json
import os
import platform
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

VERSION = "1.0.0"
DAY = 86400.0


# ---------------------------------------------------------------- records

def parse_datagram(data):
    """One AIS-catcher JSON datagram -> dict, or None if it is not a JSON object."""
    try:
        msg = json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


def iso_utc(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def record_from_aiscatcher(msg, clock_synced):
    """AIS-catcher JSON (-o 3 / JSON on) -> the uplink record (spec section 3), or None."""
    nmea = msg.get("nmea")
    if msg.get("class") != "AIS" or not isinstance(nmea, list) or not nmea \
            or not all(isinstance(s, str) for s in nmea):
        return None
    t = msg.get("rxuxtime")
    t = float(t) if isinstance(t, (int, float)) else time.time()
    power, ppm = msg.get("signalpower"), msg.get("ppm")
    return {
        "time": iso_utc(t),
        "clockSynced": bool(clock_synced),
        "channel": msg.get("channel"),
        "signalLevelDb": round(power, 1) if isinstance(power, (int, float)) else None,
        "ppm": round(ppm, 2) if isinstance(ppm, (int, float)) else None,
        "nmea": nmea,
    }


# ---------------------------------------------------------------- spool

class Spool:
    """SQLite spool. Sequence numbers are per kind, persistent and never reused."""

    def __init__(self, path, max_unsent=None, max_age_s=30 * DAY, max_bytes=20e9, keep_sent_s=2 * DAY):
        self.max_unsent, self.max_age_s, self.max_bytes, self.keep_sent_s = \
            max_unsent, max_age_s, max_bytes, keep_sent_s
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS msgs (kind TEXT NOT NULL, seq INTEGER NOT NULL, "
                        "created REAL NOT NULL, sent INTEGER NOT NULL DEFAULT 0, body TEXT NOT NULL, "
                        "PRIMARY KEY (kind, seq))")
        self.db.execute("CREATE INDEX IF NOT EXISTS msgs_unsent ON msgs (sent, created)")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value)")
        self.in_tx = False

    # meta helpers (call with lock held)
    def get_meta(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return default if row is None else row[0]

    def set_meta(self, key, value):
        with self.lock:
            self._begin()
            self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def _begin(self):
        if not self.in_tx:
            self.db.execute("BEGIN")
            self.in_tx = True

    def commit(self):
        with self.lock:
            if self.in_tx:
                self.db.execute("COMMIT")
                self.in_tx = False

    def add(self, kind, record, now=None):
        """Spool a record; returns its sequence number. Durable after the next commit()."""
        with self.lock:
            self._begin()
            seq = int(self.get_meta("seq:" + kind, 0)) + 1
            self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", ("seq:" + kind, seq))
            self.db.execute("INSERT INTO msgs (kind, seq, created, body) VALUES (?, ?, ?, ?)",
                            (kind, seq, time.time() if now is None else now,
                             json.dumps(record, separators=(",", ":"))))
            return seq

    def pending(self, kind, limit):
        """Oldest unsent rows. Commits first: never hand out a row (or seq) a power cut could undo."""
        with self.lock:
            self.commit()
            rows =self.db.execute("SELECT seq, body FROM msgs WHERE kind=? AND sent=0 ORDER BY seq LIMIT ?",
                                   (kind, limit)).fetchall()
        return [dict({"seq": seq}, **json.loads(body)) for seq, body in rows]

    def mark_sent(self, kind, upto_seq):
        with self.lock:
            self._begin()
            self.db.execute("UPDATE msgs SET sent=1 WHERE kind=? AND seq<=? AND sent=0", (kind, int(upto_seq)))
            self.commit()

    def _drop(self, where, args=()):
        n = self.db.execute("DELETE FROM msgs WHERE sent=0 AND " + where, args).rowcount
        if n > 0:
            self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('dropped', ?)",
                            (int(self.get_meta("dropped", 0)) + n,))
        return n

    def prune(self, now=None):
        """Delete old sent rows; drop the oldest unsent rows beyond the caps (counted in 'dropped')."""
        now = time.time() if now is None else now
        with self.lock:
            self._begin()
            self.db.execute("DELETE FROM msgs WHERE sent=1 AND created<?", (now - self.keep_sent_s,))
            self._drop("created<?", (now - self.max_age_s,))
            if self.max_unsent is not None:
                n = self.db.execute("SELECT COUNT(*) FROM msgs WHERE sent=0").fetchone()[0]
                if n > self.max_unsent:
                    self._drop("rowid IN (SELECT rowid FROM msgs WHERE sent=0 ORDER BY created, rowid LIMIT ?)",
                               (n - self.max_unsent,))
            size = self.db.execute("SELECT COALESCE(SUM(LENGTH(body)),0) FROM msgs WHERE sent=0").fetchone()[0]
            while size > self.max_bytes:
                self._drop("rowid IN (SELECT rowid FROM msgs WHERE sent=0 ORDER BY created, rowid LIMIT 10000)")
                size = self.db.execute("SELECT COALESCE(SUM(LENGTH(body)),0) FROM msgs WHERE sent=0").fetchone()[0]
            self.commit()

    def stats(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            n, oldest = self.db.execute("SELECT COUNT(*), MIN(created) FROM msgs WHERE sent=0").fetchone()
            return {"backlog": n, "oldestUnsentAgeS": None if oldest is None else round(now - oldest, 1),
                    "dropped": int(self.get_meta("dropped", 0))}

    def close(self):
        with self.lock:
            self.commit()
            self.db.close()


# ---------------------------------------------------------------- targets

class TcpTarget:
    """Phase-1 target: newline-delimited JSON batches over TCP; the server replies {"ack": lastSeq}
    after writing the batch to disk."""

    def __init__(self, host, port, station_id, token, timeout=15):
        self.host, self.port, self.station_id, self.token, self.timeout = host, port, station_id, token, timeout
        self.sock = self.file = None

    def close(self):
        for obj in (self.file, self.sock):
            try:
                if obj is not None:
                    obj.close()
            except OSError:
                pass
        self.sock = self.file = None

    def send(self, kind, records):
        batch = {"kind": kind, "stationId": self.station_id, "token": self.token,
                 "firstSeq": records[0]["seq"], "lastSeq": records[-1]["seq"], "records": records}
        try:
            if self.sock is None:
                self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                self.file = self.sock.makefile("rwb")
            self.file.write(json.dumps(batch, separators=(",", ":")).encode() + b"\n")
            self.file.flush()
            line = self.file.readline()
            if not line:
                raise ConnectionError("server closed the connection")
            reply = json.loads(line)
            if not isinstance(reply, dict) or not isinstance(reply.get("ack"), int):
                raise RuntimeError("server refused batch: %s" % line[:200])
            return reply["ack"]
        except Exception:
            self.close()
            raise


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None                                 # a redirect is an error, never followed


class HttpsTarget:
    """POST each batch as JSON to the ingest service (irtlab/ais_retriever: Cloud Run + Firestore).
    The token goes in an Authorization: Bearer header. Success = 2xx with {"ack": lastSeq}.
    HTTPS is required except on loopback (tests, or a local tunnel). Adapted from a friend's
    https_target.py."""

    MAX_BATCH = 500                                 # Firestore writes at most 500 documents per batch

    def __init__(self, url, station_id, token, timeout=15):
        p = urlsplit(url)
        loopback = p.hostname in ("127.0.0.1", "localhost", "::1")
        if not (p.scheme == "https" or (p.scheme == "http" and loopback)) or not p.hostname \
                or p.username or p.password or p.query or p.fragment:
            raise ValueError("ingest URL must be https://host/... without credentials, query or fragment")
        if not token:
            raise ValueError("missing ingest token")
        self.url, self.station_id, self.token, self.timeout = url, station_id, token, timeout
        self.opener = build_opener(_NoRedirect())   # default TLS certificate verification

    def send(self, kind, records):
        last = records[-1]["seq"]
        batch = {"kind": kind, "stationId": self.station_id, "firstSeq": records[0]["seq"],
                 "lastSeq": last, "records": records}
        req = Request(self.url, method="POST",
                      data=json.dumps(batch, separators=(",", ":"), allow_nan=False).encode(),
                      headers={"Authorization": "Bearer " + self.token,
                               "Content-Type": "application/json", "Accept": "application/json"})
        with self.opener.open(req, timeout=self.timeout) as response:   # HTTPError (OSError) on 4xx/5xx
            if not 200 <= response.status < 300:
                raise RuntimeError("ingest returned HTTP %d" % response.status)
            reply = json.loads(response.read(8192))
        if not isinstance(reply, dict) or type(reply.get("ack")) is not int or reply["ack"] != last:
            raise RuntimeError("ingest did not acknowledge the whole batch: %r" % (reply,))
        return last

    def close(self):
        pass


def make_target(cfg):
    t = cfg["target"]
    if t.get("type") == "https":
        return HttpsTarget(t["url"], cfg["stationId"], cfg["token"], float(t.get("timeout", 15)))
    if t.get("type", "tcp") == "tcp":
        return TcpTarget(t.get("host", "127.0.0.1"), int(t.get("port", 5000)), cfg["stationId"],
                         cfg["token"], float(t.get("timeout", 15)))
    raise ValueError("unknown target type %r" % t.get("type"))


# ---------------------------------------------------------------- publisher

class Publisher:
    def __init__(self, spool, target, batch_size=500, interval=5.0, max_backoff=60.0, kinds=("ais", "health")):
        self.spool, self.target, self.batch_size, self.interval, self.max_backoff, self.kinds = \
            spool, target, batch_size, interval, max_backoff, kinds
        self.failures = 0
        self.last_error = None
        self.last_success = None

    def publish_once(self):
        """Send everything pending, oldest first. False if the target failed (rows stay spooled)."""
        try:
            for kind in self.kinds:
                while True:
                    rows = self.spool.pending(kind, self.batch_size)
                    if not rows:
                        break
                    ack = self.target.send(kind, rows)
                    if ack >= rows[0]["seq"]:
                        self.spool.mark_sent(kind, min(ack, rows[-1]["seq"]))
                    if ack < rows[-1]["seq"]:
                        break                       # partial acknowledgement: try again next round
        except Exception as e:                      # network, protocol or server problems
            self.failures += 1
            self.last_error = "%s: %s" % (type(e).__name__, e)
            return False
        self.failures = 0
        self.last_success = time.time()
        return True

    def next_delay(self):
        if self.failures == 0:
            return self.interval
        return min(self.max_backoff, 2.0 ** self.failures)


# ---------------------------------------------------------------- receive statistics

class RxStats:
    def __init__(self, reference_mmsi=3669982):
        self.reference_mmsi = reference_mmsi
        self.lock = threading.Lock()
        self.start = time.time()
        self.last_any = None
        self.last_ref = None
        self._reset()

    def _reset(self):
        self.count = {"A": 0, "B": 0}
        self.power = {"A": 0.0, "B": 0.0}

    def observe(self, msg, now=None):
        now = time.time() if now is None else now
        with self.lock:
            ch = msg.get("channel")
            if ch in self.count:
                self.count[ch] += 1
                if isinstance(msg.get("signalpower"), (int, float)):
                    self.power[ch] += msg["signalpower"]
            self.last_any = now
            if msg.get("mmsi") == self.reference_mmsi:
                self.last_ref = now

    def take_minute(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            out = {"msgsA": self.count["A"], "msgsB": self.count["B"],
                   "meanSignalA": round(self.power["A"] / self.count["A"], 1) if self.count["A"] else None,
                   "meanSignalB": round(self.power["B"] / self.count["B"], 1) if self.count["B"] else None,
                   "referenceAgeS": None if self.last_ref is None else round(now - self.last_ref, 1)}
            self._reset()
            return out

    def seconds_since_last(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            return now - (self.start if self.last_any is None else self.last_any)


# ---------------------------------------------------------------- system helpers

def run_text(cmd, timeout=5):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def clock_synced():
    return run_text(["timedatectl", "show", "-p", "NTPSynchronized", "--value"]) == "yes"


def cpu_temp_c():
    t = read_text("/sys/class/thermal/thermal_zone0/temp")
    return round(int(t) / 1000, 1) if t.isdigit() else None


def uptime_s():
    t = read_text("/proc/uptime").split()
    return round(float(t[0])) if t else None


def aiscatcher_restarts():
    t = run_text(["systemctl", "show", "-p", "NRestarts", "--value", "ais-catcher.service"])
    return int(t) if t.isdigit() else None


def sd_notify(state):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(state.encode(), addr)
    except OSError:
        pass


# ---------------------------------------------------------------- the service

class Uplink:
    DEFAULTS = {"udpHost": "127.0.0.1", "udpPort": 10110, "publishInterval": 5.0, "batchSize": 500,
                "healthInterval": 60.0, "silentRestartS": 600.0, "referenceMmsi": 3669982,
                "maxAgeDays": 30, "maxBytes": 20e9, "keepSentDays": 2,
                "restartCommand": ["/usr/bin/systemctl", "restart", "ais-catcher.service"]}  # polkit rule

    def __init__(self, cfg, target=None):
        self.cfg = dict(self.DEFAULTS, **cfg)
        c = self.cfg
        self.spool = Spool(c["spool"], max_age_s=c["maxAgeDays"] * DAY, max_bytes=c["maxBytes"],
                           keep_sent_s=c["keepSentDays"] * DAY)
        target = target or make_target(c)
        batch = min(int(c["batchSize"]), getattr(target, "MAX_BATCH", int(c["batchSize"])))
        self.publisher = Publisher(self.spool, target, batch, c["publishInterval"])
        self.stats = RxStats(c["referenceMmsi"])
        self.stop_event = threading.Event()
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        self.udp.bind((c["udpHost"], int(c["udpPort"])))
        self.udp.settimeout(0.5)
        self.udp_port = self.udp.getsockname()[1]
        self.silent_restarts = 0
        self.last_restart = time.time()
        self.synced = clock_synced()
        self.synced_checked = time.time()
        self.received = 0
        self.rejected = 0
        self._count_boot()
        self.versions = {"uplink": VERSION, "python": platform.python_version(),
                         "aiscatcher": run_text(["dpkg-query", "-W", "-f=${Version}", "ais-catcher"]) or None,
                         "kernel": platform.release()}
        self.start_time = time.time()

    def _count_boot(self):
        boot_id = read_text("/proc/sys/kernel/random/boot_id")
        if boot_id and boot_id != self.spool.get_meta("bootId"):
            self.spool.set_meta("bootId", boot_id)
            self.spool.set_meta("bootCount", int(self.spool.get_meta("bootCount", 0)) + 1)
            self.spool.commit()

    def _clock_synced(self):
        if time.time() - self.synced_checked > 60:
            self.synced, self.synced_checked = clock_synced(), time.time()
        return self.synced

    def receive_loop(self):
        last_commit = time.time()
        while not self.stop_event.is_set():
            try:
                data = self.udp.recv(65535)
            except socket.timeout:
                data = None
            except OSError:
                if self.stop_event.is_set():
                    break
                raise
            if data:
                msg = parse_datagram(data)
                rec = record_from_aiscatcher(msg, self._clock_synced()) if msg else None
                if rec is None:
                    self.rejected += 1
                else:
                    self.spool.add("ais", rec)
                    self.stats.observe(msg)
                    self.received += 1
            if time.time() - last_commit >= 1.0:
                self.spool.commit()
                last_commit = time.time()
        self.spool.commit()

    def publish_loop(self):
        while not self.stop_event.is_set():
            self.publisher.publish_once()
            self.stop_event.wait(self.publisher.next_delay())

    def health_record(self):
        now = time.time()
        rec = {"time": iso_utc(now), "clockSynced": self._clock_synced(), "uptimeS": uptime_s(),
               "uplinkUptimeS": round(now - self.start_time), "bootCount": int(self.spool.get_meta("bootCount", 0)),
               "received": self.received, "rejected": self.rejected}
        rec.update(self.stats.take_minute(now))
        rec.update(self.spool.stats(now))
        rec.update({"freeDiskBytes": shutil.disk_usage(os.path.dirname(os.path.abspath(self.cfg["spool"]))).free,
                    "cpuTempC": cpu_temp_c(), "aiscatcherRestarts": aiscatcher_restarts(),
                    "silentRestarts": self.silent_restarts, "publishFailures": self.publisher.failures,
                    "lastPublishError": self.publisher.last_error, "versions": self.versions})
        return rec

    def check_silence(self):
        limit = self.cfg["silentRestartS"]
        now = time.time()
        if limit and self.stats.seconds_since_last(now) > limit and now - self.last_restart > limit:
            self.last_restart = now
            self.silent_restarts += 1
            print("no AIS for %.0f s: restarting AIS-catcher" % self.stats.seconds_since_last(now), flush=True)
            run_text(self.cfg["restartCommand"], timeout=60)

    def run(self):
        threads = [threading.Thread(target=self.receive_loop, name="receive", daemon=True),
                   threading.Thread(target=self.publish_loop, name="publish", daemon=True)]
        for t in threads:
            t.start()
        sd_notify("READY=1")
        print("ais-uplink %s: UDP %s:%d -> %s" % (VERSION, self.cfg["udpHost"], self.udp_port,
                                                  self.cfg["target"]), flush=True)
        next_health = time.time() + self.cfg["healthInterval"]
        next_prune = time.time()
        while not self.stop_event.is_set():
            now = time.time()
            if now >= next_health:
                next_health += self.cfg["healthInterval"]
                rec = self.health_record()
                self.spool.add("health", rec)
                self.spool.commit()
                print("health: A %s B %s backlog %s dropped %s ref %ss %s" % (
                    rec["msgsA"], rec["msgsB"], rec["backlog"], rec["dropped"], rec["referenceAgeS"],
                    rec["lastPublishError"] or "ok"), flush=True)
            if now >= next_prune:
                next_prune = now + 3600
                self.spool.prune()
            self.check_silence()
            if all(t.is_alive() for t in threads):
                sd_notify("WATCHDOG=1")             # stop pinging if a worker died: systemd restarts us
            self.stop_event.wait(0.2)
        for t in threads:
            t.join(5)
        getattr(self.publisher.target, "close", lambda: None)()
        self.udp.close()
        self.spool.close()

    def stop(self):
        self.stop_event.set()


def load_config(path):
    with open(path) as f:
        cfg = json.load(f)
    # Optional Pi-only override (not in git, kept by setup.sh), e.g. the HTTPS ingest target with
    # its own key: {"type": "https", "url": "https://.../ingest", "tokenFile": "/etc/ais-uplink/ingest-key"}
    target_file = cfg.get("targetFile")
    if target_file and os.path.isfile(target_file):
        with open(target_file) as f:
            cfg["target"] = json.load(f)
        if cfg["target"].get("tokenFile"):
            cfg["token"] = read_text(cfg["target"]["tokenFile"])
    if "tokenFile" in cfg and "token" not in cfg:
        cfg["token"] = read_text(cfg["tokenFile"])
    if not cfg.get("token"):
        raise SystemExit("config: no token (set token or tokenFile)")
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default="/etc/ais-uplink/config.json")
    args = ap.parse_args(argv)
    app = Uplink(load_config(args.config))
    signal.signal(signal.SIGTERM, lambda *_: app.stop())
    signal.signal(signal.SIGINT, lambda *_: app.stop())
    app.run()


if __name__ == "__main__":
    sys.exit(main())
