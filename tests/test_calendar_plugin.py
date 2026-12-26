import argparse
import contextlib
import datetime as dt
import http.server
import importlib.util
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PATH = ROOT / "plugins" / "calendar" / "plugin.py"


class FakeCS:
    def __init__(self, home):
        self.HOME = Path(home)
        self.reminders = []
        self.alerts = []
        self.notes = []

    def tr(self, zh, en):
        return en

    def read_reminders(self):
        return list(self.reminders)

    def move_reminder(self, rid, new_due, reason="", now_t=None):
        for r in self.reminders:
            if r["id"] == rid:
                old = r["due"]
                r["due"] = new_due.isoformat(timespec="seconds")
                return old, dict(r)
        raise KeyError(rid)

    def raise_alert(self, msg, key=None):
        self.alerts.append((key, msg))

    def lifecycle_note(self, msg):
        self.notes.append(msg)

    def now(self):
        return "2026-12-26T10:00:00+08:00"


def load_calendar_plugin(home):
    spec = importlib.util.spec_from_file_location("curia_calendar_plugin_test", str(PLUGIN_PATH))
    mod = importlib.util.module_from_spec(spec)
    mod.cs = FakeCS(home)
    spec.loader.exec_module(mod)
    return mod


class MockGoogleServer:
    """In-process loopback mock of Google Calendar API v3 & OAuth2 token endpoint."""

    def __init__(self):
        self.events_by_key = {}       # (token, cal_id) -> list of raw Google event dicts
        self.cal_meta_by_key = {}     # (token, cal_id) -> {"summary": ...}
        self.fail_keys = {}           # (token, cal_id) -> (status_code, message)
        self.refresh_map = {}         # refresh_token -> new_access_token
        self.requests = []            # recorded (method, path, query, auth, body)
        self.created_seq = 0
        self._lock = threading.Lock()
        self._server = http.server.HTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self._server.server_address[1]
        self.api_base = f"http://127.0.0.1:{self.port}/calendar/v3"
        self.token_uri = f"http://127.0.0.1:{self.port}/oauth2/token"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    def _make_handler(self):
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send_json(self, code, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _read_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length > 0 else b""

            def _handle(self, method):
                parsed = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                auth = self.headers.get("Authorization", "")
                token = auth[7:] if auth.startswith("Bearer ") else ""
                raw_body = self._read_body()
                body_str = raw_body.decode("utf-8", errors="replace")

                with parent._lock:
                    parent.requests.append((method, parsed.path, qs, token, body_str))

                if parsed.path == "/oauth2/token" and method == "POST":
                    form = urllib.parse.parse_qs(body_str)
                    rt = (form.get("refresh_token") or [""])[0]
                    new_tok = parent.refresh_map.get(rt)
                    if not new_tok:
                        self._send_json(400, {"error": "invalid_grant"})
                        return
                    self._send_json(200, {
                        "access_token": new_tok,
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    })
                    return

                if not parsed.path.startswith("/calendar/v3"):
                    self._send_json(404, {"error": {"message": "not found"}})
                    return

                rel = parsed.path[len("/calendar/v3"):]
                parts = [urllib.parse.unquote(p) for p in rel.strip("/").split("/") if p]

                if len(parts) >= 2 and parts[0] == "calendars":
                    cal_id = parts[1]
                    key = (token, cal_id)
                    if key in parent.fail_keys:
                        code, msg = parent.fail_keys[key]
                        self._send_json(code, {"error": {"message": msg}})
                        return
                    if token == "expired-token":
                        self._send_json(401, {"error": {"message": "Invalid Credentials"}})
                        return

                    # GET /calendars/{cal_id}
                    if len(parts) == 2 and method == "GET":
                        meta = parent.cal_meta_by_key.get(key)
                        if meta is None:
                            self._send_json(404, {"error": {"message": f"calendar not found for token/id {cal_id}"}})
                            return
                        self._send_json(200, {"id": cal_id, **meta})
                        return

                    # /calendars/{cal_id}/events
                    if len(parts) == 3 and parts[2] == "events":
                        if method == "GET":
                            items = list(parent.events_by_key.get(key, []))
                            q = (qs.get("q") or [""])[0].lower()
                            if q:
                                items = [it for it in items if q in (it.get("summary") or "").lower()]
                            self._send_json(200, {"items": items})
                            return
                        if method == "POST":
                            payload = json.loads(body_str or "{}")
                            with parent._lock:
                                parent.created_seq += 1
                                eid = f"evt-{parent.created_seq}"
                            ev = {"id": eid, "status": "confirmed", **payload}
                            parent.events_by_key.setdefault(key, []).append(ev)
                            self._send_json(200, ev)
                            return

                    # /calendars/{cal_id}/events/{event_id}
                    if len(parts) == 4 and parts[2] == "events":
                        eid = parts[3]
                        items = parent.events_by_key.setdefault(key, [])
                        if method == "PATCH":
                            payload = json.loads(body_str or "{}")
                            for it in items:
                                if it.get("id") == eid:
                                    it.update(payload)
                                    self._send_json(200, it)
                                    return
                            self._send_json(404, {"error": {"message": "event not found"}})
                            return
                        if method == "DELETE":
                            for idx, it in enumerate(items):
                                if it.get("id") == eid:
                                    items.pop(idx)
                                    self.send_response(204)
                                    self.end_headers()
                                    return
                            self._send_json(404, {"error": {"message": "event not found"}})
                            return

                self._send_json(404, {"error": {"message": f"unhandled {method} {parsed.path}"}})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PATCH(self):
                self._handle("PATCH")

            def do_DELETE(self):
                self._handle("DELETE")

        return Handler


def run_cli(mod, argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    mod.commands(sub)
    args = parser.parse_args(argv)
    out = io.StringIO()
    err = io.StringIO()
    rc = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            args.fn(args)
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


SAMPLE_ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Curia Test//EN
BEGIN:VEVENT
UID:ics-holiday-1
DTSTART;VALUE=DATE:20261228
DTEND;VALUE=DATE:20261229
SUMMARY:Public Holiday
CATEGORIES:Holiday
END:VEVENT
BEGIN:VEVENT
UID:ics-meeting-1
DTSTART:20261226T090000+0800
DTEND:20261226T093000+0800
SUMMARY:ICS Morning Checkin
END:VEVENT
END:VCALENDAR
"""


class TestCalendarMultiSupport(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.home = Path(self.td.name)
        self.mod = load_calendar_plugin(self.home)
        self.server = MockGoogleServer().start()

    def tearDown(self):
        self.server.stop()
        self.td.cleanup()

    def _write_conf(self, data):
        (self.home / "calendar.json").write_text(json.dumps(data, indent=2), encoding="utf-8")

    def _write_token(self, filename, payload):
        p = self.home / "google-tokens" / filename
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    def test_legacy_single_calendar_config_backward_compatible(self):
        ics_file = self.home / "legacy.ics"
        ics_file.write_text(SAMPLE_ICS, encoding="utf-8")
        self._write_conf({
            "provider": "ics",
            "timezone": "Asia/Shanghai",
            "ics": {"path": str(ics_file)},
        })

        conf = self.mod.load_conf()
        self.assertEqual(conf["provider"], "ics")
        self.assertFalse(conf["multi_calendar"])
        self.assertEqual(conf["default_calendar"], "default")
        self.assertIn("default", conf["calendars"])

        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-29"])
        self.assertEqual(rc, 0, err)
        self.assertIn("ICS Morning Checkin", out)
        self.assertIn("Public Holiday", out)
        # Legacy single-calendar output should stay clean without [default] tag
        self.assertNotIn("[default]", out)

    def test_multi_google_accounts_independent_tokens_and_refresh(self):
        personal_tok_path = self._write_token("personal.json", {
            "access_token": "expired-token",
            "refresh_token": "rt-personal",
            "client_id": "cid-personal",
            "client_secret": "csec-personal",
            "token_uri": self.server.token_uri,
            "expires_at": 1000,  # already expired
        })
        work_tok_path = self._write_token("work.json", {
            "access_token": "tok-work-valid",
            "refresh_token": "rt-work",
            "client_id": "cid-work",
            "client_secret": "csec-work",
            "token_uri": self.server.token_uri,
            "expires_at": 4000000000,
        })
        self.server.refresh_map["rt-personal"] = "tok-personal-fresh"

        self.server.events_by_key[("tok-personal-fresh", "primary")] = [{
            "id": "p1",
            "summary": "Dentist Appointment",
            "start": {"dateTime": "2026-12-26T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-26T11:00:00+08:00"},
        }]
        self.server.events_by_key[("tok-work-valid", "primary")] = [{
            "id": "w1",
            "summary": "Architecture Review",
            "start": {"dateTime": "2026-12-26T09:00:00+08:00"},
            "end": {"dateTime": "2026-12-26T09:45:00+08:00"},
        }]

        self._write_conf({
            "timezone": "Asia/Shanghai",
            "default_calendar": "personal",
            "google_accounts": {
                "personal": {
                    "token_file": str(personal_tok_path),
                    "api_base": self.server.api_base,
                    "token_uri": self.server.token_uri,
                },
                "work": {
                    "token_file": str(work_tok_path),
                    "api_base": self.server.api_base,
                    "token_uri": self.server.token_uri,
                },
            },
            "calendars": {
                "personal": {"provider": "google", "account": "personal", "calendar_id": "primary"},
                "work": {"provider": "google", "account": "work", "calendar_id": "primary"},
            },
        })

        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26", "--json"])
        self.assertEqual(rc, 0, err)
        items = json.loads(out)
        self.assertEqual([e["summary"] for e in items], ["Architecture Review", "Dentist Appointment"])
        self.assertEqual([e["calendar"] for e in items], ["work", "personal"])

        # Verify personal token was refreshed and persisted with 0600, while work token was untouched
        refreshed_personal = json.loads(personal_tok_path.read_text(encoding="utf-8"))
        self.assertEqual(refreshed_personal["access_token"], "tok-personal-fresh")
        self.assertEqual(stat.S_IMODE(personal_tok_path.stat().st_mode), 0o600)
        untouched_work = json.loads(work_tok_path.read_text(encoding="utf-8"))
        self.assertEqual(untouched_work["access_token"], "tok-work-valid")

    def test_same_google_account_multiple_calendar_ids(self):
        work_tok_path = self._write_token("work.json", {
            "access_token": "tok-work-shared",
            "expires_at": 4000000000,
        })
        team_cal_id = "c_demo_team@group.calendar.google.com"
        self.server.events_by_key[("tok-work-shared", "primary")] = [{
            "id": "w-main",
            "summary": "1:1 Sync",
            "start": {"dateTime": "2026-12-26T14:00:00+08:00"},
            "end": {"dateTime": "2026-12-26T14:30:00+08:00"},
        }]
        self.server.events_by_key[("tok-work-shared", team_cal_id)] = [{
            "id": "w-team",
            "summary": "Release Freeze",
            "start": {"dateTime": "2026-12-26T11:00:00+08:00"},
            "end": {"dateTime": "2026-12-26T12:00:00+08:00"},
        }]

        self._write_conf({
            "timezone": "Asia/Shanghai",
            "google_accounts": {
                "work": {
                    "token_file": str(work_tok_path),
                    "api_base": self.server.api_base,
                },
            },
            "calendars": {
                "work": {"provider": "google", "account": "work", "calendar_id": "primary"},
                "team": {"provider": "google", "account": "work", "calendar_id": team_cal_id, "readonly": True},
            },
        })

        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26"])
        self.assertEqual(rc, 0, err)
        # Chronological order: 11:00 [team] Release Freeze before 14:00 [work] 1:1 Sync
        idx_team = out.find("[team] Release Freeze")
        idx_work = out.find("[work] 1:1 Sync")
        self.assertNotEqual(idx_team, -1)
        self.assertNotEqual(idx_work, -1)
        self.assertLess(idx_team, idx_work)

    def test_calendar_filtering_single_multi_and_unknown(self):
        tok_a = self._write_token("a.json", {"access_token": "tok-a", "expires_at": 4000000000})
        ics_file = self.home / "extra.ics"
        ics_file.write_text(SAMPLE_ICS, encoding="utf-8")

        self.server.events_by_key[("tok-a", "primary")] = [{
            "id": "a1",
            "summary": "Google Standup",
            "start": {"dateTime": "2026-12-26T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-26T10:30:00+08:00"},
        }]
        self.server.events_by_key[("tok-a", "side")] = [{
            "id": "a2",
            "summary": "Side Project",
            "start": {"dateTime": "2026-12-26T15:00:00+08:00"},
            "end": {"dateTime": "2026-12-26T16:00:00+08:00"},
        }]

        self._write_conf({
            "timezone": "Asia/Shanghai",
            "calendars": {
                "main": {"provider": "google", "calendar_id": "primary", "token_file": str(tok_a), "api_base": self.server.api_base},
                "side": {"provider": "google", "calendar_id": "side", "token_file": str(tok_a), "api_base": self.server.api_base},
                "local": {"provider": "ics", "ics": {"path": str(ics_file)}},
                "muted": {"provider": "ics", "enabled": False, "ics": {"path": str(self.home / "nonexistent.ics")}},
            },
        })

        # Default aggregates all enabled calendars (ignores disabled 'muted')
        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26", "--json"])
        self.assertEqual(rc, 0, err)
        names = [e["calendar"] for e in json.loads(out)]
        self.assertEqual(names, ["local", "main", "side"])

        # Single --calendar filter
        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26", "--calendar", "main", "--json"])
        self.assertEqual(rc, 0, err)
        items = json.loads(out)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["calendar"], "main")

        # Multiple --calendar (comma-separated and repeated)
        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26", "-c", "local,side", "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual([e["calendar"] for e in json.loads(out)], ["local", "side"])

        # Unknown calendar name returns error
        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26", "--calendar", "ghost"])
        self.assertNotEqual(rc, 0)
        self.assertIn("ghost", err)

    def test_single_source_failure_isolation(self):
        tok_ok = self._write_token("ok.json", {"access_token": "tok-ok", "expires_at": 4000000000})
        tok_bad = self._write_token("bad.json", {"access_token": "tok-bad", "expires_at": 4000000000})

        self.server.cal_meta_by_key[("tok-ok", "primary")] = {"summary": "Healthy Cal"}
        self.server.events_by_key[("tok-ok", "primary")] = [{
            "id": "ok1",
            "summary": "Healthy Event",
            "start": {"dateTime": "2026-12-26T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-26T11:00:00+08:00"},
        }]
        self.server.fail_keys[("tok-bad", "primary")] = (503, "Backend unavailable")

        self._write_conf({
            "timezone": "Asia/Shanghai",
            "calendars": {
                "healthy": {"provider": "google", "calendar_id": "primary", "token_file": str(tok_ok), "api_base": self.server.api_base},
                "broken": {"provider": "google", "calendar_id": "primary", "token_file": str(tok_bad), "api_base": self.server.api_base},
            },
        })

        # Partial failure: succeeds with healthy events + warning on stderr
        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26"])
        self.assertEqual(rc, 0)
        self.assertIn("[healthy] Healthy Event", out)
        self.assertIn("broken", err)
        self.assertIn("Backend unavailable", err)

        # Filtering only the broken calendar fails with non-zero exit
        rc, out, err = run_cli(self.mod, ["range", "2026-12-26", "2026-12-26", "--calendar", "broken"])
        self.assertNotEqual(rc, 0)
        self.assertIn("broken", err)

        # check command reports healthy OK and broken FAIL, exiting non-zero
        rc, out, err = run_cli(self.mod, ["check", "--dry-run"])
        self.assertNotEqual(rc, 0)
        self.assertIn("Calendar [healthy]", out)
        self.assertIn("OK", out)
        self.assertIn("Calendar [broken]", err)

    def test_write_update_delete_target_calendar_and_readonly_protection(self):
        tok_p = self._write_token("p.json", {"access_token": "tok-p", "expires_at": 4000000000})
        tok_w = self._write_token("w.json", {"access_token": "tok-w", "expires_at": 4000000000})

        self._write_conf({
            "timezone": "Asia/Shanghai",
            "default_calendar": "personal",
            "write": {"enabled": False, "require_confirmation": True},
            "calendars": {
                "personal": {"provider": "google", "calendar_id": "primary", "token_file": str(tok_p), "api_base": self.server.api_base},
                "work": {"provider": "google", "calendar_id": "primary", "token_file": str(tok_w), "api_base": self.server.api_base},
                "shared_ro": {"provider": "google", "calendar_id": "shared@group.calendar.google.com", "token_file": str(tok_w), "api_base": self.server.api_base, "readonly": True},
            },
        })

        # 1. Disabled by default
        rc, out, err = run_cli(self.mod, [
            "create", "--title", "Lunch", "--start", "2026-12-26T12:00:00+08:00", "--end", "2026-12-26T13:00:00+08:00",
            "--confirmed-by-user",
        ])
        self.assertNotEqual(rc, 0)
        self.assertIn("disabled", err.lower())

        # Enable write
        cfg = json.loads((self.home / "calendar.json").read_text(encoding="utf-8"))
        cfg["write"]["enabled"] = True
        self._write_conf(cfg)

        # 2. Missing --confirmed-by-user shows preview with target calendar
        rc, out, err = run_cli(self.mod, [
            "create", "--calendar", "work", "--title", "Design Sync",
            "--start", "2026-12-26T15:00:00+08:00", "--end", "2026-12-26T16:00:00+08:00",
        ])
        self.assertNotEqual(rc, 0)
        self.assertIn("[work]", err)
        self.assertIn("--confirmed-by-user", err)

        # 3. Readonly calendar refuses create/update/delete even with --confirmed-by-user
        rc, out, err = run_cli(self.mod, [
            "create", "--calendar", "shared_ro", "--title", "Blocked",
            "--start", "2026-12-26T15:00:00+08:00", "--end", "2026-12-26T16:00:00+08:00",
            "--confirmed-by-user",
        ])
        self.assertNotEqual(rc, 0)
        self.assertIn("read-only", err.lower())

        # 4. Create on default calendar (personal) when --calendar omitted
        rc, out, err = run_cli(self.mod, [
            "create", "--title", "Personal Errand",
            "--start", "2026-12-26T17:00:00+08:00", "--end", "2026-12-26T18:00:00+08:00",
            "--confirmed-by-user", "--json",
        ])
        self.assertEqual(rc, 0, err)
        created_p = json.loads(out)
        self.assertEqual(created_p["calendar"], "personal")
        self.assertEqual(len(self.server.events_by_key[("tok-p", "primary")]), 1)
        self.assertEqual(len(self.server.events_by_key.get(("tok-w", "primary"), [])), 0)

        # 5. Create, update, and delete on explicit --calendar work
        rc, out, err = run_cli(self.mod, [
            "create", "--calendar", "work", "--title", "Sprint Planning",
            "--start", "2026-12-26T15:00:00+08:00", "--end", "2026-12-26T16:00:00+08:00",
            "--confirmed-by-user", "--json",
        ])
        self.assertEqual(rc, 0, err)
        created_w = json.loads(out)
        self.assertEqual(created_w["calendar"], "work")
        eid = created_w["id"]

        rc, out, err = run_cli(self.mod, [
            "update", "--calendar", "work", "--event-id", eid, "--title", "Sprint Planning (Updated)",
            "--confirmed-by-user", "--json",
        ])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["summary"], "Sprint Planning (Updated)")

        rc, out, err = run_cli(self.mod, [
            "delete", "--calendar", "work", "--event-id", eid, "--confirmed-by-user", "--json",
        ])
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(out)["deleted"])
        self.assertEqual(len(self.server.events_by_key[("tok-w", "primary")]), 0)

    def test_cli_calendar_management_add_list_set_default_remove(self):
        # Start from legacy single-calendar config and add a Google calendar -> migrates cleanly
        ics_file = self.home / "legacy.ics"
        ics_file.write_text(SAMPLE_ICS, encoding="utf-8")
        self._write_conf({"provider": "ics", "ics": {"path": str(ics_file)}})

        rc, out, err = run_cli(self.mod, [
            "add", "work", "--provider", "google", "--account", "work_acct",
            "--calendar-id", "primary", "--default",
        ])
        self.assertEqual(rc, 0, err)

        rc, out, err = run_cli(self.mod, [
            "add", "team", "--provider", "google", "--account", "work_acct",
            "--calendar-id", "team@group.calendar.google.com", "--readonly",
        ])
        self.assertEqual(rc, 0, err)

        rc, out, err = run_cli(self.mod, ["list", "--json"])
        self.assertEqual(rc, 0, err)
        rows = {r["name"]: r for r in json.loads(out)}
        self.assertEqual(set(rows.keys()), {"default", "work", "team"})
        self.assertTrue(rows["work"]["default"])
        self.assertTrue(rows["team"]["readonly"])

        # set-default
        rc, out, err = run_cli(self.mod, ["set-default", "default"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.mod.load_conf()["default_calendar"], "default")

        # remove default -> auto-reassigns default_calendar
        rc, out, err = run_cli(self.mod, ["remove", "default"])
        self.assertEqual(rc, 0, err)
        conf = self.mod.load_conf()
        self.assertNotIn("default", conf["calendars"])
        self.assertEqual(conf["default_calendar"], "work")

    def test_multi_calendar_ooo_and_reminder_deferral(self):
        tok_w = self._write_token("w.json", {"access_token": "tok-w", "expires_at": 4000000000})
        ics_file = self.home / "holidays.ics"
        ics_file.write_text(SAMPLE_ICS, encoding="utf-8")

        # Google native outOfOffice on Dec 29; ICS Public Holiday on Dec 28
        self.server.events_by_key[("tok-w", "primary")] = [{
            "id": "ooo-1",
            "summary": "Out of office",
            "eventType": "outOfOffice",
            "start": {"dateTime": "2026-12-29T00:00:00+08:00"},
            "end": {"dateTime": "2026-12-30T00:00:00+08:00"},
        }]
        self._write_conf({
            "timezone": "Asia/Shanghai",
            "calendars": {
                "work": {"provider": "google", "calendar_id": "primary", "token_file": str(tok_w), "api_base": self.server.api_base},
                "holidays": {"provider": "ics", "ics": {"path": str(ics_file)}, "readonly": True},
            },
        })

        self.mod.cs.reminders = [
            {"id": "r1", "target": "secretary", "status": "pending", "due": "2026-12-28T10:00:00+08:00", "text": "Review PR"},
            {"id": "r2", "target": "worker-x", "status": "pending", "due": "2026-12-28T10:00:00+08:00", "text": "Worker job"},
        ]
        conf = self.mod.load_conf()
        now_t = dt.datetime(2026, 12, 26, 9, 0, tzinfo=self.mod.resolve_tz("Asia/Shanghai"))
        actions = self.mod.defer_secretary_reminders(conf, now_t=now_t, dry_run=False, notify=False)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["id"], "r1")
        # Skips both Dec 28 (ICS holiday) and Dec 29 (Google OOO) -> moves to Dec 30
        self.assertTrue(actions[0]["new_due"].startswith("2026-12-30T10:00:00"))
        # Worker reminder is untouched
        self.assertEqual(self.mod.cs.reminders[1]["due"], "2026-12-28T10:00:00+08:00")


if __name__ == "__main__":
    unittest.main()
