# ttadk workers: external launcher adapter that runs Codex or Claude Code against a
# configurable upstream endpoint (with optional local ttadk-pool multi-account failover proxy).
# The model picks the runtime: gpt-*, o<N>-*, and codex-* models run Codex (`ttadk codex`),
# while other models run Claude Code (`ttadk claude`).

TTADK_CODEX_MODEL = re.compile(r"(gpt|o\d|codex)\b", re.I)
TTADK_POOL_PORT = 18791


def ttadk_pool_config():
    """Return (mode, port): mode is 'off' | 'auto' | 'on'."""
    val = config().get("ttadk_pool", "auto")
    if val is False or val in (None, "", "off", "false"):
        return "off", TTADK_POOL_PORT
    if isinstance(val, int) and not isinstance(val, bool):
        return "on", val
    port = int(os.environ.get("TTADK_POOL_PORT") or TTADK_POOL_PORT)
    if val is True or val in ("on", "true"):
        return "on", port
    return "auto", port


def ttadk_pool_secret():
    base = Path(os.environ.get("TTADK_POOL_HOME") or Path.home() / ".ttadk-pool")
    try:
        val = (base / "proxy.secret").read_text(encoding="utf-8").strip()
        return val if len(val) >= 32 else None
    except OSError:
        return None


def ttadk_pool_status(port):
    """Query the local ttadk-pool proxy with a fresh nonce and verify its HMAC proof."""
    import hmac as _hmac
    import http.client
    import secrets as _secrets
    secret = ttadk_pool_secret()
    if not secret:
        return None
    nonce = _secrets.token_hex(16)
    expected = _hmac.new(
        secret.encode("utf-8"),
        f"ttadk-pool:status:v1:{int(port)}:{nonce}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().encode("ascii")
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.3)
        conn.request("GET", f"/_pool/status?nonce={nonce}")
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = json.loads(resp.read().decode("utf-8"))
        if not (isinstance(data, dict) and "accounts" in data and isinstance(data.get("proof"), str)):
            return None
        if not _hmac.compare_digest(data["proof"].encode("utf-8"), expected):
            return None
        return data
    except Exception:
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.close()


def ttadk_pool_env_prefix():
    """When ttadk-pool is running (or forced on), route ttadk through it via TTADK_PROXY_ENV_VAR."""
    mode, port = ttadk_pool_config()
    if mode == "off":
        return []
    proxy_env_var = os.environ.get("TTADK_PROXY_ENV_VAR") or "TTADK_UPSTREAM_URL"
    if mode == "on" or ttadk_pool_status(port) is not None:
        return ["env", f"{proxy_env_var}=http://127.0.0.1:{port}/"]
    return []


def ttadk_pool_preflight():
    mode, port = ttadk_pool_config()
    if mode == "on" and ttadk_pool_status(port) is None:
        sys.exit(f"ttadk_pool is enabled, but ttadk-pool is not answering on 127.0.0.1:{port}: run `ttadk-pool start`")


@register_agent
class Ttadk(Agent):
    name, label = "ttadk", "ttadk"
    commands = ("ttadk",)
    model_key = "ttadk_worker_model"

    def ready(self):
        base = tr(f"{shutil.which('ttadk')}，默认 {config()['ttadk_worker_model']}；gpt-* 跑 Codex，其余跑 Claude Code",
                  f"{shutil.which('ttadk')}, default {config()['ttadk_worker_model']}; gpt-* runs Codex, the rest Claude Code")
        mode, port = ttadk_pool_config()
        if mode != "off":
            snap = ttadk_pool_status(port)
            if snap is not None:
                base += tr(f"；账号池 {snap['ready']}/{snap['total']} 可用（当前 {snap.get('active') or '-'}）",
                           f"; pool {snap['ready']}/{snap['total']} ready (active {snap.get('active') or '-'})")
        return base

    def runtime(self, model, recorded=None):
        kind = recorded or ("codex" if TTADK_CODEX_MODEL.match(model or "") else "claude")
        return TTADK_RUNTIMES[kind]


class TtadkCodex(Codex):
    name, runtime_name = "ttadk", "codex"
    describe = "Codex (via ttadk launcher)"
    commands = ("ttadk", "codex")
    model_key = "ttadk_worker_model"
    resume_cmd = "ttadk codex -- resume"
    start_wait = 20

    def lacking(self):
        return ""

    def preflight(self, model=None):
        ttadk_pool_preflight()

    def launcher(self, model):
        return [*ttadk_pool_env_prefix(), "ttadk", "codex", "--mode", "ttadk-only", "-m", model, "--skip-check", "--"]


class TtadkClaude(ClaudeCode):
    """ttadk forwards arguments after `--` and merges endpoint env into the runtime settings."""
    name, runtime_name = "ttadk", "claude"
    label = "Claude Code (ttadk)"
    commands = ("ttadk", "claude")
    model_key = "ttadk_worker_model"
    start_wait = 20

    def available(self):
        return Agent.available(self)

    def preflight(self, model=None):
        ttadk_pool_preflight()

    def launcher(self, model):
        return [*ttadk_pool_env_prefix(), "ttadk", "claude", "-m", model, "--skip-check", "--"]


TTADK_RUNTIMES = {"codex": TtadkCodex(), "claude": TtadkClaude()}
