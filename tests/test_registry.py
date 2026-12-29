"""Unit tests for the atomic per-host JSON state registry."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gitfleet.models import HostConfig, RepoMeta
from gitfleet.registry import (
    HostRegistry,
    RegistryError,
    load_all_registries,
    render_repo_list,
    render_status_summary,
    set_repo_policy,
)


def _make_meta(
    remote_id: str,
    name: str,
    full_name: str,
    private: bool = False,
    archived: bool = False,
) -> RepoMeta:
    return RepoMeta(
        remote_id=remote_id,
        name=name,
        full_name=full_name,
        clone_url_ssh=f"git@github.com:{full_name}.git",
        clone_url_https=f"https://github.com/{full_name}.git",
        private=private,
        archived=archived,
        fork=False,
        disabled=False,
        default_branch="main",
        topics=("python", "cli"),
        pushed_at="2026-12-18T10:00:00Z",
    )


class HostRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.reg_dir = Path(self._tmp.name)
        self.host_cfg = HostConfig(host="github.com", provider="github")
        self.reg_path = self.reg_dir / "github.com.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_merge_preserves_local_path_and_policy_on_rename(self) -> None:
        reg = HostRegistry.load(self.reg_path, self.host_cfg)
        repo_v1 = _make_meta("101", "old-name", "alice/old-name")
        repo_keep = _make_meta("102", "utils", "alice/utils", private=True)
        reg.merge_remote([repo_v1, repo_keep])
        reg.records["101"].sync_policy = "mirror"
        reg.records["101"].last_sync_status = "cloned"
        reg.save()

        # Reload and simulate rename of 101 + removal of 102 upstream
        reloaded = HostRegistry.load(self.reg_path, self.host_cfg)
        repo_v2 = _make_meta("101", "new-name", "alice/new-name")
        reloaded.merge_remote([repo_v2])
        reloaded.save()

        final_reg = HostRegistry.load(self.reg_path, self.host_cfg)
        rec_101 = final_reg.records["101"]
        self.assertEqual(rec_101.name, "new-name")
        self.assertEqual(rec_101.full_name, "alice/new-name")
        self.assertEqual(rec_101.local_path, "github.com/alice/old-name")
        self.assertEqual(rec_101.sync_policy, "mirror")
        self.assertEqual(rec_101.last_sync_status, "cloned")
        self.assertFalse(rec_101.removed_upstream)

        rec_102 = final_reg.records["102"]
        self.assertTrue(rec_102.removed_upstream)

    def test_set_repo_policy_updates_and_saves(self) -> None:
        reg = HostRegistry.load(self.reg_path, self.host_cfg)
        reg.merge_remote([_make_meta("201", "demo", "alice/demo")])
        reg.save()

        updated = set_repo_policy(
            registry_dir=self.reg_dir,
            target="alice/demo",
            policy="ignore",
            host_filter="github.com",
        )
        self.assertTrue(updated)

        reloaded = HostRegistry.load(self.reg_path, self.host_cfg)
        self.assertEqual(reloaded.records["201"].sync_policy, "ignore")

        missing = set_repo_policy(
            registry_dir=self.reg_dir,
            target="alice/unknown",
            policy="sync",
            host_filter=None,
        )
        self.assertFalse(missing)

    def test_set_repo_policy_rejects_invalid_policy(self) -> None:
        with self.assertRaises(RegistryError):
            set_repo_policy(
                registry_dir=self.reg_dir,
                target="alice/demo",
                policy="delete",
                host_filter=None,
            )

    def test_render_list_and_status_outputs(self) -> None:
        reg = HostRegistry.load(self.reg_path, self.host_cfg)
        reg.merge_remote(
            [
                _make_meta("301", "pub", "alice/pub", private=False, archived=False),
                _make_meta("302", "priv", "alice/priv", private=True, archived=True),
            ]
        )
        reg.save()

        loaded = load_all_registries(self.reg_dir, host_filter=None)
        self.assertEqual(len(loaded), 1)

        buf_json = io.StringIO()
        with patch("sys.stdout", buf_json):
            render_repo_list(
                registries=loaded,
                visibility="private",
                archived="include",
                policy="all",
                output_format="json",
            )
        parsed = json.loads(buf_json.getvalue())
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["remote_id"], "302")

        buf_status = io.StringIO()
        with patch("sys.stdout", buf_status):
            render_status_summary(loaded)
        status_text = buf_status.getvalue()
        self.assertIn("github.com", status_text)
        self.assertIn("PENDING", status_text)
        self.assertIn("TOTAL", status_text)

        buf_status_json = io.StringIO()
        with patch("sys.stdout", buf_status_json):
            render_status_summary(loaded, output_format="json")
        status_payload = json.loads(buf_status_json.getvalue())
        self.assertEqual(len(status_payload["hosts"]), 1)
        self.assertEqual(status_payload["hosts"][0]["host"], "github.com")
        self.assertEqual(status_payload["hosts"][0]["total"], 2)
        self.assertEqual(status_payload["hosts"][0]["pending"], 2)
        self.assertEqual(status_payload["totals"]["total"], 2)
        self.assertEqual(status_payload["totals"]["archived"], 1)

    def test_render_repo_list_filters_by_status_and_archived(self) -> None:
        reg = HostRegistry.load(self.reg_path, self.host_cfg)
        reg.merge_remote(
            [
                _make_meta("401", "ok-repo", "alice/ok-repo", archived=False),
                _make_meta("402", "err-repo", "alice/err-repo", archived=True),
                _make_meta("403", "pend-repo", "alice/pend-repo", archived=False),
            ]
        )
        reg.records["401"].last_sync_status = "cloned"
        reg.records["402"].last_sync_status = "error"
        reg.save()

        loaded = load_all_registries(self.reg_dir, host_filter=None)

        buf_err = io.StringIO()
        with patch("sys.stdout", buf_err):
            render_repo_list(
                registries=loaded,
                visibility="all",
                archived="yes",
                policy="all",
                status="error",
                output_format="json",
            )
        err_items = json.loads(buf_err.getvalue())
        self.assertEqual([item["full_name"] for item in err_items], ["alice/err-repo"])

        buf_pend = io.StringIO()
        with patch("sys.stdout", buf_pend):
            render_repo_list(
                registries=loaded,
                visibility="all",
                archived="no",
                policy="all",
                status="pending",
                output_format="table",
            )
        pend_table = buf_pend.getvalue()
        self.assertIn("alice/pend-repo", pend_table)
        self.assertNotIn("alice/ok-repo", pend_table)

    def test_render_repo_list_pipe_formats_names_and_paths(self) -> None:
        reg = HostRegistry.load(self.reg_path, self.host_cfg)
        reg.merge_remote(
            [
                _make_meta("501", "beta", "alice/beta"),
                _make_meta("502", "alpha", "alice/alpha"),
            ]
        )
        reg.save()

        loaded = load_all_registries(self.reg_dir, host_filter=None)
        target_root = self.reg_dir / "repos"

        buf_names = io.StringIO()
        with patch("sys.stdout", buf_names):
            render_repo_list(
                registries=loaded,
                visibility="all",
                archived="all",
                policy="all",
                output_format="names",
                target_root=target_root,
            )
        self.assertEqual(buf_names.getvalue().splitlines(), ["alice/alpha", "alice/beta"])

        buf_paths = io.StringIO()
        with patch("sys.stdout", buf_paths):
            render_repo_list(
                registries=loaded,
                visibility="all",
                archived="all",
                policy="all",
                output_format="paths",
                target_root=target_root,
            )
        expected_paths = [
            str((target_root / "github.com" / "alice" / "alpha").resolve()),
            str((target_root / "github.com" / "alice" / "beta").resolve()),
        ]
        self.assertEqual(buf_paths.getvalue().splitlines(), expected_paths)

        # Empty match in pipe-friendly formats must produce empty stdout
        for fmt in ("names", "paths"):
            buf_empty = io.StringIO()
            with patch("sys.stdout", buf_empty):
                render_repo_list(
                    registries=loaded,
                    visibility="private",
                    archived="all",
                    policy="all",
                    output_format=fmt,
                    target_root=target_root,
                )
            self.assertEqual(buf_empty.getvalue(), "")

    def test_save_wraps_mkdir_os_error_into_registry_error(self) -> None:
        blocking_file = self.reg_dir / "not-a-dir"
        blocking_file.write_text("occupied", encoding="utf-8")

        reg = HostRegistry(
            path=blocking_file / "github.com.json",
            host="github.com",
            provider="github",
        )
        with self.assertRaises(RegistryError) as ctx:
            reg.save()
        self.assertIn("Failed to atomically save registry", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
