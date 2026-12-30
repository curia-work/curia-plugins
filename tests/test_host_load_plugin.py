import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "host-load"
PLUGIN_EXEC = PLUGIN_DIR / "plugin"
PLUGIN_JSON = PLUGIN_DIR / "plugin.json"


MOCK_SSH_SCRIPT = """#!/bin/sh
# Mock ssh for host-load unit tests.
# Records invoked args to MOCK_SSH_LOG if set, then simulates online/offline hosts.
target=""
prev=""
for arg in "$@"; do
    if [ "$prev" = "-p" ] || [ "$prev" = "-i" ] || [ "$prev" = "-o" ]; then
        prev=""
        continue
    fi
    case "$arg" in
        -p|-i|-o) prev="$arg" ;;
        -n|--) ;;
        *)
            if [ -z "$target" ]; then
                target="$arg"
            fi
            ;;
    esac
done

if [ -n "${MOCK_SSH_LOG:-}" ]; then
    printf '%s\\n' "$*" >> "$MOCK_SSH_LOG"
fi

case "$target" in
    dev@dev-box.example.com)
        printf '0.35\\t0.28\\t0.21\\t4\\t12.5\\t4096\\t16384\\t26214400\\t104857600\\t648000\\n'
        exit 0
        ;;
    ci@build-01.example.com)
        printf '9.60\\t8.10\\t7.40\\t8\\t92.4\\t29696\\t32768\\t199229440\\t209715200\\t129600\\n'
        exit 0
        ;;
    simple.example.com)
        printf '0.10\\t0.15\\t0.12\\t2\\t-\\t512\\t2048\\t5242880\\t20971520\\t3720\\n'
        exit 0
        ;;
    *)
        printf 'ssh: connect to host %s port 22: Connection timed out\\n' "$target" >&2
        exit 255
        ;;
esac
"""


