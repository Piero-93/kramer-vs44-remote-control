#!/usr/bin/env python3
#
# Part of kramer-vs44-remote-control. Copyright (C) 2026 Piero Biagini.
# Licensed under the GNU GPL v3 or later. See LICENSE for details.
"""HTTP layer checks for kramer_server.py: no matrix, no network beyond loopback.

The device link is replaced by a stub that records what was asked of it, so the
routes, the validation, the label round-trip, the token gate and the event stream
can be exercised without hardware. Exits non-zero if any check fails.
"""

import contextlib
import http.client
import io as _io
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import mkdtemp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import kramer_server as ks

# Never touch the real configuration file.
ks.CONFIG_PATH = Path(mkdtemp()) / "kramer_gui_config.json"

results = []


def check(name, got, want):
    results.append((got == want, f"{name:46s} got={got!r} want={want!r}"))


class FakeProto:
    """Stands in for Protocol2000. Records commands, replies like the device."""
    name = "Protocol 2000"

    def __init__(self):
        self.switches = []
        self.recalls = []
        self.stores = []
        self.deletes = []
        self.defined = {4}
        self.routing = {1: 1, 2: 2, 3: 0, 4: 0}
        self.locks = []
        self.locked = False

    def switch(self, inp, out):
        self.switches.append((inp, out))
        for o in (range(1, 5) if out == 0 else [out]):
            self.routing[o] = inp
        return [{"raw": "41 82 83 81", "from_device": True, "instr": 1,
                 "input": inp, "output": out, "machine": 1}]

    def preset_recall(self, n):
        self.recalls.append(n)
        self.routing = {1: 4, 2: 4, 3: 4, 4: 4}

    def preset_store(self, n):
        self.stores.append(n)
        self.defined.add(n)

    def preset_delete(self, n):
        self.deletes.append(n)
        self.defined.discard(n)

    def preset_defined(self, n):
        return n in self.defined

    def lock_front_panel(self, locked=True):
        self.locks.append(locked)
        self.locked = locked

    def is_locked(self):
        return self.locked

    def status(self):
        return dict(self.routing)


class FakeLink:
    """Same surface as DeviceLink, without a socket."""

    def __init__(self):
        self.proto = FakeProto()
        self.routing = self.proto.status()
        self.presets = {n: n in self.proto.defined for n in range(1, 9)}
        self.connected = True
        self.detail = "TCP 10.0.0.1:5000"
        self.error = None
        self.fail_with = None
        self.locked = self.proto.locked
        self.active_preset = None

    def call(self, fn, timeout=10.0):
        if self.fail_with:
            raise self.fail_with
        if not self.connected:
            raise ConnectionError("not connected to the matrix")
        return fn(self.proto)

    # Real implementation, borrowed so the occupancy refresh is exercised rather
    # than faked away.
    store_preset = ks.DeviceLink.store_preset
    delete_preset = ks.DeviceLink.delete_preset
    _read_presets = staticmethod(ks.DeviceLink._read_presets)
    # Borrowed for the same reason: the read-back after the write is the part
    # worth exercising, and faking it here would test the fake.
    set_lock = ks.DeviceLink.set_lock

    def snapshot(self):
        return {"connected": self.connected, "detail": self.detail,
                "protocol": self.proto.name if self.connected else None,
                "routing": {str(o): i for o, i in sorted(self.routing.items())},
                "presets": {str(n): v for n, v in sorted(self.presets.items())},
                "active_preset": self.active_preset,
                "locked": self.locked,
                "error": self.error}


link = FakeLink()
server = ks.Server(("127.0.0.1", 0), link)
link.on_change = server.publish_state
base = f"http://127.0.0.1:{server.server_address[1]}"
threading.Thread(target=server.serve_forever, daemon=True).start()


