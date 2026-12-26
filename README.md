# curia-plugins

Official external plugins for **Curia** ([curia.work](https://curia.work) · [github.com/curia-work](https://github.com/curia-work)).

Plugins extend Curia without adding runtime overhead or third-party coupling to the core orchestrator. Every plugin is opt-in and activated only when linked into `~/.curia/plugins/`.

## Available Plugins

### General Plugins

| Plugin | Path | Description |
|---|---|---|
| **host-load** | [`plugins/host-load`](plugins/host-load) | **Starter plugin (`curia.plugin.stdio.v1`)** — zero-dependency POSIX `sh` + `ssh` plugin that probes remote host load, CPU, memory, root disk, and uptime concurrently (`check`, `list`, `--json`). Great 5-minute template for writing new Curia plugins. |
| **telegram** | [`plugins/telegram`](plugins/telegram) | One-way Telegram Bot delivery (`send`, `check`, `chats`) with strict credential denylist and single-open anti-TOCTOU file checks. |
| **calendar** | [`plugins/calendar`](plugins/calendar) | Pluggable multi-calendar integration (`google` / `ics` / `lark` / `command` backends) supporting multiple Google accounts & calendar IDs, aggregated daily briefings, conflict hints, and automatic OOO reminder deferral. |

### Organization-Specific Plugins

| Plugin | Path | Scope | Description |
|---|---|---|---|
| **ttadk** | [`plugins/bytedance/ttadk`](plugins/bytedance/ttadk) | ByteDance | ByteDance-specific `ttadk` agent adapter + `ttadk-pool` multi-account manager and local failover proxy (all upstream endpoints & keys configured via env/config). |

## Quick Install

Install a `curia.plugin.stdio.v1` plugin directly with `curia plugin install`:

```bash
curia plugin install curia-work/curia-plugins/plugins/host-load
curia plugin list
curia plugin host-load
```

Or clone this repository and install/link only the plugins you want into `~/.curia/plugins/`:

```bash
git clone https://github.com/curia-work/curia-plugins.git ~/.local/share/curia-plugins
mkdir -p ~/.curia/plugins

# Enable the plugins you need:
ln -s ~/.local/share/curia-plugins/plugins/telegram        ~/.curia/plugins/telegram
ln -s ~/.local/share/curia-plugins/plugins/calendar        ~/.curia/plugins/calendar
# ByteDance-specific plugin (optional):
ln -s ~/.local/share/curia-plugins/plugins/bytedance/ttadk ~/.curia/plugins/ttadk

# Verify loaded plugins and restart Curia
curia plugin
curia --restart
```

See each plugin's `README.md` for configuration, permissions, and security details.

## Security & Privacy

- All plugins run strictly under user-owned configuration files (mode `0600` for secrets).
- No private endpoints, company domains, credentials, or personal identifiers are stored in this repository.
- External plugins are never loaded unless explicitly symlinked into `~/.curia/plugins/`.

## Testing

```bash
python3 -m unittest discover -s tests
```
