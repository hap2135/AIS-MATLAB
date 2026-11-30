#!/usr/bin/env python3
"""Receive AIS-catcher UDP JSON, persist it in SQLite, and publish to private Cloud Run.

Based on hap2135/AIS-MATLAB, pi/uplink/ais_uplink.py (v1.0.0).
Run: python3 ais_uplink.py --config /etc/ais-uplink/config.json
Dependencies: google-auth, requests, cryptography, pyopenssl.
"""
import argparse
import json
import math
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

VERSION = "1.1.0-https-wif"
DAY = 86400.0


# AIS-catcher input

def parse_datagram(data):
    try:
        msg = json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


def iso_utc(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def record_from_aiscatcher(msg, clock_synced):
    nmea = msg.get("nmea")
    if msg.get("class") != "AIS" or not isinstance(nmea, list) or not nmea or not all(isinstance(s, str) for s in nmea):
        return None
    t = msg.get("rxuxtime")
    try:
        stamp = iso_utc(float(t) if finite_number(t) else time.time())
    except (ValueError, OverflowError, OSError):
        return None
    power, ppm = msg.get("signalpower"), msg.get("ppm")
    return {
        "time": stamp,
        "clockSynced": bool(clock_synced),
        "channel": msg.get("channel"),
        "signalLevelDb": round(power, 1) if finite_number(power) else None,
        "ppm": round(ppm, 2) if finite_number(ppm) else None,
        "nmea": nmea,
    }


# Persistent queue: same tables, keys and sequence counters as upstream.

class Spool:
    def __init__(self, path, max_unsent=None, max_age_s=30 * DAY, max_bytes=20e9, keep_sent_s=2 * DAY):
        self.max_unsent, self.max_age_s, self.max_bytes, self.keep_sent_s = max_unsent, max_age_s, max_bytes, keep_sent_s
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
        with self.lock:
            self._begin()
            seq = int(self.get_meta("seq:" + kind, 0)) + 1
            self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", ("seq:" + kind, seq))
            self.db.execute("INSERT INTO msgs (kind, seq, created, body) VALUES (?, ?, ?, ?)",
                            (kind, seq, time.time() if now is None else now, json.dumps(record, separators=(",", ":"))))
            return seq

    def pending(self, kind, limit):
        with self.lock:
            self.commit()
            rows = self.db.execute("SELECT seq, body FROM msgs WHERE kind=? AND sent=0 ORDER BY seq LIMIT ?",
                                   (kind, limit)).fetchall()
        return [dict(json.loads(body), seq=seq) for seq, body in rows]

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
        now = time.time() if now is None else now
        with self.lock:
            self._begin()
            self.db.execute("DELETE FROM msgs WHERE sent=1 AND created<?", (now - self.keep_sent_s,))
            self._drop("created<?", (now - self.max_age_s,))
            if self.max_unsent is not None:
                n = self.db.execute("SELECT COUNT(*) FROM msgs WHERE sent=0").fetchone()[0]
                if n > self.max_unsent:
                    self._drop("rowid IN (SELECT rowid FROM msgs WHERE sent=0 ORDER BY created, rowid LIMIT ?)", (n - self.max_unsent,))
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


# Cloud Run authentication and HTTPS transport (no SSH or TCP target).

class CloudRunAuth:
    def __init__(self, session, timeout=15):
        self.session = session
        self.timeout = timeout
        self.audience = os.environ["AIS_SERVICE_URL"].rstrip("/")
        self.service_account = os.environ["AIS_SERVICE_ACCOUNT"]
        self.config_file = os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
        self.credentials = None
        self.token = None
        self.expiry = 0
        # Do not contact Google during initialization. Reception works offline.

    def get_id_token(self):
        if self.token and time.time() < self.expiry - 300:
            return self.token

        import google.auth
        from google.auth import jwt
        from google.auth.transport.requests import Request

        if self.credentials is None:
            with open(self.config_file) as f:
                config = json.load(f)
            if config.get("type") != "external_account" or config.get("service_account_impersonation_url"):
                raise ValueError("Use the direct WIF external_account configuration without service_account_impersonation_url")
            self.credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])

        if not self.credentials.valid:
            auth_request = Request()

            def bounded_request(*args, **kwargs):
                kwargs["timeout"] = self.timeout
                return auth_request(*args, **kwargs)

            self.credentials.refresh(bounded_request)

        url = ("https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
               f"{self.service_account}:generateIdToken")
        response = self.session.post(url,
            headers={"Authorization": f"Bearer {self.credentials.token}"},
            json={"audience": self.audience, "includeEmail": True},
            timeout=self.timeout, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"generateIdToken failed: HTTP {response.status_code}: {response.text[:500]}")
        token = response.json()["token"]
        claims = jwt.decode(token, verify=False)  # cache expiry only; Cloud Run verifies the token
        self.expiry = claims["exp"]
        self.token = token
        return token

    def invalidate(self):
        self.token = None
        self.expiry = 0


