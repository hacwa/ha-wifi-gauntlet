#!/usr/bin/env python3
"""WiFi Gauntlet: a UniFi external captive portal that makes guests earn it.

Two web servers, standard library only:
  * GUEST_PORT (80)    the portal UniFi redirects unauthorised guests to
  * ADMIN_PORT (8099)  the host panel, reachable only through Home Assistant ingress
"""
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("GAUNTLET_DATA", "/data"))
GUEST_PORT = int(os.environ.get("GAUNTLET_GUEST_PORT", "80"))
ADMIN_PORT = int(os.environ.get("GAUNTLET_ADMIN_PORT", "8099"))
# Home Assistant ingress always connects from this address.
ADMIN_ALLOWED = set(os.environ.get("GAUNTLET_ADMIN_ALLOW", "172.30.32.2").split(","))

LIVES = 3
RUN_TTL = 30 * 60          # an abandoned game is forgotten after this
MIN_TRIAL_SECONDS = float(os.environ.get("GAUNTLET_MIN_TRIAL_SECONDS", "2"))
MAX_RUNS = 300
ANNOUNCE_GAP = 20          # seconds of peace between announcements
WATCH_SECONDS = 15         # how often to check who has left
MAX_BODY = 4096
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

DEFAULTS = {
    "portal_title": "WiFi Gauntlet",
    "guest_ssid": "",
    "unifi_url": "",
    "unifi_api_key": "",
    "unifi_site": "default",
    "unifi_verify_tls": False,
    "house_questions": [],
    "rotating_code": False,
    "rotating_code_minutes": 30,
    "dialup_minutes": 120,
    "broadband_minutes": 1440,
    "fibre_minutes": 4320,
    "speed_limit_mbps": 0,
    "lockout_seconds": 60,
    "skip_phrase": "",
    "replay_on_reconnect": True,
    "away_minutes": 10,
    "announce_mistake_id": "",
    "announce_lockout_id": "",
    "announce_win_id": "",
    "quiet_from": "22:00",
    "quiet_until": "08:00",
}

LEVELS = {
    "dialup": {"name": "Dial-up", "trials": 2, "gates": 1, "hard": False},
    "broadband": {"name": "Broadband", "trials": 3, "gates": 1, "hard": False},
    "fibre": {"name": "Fibre", "trials": 4, "gates": 2, "hard": True},
}

WORDS = (
    "ANTENNA BANDWIDTH BUFFERING CHANNEL DOWNLOAD ETHERNET FIREWALL GATEWAY "
    "HANDSHAKE INTERNET KEYBOARD MEGABYTE NETWORK PASSWORD PLUGGED ROUTER "
    "SATELLITE SIGNAL STREAMING SWITCHES TERMINAL UPLOAD WAVELENGTH WIRELESS "
    "BISCUITS CUPBOARD DOORBELL FIREPLACE HALLWAY KETTLE MANTELPIECE PILLOW "
    "RADIATOR SLIPPERS STAIRCASE TEASPOON UMBRELLA WALLPAPER"
).split()


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


# --------------------------------------------------------------------- trials
# Each trial makes (public data for the browser, secret kept here) and checks
# an answer. Nothing the browser claims is trusted.

def make_sequence(rng, hard):
    length = 7 if hard else 5
    seq = [rng.randrange(4)]
    while len(seq) < length:
        seq.append(rng.randrange(4))
    return {"sequence": seq, "speed": 420 if hard else 620}, seq


def check_sequence(seq, answer):
    return answer == seq


def make_cipher(rng, hard):
    word, shift = rng.choice(WORDS), rng.randrange(3, 24)
    text = word[::-1] if hard else word
    coded = "".join(chr((ord(c) - 65 + shift) % 26 + 65) for c in text)
    return {"text": coded, "backwards": hard}, shift


def check_cipher(shift, answer):
    return is_int(answer) and answer % 26 == shift


def make_tuner(rng, hard):
    target = [rng.randrange(12, 89), rng.randrange(12, 89)]
    if hard:
        target.append(rng.randrange(12, 89))
    return {"target": target}, target


def check_tuner(target, answer):
    return (isinstance(answer, list) and len(answer) == len(target)
            and all(is_int(a) and abs(a - t) <= 3 for a, t in zip(answer, target)))


def press(cells, size, i):
    x, y = i % size, i // size
    for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
        if 0 <= x + dx < size and 0 <= y + dy < size:
            cells[(y + dy) * size + x + dx] ^= 1


