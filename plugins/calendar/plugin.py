"""Calendar: multi-calendar schedules and OOO, avoid conflicts, defer secretary reminders on leave.

    curia plugin calendar today [--calendar NAME ...] [--json]
    curia plugin calendar range START [END] [--days N] [--calendar NAME ...] [--json]
    curia plugin calendar ooo [--days N] [--calendar NAME ...] [--json]
    curia plugin calendar freebusy [START] [END] [--work-hours HH:MM-HH:MM] [--min-minutes N] [--user-id ID] [--calendar NAME ...] [--json]
    curia plugin calendar search QUERY [--start ...] [--end ...] [--days N] [--calendar NAME ...] [--json]
    curia plugin calendar check [--dry-run] [--days N] [--calendar NAME ...]
    curia plugin calendar list [--json]
    curia plugin calendar add NAME --provider google|lark|ics|command [...]
    curia plugin calendar remove NAME
    curia plugin calendar set-default NAME
    curia plugin calendar auth TARGET [--credentials-file PATH] [--token-file PATH] [--write] [--no-browser]
    curia plugin calendar create --title ... --start ... --end ... [--calendar NAME] [--confirmed-by-user]
    curia plugin calendar update --event-id ID [--calendar NAME] [--title ...] [--start ...] [--end ...] [--confirmed-by-user]
    curia plugin calendar delete --event-id ID [--calendar NAME] [--confirmed-by-user]

Config: $CURIA_HOME/calendar.json
    Legacy single-calendar (100% backward-compatible):
      {"provider": "lark"}
      {"provider": "ics", "ics": {"path": "~/calendar.ics"}}
      {"provider": "google", "google": {"calendar_id": "primary", "token_file": "~/.curia/google-tokens/default.json"}}
      {"provider": "command", "command": {"events": ["/path/to/fetch.sh", "{start}", "{end}"]}}

    Multi-calendar (multiple Google accounts, multiple calendar_ids, ICS/Lark/Command):
      {
        "default_calendar": "personal",
        "google_accounts": {
          "personal": {"credentials_file": "~/.curia/google-creds.json", "token_file": "~/.curia/google-tokens/personal.json"},
          "work":     {"credentials_file": "~/.curia/google-creds.json", "token_file": "~/.curia/google-tokens/work.json"}
        },
        "calendars": {
          "personal": {"provider": "google", "account": "personal", "calendar_id": "primary"},
          "work":     {"provider": "google", "account": "work", "calendar_id": "primary"},
          "team":     {"provider": "google", "account": "work", "calendar_id": "team@group.calendar.google.com", "readonly": true},
          "holidays": {"provider": "ics", "ics": {"path": "~/holidays.ics"}, "readonly": true}
        }
      }

Enable: ln -s <repo>/plugins/calendar ~/.curia/plugins/calendar
"""
import contextlib
import datetime as dt
import hashlib
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

DEFAULT_WORKDAYS = (1, 2, 3, 4, 5)
DEFAULT_LOOKAHEAD_DAYS = 14
DEFAULT_SYNC_MINUTES = 30
DEFAULT_CACHE_TTL_SECS = 300
DEFAULT_WORK_HOURS = "09:30-18:30"
DEFAULT_MIN_SLOT_MINUTES = 30
MAX_DEFER_SEARCH_DAYS = 60
DAILY_CONTEXT_MAX_CHARS = 1400

GOOGLE_API_BASE = "https://www.googleapis.com/calendar/v3"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_SCOPE_READONLY = "https://www.googleapis.com/auth/calendar.readonly"
GOOGLE_SCOPE_EVENTS = "https://www.googleapis.com/auth/calendar.events"

CALENDAR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

NATIVE_OOO_TYPES = frozenset({
    "ooo", "outofoffice", "out_of_office", "out-of-office",
    "leave", "time_off", "timeoff", "time-off", "vacation", "holiday", "pto",
})
NATIVE_OOO_ICS_CATEGORIES = frozenset({
    "ooo", "out of office", "leave", "time off", "vacation", "holiday", "pto",
    "休假", "请假", "年假", "公共假期", "法定假日",
})
LARK_LEAVE_DESC_MARKERS = (
    "请假系统中的休假申请",
    "leave request in the time off system",
)
DEFAULT_OOO_KEYWORDS = (
    "休假", "请假", "年假", "病假", "事假", "公共假期", "法定假日", "调休",
    "ooo", "out of office", "time off", "public holiday", "pto", "vacation", "annual leave",
)
WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
WEEKDAY_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
ICS_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


class Failed(Exception):
    pass


def tr(zh, en):
    return cs.tr(zh, en)


def conf_path():
    return cs.HOME / "calendar.json"


def state_path():
    return cs.HOME / "calendar-state.json"


def cache_path():
    return cs.HOME / "calendar-cache.json"


def google_tokens_dir():
    return cs.HOME / "google-tokens"


