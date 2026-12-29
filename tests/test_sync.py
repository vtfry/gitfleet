"""Unit tests for the parallel Git synchronization engine."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gitfleet.models import HostConfig, RepoRecord
from gitfleet.registry import HostRegistry
from gitfleet.sync import HostSyncStats, sync_host_repos


def _make_record(
    remote_id: str,
    full_name: str,
    policy: str = "sync",
    archived: bool = False,
    fork: bool = False,
    removed_upstream: bool = False,
) -> RepoRecord:
    name = full_name.split("/")[-1]
    return RepoRecord(
        remote_id=remote_id,
        name=name,
        full_name=full_name,
        clone_url_ssh=f"git@github.com:{full_name}.git",
        clone_url_https=f"https://github.com/{full_name}.git",
        private=False,
        archived=archived,
        fork=fork,
        disabled=False,
        default_branch="main",
        topics=[],
        pushed_at="2026-12-18T12:00:00Z",
        local_path=f"github.com/{full_name}",
        sync_policy=policy,  # type: ignore[arg-type]
        removed_upstream=removed_upstream,
    )


def _cp(
    args: list[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["git", *args],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class SyncEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root_dir = Path(self._tmp.name) / "repos"
        self.reg_path = Path(self._tmp.name) / "registry" / "github.com.json"
        self.host_cfg = HostConfig(host="github.com", provider="github", transport="ssh")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dry_run_prints_candidates_without_running_git(self) -> None:
        reg = HostRegistry(path=self.reg_path, host="github.com", provider="github")
        reg.records["1"] = _make_record("1", "alice/app", policy="sync")
        reg.records["2"] = _make_record("2", "alice/ignored", policy="ignore")
        reg.records["3"] = _make_record("3", "alice/old", policy="sync", archived=True)

        buf = io.StringIO()
        with (
            patch("sys.stdout", buf),
            patch("gitfleet.sync._run_git") as mock_git,
        ):
            stats = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=2,
                dry_run=True,
                include_archived=False,
                include_forks=False,
                verbose=False,
            )

        self.assertFalse(stats)
        self.assertEqual(stats.planned, 1)
        mock_git.assert_not_called()
        output = buf.getvalue()
        self.assertIn("~ dry-run sync", output)
        self.assertIn("github.com/alice/app", output)
        self.assertNotIn("alice/ignored", output)
        self.assertNotIn("alice/old", output)

    def test_sync_clones_new_and_skips_pull_when_dirty(self) -> None:
        reg = HostRegistry(path=self.reg_path, host="github.com", provider="github")
        reg.records["1"] = _make_record("1", "alice/fresh", policy="sync")
        reg.records["2"] = _make_record("2", "alice/dirty", policy="sync")
        reg.records["3"] = _make_record("3", "alice/skipme", policy="ignore")

        dirty_repo_dir = self.root_dir / "github.com" / "alice" / "dirty"
        (dirty_repo_dir / ".git").mkdir(parents=True, exist_ok=True)

        executed_commands: list[list[str]] = []

        def fake_run_git(
            args: list[str],
            cwd: Path | None = None,
            timeout: float = 900.0,
        ) -> subprocess.CompletedProcess[str]:
            executed_commands.append(args)
            if args[0] == "clone":
                Path(args[2]).mkdir(parents=True, exist_ok=True)
                return _cp(args, returncode=0)
            if args == ["status", "--porcelain"]:
                return _cp(args, returncode=0, stdout=" M README.md\n")
            return _cp(args, returncode=0)

        out_buf = io.StringIO()
        with (
            patch("gitfleet.sync._run_git", side_effect=fake_run_git),
            patch("sys.stdout", out_buf),
        ):
            stats = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=1,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
            )

        self.assertFalse(stats)
        self.assertEqual(stats.counts["cloned"], 1)
        self.assertEqual(stats.counts["dirty_skipped"], 1)
        self.assertEqual(stats.counts["ignored"], 1)

        out_text = out_buf.getvalue()
        self.assertIn("C cloned", out_text)
        self.assertIn("M dirty_skipped", out_text)

        self.assertEqual(reg.records["1"].last_sync_status, "cloned")
        self.assertIsNotNone(reg.records["1"].last_synced_at)

        self.assertEqual(reg.records["2"].last_sync_status, "dirty_skipped")
        self.assertIsNotNone(reg.records["2"].last_synced_at)
        self.assertNotIn(["pull", "--ff-only"], executed_commands)

        self.assertEqual(reg.records["3"].last_sync_status, "ignored")

    def test_mirror_policy_runs_mirror_clone_and_update(self) -> None:
        reg = HostRegistry(path=self.reg_path, host="github.com", provider="github")
        reg.records["1"] = _make_record("1", "alice/mirror-new", policy="mirror")
        reg.records["2"] = _make_record("2", "alice/mirror-old", policy="mirror")

        existing_mirror = self.root_dir / "github.com" / "alice" / "mirror-old"
        existing_mirror.mkdir(parents=True, exist_ok=True)

        commands: list[list[str]] = []

        def fake_run_git(
            args: list[str],
            cwd: Path | None = None,
            timeout: float = 900.0,
        ) -> subprocess.CompletedProcess[str]:
            commands.append(args)
            if args == ["rev-parse", "--is-bare-repository"]:
                return _cp(args, returncode=0, stdout="true\n")
            return _cp(args, returncode=0)

        with patch("gitfleet.sync._run_git", side_effect=fake_run_git):
            stats = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=1,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
            )

        self.assertFalse(stats)
        self.assertEqual(reg.records["1"].last_sync_status, "cloned")
        self.assertEqual(reg.records["2"].last_sync_status, "updated")
        self.assertTrue(any(cmd[:2] == ["clone", "--mirror"] for cmd in commands))
        self.assertIn(["remote", "update", "--prune"], commands)

    def test_repo_filter_syncs_single_repo_without_touching_others(self) -> None:
        reg = HostRegistry(path=self.reg_path, host="github.com", provider="github")
        reg.records["1"] = _make_record("1", "alice/untouched", policy="sync")
        reg.records["2"] = _make_record("2", "alice/target", policy="ignore")

        def fake_run_git(
            args: list[str],
            cwd: Path | None = None,
            timeout: float = 900.0,
        ) -> subprocess.CompletedProcess[str]:
            if args[0] == "clone":
                Path(args[2]).mkdir(parents=True, exist_ok=True)
            return _cp(args, returncode=0)

        with patch("gitfleet.sync._run_git", side_effect=fake_run_git):
            stats = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=1,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
                repo_filter="alice/target",
            )

        self.assertFalse(stats)
        self.assertEqual(reg.records["1"].last_sync_status, "pending")
        self.assertEqual(reg.records["2"].last_sync_status, "cloned")
        self.assertEqual(reg.records["2"].sync_policy, "ignore")

    def test_cli_sync_repo_flag_reports_error_when_missing(self) -> None:
        from gitfleet.cli import main
        from gitfleet.models import RepoMeta

        cfg_path = Path(self._tmp.name) / "config.toml"
        cfg_path.write_text(
            f'target_root = "{self.root_dir.as_posix()}"\n'
            f'registry_dir = "{self.reg_path.parent.as_posix()}"\n\n'
            '[[hosts]]\nhost = "github.com"\n',
            encoding="utf-8",
            newline="\n",
        )

        class _StubProvider:
            def fetch_repos(self) -> list[RepoMeta]:
                return [
                    RepoMeta(
                        remote_id="1",
                        name="existing",
                        full_name="alice/existing",
                        clone_url_ssh="git@github.com:alice/existing.git",
                        clone_url_https="https://github.com/alice/existing.git",
                    )
                ]

        stderr_buf = io.StringIO()
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("gitfleet.providers.create_provider", return_value=_StubProvider()),
            patch("sys.stderr", stderr_buf),
        ):
            code = main(["--config", str(cfg_path), "sync", "--repo", "alice/missing"])

        self.assertEqual(code, 1)
        self.assertIn("alice/missing", stderr_buf.getvalue())

    def test_git_timeout_forwarding_and_timeout_error_message(self) -> None:
        reg = HostRegistry(path=self.reg_path, host="github.com", provider="github")
        reg.records["1"] = _make_record("1", "alice/huge", policy="sync")

        seen_timeouts: list[float | None] = []

        def fake_timeout(
            args: list[str],
            cwd: Path | None = None,
            timeout: float | None = 900.0,
        ) -> subprocess.CompletedProcess[str]:
            seen_timeouts.append(timeout)
            raise subprocess.TimeoutExpired(cmd=["git", *args], timeout=timeout or 0.0)

        stderr_buf = io.StringIO()
        with (
            patch("gitfleet.sync._run_git", side_effect=fake_timeout),
            patch("sys.stderr", stderr_buf),
        ):
            stats = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=1,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
                git_timeout=1200.0,
            )

        self.assertTrue(stats)
        self.assertEqual(seen_timeouts, [1200.0])
        self.assertEqual(reg.records["1"].last_sync_status, "error")
        self.assertIn("git command timed out after 1200s", stderr_buf.getvalue())

        seen_timeouts.clear()
        with patch("gitfleet.sync._run_git", side_effect=fake_timeout):
            sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=1,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
                git_timeout=0.0,
            )
        self.assertEqual(seen_timeouts, [None])

    def test_run_git_sets_stall_detection_env_defaults(self) -> None:
        from gitfleet.sync import _run_git

        captured_envs: list[dict[str, str]] = []

        def fake_subprocess_run(
            *args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            env = kwargs.get("env")
            assert isinstance(env, dict)
            captured_envs.append(env)
            return _cp(["version"])

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("subprocess.run", side_effect=fake_subprocess_run),
        ):
            _run_git(["version"], timeout=45.0)

        self.assertEqual(captured_envs[0]["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(captured_envs[0]["GCM_INTERACTIVE"], "never")
        self.assertEqual(captured_envs[0]["GIT_SSH_COMMAND"], "ssh -o BatchMode=yes")
        self.assertEqual(captured_envs[0]["GIT_HTTP_LOW_SPEED_LIMIT"], "1000")
        self.assertEqual(captured_envs[0]["GIT_HTTP_LOW_SPEED_TIME"], "60")

        with (
            patch.dict(
                "os.environ",
                {
                    "GIT_HTTP_LOW_SPEED_TIME": "180",
                    "GIT_SSH_COMMAND": "ssh -i ~/.ssh/custom_ed25519",
                },
                clear=True,
            ),
            patch("subprocess.run", side_effect=fake_subprocess_run),
        ):
            _run_git(["version"], timeout=None)

        self.assertEqual(captured_envs[1]["GIT_HTTP_LOW_SPEED_TIME"], "180")
        self.assertEqual(captured_envs[1]["GIT_SSH_COMMAND"], "ssh -i ~/.ssh/custom_ed25519")

    def test_cli_sync_timeout_flag_overrides_config(self) -> None:
        from gitfleet.cli import main
        from gitfleet.models import RepoMeta

        cfg_path = Path(self._tmp.name) / "config.toml"
        cfg_path.write_text(
            f'target_root = "{self.root_dir.as_posix()}"\n'
            f'registry_dir = "{self.reg_path.parent.as_posix()}"\n'
            "git_timeout = 900\n\n"
            '[[hosts]]\nhost = "github.com"\n',
            encoding="utf-8",
            newline="\n",
        )

        class _StubProvider:
            def fetch_repos(self) -> list[RepoMeta]:
                return []

        with (
            patch.dict("os.environ", {}, clear=True),
            patch("gitfleet.providers.create_provider", return_value=_StubProvider()),
            patch("gitfleet.sync.sync_host_repos", return_value=HostSyncStats()) as mock_sync,
        ):
            code = main(["--config", str(cfg_path), "sync", "--timeout", "2400"])

        self.assertEqual(code, 0)
        self.assertEqual(mock_sync.call_args.kwargs["git_timeout"], 2400.0)

    def test_cli_sync_json_and_concise_summary_outputs(self) -> None:
        from gitfleet.cli import main
        from gitfleet.models import RepoMeta

        cfg_path = Path(self._tmp.name) / "config.toml"
        cfg_path.write_text(
            f'target_root = "{self.root_dir.as_posix()}"\n'
            f'registry_dir = "{self.reg_path.parent.as_posix()}"\n\n'
            '[[hosts]]\nhost = "github.com"\n',
            encoding="utf-8",
            newline="\n",
        )

        class _StubProvider:
            def fetch_repos(self) -> list[RepoMeta]:
                return [
                    RepoMeta(
                        remote_id="1",
                        name="demo",
                        full_name="alice/demo",
                        clone_url_ssh="git@github.com:alice/demo.git",
                        clone_url_https="https://github.com/alice/demo.git",
                    )
                ]

        def fake_run_git(
            args: list[str],
            cwd: Path | None = None,
            timeout: float | None = 900.0,
        ) -> subprocess.CompletedProcess[str]:
            if args[0] == "clone":
                (Path(args[2]) / ".git").mkdir(parents=True, exist_ok=True)
                return _cp(args, returncode=0)
            if args == ["rev-parse", "HEAD"]:
                return _cp(args, returncode=0, stdout="1111111\n")
            return _cp(args, returncode=0)

        json_out = io.StringIO()
        err_out = io.StringIO()
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("shutil.which", return_value="/usr/bin/git"),
            patch("gitfleet.providers.create_provider", return_value=_StubProvider()),
            patch("gitfleet.sync._run_git", side_effect=fake_run_git),
            patch("sys.stdout", json_out),
            patch("sys.stderr", err_out),
        ):
            code = main(["sync", "-c", str(cfg_path), "--json"])

        self.assertEqual(code, 0)
        self.assertEqual(err_out.getvalue(), "")
        payload = json.loads(json_out.getvalue())
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["totals"]["cloned"], 1)
        self.assertEqual(payload["hosts"][0]["host"], "github.com")
        self.assertEqual(payload["hosts"][0]["changed_repos"], 1)

        # Second run in default human mode emits concise per-host summary line
        human_out = io.StringIO()
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("shutil.which", return_value="/usr/bin/git"),
            patch("gitfleet.providers.create_provider", return_value=_StubProvider()),
            patch("gitfleet.sync._run_git", side_effect=fake_run_git),
            patch("sys.stdout", human_out),
        ):
            code_2 = main(["sync", "-c", str(cfg_path)])

        self.assertEqual(code_2, 0)
        self.assertIn(
            "github.com: 1 ok, 0 updated, 0 cloned, 0 dirty, 0 errors",
            human_out.getvalue(),
        )

    def test_keyboard_interrupt_marks_unfinished_and_saves_registry(self) -> None:
        from gitfleet.cli import main
        from gitfleet.models import RepoMeta

        cfg_path = Path(self._tmp.name) / "config.toml"
        cfg_path.write_text(
            f'target_root = "{self.root_dir.as_posix()}"\n'
            f'registry_dir = "{self.reg_path.parent.as_posix()}"\n\n'
            '[[hosts]]\nhost = "github.com"\n',
            encoding="utf-8",
            newline="\n",
        )

        class _StubProvider:
            def fetch_repos(self) -> list[RepoMeta]:
                return [
                    RepoMeta(
                        remote_id="1",
                        name="first",
                        full_name="alice/first",
                        clone_url_ssh="git@github.com:alice/first.git",
                        clone_url_https="https://github.com/alice/first.git",
                    ),
                    RepoMeta(
                        remote_id="2",
                        name="second",
                        full_name="alice/second",
                        clone_url_ssh="git@github.com:alice/second.git",
                        clone_url_https="https://github.com/alice/second.git",
                    ),
                ]

        def fake_run_git(
            args: list[str],
            cwd: Path | None = None,
            timeout: float | None = 900.0,
        ) -> subprocess.CompletedProcess[str]:
            if args[0] == "clone" and "alice/first" in args[1]:
                Path(args[2]).mkdir(parents=True, exist_ok=True)
                return _cp(args, returncode=0)
            raise KeyboardInterrupt

        stderr_buf = io.StringIO()
        with (
            patch.dict("os.environ", {}, clear=True),
            patch("shutil.which", return_value="/usr/bin/git"),
            patch("gitfleet.providers.create_provider", return_value=_StubProvider()),
            patch("gitfleet.sync._run_git", side_effect=fake_run_git),
            patch("sys.stderr", stderr_buf),
        ):
            code = main(["sync", "-c", str(cfg_path), "--workers", "1"])

        self.assertEqual(code, 130)
        self.assertIn("interrupted: alice/second", stderr_buf.getvalue())

        saved = HostRegistry.load(self.reg_path, self.host_cfg)
        self.assertEqual(saved.records["1"].last_sync_status, "cloned")
        self.assertIsNotNone(saved.records["1"].last_synced_at)
        self.assertEqual(saved.records["2"].last_sync_status, "error")
        self.assertIsNone(saved.records["2"].last_synced_at)

    def test_host_failure_is_isolated_and_summarized_with_nonzero_exit(self) -> None:
        from gitfleet.cli import main
        from gitfleet.models import RepoMeta
        from gitfleet.providers import ProviderError

        cfg_path = Path(self._tmp.name) / "config.toml"
        cfg_path.write_text(
            f'target_root = "{self.root_dir.as_posix()}"\n'
            f'registry_dir = "{self.reg_path.parent.as_posix()}"\n\n'
            '[[hosts]]\nhost = "gitlab.com"\n\n'
            '[[hosts]]\nhost = "github.com"\n',
            encoding="utf-8",
            newline="\n",
        )

        class _BrokenProvider:
            def fetch_repos(self) -> list[RepoMeta]:
                raise ProviderError("invalid authentication token")

        class _HealthyProvider:
            def fetch_repos(self) -> list[RepoMeta]:
                return [
                    RepoMeta(
                        remote_id="42",
                        name="ok-repo",
                        full_name="alice/ok-repo",
                        clone_url_ssh="git@github.com:alice/ok-repo.git",
                        clone_url_https="https://github.com/alice/ok-repo.git",
                    )
                ]

        stderr_buf = io.StringIO()
        with (
            patch.dict("os.environ", {}, clear=True),
            patch(
                "gitfleet.providers.create_provider",
                side_effect=[_BrokenProvider(), _HealthyProvider()],
            ),
            patch("sys.stderr", stderr_buf),
        ):
            code = main(["sync", "-c", str(cfg_path), "--metadata-only"])

        self.assertEqual(code, 1)
        err_out = stderr_buf.getvalue()
        self.assertIn("gitlab.com: ProviderError: invalid authentication token", err_out)
        self.assertIn("Host synchronization failures:", err_out)

        healthy_reg = HostRegistry.load(self.reg_path, self.host_cfg)
        self.assertIn("42", healthy_reg.records)

    def test_cli_sync_aborts_when_process_lock_is_held(self) -> None:
        from gitfleet.cli import ExitCode, main
        from gitfleet.lock import DEFAULT_LOCK_FILENAME, ProcessLock

        cfg_path = Path(self._tmp.name) / "config.toml"
        cfg_path.write_text(
            f'target_root = "{self.root_dir.as_posix()}"\n'
            f'registry_dir = "{self.reg_path.parent.as_posix()}"\n\n'
            '[[hosts]]\nhost = "github.com"\n',
            encoding="utf-8",
            newline="\n",
        )

        stderr_buf = io.StringIO()
        with (
            patch.dict("os.environ", {}, clear=True),
            ProcessLock(self.reg_path.parent / DEFAULT_LOCK_FILENAME),
            patch("sys.stderr", stderr_buf),
        ):
            code = main(["sync", "-c", str(cfg_path)])

        self.assertEqual(code, ExitCode.LOCKED)
        self.assertEqual(code, 3)
        self.assertIn("lock is held by another process", stderr_buf.getvalue())

    def test_missing_git_executable_fails_fast_without_spawning_workers(self) -> None:
        reg = HostRegistry(path=self.reg_path, host="github.com", provider="github")
        reg.records["1"] = _make_record("1", "alice/one", policy="sync")
        reg.records["2"] = _make_record("2", "alice/two", policy="mirror")

        stderr_buf = io.StringIO()
        with (
            patch("shutil.which", return_value=None),
            patch("gitfleet.sync._run_git") as mock_git,
            patch("sys.stderr", stderr_buf),
        ):
            stats = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=4,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
            )

        self.assertTrue(stats)
        mock_git.assert_not_called()
        self.assertEqual(reg.records["1"].last_sync_status, "error")
        self.assertEqual(reg.records["2"].last_sync_status, "error")
        self.assertIn("git executable not found in PATH", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