def make_lights(rng, hard):
    size = 4 if hard else 3
    while True:
        cells = [0] * (size * size)
        for i in rng.sample(range(size * size), 4 if hard else 3):
            press(cells, size, i)
        if any(cells):
            return {"size": size, "cells": cells}, (size, cells)


def check_lights(secret, answer):
    size, start = secret
    if not isinstance(answer, list) or len(answer) > 500:
        return False
    cells = list(start)
    for i in answer:
        if not is_int(i) or not 0 <= i < size * size:
            return False
        press(cells, size, i)
    return not any(cells)


TRIALS = {
    "sequence": (make_sequence, check_sequence),
    "cipher": (make_cipher, check_cipher),
    "tuner": (make_tuner, check_tuner),
    "lights": (make_lights, check_lights),
}


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def normalise(text):
    """Forgiving comparison: case, accents, punctuation and articles don't matter."""
    text = unicodedata.normalize("NFKD", str(text)).casefold()
    text = "".join(c if c.isalnum() else " " for c in text if not unicodedata.combining(c))
    words = text.split()
    kept = [w for w in words if w not in ("the", "a", "an")]
    return "".join(kept or words)


# --------------------------------------------------------------------- config

class Config:
    def __init__(self, raw):
        for key, default in DEFAULTS.items():
            value = raw.get(key)
            setattr(self, key, default if value is None else value)
        self.questions = []
        for item in self.house_questions or []:
            question = str(item.get("question") or "").strip()
            answers = {normalise(a) for a in str(item.get("answers") or "").split(",")} - {""}
            if question and answers:
                self.questions.append((question, answers))
        self.unifi_url = str(self.unifi_url).strip().rstrip("/")
        if self.unifi_url and "://" not in self.unifi_url:
            self.unifi_url = "https://" + self.unifi_url
        self.unifi_api_key = str(self.unifi_api_key).strip()
        self.skip_phrase = str(self.skip_phrase).strip()

    @classmethod
    def load(cls):
        try:
            return cls(json.loads((DATA / "options.json").read_text()))
        except FileNotFoundError:
            return cls({})

    def trigger(self, event):
        """The Protect webhook trigger for an event. Accepts the bare ID or the whole URL."""
        value = str(getattr(self, f"announce_{event}_id")).strip().rstrip("/")
        return value.rsplit("/", 1)[-1]

    def quiet(self, now=None):
        clock = time.strftime("%H:%M", time.localtime(now))
        start, end = self.quiet_from, self.quiet_until
        return start <= clock < end if start <= end else clock >= start or clock < end

    def minutes(self, level):
        return int(getattr(self, level + "_minutes"))

    def has_gate(self):
        return bool(self.questions) or bool(self.rotating_code)


# --------------------------------------------------------------------- unifi

class UniFiError(Exception):
    pass


