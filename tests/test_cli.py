"""Unit tests for CLI argument parsing and shared subcommand options."""

from __future__ import annotations

import io
import unittest
from pathlib import Path
from unittest.mock import patch

from gitfleet.cli import _apply_shared_defaults, build_parser


def _parse(argv: list[str]):
    return _apply_shared_defaults(build_parser().parse_args(argv))


class CliParserTests(unittest.TestCase):
    def test_defaults_when_shared_options_omitted(self) -> None:
        args = _parse(["status"])
        self.assertIsNone(args.config)
        self.assertIsNone(args.verbose)
        self.assertIsNone(args.host)
        self.assertIsNone(args.log_file)

    def test_shared_options_before_and_after_subcommand(self) -> None:
        parser = build_parser()

        before = parser.parse_args(
            [
                "-c",
                ".local/gitfleet.toml",
                "-v",
                "--host",
                "github.com",
                "--log-file",
                "logs/gitfleet.log",
                "sync",
                "--repo",
                "alice/app",
            ]
        )
        after = parser.parse_args(
            [
                "sync",
                "--repo",
                "alice/app",
                "-c",
                ".local/gitfleet.toml",
                "-v",
                "--host",
                "github.com",
                "--log-file",
                "logs/gitfleet.log",
            ]
        )
        mixed = parser.parse_args(
            [
                "-c",
                ".local/gitfleet.toml",
                "sync",
                "--repo",
                "alice/app",
                "-v",
                "--host",
                "github.com",
                "--log-file",
                "logs/gitfleet.log",
            ]
        )

        for parsed in (before, after, mixed):
            self.assertEqual(parsed.command, "sync")
            self.assertEqual(parsed.config, Path(".local/gitfleet.toml"))
            self.assertTrue(parsed.verbose)
            self.assertEqual(parsed.host, "github.com")
            self.assertEqual(parsed.log_file, Path("logs/gitfleet.log"))
            self.assertEqual(parsed.repo, "alice/app")

    def test_shared_options_work_across_all_subcommands(self) -> None:
        parser = build_parser()

        list_args = parser.parse_args(["list", "-c", "alt.toml", "--host", "gitlab.com", "-v"])
        self.assertEqual(list_args.config, Path("alt.toml"))
        self.assertEqual(list_args.host, "gitlab.com")
        self.assertTrue(list_args.verbose)

        policy_args = parser.parse_args(
            ["policy", "alice/app", "mirror", "--host", "github.com", "-c", "alt.toml"]
        )
        self.assertEqual(policy_args.target, "alice/app")
        self.assertEqual(policy_args.value, "mirror")
        self.assertEqual(policy_args.host, "github.com")
        self.assertEqual(policy_args.config, Path("alt.toml"))

        status_args = parser.parse_args(["status", "--host", "codeberg.org", "-v"])
        self.assertEqual(status_args.host, "codeberg.org")
        self.assertTrue(status_args.verbose)

    def test_invalid_timeout_and_workers_raise_system_exit(self) -> None:
        parser = build_parser()
        with patch("sys.stderr", io.StringIO()):
            for bad_args in (
                ["sync", "--timeout", "-1"],
                ["sync", "--timeout", "nan"],
                ["sync", "--workers", "0"],
                ["sync", "--workers", "-2"],
                ["sync", "--workers", "abc"],
            ):
                with self.assertRaises(SystemExit):
                    parser.parse_args(bad_args)

    def test_cli_config_resolution_uses_autodiscovery_and_env(self) -> None:
        import os
        import tempfile

        from gitfleet.cli import _resolve_cli_config

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            local_dir = work_dir / ".local"
            local_dir.mkdir()
            (local_dir / "gitfleet.toml").write_text(
                """
                target_root = "./repos"
                registry_dir = "./state"
                workers = 2

                [[hosts]]
                host = "github.com"
                """,
                encoding="utf-8",
                newline="\n",
            )

            args = _parse(["sync", "--workers", "6"])
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch.dict(
                    os.environ,
                    {"GITFLEET_HOST": "github.com", "GITFLEET_VERBOSE": "1"},
                    clear=False,
                ),
            ):
                cfg = _resolve_cli_config(args)

            self.assertEqual(cfg.config_path, (local_dir / "gitfleet.toml").resolve())
            self.assertEqual(cfg.target_root, (work_dir / "repos").resolve())
            self.assertEqual(cfg.workers, 6)
            self.assertEqual(cfg.host_filter, "github.com")
            self.assertTrue(cfg.verbose)

    def test_root_help_includes_examples_epilog(self) -> None:
        parser = build_parser()
        help_text = parser.format_help()
        self.assertIn("examples:", help_text)
        self.assertIn("gitfleet sync", help_text)


if __name__ == "__main__":
    unittest.main()