def atomic_write_json(path, payload, *, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is not None:
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if mode is not None:
            os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def resolve_tz(name=""):
    if name and ZoneInfo is not None:
        try:
            return ZoneInfo(str(name))
        except Exception:
            pass
    return dt.datetime.now().astimezone().tzinfo


def now_local(conf=None, now_t=None):
    tz = resolve_tz((conf or {}).get("timezone", ""))
    base = now_t or dt.datetime.now().astimezone()
    if base.tzinfo is None:
        return base.replace(tzinfo=tz)
    return base.astimezone(tz)


def weekday_label(d):
    return tr(WEEKDAY_ZH[d.weekday()], WEEKDAY_EN[d.weekday()])


def setup_text(path):
    return tr(
        f"""日历插件还没配置（{path} 不存在）。写入配置或使用 `curia plugin calendar add` 添加后运行 `curia plugin calendar check` 验证：
1. 多 Google 日历（支持多账号独立 token 与同账号多 calendar_id）：
   cat > {path} <<'EOF'
   {{
     "default_calendar": "personal",
     "google_accounts": {{
       "personal": {{"credentials_file": "~/.curia/google-credentials.json", "token_file": "~/.curia/google-tokens/personal.json"}},
       "work":     {{"credentials_file": "~/.curia/google-credentials.json", "token_file": "~/.curia/google-tokens/work.json"}}
     }},
     "calendars": {{
       "personal": {{"provider": "google", "account": "personal", "calendar_id": "primary"}},
       "work":     {{"provider": "google", "account": "work", "calendar_id": "primary"}},
       "team":     {{"provider": "google", "account": "work", "calendar_id": "team@group.calendar.google.com", "readonly": true}}
     }}
   }}
   EOF
2. 飞书（调用本机 `lark-cli --as user`，只读）：
   cat > {path} <<'EOF'
   {{"provider": "lark"}}
   EOF
3. 通用 ICS 文件或只读订阅链接：
   cat > {path} <<'EOF'
   {{"provider": "ics", "ics": {{"path": "~/calendar.ics"}}}}
   EOF
4. 自定义命令后端（脚本输出事件 JSON 数组）：
   cat > {path} <<'EOF'
   {{"provider": "command", "command": {{"events": ["/path/to/cal.sh", "{{start}}", "{{end}}"]}}}}
   EOF""",
        f"""Calendar plugin is not configured ({path} does not exist). Create the config (or run `curia plugin calendar add`) and verify with `curia plugin calendar check`:
1. Multiple Google Calendars (multiple accounts & multiple calendar_ids):
   cat > {path} <<'EOF'
   {{
     "default_calendar": "personal",
     "google_accounts": {{
       "personal": {{"credentials_file": "~/.curia/google-credentials.json", "token_file": "~/.curia/google-tokens/personal.json"}},
       "work":     {{"credentials_file": "~/.curia/google-credentials.json", "token_file": "~/.curia/google-tokens/work.json"}}
     }},
     "calendars": {{
       "personal": {{"provider": "google", "account": "personal", "calendar_id": "primary"}},
       "work":     {{"provider": "google", "account": "work", "calendar_id": "primary"}},
       "team":     {{"provider": "google", "account": "work", "calendar_id": "team@group.calendar.google.com", "readonly": true}}
     }}
   }}
   EOF
2. Lark (uses local `lark-cli --as user`, read-only):
   cat > {path} <<'EOF'
   {{"provider": "lark"}}
   EOF
3. Generic ICS file or read-only URL:
   cat > {path} <<'EOF'
   {{"provider": "ics", "ics": {{"path": "~/calendar.ics"}}}}
   EOF
4. Custom command backend (script printing a JSON array of events):
   cat > {path} <<'EOF'
   {{"provider": "command", "command": {{"events": ["/path/to/cal.sh", "{{start}}", "{{end}}"]}}}}
   EOF""",
    )


def _positive_int(val, default, lo=1, hi=3650):
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _normalize_google_account(acct_name, raw_acct):
    if not isinstance(raw_acct, dict):
        raw_acct = {}
    default_token = str(google_tokens_dir() / f"{acct_name}.json") if acct_name else ""
    return {
        "credentials_file": str(raw_acct.get("credentials_file") or "").strip(),
        "token_file": str(raw_acct.get("token_file") or default_token).strip(),
        "access_token": str(raw_acct.get("access_token") or "").strip(),
        "client_id": str(raw_acct.get("client_id") or "").strip(),
        "client_secret": str(raw_acct.get("client_secret") or "").strip(),
        "token_uri": str(raw_acct.get("token_uri") or GOOGLE_TOKEN_URI).strip(),
        "api_base": str(raw_acct.get("api_base") or GOOGLE_API_BASE).strip(),
        "timeout": _positive_int(raw_acct.get("timeout"), 20, 3, 120),
    }


def _normalize_calendar_entry(name, entry, global_tz, google_accounts, path):
    if not isinstance(entry, dict):
        raise Failed(tr(f"{path} 中日历 {name!r} 必须是 JSON 对象",
                        f"calendar {name!r} in {path} must be a JSON object"))
    provider = str(entry.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        choices = ", ".join(sorted(PROVIDERS))
        raise Failed(tr(f"{path} 中日历 {name!r} 的 provider 无效：{provider!r}（支持：{choices}）",
                        f"invalid provider for calendar {name!r} in {path}: {provider!r} (supported: {choices})"))

    lark_raw = entry.get("lark") if isinstance(entry.get("lark"), dict) else {}
    ics_raw = entry.get("ics") if isinstance(entry.get("ics"), dict) else {}
    cmd_raw = entry.get("command") if isinstance(entry.get("command"), dict) else {}
    goog_raw = entry.get("google") if isinstance(entry.get("google"), dict) else {}

    acct_name = str(entry.get("account") or goog_raw.get("account") or "").strip()
    if acct_name and acct_name in google_accounts:
        acct_base = dict(google_accounts[acct_name])
    elif acct_name:
        acct_base = _normalize_google_account(acct_name, {})
    else:
        acct_base = _normalize_google_account(name, {})

    def _gpick(key, default=""):
        if entry.get(key) not in (None, ""):
            return entry.get(key)
        if goog_raw.get(key) not in (None, ""):
            return goog_raw.get(key)
        if acct_base.get(key) not in (None, ""):
            return acct_base.get(key)
        return default

    google_cfg = {
        "account": acct_name,
        "calendar_id": str(_gpick("calendar_id", "primary")).strip() or "primary",
        "credentials_file": str(_gpick("credentials_file", "")).strip(),
        "token_file": str(_gpick("token_file", "")).strip(),
        "access_token": str(_gpick("access_token", "")).strip(),
        "client_id": str(_gpick("client_id", "")).strip(),
        "client_secret": str(_gpick("client_secret", "")).strip(),
        "token_uri": str(_gpick("token_uri", GOOGLE_TOKEN_URI)).strip() or GOOGLE_TOKEN_URI,
        "api_base": str(_gpick("api_base", GOOGLE_API_BASE)).strip() or GOOGLE_API_BASE,
        "timeout": _positive_int(_gpick("timeout", 20), 20, 3, 120),
    }

    lark_cfg = {
        "bin": str(entry.get("bin") or lark_raw.get("bin") or "lark-cli").strip(),
        "identity": str(entry.get("identity") or lark_raw.get("identity") or "user").strip(),
        "calendar_id": str(
            (entry.get("calendar_id") if provider == "lark" else None)
            or lark_raw.get("calendar_id") or "primary"
        ).strip(),
        "timeout": _positive_int(lark_raw.get("timeout", entry.get("timeout")), 20, 3, 120),
    }

    ics_cfg = {
        "path": str(entry.get("path") or ics_raw.get("path") or "").strip(),
        "url": str(entry.get("url") or ics_raw.get("url") or "").strip(),
        "self_email": str(entry.get("self_email") or ics_raw.get("self_email") or "").strip().lower(),
        "timeout": _positive_int(ics_raw.get("timeout", entry.get("timeout")), 15, 3, 120),
    }

    cmd_cfg = {
        "events": list(cmd_raw.get("events") or (entry.get("events") if provider == "command" else None) or []),
        "freebusy": list(cmd_raw.get("freebusy") or []),
        "search": list(cmd_raw.get("search") or []),
        "create": list(cmd_raw.get("create") or []),
        "update": list(cmd_raw.get("update") or []),
        "delete": list(cmd_raw.get("delete") or []),
        "timeout": _positive_int(cmd_raw.get("timeout", entry.get("timeout")), 20, 3, 120),
    }

    return {
        "name": name,
        "provider": provider,
        "enabled": bool(entry.get("enabled", True)),
        "readonly": bool(entry.get("readonly", False)),
        "timezone": str(entry.get("timezone") or global_tz).strip(),
        "google": google_cfg,
        "lark": lark_cfg,
        "ics": ics_cfg,
        "command": cmd_cfg,
    }


def load_conf(required=True):
    path = conf_path()
    if not path.exists():
        if required:
            raise Failed(setup_text(path))
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Failed(tr(f"{path} 读取失败：{e}", f"failed to read {path}: {e}")) from None
    if not isinstance(raw, dict):
        raise Failed(tr(f"{path} 必须是 JSON 对象", f"{path} must be a JSON object"))

    global_tz = str(raw.get("timezone") or "").strip()
    raw_workdays = raw.get("workdays", DEFAULT_WORKDAYS)
    if not isinstance(raw_workdays, (list, tuple)):
        workdays = list(DEFAULT_WORKDAYS)
    else:
        workdays = sorted({int(x) for x in raw_workdays if isinstance(x, int) and 1 <= x <= 7}) or list(DEFAULT_WORKDAYS)

    base_kw = raw.get("ooo_keywords")
    if isinstance(base_kw, list):
        ooo_keywords = [str(k).strip() for k in base_kw if str(k).strip()]
    else:
        ooo_keywords = list(DEFAULT_OOO_KEYWORDS)
    extra_kw = raw.get("extra_ooo_keywords") or []
    if isinstance(extra_kw, list):
        for k in extra_kw:
            ks = str(k).strip()
            if ks and ks not in ooo_keywords:
                ooo_keywords.append(ks)

    write_raw = raw.get("write") if isinstance(raw.get("write"), dict) else {}
    google_accounts_raw = raw.get("google_accounts") if isinstance(raw.get("google_accounts"), dict) else {}
    google_accounts = {
        str(k).strip(): _normalize_google_account(str(k).strip(), v)
        for k, v in google_accounts_raw.items()
        if str(k).strip()
    }

    calendars = {}
    if "calendars" in raw and raw["calendars"] is not None:
        raw_cals = raw["calendars"]
        if isinstance(raw_cals, dict):
            for cname, centry in raw_cals.items():
                cname_s = str(cname).strip()
                if not cname_s:
                    raise Failed(tr(f"{path} 中存在空日历名", f"empty calendar name in {path}"))
                calendars[cname_s] = _normalize_calendar_entry(cname_s, centry, global_tz, google_accounts, path)
        elif isinstance(raw_cals, list):
            for idx, centry in enumerate(raw_cals):
                if not isinstance(centry, dict) or not str(centry.get("name") or "").strip():
                    raise Failed(tr(f"{path} 中 calendars[{idx}] 缺少 name 字段",
                                    f"calendars[{idx}] in {path} is missing 'name'"))
                cname_s = str(centry["name"]).strip()
                if cname_s in calendars:
                    raise Failed(tr(f"{path} 中存在重复日历名：{cname_s!r}",
                                    f"duplicate calendar name in {path}: {cname_s!r}"))
                calendars[cname_s] = _normalize_calendar_entry(cname_s, centry, global_tz, google_accounts, path)
        else:
            raise Failed(tr(f"{path} 的 calendars 必须是对象或数组",
                            f"'calendars' in {path} must be a JSON object or array"))
        if not calendars:
            raise Failed(tr(f"{path} 的 calendars 不能为空", f"'calendars' in {path} cannot be empty"))
        is_legacy = False
    else:
        # 100% backward-compatible legacy single-calendar config
        cal_name = str(raw.get("name") or "default").strip() or "default"
        calendars[cal_name] = _normalize_calendar_entry(cal_name, raw, global_tz, google_accounts, path)
        is_legacy = True

    default_cal = str(raw.get("default_calendar") or "").strip()
    if default_cal:
        if default_cal not in calendars:
            raise Failed(tr(
                f"{path} 的 default_calendar {default_cal!r} 不在已配置日历中（可选：{', '.join(calendars)}）",
                f"default_calendar {default_cal!r} in {path} is not in configured calendars ({', '.join(calendars)})",
            ))
    else:
        enabled_names = [n for n, c in calendars.items() if c["enabled"]]
        default_cal = enabled_names[0] if enabled_names else next(iter(calendars))

    primary_cal = calendars[default_cal]
    multi_calendar = (not is_legacy) and (len(calendars) > 1 or list(calendars.keys()) != ["default"])
    top_provider = "multi" if len(calendars) > 1 else primary_cal["provider"]

    return {
        "provider": top_provider,
        "multi_calendar": multi_calendar,
        "default_calendar": default_cal,
        "google_accounts": google_accounts,
        "calendars": calendars,
        "timezone": global_tz,
        "workdays": tuple(workdays),
        "ooo_lookahead_days": _positive_int(raw.get("ooo_lookahead_days"), DEFAULT_LOOKAHEAD_DAYS, 1, 90),
        "sync_interval_minutes": _positive_int(raw.get("sync_interval_minutes"), DEFAULT_SYNC_MINUTES, 1, 1440),
        "cache_ttl_seconds": _positive_int(raw.get("cache_ttl_seconds"), DEFAULT_CACHE_TTL_SECS, 0, 86400),
        "auto_defer_secretary_reminders": bool(raw.get("auto_defer_secretary_reminders", True)),
        "conflict_window_minutes": _positive_int(raw.get("conflict_window_minutes"), 0, 0, 180),
        "ooo_keywords": tuple(ooo_keywords),
        "work_hours": str(raw.get("work_hours") or DEFAULT_WORK_HOURS).strip(),
        "write": {
            "enabled": bool(write_raw.get("enabled", False)),
            "require_confirmation": bool(write_raw.get("require_confirmation", True)),
        },
        # Legacy top-level backend configs kept populated from default calendar for backward compatibility
        "google": primary_cal["google"],
        "lark": primary_cal["lark"],
        "ics": primary_cal["ics"],
        "command": primary_cal["command"],
    }


def parse_calendar_filter(raw_values):
    """Parse repeatable / comma-separated --calendar flags into a deduplicated list."""
    if not raw_values:
        return []
    if isinstance(raw_values, str):
        raw_values = [raw_values]
    out = []
    for item in raw_values:
        for piece in str(item).split(","):
            name = piece.strip()
            if name and name not in out:
                out.append(name)
    return out


def select_calendars(conf, calendar_names=None):
    """Return ordered list of (name, cal_conf) to query."""
    cals = conf.get("calendars") or {}
    requested = parse_calendar_filter(calendar_names)
    if requested:
        unknown = [n for n in requested if n not in cals]
        if unknown:
            avail = ", ".join(cals.keys()) or tr("无", "none")
            raise Failed(tr(
                f"未知日历名：{', '.join(unknown)}（已配置：{avail}）",
                f"unknown calendar(s): {', '.join(unknown)} (configured: {avail})",
            ))
        return [(n, cals[n]) for n in requested]
    selected = [(n, c) for n, c in cals.items() if c.get("enabled", True)]
    if not selected:
        raise Failed(tr("没有已启用的日历源，请在 calendar.json 中启用至少一个日历。",
                        "no enabled calendars; enable at least one calendar in calendar.json"))
    return selected


# ---------- unified event model & OOO classification ----------

def parse_dt_field(val, tz):
    """Parse a datetime / date / timestamp / Lark / Google time object into (aware_dt, is_date_only, tz_name)."""
    tz_name = ""
    if isinstance(val, dt.datetime):
        d = val if val.tzinfo else val.replace(tzinfo=tz)
        return d.astimezone(tz), False, ""
    if isinstance(val, dt.date):
        return dt.datetime(val.year, val.month, val.day, tzinfo=tz), True, ""
    if isinstance(val, dict):
        tz_name = str(val.get("timezone") or val.get("timeZone") or "").strip()
        item_tz = resolve_tz(tz_name) if tz_name else tz
        if val.get("date") and not (val.get("datetime") or val.get("date_time") or val.get("dateTime")):
            d = dt.date.fromisoformat(str(val["date"]).strip()[:10])
            return dt.datetime(d.year, d.month, d.day, tzinfo=item_tz).astimezone(tz), True, tz_name
        for k in ("datetime", "date_time", "dateTime"):
            if val.get(k):
                d, date_only, _ = parse_dt_field(val[k], item_tz)
                return d.astimezone(tz), date_only, tz_name
        if val.get("timestamp") is not None and str(val["timestamp"]).strip():
            ts = float(val["timestamp"])
            if ts > 1e12:
                ts /= 1000.0
            return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone(tz), False, tz_name
        raise ValueError(f"unsupported time dict: {val!r}")
    if isinstance(val, (int, float)):
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone(tz), False, ""
    s = str(val or "").strip()
    if not s:
        raise ValueError("empty datetime")
    if re.fullmatch(r"\d{10,13}", s):
        ts = float(s)
        if ts > 1e12:
            ts /= 1000.0
        return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).astimezone(tz), False, ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = dt.date.fromisoformat(s)
        return dt.datetime(d.year, d.month, d.day, tzinfo=tz), True, ""
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    d = dt.datetime.fromisoformat(iso)
    if d.tzinfo is None:
        d = d.replace(tzinfo=tz)
    return d.astimezone(tz), False, tz_name


def is_all_day_span(start_dt, end_dt, start_date_only=False, end_date_only=False, explicit=None):
    if explicit is not None:
        return bool(explicit)
    if start_date_only or end_date_only:
        return True
    if start_dt.hour == 0 and start_dt.minute == 0 and start_dt.second == 0 and end_dt > start_dt:
        if end_dt.hour == 23 and end_dt.minute == 59:
            return True
        if end_dt.hour == 0 and end_dt.minute == 0 and end_dt.second == 0:
            return True
    return False


def effective_end(event):
    """Exclusive upper bound for interval overlap. Lark all-day / leave events end at 23:59:59;
    treat that as covering through 24:00:00 (next day 00:00:00) so there is no 1s gap."""
    end = event["end"]
    if event.get("all_day") and end.hour == 23 and end.minute == 59:
        nxt = end.date() + dt.timedelta(days=1)
        return dt.datetime(nxt.year, nxt.month, nxt.day, tzinfo=end.tzinfo)
    return end


def event_covers_dates(event):
    """Sorted list of local dates covered by an event."""
    start = event["start"]
    end_eff = effective_end(event)
    if end_eff <= start:
        return [start.date()]
    last = (end_eff - dt.timedelta(seconds=1)).date()
    days = []
    cur = start.date()
    while cur <= last and len(days) < 366:
        days.append(cur)
        cur += dt.timedelta(days=1)
    return days


def normalize_rsvp(val):
    s = str(val or "").strip().lower().replace("-", "_")
    mapping = {
        "accept": "accept", "accepted": "accept",
        "decline": "decline", "declined": "decline",
        "tentative": "tentative", "maybe": "tentative",
        "needs_action": "needs_action", "needsaction": "needs_action", "pending": "needs_action",
        "not_applicable": "none", "none": "none", "": "accept",
    }
    return mapping.get(s, s or "accept")


def classify_event(summary, *, all_day=False, rsvp="accept", raw_status="confirmed",
                   free_busy_status="busy", event_type="", description="", categories=(),
                   ms_busy_status="", ooo_keywords=DEFAULT_OOO_KEYWORDS):
    """Classify an event into (kind, ooo_reason) where kind is 'ooo' | 'busy' | 'free'.
    Native OOO/leave markers always take precedence; configurable keywords act as fallback for
    all-day events (so a 1-hour meeting mentioning 'leave' in its title won't trigger OOO)."""
    status_l = str(raw_status or "confirmed").strip().lower()
    rsvp_n = normalize_rsvp(rsvp)
    if status_l == "cancelled" or rsvp_n == "decline":
        return "free", ""
    et = str(event_type or "").strip().lower()
    if et in NATIVE_OOO_TYPES:
        return "ooo", f"native:event_type={et}"
    if str(ms_busy_status or "").strip().upper() == "OOF":
        return "ooo", "native:x-microsoft-cdo-busystatus=OOF"
    for cat in categories or ():
        cl = str(cat or "").strip().lower()
        if cl in NATIVE_OOO_ICS_CATEGORIES:
            return "ooo", f"native:category={cat}"
    desc = str(description or "")
    desc_l = desc.lower()
    for marker in LARK_LEAVE_DESC_MARKERS:
        if marker.lower() in desc_l:
            return "ooo", "native:lark_time_off"
    if all_day:
        title_l = str(summary or "").lower()
        for kw in ooo_keywords or ():
            kw_s = str(kw).strip()
            if not kw_s:
                continue
            if re.fullmatch(r"[A-Za-z0-9 ]+", kw_s):
                if re.search(rf"(?<![A-Za-z0-9]){re.escape(kw_s.lower())}(?![A-Za-z0-9])", title_l):
                    return "ooo", f"keyword:{kw_s}"
            elif kw_s.lower() in title_l:
                return "ooo", f"keyword:{kw_s}"
    fb = str(free_busy_status or "busy").strip().lower()
    if fb in ("free", "transparent"):
        return "free", ""
    return "busy", ""


def normalize_event(raw, source, conf, tz, *, calendar_name="default"):
    """Convert a provider-specific event dict into the unified event model."""
    start_raw = raw.get("start_time") if raw.get("start_time") is not None else raw.get("start")
    end_raw = raw.get("end_time") if raw.get("end_time") is not None else raw.get("end")
    start_dt, s_date_only, tz_name = parse_dt_field(start_raw, tz)
    if end_raw is not None:
        end_dt, e_date_only, end_tz = parse_dt_field(end_raw, tz)
        tz_name = tz_name or end_tz
    else:
        end_dt = start_dt + (dt.timedelta(days=1) if s_date_only else dt.timedelta(hours=1))
        e_date_only = s_date_only
    explicit_all_day = raw.get("all_day") if "all_day" in raw else raw.get("allDay")
    all_day = is_all_day_span(start_dt, end_dt, s_date_only, e_date_only, explicit=explicit_all_day)
    summary = str(raw.get("summary") or raw.get("title") or tr("（无标题）", "(untitled)")).strip()
    rsvp = normalize_rsvp(raw.get("self_rsvp_status") or raw.get("rsvp_status") or raw.get("rsvp"))
    raw_status = str(raw.get("status") or raw.get("raw_status") or "confirmed").strip().lower()
    fb = str(raw.get("free_busy_status") or raw.get("freeBusy") or raw.get("transparency") or "busy").strip().lower()
    event_type = raw.get("event_type") or raw.get("eventType") or raw.get("kind") or raw.get("type") or ""
    if str(event_type).strip().lower() in ("default", "normal", "busy", "free", "meeting"):
        event_type = ""
    categories = raw.get("categories") or ()
    if isinstance(categories, str):
        categories = [c.strip() for c in categories.split(",") if c.strip()]
    kind, ooo_reason = classify_event(
        summary,
        all_day=all_day,
        rsvp=rsvp,
        raw_status=raw_status,
        free_busy_status=fb,
        event_type=event_type,
        description=raw.get("description") or "",
        categories=categories,
        ms_busy_status=raw.get("ms_busy_status") or "",
        ooo_keywords=conf.get("ooo_keywords", DEFAULT_OOO_KEYWORDS),
    )
    if str(raw.get("kind") or "").strip().lower() == "free" and not ooo_reason:
        kind = "free"
    organizer = raw.get("organizer") or raw.get("event_organizer") or ""
    if isinstance(organizer, dict):
        organizer = (organizer.get("displayName") or organizer.get("display_name")
                     or organizer.get("name") or organizer.get("email") or "")
    return {
        "id": str(raw.get("event_id") or raw.get("id") or raw.get("uid") or ""),
        "summary": summary,
        "start": start_dt,
        "end": end_dt,
        "all_day": all_day,
        "kind": kind,
        "rsvp": rsvp,
        "ooo_reason": ooo_reason,
        "source": source,
        "calendar": str(raw.get("calendar") or calendar_name or "default"),
        "timezone": tz_name or str(start_dt.tzinfo or ""),
        "organizer": str(organizer).strip(),
        "link": str(raw.get("htmlLink") or raw.get("app_link") or raw.get("link") or "").strip(),
        "raw_status": raw_status,
    }


def serialize_event(ev):
    return {
        **ev,
        "start": ev["start"].isoformat(timespec="seconds"),
        "end": ev["end"].isoformat(timespec="seconds"),
    }


def deserialize_event(raw, tz):
    out = dict(raw)
    out["start"], _, _ = parse_dt_field(raw["start"], tz)
    out["end"], _, _ = parse_dt_field(raw["end"], tz)
    out.setdefault("calendar", "default")
    return out


def sort_events(events):
    return sorted(events, key=lambda e: (e["start"], 0 if e["kind"] == "ooo" else 1, e.get("calendar", ""), e["summary"]))


def filter_overlapping(events, start_dt, end_dt):
    return [e for e in events if effective_end(e) > start_dt and e["start"] < end_dt]


# ---------- backends ----------

class CalendarBackend:
    name = "base"

    def __init__(self, conf, *, calendar_name="default", cal_conf=None):
        self.conf = conf
        self.calendar_name = calendar_name
        self.cal_conf = cal_conf if cal_conf is not None else conf
        self.tz = resolve_tz(self.cal_conf.get("timezone") or conf.get("timezone", ""))

    def list_events(self, start_dt, end_dt):
        raise NotImplementedError

    def freebusy(self, start_dt, end_dt, user_id=None):
        events = self.list_events(start_dt, end_dt)
        busy = []
        for e in events:
            if e["kind"] in ("busy", "ooo"):
                busy.append({
                    "start": max(e["start"], start_dt),
                    "end": min(effective_end(e), end_dt),
                    "rsvp": e["rsvp"],
                    "kind": e["kind"],
                    "summary": e["summary"],
                    "calendar": e.get("calendar", self.calendar_name),
                })
        return sorted(busy, key=lambda b: (b["start"], b["end"]))

    def search(self, query, start_dt, end_dt):
        q = str(query or "").strip().lower()
        events = self.list_events(start_dt, end_dt)
        if not q:
            return events
        return [e for e in events if q in e["summary"].lower() or q in e["organizer"].lower()]

    def check_health(self):
        return {"ok": True, "detail": self.name}

    def create_event(self, title, start_dt, end_dt, *, all_day=False, attendees=(), description="", location=""):
        raise Failed(tr(
            f"后端 {self.name} 暂不支持创建日程。",
            f"backend {self.name!r} does not support creating events yet.",
        ))

    def update_event(self, event_id, *, title=None, start_dt=None, end_dt=None, all_day=None,
                     attendees=None, description=None, location=None):
        raise Failed(tr(
            f"后端 {self.name} 暂不支持修改日程。",
            f"backend {self.name!r} does not support updating events yet.",
        ))

    def delete_event(self, event_id):
        raise Failed(tr(
            f"后端 {self.name} 暂不支持删除日程。",
            f"backend {self.name!r} does not support deleting events yet.",
        ))


class GoogleCalendarBackend(CalendarBackend):
    name = "google"

    def _gconf(self):
        return self.cal_conf["google"]

    def _load_client_credentials(self):
        gc = self._gconf()
        client_id = gc.get("client_id", "")
        client_secret = gc.get("client_secret", "")
        token_uri = gc.get("token_uri") or GOOGLE_TOKEN_URI
        auth_uri = GOOGLE_AUTH_URI
        creds_file = gc.get("credentials_file", "")
        if creds_file:
            p = Path(creds_file).expanduser()
            if p.exists():
                raw = read_json(p, {})
                block = raw.get("installed") or raw.get("web") or raw
                if isinstance(block, dict):
                    client_id = client_id or str(block.get("client_id") or "").strip()
                    client_secret = client_secret or str(block.get("client_secret") or "").strip()
                    token_uri = str(block.get("token_uri") or token_uri).strip() or GOOGLE_TOKEN_URI
                    auth_uri = str(block.get("auth_uri") or auth_uri).strip() or GOOGLE_AUTH_URI
        return {
            "client_id": client_id,
            "client_secret": client_secret,
            "token_uri": token_uri,
            "auth_uri": auth_uri,
        }

    def _token_path(self):
        tf = self._gconf().get("token_file", "")
        if not tf:
            return None
        return Path(tf).expanduser()

    def _load_token_data(self):
        p = self._token_path()
        if p is None or not p.exists():
            return {}
        data = read_json(p, None)
        if not isinstance(data, dict):
            raise Failed(tr(f"Google token 文件损坏（{p}）", f"corrupted Google token file ({p})"))
        return data

    def _save_token_data(self, data):
        p = self._token_path()
        if p is None:
            return
        atomic_write_json(p, data, mode=0o600)

    def _token_is_expired(self, token_data, now_ts=None):
        ts_now = time.time() if now_ts is None else now_ts
        if token_data.get("expires_at") is not None:
            with contextlib.suppress(TypeError, ValueError):
                return float(token_data["expires_at"]) <= ts_now + 60
        if token_data.get("expiry"):
            with contextlib.suppress(ValueError):
                exp_dt, _, _ = parse_dt_field(token_data["expiry"], dt.timezone.utc)
                return exp_dt.timestamp() <= ts_now + 60
        return False

    def _refresh_access_token(self, token_data):
        refresh_token = str(token_data.get("refresh_token") or "").strip()
        if not refresh_token:
            raise Failed(tr(
                f"Google 日历 {self.calendar_name!r} 的 token 已过期且缺少 refresh_token，请运行 `curia plugin calendar auth {self.calendar_name}` 重新授权",
                f"Google calendar {self.calendar_name!r} token expired and has no refresh_token; run `curia plugin calendar auth {self.calendar_name}`",
            ))
        creds = self._load_client_credentials()
        client_id = str(token_data.get("client_id") or creds["client_id"]).strip()
        client_secret = str(token_data.get("client_secret") or creds["client_secret"]).strip()
        token_uri = str(token_data.get("token_uri") or creds["token_uri"] or GOOGLE_TOKEN_URI).strip()
        if not client_id or not client_secret:
            raise Failed(tr(
                f"Google 日历 {self.calendar_name!r} 刷新 token 缺少 client_id/client_secret，请配置 credentials_file",
                f"Google calendar {self.calendar_name!r} missing client_id/client_secret to refresh token; configure credentials_file",
            ))
        form = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request(
            token_uri,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            method="POST",
        )
        timeout = self._gconf()["timeout"]
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                refreshed = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = ""
            with contextlib.suppress(Exception):
                err_body = e.read().decode("utf-8", errors="replace")[:300]
            raise Failed(f"Google OAuth refresh HTTP {e.code}: {err_body or e.reason}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Failed(f"Google OAuth refresh failed: {e}") from None

        access_token = str(refreshed.get("access_token") or "").strip()
        if not access_token:
            raise Failed(f"Google OAuth refresh returned no access_token for {self.calendar_name!r}")
        expires_in = _positive_int(refreshed.get("expires_in"), 3600, 60, 86400 * 7)
        expires_at = time.time() + expires_in
        updated = dict(token_data)
        updated["access_token"] = access_token
        updated["token"] = access_token
        updated["expires_at"] = expires_at
        updated["expiry"] = dt.datetime.fromtimestamp(expires_at, tz=dt.timezone.utc).isoformat(timespec="seconds")
        if refreshed.get("refresh_token"):
            updated["refresh_token"] = refreshed["refresh_token"]
        if refreshed.get("scope"):
            updated["scope"] = refreshed["scope"]
        with contextlib.suppress(OSError):
            self._save_token_data(updated)
        return access_token

    def _get_access_token(self, force_refresh=False):
        gc = self._gconf()
        if gc.get("access_token") and not force_refresh:
            return gc["access_token"]
        tp = self._token_path()
        if tp is None or not tp.exists():
            hint = gc.get("account") or self.calendar_name
            raise Failed(tr(
                f"找不到 Google OAuth token 文件（{tp or '未配置'}），请先运行 `curia plugin calendar auth {hint}` 授权",
                f"Google OAuth token file not found ({tp or 'unset'}); run `curia plugin calendar auth {hint}` first",
            ))
        token_data = self._load_token_data()
        access_token = str(token_data.get("access_token") or token_data.get("token") or "").strip()
        if force_refresh or not access_token or self._token_is_expired(token_data):
            return self._refresh_access_token(token_data)
        return access_token

    def _api_request(self, method, path, *, query=None, body=None, retry_auth=True):
        gc = self._gconf()
        base = gc["api_base"].rstrip("/")
        url = f"{base}{path}"
        if query:
            qs = urllib.parse.urlencode([(k, v) for k, v in query.items() if v is not None and v != ""])
            if qs:
                url = f"{url}?{qs}"
        token = self._get_access_token(force_refresh=False)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "curia-calendar/2",
        }
        data_bytes = None
        if body is not None:
            data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=gc["timeout"]) as resp:
                raw_bytes = resp.read()
                if not raw_bytes:
                    return {}
                return json.loads(raw_bytes.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401 and retry_auth and not gc.get("access_token"):
                self._get_access_token(force_refresh=True)
                return self._api_request(method, path, query=query, body=body, retry_auth=False)
            err_msg = e.reason
            with contextlib.suppress(Exception):
                err_json = json.loads(e.read().decode("utf-8", errors="replace"))
                err_obj = err_json.get("error")
                if isinstance(err_obj, dict):
                    err_msg = err_obj.get("message") or err_msg
                elif isinstance(err_obj, str):
                    err_msg = err_obj
            raise Failed(f"Google Calendar ({self.calendar_name}) HTTP {e.code}: {err_msg}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Failed(f"Google Calendar ({self.calendar_name}): {e}") from None

    def _cal_id_quoted(self):
        return urllib.parse.quote(self._gconf()["calendar_id"], safe="")

    def _normalize_google_item(self, item):
        rsvp = "accept"
        for att in item.get("attendees") or ():
            if isinstance(att, dict) and att.get("self"):
                rsvp = normalize_rsvp(att.get("responseStatus"))
                break
        transp = str(item.get("transparency") or "opaque").strip().lower()
        raw = {
            "id": item.get("id") or "",
            "summary": item.get("summary") or "",
            "start": item.get("start"),
            "end": item.get("end"),
            "rsvp": rsvp,
            "status": item.get("status") or "confirmed",
            "free_busy_status": "free" if transp == "transparent" else "busy",
            "event_type": item.get("eventType") or "",
            "description": item.get("description") or "",
            "organizer": item.get("organizer") or "",
            "htmlLink": item.get("htmlLink") or "",
        }
        return normalize_event(raw, self.name, self.conf, self.tz, calendar_name=self.calendar_name)

    def _list_events_api(self, start_dt, end_dt, *, query_text=None):
        path = f"/calendars/{self._cal_id_quoted()}/events"
        events = []
        page_token = None
        for _ in range(20):
            params = {
                "singleEvents": "true",
                "orderBy": "startTime",
                "timeMin": start_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
                "timeMax": end_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
                "maxResults": "250",
            }
            if query_text:
                params["q"] = str(query_text)
            if page_token:
                params["pageToken"] = page_token
            payload = self._api_request("GET", path, query=params)
            for it in payload.get("items") or ():
                if not isinstance(it, dict) or not it.get("start"):
                    continue
                with contextlib.suppress(ValueError):
                    events.append(self._normalize_google_item(it))
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return sort_events(filter_overlapping(events, start_dt, end_dt))

    def list_events(self, start_dt, end_dt):
        return self._list_events_api(start_dt, end_dt)

    def search(self, query, start_dt, end_dt):
        return self._list_events_api(start_dt, end_dt, query_text=query)

    def freebusy(self, start_dt, end_dt, user_id=None):
        if not user_id:
            return super().freebusy(start_dt, end_dt, user_id=None)
        target_id = str(user_id).strip()
        payload = self._api_request("POST", "/freeBusy", body={
            "timeMin": start_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "timeMax": end_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "items": [{"id": target_id}],
        })
        cal_block = (payload.get("calendars") or {}).get(target_id) or {}
        if cal_block.get("errors"):
            raise Failed(f"Google freeBusy ({target_id}): {cal_block['errors']}")
        out = []
        for b in cal_block.get("busy") or ():
            s_dt, _, _ = parse_dt_field(b.get("start"), self.tz)
            e_dt, _, _ = parse_dt_field(b.get("end"), self.tz)
            out.append({
                "start": s_dt,
                "end": e_dt,
                "rsvp": "accept",
                "kind": "busy",
                "summary": "",
                "calendar": self.calendar_name,
            })
        return sorted(out, key=lambda b: (b["start"], b["end"]))

    def check_health(self):
        payload = self._api_request("GET", f"/calendars/{self._cal_id_quoted()}")
        summary = payload.get("summary") or self._gconf()["calendar_id"]
        acct = self._gconf().get("account")
        acct_note = f", account={acct}" if acct else ""
        return {
            "ok": True,
            "detail": f"google calendar: {summary} (id={self._gconf()['calendar_id']}{acct_note})",
        }

    def _build_event_payload(self, *, title=None, start_dt=None, end_dt=None, all_day=False,
                             attendees=None, description=None, location=None):
        body = {}
        if title is not None:
            body["summary"] = str(title)
        if description is not None:
            body["description"] = str(description)
        if location is not None:
            body["location"] = str(location)
        if start_dt is not None:
            if all_day:
                body["start"] = {"date": start_dt.date().isoformat()}
            else:
                body["start"] = {"dateTime": start_dt.astimezone(self.tz).isoformat(timespec="seconds")}
        if end_dt is not None:
            if all_day:
                end_date = end_dt.date()
                if start_dt is not None and end_date <= start_dt.date():
                    end_date = start_dt.date() + dt.timedelta(days=1)
                body["end"] = {"date": end_date.isoformat()}
            else:
                body["end"] = {"dateTime": end_dt.astimezone(self.tz).isoformat(timespec="seconds")}
        if attendees is not None:
            body["attendees"] = [{"email": str(a).strip()} for a in attendees if str(a).strip()]
        return body

    def create_event(self, title, start_dt, end_dt, *, all_day=False, attendees=(), description="", location=""):
        body = self._build_event_payload(
            title=title,
            start_dt=start_dt,
            end_dt=end_dt,
            all_day=all_day,
            attendees=attendees or None,
            description=description or None,
            location=location or None,
        )
        created = self._api_request("POST", f"/calendars/{self._cal_id_quoted()}/events", body=body)
        return self._normalize_google_item(created)

    def update_event(self, event_id, *, title=None, start_dt=None, end_dt=None, all_day=None,
                     attendees=None, description=None, location=None):
        body = self._build_event_payload(
            title=title,
            start_dt=start_dt,
            end_dt=end_dt,
            all_day=bool(all_day),
            attendees=attendees,
            description=description,
            location=location,
        )
        if not body:
            raise Failed(tr("未指定任何要修改的字段", "no fields specified to update"))
        eid = urllib.parse.quote(str(event_id).strip(), safe="")
        updated = self._api_request("PATCH", f"/calendars/{self._cal_id_quoted()}/events/{eid}", body=body)
        return self._normalize_google_item(updated)

    def delete_event(self, event_id):
        eid = urllib.parse.quote(str(event_id).strip(), safe="")
        self._api_request("DELETE", f"/calendars/{self._cal_id_quoted()}/events/{eid}")
        return {"deleted": True, "event_id": str(event_id).strip(), "calendar": self.calendar_name}


class LarkBackend(CalendarBackend):
    name = "lark"

    def _run_lark(self, sub_args):
        lc = self.cal_conf["lark"]
        argv = [lc["bin"], "calendar", *sub_args, "--as", lc["identity"], "--format", "json"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=lc["timeout"])
        except FileNotFoundError:
            raise Failed(tr(f"找不到 `{lc['bin']}`：请先安装并登录 lark-cli，或在 calendar.json 改用 google/ics/command 后端",
                            f"`{lc['bin']}` not found: install and authenticate lark-cli, or switch to google/ics/command in calendar.json")) from None
        except subprocess.TimeoutExpired:
            raise Failed(tr(f"lark-cli 调用超时（>{lc['timeout']}s）", f"lark-cli timed out (>{lc['timeout']}s)")) from None
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        try:
            payload = json.loads(stdout) if stdout else {}
        except ValueError:
            msg = stderr or stdout[:200] or f"exit {proc.returncode}"
            raise Failed(tr(f"lark-cli 返回非 JSON：{msg}", f"lark-cli returned non-JSON: {msg}")) from None
        if proc.returncode != 0 or payload.get("ok") is False:
            err = payload.get("error") or payload.get("msg") or payload.get("message") or stderr or f"exit {proc.returncode}"
            raise Failed(f"lark-cli: {err}")
        return payload

    def _extract_items(self, payload):
        data = payload.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("events", "items", "list"):
                if isinstance(data.get(key), list):
                    return data[key]
        return []

    def list_events(self, start_dt, end_dt):
        lc = self.cal_conf["lark"]
        args = [
            "+agenda",
            "--start", start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "--end", end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
        ]
        if lc["calendar_id"] and lc["calendar_id"] != "primary":
            args += ["--calendar-id", lc["calendar_id"]]
        payload = self._run_lark(args)
        events = [normalize_event(it, self.name, self.conf, self.tz, calendar_name=self.calendar_name)
                  for it in self._extract_items(payload)]
        return sort_events(filter_overlapping(events, start_dt, end_dt))

    def freebusy(self, start_dt, end_dt, user_id=None):
        args = [
            "+freebusy",
            "--start", start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "--end", end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
        ]
        if user_id:
            args += ["--user-id", str(user_id).strip()]
        payload = self._run_lark(args)
        out = []
        for it in self._extract_items(payload):
            s_dt, _, _ = parse_dt_field(it.get("start_time") or it.get("start"), self.tz)
            e_dt, _, _ = parse_dt_field(it.get("end_time") or it.get("end"), self.tz)
            rsvp = normalize_rsvp(it.get("rsvp_status") or it.get("rsvp"))
            if rsvp == "decline":
                continue
            if e_dt.hour == 23 and e_dt.minute == 59:
                nxt = e_dt.date() + dt.timedelta(days=1)
                e_dt = dt.datetime(nxt.year, nxt.month, nxt.day, tzinfo=e_dt.tzinfo)
            out.append({
                "start": s_dt, "end": e_dt, "rsvp": rsvp, "kind": "busy",
                "summary": "", "calendar": self.calendar_name,
            })
        return sorted(out, key=lambda b: (b["start"], b["end"]))

    def search(self, query, start_dt, end_dt):
        lc = self.cal_conf["lark"]
        args = [
            "+search-event",
            "--query", str(query),
            "--start", start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "--end", end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
        ]
        if lc["calendar_id"] and lc["calendar_id"] != "primary":
            args += ["--calendar-id", lc["calendar_id"]]
        payload = self._run_lark(args)
        events = [normalize_event(it, self.name, self.conf, self.tz, calendar_name=self.calendar_name)
                  for it in self._extract_items(payload)]
        return sort_events(events)

    def check_health(self):
        payload = self._run_lark(["calendars", "primary"])
        cals = (payload.get("data") or {}).get("calendars") or []
        if cals and isinstance(cals[0], dict):
            cal = cals[0].get("calendar") or {}
            summary = cal.get("summary") or cal.get("calendar_id") or "primary"
            return {"ok": True, "detail": f"lark primary calendar: {summary}"}
        return {"ok": True, "detail": "lark primary calendar ready"}


# ---------- ICS (RFC 5545) parser & backend ----------

def _ics_unescape(text):
    return (text.replace("\\n", "\n").replace("\\N", "\n")
            .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\"))


def _parse_ics_dt(val, params, default_tz):
    s = val.strip()
    tzid = params.get("TZID", "").strip('"')
    tz = resolve_tz(tzid) if tzid else default_tz
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", s):
        d = dt.date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
        return dt.datetime(d.year, d.month, d.day, tzinfo=tz).astimezone(default_tz), True, tzid
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)", s)
    if not m:
        return parse_dt_field(s, default_tz)
    y, mo, da, hh, mm, ss, z = m.groups()
    base_tz = dt.timezone.utc if z == "Z" else tz
    d = dt.datetime(int(y), int(mo), int(da), int(hh), int(mm), int(ss), tzinfo=base_tz)
    return d.astimezone(default_tz), False, tzid or ("UTC" if z else "")


def _parse_ics_duration(val):
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", val.strip())
    if not m:
        return dt.timedelta(hours=1)
    sign = -1 if m.group(1) == "-" else 1
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    return sign * dt.timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _expand_rrule(start_dt, duration, rrule_str, exdates, win_start, win_end, tz):
    """Expand common RRULEs (DAILY/WEEKLY/MONTHLY/YEARLY + INTERVAL/COUNT/UNTIL/BYDAY) within window."""
    parts = {}
    for seg in rrule_str.split(";"):
        if "=" in seg:
            k, v = seg.split("=", 1)
            parts[k.strip().upper()] = v.strip().upper()
    freq = parts.get("FREQ")
    if freq not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return [(start_dt, start_dt + duration)]
    interval = max(1, int(parts.get("INTERVAL", "1") or 1))
    count = int(parts["COUNT"]) if parts.get("COUNT", "").isdigit() else None
    until = None
    if parts.get("UNTIL"):
        try:
            u_dt, u_date_only, _ = _parse_ics_dt(parts["UNTIL"], {}, tz)
            until = u_dt + dt.timedelta(days=1) - dt.timedelta(seconds=1) if u_date_only else u_dt
        except ValueError:
            until = None
    byday = [ICS_WEEKDAYS[d[-2:]] for d in parts.get("BYDAY", "").split(",") if len(d) >= 2 and d[-2:] in ICS_WEEKDAYS]
    hard_end = min(win_end, until) if until else win_end
    out = []
    emitted = 0
    steps = 0
    cur = start_dt

    def maybe_add(cand):
        nonlocal emitted
        if until and cand > until:
            return False
        if count is not None and emitted >= count:
            return False
        emitted += 1
        if cand in exdates or cand.date() in exdates:
            return True
        c_end = cand + duration
        if c_end > win_start and cand < win_end:
            out.append((cand, c_end))
        return True

    while steps < 2000 and cur <= hard_end:
        steps += 1
        if freq == "WEEKLY" and byday:
            week_mon = cur - dt.timedelta(days=cur.weekday())
            for wd in sorted(set(byday)):
                cand = week_mon + dt.timedelta(days=wd)
                if cand < start_dt:
                    continue
                if not maybe_add(cand):
                    return out
            cur = cur + dt.timedelta(weeks=interval)
            continue
        if not maybe_add(cur):
            break
        if freq == "DAILY":
            cur = cur + dt.timedelta(days=interval)
        elif freq == "WEEKLY":
            cur = cur + dt.timedelta(weeks=interval)
        elif freq == "MONTHLY":
            m_idx = (cur.month - 1) + interval
            y = cur.year + m_idx // 12
            mo = m_idx % 12 + 1
            day = cur.day
            while day > 28:
                try:
                    cur = cur.replace(year=y, month=mo, day=day)
                    break
                except ValueError:
                    day -= 1
            else:
                cur = cur.replace(year=y, month=mo, day=day)
        elif freq == "YEARLY":
            y = cur.year + interval
            day = cur.day
            while day > 28:
                try:
                    cur = cur.replace(year=y, day=day)
                    break
                except ValueError:
                    day -= 1
            else:
                cur = cur.replace(year=y, day=day)
    return out


def parse_ics(text, conf, tz, win_start, win_end, *, calendar_name="default", self_email=None):
    """Parse RFC 5545 VCALENDAR text into normalized events overlapping [win_start, win_end)."""
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    in_event = False
    props = []
    events = []
    eff_self_email = (self_email if self_email is not None else (conf.get("ics") or {}).get("self_email", "")).lower()

    def flush_event(items):
        by_name = {}
        attendees = []
        categories = []
        exdates = set()
        for name, params, val in items:
            if name == "ATTENDEE":
                attendees.append((params, val))
            elif name == "CATEGORIES":
                categories.extend(c.strip() for c in _ics_unescape(val).split(",") if c.strip())
            elif name == "EXDATE":
                for piece in val.split(","):
                    with contextlib.suppress(ValueError):
                        ex_dt, ex_do, _ = _parse_ics_dt(piece, params, tz)
                        exdates.add(ex_dt.date() if ex_do else ex_dt)
            elif name not in by_name:
                by_name[name] = (params, val)
        if "DTSTART" not in by_name:
            return
        s_dt, s_do, tz_name = _parse_ics_dt(by_name["DTSTART"][1], by_name["DTSTART"][0], tz)
        if "DTEND" in by_name:
            e_dt, e_do, _ = _parse_ics_dt(by_name["DTEND"][1], by_name["DTEND"][0], tz)
        elif "DURATION" in by_name:
            e_dt = s_dt + _parse_ics_duration(by_name["DURATION"][1])
            e_do = s_do
        else:
            e_dt = s_dt + (dt.timedelta(days=1) if s_do else dt.timedelta(hours=1))
            e_do = s_do
        all_day = is_all_day_span(s_dt, e_dt, s_do, e_do)
        rsvp = "accept"
        if eff_self_email:
            for a_params, a_val in attendees:
                addr = a_val.lower().replace("mailto:", "").strip()
                if addr == eff_self_email:
                    rsvp = normalize_rsvp(a_params.get("PARTSTAT", "ACCEPTED"))
                    break
        summary = _ics_unescape(by_name["SUMMARY"][1]) if "SUMMARY" in by_name else tr("（无标题）", "(untitled)")
        desc = _ics_unescape(by_name["DESCRIPTION"][1]) if "DESCRIPTION" in by_name else ""
        status = by_name["STATUS"][1].strip().lower() if "STATUS" in by_name else "confirmed"
        transp = by_name["TRANSP"][1].strip().upper() if "TRANSP" in by_name else "OPAQUE"
        ms_busy = by_name["X-MICROSOFT-CDO-BUSYSTATUS"][1].strip().upper() if "X-MICROSOFT-CDO-BUSYSTATUS" in by_name else ""
        uid = by_name["UID"][1].strip() if "UID" in by_name else ""
        organizer = ""
        if "ORGANIZER" in by_name:
            o_params, o_val = by_name["ORGANIZER"]
            organizer = o_params.get("CN", "").strip('"') or o_val.replace("mailto:", "").strip()
        duration = max(dt.timedelta(seconds=0), e_dt - s_dt)
        if "RRULE" in by_name:
            spans = _expand_rrule(s_dt, duration, by_name["RRULE"][1], exdates, win_start, win_end, tz)
        else:
            spans = [(s_dt, e_dt)]
        for sp_start, sp_end in spans:
            raw = {
                "id": uid,
                "summary": summary,
                "start": sp_start,
                "end": sp_end,
                "all_day": all_day,
                "rsvp": rsvp,
                "status": status,
                "free_busy_status": "free" if transp == "TRANSPARENT" else "busy",
                "description": desc,
                "categories": categories,
                "ms_busy_status": ms_busy,
                "organizer": organizer,
                "timezone": tz_name,
            }
            ev = normalize_event(raw, "ics", conf, tz, calendar_name=calendar_name)
            if effective_end(ev) > win_start and ev["start"] < win_end:
                events.append(ev)

    for raw_line in unfolded.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.upper() == "BEGIN:VEVENT":
            in_event = True
            props = []
            continue
        if line.upper() == "END:VEVENT":
            if in_event:
                flush_event(props)
            in_event = False
            props = []
            continue
        if not in_event or ":" not in line:
            continue
        head, val = line.split(":", 1)
        head_parts = head.split(";")
        name = head_parts[0].strip().upper()
        params = {}
        for p in head_parts[1:]:
            if "=" in p:
                pk, pv = p.split("=", 1)
                params[pk.strip().upper()] = pv.strip()
        props.append((name, params, val))
    return sort_events(events)


class IcsBackend(CalendarBackend):
    name = "ics"

    def _read_ics(self):
        ic = self.cal_conf["ics"]
        if ic["path"]:
            p = Path(ic["path"]).expanduser()
            if not p.exists():
                raise Failed(tr(f"ICS 文件不存在：{p}", f"ICS file not found: {p}"))
            try:
                return p.read_text(encoding="utf-8", errors="replace"), str(p)
            except OSError as e:
                raise Failed(tr(f"读取 ICS 文件失败（{p}）：{e}", f"failed to read ICS ({p}): {e}")) from None
        if ic["url"]:
            parsed = urllib.parse.urlsplit(ic["url"])
            if parsed.scheme not in ("http", "https"):
                raise Failed(tr(f"ICS URL 只支持 http(s)：{parsed.scheme}://",
                                f"ICS URL must be http(s), got {parsed.scheme}://"))
            req = urllib.request.Request(ic["url"], headers={"User-Agent": "curia-calendar/2"})
            try:
                with urllib.request.urlopen(req, timeout=ic["timeout"]) as r:
                    return r.read().decode("utf-8", errors="replace"), f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            except (urllib.error.URLError, OSError) as e:
                raise Failed(tr(f"拉取 ICS 订阅失败：{e}", f"failed to fetch ICS URL: {e}")) from None
        raise Failed(tr("calendar.json 的 ics 需要配置 path 或 url", "ics backend requires path or url in calendar.json"))

    def list_events(self, start_dt, end_dt):
        text, _ = self._read_ics()
        return parse_ics(
            text, self.conf, self.tz, start_dt, end_dt,
            calendar_name=self.calendar_name,
            self_email=self.cal_conf["ics"].get("self_email", ""),
        )

    def check_health(self):
        text, where = self._read_ics()
        if "BEGIN:VCALENDAR" not in text:
            raise Failed(tr(f"{where} 不是合法的 VCALENDAR (.ics) 文件", f"{where} is not a valid VCALENDAR (.ics) file"))
        return {"ok": True, "detail": f"ics source: {where}"}


class CommandBackend(CalendarBackend):
    name = "command"

    def _run_cmd(self, template, vars_map, *, expect_list=True):
        if not template or not isinstance(template, list) or not all(isinstance(x, str) for x in template):
            raise Failed(tr("calendar.json 的 command 需要配置非空命令参数列表",
                            "command template in calendar.json must be a non-empty list of argv strings"))
        argv = []
        for tok in template:
            out = tok
            for k, v in vars_map.items():
                out = out.replace("{" + k + "}", str(v))
            argv.append(out)
        timeout = self.cal_conf["command"]["timeout"]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            raise Failed(tr(f"找不到命令：{argv[0]}", f"command not found: {argv[0]}")) from None
        except subprocess.TimeoutExpired:
            raise Failed(tr(f"日历命令超时（>{timeout}s）", f"calendar command timed out (>{timeout}s)")) from None
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise Failed(f"command backend: {err[:300]}")
        try:
            data = json.loads(proc.stdout or ("[]" if expect_list else "{}"))
        except ValueError as e:
            raise Failed(tr(f"日历命令输出不是合法 JSON：{e}", f"calendar command output is not valid JSON: {e}")) from None
        if not expect_list:
            return data
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in ("events", "items", "data"):
                if isinstance(data.get(k), list):
                    return data[k]
        raise Failed(tr("日历命令 JSON 须为数组或含 events/items/data 数组",
                        "calendar command JSON must be a list or contain events/items/data list"))

    def list_events(self, start_dt, end_dt):
        items = self._run_cmd(self.cal_conf["command"]["events"], {
            "calendar": self.calendar_name,
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "start_date": start_dt.astimezone(self.tz).date().isoformat(),
            "end_date": end_dt.astimezone(self.tz).date().isoformat(),
        })
        events = [normalize_event(it, self.name, self.conf, self.tz, calendar_name=self.calendar_name) for it in items]
        return sort_events(filter_overlapping(events, start_dt, end_dt))

    def freebusy(self, start_dt, end_dt, user_id=None):
        tpl = self.cal_conf["command"].get("freebusy")
        if not tpl:
            return super().freebusy(start_dt, end_dt, user_id=user_id)
        items = self._run_cmd(tpl, {
            "calendar": self.calendar_name,
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "start_date": start_dt.astimezone(self.tz).date().isoformat(),
            "end_date": end_dt.astimezone(self.tz).date().isoformat(),
            "user_id": user_id or "",
        })
        out = []
        for it in items:
            s_dt, _, _ = parse_dt_field(it.get("start") or it.get("start_time"), self.tz)
            e_dt, _, _ = parse_dt_field(it.get("end") or it.get("end_time"), self.tz)
            out.append({
                "start": s_dt, "end": e_dt, "rsvp": normalize_rsvp(it.get("rsvp")),
                "kind": "busy", "summary": "", "calendar": self.calendar_name,
            })
        return sorted(out, key=lambda b: (b["start"], b["end"]))

    def search(self, query, start_dt, end_dt):
        tpl = self.cal_conf["command"].get("search")
        if not tpl:
            return super().search(query, start_dt, end_dt)
        items = self._run_cmd(tpl, {
            "calendar": self.calendar_name,
            "query": query,
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "start_date": start_dt.astimezone(self.tz).date().isoformat(),
            "end_date": end_dt.astimezone(self.tz).date().isoformat(),
        })
        return sort_events([
            normalize_event(it, self.name, self.conf, self.tz, calendar_name=self.calendar_name) for it in items
        ])

    def check_health(self):
        tpl = self.cal_conf["command"].get("events")
        if not tpl:
            raise Failed(tr("command.events 未配置", "command.events is not configured"))
        return {"ok": True, "detail": f"command: {tpl[0]}"}

    def create_event(self, title, start_dt, end_dt, *, all_day=False, attendees=(), description="", location=""):
        tpl = self.cal_conf["command"].get("create")
        if not tpl:
            return super().create_event(title, start_dt, end_dt, all_day=all_day, attendees=attendees,
                                        description=description, location=location)
        data = self._run_cmd(tpl, {
            "calendar": self.calendar_name,
            "title": title,
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds"),
            "all_day": "true" if all_day else "false",
            "attendees": ",".join(attendees or ()),
            "description": description or "",
            "location": location or "",
        }, expect_list=False)
        if isinstance(data, dict) and (data.get("start") or data.get("start_time")):
            return normalize_event(data, self.name, self.conf, self.tz, calendar_name=self.calendar_name)
        return normalize_event({
            "id": data.get("id", "") if isinstance(data, dict) else "",
            "summary": title, "start": start_dt, "end": end_dt, "all_day": all_day,
        }, self.name, self.conf, self.tz, calendar_name=self.calendar_name)

    def update_event(self, event_id, *, title=None, start_dt=None, end_dt=None, all_day=None,
                     attendees=None, description=None, location=None):
        tpl = self.cal_conf["command"].get("update")
        if not tpl:
            return super().update_event(event_id, title=title, start_dt=start_dt, end_dt=end_dt,
                                        all_day=all_day, attendees=attendees, description=description, location=location)
        data = self._run_cmd(tpl, {
            "calendar": self.calendar_name,
            "event_id": event_id,
            "title": title or "",
            "start": start_dt.astimezone(self.tz).isoformat(timespec="seconds") if start_dt else "",
            "end": end_dt.astimezone(self.tz).isoformat(timespec="seconds") if end_dt else "",
            "attendees": ",".join(attendees or ()) if attendees is not None else "",
            "description": description or "",
            "location": location or "",
        }, expect_list=False)
        if isinstance(data, dict) and (data.get("start") or data.get("start_time")):
            return normalize_event(data, self.name, self.conf, self.tz, calendar_name=self.calendar_name)
        return {"id": event_id, "calendar": self.calendar_name, "updated": True}

    def delete_event(self, event_id):
        tpl = self.cal_conf["command"].get("delete")
        if not tpl:
            return super().delete_event(event_id)
        self._run_cmd(tpl, {"calendar": self.calendar_name, "event_id": event_id}, expect_list=False)
        return {"deleted": True, "event_id": str(event_id).strip(), "calendar": self.calendar_name}


PROVIDERS = {
    "google": GoogleCalendarBackend,
    "lark": LarkBackend,
    "ics": IcsBackend,
    "command": CommandBackend,
}


def get_backend(conf, calendar_name=None):
    cals = conf.get("calendars")
    if isinstance(cals, dict) and cals:
        cname = calendar_name or conf.get("default_calendar") or next(iter(cals))
        if cname not in cals:
            raise Failed(tr(f"未知日历名：{cname!r}", f"unknown calendar: {cname!r}"))
        cal_conf = cals[cname]
        return PROVIDERS[cal_conf["provider"]](conf, calendar_name=cname, cal_conf=cal_conf)
    return PROVIDERS[conf["provider"]](conf, calendar_name=calendar_name or "default", cal_conf=conf)


# ---------- multi-calendar aggregation & caching ----------

def _cal_cache_fingerprint(cal_conf):
    p = cal_conf["provider"]
    if p == "google":
        g = cal_conf["google"]
        return f"google:{g.get('account', '')}:{g.get('calendar_id', '')}:{g.get('token_file', '')}"
    if p == "ics":
        ic = cal_conf["ics"]
        return f"ics:{ic.get('path', '')}:{ic.get('url', '')}"
    if p == "lark":
        lc = cal_conf["lark"]
        return f"lark:{lc.get('identity', '')}:{lc.get('calendar_id', '')}"
    if p == "command":
        return f"command:{cal_conf['command'].get('events', [])}"
    return p


def fetch_events_multi(conf, start_dt, end_dt, *, calendar_names=None, backends=None,
                       use_cache=True, now_ts=None):
    """Fetch and aggregate events across selected calendars with per-calendar failure isolation.
    Returns (sorted_events, errors) where each error is {'calendar', 'provider', 'error'}."""
    tz = resolve_tz(conf.get("timezone", ""))
    ttl = conf.get("cache_ttl_seconds", DEFAULT_CACHE_TTL_SECS)
    ts_now = time.time() if now_ts is None else now_ts
    selected = select_calendars(conf, calendar_names)

    cache_doc = read_json(cache_path(), {}) if (use_cache and ttl > 0) else {}
    if not isinstance(cache_doc, dict) or not isinstance(cache_doc.get("calendars"), dict):
        cache_doc = {"version": 2, "calendars": {}}
    cache_dirty = False

    all_events = []
    errors = []

    for cal_name, cal_conf in selected:
        fp = _cal_cache_fingerprint(cal_conf)
        cal_events = None
        if use_cache and ttl > 0:
            entry = cache_doc["calendars"].get(cal_name)
            if isinstance(entry, dict) and entry.get("fingerprint") == fp:
                fetched_at = float(entry.get("fetched_at") or 0)
                if ts_now - fetched_at <= ttl:
                    with contextlib.suppress(ValueError, KeyError):
                        c_start, _, _ = parse_dt_field(entry["start"], tz)
                        c_end, _, _ = parse_dt_field(entry["end"], tz)
                        if c_start <= start_dt and c_end >= end_dt:
                            evs = [deserialize_event(x, tz) for x in entry.get("events", [])]
                            cal_events = filter_overlapping(evs, start_dt, end_dt)
        if cal_events is None:
            try:
                be = (backends or {}).get(cal_name) or get_backend(conf, cal_name)
                cal_events = be.list_events(start_dt, end_dt)
                for ev in cal_events:
                    ev.setdefault("calendar", cal_name)
                if use_cache and ttl > 0:
                    cache_doc["calendars"][cal_name] = {
                        "fingerprint": fp,
                        "provider": cal_conf["provider"],
                        "fetched_at": ts_now,
                        "start": start_dt.isoformat(timespec="seconds"),
                        "end": end_dt.isoformat(timespec="seconds"),
                        "events": [serialize_event(e) for e in cal_events],
                    }
                    cache_dirty = True
            except Exception as e:
                errors.append({
                    "calendar": cal_name,
                    "provider": cal_conf["provider"],
                    "error": str(e),
                })
                continue
        all_events.extend(cal_events)

    if cache_dirty:
        with contextlib.suppress(OSError):
            atomic_write_json(cache_path(), cache_doc)

    return sort_events(all_events), errors


def _emit_calendar_errors(errors):
    for err in errors:
        print(
            tr(
                f"curia plugin calendar: [警告] 日历 {err['calendar']}（{err['provider']}）拉取失败：{err['error']}",
                f"curia plugin calendar: [warning] calendar {err['calendar']} ({err['provider']}) failed: {err['error']}",
            ),
            file=sys.stderr,
        )


def fetch_events_cached(conf, start_dt, end_dt, *, backend=None, use_cache=True, now_ts=None, calendar_names=None):
    """Read events from local short-lived cache if covering [start_dt, end_dt], else fetch & store.
    Backward-compatible single-backend path when `backend` is explicitly provided."""
    if backend is not None:
        tz = resolve_tz(conf.get("timezone", ""))
        ttl = conf.get("cache_ttl_seconds", DEFAULT_CACHE_TTL_SECS)
        ts_now = time.time() if now_ts is None else now_ts
        if use_cache and ttl > 0:
            cached = read_json(cache_path(), None)
            if isinstance(cached, dict) and cached.get("provider") == conf["provider"]:
                fetched_at = float(cached.get("fetched_at") or 0)
                if ts_now - fetched_at <= ttl:
                    with contextlib.suppress(ValueError, KeyError):
                        c_start, _, _ = parse_dt_field(cached["start"], tz)
                        c_end, _, _ = parse_dt_field(cached["end"], tz)
                        if c_start <= start_dt and c_end >= end_dt:
                            evs = [deserialize_event(x, tz) for x in cached.get("events", [])]
                            return sort_events(filter_overlapping(evs, start_dt, end_dt))
        events = backend.list_events(start_dt, end_dt)
        if use_cache and ttl > 0:
            with contextlib.suppress(OSError):
                atomic_write_json(cache_path(), {
                    "provider": conf["provider"],
                    "fetched_at": ts_now,
                    "start": start_dt.isoformat(timespec="seconds"),
                    "end": end_dt.isoformat(timespec="seconds"),
                    "events": [serialize_event(e) for e in events],
                })
        return events

    selected = select_calendars(conf, calendar_names)
    events, errors = fetch_events_multi(
        conf, start_dt, end_dt, calendar_names=calendar_names, use_cache=use_cache, now_ts=now_ts
    )
    if errors:
        if len(errors) >= len(selected):
            summary = "; ".join(f"{e['calendar']}: {e['error']}" for e in errors)
            raise Failed(summary)
        _emit_calendar_errors(errors)
    return events


# ---------- L1: conflict detection & OOO reminder deferral ----------

def moment_hits_event(moment, event, margin_minutes=0):
    margin = dt.timedelta(minutes=margin_minutes) if margin_minutes else dt.timedelta(0)
    return (event["start"] - margin) <= moment < (effective_end(event) + margin)


def next_workday_after(due_dt, ooo_events, workdays=DEFAULT_WORKDAYS):
    """Next workday (same local HH:MM:SS & timezone) that is in `workdays` and not covered by any OOO event."""
    workday_set = set(workdays or DEFAULT_WORKDAYS)
    cur_date = due_dt.date() + dt.timedelta(days=1)
    for _ in range(MAX_DEFER_SEARCH_DAYS):
        cand = due_dt.replace(year=cur_date.year, month=cur_date.month, day=cur_date.day)
        if cur_date.isoweekday() in workday_set and not any(moment_hits_event(cand, e) for e in ooo_events):
            return cand
        cur_date += dt.timedelta(days=1)
    return due_dt + dt.timedelta(days=1)


def find_conflicts(due_dt, events, *, margin_minutes=0):
    """Return (ooo_hits, busy_hits) overlapping `due_dt`."""
    ooo = [e for e in events if e["kind"] == "ooo" and moment_hits_event(due_dt, e)]
    busy = [e for e in events if e["kind"] == "busy" and moment_hits_event(due_dt, e, margin_minutes=margin_minutes)]
    return ooo, busy


def defer_secretary_reminders(conf, *, backend=None, events=None, days=None, dry_run=False,
                              now_t=None, notify=True):
    """Scan pending `target == 'secretary'` reminders within the next `days` (default ooo_lookahead_days).
    Any colliding with an OOO event is moved (keeping its id) to the next workday at the same local time.
    Worker reminders are NEVER touched. Returns list of deferral records."""
    now_dt = now_local(conf, now_t)
    lookahead = days if days is not None else conf["ooo_lookahead_days"]
    scan_end = now_dt + dt.timedelta(days=lookahead)
    pending_sec = []
    for r in cs.read_reminders():
        if r.get("status") != "pending" or r.get("target") != "secretary":
            continue
        with contextlib.suppress(ValueError):
            due_dt = dt.datetime.fromisoformat(r["due"]).astimezone(now_dt.tzinfo)
            if now_dt - dt.timedelta(minutes=5) <= due_dt <= scan_end:
                pending_sec.append((r, due_dt))
    if events is None:
        fetch_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        fetch_end = scan_end + dt.timedelta(days=14)
        events = fetch_events_cached(conf, fetch_start, fetch_end, backend=backend, use_cache=False)
    ooo_events = [e for e in events if e["kind"] == "ooo"]
    if not ooo_events or not pending_sec:
        return []
    actions = []
    for r, due_dt in sorted(pending_sec, key=lambda x: x[1]):
        hits = [e for e in ooo_events if moment_hits_event(due_dt, e)]
        if not hits:
            continue
        new_due = next_workday_after(due_dt, ooo_events, conf["workdays"])
        orig_tz = dt.datetime.fromisoformat(r["due"]).tzinfo
        new_due_orig = new_due.astimezone(orig_tz) if orig_tz else new_due
        rec = {
            "id": r["id"],
            "target": r["target"],
            "text": r["text"],
            "old_due": r["due"],
            "new_due": new_due_orig.isoformat(timespec="seconds"),
            "ooo_summary": hits[0]["summary"],
            "ooo_reason": hits[0]["ooo_reason"],
            "ooo_calendar": hits[0].get("calendar", "default"),
            "moved": False,
        }
        if not dry_run:
            old_due, updated = cs.move_reminder(
                r["id"], new_due_orig, reason=f"ooo: {hits[0]['summary']}", now_t=now_dt
            )
            rec["old_due"] = old_due
            rec["new_due"] = updated["due"]
            rec["moved"] = True
        actions.append(rec)
    if actions and not dry_run and notify:
        lines = []
        for a in actions:
            old_t = dt.datetime.fromisoformat(a["old_due"]).astimezone(now_dt.tzinfo)
            new_t = dt.datetime.fromisoformat(a["new_due"]).astimezone(now_dt.tzinfo)
            lines.append(tr(
                f"{a['id']}（{old_t:%m-%d %H:%M} → {new_t:%m-%d %H:%M}，撞「{a['ooo_summary']}」：{a['text'][:40]}）",
                f"{a['id']} ({old_t:%m-%d %H:%M} -> {new_t:%m-%d %H:%M}, hit \"{a['ooo_summary']}\": {a['text'][:40]})",
            ))
        msg = tr(
            "[日历] 休假自动顺延提醒（仅 secretary，worker 任务不动）：" + "；".join(lines),
            "[calendar] Auto-deferred secretary reminders on leave (worker reminders untouched): " + "; ".join(lines),
        )
        sig = "|".join(f"{a['id']}:{a['old_due']}->{a['new_due']}" for a in actions)
        key = "calendar-defer-" + hashlib.sha256(sig.encode()).hexdigest()[:24]
        with contextlib.suppress(Exception):
            cs.raise_alert(msg, key=key)
        with contextlib.suppress(Exception):
            cs.lifecycle_note(f"{cs.now()} calendar defer: " + "; ".join(f"{a['id']} {a['old_due']}->{a['new_due']}" for a in actions))
    return actions


# ---------- L3: freebusy slot finding & guarded write ----------

def parse_work_hours(spec):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", str(spec or DEFAULT_WORK_HOURS).strip())
    if not m:
        raise Failed(tr(f"work-hours 格式不对：{spec!r}（用 HH:MM-HH:MM，例如 09:30-18:30）",
                        f"invalid work-hours {spec!r} (use HH:MM-HH:MM, e.g. 09:30-18:30)"))
    sh, sm, eh, em = (int(x) for x in m.groups())
    start_t, end_t = dt.time(sh, sm), dt.time(eh, em)
    if end_t <= start_t:
        raise Failed(tr(f"work-hours 结束时间必须晚于开始时间：{spec}", f"work-hours end must be after start: {spec}"))
    return start_t, end_t


def compute_free_slots(start_dt, end_dt, busy_blocks, *, work_hours=DEFAULT_WORK_HOURS,
                       workdays=DEFAULT_WORKDAYS, min_minutes=DEFAULT_MIN_SLOT_MINUTES):
    """Find free slots within working hours across [start_dt, end_dt) given busy intervals."""
    wh_start, wh_end = parse_work_hours(work_hours)
    min_delta = dt.timedelta(minutes=max(1, int(min_minutes)))
    workday_set = set(workdays or DEFAULT_WORKDAYS)
    tz = start_dt.tzinfo
    merged = []
    for b in sorted(busy_blocks, key=lambda x: (x["start"], x["end"])):
        bs, be = b["start"].astimezone(tz), b["end"].astimezone(tz)
        if be <= bs:
            continue
        if merged and bs <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], be))
        else:
            merged.append((bs, be))
    slots = []
    cur_date = start_dt.date()
    end_date = (end_dt - dt.timedelta(seconds=1)).date() if end_dt > start_dt else start_dt.date()
    while cur_date <= end_date:
        if cur_date.isoweekday() in workday_set:
            day_s = max(start_dt, dt.datetime.combine(cur_date, wh_start, tzinfo=tz))
            day_e = min(end_dt, dt.datetime.combine(cur_date, wh_end, tzinfo=tz))
            if day_e > day_s:
                cursor = day_s
                for bs, be in merged:
                    if be <= cursor:
                        continue
                    if bs >= day_e:
                        break
                    if bs > cursor and (bs - cursor) >= min_delta:
                        slots.append({"start": cursor, "end": bs})
                    cursor = max(cursor, min(be, day_e))
                if day_e > cursor and (day_e - cursor) >= min_delta:
                    slots.append({"start": cursor, "end": day_e})
        cur_date += dt.timedelta(days=1)
    return slots