class UniFi:
    """The handful of UniFi Network Integration API calls the portal needs."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.site_id = None
        if cfg.unifi_verify_tls:
            self.tls = ssl.create_default_context()
        else:  # UniFi consoles ship with a self-signed certificate
            self.tls = ssl.create_default_context()
            self.tls.check_hostname = False
            self.tls.verify_mode = ssl.CERT_NONE

    def call(self, method, path, body=None, **query):
        if not self.cfg.unifi_url or not self.cfg.unifi_api_key:
            raise UniFiError("The UniFi address or API key is missing")
        url = self.cfg.unifi_url + "/proxy/network/integration" + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(url, method=method, headers={
            "X-API-KEY": self.cfg.unifi_api_key, "Accept": "application/json"})
        if body is not None:
            request.data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
        try:
            context = self.tls if url.startswith("https:") else None
            with urllib.request.urlopen(request, timeout=8, context=context) as reply:
                return json.loads(reply.read() or b"{}")
        except urllib.error.HTTPError as err:
            detail = ""
            try:
                detail = json.loads(err.read()).get("message", "")
            except (ValueError, OSError, AttributeError):
                pass
            if err.code in (401, 403):
                raise UniFiError("UniFi refused the API key") from err
            raise UniFiError(f"UniFi answered {err.code} {detail}".strip()) from err
        except (OSError, ValueError) as err:
            raise UniFiError(f"Can't reach UniFi: {getattr(err, 'reason', err)}") from err

    def site(self):
        if self.site_id:
            return self.site_id
        sites = self.call("GET", "/v1/sites", limit=200).get("data", [])
        wanted = str(self.cfg.unifi_site).casefold()
        for site in sites:
            names = (site.get("name", ""), site.get("internalReference", ""), site.get("id", ""))
            if wanted in (str(n).casefold() for n in names):
                self.site_id = site["id"]
                return self.site_id
        if len(sites) == 1:
            self.site_id = sites[0]["id"]
            return self.site_id
        raise UniFiError(f"No UniFi site called '{self.cfg.unifi_site}'")

    def find(self, mac):
        """The connected client with this MAC address, or None."""
        data = self.call("GET", f"/v1/sites/{self.site()}/clients",
                         filter=f"macAddress.eq('{mac}')", limit=5).get("data", [])
        for client in data:
            if str(client.get("macAddress", "")).lower() == mac:
                return client
        return None

    def detail(self, client_id):
        return self.call("GET", f"/v1/sites/{self.site()}/clients/{client_id}")

    def guests(self):
        """Every guest device connected right now."""
        found = []
        while True:
            page = self.call("GET", f"/v1/sites/{self.site()}/clients",
                             filter="access.type.eq('GUEST')", limit=200, offset=len(found))
            rows = page.get("data", [])
            found += rows
            if not rows or len(found) >= page.get("totalCount", 0):
                return found

    def authorise(self, client_id, minutes):
        body = {"action": "AUTHORIZE_GUEST_ACCESS",
                "timeLimitMinutes": max(1, min(1_000_000, minutes))}
        mbps = int(self.cfg.speed_limit_mbps or 0)
        if mbps > 0:
            body["rxRateLimitKbps"] = body["txRateLimitKbps"] = min(100_000, mbps * 1000)
        reply = self.call("POST", f"/v1/sites/{self.site()}/clients/{client_id}/actions", body)
        return (reply.get("grantedAuthorization") or {}).get("expiresAt")

    def kick(self, client_id):
        self.call("POST", f"/v1/sites/{self.site()}/clients/{client_id}/actions",
                  {"action": "UNAUTHORIZE_GUEST_ACCESS"})


# ------------------------------------------------------------- announcements

def home_assistant(method, path, body=None):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise OSError("not running under Home Assistant")
    request = urllib.request.Request(
        os.environ.get("GAUNTLET_CORE_API", "http://supervisor/core/api") + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as reply:
        return json.loads(reply.read() or b"null")


class Announcer:
    """Fires UniFi Protect automations, which do the talking on a UniFi speaker.

    What is said, by which speaker and how loudly is all set in Protect. The app only
    fires the trigger, through the Protect connection Home Assistant already has.
    """

    EVENTS = ("mistake", "lockout", "win")

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.last = 0.0

    def say(self, event):
        """Announce in the background, so a slow speaker never slows the game."""
        if not self.cfg.trigger(event) or self.cfg.quiet():
            return
        with self.lock:
            if time.time() - self.last < ANNOUNCE_GAP and event != "lockout":
                return
            self.last = time.time()
        threading.Thread(target=self._try, args=(event,), daemon=True).start()

    def _try(self, event):
        try:
            self.fire(event)
        except (OSError, ValueError, LookupError) as err:
            log(f"Could not announce a {event}: {err}")

    def fire(self, event):
        entries = home_assistant("GET", "/config/config_entries/entry?domain=unifiprotect")
        ready = [e["entry_id"] for e in entries if e.get("state") == "loaded"]
        if not ready:
            raise LookupError("Home Assistant isn't connected to UniFi Protect")
        # With several consoles, only the one that knows the trigger does anything.
        failure = None
        for entry in ready:
            try:
                home_assistant("POST", "/services/unifiprotect/trigger_alarm_webhook",
                               {"config_entry_id": entry, "trigger_id": self.cfg.trigger(event)})
            except OSError as err:
                failure = err
            else:
                return
        raise failure


# ---------------------------------------------------------------------- game

class Run:
    def __init__(self, mac, addr, demo):
        self.token = secrets.token_urlsafe(24)
        self.mac, self.addr, self.demo = mac, addr, demo
        self.name = ""
        self.lock = threading.Lock()
        self.touched = time.time()
        self.status = "lobby"   # lobby, playing, earned, online
        self.client_id = None
        self.expires = None
        self.reset()

    def reset(self):
        self.level, self.plan, self.index = None, [], 0
        self.lives, self.stage, self.secret = LIVES, None, None
        self.started = self.seconds = None
        self.asked, self.via_skip, self.signed = set(), False, False


class PlayerError(Exception):
    """Something the guest should be told, in words written for them."""


class Game:
    def __init__(self, cfg, unifi):
        self.cfg, self.unifi = cfg, unifi
        self.rng = random.SystemRandom()
        self.lock = threading.Lock()
        self.runs, self.by_device, self.lockouts = {}, {}, {}
        self.history_path = DATA / "history.json"
        self.history = self._read(self.history_path, [])
        self.failures_path = DATA / "failures.json"
        self.failures = self._read(self.failures_path, [])
        self.announcer = Announcer(cfg)
        # Winners' devices, so a pass can be cancelled when its owner leaves.
        # {mac: {"id", "granted", "ends", "away", "lapsed"}}
        self.passes_path = DATA / "passes.json"
        self.passes = self._read(self.passes_path, {})
        for held in self.passes.values():
            held["away"] = 0  # time the app was off doesn't count as time away
        self.last_watch = None
        key_path = DATA / "code.key"
        if not key_path.exists():
            key_path.write_text(secrets.token_hex(32))
            key_path.chmod(0o600)
        self.code_key = key_path.read_text().strip().encode()

    @staticmethod
    def _read(path, default):
        try:
            value = json.loads(path.read_text())
            return value if isinstance(value, type(default)) else default
        except (OSError, ValueError):
            return default

    # -- rotating code ----------------------------------------------------
    def code(self, offset=0):
        window = int(time.time() // (self.cfg.rotating_code_minutes * 60)) + offset
        digest = hmac.new(self.code_key, str(window).encode(), hashlib.sha256).digest()
        return f"{int.from_bytes(digest[:8], 'big') % 1_000_000:06d}"

    def code_seconds_left(self):
        period = self.cfg.rotating_code_minutes * 60
        return int(period - time.time() % period)

    # -- lockouts ---------------------------------------------------------
    @staticmethod
    def _lock_key(run):
        # If Docker hides the guest's address, fall back to the device address
        # so one unlucky guest can't lock out everybody.
        hidden = run.addr.startswith("172.30.") or run.addr.startswith("127.")
        return run.mac if hidden else run.addr

    def locked_for(self, run):
        until, _ = self.lockouts.get(self._lock_key(run), (0, 0))
        return max(0, int(until - time.time() + 0.999))

    def lock_out(self, run):
        key = self._lock_key(run)
        until, strikes = self.lockouts.get(key, (0, 0))
        if time.time() - until > 3600:
            strikes = 0
        wait = min(600, self.cfg.lockout_seconds * 2 ** strikes)
        self.lockouts[key] = (time.time() + wait, strikes + 1)

    # -- runs -------------------------------------------------------------
    def _prune(self):
        now = time.time()
        for token, run in list(self.runs.items()):
            if now - run.touched > RUN_TTL:
                self._forget(token)
        while len(self.runs) >= MAX_RUNS:
            self._forget(min(self.runs, key=lambda t: self.runs[t].touched))
        self.lockouts = {k: v for k, v in self.lockouts.items() if now - v[0] < 3600}

    def _forget(self, token):
        run = self.runs.pop(token)
        self.by_device.pop((run.mac, run.addr, run.demo), None)

    def hello(self, mac, addr, demo=False):
        if demo:
            mac = "00:00:00:00:00:00"
        mac = str(mac or "").strip().lower().replace("-", ":")
        if not MAC_RE.match(mac):
            raise PlayerError("Open this page by joining the guest WiFi. "
                              "It needs to know which device to let in.")
        client = None if demo else self._find_client(mac)
        with self.lock:
            self._prune()
            run = self.by_device.get((mac, addr, demo))
            if run is None:
                run = Run(mac, addr, demo)
                self.runs[run.token] = run
                self.by_device[(mac, addr, demo)] = run
        with run.lock:
            run.touched = time.time()
            if client:
                run.client_id = client["id"]
                run.name = str(client.get("name") or "")[:60]
                access = client.get("access") or {}
                if access.get("authorized"):
                    if run.status in ("lobby", "earned"):
                        if run.status == "lobby":
                            run.reset()
                        run.status = "online"
                        run.expires = self._expiry(client["id"])
                elif run.status == "online":
                    run.reset()
                    run.status = "lobby"
            return self.view(run)

    def _find_client(self, mac):
        for attempt in range(4):  # a phone that has only just joined can take a moment
            client = self.unifi.find(mac)
            if client:
                kind = (client.get("access") or {}).get("type")
                if kind != "GUEST":
                    raise PlayerError("This device is on the normal WiFi, so there's nothing "
                                      "to unlock. You should already be online.")
                return client
            if attempt < 3:
                time.sleep(1)
        raise PlayerError("The network can't see your device yet. "
                          "Turn WiFi off and on, then join again.")

    def _expiry(self, client_id):
        try:
            access = self.unifi.detail(client_id).get("access") or {}
            return (access.get("authorization") or {}).get("expiresAt")
        except UniFiError:
            return None

    def run(self, token, demo):
        run = self.runs.get(str(token))
        if run is None or run.demo != demo:
            raise PlayerError("That game has timed out. Reload the page to start again.")
        run.touched = time.time()
        return run

    # -- moves ------------------------------------------------------------
    def start(self, run, level):
        if level not in LEVELS:
            raise PlayerError("Pick a speed first.")
        if not self.cfg.has_gate():
            raise PlayerError("The host hasn't finished setting this up yet.")
        if self.locked_for(run) or run.status in ("playing", "earned"):
            return
        run.reset()
        spec = LEVELS[level]
        run.level, run.started, run.status = level, time.time(), "playing"
        kinds = self.rng.sample(list(TRIALS), spec["trials"])
        gates = (["code"] if self.cfg.rotating_code else []) + ["house"] * len(self.cfg.questions)
        run.plan = kinds + gates[:spec["gates"]]
        self._deal(run)

    def _deal(self, run):
        kind = run.plan[run.index]
        if kind == "house":
            fresh = [i for i in range(len(self.cfg.questions)) if i not in run.asked]
            if not fresh:
                run.asked.clear()
                fresh = list(range(len(self.cfg.questions)))
            pick = self.rng.choice(fresh)
            run.asked.add(pick)
            data, run.secret = {"question": self.cfg.questions[pick][0]}, pick
        elif kind == "code":
            data, run.secret = {}, None
        else:
            data, run.secret = TRIALS[kind][0](self.rng, LEVELS[run.level]["hard"])
        run.stage = {"id": secrets.token_hex(6), "kind": kind, "data": data, "dealt": time.time()}

    def _correct(self, run, answer):
        kind = run.stage["kind"]
        if kind == "house":
            return normalise(answer) in self.cfg.questions[run.secret][1]
        if kind == "code":
            given = re.sub(r"\D", "", str(answer))
            return any(hmac.compare_digest(given, self.code(o)) for o in (0, -1))
        return TRIALS[kind][1](run.secret, answer)

    def answer(self, run, stage_id, answer):
        """Returns True, False, or None if the answer was not judged."""
        if run.status != "playing" or stage_id != run.stage["id"]:
            return None  # a double tap or a stale page: just send the current state
        kind = run.stage["kind"]
        if kind in TRIALS and time.time() - run.stage["dealt"] < MIN_TRIAL_SECONDS:
            raise PlayerError("Nobody is that fast. Try again.")
        if self._correct(run, answer):
            run.index += 1
            if run.index == len(run.plan):
                self._win(run)
            else:
                self._deal(run)
            return True
        run.lives -= 1
        question = run.stage["data"].get("question", "")
        self._failed(run, kind, answer if kind in ("house", "code") else "", question, run.lives <= 0)
        if run.lives <= 0:
            self.lock_out(run)
            run.reset()
            run.status = "lobby"
        else:
            self._deal(run)
        return False

    def skip(self, run, phrase):
        if not self.cfg.skip_phrase or run.status in ("earned", "online"):
            return None
        if self.locked_for(run):
            raise PlayerError("Wait for the timer, then try again.")
        if not hmac.compare_digest(normalise(phrase).encode(),
                                   normalise(self.cfg.skip_phrase).encode()):
            # The guess itself isn't kept: a near miss would give the phrase away.
            self._failed(run, "skip", "", "", True)
            self.lock_out(run)
            run.reset()
            run.status = "lobby"
            return False
        run.reset()
        run.level, run.started, run.via_skip = "broadband", time.time(), True
        self._win(run)
        return True

    def _win(self, run):
        run.seconds = int(time.time() - run.started)
        run.status, run.stage, run.secret = "earned", None, None
        self.lockouts.pop(self._lock_key(run), None)
        self.claim(run)

    def claim(self, run):
        """Turn a win into internet access. Safe to retry if UniFi is having a moment."""
        if run.status != "earned":
            return
        minutes = self.cfg.minutes(run.level)
        if run.demo:
            run.expires = stamp(time.time() + minutes * 60)
        else:
            try:
                run.expires = (self.unifi.authorise(run.client_id, minutes)
                               or stamp(time.time() + minutes * 60))
            except UniFiError as err:
                log(f"Could not let {run.mac} online: {err}")
                return
            log(f"{run.mac} is online for {minutes} minutes ({run.level})")
            self.announcer.say("win")
            if self.cfg.replay_on_reconnect:
                self._hold(run, minutes)
            self._remember({"at": int(time.time()), "mac": run.mac, "level": run.level,
                            "seconds": run.seconds, "skip": run.via_skip, "initials": ""})
        run.status = "online"

    # -- leaving and coming back --------------------------------------------
    def watch(self, now=None):
        """One look at who is connected. Cancels the pass of anyone away too long.

        Time away only adds up between successful looks, so an outage or a restart
        never costs a guest their pass.
        """
        now = now or time.time()
        with self.lock:
            if not self.passes:
                self.last_watch = now
                return
        here = {str(g.get("macAddress", "")).lower(): g for g in self.unifi.guests()}
        gap = 0 if self.last_watch is None else min(now - self.last_watch, WATCH_SECONDS * 2)
        self.last_watch = now
        cancel, changed = [], False
        with self.lock:
            for mac, held in list(self.passes.items()):
                guest = here.get(mac)
                if held["granted"] >= now:
                    continue  # won while we were looking, so this list is out of date
                if now > held["ends"]:
                    del self.passes[mac]
                    changed = True
                elif guest is None:
                    held["away"] += gap
                    if not held["lapsed"] and held["away"] >= self.cfg.away_minutes * 60:
                        held["lapsed"] = changed = True
                        cancel.append((mac, held["id"], False))
                elif not (guest.get("access") or {}).get("authorized"):
                    del self.passes[mac]
                    changed = True
                elif held["lapsed"]:
                    cancel.append((mac, guest["id"], True))
                else:
                    held["away"], held["id"] = 0, guest["id"]
            if changed:
                self._save_passes()
        for mac, client_id, back in cancel:
            try:
                self.unifi.kick(client_id)
                log(f"{mac} was away too long, so its pass is cancelled")
            except UniFiError as err:
                # UniFi may not act on a device that isn't connected. The pass stays
                # marked as lapsed, so it is cancelled the moment the device returns.
                if back:
                    log(f"Could not cancel the pass for {mac}, will retry: {err}")

    def _hold(self, run, minutes):
        with self.lock:
            now = time.time()
            self.passes[run.mac] = {"id": run.client_id, "granted": now, "ends": now + minutes * 60,
                                    "away": 0, "lapsed": False}
            self._save_passes()

    def _save_passes(self):
        self._write(self.passes_path, self.passes)

    # -- scores -----------------------------------------------------------
    def _remember(self, entry):
        with self.lock:
            self.history = (self.history + [entry])[-200:]
            self._save()

    def _failed(self, run, kind, guess, question, locked):
        if run.demo:
            return
        guess = "".join(c for c in str(guess) if c.isprintable())[:60]
        entry = {"at": int(time.time()), "mac": run.mac, "name": run.name, "kind": kind,
                 "guess": guess, "question": question[:120], "locked": locked}
        with self.lock:
            self.failures = (self.failures + [entry])[-200:]
            self._write(self.failures_path, self.failures)
        log(f"Failed attempt by {run.name or run.mac}: {kind}" + (f", guessed {guess!r}" if guess else "")
            + (", locked out" if locked else ""))
        self.announcer.say("lockout" if locked else "mistake")

    def _save(self):
        self._write(self.history_path, self.history)

    @staticmethod
    def _write(path, value):
        temp = path.with_suffix(".tmp")
        try:
            temp.write_text(json.dumps(value))
            temp.replace(path)
        except OSError as err:
            log(f"Could not save {path.name}: {err}")

    def sign(self, run, initials):
        initials = re.sub(r"[^A-Z0-9]", "", str(initials).upper())[:3]
        if run.status != "online" or run.seconds is None or run.via_skip or not initials:
            return
        run.signed = True
        if run.demo:
            return
        with self.lock:
            for entry in reversed(self.history):
                if entry["mac"] == run.mac:
                    entry["initials"] = initials
                    break
            self._save()

    def best(self, level):
        rows = [e for e in self.history if e["level"] == level and e["initials"] and not e["skip"]]
        rows.sort(key=lambda e: e["seconds"])
        return [{"initials": e["initials"], "seconds": e["seconds"]} for e in rows[:5]]

    # -- what the browser sees --------------------------------------------
    def view(self, run):
        view = {
            "token": run.token, "demo": run.demo, "status": run.status,
            "title": self.cfg.portal_title, "ready": self.cfg.has_gate(),
            "canSkip": bool(self.cfg.skip_phrase), "lives": run.lives,
            "lockedFor": self.locked_for(run),
            "levels": [{"id": k, "name": v["name"], "hard": v["hard"],
                        "trials": v["trials"], "minutes": self.cfg.minutes(k)}
                       for k, v in LEVELS.items()],
        }
        if run.status == "playing":
            view["stage"] = {"id": run.stage["id"], "kind": run.stage["kind"],
                             "data": run.stage["data"], "index": run.index,
                             "total": len(run.plan)}
        if run.status == "playing":
            view["elapsed"] = int(time.time() - run.started)
        if run.status in ("earned", "online"):
            view.update(away=self.cfg.away_minutes if self.cfg.replay_on_reconnect else 0,
                        seconds=run.seconds, expires=run.expires, signed=run.signed,
                        canSign=run.seconds is not None and not run.via_skip,
                        level=run.level, best=self.best(run.level) if run.level else [])
        return view

    def status(self):
        """Everything the host panel shows."""
        result = {"title": self.cfg.portal_title, "ssid": self.cfg.guest_ssid,
                  "questions": len(self.cfg.questions), "codeOn": bool(self.cfg.rotating_code),
                  "ready": self.cfg.has_gate(), "unifi": True, "error": None,
                  "away": self.cfg.away_minutes if self.cfg.replay_on_reconnect else 0,
                  "guests": [], "playing": 0, "waiting": 0}
        if self.cfg.rotating_code:
            result.update(code=self.code(), codeLeft=self.code_seconds_left())
        try:
            for guest in self.unifi.guests():
                if not (guest.get("access") or {}).get("authorized"):
                    result["waiting"] += 1
                    continue
                result["guests"].append({"id": guest["id"], "name": guest.get("name") or "Unnamed device",
                                         "ip": guest.get("ipAddress")})
        except UniFiError as err:
            result.update(unifi=False, error=str(err))
        with self.lock:
            result["playing"] = sum(r.status == "playing" and not r.demo for r in self.runs.values())
            result["failures"] = list(reversed(self.failures[-20:]))
            result["announce"] = {e: bool(self.cfg.trigger(e)) for e in Announcer.EVENTS}
            result["quiet"] = [self.cfg.quiet_from, self.cfg.quiet_until, self.cfg.quiet()]
            result["wins"] = [
                {k: e[k] for k in ("at", "level", "seconds", "skip", "initials")}
                for e in reversed(self.history[-12:])]
        return result


def stamp(when):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


# ---------------------------------------------------------------------- http

class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address, handler, game):
        self.game = game
        self.slots = threading.BoundedSemaphore(64)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    timeout = 15
    server_version, sys_version = "Gauntlet", ""

    def log_message(self, *args):
        pass

    def send(self, status, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = (json.dumps(body) if kind == "application/json" else body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                         "base-uri 'none'; form-action 'none'" + self.frame_policy)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    frame_policy = ""

    def page(self, name, kind="text/html"):
        self.send(200, (HERE / "web" / name).read_bytes(), kind)

    def body(self):
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > MAX_BODY:
            raise PlayerError("That request didn't make sense.")
        # A JSON content type can't be sent cross-site without permission.
        if "application/json" not in self.headers.get("Content-Type", ""):
            raise PlayerError("That request didn't make sense.")
        try:
            data = json.loads(self.rfile.read(int(length)))
        except ValueError as err:
            raise PlayerError("That request didn't make sense.") from err
        if not isinstance(data, dict):
            raise PlayerError("That request didn't make sense.")
        return data

    def play(self, action, demo):
        """The game API, shared by the real portal and the host's practice mode."""
        game = self.server.game
        try:
            data = self.body()
            if action == "hello":
                return self.send(200, game.hello(data.get("mac"), self.client_address[0], demo))
            run = game.run(data.get("token"), demo)
            with run.lock:
                verdict = None
                if action == "start":
                    game.start(run, data.get("level"))
                elif action == "answer":
                    verdict = game.answer(run, data.get("stage"), data.get("answer"))
                elif action == "skip":
                    verdict = game.skip(run, data.get("phrase", ""))
                elif action == "claim":
                    game.claim(run)
                elif action == "sign":
                    game.sign(run, data.get("initials", ""))
                elif action == "again":
                    if run.status == "online":
                        run.reset()
                        run.status = "lobby"
                else:
                    return self.send(404, {"error": "Not found"})
                view = game.view(run)
            view["verdict"] = verdict
            return self.send(200, view)
        except PlayerError as err:
            return self.send(400, {"error": str(err)})
        except UniFiError as err:
            log(f"Portal problem: {err}")
            return self.send(503, {"error": "The WiFi is having trouble talking to itself. "
                                            "Give it a minute, then try again."})


