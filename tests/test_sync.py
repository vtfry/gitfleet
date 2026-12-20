"""Unit tests for the parallel Git synchronization engine."""

from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gitfleet.models import HostConfig, RepoRecord
from gitfleet.registry import HostRegistry
from gitfleet.sync import sync_host_repos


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
            has_errors = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=2,
                dry_run=True,
                include_archived=False,
                include_forks=False,
                verbose=False,
            )

        self.assertFalse(has_errors)
        mock_git.assert_not_called()
        output = buf.getvalue()
        self.assertIn("dry-run sync: alice/app", output)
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
            timeout: float = 300.0,
        ) -> subprocess.CompletedProcess[str]:
            executed_commands.append(args)
            if args[0] == "clone":
                Path(args[2]).mkdir(parents=True, exist_ok=True)
                return _cp(args, returncode=0)
            if args == ["status", "--porcelain"]:
                return _cp(args, returncode=0, stdout=" M README.md\n")
            return _cp(args, returncode=0)

        with patch("gitfleet.sync._run_git", side_effect=fake_run_git):
            has_errors = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=1,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
            )

        self.assertFalse(has_errors)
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
            timeout: float = 300.0,
        ) -> subprocess.CompletedProcess[str]:
            commands.append(args)
            if args == ["rev-parse", "--is-bare-repository"]:
                return _cp(args, returncode=0, stdout="true\n")
            return _cp(args, returncode=0)

        with patch("gitfleet.sync._run_git", side_effect=fake_run_git):
            has_errors = sync_host_repos(
                registry=reg,
                root_dir=self.root_dir,
                host_cfg=self.host_cfg,
                workers=1,
                dry_run=False,
                include_archived=False,
                include_forks=False,
                verbose=False,
            )

        self.assertFalse(has_errors)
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
            timeout: float = 300.0,
        ) -> subprocess.CompletedProcess[str]:
            if args[0] == "clone":
                Path(args[2]).mkdir(parents=True, exist_ok=True)
            return _cp(args, returncode=0)

        with patch("gitfleet.sync._run_git", side_effect=fake_run_git):
            has_errors = sync_host_repos(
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

        self.assertFalse(has_errors)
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
                        clone_url_https="https://github.com",
                    )
                ]

        stderr_buf = io.StringIO()
        with (
            patch("gitfleet.providers.create_provider", return_value=_StubProvider()),
            patch("sys.stderr", stderr_buf),
        ):
            code = main(["--config", str(cfg_path), "sync", "--repo", "alice/missing"])

        self.assertEqual(code, 1)
        self.assertIn("alice/missing", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