class HttpsTarget:
    def __init__(self, url, station_id, token, timeout=15):
        import requests

        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.query or parsed.path != "/ingest"):
            raise ValueError("Expected an HTTPS URL ending in /ingest")
        if not token or timeout <= 0:
            raise ValueError("Missing API key or invalid timeout")
        self.url, self.station_id, self.token, self.timeout = url, station_id, token, timeout
        self.session = requests.Session()
        self.auth = CloudRunAuth(self.session, timeout)

    def send(self, kind, records):
        if kind not in ("ais", "health") or not records or len(records) > 500:
            raise ValueError("Invalid batch kind or size")
        first_seq, last_seq = records[0]["seq"], records[-1]["seq"]
        batch = {"kind": kind, "stationId": self.station_id,
                 "firstSeq": first_seq, "lastSeq": last_seq, "records": records}
        # Strict JSON; use the same payload and sequence numbers on retransmission.
        body = json.dumps(batch, separators=(",", ":"), allow_nan=False).encode("utf-8")
        response = self.session.post(self.url, data=body,
            headers={"Authorization": f"Bearer {self.token}",
                     "X-Serverless-Authorization": f"Bearer {self.auth.get_id_token()}",
                     "Content-Type": "application/json", "Accept": "application/json"},
            timeout=self.timeout, allow_redirects=False)
        if response.status_code == 401:
            self.auth.invalidate()
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"ingest failed: HTTP {response.status_code}: {response.text[:300]}")
        reply = response.json()
        if not isinstance(reply, dict) or type(reply.get("ack")) is not int or reply["ack"] != last_seq:
            raise RuntimeError(f"Invalid ACK; expected {last_seq}")
        return last_seq

    def close(self):
        self.session.close()


class NotConfiguredTarget:
    """Stands in while a secret is missing: every send fails, so AIS stays spooled until it is fixed."""

    def __init__(self, reason):
        self.reason = reason

    def send(self, kind, records):
        raise RuntimeError("not configured: " + self.reason)

    def close(self):
        pass


def target_or_placeholder(cfg):
    try:
        return make_target(cfg)
    except (ValueError, KeyError) as e:   # missing token (ValueError) or environment variable (KeyError)
        return NotConfiguredTarget("%s: %s (check /etc/ais-uplink/token and uplink.env)" % (type(e).__name__, e))


def make_target(cfg):
    t = cfg["target"]
    if t.get("type") != "https":
        raise ValueError("Set target.type to https in config.json")
    return HttpsTarget(t["url"], cfg["stationId"], cfg["token"], float(t.get("timeout", 15)))


# Publisher

class Publisher:
    def __init__(self, spool, target, batch_size=500, interval=5.0, max_backoff=60.0, kinds=("ais", "health"), stop_event=None):
        self.spool, self.target = spool, target
        self.batch_size = min(500, int(batch_size))
        if self.batch_size <= 0 or interval <= 0:
            raise ValueError("batchSize and publishInterval must be positive")
        self.interval, self.max_backoff, self.kinds = interval, max_backoff, kinds
        self.stop_event = stop_event or threading.Event()
        self.failures = 0
        self.last_error = None
        self.last_success = None

    def publish_once(self):
        try:
            for kind in self.kinds:
                while not self.stop_event.is_set():
                    rows = self.spool.pending(kind, self.batch_size)
                    if not rows:
                        break
                    ack = self.target.send(kind, rows)
                    if type(ack) is not int or ack != rows[-1]["seq"]:
                        raise RuntimeError("Incomplete or invalid acknowledgement")
                    self.spool.mark_sent(kind, ack)
        except Exception as e:
            self.failures += 1
            self.last_error = "%s: %s" % (type(e).__name__, e)
            return False
        self.failures = 0
        self.last_error = None
        self.last_success = time.time()
        return True

    def next_delay(self):
        if self.failures == 0:
            return self.interval
        return min(self.max_backoff, 2.0 ** min(self.failures, 30))


# Receive statistics and system health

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
                if finite_number(msg.get("signalpower")):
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


# Service lifecycle

class Uplink:
    DEFAULTS = {"udpHost": "127.0.0.1", "udpPort": 10110, "publishInterval": 5.0, "batchSize": 500,
                "healthInterval": 60.0, "silentRestartS": 600.0, "referenceMmsi": 3669982,
                "maxAgeDays": 30, "maxBytes": 20e9, "keepSentDays": 2,
                "restartCommand": ["/usr/bin/systemctl", "restart", "ais-catcher.service"]}

    def __init__(self, cfg, target=None):
        self.cfg = dict(self.DEFAULTS, **cfg)
        c = self.cfg
        self.stop_event = threading.Event()
        self.spool = Spool(c["spool"], max_age_s=c["maxAgeDays"] * DAY, max_bytes=c["maxBytes"],
                           keep_sent_s=c["keepSentDays"] * DAY)
        self.publisher = Publisher(self.spool, target or target_or_placeholder(c), c["batchSize"], c["publishInterval"], stop_event=self.stop_event)
        self.stats = RxStats(c["referenceMmsi"])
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
            if not self.publisher.publish_once():
                print("publish failed: " + str(self.publisher.last_error), flush=True)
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
        print("ais-uplink %s: UDP %s:%d -> %s" % (VERSION, self.cfg["udpHost"], self.udp_port, self.cfg["target"]), flush=True)
        next_health = time.time() + self.cfg["healthInterval"]
        next_prune = time.time()
        try:
            while not self.stop_event.is_set():
                now = time.time()
                if now >= next_health:
                    next_health = now + self.cfg["healthInterval"]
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
                if not all(t.is_alive() for t in threads):
                    raise RuntimeError("Uplink worker stopped unexpectedly")
                sd_notify("WATCHDOG=1")
                self.stop_event.wait(0.2)
        finally:
            self.stop()
            # Finish in-flight publishing before closing SQLite; systemd may enforce its own stop timeout.
            for t in threads:
                t.join()
            self.publisher.target.close()
            self.udp.close()
            self.spool.close()

    def stop(self):
        self.stop_event.set()


def load_config(path):
    with open(path) as f:
        cfg = json.load(f)
    if "tokenFile" in cfg and "token" not in cfg:
        cfg["token"] = read_text(cfg["tokenFile"])
    if not cfg.get("token"):
        print("config: no token yet (%s): receiving and spooling, not publishing" % cfg.get("tokenFile"), flush=True)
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