def resolve_write_target(conf, calendar_name=None):
    """Resolve and validate the target calendar for write/update/delete, enforcing readonly protection."""
    cals = conf.get("calendars") or {}
    target = str(calendar_name or conf.get("default_calendar") or "").strip()
    if not target or target not in cals:
        avail = ", ".join(cals.keys()) or tr("无", "none")
        raise Failed(tr(
            f"目标日历 {target!r} 不存在（已配置：{avail}）",
            f"target calendar {target!r} not found (configured: {avail})",
        ))
    cal_conf = cals[target]
    if cal_conf.get("readonly", False):
        raise Failed(tr(
            f"日历 {target!r} 已配置为只读（readonly: true），拒绝写入/修改/删除操作。",
            f"calendar {target!r} is marked read-only (readonly: true); write/update/delete refused.",
        ))
    if cal_conf["provider"] == "ics":
        raise Failed(tr(
            f"日历 {target!r} 使用只读后端 ics，不支持写入/修改/删除操作。",
            f"calendar {target!r} uses read-only provider 'ics'; write/update/delete refused.",
        ))
    return target, cal_conf


def guard_write_event(conf, *, action="create", calendar_name=None, title="", start="", end="",
                      event_id="", attendees=(), confirmed_by_user=False):
    """L3 write guard: enforces readonly calendar protection, global write.enabled, and user confirmation."""
    target_name, cal_conf = resolve_write_target(conf, calendar_name)
    w = conf.get("write") or {}
    if not w.get("enabled", False):
        raise Failed(tr(
            "L3 写日程接口默认关闭（当前只读模式）。如需启用：\n"
            "1. 在 ~/.curia/calendar.json 中显式设置 \"write\": {\"enabled\": true, \"require_confirmation\": true}\n"
            "2. 为日历后端单独开通写权限（例如 Google 需使用 `curia plugin calendar auth <name> --write` 授权 calendar.events）\n"
            "3. 写日程前（尤其含其他参会人）必须先经用户确认目标日历、标题、起止时间与参会人",
            "L3 calendar write is disabled by default (read-only mode). To enable:\n"
            "1. Set \"write\": {\"enabled\": true, \"require_confirmation\": true} in ~/.curia/calendar.json\n"
            "2. Grant write scopes to the calendar backend separately (e.g. `curia plugin calendar auth <name> --write` for Google)\n"
            "3. Always confirm target calendar, title, start/end time and attendees with the user before writing",
        ))
    if w.get("require_confirmation", True) and not confirmed_by_user:
        att = ", ".join(attendees) if attendees else tr("无", "none")
        if action == "delete":
            preview = tr(
                f"删除日历 [{target_name}] 中的事件 {event_id}",
                f"delete event {event_id} in calendar [{target_name}]",
            )
        elif action == "update":
            preview = tr(
                f"修改日历 [{target_name}] 中的事件 {event_id}（标题：{title or '不变'}，时间：{start or '不变'} – {end or '不变'}）",
                f"update event {event_id} in calendar [{target_name}] (title: {title or 'unchanged'}, time: {start or 'unchanged'} - {end or 'unchanged'})",
            )
        else:
            preview = tr(
                f"在日历 [{target_name}] 创建「{title}」，时间 {start} – {end}，参会人：{att}",
                f"create \"{title}\" in calendar [{target_name}], {start} - {end}, attendees: {att}",
            )
        raise Failed(tr(
            f"写日程需要用户明确确认（缺少 --confirmed-by-user）。待确认内容：{preview}",
            f"Calendar write requires explicit user confirmation (--confirmed-by-user). Preview: {preview}",
        ))
    return target_name, cal_conf


