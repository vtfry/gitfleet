"""Unit tests for TOML configuration loading and validation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gitfleet.config import (
    DEFAULT_CONFIG_CANDIDATES,
    CliOverrides,
    ConfigError,
    discover_config_path,
    load_config,
    resolve_runtime_config,
)


class ConfigLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_toml(self, content: str) -> Path:
        cfg_path = self.tmp_dir / "config.toml"
        cfg_path.write_text(content, encoding="utf-8", newline="\n")
        return cfg_path

    def test_load_valid_config_with_defaults_and_relative_paths(self) -> None:
        cfg_path = self._write_toml(
            """
            target_root = "./repos"
            registry_dir = "./state/registry"

            [[hosts]]
            host = "github.com"

            [[hosts]]
            host = "git.example.org"
            provider = "forgejo"
            transport = "https"
            token_env = "CUSTOM_TOKEN"
            api_url = "https://git.example.org/api/v1/"
            include_archived = true
            include_forks = true
            owner = "team-core"
            """
        )

        cfg = load_config(cfg_path)
        self.assertEqual(cfg.target_root, (self.tmp_dir / "repos").resolve())
        self.assertEqual(cfg.registry_dir, (self.tmp_dir / "state" / "registry").resolve())
        self.assertEqual(cfg.git_timeout, 900.0)
        self.assertEqual(cfg.max_retries, 3)
        self.assertEqual(cfg.retry_backoff, 1.0)
        self.assertIsNone(cfg.log_file)
        self.assertEqual(len(cfg.hosts), 2)

        gh = cfg.hosts[0]
        self.assertEqual(gh.host, "github.com")
        self.assertEqual(gh.provider, "github")
        self.assertEqual(gh.transport, "ssh")
        self.assertEqual(gh.token_env, "GITHUB_TOKEN")
        self.assertEqual(gh.api_url, "https://api.github.com")
        self.assertFalse(gh.include_archived)
        self.assertFalse(gh.include_forks)
        self.assertIsNone(gh.owner)

        fj = cfg.hosts[1]
        self.assertEqual(fj.host, "git.example.org")
        self.assertEqual(fj.provider, "forgejo")
        self.assertEqual(fj.transport, "https")
        self.assertEqual(fj.token_env, "CUSTOM_TOKEN")
        self.assertEqual(fj.api_url, "https://git.example.org/api/v1")
        self.assertTrue(fj.include_archived)
        self.assertTrue(fj.include_forks)
        self.assertEqual(fj.owner, "team-core")

    def test_missing_file_raises_config_error(self) -> None:
        missing = self.tmp_dir / "does-not-exist.toml"
        with self.assertRaises(ConfigError):
            load_config(missing)

    def test_invalid_transport_raises_config_error(self) -> None:
        cfg_path = self._write_toml(
            """
            [[hosts]]
            host = "github.com"
            transport = "ftp"
            """
        )
        with self.assertRaises(ConfigError):
            load_config(cfg_path)

    def test_duplicate_host_raises_config_error(self) -> None:
        cfg_path = self._write_toml(
            """
            [[hosts]]
            host = "github.com"

            [[hosts]]
            host = "github.com"
            """
        )
        with self.assertRaises(ConfigError):
            load_config(cfg_path)

    def test_non_boolean_flag_raises_config_error(self) -> None:
        cfg_path = self._write_toml(
            """
            [[hosts]]
            host = "github.com"
            include_forks = "yes"
            """
        )
        with self.assertRaises(ConfigError):
            load_config(cfg_path)

    def test_git_timeout_parsing_and_validation(self) -> None:
        cfg_custom = self._write_toml(
            """
            git_timeout = 0

            [[hosts]]
            host = "github.com"
            """
        )
        loaded = load_config(cfg_custom)
        self.assertEqual(loaded.git_timeout, 0.0)

        for invalid_line in (
            "git_timeout = -5",
            "git_timeout = true",
            'git_timeout = "600"',
        ):
            bad_cfg = self._write_toml(
                f"""
                {invalid_line}

                [[hosts]]
                host = "github.com"
                """
            )
            with self.assertRaises(ConfigError):
                load_config(bad_cfg)

    def test_retry_settings_parsing_and_validation(self) -> None:
        cfg_custom = self._write_toml(
            """
            max_retries = 0
            retry_backoff = 0.25

            [[hosts]]
            host = "github.com"
            """
        )
        loaded = load_config(cfg_custom)
        self.assertEqual(loaded.max_retries, 0)
        self.assertEqual(loaded.retry_backoff, 0.25)

        for invalid_line in (
            "max_retries = -1",
            "max_retries = true",
            'max_retries = "3"',
            "retry_backoff = -0.5",
            "retry_backoff = false",
            'retry_backoff = "1.0"',
        ):
            bad_cfg = self._write_toml(
                f"""
                {invalid_line}

                [[hosts]]
                host = "github.com"
                """
            )
            with self.assertRaises(ConfigError):
                load_config(bad_cfg)

    def test_os_error_raises_config_error(self) -> None:
        cfg_path = self._write_toml('[[hosts]]\nhost = "github.com"\n')
        with (
            patch.object(Path, "read_bytes", side_effect=OSError("permission denied")),
            self.assertRaises(ConfigError) as load_ctx,
        ):
            load_config(cfg_path)
        self.assertIn("Failed to read configuration file", str(load_ctx.exception))

        with (
            patch.object(Path, "is_file", side_effect=OSError("disk error")),
            self.assertRaises(ConfigError) as disc_ctx,
        ):
            discover_config_path(env={}, cwd=self.tmp_dir)
        self.assertIn("Failed to access configuration path", str(disc_ctx.exception))

    def test_load_pinned_repos_and_pinned_only_host(self) -> None:
        cfg_path = self._write_toml(
            """
            [[hosts]]
            host = "github.com"
            pinned_only = true

            [[hosts]]
            host = "gitlab.com"
            provider = "gitlab"

            [[repos]]
            host = "github.com"
            full_name = "/octocat/Hello-World/"

            [[repos]]
            host = "gitlab.com"
            full_name = "acme/sub/tool"
            policy = "mirror"
            """
        )

        cfg = load_config(cfg_path)
        self.assertTrue(cfg.hosts[0].pinned_only)
        self.assertFalse(cfg.hosts[1].pinned_only)
        self.assertEqual(len(cfg.repos), 2)

        self.assertEqual(cfg.repos[0].host, "github.com")
        self.assertEqual(cfg.repos[0].full_name, "octocat/Hello-World")
        self.assertEqual(cfg.repos[0].policy, "sync")

        self.assertEqual(cfg.repos[1].host, "gitlab.com")
        self.assertEqual(cfg.repos[1].full_name, "acme/sub/tool")
        self.assertEqual(cfg.repos[1].policy, "mirror")

        resolved = resolve_runtime_config(CliOverrides(config=cfg_path), env={})
        self.assertEqual(resolved.repos, cfg.repos)

    def test_pinned_repos_validation_errors(self) -> None:
        invalid_configs = [
            (
                """
                [[hosts]]
                host = "github.com"
                pinned_only = "yes"
                """,
                "pinned_only",
            ),
            (
                """
                [[hosts]]
                host = "github.com"

                [[repos]]
                host = "codeberg.org"
                full_name = "alice/tool"
                """,
                "unknown host",
            ),
            (
                """
                [[hosts]]
                host = "github.com"

                [[repos]]
                host = "github.com"
                full_name = "single-segment"
                """,
                "owner/repo",
            ),
            (
                """
                [[hosts]]
                host = "github.com"

                [[repos]]
                host = "github.com"
                full_name = "octocat/Hello-World"
                policy = "invalid"
                """,
                "policy",
            ),
            (
                """
                [[hosts]]
                host = "github.com"

                [[repos]]
                host = "github.com"
                full_name = "octocat/Hello-World"

                [[repos]]
                host = "github.com"
                full_name = "/octocat/Hello-World/"
                """,
                "Duplicate repository",
            ),
        ]

        for toml_text, expected_fragment in invalid_configs:
            bad_path = self._write_toml(toml_text)
            with self.assertRaises(ConfigError) as ctx:
                load_config(bad_path)
            self.assertIn(expected_fragment, str(ctx.exception))


class LayeredConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_rel(self, rel_path: str, content: str) -> Path:
        target = self.tmp_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        return target

    def test_autodiscovery_precedence_order(self) -> None:
        minimal_toml = '[[hosts]]\nhost = "github.com"\n'
        for rel_path in reversed(DEFAULT_CONFIG_CANDIDATES):
            created = self._write_rel(rel_path, minimal_toml)
            found = discover_config_path(env={}, cwd=self.tmp_dir)
            self.assertEqual(found, created.resolve())

    def test_autodiscovery_raises_when_no_candidates_exist(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            discover_config_path(env={}, cwd=self.tmp_dir)
        self.assertIn(".local/gitfleet.toml", str(ctx.exception))

    def test_local_dir_config_resolves_relative_paths_from_project_root(self) -> None:
        cfg_path = self._write_rel(
            ".local/gitfleet.toml",
            """
            target_root = "./repos"
            registry_dir = "./repos/_meta/registry"

            [[hosts]]
            host = "github.com"
            """,
        )
        cfg = load_config(cfg_path)
        self.assertEqual(cfg.target_root, (self.tmp_dir / "repos").resolve())
        self.assertEqual(
            cfg.registry_dir, (self.tmp_dir / "repos" / "_meta" / "registry").resolve()
        )

    def test_layered_precedence_cli_over_env_over_toml_over_defaults(self) -> None:
        self._write_rel(
            ".local/gitfleet.toml",
            """
            target_root = "./toml-repos"
            registry_dir = "./toml-reg"
            git_timeout = 300
            workers = 2
            max_retries = 1
            retry_backoff = 0.5

            [[hosts]]
            host = "github.com"
            """,
        )

        env = {
            "GITFLEET_TARGET_ROOT": "./env-repos",
            "GITFLEET_GIT_TIMEOUT": "600",
            "GITFLEET_WORKERS": "5",
            "GITFLEET_MAX_RETRIES": "4",
            "GITFLEET_RETRY_BACKOFF": "2.5",
            "GITFLEET_HOST": "github.com",
            "GITFLEET_VERBOSE": "true",
            "GITFLEET_INCLUDE_ARCHIVED": "1",
            "GITFLEET_INCLUDE_FORKS": "yes",
        }
        cli = CliOverrides(
            git_timeout=120.0,
            workers=8,
            max_retries=0,
            verbose=False,
        )

        resolved = resolve_runtime_config(cli, env=env, cwd=self.tmp_dir)
        self.assertEqual(resolved.target_root, (self.tmp_dir / "env-repos").resolve())
        self.assertEqual(resolved.registry_dir, (self.tmp_dir / "toml-reg").resolve())
        self.assertEqual(resolved.git_timeout, 120.0)
        self.assertEqual(resolved.workers, 8)
        self.assertEqual(resolved.max_retries, 0)
        self.assertEqual(resolved.retry_backoff, 2.5)
        self.assertEqual(resolved.host_filter, "github.com")
        self.assertFalse(resolved.verbose)
        self.assertTrue(resolved.include_archived)
        self.assertTrue(resolved.include_forks)

    def test_log_file_layered_resolution_and_env_disable(self) -> None:
        self._write_rel(
            ".local/gitfleet.toml",
            """
            log_file = "./logs/toml.log"

            [[hosts]]
            host = "github.com"
            """,
        )

        from_toml = resolve_runtime_config(env={}, cwd=self.tmp_dir)
        self.assertEqual(from_toml.log_file, (self.tmp_dir / "logs" / "toml.log").resolve())

        disabled_by_env = resolve_runtime_config(
            env={"GITFLEET_LOG_FILE": "none"},
            cwd=self.tmp_dir,
        )
        self.assertIsNone(disabled_by_env.log_file)

        overridden_by_env = resolve_runtime_config(
            env={"GITFLEET_LOG_FILE": "./logs/env.log"},
            cwd=self.tmp_dir,
        )
        self.assertEqual(
            overridden_by_env.log_file,
            (self.tmp_dir / "logs" / "env.log").resolve(),
        )

        overridden_by_cli = resolve_runtime_config(
            CliOverrides(log_file=Path("./logs/cli.log")),
            env={"GITFLEET_LOG_FILE": "off"},
            cwd=self.tmp_dir,
        )
        self.assertEqual(
            overridden_by_cli.log_file,
            (self.tmp_dir / "logs" / "cli.log").resolve(),
        )

    def test_invalid_env_values_raise_config_error(self) -> None:
        self._write_rel(
            "config.toml",
            '[[hosts]]\nhost = "github.com"\n',
        )

        for bad_env in (
            {"GITFLEET_WORKERS": "0"},
            {"GITFLEET_WORKERS": "many"},
            {"GITFLEET_GIT_TIMEOUT": "-10"},
            {"GITFLEET_MAX_RETRIES": "-1"},
            {"GITFLEET_MAX_RETRIES": "three"},
            {"GITFLEET_RETRY_BACKOFF": "-0.5"},
            {"GITFLEET_RETRY_BACKOFF": "fast"},
            {"GITFLEET_VERBOSE": "maybe"},
        ):
            with self.assertRaises(ConfigError):
                resolve_runtime_config(env=bad_env, cwd=self.tmp_dir)


if __name__ == "__main__":
    unittest.main()