def request(method, path, body=None, headers=None, timeout=5):
    """Returns (status, parsed-json-or-raw-text)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers=headers or {})
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read().decode()
            status = res.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode(), e.code
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw


def raw_body(path, timeout=5):
    with urllib.request.urlopen(base + path, timeout=timeout) as res:
        return res.status, res.headers.get("Content-Type"), res.read()


def unfollowed(path, headers=None, timeout=5):
    """Status and headers of a GET, without chasing a redirect: urlopen() would
    follow the 303 and hand back the answer to a different request, which is the
    very thing under test. Returns (status, headers)."""
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1],
                                      timeout=timeout)
    try:
        conn.request("GET", path, headers=headers or {})
        res = conn.getresponse()
        res.read()
        return res.status, res.headers
    finally:
        conn.close()


# --- state ----------------------------------------------------------------- #
status, payload = request("GET", "/api/state")
check("GET /api/state", status, 200)
check("state reports the routing", payload["routing"],
      {"1": 1, "2": 2, "3": 0, "4": 0})
check("state reports the protocol", payload["protocol"], "Protocol 2000")

# --- the page -------------------------------------------------------------- #
status, ctype, body = raw_body("/")
check("GET / serves the page", status, 200)
check("as HTML", ctype, "text/html; charset=utf-8")
check("and it is the real page", b"<title>Kramer VS-44HN</title>" in body, True)

# The page must fetch nothing from anywhere: no CDN, no font, no analytics. The
# XML namespace of the inline SVG icon is exempt because it is an identifier, not
# an address - browsers never request it - and SVG will not parse without it.
fetchable = (body.replace(b"http://127.0.0.1", b"")
                 .replace(b"http://www.w3.org/2000/svg", b""))
check("no external request in the page", b"http://" in fetchable, False)
check("and none over TLS either", b"https://" in fetchable, False)

# --- routing --------------------------------------------------------------- #
status, payload = request("POST", "/api/route", {"input": 3, "output": 2})
check("POST /api/route", status, 200)
check("the command reached the device", link.proto.switches[-1], (3, 2))
check("the answer carries the new routing", payload["routing"]["2"], 3)

status, payload = request("POST", "/api/route", {"input": 1, "output": 0})
check("output 0 means every output", status, 200)
check("and all four are updated", payload["routing"],
      {"1": 1, "2": 1, "3": 1, "4": 1})

# --- routing: rejected input ----------------------------------------------- #
before = len(link.proto.switches)
for body, expected in (
        ({"input": 2, "output": 9}, '"output" must be between 0 and 4'),
        ({"input": -1, "output": 2}, '"input" must be between 0 and 4'),
        ({"input": "2", "output": 2}, '"input" must be an integer'),
        ({"input": True, "output": 2}, '"input" must be an integer'),
        ({"input": 2}, 'missing "output"'),
        ({}, 'missing "input"')):
    status, payload = request("POST", "/api/route", body)
    check(f"rejected {json.dumps(body)}", (status, payload.get("error")),
          (400, expected))
check("nothing was sent to the device", len(link.proto.switches), before)

# --- presets --------------------------------------------------------------- #
status, payload = request("POST", "/api/preset/3/recall")
check("POST /api/preset/3/recall", status, 200)
check("the preset reached the device", link.proto.recalls[-1], 3)
check("the routing was read back", payload["routing"],
      {"1": 4, "2": 4, "3": 4, "4": 4})

for n, code in ((0, 400), (9, 400), (99, 400)):
    status, payload = request("POST", f"/api/preset/{n}/recall")
    check(f"preset {n} rejected", status, code)

# --- state reports which slots hold a layout ------------------------------- #
status, payload = request("GET", "/api/state")
check("occupied slots are reported", payload["presets"]["4"], True)
check("empty ones too", payload["presets"]["1"], False)
check("preset changes are off by default",
      payload["allow_preset_changes"], False)
# Sent under the old name too, so a page loaded before an upgrade keeps working
# until it is reloaded. It must never disagree with the current one.
check("and the deprecated key agrees with it",
      payload["allow_preset_store"], payload["allow_preset_changes"])

# --- storing is refused unless the service was started for it -------------- #
status, payload = request("POST", "/api/preset/2/store")
check("store refused with 403", status, 403)
check("with an actionable message",
      "--allow-preset-changes" in payload["error"], True)
check("and nothing reached the device", link.proto.stores, [])

server.allow_preset_changes = True
status, payload = request("GET", "/api/state")
check("the capability is advertised", payload["allow_preset_changes"], True)
check("under the deprecated key as well", payload["allow_preset_store"], True)

status, payload = request("POST", "/api/preset/2/store")
check("POST /api/preset/2/store", status, 200)
check("the store reached the device", link.proto.stores, [2])
check("and the slot now shows as occupied", payload["presets"]["2"], True)
check("while the others are unchanged", payload["presets"]["1"], False)
check("an occupied slot stays occupied", payload["presets"]["4"], True)

for n in (0, 9, 99):
    status, payload = request("POST", f"/api/preset/{n}/store")
    check(f"store into preset {n} rejected", status, 400)
check("still only one store happened", link.proto.stores, [2])

link.connected = False
status, payload = request("POST", "/api/preset/3/store")
check("store with no link is 503", status, 503)
link.connected = True
check("and it never reached the device", link.proto.stores, [2])
server.allow_preset_changes = False

# --- emptying a slot sits behind the same gate as filling one -------------- #
# One flag answers one question - may this service change what the hardware
# holds - and a wipe is that same change, not a milder one. This is the check
# that goes red if someone ever decides a delete is harmless enough to ungate.
status, payload = request("POST", "/api/preset/4/delete")
check("delete refused with 403", status, 403)
check("and names the flag to set",
      "--allow-preset-changes" in payload["error"], True)
check("and nothing reached the device", link.proto.deletes, [])

server.allow_preset_changes = True
status, payload = request("POST", "/api/preset/4/delete")
check("POST /api/preset/4/delete", status, 200)
check("the delete reached the device", link.proto.deletes, [4])
check("and the slot now reads as empty", payload["presets"]["4"], False)
check("while another occupied slot is untouched", payload["presets"]["2"], True)

status, payload = request("POST", "/api/preset/4/delete")
check("emptying an empty slot is accepted", status, 200)
check("and leaves it empty", payload["presets"]["4"], False)

for n in (0, 9, 99):
    status, payload = request("POST", f"/api/preset/{n}/delete")
    check(f"delete of preset {n} rejected", status, 400)
check("and no out-of-range slot reached the device", link.proto.deletes, [4, 4])

link.connected = False
status, payload = request("POST", "/api/preset/5/delete")
check("delete with no link is 503, not 403", status, 503)
link.connected = True
server.allow_preset_changes = False

# --- which preset the routing came from ------------------------------------ #
# Only ever set from something this service watched happen. It is never derived
# by comparing the routing against remembered contents, because the device
# cannot be asked what a preset holds - so "nothing" here means "not known",
# which is a different claim from "none of them".
link.active_preset = None
status, payload = request("GET", "/api/state")
check("nothing is claimed before anything is seen",
      payload["active_preset"], None)

status, payload = request("POST", "/api/preset/3/recall")
check("a recall names the slot in effect", payload["active_preset"], 3)

status, payload = request("POST", "/api/route", {"input": 1, "output": 2})
check("and any switch drops it back to not-known",
      payload["active_preset"], None)

server.allow_preset_changes = True
status, payload = request("POST", "/api/preset/6/store")
check("a store puts that slot in effect", payload["active_preset"], 6)
status, payload = request("POST", "/api/preset/6/delete")
check("emptying the slot in effect clears it", payload["active_preset"], None)

request("POST", "/api/preset/3/recall")
status, payload = request("POST", "/api/preset/5/delete")
check("emptying a different slot leaves it alone",
      payload["active_preset"], 3)
server.allow_preset_changes = False
link.active_preset = None

# --- the front-panel lock, and the one-way gate in front of it ------------- #
# The property being pinned here is the asymmetry, not the plumbing: locking is
# refused without the flag, unlocking is refused NEVER. A panel locked from a
# browser by somebody who then walks away leaves whoever is at the machine with
# dead buttons, and the way back must not depend on how this service was
# started. If a later change makes the gate symmetrical "for consistency", these
# are the checks that must go red.
status, payload = request("GET", "/api/state")
check("locking is off by default", payload["allow_panel_lock"], False)
check("and the panel state is reported", payload["locked"], False)

status, payload = request("POST", "/api/lock", {"locked": True})
check("locking refused with 403", status, 403)
check("with an actionable message", "--allow-panel-lock" in payload["error"], True)
check("and nothing reached the device", link.proto.locks, [])

# The gate lets this through even though the flag is off. It fails later, or
# not at all - but it is never refused here.
status, payload = request("POST", "/api/lock", {"locked": False})
check("UNLOCKING is allowed without the flag", status, 200)
check("and it did reach the device", link.proto.locks, [False])

server.allow_panel_lock = True
status, payload = request("GET", "/api/state")
check("the capability is advertised", payload["allow_panel_lock"], True)

status, payload = request("POST", "/api/lock", {"locked": True})
check("POST /api/lock locks", status, 200)
check("the device was told", link.proto.locks, [False, True])
# Read back from the device rather than echoed from the request: the answer to
# "do the buttons work" has to come from the machine.
check("and the state comes back locked", payload["locked"], True)

status, payload = request("POST", "/api/lock", {"locked": False})
check("and unlocks again", payload["locked"], False)

for body, why in (({}, "an empty object"),
                  ({"locked": "si"}, "a string"),
                  ({"locked": 1}, "a number"),
                  ({"locked": None}, "null")):
    status, payload = request("POST", "/api/lock", body)
    check(f"{why} is rejected with 400", status, 400)
check("and none of those reached the device", link.proto.locks, [False, True, False])

link.connected = False
status, payload = request("POST", "/api/lock", {"locked": False})
check("unlocking with no link is 503, not 403", status, 503)
link.connected = True
server.allow_panel_lock = False

# --- labels ---------------------------------------------------------------- #
status, payload = request("GET", "/api/labels")
check("GET /api/labels falls back to defaults", payload["inputs"],
      ["IN 1", "IN 2", "IN 3", "IN 4"])

new = {"inputs": ["Desktop", "Laptop A", "Laptop B", "Spare"]}
status, payload = request("PUT", "/api/labels", new)
check("PUT /api/labels", status, 200)
check("names are returned", payload["inputs"], new["inputs"])
check("names are persisted",
      json.loads(ks.CONFIG_PATH.read_text(encoding="utf-8"))["inputs"],
      new["inputs"])
check("untouched groups keep their defaults", payload["outputs"],
      ["OUT 1", "OUT 2", "OUT 3", "OUT 4"])

# The Tkinter GUI owns other keys in the same file: writing labels must not
# remove them, which is the whole point of the read-modify-write.
data = json.loads(ks.CONFIG_PATH.read_text(encoding="utf-8"))
data["host"] = "192.168.1.99"
data["autorefresh_interval"] = 60
ks.CONFIG_PATH.write_text(json.dumps(data), encoding="utf-8")
request("PUT", "/api/labels", {"outputs": ["Left", "Right", "Wing", "Spare"]})
after = json.loads(ks.CONFIG_PATH.read_text(encoding="utf-8"))
check("foreign keys survive a label write", after.get("host"), "192.168.1.99")
check("and so do their values", after.get("autorefresh_interval"), 60)
check("while the labels did change", after["outputs"][0], "Left")

for body, expected in (
        ({"inputs": ["a", "b"]}, '"inputs" must be a list of 4 names'),
        ({"inputs": [1, 2, 3, 4]}, '"inputs" must contain strings only'),
        ({"nothing": []}, "nothing to update: expected inputs, outputs "
                          "or presets")):
    status, payload = request("PUT", "/api/labels", body)
    check(f"rejected labels {json.dumps(body)}",
          (status, payload.get("error")), (400, expected))

status, payload = request("PUT", "/api/labels",
                          {"presets": ["  padded  "] + ["x"] * 7})
check("a name is trimmed", payload["presets"][0], "padded")
status, payload = request("PUT", "/api/labels", {"inputs": ["y" * 100] + ["x"] * 3})
check("and capped in length", len(payload["inputs"][0]), 40)

# --- a client that goes away is not a traceback ---------------------------- #
# The container's own health check causes this every thirty seconds: it reads
# the answer and exits without closing, so the socket is reset and the next read
# on that keep-alive connection fails. Measured on the NAS minutes after a
# restart: two stack traces out of three probes, forty of fifty-one log lines.
# A headless service has only its log, and this buries it - while anything that
# is NOT a peer disappearing still has to come through, or a real bug goes quiet.
for error, quiet in ((ConnectionResetError(104, "reset by peer"), True),
                     (BrokenPipeError(32, "broken pipe"), True),
                     (ConnectionAbortedError(103, "aborted"), True),
                     (TimeoutError("timed out"), True),
                     (ValueError("a real bug"), False)):
    captured = _io.StringIO()
    try:
        raise error
    except Exception:
        with contextlib.redirect_stderr(captured):
            server.handle_error(None, ("127.0.0.1", 40322))
    name = type(error).__name__
    check(f"{name} is {'passed over' if quiet else 'still reported'}",
          captured.getvalue() == "", quiet)

# --- unknown routes -------------------------------------------------------- #
status, payload = request("GET", "/api/nope")
check("unknown GET is 404", status, 404)
status, payload = request("POST", "/api/nope")
check("unknown POST is 404", status, 404)
status, payload = request("PUT", "/api/nope")
check("unknown PUT is 404", status, 404)

# --- the link being down --------------------------------------------------- #
link.connected = False
status, payload = request("POST", "/api/route", {"input": 1, "output": 1})
check("a switch with no link is 503", status, 503)
status, payload = request("GET", "/api/state")
check("but the state is still served", status, 200)
check("and reports the truth", payload["connected"], False)
link.connected = True

link.fail_with = TimeoutError("the matrix did not answer within 10 s")
status, payload = request("POST", "/api/route", {"input": 1, "output": 1})
check("a timeout is 504", status, 504)
link.fail_with = None

# --- the token gate -------------------------------------------------------- #
server.token = "s3cr3t"
status, payload = request("GET", "/api/state")
check("no token is refused", status, 401)
status, payload = request("GET", "/api/state?token=s3cr3t")
check("the right token in the query is accepted", status, 200)
status, payload = request("GET", "/api/state?token=wrong")
check("a wrong token is refused", status, 401)
status, payload = request("GET", "/api/state",
                          headers={"Authorization": "Bearer s3cr3t"})
check("a bearer header is accepted", status, 200)
status, payload = request("POST", "/api/route", {"input": 1, "output": 1})
check("a command with no token is refused too", status, 401)

# --- the token gate: the cookie the page is given -------------------------- #
# The page can be opened with the token in its address, but nothing it then does
# can carry one: EventSource sends no headers at all. So the page is handed a
# cookie and redirected to its own address without the token.
status, headers = unfollowed("/?token=s3cr3t")
cookie = headers.get("Set-Cookie", "")
check("a token in the address is redirected away", status, 303)
check("to the same page, relatively - the prefix behind a proxy is not ours",
      headers.get("Location"), "./")
check("and the cookie is set on the way",
      cookie.startswith("kramer_token=s3cr3t;"), True)
check("with no Path, so the browser scopes it to the mount point",
      "Path=" in cookie, False)
check("and out of reach of the page's own scripts", "HttpOnly" in cookie, True)

status, headers = unfollowed("/index.html?token=s3cr3t")
check("the redirect keeps the page it was asked for",
      headers.get("Location"), "index.html")

status, headers = unfollowed("/", headers={"Cookie": "kramer_token=s3cr3t"})
check("and the page is served once the token is out of the address", status, 200)
status, payload = request("GET", "/api/state",
                          headers={"Cookie": "kramer_token=s3cr3t"})
check("the cookie is accepted on the API too", status, 200)
status, payload = request("GET", "/api/state",
                          headers={"Cookie": "kramer_token=wrong"})
check("a wrong cookie is refused", status, 401)
# A browser that mangles the header, or a proxy that rewrites it: parsing it
# yields nothing rather than raising, and nothing is refused like an absent one.
status, payload = request("GET", "/api/state", headers={"Cookie": "kramer_token"})
check("a malformed cookie is a 401, not a crash", status, 401)

# The browser fetches the manifest and the icons itself, with no cookie, so they
# are served to a request that carries no token - and only they are.
manifest_status, manifest_type, manifest_raw = raw_body("/manifest.webmanifest")
check("the manifest needs no token", manifest_status, 200)
check("and is served as a manifest", manifest_type, "application/manifest+json")
manifest = json.loads(manifest_raw)
check("it opens as an app, not as a tab", manifest["display"], "standalone")
check("with relative start_url and scope, for a mount point behind a proxy",
      (manifest["start_url"], manifest["scope"]), ("./", "./"))
for icon in manifest["icons"]:
    icon_status, icon_type, icon_raw = raw_body("/" + icon["src"])
    check(f"{icon['src']} is served without a token", (icon_status, icon_type),
          (200, icon["type"]))
    check(f"{icon['src']} is a PNG", icon_raw[:8], b"\x89PNG\r\n\x1a\n")
check("the page links the manifest",
      '<link rel="manifest" href="manifest.webmanifest">' in ks.INDEX.read_text(
          encoding="utf-8"), True)
status, payload = request("GET", "/icons/../kramer_server.py")
check("only the listed files are served", status, 401)

server.token = None
status, headers = unfollowed("/")
check("no token configured, no cookie", "Set-Cookie" in headers, False)

# --- behind a reverse proxy ------------------------------------------------ #
# Without --trust-proxy every line of the log would name the proxy. With it, the
# first hop of X-Forwarded-For is logged instead - the client as the proxy saw
# it. log() prints to stdout, hence the redirect here.
forwarded = {"X-Forwarded-For": "10.0.0.7, 10.0.0.1"}


def logged(headers):
    captured = _io.StringIO()
    with contextlib.redirect_stdout(captured):
        request("GET", "/api/state", headers=headers)
    return captured.getvalue()


check("the connecting address is logged by default",
      "127.0.0.1" in logged(forwarded), True)
check("and the forwarded one is ignored", "10.0.0.7" in logged(forwarded), False)
server.trust_proxy = True
check("with --trust-proxy the first hop is logged instead",
      "10.0.0.7" in logged(forwarded), True)
check("a request without the header still names the peer",
      "127.0.0.1" in logged(None), True)
check("and so does one with the header empty",
      "127.0.0.1" in logged({"X-Forwarded-For": ""}), True)
server.trust_proxy = False

# --- a client that polls --------------------------------------------------- #
# --quiet-polling drops the successful GET /api/state lines and nothing else.
check("a poll is logged by default", "/api/state" in logged(None), True)
server.quiet_polling = True
check("with --quiet-polling a successful poll is not",
      "/api/state" in logged(None), False)


def logged_path(path):
    captured = _io.StringIO()
    with contextlib.redirect_stdout(captured):
        request("GET", path)
    return captured.getvalue()


check("one with a query string is not either",
      "/api/state" in logged_path("/api/state?x=1"), False)
check("another request still is", "/api/labels" in logged_path("/api/labels"), True)
server.token = "secret"
check("a poll that fails (no token) still is", "401" in logged(None), True)
server.token = None
server.quiet_polling = False

# --- options: the environment supplies defaults, flags win ----------------- #
# The environment is read when build_parser() runs, because that is when the
# defaults are computed - so it has to be set before the call, not before parse.


def parse(argv, **env):
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update({k: v for k, v in env.items()})
    try:
        return ks.build_parser().parse_args(argv)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


check("defaults with an empty environment", parse([]).port, 8000)
check("an environment variable supplies the default",
      parse([], KRAMER_PORT="9100").port, 9100)
check("and a flag beats it",
      parse(["--port", "9200"], KRAMER_PORT="9100").port, 9200)
# A form field left blank in a container UI arrives as an empty string.
check("a blank variable is not a value", parse([], KRAMER_PORT="").port, 8000)
check("the matrix address comes from the environment too",
      parse([], KRAMER_MATRIX="10.0.0.5:10001").matrix, "10.0.0.5:10001")
check("so does the token", parse([], KRAMER_TOKEN="abc").token, "abc")
check("the proxy switch is off unless asked for", parse([]).trust_proxy, False)
check("and the environment can ask for it",
      parse([], KRAMER_TRUST_PROXY="1").trust_proxy, True)
check("polls are logged unless asked otherwise", parse([]).quiet_polling, False)
check("and the environment can ask for them to be left out",
      parse([], KRAMER_QUIET_POLLING="1").quiet_polling, True)
check("and the heartbeat", parse([], KRAMER_HEARTBEAT="5").heartbeat, 5.0)
check("the signal reading defaults to a minute",
      parse([]).signal_interval, 60.0)
check("its interval comes from the environment",
      parse([], KRAMER_SIGNAL_INTERVAL="0").signal_interval, 0.0)
check("and a flag beats it",
      parse(["--signal-interval", "15"],
            KRAMER_SIGNAL_INTERVAL="0").signal_interval, 15.0)
check("preset changes can be enabled by the environment",
      parse([], KRAMER_ALLOW_PRESET_CHANGES="1").allow_preset_changes, True)
check("but not enabled by a blank one",
      parse([], KRAMER_ALLOW_PRESET_CHANGES="").allow_preset_changes, False)
check("and the flag turns them on",
      parse(["--allow-preset-changes"]).allow_preset_changes, True)
# The deprecated spelling is what is written in compose files already deployed,
# so it has to keep working - and it has to keep meaning the same thing, which
# now includes emptying a slot. Both are store_true, so neither can withdraw the
# permission: main() ors them rather than picking a winner.
check("the deprecated flag still parses",
      parse(["--allow-preset-store"]).allow_preset_store, True)
check("as does the deprecated variable",
      parse([], KRAMER_ALLOW_PRESET_STORE="1").allow_preset_store, True)
check("and it does not set the current one behind its back",
      parse(["--allow-preset-store"]).allow_preset_changes, False)
check("neither name is on when nothing asks for it",
      (parse([]).allow_preset_changes, parse([]).allow_preset_store),
      (False, False))
for argv, env, want in ((["--allow-preset-changes"], {}, True),
                        (["--allow-preset-store"], {}, True),
                        ([], {"KRAMER_ALLOW_PRESET_CHANGES": "1"}, True),
                        ([], {"KRAMER_ALLOW_PRESET_STORE": "1"}, True),
                        (["--allow-preset-changes", "--allow-preset-store"],
                         {}, True),
                        ([], {}, False)):
    shown = " ".join(argv) or ", ".join(env) or "nothing"
    check(f"permission from {shown}",
          ks.preset_changes_allowed(parse(argv, **env)), want)
check("panel locking can be enabled by the environment",
      parse([], KRAMER_ALLOW_PANEL_LOCK="1").allow_panel_lock, True)
check("a blank variable does not enable it",
      parse([], KRAMER_ALLOW_PANEL_LOCK="").allow_panel_lock, False)
check("and it is off when unset", parse([]).allow_panel_lock, False)
check("the flag turns it on",
      parse(["--allow-panel-lock"]).allow_panel_lock, True)
# KRAMER_CONFIG is deliberately NOT an argparse default: config_path() reads it
# itself, so the same precedence applies to every program without each of them
# having to remember the variable. The flag stays None unless it is given.
check("--config is not fed from the environment",
      parse([], KRAMER_CONFIG="somewhere.json").config, None)
check("and is what it was given", parse(["--config", "x.json"]).config, "x.json")

# A bad numeric value must produce argparse's ordinary complaint and exit 2,
# not a crash somewhere further in. This is why numeric defaults are left as
# strings: argparse then applies its own type conversion to them.
try:
    parse([], KRAMER_PORT="notanumber")
    check("a non-numeric port is rejected", "no exit", "SystemExit 2")
except SystemExit as e:
    check("a non-numeric port is rejected", e.code, 2)

# --- stopping cleanly when a container asks --------------------------------- #
# Docker stops with SIGTERM, whose default disposition skips the cleanup, leaving
# the socket open as far as the matrix is concerned - and it then refuses a new
# connection for about 90 seconds. The handler is called directly rather than
# signalled, so this check runs on Windows too.
try:
    ks.stop_on_signal(15, None)
    check("a stop signal raises KeyboardInterrupt", "no exception",
          "KeyboardInterrupt")
except KeyboardInterrupt:
    check("a stop signal raises KeyboardInterrupt", "KeyboardInterrupt",
          "KeyboardInterrupt")

installed = []
real_signal = ks.signal.signal
ks.signal.signal = lambda num, handler: installed.append((num, handler))
try:
    ks.install_stop_signals()
finally:
    ks.signal.signal = real_signal
check("SIGTERM is the signal handled", [n for n, _ in installed],
      [ks.signal.SIGTERM])
check("and it is our handler", [h for _, h in installed], [ks.stop_on_signal])

# --- knowing it is in a container ------------------------------------------- #
saved_marker = os.environ.get("KRAMER_IN_CONTAINER")
try:
    os.environ["KRAMER_IN_CONTAINER"] = "1"
    check("the marker variable is believed", ks.in_container(), True)
    os.environ["KRAMER_IN_CONTAINER"] = ""
    check("and a blank one is not", ks.in_container(),
          Path("/.dockerenv").exists())
finally:
    if saved_marker is None:
        os.environ.pop("KRAMER_IN_CONTAINER", None)
    else:
        os.environ["KRAMER_IN_CONTAINER"] = saved_marker

# --- the event stream ------------------------------------------------------ #
received = queue.Queue()


def reader():
    try:
        with urllib.request.urlopen(base + "/api/events", timeout=10) as res:
            for line in res:
                line = line.decode().strip()
                if line.startswith("data:"):
                    received.put(json.loads(line[5:].strip()))
    except Exception:
        pass


threading.Thread(target=reader, daemon=True).start()
first = received.get(timeout=5)
check("a new subscriber gets the state at once", first["type"], "state")
check("with the current routing", first["state"]["routing"]["1"], 4)

request("POST", "/api/route", {"input": 2, "output": 3})
event = received.get(timeout=5)
check("a switch is pushed to subscribers", event["type"], "state")
check("carrying the change", event["state"]["routing"]["3"], 2)

request("PUT", "/api/labels", {"inputs": ["A", "B", "C", "D"]})
event = received.get(timeout=5)
check("a label change is pushed too", event["type"], "labels")
check("with the new names", event["labels"]["inputs"], ["A", "B", "C", "D"])

# --- a settings location that cannot be written ---------------------------- #
# The container case: /config mounted read-only. Renaming must fail visibly and
# nothing else may degrade - a rename that evaporates on restart, and that two
# browsers disagree about, is worse than an error.
real_save = ks.save_labels
ks.save_labels = lambda labels: (_ for _ in ()).throw(
    PermissionError("Read-only file system"))
try:
    status, payload = request("PUT", "/api/labels", {"inputs": ["X"] * 4})
    # 500 and not 503: in this API 503 already means "the matrix is not
    # connected", so reusing it here would make the message in the page lie.
    check("an unwritable settings file answers 500", status, 500)
    check("and names the path so the message is actionable",
          str(ks.CONFIG_PATH) in payload.get("error", ""), True)
    status, payload = request("GET", "/api/labels")
    check("reading labels still works", status, 200)
    check("and the previous names are intact", payload["inputs"],
          ["A", "B", "C", "D"])
finally:
    ks.save_labels = real_save
try:
    stray = received.get(timeout=1)
    check("a failed write publishes no event", stray, "nothing")
except queue.Empty:
    check("a failed write publishes no event", "nothing", "nothing")

# A front-panel press reaches the browser through the same path.
link.routing[4] = 3
server.publish_state()
event = received.get(timeout=5)
check("a device-side change is pushed", event["state"]["routing"]["4"], 3)

# --- a stalled browser must not be able to block anything ------------------ #
hub = ks.EventHub()
stalled = hub.subscribe()
for _ in range(ks.SSE_BACKLOG + 20):
    hub.publish({"type": "state"})
check("events are dropped, not buffered without bound",
      stalled.qsize(), ks.SSE_BACKLOG)


# --- the liveness check ---------------------------------------------------- #
# A matrix switched off without closing its socket leaves reads timing out,
# which is indistinguishable from an idle device. These checks cover the probe
# that turns that silence into a verdict.

class BeatProto:
    name = "Protocol 2000"
    on_notify = None

    def __init__(self, answer):
        self.answer = answer            # frames, [] for silence, or an exception
        self.pings = 0

    def ping(self):
        self.pings += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def poll_notifications(self, timeout=0.2):
        return 0


class BeatTransport:
    """Stands in for a transport, carrying only the one thing liveness reads:
    when bytes last arrived from the device."""

    def __init__(self, heard_ago):
        self.last_rx = time.monotonic() - heard_ago

    def close(self):
        pass


def beat_link(answer, heartbeat=30.0, silent_for=100.0):
    dl = ks.DeviceLink("10.0.0.1", 5000, heartbeat=heartbeat)
    dl._proto = BeatProto(answer)
    dl._transport = BeatTransport(silent_for)
    dl.connected = True
    dl.monitor._last_ok = time.monotonic() - silent_for
    return dl


alive = [{"raw": "7D 80 AC 81", "from_device": True, "instr": 61,
          "input": 0, "output": 44, "machine": 1}]

dl = beat_link(alive)
dl._maybe_beat()
check("a live matrix is probed once", dl._proto.pings, 1)
check("and stays connected", dl.connected, True)
check("and the silence timer is reset", dl.monitor.silent_for(dl._transport) < 1,
      True)

# The important case: the command goes out, nothing comes back, and _cmd returns
# an empty list without raising. A check that only watched for exceptions would
# report the link as healthy forever.
dl = beat_link([])
dl._maybe_beat()
check("silence counts as a failure", dl.connected, False)
check("and is explained", "liveness" in (dl.error or ""), True)

dl = beat_link(OSError("connection reset"))
dl._maybe_beat()
check("a socket error drops the link too", dl.connected, False)

dl = beat_link(ConnectionError("the device closed the connection"))
dl._maybe_beat()
check("so does the close reported by the transport", dl.connected, False)

# No probing while the matrix is demonstrably answering: using it is proof enough.
dl = beat_link(alive, silent_for=1.0)
dl._maybe_beat()
check("recent traffic means no probe", dl._proto.pings, 0)
check("and the link is left alone", dl.connected, True)

dl = beat_link(alive, heartbeat=0)
dl._maybe_beat()
check("heartbeat 0 disables the probe", dl._proto.pings, 0)

# Bytes arriving are what counts as proof of life, wherever they came from - a
# reply, or a front-panel press the device announced by itself. The transport
# records that as they arrive, so nothing has to remember to say so.
dl = beat_link(alive)
dl._transport.last_rx = time.monotonic()
dl._maybe_beat()
check("bytes just received mean no probe", dl._proto.pings, 0)
check("and the link is left alone", dl.connected, True)

# The trap this whole design exists for: a job that "succeeded" without the
# device answering must NOT postpone the probe. A dead-but-open link returns
# {1: None, 2: None, ...} from a state read, and a program that reads as often as
# it probes would otherwise never probe at all.
dl = beat_link([])
dl._transport.last_rx = ks.kv.NEVER   # nothing has ever arrived
check("a silent link is still due for a probe",
      dl.monitor.due(dl._transport), True)
dl._maybe_beat()
check("and the probe drops it", dl.connected, False)

# Listening does not need to update anything itself: whatever arrives goes
# through the transport, which timestamps it.
dl = beat_link(alive)
dl._listen()
check("listening leaves the link alone", dl.connected, True)


# --- what the matrix announces on its own ---------------------------------- #
# Measured on a VS-44HN, firmware 3.3: a front-panel switch, store and recall
# are each announced, and a recall announces the slot and nothing else - the
# switches it performs never arrive. Following the announcements alone would
# therefore leave the routing showing what it was before the recall, which is
# why instruction 4 schedules a read instead of being ignored.

def frame(instr, inp, out, from_device=True):
    return {"raw": f"{instr:02x} {inp:02x} {out:02x} 81",
            "from_device": from_device, "instr": instr,
            "input": inp, "output": out, "machine": 1}


nl = ks.DeviceLink("203.0.113.1", 5000)         # reserved, never routed
nl.routing = {1: 1, 2: 2, 3: 3, 4: 4}
nl.presets = {n: False for n in range(1, 9)}
quiet_log = ks.log
ks.log = lambda *a, **k: None
try:
    nl._notified([frame(1, 4, 3)])
    check("a front-panel switch moves the routing", nl.routing[3], 4)

    nl.active_preset = 2
    nl._notified([frame(1, 1, 3)])
    check("and stops claiming a preset is in effect", nl.active_preset, None)

    nl._notified([frame(3, 7, 0)])
    check("a front-panel store fills the slot", nl.presets[7], True)
    check("and that slot becomes the one in effect", nl.active_preset, 7)

    nl._notified([frame(3, 7, 1)])
    check("a front-panel delete empties it", nl.presets[7], False)
    check("and it stops being in effect", nl.active_preset, None)

    nl._notified([frame(4, 5, 0)])
    check("a front-panel recall schedules a re-read", nl._resync, 5)
    check("and claims nothing until that read has happened",
          nl.active_preset, None)

    before = dict(nl.routing)
    nl._notified([frame(16, 0, 0)])
    check("an error frame changes nothing", nl.routing, before)
    # It is the refusal of the command that was in flight, not something the
    # front panel did, and the log has to say which - somebody reading "ignored"
    # goes looking for a button press that never happened.
    said = []
    ks.log = said.append
    nl._notified([frame(16, 0, 0)])
    ks.log = lambda *a, **k: None
    check("and is reported as a refusal, not as unsolicited",
          "refused" in said[0] and "unsolicited" not in said[0], True)

    nl.presets[2] = True
    nl._notified([frame(3, 2, 1, from_device=False)])
    check("a frame that is not from the device is ignored", nl.presets[2], True)

    for slot in (0, 9):
        nl._notified([frame(3, slot, 0)])
        check(f"a store naming slot {slot} is ignored",
              nl.presets.get(slot), None)

    # The ordering is the point: a read that fails must not leave the UI saying
    # a preset is in effect when the routing behind that claim was never read.
    class ReadsBack:
        def status(self):
            return {1: 9, 2: 9, 3: 9, 4: 9}

    nl._proto = ReadsBack()
    nl._resync = 6
    nl._maybe_resync()
    check("the deferred read replaces the routing",
          nl.routing, {1: 9, 2: 9, 3: 9, 4: 9})
    check("and only then names the slot in effect", nl.active_preset, 6)
    check("with nothing left pending", nl._resync, None)

    class Broken:
        def status(self):
            raise OSError("link gone")

    nl._proto = Broken()
    nl.active_preset = None
    nl._resync = 7
    nl._maybe_resync()
    check("a read that fails claims no preset", nl.active_preset, None)
    check("and reports the link as down", nl.connected, False)
finally:
    ks.log = quiet_log


# --- which inputs carry a signal ------------------------------------------- #
# Instruction 15 with OUTPUT 1. Measured on a VS-44HN, firmware 3.3, with a PC
# switched on behind inputs 3 and 4 and one in standby behind 1 and 2: 0F 83 81 81
# answers 4F 83 81 81, 0F 81 81 81 answers 4F 81 80 81, and asking for input 9
# is refused with 50 80 82 81.

class ReplyTransport:
    """Hands back one canned reply per command and keeps what was sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.sent = []

    def send(self, data):
        self.sent.append(data)

    def recv(self, timeout=1.0, maxlen=512, expect=None):
        return self.replies.pop(0) if self.replies else b""


