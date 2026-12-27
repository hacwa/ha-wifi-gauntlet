import json, os, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parent / "wifi_gauntlet")]
os.environ.update(GAUNTLET_DATA=tempfile.mkdtemp(), GAUNTLET_MIN_TRIAL_SECONDS="0")
import app
from fake_unifi import Fake

QUESTIONS = [{"question": "Colour of the kettle?", "answers": "Red, crimson"},
             {"question": "Name on the bookshelf?", "answers": "The Badger"}]


def solve(game, run):
    """Answer the current stage correctly, using what only the server knows."""
    kind, secret = run.stage["kind"], run.secret
    if kind == "house": return QUESTIONS[secret]["answers"].split(",")[0].upper()
    if kind == "code": return game.code()
    if kind == "lights":
        size, cells = secret
        for mask in range(1 << size * size):
            taps = [i for i in range(size * size) if mask >> i & 1]
            if app.check_lights(secret, taps): return taps
    return secret


class Base(unittest.TestCase):
    options = {}

    def setUp(self):
        for f in app.DATA.glob("*"): f.unlink()
        self.fake = Fake()
        self.cfg = app.Config({"unifi_url": self.fake.url, "unifi_api_key": "test-key",
                               "house_questions": QUESTIONS, **self.options})
        self.game = app.Game(self.cfg, app.UniFi(self.cfg))
        self.servers = [app.Server(("127.0.0.1", 0), h, self.game) for h in (app.GuestHandler, app.AdminHandler)]
        for s in self.servers: threading.Thread(target=s.serve_forever, daemon=True).start()
        self.guest, self.admin = (f"http://127.0.0.1:{s.server_port}" for s in self.servers)
        app.ADMIN_ALLOWED.add("127.0.0.1")

    def tearDown(self):
        for s in self.servers + [self.fake.server]: s.shutdown(); s.server_close()

    def post(self, path, body, base=None, kind="application/json"):
        req = urllib.request.Request((base or self.guest) + path, json.dumps(body).encode(), {"Content-Type": kind})
        try:
            with urllib.request.urlopen(req) as r: return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

    def join(self, n=1): return self.post("/api/hello", {"mac": f"02:00:00:00:00:0{n}"})[1]

    def move(self, token, value=None, prefix="/api/", base=None):
        run = self.game.runs[token]
        return self.post(prefix + "answer", {"token": token, "stage": run.stage["id"],
                         "answer": solve(self.game, run) if value is None else value}, base)[1]

    def play(self, level, n=1):
        token = self.join(n)["token"]
        view = self.post("/api/start", {"token": token, "level": level})[1]
        while view["status"] == "playing": view = self.move(token)
        return view