# ---------- formatting ----------

def _should_show_calendar_tag(conf, events=None):
    if conf and conf.get("multi_calendar"):
        return True
    if events:
        names = {e.get("calendar", "default") for e in events}
        if len(names) > 1 or (names and names != {"default"}):
            return True
    return False


def format_event_line(ev, *, show_date=False, show_calendar=False):
    s, e = ev["start"], ev["end"]
    if ev["all_day"]:
        dates = event_covers_dates(ev)
        if len(dates) == 1:
            when = f"{dates[0]:%m-%d} " + tr("全天", "all-day") if show_date else tr("全天", "all-day")
        else:
            when = f"{dates[0]:%m-%d}–{dates[-1]:%m-%d} " + tr("全天", "all-day")
    else:
        when = f"{s:%m-%d %H:%M}–{e:%H:%M}" if show_date else f"{s:%H:%M}–{e:%H:%M}"
    cal_prefix = f"[{ev.get('calendar', 'default')}] " if show_calendar else ""
    tags = []
    if ev["kind"] == "ooo":
        tags.append("OOO")
    elif ev["kind"] == "free":
        tags.append(tr("已拒绝", "declined") if ev["rsvp"] == "decline" else tr("空闲", "free"))
    if ev["rsvp"] == "needs_action":
        tags.append(tr("待确认", "needs action"))
    elif ev["rsvp"] == "tentative":
        tags.append(tr("暂定", "tentative"))
    tag_s = (" [" + ", ".join(tags) + "]") if tags else ""
    return f"- {when} {cal_prefix}{ev['summary']}{tag_s}"


