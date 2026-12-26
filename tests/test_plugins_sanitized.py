import importlib.machinery
import importlib.util
import json
import os
import py_compile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_ttadk_pool_module():
    path = ROOT / "plugins" / "bytedance" / "ttadk" / "bin" / "ttadk-pool"
    loader = importlib.machinery.SourceFileLoader("ttadk_pool_mod", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestPluginsSanitized(unittest.TestCase):
    def test_all_python_files_compile(self):
        targets = [
            ROOT / "plugins" / "bytedance" / "ttadk" / "bin" / "ttadk-pool",
            ROOT / "plugins" / "bytedance" / "ttadk" / "plugin.py",
            ROOT / "plugins" / "telegram" / "plugin.py",
            ROOT / "plugins" / "calendar" / "plugin.py",
        ]
        for path in targets:
            with self.subTest(path=str(path)):
                py_compile.compile(str(path), doraise=True)

    def test_ttadk_pool_has_no_hardcoded_upstreams(self):
        mod = load_ttadk_pool_module()
        self.assertEqual(mod.DEFAULT_UPSTREAM_DOMAINS, [])
        old = os.environ.pop("TTADK_POOL_UPSTREAM", None)
        old_home = os.environ.get("TTADK_POOL_HOME")
        try:
            with tempfile.TemporaryDirectory() as td:
                os.environ["TTADK_POOL_HOME"] = td
                self.assertEqual(mod.configured_upstream_domains(), [])
                os.environ["TTADK_POOL_UPSTREAM"] = "https://gw1.example.com/, https://gw2.example.com/"
                self.assertEqual(
                    mod.configured_upstream_domains(),
                    ["https://gw1.example.com/", "https://gw2.example.com/"],
                )
        finally:
            if old is not None:
                os.environ["TTADK_POOL_UPSTREAM"] = old
            else:
                os.environ.pop("TTADK_POOL_UPSTREAM", None)
            if old_home is not None:
                os.environ["TTADK_POOL_HOME"] = old_home
            else:
                os.environ.pop("TTADK_POOL_HOME", None)

    def test_ttadk_pool_reads_generic_or_configured_token_key(self):
        mod = load_ttadk_pool_module()
        with tempfile.TemporaryDirectory() as td:
            acct = Path(td) / "demo"
            (acct / ".ttadk").mkdir(parents=True)
            (acct / ".ttadk" / "auth.json").write_text(
                json.dumps({
                    "credentials": {
                        "CUSTOM_TOKEN": {"value": "at-demo-token-123456", "expires_at": "2030-01-01T00:00:00Z"}
                    },
                    "user_profile": {"user": {"email": "user@example.com"}},
                }),
                encoding="utf-8",
            )
            info = mod.read_account_credentials(acct)
            self.assertEqual(info["token"], "demo-token-123456")
            self.assertEqual(info["email"], "user@example.com")

    def test_ttadk_plugin_registers_commands(self):
        self.assertFalse((ROOT / "plugins" / "ttadk").exists())
        path = ROOT / "plugins" / "bytedance" / "ttadk" / "plugin.py"
        spec = importlib.util.spec_from_file_location("ttadk_plugin", str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        reg = mod.register(None)
        self.assertIn("commands", reg)
        for cmd in ("status", "start", "stop", "use", "probe"):
            self.assertIn(cmd, reg["commands"])


if __name__ == "__main__":
    unittest.main()