class TestHostLoadPlugin(unittest.TestCase):
    def _make_mock_ssh(self, tmpdir: Path) -> Path:
        mock_ssh = tmpdir / "mock-ssh"
        mock_ssh.write_text(MOCK_SSH_SCRIPT, encoding="utf-8")
        mock_ssh.chmod(0o755)
        return mock_ssh

    def _write_config(self, curia_home: Path, cfg: dict) -> None:
        curia_home.mkdir(parents=True, exist_ok=True)
        (curia_home / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def test_entrypoint_permissions_and_posix_syntax(self):
        self.assertTrue(PLUGIN_EXEC.is_file(), "plugins/host-load/plugin must exist")
        self.assertTrue(PLUGIN_JSON.is_file(), "plugins/host-load/plugin.json must exist")
        mode = PLUGIN_EXEC.stat().st_mode
        self.assertTrue(mode & stat.S_IXUSR, "plugin must be executable")
        self.assertEqual(mode & 0o022, 0, "plugin must not be group/world writable")
        proc = subprocess.run(["sh", "-n", str(PLUGIN_EXEC)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"POSIX sh syntax error: {proc.stderr}")

    def test_stdio_describe_matches_static_manifest(self):
        req = json.dumps({
            "v": 1,
            "id": "req-describe-1",
            "method": "plugin.describe",
            "params": {"curia_version": "v1", "lang": "en"},
        }) + "\n"
        proc = subprocess.run(
            [str(PLUGIN_EXEC), "--curia-plugin-stdio=v1"],
            input=req,
            capture_output=True,
            text=True,
            check=True,
        )
        resp = json.loads(proc.stdout.strip())
        self.assertEqual(resp["v"], 1)
        self.assertEqual(resp["id"], "req-describe-1")
        self.assertTrue(resp["ok"])
        static_manifest = json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))
        self.assertEqual(resp["result"], static_manifest)
        self.assertEqual(resp["result"]["protocol"], "curia.plugin.stdio.v1")
        self.assertEqual(resp["result"]["name"], "host-load")
        self.assertEqual(resp["result"]["version"], "1.1.0")
        widgets = resp["result"].get("widgets")
        self.assertIsInstance(widgets, list)
        self.assertEqual(len(widgets), 1)
        w = widgets[0]
        self.assertEqual(w["id"], "remote-hosts")
        self.assertEqual(w["title"], "Remote Hosts")
        self.assertEqual(w["slots"], ["sidebar", "statusbar"])
        self.assertEqual(w["command"], "check")
        self.assertEqual(w["args"], ["--widget-json"])
        self.assertGreaterEqual(w["refresh_seconds"], 15)
        self.assertGreaterEqual(w["timeout_ms"], 1000)

    def test_stdio_unsupported_method_returns_structured_error(self):
        req = json.dumps({
            "v": 1,
            "id": "req-bad-1",
            "method": "hook.unknown",
            "params": {},
        }) + "\n"
        proc = subprocess.run(
            [str(PLUGIN_EXEC), "--curia-plugin-stdio=v1"],
            input=req,
            capture_output=True,
            text=True,
            check=True,
        )
        resp = json.loads(proc.stdout.strip())
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["error"]["code"], "INVALID_ARGS")

    def test_multi_host_probe_json_and_offline_tolerance(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            curia_home = root / "curia"
            mock_ssh = self._make_mock_ssh(root)
            ssh_log = root / "ssh.log"

            self._write_config(curia_home, {
                "hosts": {
                    "dev-box": {
                        "target": "dev@dev-box.example.com",
                        "identity_file": "~/.ssh/id_ed25519",
                        "env": {"GODEBUG": "netdns=cgo"},
                    },
                    "build-01": {
                        "target": "ci@build-01.example.com",
                        "port": 2222,
                        "identity_file": "~/.ssh/id_ci",
                    },
                    "simple": "simple.example.com",
                    "down-node": {
                        "target": "ops@down.example.com",
                    },
                }
            })

            env = os.environ.copy()
            env["CURIA_HOME"] = str(curia_home)
            env["HOME"] = str(root)
            env["CURIA_HOST_LOAD_SSH_BIN"] = str(mock_ssh)
            env["MOCK_SSH_LOG"] = str(ssh_log)

            # 1) Passthrough --json
            proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-cli", "check", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            rows = json.loads(proc.stdout)
            by_host = {r["host"]: r for r in rows}
            self.assertEqual(list(by_host.keys()), ["build-01", "dev-box", "down-node", "simple"])

            self.assertEqual(by_host["dev-box"]["status"], "ONLINE")
            self.assertEqual(by_host["dev-box"]["cpus"], 4)
            self.assertAlmostEqual(by_host["dev-box"]["load_1m"], 0.35)
            self.assertAlmostEqual(by_host["dev-box"]["cpu_pct"], 12.5)
            self.assertEqual(by_host["dev-box"]["mem_used_mb"], 4096)
            self.assertEqual(by_host["dev-box"]["mem_total_mb"], 16384)
            self.assertAlmostEqual(by_host["dev-box"]["mem_pct"], 25.0)
            self.assertAlmostEqual(by_host["dev-box"]["disk_pct"], 25.0)
            self.assertEqual(by_host["dev-box"]["uptime_sec"], 648000)

            self.assertEqual(by_host["build-01"]["status"], "ONLINE")
            self.assertAlmostEqual(by_host["build-01"]["load_ratio"], 1.2)

            self.assertEqual(by_host["simple"]["status"], "ONLINE")
            self.assertIsNone(by_host["simple"]["cpu_pct"])

            self.assertEqual(by_host["down-node"]["status"], "OFFLINE")
            self.assertIn("Connection timed out", by_host["down-node"]["error"])

            # Verify -p 2222 and expanded -i $HOME/.ssh/id_ed25519 were passed
            logged = ssh_log.read_text(encoding="utf-8")
            self.assertIn(f"-i {root}/.ssh/id_ed25519", logged)
            self.assertIn("-p 2222", logged)

            # 2) Table output via command.exec RPC (mirrors `curia plugin host-load`)
            rpc_req = json.dumps({
                "v": 1,
                "id": "rpc-1",
                "method": "command.exec",
                "params": {"subcommand": "", "argv": []},
            }) + "\n"
            rpc_proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-plugin-stdio=v1"],
                input=rpc_req,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            rpc_resp = json.loads(rpc_proc.stdout.strip())
            self.assertTrue(rpc_resp["ok"])
            self.assertEqual(rpc_resp["result"]["exit_code"], 0)
            table = rpc_resp["result"]["stdout"]
            self.assertIn("HOST", table)
            self.assertIn("dev-box", table)
            self.assertIn("ONLINE", table)
            self.assertIn("OFFLINE", table)
            self.assertIn("4 host(s) probed: 3 online, 1 offline", table)

            # 3) Specific host alias via command.exec RPC (mirrors `curia plugin host-load dev-box --json`)
            rpc_req2 = json.dumps({
                "v": 1,
                "id": "rpc-2",
                "method": "command.exec",
                "params": {"subcommand": "dev-box", "argv": ["--json"]},
            }) + "\n"
            rpc_proc2 = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-plugin-stdio=v1"],
                input=rpc_req2,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            rpc_resp2 = json.loads(rpc_proc2.stdout.strip())
            self.assertTrue(rpc_resp2["ok"])
            single_rows = json.loads(rpc_resp2["result"]["stdout"])
            self.assertEqual(len(single_rows), 1)
            self.assertEqual(single_rows[0]["host"], "dev-box")

            # 4) `list` (table and --json)
            list_tbl = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-cli", "list"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("ALIAS", list_tbl.stdout)
            self.assertIn("dev-box", list_tbl.stdout)
            self.assertIn("build-01", list_tbl.stdout)

            list_proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-cli", "list", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            listed = json.loads(list_proc.stdout)
            self.assertEqual([h["alias"] for h in listed], ["build-01", "dev-box", "down-node", "simple"])
            self.assertEqual(listed[0]["port"], 2222)
            self.assertIsNone(listed[1]["port"])

    def test_widget_json_declarative_payload_rpc_and_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            curia_home = root / "curia"
            mock_ssh = self._make_mock_ssh(root)

            self._write_config(curia_home, {
                "hosts": {
                    "dev-box": {"target": "dev@dev-box.example.com"},
                    "build-01": {"target": "ci@build-01.example.com", "port": 2222},
                    "simple": "simple.example.com",
                    "down-node": {"target": "ops@down.example.com"},
                }
            })

            env = os.environ.copy()
            env["CURIA_HOME"] = str(curia_home)
            env["HOME"] = str(root)
            env["CURIA_HOST_LOAD_SSH_BIN"] = str(mock_ssh)

            # Execute via command.exec RPC exactly as Curia Daemon RenderWidget invokes it
            rpc_req = json.dumps({
                "v": 1,
                "id": "widget-1",
                "method": "command.exec",
                "params": {"subcommand": "check", "argv": ["--widget-json"]},
            }) + "\n"
            proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-plugin-stdio=v1"],
                input=rpc_req,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            rpc_resp = json.loads(proc.stdout.strip())
            self.assertTrue(rpc_resp["ok"])
            self.assertEqual(rpc_resp["result"]["exit_code"], 0)
            widget = json.loads(rpc_resp["result"]["stdout"])

            self.assertEqual(widget["title"], "Remote Hosts")
            self.assertEqual(widget["badge"], "3/4 online")
            # build-01 has load_ratio=1.2 & cpu=92.4% -> overall status "error"
            self.assertEqual(widget["status"], "error")
            self.assertIn("build-01", widget["summary"])
            self.assertIn("dev-box", widget["summary"])
            self.assertIn("+1", widget["summary"])
            self.assertEqual(widget["statusbar"]["text"], widget["summary"])
            self.assertEqual(widget["statusbar"]["status"], "error")
            self.assertIn("down-node: OFFLINE", widget["statusbar"]["tooltip"])

            items = {it["id"]: it for it in widget["items"]}
            self.assertEqual(list(items.keys()), ["build-01", "dev-box", "down-node", "simple"])

            dev_item = items["dev-box"]
            self.assertEqual(dev_item["status"], "ok")
            self.assertEqual(dev_item["badge"], "ONLINE")
            self.assertEqual(dev_item["subtitle"], "up 7d 12h")
            metrics_by_label = {m["label"]: m for m in dev_item["metrics"]}
            self.assertAlmostEqual(metrics_by_label["CPU"]["percent"], 12.5)
            self.assertAlmostEqual(metrics_by_label["Mem"]["percent"], 25.0)
            self.assertAlmostEqual(metrics_by_label["Disk"]["percent"], 25.0)
            self.assertEqual(metrics_by_label["Load"]["value"], "0.35 / 0.28 / 0.21")

            self.assertEqual(items["build-01"]["status"], "error")
            self.assertEqual(items["down-node"]["status"], "offline")
            self.assertEqual(items["down-node"]["badge"], "OFFLINE")
            self.assertIn("Connection timed out", items["down-node"]["error"])

            # Empty config returns clean info widget
            self._write_config(curia_home, {})
            empty_proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-cli", "check", "--widget-json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            empty_widget = json.loads(empty_proc.stdout)
            self.assertEqual(empty_widget["status"], "info")
            self.assertEqual(empty_widget["items"], [])
            self.assertIn("No remote hosts configured", empty_widget["empty_text"])

            # All offline hosts return status "offline"
            self._write_config(curia_home, {"hosts": {"down-node": "ops@down.example.com"}})
            off_proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-cli", "check", "--widget-json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            off_widget = json.loads(off_proc.stdout)
            self.assertEqual(off_widget["status"], "offline")
            self.assertEqual(off_widget["badge"], "0/1 online")
            self.assertEqual(off_widget["statusbar"]["text"], "hosts offline (0/1)")

    def test_empty_config_and_invalid_target_safety(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            curia_home = root / "curia"
            mock_ssh = self._make_mock_ssh(root)
            self._write_config(curia_home, {})

            env = os.environ.copy()
            env["CURIA_HOME"] = str(curia_home)
            env["CURIA_HOST_LOAD_SSH_BIN"] = str(mock_ssh)

            proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-cli", "check", "--json"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(proc.stdout), [])

            # Reject option-like target passed via --
            bad_proc = subprocess.run(
                [str(PLUGIN_EXEC), "--curia-cli", "check", "--json", "--", "-oProxyCommand=evil"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            rows = json.loads(bad_proc.stdout)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "OFFLINE")
            self.assertIn("invalid ssh target", rows[0]["error"])

    def test_host_load_plugin_sanitized_no_private_data(self):
        files_to_scan = [
            PLUGIN_EXEC,
            PLUGIN_JSON,
            PLUGIN_DIR / "README.md",
            ROOT / "README.md",
            Path(__file__),
        ]
        # Disallow public IPv4 literals or real user home paths (/home/<user>)
        ipv4_re = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
        home_re = re.compile(r"/home/[a-zA-Z0-9._-]+")
        for path in files_to_scan:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(home_re.findall(text), [], f"hardcoded user home path found in {path}")
            self.assertEqual(ipv4_re.findall(text), [], f"IPv4 literal found in {path}")


if __name__ == "__main__":
    unittest.main()
