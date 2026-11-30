"""Unit tests for ais_uplink. Run on the Pi:  python3 -m unittest -v test_ais_uplink"""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import ais_uplink as up

SAMPLE = {"class": "AIS", "device": "AIS-catcher", "channel": "B", "rxuxtime": 1795291156.828345,
          "signalpower": -35.708679, "ppm": 2.052093, "mmsi": 367145680, "type": 1,
          "nmea": ["!AIVDM,1,1,,B,15N8jl0001reDkNGF60=PiBN00SK,0*31"]}
TWO_PART = dict(SAMPLE, type=5, nmea=[
    "!AIVDM,2,1,3,A,55P5TL01VIaAL@7WKO@mBplU@<PDhh000000001S;AJ::4A80?4i@E53,0*3E",
    "!AIVDM,2,2,3,A,1@0000000000000,2*55"])


class TmpDir(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "spool.db")

    def tearDown(self):
        self.tmp.cleanup()


class RecordTests(unittest.TestCase):
    def test_record_fields(self):
        r = up.record_from_aiscatcher(SAMPLE, clock_synced=True)
        self.assertEqual(r["channel"], "B")
        self.assertEqual(r["time"], "2026-11-21T19:59:16.828Z")
        self.assertTrue(r["clockSynced"])
        self.assertEqual(r["signalLevelDb"], -35.7)
        self.assertEqual(r["ppm"], 2.05)
        self.assertEqual(r["nmea"], SAMPLE["nmea"])

    def test_multi_sentence_message_is_one_record(self):
        r = up.record_from_aiscatcher(TWO_PART, clock_synced=False)
        self.assertEqual(len(r["nmea"]), 2)
        self.assertFalse(r["clockSynced"])

    def test_non_ais_or_bad_input_is_rejected(self):
        self.assertIsNone(up.record_from_aiscatcher({"class": "other"}, True))
        self.assertIsNone(up.record_from_aiscatcher({"class": "AIS", "nmea": []}, True))
        self.assertIsNone(up.parse_datagram(b"not json"))
        self.assertEqual(up.parse_datagram(json.dumps(SAMPLE).encode() + b"\r\n")["mmsi"], 367145680)


class SpoolTests(TmpDir):
    def test_seq_is_monotonic_per_kind_and_survives_reopen(self):
        s = up.Spool(self.db)
        self.assertEqual(s.add("ais", {"a": 1}), 1)
        self.assertEqual(s.add("ais", {"a": 2}), 2)
        self.assertEqual(s.add("health", {"h": 1}), 1)
        s.commit()
        s.mark_sent("ais", 2)
        s.prune(now=time.time() + 10 * 86400)  # deletes sent rows
        s.close()
        s = up.Spool(self.db)
        self.assertEqual(s.add("ais", {"a": 3}), 3)   # never reuses a sequence number

    def test_pending_is_oldest_first_and_carries_seq(self):
        s = up.Spool(self.db)
        for i in range(5):
            s.add("ais", {"i": i})
        s.commit()
        batch = s.pending("ais", limit=3)
        self.assertEqual([r["seq"] for r in batch], [1, 2, 3])
        self.assertEqual(batch[0]["i"], 0)

    def test_mark_sent_removes_only_acknowledged(self):
        s = up.Spool(self.db)
        for i in range(5):
            s.add("ais", {"i": i})
        s.commit()
        s.mark_sent("ais", 3)
        self.assertEqual([r["seq"] for r in s.pending("ais", 10)], [4, 5])
        self.assertEqual(s.stats()["backlog"], 2)

    def test_drop_oldest_at_cap_is_counted(self):
        s = up.Spool(self.db, max_unsent=3)
        for i in range(5):
            s.add("ais", {"i": i})
        s.commit()
        s.prune()
        self.assertEqual([r["seq"] for r in s.pending("ais", 10)], [3, 4, 5])
        self.assertEqual(s.stats()["dropped"], 2)
        s.close()
        self.assertEqual(up.Spool(self.db).stats()["dropped"], 2)   # persistent

    def test_drop_unsent_older_than_max_age(self):
        s = up.Spool(self.db, max_age_s=100)
        s.add("ais", {"i": 0}, now=1000)
        s.add("ais", {"i": 1}, now=1090)
        s.commit()
        s.prune(now=1150)
        self.assertEqual([r["seq"] for r in s.pending("ais", 10)], [2])
        self.assertEqual(s.stats(now=1150)["oldestUnsentAgeS"], 60)

    def test_committed_rows_survive_abrupt_kill(self):
        code = ("import sys,os,time; sys.path.insert(0, %r); import ais_uplink as up\n"
                "s = up.Spool(%r)\n"
                "for i in range(100): s.add('ais', {'i': i})\n"
                "s.commit(); s.add('ais', {'i': 'uncommitted'})\n"
                "print('ready', flush=True); time.sleep(60)\n") % (os.path.dirname(up.__file__), self.db)
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        self.assertEqual(p.stdout.readline().strip(), b"ready")
        p.send_signal(signal.SIGKILL)
        p.wait()
        rows = up.Spool(self.db).pending("ais", 1000)
        self.assertEqual(len(rows), 100)
        self.assertEqual(rows[-1]["i"], 99)

    def test_rows_handed_to_publisher_survive_abrupt_kill(self):
        # If an uncommitted row were sent and acknowledged, a power cut would lose it and its seq
        # would be reused after reboot; the PC would then discard the new message as a duplicate.
        code = ("import sys,time; sys.path.insert(0, %r); import ais_uplink as up\n"
                "s = up.Spool(%r)\n"
                "for i in range(3): s.add('ais', {'i': i})\n"
                "s.commit(); s.add('ais', {'i': 3})\n"
                "print(max(r['seq'] for r in s.pending('ais', 10)), flush=True); time.sleep(60)\n") % (
            os.path.dirname(up.__file__), self.db)
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        handed_out = int(p.stdout.readline())
        p.send_signal(signal.SIGKILL)
        p.wait()
        s = up.Spool(self.db)
        self.assertEqual(max(r["seq"] for r in s.pending("ais", 10)), handed_out)
        self.assertEqual(s.add("ais", {"i": 4}), handed_out + 1)