def format_daily_context(conf, events, now_dt):
    """Build compact L2 context: today's events + upcoming OOO within lookahead days."""
    today = now_dt.date()
    day_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + dt.timedelta(days=1)
    today_events = [
        e for e in filter_overlapping(events, day_start, day_end)
        if e["rsvp"] != "decline" and e["raw_status"] != "cancelled"
    ]
    ooo_events = [e for e in events if e["kind"] == "ooo" and effective_end(e) > day_start]
    show_cal = _should_show_calendar_tag(conf, events)
    lines = [tr(
        f"[日历] 今日日程（{today:%Y-%m-%d} {weekday_label(today)}）：",
        f"[calendar] Today ({today:%Y-%m-%d} {weekday_label(today)}):",
    )]
    if today_events:
        for ev in today_events[:12]:
            lines.append(format_event_line(ev, show_date=False, show_calendar=show_cal))
        if len(today_events) > 12:
            lines.append(tr(f"- （其余 {len(today_events) - 12} 条见 `curia plugin calendar today`）",
                            f"- ({len(today_events) - 12} more via `curia plugin calendar today`)"))
    else:
        lines.append(tr("- 今日无日程", "- No events today"))
    if ooo_events:
        lines.append(tr(
            f"未来 {conf['ooo_lookahead_days']} 天休假/不在岗：",
            f"Upcoming OOO (next {conf['ooo_lookahead_days']} days):",
        ))
        for ev in ooo_events[:8]:
            dates = event_covers_dates(ev)
            d_span = (tr(f"{dates[0]:%m-%d}（{weekday_label(dates[0])}）",
                         f"{dates[0]:%m-%d} ({weekday_label(dates[0])})")
                      if len(dates) == 1 else f"{dates[0]:%m-%d}–{dates[-1]:%m-%d}")
            anchor = dt.datetime.combine(dates[-1], dt.time(10, 0), tzinfo=now_dt.tzinfo)
            ret = next_workday_after(anchor, ooo_events, conf["workdays"])
            cal_prefix = f"[{ev.get('calendar', 'default')}] " if show_cal else ""
            lines.append(tr(
                f"- {d_span} {cal_prefix}{ev['summary']}（复工：{ret:%m-%d} {weekday_label(ret.date())}）",
                f"- {d_span} {cal_prefix}{ev['summary']} (back: {ret:%m-%d} {weekday_label(ret.date())})",
            ))
    text = "\n".join(lines)
    if len(text) > DAILY_CONTEXT_MAX_CHARS:
        text = text[:DAILY_CONTEXT_MAX_CHARS - 20].rstrip() + "\n..."
    return text