class GuestHandler(Handler):
    frame_policy = "; frame-ancestors 'none'"

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/healthz":
            return self.send(200, {"ok": True})
        if path == "/" or re.match(r"^/guest/s/[^/]+/?$", path):
            return self.page("game.html")
        return self.send(404, "Not found", "text/plain")

    do_HEAD = do_GET

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/"):
            return self.play(path[5:], demo=False)
        return self.send(404, {"error": "Not found"})


class AdminHandler(Handler):
    def allowed(self):
        if self.client_address[0] in ADMIN_ALLOWED:
            return True
        self.send(403, "Open this from Home Assistant.", "text/plain")
        return False

    def do_GET(self):
        if not self.allowed():
            return
        path = urllib.parse.urlsplit(self.path).path
        pages = {"/": ("panel.html", "text/html"), "/poster": ("poster.html", "text/html"),
                 "/play": ("game.html", "text/html"),
                 "/qrcode.js": ("qrcode.js", "text/javascript")}
        if path in pages:
            return self.page(*pages[path])
        if path == "/api/status":
            return self.send(200, self.server.game.status())
        return self.send(404, "Not found", "text/plain")

    def do_POST(self):
        if not self.allowed():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/announce":
            try:
                event = self.body().get("event")
                if event not in Announcer.EVENTS or not self.server.game.cfg.trigger(event):
                    raise PlayerError("That announcement isn't set up.")
                self.server.game.announcer.fire(event)
                return self.send(200, {"ok": True})
            except (PlayerError, OSError, ValueError, LookupError) as err:
                return self.send(400, {"error": str(err)})
        if path == "/api/kick":
            try:
                client = str(self.body().get("id", ""))
                if not re.fullmatch(r"[0-9a-fA-F-]{8,64}", client):
                    raise PlayerError("Unknown device.")
                self.server.game.unifi.kick(client)
                return self.send(200, {"ok": True})
            except (PlayerError, UniFiError) as err:
                return self.send(400, {"error": str(err)})
        if path.startswith("/demo/"):
            return self.play(path[6:], demo=True)
        return self.send(404, {"error": "Not found"})