class Play(Base):
    def test_each_level_grants_its_minutes(self):
        for n, (level, minutes) in enumerate((("dialup", 120), ("broadband", 1440), ("fibre", 4320)), 1):
            view = self.play(level, n)
            self.assertEqual(view["status"], "online")
            self.assertEqual(self.fake.actions[-1], (f"02:00:00:00:00:0{n}",
                             {"action": "AUTHORIZE_GUEST_ACCESS", "timeLimitMinutes": minutes}))

    def test_always_ends_with_proof(self):
        token = self.join()["token"]
        self.post("/api/start", {"token": token, "level": "fibre"})
        plan = self.game.runs[token].plan
        self.assertEqual(sorted(plan[:4]), sorted(app.TRIALS)); self.assertEqual(plan[4:], ["house", "house"])

    def test_secrets_never_reach_browser(self):
        token = self.join()["token"]
        view = self.post("/api/start", {"token": token, "level": "dialup"})[1]
        while view["stage"]["kind"] != "house": view = self.move(token)
        self.assertEqual(set(view["stage"]["data"]), {"question"})
        self.assertNotIn("crimson", json.dumps(view).lower())

    def test_wrong_answers_lock_out_then_double(self):
        token = self.join()["token"]
        for expected in (60, 120):
            self.post("/api/start", {"token": token, "level": "dialup"})
            for _ in range(3): view = self.move(token, "nope")
            self.assertEqual(view["status"], "lobby"); self.assertAlmostEqual(view["lockedFor"], expected, delta=2)
            self.assertEqual(self.post("/api/start", {"token": token, "level": "dialup"})[1]["status"], "lobby")
            key = self.game._lock_key(self.game.runs[token]); self.game.lockouts[key] = (time.time() - 1, self.game.lockouts[key][1])
        self.assertEqual(self.fake.actions, [])

    def test_stale_or_junk_answers(self):
        token = self.join()["token"]
        self.post("/api/start", {"token": token, "level": "fibre"})
        view = self.post("/api/answer", {"token": token, "stage": "old", "answer": 1})[1]
        self.assertEqual((view["lives"], view["verdict"]), (3, None))
        for junk in (None, {}, [None], [[1]], "x" * 3000, -1, True, [99], 1e9):
            code, view = self.post("/api/answer", {"token": token, "stage": self.game.runs[token].stage and self.game.runs[token].stage["id"], "answer": junk})
            self.assertEqual(code, 200)
        self.assertEqual(self.fake.actions, [])

    def test_win_survives_unifi_outage(self):
        token = self.join()["token"]
        self.post("/api/start", {"token": token, "level": "dialup"})
        while self.game.runs[token].index < 2: self.move(token)
        self.fake.down = True
        self.assertEqual(self.move(token)["status"], "earned")
        self.assertEqual(self.post("/api/hello", {"mac": "02:00:00:00:00:01"})[0], 503)
        self.fake.down = False
        self.assertEqual(self.post("/api/claim", {"token": token})[1]["status"], "online")

    def test_reload_resumes_and_expiry_returns_to_lobby(self):
        token = self.join()["token"]
        stage = self.post("/api/start", {"token": token, "level": "dialup"})[1]["stage"]
        self.assertEqual(self.join()["stage"], stage)
        self.play("dialup", 2)
        self.assertEqual(self.join(2)["status"], "online")
        for c in self.fake.clients.values(): c["access"]["authorized"] = False
        self.assertEqual(self.join(2)["status"], "lobby")

    def test_who_is_refused(self):
        self.assertIn("normal WiFi", self.join(9)["error"])
        for mac in ("", None, "x", "02:00:00:00:00:01') or ('1"): self.assertEqual(self.post("/api/hello", {"mac": mac})[0], 400)
        self.assertEqual(self.post("/api/start", {"token": "nope"})[0], 400)
        self.assertEqual(self.post("/api/hello", {"mac": "02:00:00:00:00:01"}, kind="text/plain")[0], 400)

    def test_scores(self):
        view = self.play("dialup")
        view = self.post("/api/sign", {"token": view["token"], "initials": "a<b9z"})[1]
        self.assertEqual(view["best"][0]["initials"], "AB9")

    def test_admin(self):
        self.play("dialup")
        status = json.loads(urllib.request.urlopen(self.admin + "/api/status").read())
        self.assertEqual((status["unifi"], len(status["guests"]), len(status["wins"])), (True, 1, 1))
        self.assertNotIn("test-key", json.dumps(status))
        self.assertEqual(self.post("/api/kick", {"id": status["guests"][0]["id"]}, self.admin)[0], 200)
        self.assertEqual(self.fake.actions[-1][1]["action"], "UNAUTHORIZE_GUEST_ACCESS")
        app.ADMIN_ALLOWED.discard("127.0.0.1")
        with self.assertRaises(urllib.error.HTTPError): urllib.request.urlopen(self.admin + "/api/status")

    def test_guest_port_has_no_admin(self):
        for path in ("/api/status", "/poster", "/demo/hello"):
            with self.assertRaises(urllib.error.HTTPError): urllib.request.urlopen(self.guest + path)
        self.assertEqual(self.post("/demo/hello", {})[0], 404)
        self.assertEqual(self.post("/api/kick", {"id": "22222222-2222-4222-8222-000000000001"})[0], 400)

    def test_practice_never_grants(self):
        token = self.post("/demo/hello", {}, self.admin)[1]["token"]
        self.assertEqual(self.post("/api/start", {"token": token, "level": "dialup"})[0], 400)
        view = self.post("/demo/start", {"token": token, "level": "dialup"}, self.admin)[1]
        while view["status"] == "playing": view = self.move(token, prefix="/demo/", base=self.admin)
        self.assertEqual((view["status"], self.fake.actions), ("online", []))