# ---------- curia plugin hooks ----------

def remind_check(cfg, reminder):
    """L1 hook: check conflicts when scheduling or moving a `secretary` reminder (read-only advice)."""
    if reminder.get("target") != "secretary" or reminder.get("status") != "pending":
        return ""
    conf = load_conf(required=False)
    if conf is None:
        return ""
    tz = resolve_tz(conf.get("timezone", ""))
    due_dt = dt.datetime.fromisoformat(reminder["due"]).astimezone(tz)
    win_start = due_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=15)
    try:
        events = fetch_events_cached(conf, win_start, win_end, use_cache=True)
    except Exception:
        return ""
    ooo_hits, busy_hits = find_conflicts(due_dt, events, margin_minutes=conf["conflict_window_minutes"])
    show_cal = _should_show_calendar_tag(conf, events)
    notes = []
    if ooo_hits:
        all_ooo = [e for e in events if e["kind"] == "ooo"]
        nxt = next_workday_after(due_dt, all_ooo, conf["workdays"])
        cal_tag = f"[{ooo_hits[0].get('calendar', 'default')}] " if show_cal else ""
        notes.append(tr(
            f"[日历提示] {reminder['id']} 撞上休假 {cal_tag}「{ooo_hits[0]['summary']}」，建议改期到复工日："
            f"`curia remind --move {reminder['id']} \"{nxt:%Y-%m-%d %H:%M}\"`",
            f"[calendar] {reminder['id']} hits OOO {cal_tag}\"{ooo_hits[0]['summary']}\"; suggested reschedule: "
            f"`curia remind --move {reminder['id']} \"{nxt:%Y-%m-%d %H:%M}\"`",
        ))
    elif busy_hits:
        ev = busy_hits[0]
        cal_tag = f"[{ev.get('calendar', 'default')}] " if show_cal else ""
        rsvp_note = (tr("，待确认", ", needs action") if ev["rsvp"] == "needs_action"
                     else tr("，暂定", ", tentative") if ev["rsvp"] == "tentative" else "")
        notes.append(tr(
            f"[日历提示] {reminder['id']} 撞上日程 {cal_tag}「{ev['summary']}」"
            f"（{ev['start']:%H:%M}–{ev['end']:%H:%M}{rsvp_note}），如需避开可用 `curia remind --move {reminder['id']} <时间>`。",
            f"[calendar] {reminder['id']} overlaps {cal_tag}\"{ev['summary']}\" "
            f"({ev['start']:%H:%M}-{ev['end']:%H:%M}{rsvp_note}); reschedule with `curia remind --move {reminder['id']} <WHEN>` if needed.",
        ))
    return "\n".join(notes)


def daily_context(cfg, source):
    """L2 hook: inject today's schedule + upcoming OOO on first user message of the day or session start."""
    if source not in ("first_sight", "session_start"):
        return ""
    conf = load_conf(required=False)
    if conf is None:
        return ""
    now_dt = now_local(conf)
    win_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=conf["ooo_lookahead_days"] + 14)
    try:
        events = fetch_events_cached(conf, win_start, win_end, use_cache=True)
    except Exception:
        return ""
    if source == "first_sight":
        st = read_json(state_path(), {})
        st["last_daily_inject_date"] = now_dt.date().isoformat()
        with contextlib.suppress(OSError):
            atomic_write_json(state_path(), st)
    return format_daily_context(conf, events, now_dt)


def watchdog_tick(cfg, *, backend=None, now_t=None, force=False):
    """L1 background hook: periodically scan upcoming OOO and auto-defer colliding secretary reminders."""
    conf = load_conf(required=False)
    if conf is None:
        return []
    now_dt = now_local(conf, now_t)
    now_ts = now_dt.timestamp()
    st = read_json(state_path(), {})
    interval_secs = conf["sync_interval_minutes"] * 60
    if not force and (now_ts - float(st.get("last_sync_ts") or 0)) < interval_secs:
        return []
    win_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=conf["ooo_lookahead_days"] + 14)
    try:
        events = fetch_events_cached(conf, win_start, win_end, backend=backend, use_cache=False, now_ts=now_ts)
        actions = []
        if conf["auto_defer_secretary_reminders"]:
            actions = defer_secretary_reminders(
                conf, backend=backend, events=events, dry_run=False, now_t=now_dt, notify=True
            )
        st.update(last_sync_ts=now_ts, last_sync_at=now_dt.isoformat(timespec="seconds"), last_error="")
        with contextlib.suppress(OSError):
            atomic_write_json(state_path(), st)
        return actions
    except Exception as e:
        st.update(last_sync_ts=now_ts, last_sync_at=now_dt.isoformat(timespec="seconds"),
                  last_error=f"{type(e).__name__}: {e}")
        with contextlib.suppress(OSError):
            atomic_write_json(state_path(), st)
        print(f"curia plugin calendar: watchdog sync failed: {e}", file=sys.stderr)
        return []


def prompt(cfg, who):
    if who.get("role") != "secretary":
        return ""
    return tr(
        """## 日历与日程联动

已启用 `calendar` 插件（支持多日历源聚合与只读优先），查询命令：`curia plugin calendar today | range | ooo | freebusy | search | check | list`（可用 `--calendar <名>` 筛选单个或多个日历）。
- **设 `secretary` 提醒前先看日程**：给用户本人（`target=secretary`）设提醒前先看今日/目标日日程与未来休假；撞会议或撞休假时主动避开，或用 `curia remind --move rN <时间>` 保留编号改期。给 worker 的后台定时任务不受用户休假影响。
- **休假自动顺延**：后台定期扫描未来 14 天休假，仅对 `target=secretary` 撞休假的提醒自动顺延到复工首个工作日同一时间并通知一行；收到顺延通知后顺手转告用户一行即可，无需反复弹窗确认。
- **引用日程前先实时核对**：每日注入的今日日程只是当时快照，会议可能已取消或改期；过了一段时间后向用户提会议时间、发会前联动提醒或排提醒前，先跑 `curia plugin calendar today`（或 `range`）核对最新日程，不直接引用旧摘要。
- **只做「日程 × 手头任务」的关联提醒**：只提醒与手头 worker / 决策队列 / 待办（notices）相关的事项（例如会前关联材料还没交卷、休假前有哪些待定队列需今天拍板）；**不要**复刻日历 App 自带的普通会前弹窗提醒。
- **写日程（L3）默认关闭**：不要擅自尝试创建/修改/删除外部日程；即便开启写开关，也必须确认目标日历（`--calendar`）非只读，并先向用户明确确认标题、起止时间与参会人。
""",
        """## Calendar Integration

The `calendar` plugin is enabled (multi-calendar aggregation, read-only by default). Commands: `curia plugin calendar today | range | ooo | freebusy | search | check | list` (use `--calendar <name>` to filter one or more calendars).
- **Check before scheduling `secretary` reminders**: before setting a reminder for the user (`target=secretary`), check meetings and OOO; avoid conflicts or reschedule in place with `curia remind --move rN <WHEN>`. Worker background reminders are unaffected by the user's leave.
- **Auto-deferral on leave**: the background scanner checks upcoming OOO and automatically moves colliding `target=secretary` reminders to the next workday at the same time (leaving worker reminders intact), sending a one-line notice.
- **Verify live schedule before citing it**: the daily injected schedule is only a point-in-time snapshot and events may be canceled or moved; before citing meeting times, sending prep alerts, or scheduling reminders later in the day, run `curia plugin calendar today` (or `range`) instead of quoting the stale summary.
- **Only correlate schedule with active work**: only flag links with workers, decision queue, or notices (e.g. prep work not done before a review, or pending decisions before leave). Do **not** duplicate normal pre-meeting reminders that the calendar app already sends.
- **L3 write is disabled by default**: do not try to create, update, or delete external calendar events unless explicitly enabled, targeting a non-readonly calendar, and confirmed with the user (target calendar, title, time, attendees).
""",
    )


# ---------- Google OAuth2 local loopback auth helper ----------

