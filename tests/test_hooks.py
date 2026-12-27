"""Unit tests for lifecycle hooks, [hooks] config parsing, and registry schema validation."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gitfleet.cli import main as cli_main
from gitfleet.config import ConfigError, load_config
from gitfleet.hooks import HookContext, run_hook
from gitfleet.models import HooksConfig, HostConfig, RepoMeta
from gitfleet.registry import HostRegistry, RegistryError, load_all_registries


class HooksAndRegistrySchemaTests(unittest.TestCase):
    def test_load_config_parses_hooks_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "gitfleet.toml"
            cfg_path.write_text(
                "[hooks]\n"
                'post_host = ["python", "hook.py", "--host"]\n'
                'post_sync = ["python", "done.py"]\n'
                "timeout = 45\n"
                "fail_on_error = true\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.hooks.post_host, ("python", "hook.py", "--host"))
            self.assertEqual(cfg.hooks.post_sync, ("python", "done.py"))
            self.assertEqual(cfg.hooks.timeout, 45.0)
            self.assertTrue(cfg.hooks.fail_on_error)

    def test_load_config_rejects_invalid_hook_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "gitfleet.toml"
            cfg_path.write_text('[hooks]\npost_sync = "not-a-list"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(cfg_path)

    def test_run_hook_exports_context_env_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_file = root / "hook_env.json"
            script = root / "capture.py"
            script.write_text(
                "import json, os, pathlib\n"
                "data = {k: v for k, v in os.environ.items() if k.startswith('GITFLEET_')}\n"
                f"pathlib.Path({str(out_file)!r}).write_text(json.dumps(data), encoding='utf-8')\n",
                encoding="utf-8",
            )
            hooks_cfg = HooksConfig(post_host=(sys.executable, str(script)))
            ctx = HookContext(
                event="post_host",
                target_root=root / "repos",
                registry_dir=root / "reg",
                host="github.com",
                provider="github",
                registry_file=root / "reg" / "github.com.json",
                changed_repos=3,
                has_errors=False,
            )
            res = run_hook(hooks_cfg, ctx)
            self.assertTrue(res.executed)
            self.assertTrue(res.ok)
            captured = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(captured["GITFLEET_HOOK_EVENT"], "post_host")
            self.assertEqual(captured["GITFLEET_HOOK_HOST"], "github.com")
            self.assertEqual(captured["GITFLEET_HOOK_CHANGED_REPOS"], "3")
            self.assertEqual(captured["GITFLEET_HOOK_HAS_ERRORS"], "0")

    def test_cli_sync_executes_post_host_and_post_sync_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events_log = root / "events.log"
            script = root / "hook.py"
            script.write_text(
                "import os, pathlib\n"
                f"p = pathlib.Path({str(events_log)!r})\n"
                "prev = p.read_text(encoding='utf-8') if p.exists() else ''\n"
                "line = (f\"{os.environ['GITFLEET_HOOK_EVENT']}:"
                "{os.environ.get('GITFLEET_HOOK_HOST', '*')}\\n\")\n"
                "p.write_text(prev + line, encoding='utf-8')\n",
                encoding="utf-8",
            )
            cfg_path = root / "gitfleet.toml"
            cfg_path.write_text(
                f'target_root = "{(root / "repos").as_posix()}"\n'
                f'registry_dir = "{(root / "reg").as_posix()}"\n\n'
                "[[hosts]]\n"
                'host = "github.com"\n'
                'provider = "github"\n\n'
                "[hooks]\n"
                f'post_host = ["{Path(sys.executable).as_posix()}", "{script.as_posix()}"]\n'
                f'post_sync = ["{Path(sys.executable).as_posix()}", "{script.as_posix()}"]\n'
                "fail_on_error = true\n",
                encoding="utf-8",
            )

            class FakeProvider:
                def fetch_repos(self) -> list[RepoMeta]:
                    return []

            with patch("gitfleet.providers.create_provider", return_value=FakeProvider()):
                code = cli_main(["sync", "-c", str(cfg_path), "--metadata-only"])

            self.assertEqual(code, 0)
            lines = events_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, ["post_host:github.com", "post_sync:*"])

            # --no-hooks skips hook execution
            events_log.unlink()
            with patch("gitfleet.providers.create_provider", return_value=FakeProvider()):
                code_no_hooks = cli_main(
                    ["sync", "-c", str(cfg_path), "--metadata-only", "--no-hooks"]
                )
            self.assertEqual(code_no_hooks, 0)
            self.assertFalse(events_log.exists())

    def test_registry_schema_rejects_mismatched_record_key_and_skips_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg_dir = Path(tmp)
            host_cfg = HostConfig(host="github.com", provider="github")
            reg = HostRegistry(
                path=reg_dir / "github.com.json",
                host="github.com",
                provider="github",
            )
            reg.merge_remote(
                [
                    RepoMeta(
                        remote_id="101",
                        name="demo",
                        full_name="user/demo",
                        clone_url_ssh="git@github.com:user/demo.git",
                        clone_url_https="https://github.com",
                    )
                ]
            )
            reg.save()

            # Sidecar JSON in registry_dir is ignored by load_all_registries
            (reg_dir / "github.com.backup-state.json").write_text(
                '{"last_uploaded": "2026-12-24T00:00:00Z"}',
                encoding="utf-8",
            )
            loaded_list = load_all_registries(reg_dir, host_filter=None)
            self.assertEqual(len(loaded_list), 1)
            self.assertEqual(loaded_list[0].host, "github.com")

            # Corrupt record key != remote_id raises RegistryError
            bad_path = reg_dir / "bad.json"
            payload = json.loads((reg_dir / "github.com.json").read_text(encoding="utf-8"))
            payload["repositories"] = {"999": payload["repositories"]["101"]}
            bad_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(RegistryError):
                HostRegistry.load(bad_path, host_cfg)

    def test_load_config_parses_hook_plugins_order_and_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "gitfleet.toml"
            cfg_path.write_text(
                "[hooks]\n"
                'plugins = ["scripts/alpha.py", "beta=scripts/beta.py"]\n'
                'order = ["beta", "post_sync", "alpha"]\n'
                'disabled = ["legacy-plugin"]\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.hooks.plugins, ("scripts/alpha.py", "beta=scripts/beta.py"))
            self.assertEqual(cfg.hooks.order, ("beta", "post_sync", "alpha"))
            self.assertEqual(cfg.hooks.disabled, ("legacy-plugin",))

            bad_cfg = Path(tmp) / "bad.toml"
            bad_cfg.write_text('[hooks]\nplugins = "scripts/alpha.py"\n', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(bad_cfg)

    def test_run_hook_executes_local_plugins_in_order_and_skips_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace_file = root / "trace.txt"
            scripts_dir = root / "scripts"
            scripts_dir.mkdir()

            (scripts_dir / "first.py").write_text(
                "import pathlib\n"
                "def on_hook(ctx):\n"
                f"    p = pathlib.Path({str(trace_file)!r})\n"
                "    prev = p.read_text(encoding='utf-8') if p.exists() else ''\n"
                "    p.write_text(prev + f'first:{ctx.event}\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            (scripts_dir / "second.py").write_text(
                "import pathlib\n"
                "class CustomPlugin:\n"
                "    def on_hook(self, ctx):\n"
                f"        p = pathlib.Path({str(trace_file)!r})\n"
                "        prev = p.read_text(encoding='utf-8') if p.exists() else ''\n"
                "        p.write_text(prev + f'second:{ctx.event}\\n', encoding='utf-8')\n"
                "hook = CustomPlugin()\n",
                encoding="utf-8",
            )
            (scripts_dir / "muted.py").write_text(
                "def on_hook(ctx):\n    raise AssertionError('disabled plugin must not run')\n",
                encoding="utf-8",
            )
            cmd_script = scripts_dir / "cmd.py"
            cmd_script.write_text(
                "import os, pathlib\n"
                f"p = pathlib.Path({str(trace_file)!r})\n"
                "prev = p.read_text(encoding='utf-8') if p.exists() else ''\n"
                "p.write_text(prev + f\"cmd:{os.environ['GITFLEET_HOOK_EVENT']}\\n\", "
                "encoding='utf-8')\n",
                encoding="utf-8",
            )

            hooks_cfg = HooksConfig(
                post_sync=(sys.executable, str(cmd_script)),
                plugins=("scripts/first.py", "second=scripts/second.py", "scripts/muted.py"),
                order=("second", "post_sync", "first"),
                disabled=("muted",),
            )
            ctx = HookContext(
                event="post_sync",
                target_root=root / "repos",
                registry_dir=root / "reg",
                config_path=root / "gitfleet.toml",
            )
            res = run_hook(hooks_cfg, ctx)
            self.assertTrue(res.executed)
            self.assertTrue(res.ok)
            self.assertEqual(
                trace_file.read_text(encoding="utf-8").splitlines(),
                ["second:post_sync", "cmd:post_sync", "first:post_sync"],
            )

    def test_entry_point_plugin_and_cli_sync_without_external_commands(self) -> None:
        from importlib.metadata import EntryPoint

        seen_events: list[str] = []

        def ep_handler(ctx: HookContext) -> None:
            seen_events.append(f"{ctx.event}:{ctx.host or '*'}")

        ep = EntryPoint(
            name="audit-ep",
            value="dummy_mod:ep_handler",
            group="gitfleet.hooks",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "gitfleet.toml"
            cfg_path.write_text(
                f'target_root = "{(root / "repos").as_posix()}"\n'
                f'registry_dir = "{(root / "reg").as_posix()}"\n\n'
                "[[hosts]]\n"
                'host = "github.com"\n'
                'provider = "github"\n',
                encoding="utf-8",
            )

            class FakeProvider:
                def fetch_repos(self) -> list[RepoMeta]:
                    return []

            with (
                patch("gitfleet.providers.create_provider", return_value=FakeProvider()),
                patch("importlib.metadata.entry_points", return_value=[ep]),
                patch.object(EntryPoint, "load", return_value=ep_handler),
            ):
                code = cli_main(["sync", "-c", str(cfg_path), "--metadata-only"])

            self.assertEqual(code, 0)
            self.assertEqual(seen_events, ["post_host:github.com", "post_sync:*"])

            # Failing plugin sets exit code 1 when fail_on_error = true
            def broken_handler(ctx: HookContext) -> None:
                raise RuntimeError("plugin boom")

            cfg_path.write_text(
                cfg_path.read_text(encoding="utf-8") + "\n[hooks]\nfail_on_error = true\n",
                encoding="utf-8",
            )
            with (
                patch("gitfleet.providers.create_provider", return_value=FakeProvider()),
                patch("importlib.metadata.entry_points", return_value=[ep]),
                patch.object(EntryPoint, "load", return_value=broken_handler),
            ):
                err_code = cli_main(["sync", "-c", str(cfg_path), "--metadata-only"])
            self.assertEqual(err_code, 1)


if __name__ == "__main__":
    unittest.main()
