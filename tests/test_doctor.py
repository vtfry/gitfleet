"""Unit tests for gitfleet.doctor diagnostics and report rendering."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from gitfleet.doctor import (
    CheckStatus,
    DoctorCheck,
    DoctorReport,
    render_doctor_report,
    run_doctor,
)
from gitfleet.lock import DEFAULT_LOCK_FILENAME
from gitfleet.models import AppConfig, HostConfig, TransportType


@contextmanager
def _clean_doctor_env(overrides: dict[str, str] | None = None) -> Iterator[None]:
    """Isolate gitfleet/TLS/proxy env vars while preserving OS variables like SYSTEMROOT."""
    keys_to_clear = {
        "TEST_GH_TOKEN",
        "TEST_GL_TOKEN",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "GITEA_TOKEN",
        "FORGEJO_TOKEN",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "GIT_SSH_COMMAND",
    }
    cleaned = {
        k: v
        for k, v in os.environ.items()
        if k not in keys_to_clear and not k.startswith("GITFLEET_")
    }
    if overrides:
        cleaned.update(overrides)
    with patch.dict(os.environ, cleaned, clear=True):
        yield


def _make_config(
    base_dir: Path,
    hosts: list[HostConfig],
    *,
    host_filter: str | None = None,
) -> AppConfig:
    return AppConfig(
        target_root=base_dir / "repos",
        registry_dir=base_dir / "registry",
        hosts=hosts,
        host_filter=host_filter,
        config_path=base_dir / "config.toml",
    )


class DoctorDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_offline_healthy_with_token_and_missing_directories_with_writable_parent(self) -> None:
        cfg = _make_config(
            self.tmp_dir,
            [
                HostConfig(
                    host="github.com",
                    provider="github",
                    transport=TransportType.HTTPS,
                    token_env="TEST_GH_TOKEN",
                )
            ],
        )
        with (
            _clean_doctor_env({"TEST_GH_TOKEN": "ghp_secret_value"}),
            patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
            patch(
                "gitfleet.doctor.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["git", "--version"],
                    returncode=0,
                    stdout="git version 2.47.1\n",
                    stderr="",
                ),
            ),
        ):
            report = run_doctor(cfg, offline=True)

        self.assertTrue(report.healthy)
        self.assertEqual(report.fail_count, 0)
        self.assertEqual(report.warn_count, 0)
        by_name = {item.name: item for item in report.checks}
        self.assertEqual(by_name["python"].status, CheckStatus.OK)
        self.assertEqual(by_name["git"].status, CheckStatus.OK)
        self.assertEqual(by_name["target_root"].status, CheckStatus.OK)
        self.assertEqual(by_name["registry_dir"].status, CheckStatus.OK)
        self.assertEqual(by_name["lock"].status, CheckStatus.OK)
        self.assertEqual(by_name["tls"].status, CheckStatus.OK)
        self.assertEqual(by_name["host:github.com:token"].status, CheckStatus.OK)
        self.assertNotIn("ghp_secret_value", by_name["host:github.com:token"].summary)

    def test_missing_git_old_git_and_python_version_checks(self) -> None:
        cfg = _make_config(
            self.tmp_dir,
            [
                HostConfig(
                    host="github.com",
                    provider="github",
                    transport=TransportType.HTTPS,
                    token_env="TEST_GH_TOKEN",
                    owner="octocat",
                )
            ],
        )
        with (
            _clean_doctor_env(),
            patch("gitfleet.doctor.resolve_git_binary", return_value=None),
            patch("gitfleet.doctor.MIN_PYTHON_VERSION", (99, 0)),
        ):
            report = run_doctor(cfg, offline=True)

        self.assertFalse(report.healthy)
        by_name = {item.name: item for item in report.checks}
        self.assertEqual(by_name["python"].status, CheckStatus.FAIL)
        self.assertEqual(by_name["git"].status, CheckStatus.FAIL)
        self.assertEqual(by_name["host:github.com:token"].status, CheckStatus.WARN)

        with (
            _clean_doctor_env({"TEST_GH_TOKEN": "tok"}),
            patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
            patch(
                "gitfleet.doctor.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["git", "--version"],
                    returncode=0,
                    stdout="git version 2.17.1\n",
                    stderr="",
                ),
            ),
        ):
            old_git_report = run_doctor(cfg, offline=True)

        self.assertTrue(old_git_report.healthy)
        self.assertFalse(
            DoctorReport(
                checks=old_git_report.checks,
                strict=True,
                offline=True,
            ).healthy
        )
        old_by_name = {item.name: item for item in old_git_report.checks}
        self.assertEqual(old_by_name["git"].status, CheckStatus.WARN)

    def test_stale_lock_and_invalid_path_are_detected(self) -> None:
        from gitfleet.lock import ProcessLock

        cfg = _make_config(
            self.tmp_dir,
            [
                HostConfig(
                    host="github.com",
                    provider="github",
                    transport=TransportType.HTTPS,
                    token_env="TEST_GH_TOKEN",
                )
            ],
        )
        cfg.target_root.write_text("not a directory", encoding="utf-8")
        cfg.registry_dir.mkdir(parents=True)
        lock_path = cfg.registry_dir / DEFAULT_LOCK_FILENAME

        # An unlocked empty lockfile left behind after normal ProcessLock release is healthy.
        with ProcessLock(lock_path):
            pass

        with (
            _clean_doctor_env({"TEST_GH_TOKEN": "tok"}),
            patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
            patch(
                "gitfleet.doctor.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["git", "--version"],
                    returncode=0,
                    stdout="git version 2.47.1\n",
                    stderr="",
                ),
            ),
        ):
            unlocked_report = run_doctor(cfg, offline=True)

        unlocked_by_name = {item.name: item for item in unlocked_report.checks}
        self.assertEqual(unlocked_by_name["lock"].status, CheckStatus.OK)

        # An actively held ProcessLock is reported as a warning with holder PID.
        with (
            ProcessLock(lock_path),
            _clean_doctor_env(),
            patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
            patch(
                "gitfleet.doctor.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["git", "--version"],
                    returncode=0,
                    stdout="git version 2.47.1\n",
                    stderr="",
                ),
            ),
        ):
            report = run_doctor(cfg, offline=True)

        self.assertFalse(report.healthy)
        by_name = {item.name: item for item in report.checks}
        self.assertEqual(by_name["target_root"].status, CheckStatus.FAIL)
        self.assertEqual(by_name["lock"].status, CheckStatus.WARN)
        self.assertIn(f"pid={os.getpid()}", by_name["lock"].summary)
        self.assertEqual(by_name["host:github.com:token"].status, CheckStatus.FAIL)

    def test_tls_cert_file_and_proxy_environment_checks(self) -> None:
        cfg = _make_config(
            self.tmp_dir,
            [
                HostConfig(
                    host="github.com",
                    provider="github",
                    transport=TransportType.HTTPS,
                    token_env="TEST_GH_TOKEN",
                )
            ],
        )
        missing_bundle = self.tmp_dir / "missing-ca.pem"
        with (
            _clean_doctor_env(
                {
                    "TEST_GH_TOKEN": "tok",
                    "SSL_CERT_FILE": str(missing_bundle),
                }
            ),
            patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
            patch(
                "gitfleet.doctor.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["git", "--version"],
                    returncode=0,
                    stdout="git version 2.47.1\n",
                    stderr="",
                ),
            ),
        ):
            bad_tls = run_doctor(cfg, offline=True)

        bad_by_name = {item.name: item for item in bad_tls.checks}
        self.assertEqual(bad_by_name["tls"].status, CheckStatus.FAIL)

        existing_bundle = self.tmp_dir / "corp-ca.pem"
        existing_bundle.write_text("dummy", encoding="utf-8")

        class _FakeCtx:
            def cert_store_stats(self) -> dict[str, int]:
                return {"x509_ca": 128}

        with (
            _clean_doctor_env(
                {
                    "TEST_GH_TOKEN": "tok",
                    "SSL_CERT_FILE": str(existing_bundle),
                    "HTTPS_PROXY": "http://proxy.local:3128",
                }
            ),
            patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
            patch("gitfleet.doctor.ssl.create_default_context", return_value=_FakeCtx()),
            patch(
                "gitfleet.doctor.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=["git", "--version"],
                    returncode=0,
                    stdout="git version 2.47.1\n",
                    stderr="",
                ),
            ),
        ):
            warn_tls = run_doctor(cfg, offline=True)

        warn_by_name = {item.name: item for item in warn_tls.checks}
        self.assertEqual(warn_by_name["tls"].status, CheckStatus.WARN)
        self.assertIn("128 CAs", warn_by_name["tls"].summary)
        self.assertEqual(warn_by_name["proxy"].status, CheckStatus.OK)
        self.assertIn("HTTPS_PROXY", warn_by_name["proxy"].summary)

    def test_online_api_and_ssh_checks_and_host_filter(self) -> None:
        cfg = _make_config(
            self.tmp_dir,
            [
                HostConfig(
                    host="github.com",
                    provider="github",
                    transport=TransportType.SSH,
                    token_env="TEST_GH_TOKEN",
                ),
                HostConfig(
                    host="gitlab.com",
                    provider="gitlab",
                    transport=TransportType.HTTPS,
                    token_env="TEST_GL_TOKEN",
                ),
            ],
            host_filter="github.com",
        )

        def _fake_subprocess_run(
            cmd: list[str], **_kwargs: object
        ) -> subprocess.CompletedProcess[str]:
            if cmd[1:] == ["--version"]:
                return subprocess.CompletedProcess(cmd, 0, "git version 2.47.1\n", "")
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                (
                    "Hi octocat! You've successfully authenticated, "
                    "but GitHub does not provide shell access.\n"
                ),
            )

        with (
            _clean_doctor_env({"TEST_GH_TOKEN": "ghp_tok"}),
            patch("gitfleet.doctor.resolve_git_binary", return_value="/usr/bin/git"),
            patch("gitfleet.doctor.shutil.which", return_value="/usr/bin/ssh"),
            patch("gitfleet.doctor.subprocess.run", side_effect=_fake_subprocess_run),
            patch(
                "gitfleet.doctor.fetch_json_object",
                return_value=({"login": "octocat"}, {}),
            ),
        ):
            report = run_doctor(cfg, offline=False)

        self.assertTrue(report.healthy)
        by_name = {item.name: item for item in report.checks}
        self.assertIn("host:github.com:api", by_name)
        self.assertIn(
            "authenticated API reachable as octocat",
            by_name["host:github.com:api"].summary,
        )
        self.assertEqual(by_name["host:github.com:ssh"].status, CheckStatus.OK)
        self.assertNotIn("host:gitlab.com:token", by_name)

    def test_unknown_host_filter_raises_value_error(self) -> None:
        cfg = _make_config(
            self.tmp_dir,
            [HostConfig(host="github.com", provider="github")],
            host_filter="unknown.local",
        )
        with self.assertRaises(ValueError):
            run_doctor(cfg, offline=True)

    def test_render_doctor_report_table_and_json(self) -> None:
        report = DoctorReport(
            checks=(
                DoctorCheck("python", CheckStatus.OK, "Python 3.13.1 (>= 3.13)"),
                DoctorCheck(
                    "lock",
                    CheckStatus.WARN,
                    "lockfile present",
                    hint="Remove stale lockfile.",
                ),
            ),
            strict=True,
            offline=True,
        )
        table_buf = io.StringIO()
        with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
            render_doctor_report(report, output_format="table", exit_code=1, stream=table_buf)
        table_out = table_buf.getvalue()
        self.assertIn("[OK  ] python: Python 3.13.1 (>= 3.13)", table_out)
        self.assertIn("[WARN] lock: lockfile present", table_out)
        self.assertIn("hint: Remove stale lockfile.", table_out)
        self.assertIn("Summary: 1 ok, 1 warn, 0 fail", table_out)

        json_buf = io.StringIO()
        render_doctor_report(report, output_format="json", exit_code=1, stream=json_buf)
        parsed = json.loads(json_buf.getvalue())
        self.assertFalse(parsed["healthy"])
        self.assertEqual(parsed["exit_code"], 1)
        self.assertEqual(parsed["summary"]["warn"], 1)


if __name__ == "__main__":
    unittest.main()