class FakeTarget:
    def __init__(self, fail_times=0, ack_partial=None):
        self.fail_times, self.ack_partial, self.calls = fail_times, ack_partial, []

    def send(self, kind, records):
        self.calls.append((kind, [r["seq"] for r in records]))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ConnectionError("down")
        return self.ack_partial if self.ack_partial is not None else records[-1]["seq"]


class PublisherTests(TmpDir):
    def make(self, n, target, batch=500):
        s = up.Spool(self.db)
        for i in range(n):
            s.add("ais", {"i": i})
        s.add("health", {"h": 1})
        s.commit()
        return s, up.Publisher(s, target, batch_size=batch)

    def test_batches_and_acknowledgement(self):
        t = FakeTarget()
        s, pub = self.make(7, t, batch=3)
        self.assertTrue(pub.publish_once())
        self.assertEqual(t.calls, [("ais", [1, 2, 3]), ("ais", [4, 5, 6]), ("ais", [7]), ("health", [1])])
        self.assertEqual(s.stats()["backlog"], 0)

    def test_unacknowledged_rows_stay_spooled(self):
        t = FakeTarget(ack_partial=2)
        s, pub = self.make(5, t, batch=5)
        pub.publish_once()
        self.assertEqual([r["seq"] for r in s.pending("ais", 10)], [3, 4, 5])

    def test_failure_keeps_rows_and_backs_off(self):
        t = FakeTarget(fail_times=3)
        s, pub = self.make(2, t)
        delays = []
        for _ in range(3):
            self.assertFalse(pub.publish_once())
            delays.append(pub.next_delay())
        self.assertEqual(delays, [2, 4, 8])
        self.assertEqual(s.stats()["backlog"], 3)
        self.assertTrue(pub.publish_once())
        self.assertEqual(pub.next_delay(), pub.interval)
        self.assertEqual(s.stats()["backlog"], 0)

    def test_backoff_is_capped(self):
        pub = up.Publisher(None, None, max_backoff=60)
        for _ in range(20):
            pub.failures += 1
        self.assertEqual(pub.next_delay(), 60)


class FakeServer(threading.Thread):
    """Speaks the phase-1 protocol: one JSON batch per line, replies {"ack": lastSeq}."""

    def __init__(self, token="secret", ack=True):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.token, self.ack, self.batches = token, ack, []
        self.start()

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            f = conn.makefile("rwb")
            for line in f:
                b = json.loads(line)
                if b.get("token") != self.token:
                    f.write(b'{"error":"bad token"}\n'); f.flush(); break
                self.batches.append(b)
                if self.ack:
                    f.write(json.dumps({"ack": b["lastSeq"]}).encode() + b"\n"); f.flush()
            conn.close()


