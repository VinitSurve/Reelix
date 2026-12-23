"""Unit tests for Google Drive preflight health check and secret-sync recovery script."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from workers.processor.scripts.auth_preflight import (
    format_preflight_markdown,
    main as preflight_main,
    run_preflight,
)
from workers.processor.scripts.refresh_and_update_github_secret import (
    discover_client_secret_file,
    load_oauth_client_config,
)
from workers.processor.src.config import WorkerConfig
from workers.processor.src.storage.drive_client import (
    DriveAuthErrorKind,
    DriveHealthReport,
    GoogleDriveStorageClient,
)


class TestAuthPreflight(unittest.TestCase):

    def test_preflight_mock_mode_skips_live_drive_check(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            summary_file = Path(tmpdir) / "summary.md"
            cfg = WorkerConfig(mock_mode=True)
            report = run_preflight(config=cfg, summary_path=str(summary_file))
            self.assertTrue(report.ok)
            self.assertEqual("mock", report.auth_mode)
            content = summary_file.read_text(encoding="utf-8")
            self.assertIn("Reelix Google Drive Preflight: PASS", content)

    def test_preflight_invalid_grant_reports_testing_expiry_without_leaking_secrets(self):
        secret_token = "1//09_SUPER_SECRET_REFRESH_TOKEN_DO_NOT_LOG"
        secret_client = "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YZ"
        cfg = WorkerConfig(
            gdrive_client_id="692598999383-abc123456789.apps.googleusercontent.com",
            gdrive_client_secret=secret_client,
            gdrive_refresh_token=secret_token,
            gdrive_folder_id="1AbCdEfGhIjKlMnOpQrStUvWxYz",
        )
        fake_report = DriveHealthReport(
            ok=False,
            auth_mode="oauth2",
            error_kind=DriveAuthErrorKind.INVALID_GRANT_EXPIRED_OR_REVOKED,
            message="Google OAuth refresh token has expired or been revoked (invalid_grant).",
            vault_folder_masked="1AbC...WxYz",
            is_retryable=False,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            summary_file = Path(tmpdir) / "summary.md"
            with patch.object(GoogleDriveStorageClient, "verify_auth_and_vault", return_value=fake_report):
                with patch.dict(
                    os.environ,
                    {
                        "GITHUB_STEP_SUMMARY": str(summary_file),
                        "GDRIVE_CLIENT_ID": cfg.gdrive_client_id,
                        "GDRIVE_CLIENT_SECRET": secret_client,
                        "GDRIVE_REFRESH_TOKEN": secret_token,
                        "GDRIVE_FOLDER_ID": cfg.gdrive_folder_id,
                    },
                ):
                    code = preflight_main([])

            self.assertEqual(1, code)
            md = summary_file.read_text(encoding="utf-8")
            self.assertIn("INVALID_GRANT_EXPIRED_OR_REVOKED", md)
            self.assertIn("Testing", md)
            self.assertIn("In production", md)
            self.assertIn("refresh_and_update_github_secret.py", md)
            self.assertNotIn(secret_token, md)
            self.assertNotIn(secret_client, md)
            self.assertNotIn(cfg.gdrive_folder_id, md)

    def test_preflight_transient_network_returns_exit_code_2(self):
        fake_report = DriveHealthReport(
            ok=False,
            auth_mode="oauth2",
            error_kind=DriveAuthErrorKind.TRANSIENT_NETWORK,
            message="Temporary timeout reaching oauth2.googleapis.com",
            is_retryable=True,
        )
        with patch.object(GoogleDriveStorageClient, "verify_auth_and_vault", return_value=fake_report):
            with patch("workers.processor.scripts.auth_preflight.WorkerConfig.from_env", return_value=WorkerConfig()):
                code = preflight_main([])
        self.assertEqual(2, code)

    def test_format_preflight_markdown_success(self):
        report = DriveHealthReport(
            ok=True,
            auth_mode="oauth2",
            message="Authenticated and verified Drive vault access.",
            user_email_masked="vi***@gmail.com",
            vault_folder_masked="1AbC...WxYz",
            vault_name="Reelix_Vault",
            jobs_folder_ok=True,
        )
        md = format_preflight_markdown(report)
        self.assertIn("PASS", md)
        self.assertIn("vi***@gmail.com", md)
        self.assertIn("Reelix_Vault", md)

    def test_load_oauth_client_config_injects_redirect_uris_when_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "client_secret_test.json"
            p.write_text(
                json.dumps(
                    {
                        "installed": {
                            "client_id": "test-client-id.apps.googleusercontent.com",
                            "client_secret": "test-client-secret",
                        }
                    }
                ),
                encoding="utf-8",
            )
            discovered = discover_client_secret_file(str(p))
            self.assertEqual(p.resolve(), discovered)
            cfg, cid, csec = load_oauth_client_config(discovered)
            self.assertEqual("test-client-id.apps.googleusercontent.com", cid)
            self.assertEqual("test-client-secret", csec)
            self.assertEqual(["http://localhost"], cfg["installed"]["redirect_uris"])

    def test_load_oauth_client_config_rejects_android_client_without_secret(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            android_json = Path(tmpdir) / "client_secret_android.json"
            android_json.write_text(
                json.dumps(
                    {
                        "installed": {
                            "client_id": "692598999383-sklgoju.apps.googleusercontent.com",
                            "project_id": "reelix-513417",
                        }
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx:
                load_oauth_client_config(android_json)
            self.assertIn("client_secret", str(ctx.exception))

    def test_discover_client_secret_file_skips_android_client_missing_secret(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "client_secret_1_android.json").write_text(
                json.dumps({"installed": {"client_id": "android-id"}}),
                encoding="utf-8",
            )
            desktop = root / "client_secret_2_desktop.json"
            desktop.write_text(
                json.dumps(
                    {
                        "installed": {
                            "client_id": "desktop-id",
                            "client_secret": "desktop-secret",
                            "redirect_uris": ["http://localhost"],
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch("workers.processor.scripts.refresh_and_update_github_secret._REPO_ROOT", root):
                picked = discover_client_secret_file()
            self.assertEqual(desktop.resolve(), picked)

    def test_register_browser_brave_on_macos(self):
        from workers.processor.scripts.refresh_and_update_github_secret import register_browser

        with patch("sys.platform", "darwin"):
            key = register_browser("Brave Browser")
            self.assertEqual("reelix_selected_browser", key)
            self.assertIsNone(register_browser("default"))


if __name__ == "__main__":
    unittest.main()