def asked(reply, inp=3):
    t = ReplyTransport(reply)
    p = ks.kv.Protocol2000(t)
    p.on_notify = lambda frames: None
    return p.signal(inp), t.sent


got, sent = asked(bytes.fromhex("4F838181"))
check("the signal query is instruction 15, OUTPUT 1", sent,
      [bytes.fromhex("0F838181")])
check("a reply with OUTPUT 1 means a signal", got, True)
check("a reply with OUTPUT 0 means none",
      asked(bytes.fromhex("4F818081"), 1)[0], False)
check("a refusal is not known, not False",
      asked(bytes.fromhex("50808281"), 9)[0], None)
check("and neither is silence", asked(b"")[0], None)


class SignalProto:
    name = "Protocol 2000"

    def __init__(self, answers):
        self.answers = answers          # {input: True|False|None|exception}
        self.asked = []

    def signal(self, inp):
        self.asked.append(inp)
        value = self.answers[inp]
        if isinstance(value, Exception):
            raise value
        return value


def signal_link(answers, interval=60.0):
    sl = ks.DeviceLink("203.0.113.1", 5000, signal_interval=interval)
    sl._proto = SignalProto(answers)
    sl._transport = BeatTransport(0)
    sl.connected = True
    sl.changes = 0

    def changed():
        sl.changes += 1
    sl.on_change = changed
    return sl


