# plugins/bytedance/ttadk

> **Scope: ByteDance-specific plugin.** This plugin targets ByteDance's internal `ttadk` CLI and is kept under `plugins/bytedance/` separately from general-purpose plugins (`plugins/calendar`, `plugins/telegram`). All endpoints and credentials remain externally configured with zero private domains or secrets in this repository.

External `ttadk` agent adapter and local multi-account failover proxy (`ttadk-pool`) for **Curia**.

## Contents

- `plugin.py` — Curia plugin entrypoint exposing `curia plugin ttadk <subcommand>` (`status`, `start`, `stop`, `use`, `reset`, `order`, `probe`, `import-current`, `login`, `remove`).
- `bin/ttadk-pool` — Zero-dependency Python multi-account manager and local HTTP failover proxy (with HMAC-authenticated `/_pool/status` verification, quota cooldown tracking, and automatic account switching).
- `agent.py` — Agent adapter module supporting dual runtimes (`gpt-*`/`o*`/`codex-*` via Codex, other models via Claude Code) with automatic `ttadk-pool` preflight and routing.

## Installation

1. Link the plugin into your Curia plugins directory:

```bash
mkdir -p ~/.curia/plugins
ln -s /path/to/curia-plugins/plugins/bytedance/ttadk ~/.curia/plugins/ttadk
```

2. Optionally symlink `ttadk-pool` onto your `PATH`:

```bash
ln -sf /path/to/curia-plugins/plugins/bytedance/ttadk/bin/ttadk-pool ~/.local/bin/ttadk-pool
```

## Configuration (Environment Variables)

All endpoints and provider-specific keys are externally configured — no private domains or credentials are embedded in this repository.

| Variable | Description | Example |
|---|---|---|
| `TTADK_POOL_UPSTREAM` | Comma-separated list of upstream gateway base URLs (or set `"upstreams": [...]` in `~/.ttadk-pool/config.json`) | `https://gateway.example.com/` |
| `TTADK_POOL_PORT` | Local loopback proxy port (default `18791`) | `18791` |
| `TTADK_POOL_HOME` | Pool state directory (default `~/.ttadk-pool`) | `~/.ttadk-pool` |
| `TTADK_PROXY_ENV_VAR` | Environment variable name injected into `ttadk` when routing through the local proxy (default `TTADK_UPSTREAM_URL`) | `TTADK_UPSTREAM_URL` |
| `TTADK_SSO_TOKEN_KEY` | Credential key name inside `~/.ttadk/auth.json` (default `SSO_TOKEN`; falls back to first credential entry) | `SSO_TOKEN` |
| `TTADK_DEVICE_CACHE_SUBDIR` | Optional SSO device cache directory name under `~/.config/` (default `sso-device-cache`) | `sso-device-cache` |
| `TTADK_SSO_ENV` | Optional SSO environment selector passed to `ttadk auth login sso` | `DEFAULT` |
| `TTADK_INTL_ISSUER_MARKER` | Optional issuer substring used to tag alternate/international SSO accounts (default `intl`) | `intl` |
| `TTADK_BIN` | Explicit path to the `ttadk` CLI executable | `/usr/local/bin/ttadk` |

## Usage

```bash
# Configure your upstream gateway URL(s)
export TTADK_POOL_UPSTREAM="https://gateway.example.com/"

# Import your current ~/.ttadk login or add additional accounts
ttadk-pool import-current main
ttadk-pool login backup

# Start the local failover proxy
ttadk-pool start
ttadk-pool status

# Or invoke through Curia
curia plugin ttadk status
```
