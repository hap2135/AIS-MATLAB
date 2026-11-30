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
from unittest import mock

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

    def test_partial_ack_is_a_failure_and_keeps_the_whole_batch(self):
        t = FakeTarget(ack_partial=2)
        s, pub = self.make(5, t, batch=5)
        self.assertFalse(pub.publish_once())
        self.assertEqual([r["seq"] for r in s.pending("ais", 10)], [1, 2, 3, 4, 5])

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

class FakeResponse:
    def __init__(self, status=201, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        return self._body


class FakeSession:
    """Stands in for requests.Session: records each POST, replies from a queue."""

    def __init__(self, *responses):
        self.responses, self.posts = list(responses), []

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return self.responses.pop(0)

    def close(self):
        pass


class StubAuth:
    def __init__(self):
        self.invalidated = 0

    def get_id_token(self):
        return "id-token"

    def invalidate(self):
        self.invalidated += 1


ENV = {"AIS_SERVICE_URL": "https://svc.example.run.app", "AIS_SERVICE_ACCOUNT": "sa@p.iam.gserviceaccount.com",
       "GOOGLE_APPLICATION_CREDENTIALS": "/nonexistent/wif.json"}


class HttpsTargetTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def target(self, *responses):
        t = up.HttpsTarget("https://svc.example.run.app/ingest", "ferrydot-01", "ingest-key", timeout=2)
        t.session, t.auth = FakeSession(*responses), StubAuth()
        return t

    def test_posts_batch_with_api_key_and_cloud_run_identity(self):
        t = self.target(FakeResponse(201, {"ack": 6}))
        recs = [{"seq": 5, "x": 1}, {"seq": 6, "x": 2}]
        self.assertEqual(t.send("ais", recs), 6)
        url, kw = t.session.posts[0]
        self.assertEqual(url, "https://svc.example.run.app/ingest")
        self.assertEqual(kw["headers"]["Authorization"], "Bearer ingest-key")
        self.assertEqual(kw["headers"]["X-Serverless-Authorization"], "Bearer id-token")
        self.assertFalse(kw["allow_redirects"])
        self.assertEqual(kw["timeout"], 2)
        body = json.loads(kw["data"])
        self.assertNotIn("token", body)
        self.assertEqual((body["kind"], body["stationId"], body["firstSeq"], body["lastSeq"], body["records"]),
                         ("ais", "ferrydot-01", 5, 6, recs))

    def test_incomplete_ack_raises(self):
        with self.assertRaises(RuntimeError):
            self.target(FakeResponse(201, {"ack": 1})).send("ais", [{"seq": 1}, {"seq": 2}])

    def test_http_errors_and_redirects_raise(self):
        for status in (307, 400, 403, 500, 502, 503):
            with self.assertRaises(RuntimeError, msg=status):
                self.target(FakeResponse(status, {"error": "x"})).send("ais", [{"seq": 1}])

    def test_401_drops_cached_identity_token(self):
        t = self.target(FakeResponse(401, {"detail": "unauthorized"}))
        with self.assertRaises(RuntimeError):
            t.send("ais", [{"seq": 1}])
        self.assertEqual(t.auth.invalidated, 1)

    def test_batch_rules(self):
        t = self.target()
        for kind, recs in (("ais", []), ("other", [{"seq": 1}]), ("ais", [{"seq": i} for i in range(501)])):
            with self.assertRaises(ValueError):
                t.send(kind, recs)
        self.assertEqual(up.Publisher(None, None, batch_size=2000).batch_size, 500)   # Firestore batch limit

    def test_url_rules(self):
        for bad in ("http://svc.example.run.app/ingest", "https://svc.example.run.app/other",
                    "https://u:p@svc.example.run.app/ingest", "https://svc.example.run.app/ingest?x=1"):
            with self.assertRaises(ValueError, msg=bad):
                up.HttpsTarget(bad, "s", "k")
        with self.assertRaises(ValueError):
            up.HttpsTarget("https://svc.example.run.app/ingest", "s", "")

    def test_tcp_target_is_gone(self):
        self.assertFalse(hasattr(up, "TcpTarget"))
        with self.assertRaises(ValueError):
            up.make_target({"stationId": "s", "token": "k", "target": {"type": "tcp"}})

    def test_construction_needs_no_network(self):
        t = up.make_target({"stationId": "s", "token": "k",
                            "target": {"type": "https", "url": "https://svc.example.run.app/ingest"}})
        self.assertIsNone(t.auth.token)                     # nothing fetched until the first send

    def test_identity_token_is_cached_until_near_expiry(self):
        auth = up.CloudRunAuth(FakeSession(), timeout=2)
        auth.token, auth.expiry = "cached", time.time() + 1000
        self.assertEqual(auth.get_id_token(), "cached")     # no Google call while > 5 min left

    def test_rejects_impersonation_credential_config(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "wif.json")
            with open(path, "w") as f:
                json.dump({"type": "external_account", "service_account_impersonation_url": "https://x"}, f)
            with mock.patch.dict(os.environ, {"GOOGLE_APPLICATION_CREDENTIALS": path}):
                with self.assertRaises(ValueError):
                    up.CloudRunAuth(FakeSession(), timeout=2).get_id_token()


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



class RecordingTarget:
    def __init__(self):
        self.batches = []

    def send(self, kind, records):
        self.batches.append((kind, records))
        return records[-1]["seq"]

    def close(self):
        pass


class MissingSecretsTests(TmpDir):
    def test_uplink_without_token_still_spools_and_reports(self):
        # Secrets arrive separately; until then AIS must be kept, not lost.
        cfg_path = os.path.join(self.tmp.name, "config.json")
        with open(cfg_path, "w") as f:
            json.dump({"stationId": "s", "tokenFile": os.path.join(self.tmp.name, "missing-token"),
                       "udpPort": 0, "spool": self.db,
                       "target": {"type": "https", "url": "https://svc.example.run.app/ingest"}}, f)
        with mock.patch.dict(os.environ, ENV):
            app = up.Uplink(up.load_config(cfg_path))
        app.spool.add("ais", {"i": 0})
        self.assertFalse(app.publisher.publish_once())
        self.assertIn("token", app.publisher.last_error)
        self.assertEqual(app.spool.stats()["backlog"], 1)
        app.udp.close()
        app.spool.close()


class EndToEndTests(TmpDir):
    def test_udp_to_target(self):
        target = RecordingTarget()
        cfg = {"stationId": "ferrydot-01", "token": "k", "udpPort": 0, "spool": self.db,
               "target": {"type": "https", "url": "https://svc.example.run.app/ingest"},
               "publishInterval": 0.2, "healthInterval": 0.5, "silentRestartS": 0}
        app = up.Uplink(cfg, target=target)
        th = threading.Thread(target=app.run, daemon=True)
        th.start()
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.sendto(json.dumps(SAMPLE).encode(), ("127.0.0.1", app.udp_port))
        tx.sendto(json.dumps(TWO_PART).encode(), ("127.0.0.1", app.udp_port))
        tx.close()
        deadline = time.time() + 5
        while time.time() < deadline and not (
                sum(len(r) for k, r in target.batches if k == "ais") >= 2
                and any(k == "health" for k, _ in target.batches)):
            time.sleep(0.05)
        app.stop()
        th.join(5)
        ais = [r for k, recs in target.batches if k == "ais" for r in recs]
        self.assertEqual([r["seq"] for r in ais], [1, 2])
        self.assertEqual(len(ais[1]["nmea"]), 2)
        health = [r for k, recs in target.batches if k == "health" for r in recs]
        self.assertTrue(health)
        for key in ("uptimeS", "bootCount", "clockSynced", "msgsA", "msgsB", "backlog",
                    "oldestUnsentAgeS", "dropped", "freeDiskBytes", "cpuTempC", "versions"):
            self.assertIn(key, health[0])


if __name__ == "__main__":
    unittest.main()