quiet_log = ks.log
said = []
ks.log = said.append
try:
    sl = signal_link({1: False, 2: False, 3: True, 4: True})
    check("before any reading every input is unknown",
          sl.snapshot()["signals"], {"1": None, "2": None, "3": None, "4": None})
    sl._maybe_read_signal()
    check("one idle pass asks one input", sl._proto.asked, [1])
    for _ in range(3):
        sl._maybe_read_signal()
    check("and a round covers all four, in order", sl._proto.asked, [1, 2, 3, 4])
    check("which the state then reports",
          sl.snapshot()["signals"], {"1": False, "2": False, "3": True, "4": True})
    check("each new reading is published", sl.changes, 4)
    check("and a first reading is not logged as a change", said, [])

    sl._maybe_read_signal()
    check("the next round waits for the interval", sl._proto.asked, [1, 2, 3, 4])

    sl._signal_next = 0.0
    sl._proto.answers[3] = False
    for _ in range(4):
        sl._maybe_read_signal()
    check("a source going away is noticed", sl.signals[3], False)
    check("and only that reading is published again", sl.changes, 5)
    check("and logged", said, ["input 3: signal gone"])

    sl._signal_next = 0.0
    sl._proto.answers[4] = None
    for _ in range(4):
        sl._maybe_read_signal()
    check("a refused or unanswered read becomes unknown",
          sl.snapshot()["signals"]["4"], None)

    # The rule the routing follows too: what a matrix nobody can reach said a
    # minute ago is not something to go on reporting.
    sl = signal_link({1: True, 2: True, 3: True, 4: True})
    for _ in range(4):
        sl._maybe_read_signal()
    sl._drop("test")
    check("a lost link reports every input as unknown",
          sl.snapshot()["signals"], {"1": None, "2": None, "3": None, "4": None})
    check("and forgets the readings", sl.signals, {})
    check("so the next connection reads again at once", sl._signal_next, 0.0)

    sl = signal_link({1: OSError("connection reset")})
    sl._maybe_read_signal()
    check("a socket error during the read drops the link", sl.connected, False)

    sl = signal_link({1: True, 2: True, 3: True, 4: True}, interval=0)
    for _ in range(4):
        sl._maybe_read_signal()
    check("interval 0 never asks", sl._proto.asked, [])
    check("and reports every input as unknown",
          sl.snapshot()["signals"], {"1": None, "2": None, "3": None, "4": None})

    sl = signal_link({})
    sl._proto = None
    sl._maybe_read_signal()
    check("no read is attempted without a link", sl.changes, 0)
finally:
    ks.log = quiet_log


# --- a retry loop must not repeat itself in the log ------------------------ #
logged = []
real_log = ks.log
ks.log = logged.append
try:
    dl = ks.DeviceLink("203.0.113.1", 5000)     # reserved, never routed
    dl.RECONNECT_DELAY = 0
    dl._stop.set()                              # so wait() returns immediately
    for _ in range(5):
        dl._connect()
finally:
    ks.log = real_log
check("the same failure is logged once", len(logged), 1)
check("and says retries continue", "retrying" in logged[0], True)
check("while the state still reports the error", dl.connected, False)

server.shutdown()
server.server_close()

failed = [line for ok, line in results if not ok]
for ok, line in results:
    print(f"  {'OK  ' if ok else 'FAIL'} {line}")
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
