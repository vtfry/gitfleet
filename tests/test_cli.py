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
        self.assertEqual(args.config, Path("config.toml"))
        self.assertFalse(args.verbose)
        self.assertIsNone(args.host)

    def test_shared_options_before_and_after_subcommand(self) -> None:
        parser = build_parser()

        before = parser.parse_args(
            [
                "-c",
                ".local/gitfleet.toml",
                "-v",
                "--host",
                "github.com",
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
            ]
        )

        for parsed in (before, after, mixed):
            self.assertEqual(parsed.command, "sync")
            self.assertEqual(parsed.config, Path(".local/gitfleet.toml"))
            self.assertTrue(parsed.verbose)
            self.assertEqual(parsed.host, "github.com")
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

    def test_invalid_timeout_raises_system_exit(self) -> None:
        parser = build_parser()
        with patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["sync", "--timeout", "-1"])
            with self.assertRaises(SystemExit):
                parser.parse_args(["sync", "--timeout", "nan"])

    def test_root_help_includes_examples_epilog(self) -> None:
        parser = build_parser()
        help_text = parser.format_help()
        self.assertIn("examples:", help_text)
        self.assertIn("gitfleet sync", help_text)


if __name__ == "__main__":
    unittest.main()