class Leaving(Base):
    CID = "22222222-2222-4222-8222-000000000001"

    def setUp(self):
        super().setUp()
        self.play("dialup")
        self.now = time.time() + 1
        self.game.watch(self.now)

    def pass_time(self, minutes, game=None):
        for _ in range(int(minutes * 60 / app.WATCH_SECONDS)):
            self.now += app.WATCH_SECONDS
            (game or self.game).watch(self.now)

    def kicked(self): return self.fake.actions[-1][1]["action"] == "UNAUTHORIZE_GUEST_ACCESS"

    def test_staying_keeps_the_pass(self):
        self.pass_time(60); self.assertFalse(self.kicked())

    def test_short_drop_is_forgiven_every_time(self):
        for _ in range(4):
            self.fake.away.add(self.CID); self.pass_time(9); self.fake.away.clear(); self.pass_time(1)
        self.assertFalse(self.kicked()); self.assertEqual(self.join()["status"], "online")

    def test_long_absence_means_playing_again(self):
        self.fake.away.add(self.CID); self.pass_time(11); self.assertFalse(self.kicked())  # UniFi refuses while away
        self.fake.away.clear(); self.pass_time(.25)
        self.assertTrue(self.kicked()); self.assertEqual(self.join()["status"], "lobby")
        self.pass_time(1); self.assertEqual(self.game.passes, {})
        self.assertEqual(self.play("dialup")["status"], "online")
        self.now = time.time() + 1; self.pass_time(5); self.assertFalse(self.kicked())

    def test_lapsed_pass_survives_restart(self):
        self.fake.away.add(self.CID); self.pass_time(11); self.fake.away.clear()
        again = app.Game(self.cfg, app.UniFi(self.cfg)); again.watch(self.now + 5)
        self.assertTrue(self.kicked())

    def test_outage_and_restart_are_not_absence(self):
        self.fake.away.add(self.CID); self.pass_time(5); self.fake.down = True
        for _ in range(80):
            self.now += 15
            with self.assertRaises(app.UniFiError): self.game.watch(self.now)
        self.fake.down = False; self.pass_time(2)
        self.assertFalse(self.game.passes["02:00:00:00:00:01"]["lapsed"])
        again = app.Game(self.cfg, app.UniFi(self.cfg)); self.now += 3600; self.pass_time(9, again)
        self.assertFalse(again.passes["02:00:00:00:00:01"]["lapsed"])

    def test_other_guests_are_left_alone(self):
        other = "22222222-2222-4222-8222-000000000002"
        self.fake.clients[other]["access"]["authorized"] = True
        self.fake.away.add(other); self.pass_time(20); self.fake.away.clear(); self.pass_time(1)
        self.assertFalse(self.kicked())


class StayingAllowed(Base):
    options = {"replay_on_reconnect": False}
    def test_nothing_is_tracked(self):
        self.assertEqual(self.play("dialup")["away"], 0); self.assertEqual(self.game.passes, {})