# ---------------------------------------------------------------------- main

def publish_code(game):
    """Keep sensor.wifi_gauntlet_code fresh so any dashboard can show it."""
    failing = False
    while True:
        try:
            home_assistant("POST", "/states/sensor.wifi_gauntlet_code", {
                "state": game.code(), "attributes": {
                    "friendly_name": "WiFi Gauntlet code", "icon": "mdi:wifi-lock"}})
            failing = False
        except (OSError, ValueError) as err:
            if not failing:
                log(f"Could not update the code sensor: {err}")
            failing = True
        time.sleep(min(30, game.code_seconds_left() + 1))


def keep_watch(game):
    failing = False
    while True:
        time.sleep(WATCH_SECONDS)
        try:
            game.watch()
            failing = False
        except Exception as err:  # this thread must outlive any surprise
            if not failing:
                log(f"Can't check who has left: {err}")
            failing = True


def self_test():
    rng = random.Random(1)
    for hard in (False, True):
        for _ in range(200):
            _, seq = make_sequence(rng, hard)
            assert check_sequence(seq, list(seq)) and not check_sequence(seq, seq[:-1])
            public, shift = make_cipher(rng, hard)
            plain = "".join(chr((ord(c) - 65 - shift) % 26 + 65) for c in public["text"])
            assert (plain[::-1] if hard else plain) in WORDS
            assert check_cipher(shift, shift) and not check_cipher(shift, shift + 1)
            _, target = make_tuner(rng, hard)
            assert check_tuner(target, [t + 3 for t in target])
            assert not check_tuner(target, [t + 4 for t in target])
            public, secret = make_lights(rng, hard)
            assert any(public["cells"]) and not check_lights(secret, [])
    assert normalise("The Café!") == normalise("cafe")
    for name in ("game.html", "panel.html", "poster.html", "qrcode.js"):
        assert (HERE / "web" / name).stat().st_size
    print("self-test ok")


def main():
    if "--self-test" in sys.argv:
        return self_test()
    cfg = Config.load()
    game = Game(cfg, UniFi(cfg))
    if not cfg.has_gate():
        log("WARNING: no house questions or rotating code set. Nobody can get online yet.")
    try:
        game.unifi.site()
        log("Connected to UniFi")
    except UniFiError as err:
        log(f"WARNING: {err}")
    if cfg.rotating_code:
        threading.Thread(target=publish_code, args=(game,), daemon=True).start()
    if cfg.replay_on_reconnect:
        threading.Thread(target=keep_watch, args=(game,), daemon=True).start()
    admin = Server(("", ADMIN_PORT), AdminHandler, game)
    threading.Thread(target=admin.serve_forever, daemon=True).start()
    log(f"Portal listening on {GUEST_PORT}, host panel on {ADMIN_PORT}")
    Server(("", GUEST_PORT), GuestHandler, game).serve_forever()


if __name__ == "__main__":
    main()