class TcpTargetTests(unittest.TestCase):
    def test_sends_batch_line_and_returns_ack(self):
        srv = FakeServer()
        t = up.TcpTarget("127.0.0.1", srv.port, "ferrydot-01", "secret", timeout=2)
        recs = [{"seq": 5, "x": 1}, {"seq": 6, "x": 2}]
        self.assertEqual(t.send("ais", recs), 6)
        b = srv.batches[0]
        self.assertEqual((b["kind"], b["stationId"], b["firstSeq"], b["lastSeq"]), ("ais", "ferrydot-01", 5, 6))
        self.assertEqual(b["records"], recs)
        self.assertEqual(t.send("ais", [{"seq": 7}]), 7)   # connection is reused

    def test_bad_token_raises(self):
        srv = FakeServer()
        t = up.TcpTarget("127.0.0.1", srv.port, "ferrydot-01", "wrong", timeout=2)
        with self.assertRaises(Exception):
            t.send("ais", [{"seq": 1}])

    def test_no_ack_times_out(self):
        srv = FakeServer(ack=False)
        t = up.TcpTarget("127.0.0.1", srv.port, "ferrydot-01", "secret", timeout=0.5)
        with self.assertRaises(Exception):
            t.send("ais", [{"seq": 1}])

    def test_nobody_listening_raises(self):
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        with self.assertRaises(OSError):
            up.TcpTarget("127.0.0.1", port, "x", "y", timeout=0.5).send("ais", [{"seq": 1}])