def _google_oauth_authorize(*, client_id, client_secret, token_path, scope, auth_uri=GOOGLE_AUTH_URI,
                            token_uri=GOOGLE_TOKEN_URI, open_browser=True, timeout=180):
    state = secrets.token_urlsafe(24)
    result = {"code": None, "error": None}

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [""])[0] != state:
                result["error"] = "OAuth state mismatch"
            elif "error" in qs:
                result["error"] = qs["error"][0]
            elif "code" in qs:
                result["code"] = qs["code"][0]
            body = (
                b"<html><body><h3>Curia Calendar authorization complete. You may close this tab.</h3></body></html>"
                if result["code"] else
                b"<html><body><h3>Curia Calendar authorization failed. Check your terminal.</h3></body></html>"
            )
            self.send_response(200 if result["code"] else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    params = urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })
    auth_url = f"{auth_uri}?{params}"
    print(tr(
        f"请在浏览器中打开以下链接完成 Google OAuth 授权（权限：{scope}）：\n{auth_url}",
        f"Open this URL in your browser to authorize Google Calendar ({scope}):\n{auth_url}",
    ))
    if open_browser:
        with contextlib.suppress(Exception):
            webbrowser.open(auth_url)

    server.timeout = timeout
    try:
        server.handle_request()
    finally:
        server.server_close()

    if result["error"]:
        raise Failed(f"Google OAuth error: {result['error']}")
    if not result["code"]:
        raise Failed(tr("等待 Google OAuth 回调超时", "timed out waiting for Google OAuth callback"))

    form = urllib.parse.urlencode({
        "code": result["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }).encode("utf-8")
    req = urllib.request.Request(
        token_uri,
        data=form,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            tok = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Failed(f"Google OAuth token exchange failed: {e}") from None

    access_token = str(tok.get("access_token") or "").strip()
    if not access_token:
        raise Failed("Google OAuth token exchange returned no access_token")
    expires_in = _positive_int(tok.get("expires_in"), 3600, 60, 86400 * 7)
    expires_at = time.time() + expires_in
    payload = {
        "access_token": access_token,
        "token": access_token,
        "refresh_token": tok.get("refresh_token") or "",
        "token_uri": token_uri,
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": tok.get("scope") or scope,
        "expires_at": expires_at,
        "expiry": dt.datetime.fromtimestamp(expires_at, tz=dt.timezone.utc).isoformat(timespec="seconds"),
    }
    atomic_write_json(token_path, payload, mode=0o600)
    return payload


# ---------- CLI commands ----------

def _parse_bound(raw, tz, *, is_end=False):
    s = str(raw).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        d = dt.date.fromisoformat(s)
        if is_end:
            return dt.datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=tz)
        return dt.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    val, _, _ = parse_dt_field(s, tz)
    return val


def cmd_today(args):
    conf = load_conf()
    now_dt = now_local(conf)
    start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + dt.timedelta(days=1)
    cal_filter = getattr(args, "calendar", None)
    events = fetch_events_cached(conf, start, end, use_cache=False, calendar_names=cal_filter)
    if args.json:
        print(json.dumps([serialize_event(e) for e in events], indent=2, ensure_ascii=False))
        return
    show_cal = _should_show_calendar_tag(conf, events)
    print(tr(f"今日日程（{start:%Y-%m-%d} {weekday_label(start.date())}）：",
             f"Today ({start:%Y-%m-%d} {weekday_label(start.date())}):"))
    if not events:
        print(tr("  （无日程）", "  (no events)"))
        return
    for ev in events:
        print(" " + format_event_line(ev, show_date=False, show_calendar=show_cal))


def cmd_range(args):
    conf = load_conf()
    now_dt = now_local(conf)
    tz = now_dt.tzinfo
    start = _parse_bound(args.start, tz, is_end=False)
    if args.end:
        end = _parse_bound(args.end, tz, is_end=True)
    else:
        days = max(1, int(args.days or 7))
        end = start + dt.timedelta(days=days)
    if end <= start:
        raise Failed(tr("结束时间必须晚于开始时间", "end time must be after start time"))
    cal_filter = getattr(args, "calendar", None)
    events = fetch_events_cached(conf, start, end, use_cache=False, calendar_names=cal_filter)
    if args.json:
        print(json.dumps([serialize_event(e) for e in events], indent=2, ensure_ascii=False))
        return
    show_cal = _should_show_calendar_tag(conf, events)
    print(tr(f"日程（{start:%Y-%m-%d} – {end:%Y-%m-%d}，共 {len(events)} 条）：",
             f"Events ({start:%Y-%m-%d} to {end:%Y-%m-%d}, {len(events)} total):"))
    if not events:
        print(tr("  （无日程）", "  (no events)"))
        return
    for ev in events:
        print(" " + format_event_line(ev, show_date=True, show_calendar=show_cal))


def cmd_ooo(args):
    conf = load_conf()
    now_dt = now_local(conf)
    days = max(1, int(args.days or conf["ooo_lookahead_days"]))
    start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + dt.timedelta(days=days + 14)
    cal_filter = getattr(args, "calendar", None)
    events = fetch_events_cached(conf, start, end, use_cache=False, calendar_names=cal_filter)
    window_end = start + dt.timedelta(days=days)
    all_ooo = [e for e in events if e["kind"] == "ooo"]
    in_window = [e for e in all_ooo if e["start"] < window_end and effective_end(e) > start]
    if args.json:
        out = []
        for ev in in_window:
            dates = event_covers_dates(ev)
            anchor = dt.datetime.combine(dates[-1], dt.time(10, 0), tzinfo=now_dt.tzinfo)
            ret = next_workday_after(anchor, all_ooo, conf["workdays"])
            row = serialize_event(ev)
            row["dates"] = [d.isoformat() for d in dates]
            row["next_workday"] = ret.date().isoformat()
            out.append(row)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    show_cal = _should_show_calendar_tag(conf, in_window)
    print(tr(f"未来 {days} 天休假/不在岗：", f"Upcoming OOO (next {days} days):"))
    if not in_window:
        print(tr("  （无休假安排）", "  (no OOO scheduled)"))
        return
    for ev in in_window:
        dates = event_covers_dates(ev)
        span = f"{dates[0]:%Y-%m-%d} ({weekday_label(dates[0])})" if len(dates) == 1 else f"{dates[0]:%Y-%m-%d}–{dates[-1]:%Y-%m-%d}"
        anchor = dt.datetime.combine(dates[-1], dt.time(10, 0), tzinfo=now_dt.tzinfo)
        ret = next_workday_after(anchor, all_ooo, conf["workdays"])
        cal_prefix = f"[{ev.get('calendar', 'default')}] " if show_cal else ""
        print(tr(
            f"  - {span}  {cal_prefix}{ev['summary']}  [{ev['ooo_reason']}] → 复工：{ret:%Y-%m-%d}（{weekday_label(ret.date())}）",
            f"  - {span}  {cal_prefix}{ev['summary']}  [{ev['ooo_reason']}] -> back: {ret:%Y-%m-%d} ({weekday_label(ret.date())})",
        ))


def cmd_freebusy(args):
    conf = load_conf()
    now_dt = now_local(conf)
    tz = now_dt.tzinfo
    start = _parse_bound(args.start, tz, is_end=False) if args.start else now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = _parse_bound(args.end, tz, is_end=True) if args.end else start + dt.timedelta(days=1)
    if end <= start:
        raise Failed(tr("结束时间必须晚于开始时间", "end time must be after start time"))
    selected = select_calendars(conf, getattr(args, "calendar", None))
    busy = []
    errors = []
    for cal_name, cal_conf in selected:
        try:
            be = get_backend(conf, cal_name)
            blocks = be.freebusy(start, end, user_id=args.user_id)
            for b in blocks:
                b.setdefault("calendar", cal_name)
            busy.extend(blocks)
        except Exception as e:
            errors.append({"calendar": cal_name, "provider": cal_conf["provider"], "error": str(e)})
    if errors:
        if len(errors) >= len(selected):
            raise Failed("; ".join(f"{e['calendar']}: {e['error']}" for e in errors))
        _emit_calendar_errors(errors)
    busy = sorted(busy, key=lambda b: (b["start"], b["end"]))
    work_hours = args.work_hours or conf["work_hours"]
    min_minutes = args.min_minutes or DEFAULT_MIN_SLOT_MINUTES
    free_slots = compute_free_slots(
        start, end, busy, work_hours=work_hours, workdays=conf["workdays"], min_minutes=min_minutes
    )
    if args.json:
        print(json.dumps({
            "start": start.isoformat(timespec="seconds"),
            "end": end.isoformat(timespec="seconds"),
            "busy": [{**b, "start": b["start"].isoformat(timespec="seconds"), "end": b["end"].isoformat(timespec="seconds")} for b in busy],
            "free_slots": [{"start": s["start"].isoformat(timespec="seconds"), "end": s["end"].isoformat(timespec="seconds")} for s in free_slots],
        }, indent=2, ensure_ascii=False))
        return
    show_cal = _should_show_calendar_tag(conf, busy)
    print(tr(f"忙闲时段（{start:%Y-%m-%d %H:%M} – {end:%Y-%m-%d %H:%M}）：",
             f"Free/Busy ({start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M}):"))
    if busy:
        print(tr("  忙碌：", "  Busy:"))
        for b in busy:
            cal_tag = f"[{b.get('calendar', 'default')}] " if show_cal else ""
            print(f"    - {b['start']:%m-%d %H:%M}–{b['end']:%H:%M} {cal_tag}({b.get('rsvp', 'busy')})")
    else:
        print(tr("  忙碌：（无）", "  Busy: (none)"))
    print(tr(f"  可用空档（工作时段 {work_hours}，≥{min_minutes}m）：",
             f"  Available slots (work hours {work_hours}, >= {min_minutes}m):"))
    if free_slots:
        for sl in free_slots:
            mins = int((sl["end"] - sl["start"]).total_seconds() // 60)
            print(f"    - {sl['start']:%m-%d} ({weekday_label(sl['start'].date())}) {sl['start']:%H:%M}–{sl['end']:%H:%M} ({mins}m)")
    else:
        print(tr("    （无可用空档）", "    (no available slots)"))


def cmd_search(args):
    conf = load_conf()
    now_dt = now_local(conf)
    tz = now_dt.tzinfo
    days = max(1, int(args.days or 30))
    start = _parse_bound(args.start, tz, is_end=False) if args.start else now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    end = _parse_bound(args.end, tz, is_end=True) if args.end else start + dt.timedelta(days=days)
    selected = select_calendars(conf, getattr(args, "calendar", None))
    events = []
    errors = []
    for cal_name, cal_conf in selected:
        try:
            be = get_backend(conf, cal_name)
            evs = be.search(args.query, start, end)
            for ev in evs:
                ev.setdefault("calendar", cal_name)
            events.extend(evs)
        except Exception as e:
            errors.append({"calendar": cal_name, "provider": cal_conf["provider"], "error": str(e)})
    if errors:
        if len(errors) >= len(selected):
            raise Failed("; ".join(f"{e['calendar']}: {e['error']}" for e in errors))
        _emit_calendar_errors(errors)
    events = sort_events(events)
    if args.json:
        print(json.dumps([serialize_event(e) for e in events], indent=2, ensure_ascii=False))
        return
    show_cal = _should_show_calendar_tag(conf, events)
    print(tr(f"搜索「{args.query}」（共 {len(events)} 条）：", f"Search \"{args.query}\" ({len(events)} matches):"))
    if not events:
        print(tr("  （无匹配日程）", "  (no matches)"))
        return
    for ev in events:
        print(" " + format_event_line(ev, show_date=True, show_calendar=show_cal))


def cmd_check(args):
    conf = load_conf()
    now_dt = now_local(conf)
    selected = select_calendars(conf, getattr(args, "calendar", None))
    days = max(1, int(args.days or conf["ooo_lookahead_days"]))
    win_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    win_end = win_start + dt.timedelta(days=days + 14)

    healthy_names = []
    health_errors = []
    for cal_name, cal_conf in selected:
        ro_label = tr("只读", "readonly") if cal_conf.get("readonly") else tr("可写", "rw")
        def_label = tr("（默认）", " (default)") if cal_name == conf["default_calendar"] else ""
        try:
            be = get_backend(conf, cal_name)
            health = be.check_health()
            healthy_names.append(cal_name)
            print(tr(
                f"日历 [{cal_name}]{def_label} 正常：{health['detail']}（provider={cal_conf['provider']}，{ro_label}，全局写={'开启' if conf['write']['enabled'] else '关闭'}）",
                f"Calendar [{cal_name}]{def_label} OK: {health['detail']} (provider={cal_conf['provider']}, {ro_label}, global_write={'enabled' if conf['write']['enabled'] else 'disabled'})",
            ))
        except Exception as e:
            health_errors.append({"calendar": cal_name, "provider": cal_conf["provider"], "error": str(e)})
            print(tr(
                f"日历 [{cal_name}]{def_label} 异常（provider={cal_conf['provider']}）：{e}",
                f"Calendar [{cal_name}]{def_label} FAIL (provider={cal_conf['provider']}): {e}",
            ), file=sys.stderr)

    events = []
    if healthy_names:
        events, fetch_errs = fetch_events_multi(
            conf, win_start, win_end, calendar_names=healthy_names, use_cache=False
        )
        if fetch_errs:
            _emit_calendar_errors(fetch_errs)
            health_errors.extend(fetch_errs)

    today_end = win_start + dt.timedelta(days=1)
    today_evs = [e for e in filter_overlapping(events, win_start, today_end) if e["rsvp"] != "decline"]
    ooo_in_window = [e for e in events if e["kind"] == "ooo"
                     and e["start"] < win_start + dt.timedelta(days=days) and effective_end(e) > win_start]
    dry_run = bool(args.dry_run or not conf["auto_defer_secretary_reminders"])
    actions = defer_secretary_reminders(
        conf, events=events, days=days, dry_run=dry_run, now_t=now_dt, notify=False
    )
    print(tr(
        f"今日日程：{len(today_evs)} 条；未来 {days} 天休假/不在岗：{len(ooo_in_window)} 条",
        f"Today's events: {len(today_evs)}; OOO in next {days} days: {len(ooo_in_window)}",
    ))
    show_cal = _should_show_calendar_tag(conf, ooo_in_window)
    for ev in ooo_in_window:
        dates = event_covers_dates(ev)
        span = dates[0].isoformat() if len(dates) == 1 else f"{dates[0].isoformat()}..{dates[-1].isoformat()}"
        cal_prefix = f"[{ev.get('calendar', 'default')}] " if show_cal else ""
        print(f"  OOO: {span} {cal_prefix}{ev['summary']} [{ev['ooo_reason']}]")
    if actions:
        verb = tr("将顺延（dry-run 未改动）", "would defer (dry-run)") if dry_run else tr("已顺延", "deferred")
        print(tr(f"撞休假的 secretary 提醒（{verb}，worker 任务不动）：",
                 f"Secretary reminders hitting OOO ({verb}; worker reminders untouched):"))
        for a in actions:
            old_t = dt.datetime.fromisoformat(a["old_due"]).astimezone(now_dt.tzinfo)
            new_t = dt.datetime.fromisoformat(a["new_due"]).astimezone(now_dt.tzinfo)
            print(f"  - {a['id']}: {old_t:%Y-%m-%d %H:%M} → {new_t:%Y-%m-%d %H:%M} ({a['ooo_summary']}) | {a['text'][:60]}")
    else:
        print(tr("撞休假的 secretary 提醒：无", "Secretary reminders hitting OOO: none"))
    if health_errors:
        raise Failed(tr(
            f"{len(health_errors)} 个日历源检查失败",
            f"{len(health_errors)} calendar source(s) failed health check",
        ))


def cmd_list(args):
    conf = load_conf()
    rows = []
    for name, c in conf["calendars"].items():
        detail = ""
        if c["provider"] == "google":
            g = c["google"]
            acct_part = f"account={g['account']}, " if g.get("account") else ""
            detail = f"{acct_part}calendar_id={g['calendar_id']}, token={g['token_file'] or '(inline)'}"
        elif c["provider"] == "ics":
            ic = c["ics"]
            detail = ic["path"] or ic["url"]
        elif c["provider"] == "lark":
            lc = c["lark"]
            detail = f"identity={lc['identity']}, calendar_id={lc['calendar_id']}"
        elif c["provider"] == "command":
            detail = " ".join(c["command"].get("events") or ())
        rows.append({
            "name": name,
            "default": name == conf["default_calendar"],
            "provider": c["provider"],
            "enabled": c["enabled"],
            "readonly": c["readonly"] or c["provider"] == "ics",
            "detail": detail,
        })
    if args.json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    print(tr(f"已配置日历（共 {len(rows)} 个，默认：{conf['default_calendar']}）：",
             f"Configured calendars ({len(rows)} total, default: {conf['default_calendar']}):"))
    for r in rows:
        flags = []
        if r["default"]:
            flags.append("default")
        if not r["enabled"]:
            flags.append("disabled")
        if r["readonly"]:
            flags.append("readonly")
        flag_s = f" [{', '.join(flags)}]" if flags else ""
        print(f"  - {r['name']} ({r['provider']}){flag_s}: {r['detail']}")


def _load_or_init_raw_multi_conf():
    path = conf_path()
    if not path.exists():
        return {"calendars": {}}
    raw = read_json(path, None)
    if not isinstance(raw, dict):
        raise Failed(tr(f"{path} 不是合法的 JSON 对象", f"{path} is not a valid JSON object"))
    if "calendars" in raw:
        if isinstance(raw["calendars"], list):
            cals_dict = {}
            for item in raw["calendars"]:
                if isinstance(item, dict) and item.get("name"):
                    copy = dict(item)
                    cname = str(copy.pop("name")).strip()
                    cals_dict[cname] = copy
            raw["calendars"] = cals_dict
        return raw
    # Migrate legacy single-calendar config cleanly into calendars.default
    legacy_entry = {}
    for k in ("provider", "lark", "ics", "command", "google", "readonly", "enabled"):
        if k in raw:
            legacy_entry[k] = raw.pop(k)
    raw["calendars"] = {"default": legacy_entry} if legacy_entry.get("provider") else {}
    if "default" in raw["calendars"] and not raw.get("default_calendar"):
        raw["default_calendar"] = "default"
    return raw


def cmd_add(args):
    name = str(args.name or "").strip()
    if not CALENDAR_NAME_RE.fullmatch(name):
        raise Failed(tr(
            f"日历名不合法：{name!r}（仅允许字母、数字、.、_、-，且以字母或数字开头）",
            f"invalid calendar name {name!r} (use letters, digits, ., _, - starting with alphanumeric)",
        ))
    provider = str(args.provider or "").strip().lower()
    if provider not in PROVIDERS:
        raise Failed(tr(f"不支持的 provider：{provider!r}", f"unsupported provider: {provider!r}"))

    raw = _load_or_init_raw_multi_conf()
    entry = {"provider": provider}
    if args.disabled:
        entry["enabled"] = False
    if args.readonly:
        entry["readonly"] = True
    if args.timezone:
        entry["timezone"] = args.timezone.strip()

    if provider == "google":
        if args.account:
            entry["account"] = args.account.strip()
        entry["calendar_id"] = (args.calendar_id or "primary").strip()
        if args.credentials_file:
            entry["credentials_file"] = args.credentials_file.strip()
        if args.token_file:
            entry["token_file"] = args.token_file.strip()
        elif args.account:
            acct = args.account.strip()
            accounts = raw.setdefault("google_accounts", {})
            acct_entry = accounts.setdefault(acct, {})
            if args.credentials_file:
                acct_entry["credentials_file"] = args.credentials_file.strip()
            acct_entry.setdefault("token_file", str(google_tokens_dir() / f"{acct}.json"))
    elif provider == "ics":
        ics_obj = {}
        if args.path:
            ics_obj["path"] = args.path.strip()
        if args.url:
            ics_obj["url"] = args.url.strip()
        if args.self_email:
            ics_obj["self_email"] = args.self_email.strip().lower()
        if not ics_obj.get("path") and not ics_obj.get("url"):
            raise Failed(tr("ics 日历需要提供 --path 或 --url", "ics calendar requires --path or --url"))
        entry["ics"] = ics_obj
    elif provider == "lark":
        lark_obj = {}
        if args.bin:
            lark_obj["bin"] = args.bin.strip()
        if args.identity:
            lark_obj["identity"] = args.identity.strip()
        if args.calendar_id:
            lark_obj["calendar_id"] = args.calendar_id.strip()
        if lark_obj:
            entry["lark"] = lark_obj
    elif provider == "command":
        if not args.events_cmd:
            raise Failed(tr("command 日历需要提供至少一个 --events-cmd 参数",
                            "command calendar requires at least one --events-cmd argument"))
        entry["command"] = {"events": list(args.events_cmd)}

    raw["calendars"][name] = entry
    if args.default or not raw.get("default_calendar"):
        raw["default_calendar"] = name
    atomic_write_json(conf_path(), raw)
    print(tr(
        f"已保存日历 {name!r}（provider={provider}）到 {conf_path()}。",
        f"Saved calendar {name!r} (provider={provider}) to {conf_path()}.",
    ))


def cmd_remove(args):
    name = str(args.name or "").strip()
    raw = _load_or_init_raw_multi_conf()
    cals = raw.get("calendars") or {}
    if name not in cals:
        avail = ", ".join(cals.keys()) or tr("无", "none")
        raise Failed(tr(f"日历 {name!r} 不存在（已配置：{avail}）",
                        f"calendar {name!r} not found (configured: {avail})"))
    del cals[name]
    if raw.get("default_calendar") == name:
        if cals:
            raw["default_calendar"] = next(iter(cals))
        else:
            raw.pop("default_calendar", None)
    atomic_write_json(conf_path(), raw)
    print(tr(f"已移除日历 {name!r}。", f"Removed calendar {name!r}."))


def cmd_set_default(args):
    name = str(args.name or "").strip()
    raw = _load_or_init_raw_multi_conf()
    cals = raw.get("calendars") or {}
    if name not in cals:
        avail = ", ".join(cals.keys()) or tr("无", "none")
        raise Failed(tr(f"日历 {name!r} 不存在（已配置：{avail}）",
                        f"calendar {name!r} not found (configured: {avail})"))
    raw["default_calendar"] = name
    atomic_write_json(conf_path(), raw)
    print(tr(f"已将默认日历设为 {name!r}。", f"Set default calendar to {name!r}."))


def cmd_auth(args):
    conf = load_conf(required=False)
    target = str(args.target or "").strip()
    creds_file = str(args.credentials_file or "").strip()
    token_file = str(args.token_file or "").strip()
    client_id = ""
    client_secret = ""
    token_uri = GOOGLE_TOKEN_URI
    auth_uri = GOOGLE_AUTH_URI

    if conf:
        if target in conf.get("google_accounts", {}):
            acct = conf["google_accounts"][target]
            creds_file = creds_file or acct["credentials_file"]
            token_file = token_file or acct["token_file"]
            client_id = acct["client_id"]
            client_secret = acct["client_secret"]
            token_uri = acct["token_uri"]
        elif target in conf.get("calendars", {}):
            cal = conf["calendars"][target]
            if cal["provider"] != "google":
                raise Failed(tr(f"日历 {target!r} 不是 google 后端", f"calendar {target!r} is not a google calendar"))
            g = cal["google"]
            creds_file = creds_file or g["credentials_file"]
            token_file = token_file or g["token_file"]
            client_id = g["client_id"]
            client_secret = g["client_secret"]
            token_uri = g["token_uri"]

    if creds_file:
        p = Path(creds_file).expanduser()
        if not p.exists():
            raise Failed(tr(f"找不到 Google OAuth 凭据文件：{p}", f"Google OAuth credentials file not found: {p}"))
        raw = read_json(p, {})
        block = raw.get("installed") or raw.get("web") or raw
        if isinstance(block, dict):
            client_id = client_id or str(block.get("client_id") or "").strip()
            client_secret = client_secret or str(block.get("client_secret") or "").strip()
            token_uri = str(block.get("token_uri") or token_uri).strip() or GOOGLE_TOKEN_URI
            auth_uri = str(block.get("auth_uri") or auth_uri).strip() or GOOGLE_AUTH_URI

    if not client_id or not client_secret:
        raise Failed(tr(
            "缺少 Google OAuth client_id/client_secret，请通过 --credentials-file 指定 Google Cloud Desktop OAuth JSON 文件",
            "missing Google OAuth client_id/client_secret; pass --credentials-file pointing to your Google Cloud Desktop OAuth JSON",
        ))
    token_path = Path(token_file).expanduser() if token_file else (google_tokens_dir() / f"{target}.json")
    scope = GOOGLE_SCOPE_EVENTS if args.write else GOOGLE_SCOPE_READONLY
    _google_oauth_authorize(
        client_id=client_id,
        client_secret=client_secret,
        token_path=token_path,
        scope=scope,
        auth_uri=auth_uri,
        token_uri=token_uri,
        open_browser=not args.no_browser,
    )
    print(tr(
        f"Google OAuth 授权成功，token 已安全写入 {token_path}（权限 0600）。",
        f"Google OAuth succeeded; token saved securely to {token_path} (mode 0600).",
    ))


def cmd_create(args):
    conf = load_conf()
    target_name, _ = guard_write_event(
        conf,
        action="create",
        calendar_name=getattr(args, "calendar", None),
        title=args.title,
        start=args.start,
        end=args.end,
        attendees=args.attendee or (),
        confirmed_by_user=args.confirmed_by_user,
    )
    be = get_backend(conf, target_name)
    s_dt, s_do, _ = parse_dt_field(args.start, be.tz)
    e_dt, e_do, _ = parse_dt_field(args.end, be.tz)
    all_day = bool(getattr(args, "all_day", False) or s_do or e_do)
    created = be.create_event(
        args.title,
        s_dt,
        e_dt,
        all_day=all_day,
        attendees=args.attendee or (),
        description=getattr(args, "description", "") or "",
        location=getattr(args, "location", "") or "",
    )
    if getattr(args, "json", False):
        print(json.dumps(serialize_event(created), indent=2, ensure_ascii=False))
        return
    print(tr(
        f"已在日历 [{target_name}] 创建日程：{format_event_line(created, show_date=True)} (id={created['id']})",
        f"Created event in [{target_name}]: {format_event_line(created, show_date=True)} (id={created['id']})",
    ))


def cmd_update(args):
    conf = load_conf()
    target_name, _ = guard_write_event(
        conf,
        action="update",
        calendar_name=getattr(args, "calendar", None),
        event_id=args.event_id,
        title=args.title or "",
        start=args.start or "",
        end=args.end or "",
        attendees=args.attendee or (),
        confirmed_by_user=args.confirmed_by_user,
    )
    be = get_backend(conf, target_name)
    s_dt = e_dt = None
    all_day = getattr(args, "all_day", False)
    if args.start:
        s_dt, s_do, _ = parse_dt_field(args.start, be.tz)
        all_day = bool(all_day or s_do)
    if args.end:
        e_dt, e_do, _ = parse_dt_field(args.end, be.tz)
        all_day = bool(all_day or e_do)
    updated = be.update_event(
        args.event_id,
        title=args.title,
        start_dt=s_dt,
        end_dt=e_dt,
        all_day=all_day if (s_dt or e_dt) else None,
        attendees=args.attendee if args.attendee else None,
        description=args.description,
        location=args.location,
    )
    if getattr(args, "json", False):
        payload = serialize_event(updated) if isinstance(updated, dict) and isinstance(updated.get("start"), dt.datetime) else updated
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    print(tr(
        f"已更新日历 [{target_name}] 中的日程 {args.event_id}。",
        f"Updated event {args.event_id} in [{target_name}].",
    ))


def cmd_delete(args):
    conf = load_conf()
    target_name, _ = guard_write_event(
        conf,
        action="delete",
        calendar_name=getattr(args, "calendar", None),
        event_id=args.event_id,
        confirmed_by_user=args.confirmed_by_user,
    )
    be = get_backend(conf, target_name)
    res = be.delete_event(args.event_id)
    if getattr(args, "json", False):
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return
    print(tr(
        f"已删除日历 [{target_name}] 中的日程 {args.event_id}。",
        f"Deleted event {args.event_id} from [{target_name}].",
    ))


def run(fn):
    def go(args):
        try:
            fn(args)
        except Failed as e:
            print(f"curia plugin calendar: {e}", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"curia plugin calendar: {type(e).__name__}: {e}", file=sys.stderr)
            sys.exit(1)
    return go


def commands(sub):
    """curia plugin calendar today|range|ooo|freebusy|search|check|list|add|remove|set-default|auth|create|update|delete"""
    s = sub.add_parser("today", help="today's schedule")
    s.add_argument("-c", "--calendar", action="append", help="filter by calendar name (repeatable or comma-separated)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_today))

    s = sub.add_parser("range", help="schedule for a date/time range")
    s.add_argument("start", help="start date or ISO datetime (e.g. 2026-12-09)")
    s.add_argument("end", nargs="?", help="optional end date or ISO datetime")
    s.add_argument("--days", type=int, default=7, help="days from start when end is omitted (default 7)")
    s.add_argument("-c", "--calendar", action="append", help="filter by calendar name (repeatable or comma-separated)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_range))

    s = sub.add_parser("ooo", help="upcoming leave / out-of-office schedule")
    s.add_argument("--days", type=int, help="lookahead days (default from config, 14)")
    s.add_argument("-c", "--calendar", action="append", help="filter by calendar name (repeatable or comma-separated)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_ooo))

    s = sub.add_parser("freebusy", help="query busy periods and find free slots")
    s.add_argument("start", nargs="?", help="start date or ISO datetime (default today)")
    s.add_argument("end", nargs="?", help="end date or ISO datetime (default end of start day)")
    s.add_argument("--work-hours", help=f"working hours HH:MM-HH:MM (default {DEFAULT_WORK_HOURS})")
    s.add_argument("--min-minutes", type=int, default=DEFAULT_MIN_SLOT_MINUTES, help="minimum free slot minutes")
    s.add_argument("--user-id", help="optional target user id (provider-specific)")
    s.add_argument("-c", "--calendar", action="append", help="filter by calendar name (repeatable or comma-separated)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_freebusy))

    s = sub.add_parser("search", help="search calendar events")
    s.add_argument("query", help="search keyword")
    s.add_argument("--start", help="range start (default today)")
    s.add_argument("--end", help="range end (default +30d)")
    s.add_argument("--days", type=int, default=30, help="days from start when end is omitted")
    s.add_argument("-c", "--calendar", action="append", help="filter by calendar name (repeatable or comma-separated)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_search))

    s = sub.add_parser("check", help="verify config/backends, show OOO, and check/defer colliding secretary reminders")
    s.add_argument("--dry-run", action="store_true", help="preview deferrals without modifying reminders.json")
    s.add_argument("--days", type=int, help="lookahead days (default from config, 14)")
    s.add_argument("-c", "--calendar", action="append", help="filter by calendar name (repeatable or comma-separated)")
    s.set_defaults(fn=run(cmd_check))

    s = sub.add_parser("list", help="list configured calendar sources")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_list))

    s = sub.add_parser("add", help="add or update a named calendar source in calendar.json")
    s.add_argument("name", help="unique calendar name (e.g. personal, work, team)")
    s.add_argument("--provider", required=True, choices=sorted(PROVIDERS), help="calendar backend provider")
    s.add_argument("--account", help="Google account alias (shares token across calendar_ids)")
    s.add_argument("--calendar-id", help="calendar ID (Google/Lark, default primary)")
    s.add_argument("--credentials-file", help="Google OAuth client credentials JSON path")
    s.add_argument("--token-file", help="Google OAuth token JSON path")
    s.add_argument("--path", help="local .ics file path (for ics provider)")
    s.add_argument("--url", help="read-only .ics http(s) URL (for ics provider)")
    s.add_argument("--self-email", help="self attendee email for RSVP detection (ics)")
    s.add_argument("--bin", help="lark-cli binary name/path (for lark provider)")
    s.add_argument("--identity", help="lark-cli --as identity (for lark provider)")
    s.add_argument("--events-cmd", action="append", help="argv element for command.events (repeatable)")
    s.add_argument("--timezone", help="optional IANA timezone override for this calendar")
    s.add_argument("--readonly", action="store_true", help="mark calendar as read-only")
    s.add_argument("--disabled", action="store_true", help="add calendar in disabled state")
    s.add_argument("--default", action="store_true", help="set as default calendar")
    s.set_defaults(fn=run(cmd_add))

    s = sub.add_parser("remove", help="remove a named calendar source from calendar.json")
    s.add_argument("name", help="calendar name to remove")
    s.set_defaults(fn=run(cmd_remove))

    s = sub.add_parser("set-default", help="set the default calendar for writes")
    s.add_argument("name", help="calendar name")
    s.set_defaults(fn=run(cmd_set_default))

    s = sub.add_parser("auth", help="authorize a Google Calendar account or calendar via local OAuth2 loopback")
    s.add_argument("target", help="Google account alias (in google_accounts) or Google calendar name")
    s.add_argument("--credentials-file", help="path to Google Cloud Desktop OAuth client credentials JSON")
    s.add_argument("--token-file", help="path to save OAuth token JSON (mode 0600)")
    s.add_argument("--write", action="store_true", help="request read/write scope (calendar.events); default is calendar.readonly")
    s.add_argument("--no-browser", action="store_true", help="print authorization URL without launching browser")
    s.set_defaults(fn=run(cmd_auth))

    s = sub.add_parser("create", help="L3 guarded: create a calendar event (disabled by default)")
    s.add_argument("-c", "--calendar", help="target calendar name (default: default_calendar)")
    s.add_argument("--title", required=True)
    s.add_argument("--start", required=True)
    s.add_argument("--end", required=True)
    s.add_argument("--all-day", action="store_true")
    s.add_argument("--attendee", action="append", default=[])
    s.add_argument("--description", default="")
    s.add_argument("--location", default="")
    s.add_argument("--confirmed-by-user", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_create))

    s = sub.add_parser("update", help="L3 guarded: update a calendar event (disabled by default)")
    s.add_argument("-c", "--calendar", help="target calendar name (default: default_calendar)")
    s.add_argument("--event-id", required=True)
    s.add_argument("--title")
    s.add_argument("--start")
    s.add_argument("--end")
    s.add_argument("--all-day", action="store_true")
    s.add_argument("--attendee", action="append")
    s.add_argument("--description")
    s.add_argument("--location")
    s.add_argument("--confirmed-by-user", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_update))

    s = sub.add_parser("delete", help="L3 guarded: delete a calendar event (disabled by default)")
    s.add_argument("-c", "--calendar", help="target calendar name (default: default_calendar)")
    s.add_argument("--event-id", required=True)
    s.add_argument("--confirmed-by-user", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=run(cmd_delete))
