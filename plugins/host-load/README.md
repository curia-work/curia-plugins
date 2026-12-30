# host-load — Starter Curia Plugin (`curia.plugin.stdio.v1`)

A minimal, zero-dependency Curia plugin written in pure POSIX `sh` + `awk` + `ssh` that probes remote host load, CPU, memory, root disk usage, and uptime concurrently.

It also serves as the **canonical 5-minute starter template** for writing your own external Curia plugin under the `curia.plugin.stdio.v1` JSON-over-stdio contract.

## Features

- **Zero runtime dependencies**: pure POSIX `sh` + `awk` + `ssh` (no Python, Node, or compilation step).
- **Reads `$CURIA_HOME/config.json` automatically**: probes all hosts under `"hosts"` by default, supporting `target`, `port`, and `identity_file`.
- **Concurrent & non-blocking**: probes all hosts in parallel with `BatchMode=yes` and short `ConnectTimeout=4`; offline hosts are reported gracefully as `OFFLINE` without hanging.
- **Zero remote dependencies**: executes a single read-only POSIX shell probe over SSH (works on Linux and macOS/BSD).
- **Human, machine & Workbench UI output**: colorized aligned table in terminals, `--json` for scripts, and declarative `--widget-json` mounted directly in Curia Workbench (`sidebar` card + `statusbar` pill).

## Install

```bash
# Install directly from curia-work/curia-plugins
curia plugin install curia-work/curia-plugins/plugins/host-load

# Verify discovery and manifest handshake
curia plugin list
curia plugin doctor
```

Or copy the directory manually into `~/.curia/plugins/host-load` (note: Curia rejects symlinks escaping `~/.curia/plugins/` and group/world-writable permissions):

```bash
mkdir -p ~/.curia/plugins
cp -r plugins/host-load ~/.curia/plugins/host-load
chmod 700 ~/.curia/plugins/host-load ~/.curia/plugins/host-load/plugin
chmod 600 ~/.curia/plugins/host-load/plugin.json
```

## Configuration

Add remote hosts to `~/.curia/config.json` (the same `hosts` block Curia already uses):

```json
{
  "hosts": {
    "dev-box": {
      "target": "dev@dev-box.example.com",
      "identity_file": "~/.ssh/id_ed25519"
    },
    "build-01": {
      "target": "ci@build-01.example.com",
      "port": 2222,
      "identity_file": "~/.ssh/id_ed25519"
    }
  }
}
```

## Usage

```bash
# Probe all hosts configured in $CURIA_HOME/config.json
curia plugin host-load

# Probe specific host aliases (or direct SSH targets)
curia plugin host-load dev-box
curia plugin host-load check dev-box build-01

# Machine-readable JSON output
curia plugin host-load --json
curia plugin host-load check dev-box --json

# Declarative Workbench UI widget payload (used automatically by Curia Workbench)
curia plugin host-load check --widget-json

# Custom SSH connect timeout (seconds)
curia plugin host-load --timeout 6

# List configured hosts without probing
curia plugin host-load list
```

Example output:

```text
HOST           STATUS   LOAD (1/5/15m)    CPU          MEMORY             DISK (/)         UPTIME
----------------------------------------------------------------------------------------------------
build-01       ONLINE   0.42 0.38 0.31    8c 14.2%     6.4G/32.0G (20%)   48G/200G (24%)   14d 6h
dev-box        ONLINE   0.18 0.22 0.19    4c 5.0%      3.1G/16.0G (19%)   22G/100G (22%)   7d 12h

2 host(s) probed: 2 online, 0 offline
```

## How to Write a Curia Plugin in 5 Minutes

`plugins/host-load/` demonstrates the complete `curia.plugin.stdio.v1` contract in just two files:

1. **Directory layout**:
   - `~/.curia/plugins/<name>/plugin` — executable entrypoint (`0700` or `0755`, not group/world-writable).
   - `~/.curia/plugins/<name>/plugin.json` — optional static manifest matching `plugin.describe`.
2. **Protocol handshake (`--curia-plugin-stdio=v1`)**:
   - Curia spawns `plugin --curia-plugin-stdio=v1`, sends one NDJSON line on `stdin`:
     ```json
     {"v":1,"id":"1","method":"plugin.describe","params":{"curia_version":"v1","lang":"en"}}
     ```
   - Your plugin replies with one NDJSON line on `stdout`:
     ```json
     {"v":1,"id":"1","ok":true,"result":{"name":"host-load","version":"1.0.0","protocol":"curia.plugin.stdio.v1","hooks":[],"commands":[...],"permissions":["network","fs:config"]}}
     ```
3. **CLI commands**:
   - **Passthrough mode** (`"cli_mode": "passthrough"`): Curia runs `plugin --curia-cli <subcommand> <args...>` with inherited `stdin`/`stdout`/`stderr`.
   - **RPC mode** (fallback, e.g. `curia plugin <name>` with no subcommand): Curia invokes `method: "command.exec"` over stdio and prints `result.stdout`/`result.stderr`.
4. **Declarative Workbench UI widgets (`widgets`)**:
   - Plugins can declare safe, zero-JS Workbench UI widgets in `plugin.describe` and `plugin.json` (`slots`: `["sidebar", "statusbar"]`, `command`, `args`, `refresh_seconds`, `timeout_ms`).
   - Curia Daemon caches and deduplicates refreshes on demand (only when a Workbench client is active) and renders the returned declarative JSON safely as React cards and statusbar pills.
5. **Security boundary**:
   - Curia strips secrets (`daemon.token`, `CURIA_BRIDGE_TOKEN`, etc.) before spawning plugins and only passes `HOME`, `PATH`, `TMPDIR`, `LANG`, `LC_*`, `CURIA_HOME`, `CURIA_LANG`, `CURIA_PLUGIN_NAME`, `CURIA_PLUGIN_PROTOCOL`.