class FakeIngest:
    """Local HTTP stand-in for the /ingest endpoint. mode: ok | wrong-ack | status:<code> | redirect | slow."""

    def __init__(self, mode="ok", token="secret"):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        outer = self
        self.mode, self.token, self.requests = mode, token, []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((self.path, dict(self.headers), body))
                if outer.mode == "slow":
                    time.sleep(2)
                if self.headers.get("Authorization") != "Bearer " + outer.token:
                    return self.reply(401, {"error": "unauthorized"})
                if outer.mode.startswith("status:"):
                    return self.reply(int(outer.mode[7:]), {"error": "x"})
                if outer.mode == "redirect":
                    self.send_response(307)
                    self.send_header("Location", "http://127.0.0.1:1/ingest")
                    self.end_headers()
                    return
                ack = body["lastSeq"] - (1 if outer.mode == "wrong-ack" else 0)
                self.reply(200, {"ack": ack})

            def reply(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d/ingest" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class HttpsTargetTests(unittest.TestCase):
    def serve(self, mode="ok"):
        srv = FakeIngest(mode)
        self.addCleanup(srv.close)
        return srv

    def test_posts_batch_with_bearer_token_and_returns_ack(self):
        srv = self.serve()
        t = up.HttpsTarget(srv.url, "ferrydot-01", "secret", timeout=2)
        recs = [{"seq": 5, "x": 1}, {"seq": 6, "x": 2}]
        self.assertEqual(t.send("ais", recs), 6)
        path, headers, body = srv.requests[0]
        self.assertEqual(path, "/ingest")
        self.assertEqual(headers["Authorization"], "Bearer secret")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("token", body)                  # the token travels only in the header
        self.assertEqual((body["kind"], body["stationId"], body["firstSeq"], body["lastSeq"]),
                         ("ais", "ferrydot-01", 5, 6))
        self.assertEqual(body["records"], recs)

    def test_incomplete_ack_raises(self):
        srv = self.serve("wrong-ack")
        with self.assertRaises(RuntimeError):
            up.HttpsTarget(srv.url, "s", "secret", timeout=2).send("ais", [{"seq": 1}, {"seq": 2}])

    def test_http_errors_raise(self):
        for mode in ("status:500", "status:503", "status:400"):
            srv = self.serve(mode)
            with self.assertRaises((OSError, RuntimeError)):
                up.HttpsTarget(srv.url, "s", "secret", timeout=2).send("ais", [{"seq": 1}])
        srv = self.serve()
        with self.assertRaises((OSError, RuntimeError)):
            up.HttpsTarget(srv.url, "s", "wrong-token", timeout=2).send("ais", [{"seq": 1}])

    def test_redirect_is_not_followed(self):
        srv = self.serve("redirect")
        with self.assertRaises((OSError, RuntimeError)):
            up.HttpsTarget(srv.url, "s", "secret", timeout=2).send("ais", [{"seq": 1}])
        self.assertEqual(len(srv.requests), 1)

    def test_timeout_raises(self):
        srv = self.serve("slow")
        with self.assertRaises((OSError, RuntimeError)):
            up.HttpsTarget(srv.url, "s", "secret", timeout=0.5).send("ais", [{"seq": 1}])

    def test_url_rules(self):
        for bad in ("http://example.com/ingest", "https://user:pw@example.com/ingest",
                    "https://example.com/ingest?k=1", "ftp://example.com/ingest"):
            with self.assertRaises(ValueError, msg=bad):
                up.HttpsTarget(bad, "s", "t")
        with self.assertRaises(ValueError):
            up.HttpsTarget("https://example.com/ingest", "s", "")
        up.HttpsTarget("https://example.com/ingest", "s", "t")      # remote: HTTPS only
        up.HttpsTarget("http://127.0.0.1:8080/ingest", "s", "t")    # loopback (tests, tunnels) may be plain

    def test_make_target_https(self):
        t = up.make_target({"stationId": "s", "token": "t",
                            "target": {"type": "https", "url": "https://example.com/ingest", "timeout": 7}})
        self.assertIsInstance(t, up.HttpsTarget)
        self.assertEqual(t.timeout, 7)

    def test_uplink_caps_batches_at_ingest_limit(self):
        # Firestore rejects >500 writes per batch: a bigger batch would fail forever and block the spool.
        with tempfile.TemporaryDirectory() as d:
            app = up.Uplink({"stationId": "s", "token": "t", "udpPort": 0, "batchSize": 2000,
                             "spool": os.path.join(d, "spool.db"),
                             "target": {"type": "https", "url": "https://example.com/ingest"}})
            self.assertEqual(app.publisher.batch_size, 500)
            app.udp.close()
            app.spool.close()

    def test_target_override_file_switches_target_and_token(self):
        with tempfile.TemporaryDirectory() as d:
            p = lambda n: os.path.join(d, n)
            with open(p("token"), "w") as f:
                f.write("tcp-token\n")
            with open(p("ingest-key"), "w") as f:
                f.write("ingest-key\n")
            cfg = {"stationId": "s", "tokenFile": p("token"), "targetFile": p("target.json"),
                   "target": {"type": "tcp", "host": "127.0.0.1", "port": 5000}}
            with open(p("config.json"), "w") as f:
                json.dump(cfg, f)
            c = up.load_config(p("config.json"))             # no override file: TCP as configured
            self.assertEqual((c["target"]["type"], c["token"]), ("tcp", "tcp-token"))
            with open(p("target.json"), "w") as f:
                json.dump({"type": "https", "url": "https://example.com/ingest", "tokenFile": p("ingest-key")}, f)
            c = up.load_config(p("config.json"))
            self.assertEqual((c["target"]["type"], c["token"]), ("https", "ingest-key"))
            self.assertIsInstance(up.make_target(c), up.HttpsTarget)

    def test_publisher_keeps_rows_when_ingest_fails(self):
        srv = self.serve("status:503")
        with tempfile.TemporaryDirectory() as d:
            s = up.Spool(os.path.join(d, "spool.db"))
            s.add("ais", {"i": 0})
            pub = up.Publisher(s, up.HttpsTarget(srv.url, "s", "secret", timeout=2), kinds=("ais",))
            self.assertFalse(pub.publish_once())
            self.assertEqual(s.stats()["backlog"], 1)
            srv.mode = "ok"
            self.assertTrue(pub.publish_once())
            self.assertEqual(s.stats()["backlog"], 0)
            s.close()


class StatsTests(unittest.TestCase):
    def test_minute_counts_and_reference_station(self):
        st = up.RxStats(reference_mmsi=3669982)
        st.observe(SAMPLE, now=100)
        st.observe(dict(SAMPLE, channel="A", mmsi=3669982), now=110)
        h = st.take_minute(now=130)
        self.assertEqual(h["msgsA"], 1)
        self.assertEqual(h["msgsB"], 1)
        self.assertEqual(h["referenceAgeS"], 20)
        self.assertEqual(st.seconds_since_last(now=130), 20)
        self.assertEqual(st.take_minute(now=140)["msgsA"], 0)   # counters reset each minute


class EndToEndTests(TmpDir):
    def test_udp_to_server(self):
        srv = FakeServer()
        cfg = {"stationId": "ferrydot-01", "token": "secret", "udpPort": 0, "spool": self.db,
               "target": {"type": "tcp", "host": "127.0.0.1", "port": srv.port},
               "publishInterval": 0.2, "healthInterval": 0.5, "silentRestartS": 0}
        app = up.Uplink(cfg)
        th = threading.Thread(target=app.run, daemon=True)
        th.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.sendto(json.dumps(SAMPLE).encode(), ("127.0.0.1", app.udp_port))
        tx.sendto(json.dumps(TWO_PART).encode(), ("127.0.0.1", app.udp_port))
        deadline = time.time() + 5
        while time.time() < deadline and not (
                any(b["kind"] == "ais" and b["lastSeq"] >= 2 for b in srv.batches)
                and any(b["kind"] == "health" for b in srv.batches)):
            time.sleep(0.05)
        app.stop()
        th.join(3)
        ais = [r for b in srv.batches if b["kind"] == "ais" for r in b["records"]]
        self.assertEqual([r["seq"] for r in ais], [1, 2])
        self.assertEqual(len(ais[1]["nmea"]), 2)
        health = [r for b in srv.batches if b["kind"] == "health" for r in b["records"]]
        self.assertTrue(health)
        for key in ("uptimeS", "bootCount", "clockSynced", "msgsA", "msgsB", "backlog",
                    "oldestUnsentAgeS", "dropped", "freeDiskBytes", "cpuTempC", "versions"):
            self.assertIn(key, health[0])


if __name__ == "__main__":
    unittest.main()
