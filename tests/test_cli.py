"""Unit tests for CLI argument parsing and shared subcommand options."""

from __future__ import annotations

import io
import json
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
        self.assertIsNone(args.debug)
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
                ["sync", "--max-retries", "-1"],
                ["sync", "--max-retries", "abc"],
                ["sync", "--retry-backoff", "-0.5"],
                ["sync", "--retry-backoff", "inf"],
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

            args = _parse(
                ["sync", "--workers", "6", "--max-retries", "0", "--retry-backoff", "2.5"]
            )
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch.dict(
                    os.environ,
                    {
                        "GITFLEET_HOST": "github.com",
                        "GITFLEET_VERBOSE": "1",
                        "GITFLEET_MAX_RETRIES": "5",
                        "GITFLEET_RETRY_BACKOFF": "1.0",
                    },
                    clear=False,
                ),
            ):
                cfg = _resolve_cli_config(args)

            self.assertEqual(cfg.config_path, (local_dir / "gitfleet.toml").resolve())
            self.assertEqual(cfg.target_root, (work_dir / "repos").resolve())
            self.assertEqual(cfg.workers, 6)
            self.assertEqual(cfg.max_retries, 0)
            self.assertEqual(cfg.retry_backoff, 2.5)
            self.assertEqual(cfg.host_filter, "github.com")
            self.assertTrue(cfg.verbose)

    def test_root_help_includes_examples_epilog(self) -> None:
        parser = build_parser()
        help_text = parser.format_help()
        self.assertIn("examples:", help_text)
        self.assertIn("gitfleet sync", help_text)

    def test_quiet_json_and_pipe_formats_parsing(self) -> None:
        parser = build_parser()

        sync_q = parser.parse_args(["sync", "-q"])
        self.assertTrue(sync_q.quiet)

        sync_quiet = parser.parse_args(["sync", "--quiet"])
        self.assertTrue(sync_quiet.quiet)

        sync_json = parser.parse_args(["sync", "--json"])
        self.assertTrue(sync_json.json)

        list_json = parser.parse_args(["list", "--json"])
        self.assertEqual(list_json.output_format, "json")

        status_json = parser.parse_args(["status", "--json"])
        self.assertTrue(status_json.json)

        for fmt in ("paths", "names"):
            list_args = parser.parse_args(["list", "--format", fmt])
            self.assertEqual(list_args.output_format, fmt)

    def test_sync_mutually_exclusive_output_flags(self) -> None:
        from gitfleet.cli import ExitCode, main

        for argv in (
            ["sync", "-v", "-q"],
            ["-v", "sync", "--quiet"],
            ["sync", "--verbose", "--quiet"],
            ["sync", "-q", "--json"],
            ["sync", "--quiet", "--json"],
        ):
            out = io.StringIO()
            err = io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                code = main(argv)
            self.assertEqual(code, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertEqual(code, 2)
            self.assertEqual(out.getvalue(), "")
            self.assertIn("mutually exclusive", err.getvalue())

    def test_sync_quiet_suppresses_stdout_but_keeps_stderr_errors(self) -> None:
        import tempfile

        from gitfleet.cli import main
        from gitfleet.models import HostConfig, RepoMeta
        from gitfleet.registry import HostRegistry

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            cfg_path = work_dir / "gitfleet.toml"
            reg_dir = work_dir / "state"
            target_root = work_dir / "repos"
            cfg_path.write_text(
                f"""
                target_root = "{target_root.as_posix()}"
                registry_dir = "{reg_dir.as_posix()}"

                [[hosts]]
                host = "github.com"
                """,
                encoding="utf-8",
                newline="\n",
            )

            host_cfg = HostConfig(host="github.com", provider="github")
            reg = HostRegistry.load(reg_dir / "github.com.json", host_cfg)
            meta = RepoMeta(
                remote_id="1",
                name="demo",
                full_name="alice/demo",
                clone_url_ssh="git@github.com:alice/demo.git",
                clone_url_https="https://github.com/alice/demo.git",
                private=False,
                archived=False,
                fork=False,
                disabled=False,
                default_branch="main",
                topics=(),
                pushed_at=None,
            )
            reg.merge_remote([meta])
            reg.save()

            # Dry-run with --quiet must produce zero stdout
            out = io.StringIO()
            err = io.StringIO()
            with (
                patch("sys.stdout", out),
                patch("sys.stderr", err),
                patch(
                    "gitfleet.providers.github.GitHubProvider.fetch_repos",
                    return_value=[meta],
                ),
            ):
                code = main(["sync", "-c", str(cfg_path), "--dry-run", "-q"])
            self.assertEqual(code, 0)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")

            # List --format paths resolves against target_root
            list_out = io.StringIO()
            with patch("sys.stdout", list_out):
                list_code = main(["list", "-c", str(cfg_path), "--format", "paths"])
            self.assertEqual(list_code, 0)
            expected = str((target_root / "github.com" / "alice" / "demo").resolve())
            self.assertEqual(list_out.getvalue().strip(), expected)

            list_json_out = io.StringIO()
            with patch("sys.stdout", list_json_out):
                list_json_code = main(["list", "-c", str(cfg_path), "--json"])
            self.assertEqual(list_json_code, 0)
            self.assertEqual(json.loads(list_json_out.getvalue())[0]["full_name"], "alice/demo")

            status_json_out = io.StringIO()
            with patch("sys.stdout", status_json_out):
                status_json_code = main(["status", "-c", str(cfg_path), "--json"])
            self.assertEqual(status_json_code, 0)
            status_data = json.loads(status_json_out.getvalue())
            self.assertEqual(status_data["totals"]["total"], 1)

    def test_exit_code_enum_and_status_ansi_colors(self) -> None:
        import os

        from gitfleet._ansi import colorize_status
        from gitfleet.cli import ExitCode

        self.assertEqual(int(ExitCode.OK), 0)
        self.assertEqual(int(ExitCode.SYNC_ERROR), 1)
        self.assertEqual(int(ExitCode.USAGE_OR_CONFIG_ERROR), 2)
        self.assertEqual(int(ExitCode.LOCKED), 3)
        self.assertEqual(int(ExitCode.INTERRUPTED), 130)

        class _TtyStream(io.StringIO):
            def isatty(self) -> bool:
                return True

        tty_stream = _TtyStream()
        non_tty_stream = io.StringIO()

        with patch.dict(os.environ, {}, clear=True):
            colored = colorize_status("cloned", stream=tty_stream)
            self.assertIn("\033[32mcloned\033[0m", colored)
            self.assertEqual(colorize_status("cloned", stream=non_tty_stream), "cloned")

        with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=True):
            self.assertEqual(colorize_status("error", stream=tty_stream), "error")

        with patch.dict(os.environ, {"TERM": "dumb"}, clear=True):
            self.assertEqual(colorize_status("updated", stream=tty_stream), "updated")

    def test_sync_pinned_only_host_skips_fetch_repos_and_applies_pinned_policy(self) -> None:
        import tempfile

        from gitfleet.cli import ExitCode, main
        from gitfleet.models import HostConfig, RepoMeta
        from gitfleet.registry import HostRegistry

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            cfg_path = work_dir / "gitfleet.toml"
            reg_dir = work_dir / "state"
            target_root = work_dir / "repos"
            cfg_path.write_text(
                f"""
                target_root = "{target_root.as_posix()}"
                registry_dir = "{reg_dir.as_posix()}"

                [[hosts]]
                host = "github.com"
                pinned_only = true

                [[repos]]
                host = "github.com"
                full_name = "octocat/Hello-World"
                policy = "mirror"
                """,
                encoding="utf-8",
                newline="\n",
            )

            pinned_meta = RepoMeta(
                remote_id="99",
                name="Hello-World",
                full_name="octocat/Hello-World",
                clone_url_ssh="git@github.com:octocat/Hello-World.git",
                clone_url_https="https://" + "github.com" + "/octocat/Hello-World.git",
                private=False,
                archived=False,
                fork=False,
                disabled=False,
                default_branch="main",
                topics=("demo",),
                pushed_at=None,
            )

            out = io.StringIO()
            err = io.StringIO()
            with (
                patch("sys.stdout", out),
                patch("sys.stderr", err),
                patch(
                    "gitfleet.providers.github.GitHubProvider.fetch_repos",
                    side_effect=AssertionError("fetch_repos must not run for pinned_only host"),
                ),
                patch(
                    "gitfleet.providers.github.GitHubProvider.fetch_repo",
                    return_value=pinned_meta,
                ) as mock_fetch_repo,
            ):
                code = main(["sync", "-c", str(cfg_path), "--metadata-only", "-v"])
            self.assertIn("github.com: metadata refreshed (1 repos, 1 pinned)", out.getvalue())
            self.assertEqual(err.getvalue(), "")

            self.assertEqual(code, ExitCode.OK)
            mock_fetch_repo.assert_called_once_with("octocat/Hello-World")

            reg = HostRegistry.load(
                reg_dir / "github.com.json",
                HostConfig(host="github.com", provider="github"),
            )
            self.assertEqual(list(reg.records.keys()), ["99"])
            self.assertEqual(reg.records["99"].full_name, "octocat/Hello-World")
            self.assertEqual(reg.records["99"].sync_policy, "mirror")

    def test_sync_deduplicates_pinned_repo_present_in_fetch_repos(self) -> None:
        import tempfile

        from gitfleet.cli import ExitCode, main
        from gitfleet.models import HostConfig, RepoMeta
        from gitfleet.registry import HostRegistry

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            cfg_path = work_dir / "gitfleet.toml"
            reg_dir = work_dir / "state"
            target_root = work_dir / "repos"
            cfg_path.write_text(
                f"""
                target_root = "{target_root.as_posix()}"
                registry_dir = "{reg_dir.as_posix()}"

                [[hosts]]
                host = "github.com"

                [[repos]]
                host = "github.com"
                full_name = "alice/demo"
                policy = "ignore"
                """,
                encoding="utf-8",
                newline="\n",
            )

            repo_meta = RepoMeta(
                remote_id="1",
                name="demo",
                full_name="alice/demo",
                clone_url_ssh="git@github.com:alice/demo.git",
                clone_url_https="https://" + "github.com" + "/alice/demo.git",
                private=False,
                archived=False,
                fork=False,
                disabled=False,
                default_branch="main",
                topics=(),
                pushed_at=None,
            )

            with (
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", io.StringIO()),
                patch(
                    "gitfleet.providers.github.GitHubProvider.fetch_repos",
                    return_value=[repo_meta],
                ),
                patch(
                    "gitfleet.providers.github.GitHubProvider.fetch_repo",
                    return_value=repo_meta,
                ),
            ):
                code = main(["sync", "-c", str(cfg_path), "--metadata-only", "-q"])

            self.assertEqual(code, ExitCode.OK)
            reg = HostRegistry.load(
                reg_dir / "github.com.json",
                HostConfig(host="github.com", provider="github"),
            )
            self.assertEqual(len(reg.records), 1)
            self.assertEqual(reg.records["1"].sync_policy, "ignore")

    def test_debug_flag_and_env_emit_tracebacks_and_exception_class(self) -> None:
        import os
        import tempfile

        from gitfleet.cli import ExitCode, main

        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / "broken.toml"
            bad_cfg.write_text("[[hosts]\nhost = 'github.com'\n", encoding="utf-8", newline="\n")

            err_default = io.StringIO()
            with (
                patch("sys.stderr", err_default),
                patch.dict(os.environ, {}, clear=True),
            ):
                code = main(["sync", "-c", str(bad_cfg)])
            self.assertEqual(code, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("ConfigError:", err_default.getvalue())
            self.assertNotIn("Traceback (most recent call last):", err_default.getvalue())

            err_debug = io.StringIO()
            with (
                patch("sys.stderr", err_debug),
                patch.dict(os.environ, {}, clear=True),
            ):
                code_dbg = main(["sync", "-c", str(bad_cfg), "--debug"])
            self.assertEqual(code_dbg, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("ConfigError:", err_debug.getvalue())
            self.assertIn("Traceback (most recent call last):", err_debug.getvalue())

            err_env = io.StringIO()
            with (
                patch("sys.stderr", err_env),
                patch.dict(os.environ, {"GITFLEET_DEBUG": "1"}, clear=True),
            ):
                code_env = main(["sync", "-c", str(bad_cfg)])
            self.assertEqual(code_env, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("Traceback (most recent call last):", err_env.getvalue())

    def test_early_config_error_writes_to_fallback_log_file(self) -> None:
        import os
        import tempfile

        from gitfleet.cli import ExitCode, main

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            bad_cfg = work_dir / "broken.toml"
            bad_cfg.write_text("[[repos]]\nhost = 'unknown.example'\nfull_name = 'a/b'\n")
            fallback_log = work_dir / "logs" / "startup.log"

            with (
                patch("sys.stderr", io.StringIO()),
                patch.dict(os.environ, {}, clear=True),
            ):
                code = main(["sync", "-c", str(bad_cfg), "--log-file", str(fallback_log)])

            self.assertEqual(code, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertTrue(fallback_log.is_file())
            log_text = fallback_log.read_text(encoding="utf-8")
            self.assertIn("ConfigError:", log_text)
            self.assertIn("Traceback (most recent call last):", log_text)

    def test_init_non_interactive_flags_json_and_env_isolation(self) -> None:
        import os
        import tempfile

        from gitfleet.cli import ExitCode, main
        from gitfleet.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            out = io.StringIO()
            err = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdout", out),
                patch("sys.stderr", err),
                patch.dict(
                    os.environ,
                    {
                        "GITFLEET_CONFIG": str(work_dir / "env-ignored.toml"),
                        "GITFLEET_TARGET_ROOT": str(work_dir / "env-ignored-repos"),
                    },
                    clear=False,
                ),
            ):
                code = main(
                    [
                        "init",
                        "--provider",
                        "gitlab",
                        "--host",
                        "git.company.local",
                        "--transport",
                        "https",
                        "--owner",
                        "platform-team",
                        "--target-root",
                        "./fleet-repos",
                        "--registry-dir",
                        "./fleet-reg",
                        "--include-archived",
                        "--include-forks",
                        "--json",
                    ]
                )

            self.assertEqual(code, ExitCode.OK)
            self.assertEqual(err.getvalue(), "")
            self.assertFalse((work_dir / "env-ignored.toml").exists())

            payload = json.loads(out.getvalue())
            expected_cfg = (work_dir / ".local" / "gitfleet.toml").resolve()
            self.assertEqual(payload["status"], "created")
            self.assertEqual(payload["config_path"], str(expected_cfg))
            self.assertEqual(payload["provider"], "gitlab")
            self.assertEqual(payload["host"], "git.company.local")
            self.assertEqual(payload["transport"], "https")
            self.assertEqual(payload["token_env"], "GITLAB_TOKEN")
            self.assertEqual(payload["api_url"], "https://git.company.local/api/v4")
            self.assertEqual(payload["owner"], "platform-team")

            loaded = load_config(expected_cfg)
            self.assertEqual(loaded.target_root, (work_dir / "fleet-repos").resolve())
            self.assertEqual(loaded.registry_dir, (work_dir / "fleet-reg").resolve())
            self.assertTrue(loaded.hosts[0].include_archived)
            self.assertTrue(loaded.hosts[0].include_forks)

    def test_init_overwrite_protection_force_and_conflicting_paths(self) -> None:
        import tempfile

        from gitfleet.cli import ExitCode, main

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", io.StringIO()),
            ):
                first = main(["init", "-I"])
            self.assertEqual(first, ExitCode.OK)

            err_exists = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", err_exists),
            ):
                second = main(["init", "--no-interactive"])
            self.assertEqual(second, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("--force", err_exists.getvalue())

            forced_out = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdout", forced_out),
                patch("sys.stderr", io.StringIO()),
            ):
                forced = main(["init", "-I", "--force", "--provider", "forgejo"])
            self.assertEqual(forced, ExitCode.OK)
            self.assertIn("Overwrote gitfleet config at", forced_out.getvalue())

            err_conflict = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", err_conflict),
            ):
                conflict = main(["init", "a.toml", "-c", "b.toml"])
            self.assertEqual(conflict, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("not both", err_conflict.getvalue())

    def test_init_interactive_prompts_and_eof_abort(self) -> None:
        import tempfile

        from gitfleet.cli import ExitCode, main
        from gitfleet.config import load_config

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            answers = [
                "forgej",  # typo -> re-prompted
                "   ",  # provider -> default github
                "",  # host -> default github.com
                "https",  # transport -> https
                "octocat",  # owner -> octocat
                "./my-repos",  # target_root -> ./my-repos
                "maybe",  # typo -> re-prompted
                "yes",  # include_archived -> True
                "n",  # include_forks -> False
            ]
            out = io.StringIO()
            err_retry = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdin.isatty", return_value=True),
                patch("builtins.input", side_effect=answers),
                patch("sys.stdout", out),
                patch("sys.stderr", err_retry),
            ):
                code = main(["init"])

            self.assertEqual(code, ExitCode.OK)
            self.assertIn("Initializing .local/gitfleet.toml", out.getvalue())
            self.assertIn("Initialized gitfleet config at", out.getvalue())
            self.assertIn("Invalid value 'forgej'", err_retry.getvalue())
            self.assertIn("Please answer 'y' or 'n'", err_retry.getvalue())
            loaded = load_config(work_dir / ".local" / "gitfleet.toml")
            self.assertEqual(loaded.hosts[0].provider, "github")
            self.assertEqual(loaded.hosts[0].transport, "https")
            self.assertEqual(loaded.hosts[0].owner, "octocat")
            self.assertTrue(loaded.hosts[0].include_archived)
            self.assertFalse(loaded.hosts[0].include_forks)

            err_tty_exists = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdin.isatty", return_value=True),
                patch("builtins.input", side_effect=AssertionError("input() must not run")),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", err_tty_exists),
            ):
                tty_exists_code = main(["init"])
            self.assertEqual(tty_exists_code, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("--force", err_tty_exists.getvalue())

            err_eof = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stdin.isatty", return_value=True),
                patch("builtins.input", side_effect=EOFError),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", err_eof),
            ):
                eof_code = main(["init", "--force"])
            self.assertEqual(eof_code, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("aborted", err_eof.getvalue())

    def test_missing_config_error_suggests_gitfleet_init(self) -> None:
        import os
        import tempfile

        from gitfleet.cli import ExitCode, main

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            err = io.StringIO()
            with (
                patch("pathlib.Path.cwd", return_value=work_dir),
                patch("sys.stderr", err),
                patch.dict(os.environ, {}, clear=True),
            ):
                code = main(["status"])

            self.assertEqual(code, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("gitfleet init", err.getvalue())

    def test_doctor_subcommand_json_strict_and_unknown_host(self) -> None:
        import os
        import subprocess
        import tempfile

        from gitfleet.cli import ExitCode, main

        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp)
            cfg_path = work_dir / "gitfleet.toml"
            cfg_path.write_text(
                f"""
                target_root = "{(work_dir / "repos").as_posix()}"
                registry_dir = "{(work_dir / "state").as_posix()}"

                [[hosts]]
                host = "github.com"
                owner = "octocat"
                """,
                encoding="utf-8",
                newline="\n",
            )

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in {"GITHUB_TOKEN", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY"}
                and not k.startswith("GITFLEET_")
            }

            out_ok = io.StringIO()
            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
                patch(
                    "gitfleet.doctor.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        ["git", "--version"], 0, "git version 2.47.1\n", ""
                    ),
                ),
                patch("sys.stdout", out_ok),
                patch("sys.stderr", io.StringIO()),
            ):
                code_ok = main(["doctor", "-c", str(cfg_path), "--offline", "--json"])

            self.assertEqual(code_ok, ExitCode.OK)
            payload_ok = json.loads(out_ok.getvalue())
            self.assertTrue(payload_ok["healthy"])
            self.assertEqual(payload_ok["exit_code"], 0)
            self.assertEqual(payload_ok["summary"]["warn"], 1)

            out_strict = io.StringIO()
            with (
                patch.dict(os.environ, clean_env, clear=True),
                patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
                patch(
                    "gitfleet.doctor.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        ["git", "--version"], 0, "git version 2.47.1\n", ""
                    ),
                ),
                patch("sys.stdout", out_strict),
                patch("sys.stderr", io.StringIO()),
            ):
                code_strict = main(
                    ["doctor", "-c", str(cfg_path), "--offline", "--strict", "--json"]
                )

            self.assertEqual(code_strict, ExitCode.SYNC_ERROR)
            payload_strict = json.loads(out_strict.getvalue())
            self.assertFalse(payload_strict["healthy"])
            self.assertEqual(payload_strict["exit_code"], 1)

            err_unknown = io.StringIO()
            with patch("sys.stderr", err_unknown):
                code_unknown = main(["doctor", "-c", str(cfg_path), "--host", "missing.local"])
            self.assertEqual(code_unknown, ExitCode.USAGE_OR_CONFIG_ERROR)
            self.assertIn("missing.local", err_unknown.getvalue())


if __name__ == "__main__":
    unittest.main()