class Speaker(Base):
    options = {"announce_lockout_id": "https://nvr/proxy/protect/integration/v1/alarm-manager/webhook/lock-1/",
               "announce_mistake_id": "oops-1", "quiet_from": "00:00", "quiet_until": "00:00", "skip_phrase": "gran is allowed"}

    def setUp(self):
        super().setUp()
        self.calls, self.entries = [], [{"entry_id": "old", "state": "not_loaded"}, {"entry_id": "nvr", "state": "loaded"}]
        self.real, app.home_assistant = app.home_assistant, self.core

    def tearDown(self): app.home_assistant = self.real; super().tearDown()

    def core(self, method, path, body=None):
        if method == "GET": return self.entries
        self.calls.append((path.rsplit("/", 1)[-1], body["config_entry_id"], body["trigger_id"])); return []

    def fail_run(self, token):
        self.post("/api/start", {"token": token, "level": "dialup"})
        self.game.runs[token].plan = ["house"]; self.game.runs[token].index = 0; self.game._deal(self.game.runs[token])
        for _ in range(3): self.move(token, "<b>Steve</b>")
        time.sleep(.2)

    def test_failures_are_logged_and_announced(self):
        self.fail_run(self.join()["token"])
        self.assertEqual(self.calls, [("trigger_alarm_webhook", "nvr", "oops-1"), ("trigger_alarm_webhook", "nvr", "lock-1")])
        failures = json.loads(urllib.request.urlopen(self.admin + "/api/status").read())["failures"]
        self.assertEqual(([f["locked"] for f in failures], failures[0]["guess"], failures[0]["name"]),
                         ([True, False, False], "<b>Steve</b>", "Phone 1"))
        self.assertEqual(len(app.Game(self.cfg, app.UniFi(self.cfg)).failures), 3)

    def test_quiet_hours_and_unset_events(self):
        self.play("dialup"); time.sleep(.1); self.assertEqual(self.calls, [])
        self.cfg.quiet = lambda: True
        self.fail_run(self.join(2)["token"]); self.assertEqual((self.calls, len(self.game.failures)), ([], 3))

    def test_skip_guess_is_not_kept(self):
        self.post("/api/skip", {"token": self.join()["token"], "phrase": "gran is alowed"})
        self.assertEqual((self.game.failures[0]["kind"], self.game.failures[0]["guess"]), ("skip", ""))

    def test_broken_speaker_never_breaks_the_game(self):
        self.entries = []; token = self.join()["token"]; self.fail_run(token)
        self.assertGreater(self.game.locked_for(self.game.runs[token]), 0)
        code, reply = self.post("/api/announce", {"event": "lockout"}, self.admin)
        self.assertEqual(code, 400); self.assertIn("Protect", reply["error"])

    def test_test_button(self):
        self.assertEqual(self.post("/api/announce", {"event": "lockout"}, self.admin)[0], 200)
        self.assertEqual(self.post("/api/announce", {"event": "win"}, self.admin)[0], 400)
        self.assertEqual(self.post("/api/announce", {"event": "lockout"})[0], 400)  # not on the guest side
        self.assertEqual(len(self.calls), 1)

    def test_practice_is_silent(self):
        token = self.post("/demo/hello", {}, self.admin)[1]["token"]
        self.post("/demo/start", {"token": token, "level": "dialup"}, self.admin)
        for _ in range(3): self.move(token, "no", "/demo/", self.admin)
        time.sleep(.1); self.assertEqual((self.calls, self.game.failures), ([], []))


class QuietHours(unittest.TestCase):
    def test_clock(self):
        at = lambda h, m=0: time.mktime((2026, 12, 27, h, m, 0, 0, 0, -1))
        for start, end, loud, quiet in (("22:00", "08:00", (8, 21), (22, 0, 7)), ("13:00", "15:00", (12, 15), (13, 14)), ("09:00", "09:00", (0, 9, 23), ())):
            cfg = app.Config({"quiet_from": start, "quiet_until": end})
            self.assertFalse(any(cfg.quiet(at(h)) for h in loud)); self.assertTrue(all(cfg.quiet(at(h)) for h in quiet))


class NoGate(Base):
    options = {"house_questions": []}
    def test_stays_shut(self):
        view = self.join(); self.assertFalse(view["ready"])
        self.assertEqual(self.post("/api/start", {"token": view["token"], "level": "dialup"})[0], 400)


class Extras(Base):
    options = {"rotating_code": True, "skip_phrase": "Gran is allowed", "speed_limit_mbps": 20}
    def test_code_is_the_gate(self):
        token = self.join()["token"]
        view = self.post("/api/start", {"token": token, "level": "dialup"})[1]
        while view["stage"]["kind"] != "code": view = self.move(token)
        self.assertEqual(self.move(token, "000000 x")["verdict"], False)
        self.assertEqual(self.move(token, self.game.code(-1))["status"], "online")
        self.assertEqual(self.fake.actions[-1][1]["rxRateLimitKbps"], 20000)
    def test_skip(self):
        token = self.join()["token"]
        view = self.post("/api/skip", {"token": token, "phrase": "wrong"})[1]
        self.assertEqual(view["verdict"], False); self.assertGreater(view["lockedFor"], 0)
        self.assertEqual(self.post("/api/skip", {"token": token, "phrase": "gran is allowed"})[0], 400)
        self.game.lockouts.clear()
        self.assertEqual(self.post("/api/skip", {"token": token, "phrase": "gran is allowed!"})[1]["status"], "online")


if __name__ == "__main__":
    unittest.main()
