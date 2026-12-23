"""Fast preflight verification for Google Drive OAuth & Reelix_Vault access.

Designed to run BEFORE expensive apt/pip installations in GitHub Actions so
expired/revoked OAuth tokens or mismatched credentials fail fast with clear,
secret-free remediation guidance and write directly to $GITHUB_STEP_SUMMARY.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import List, Optional

# Ensure repo root is on sys.path when executed directly
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from workers.processor.src.config import WorkerConfig  # noqa: E402
from workers.processor.src.storage.drive_client import (  # noqa: E402
    DriveAuthErrorKind,
    DriveHealthReport,
    GoogleDriveStorageClient,
    mask_identifier,
)


def _remediation_steps(report: DriveHealthReport) -> List[str]:
    """Returns actionable, secret-free remediation instructions for failed Drive checks."""
    kind = report.error_kind
    if kind == DriveAuthErrorKind.INVALID_GRANT_EXPIRED_OR_REVOKED:
        return [
            "Open Google Cloud Console -> APIs & Services -> OAuth consent screen for project reelix-513417.",
            "If Publishing status is 'Testing', click 'Publish App' to switch to 'In production' so refresh tokens no longer expire every 7 days.",
            "Run: `.venv/bin/python workers/processor/scripts/refresh_and_update_github_secret.py` to interactively authorize and sync GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN to GitHub Secrets.",
        ]
    if kind == DriveAuthErrorKind.CLIENT_MISMATCH:
        return [
            "Verify GitHub Secrets GDRIVE_CLIENT_ID and GDRIVE_CLIENT_SECRET match the Desktop OAuth client used to mint GDRIVE_REFRESH_TOKEN.",
            "Run: `.venv/bin/python workers/processor/scripts/refresh_and_update_github_secret.py` to overwrite all three OAuth secrets atomically.",
        ]
    if kind == DriveAuthErrorKind.MISSING_CREDENTIALS:
        return [
            "Configure GitHub Actions repository secrets: GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN, and GDRIVE_FOLDER_ID.",
        ]
    if kind in (DriveAuthErrorKind.VAULT_NOT_FOUND, DriveAuthErrorKind.VAULT_ACCESS_DENIED):
        return [
            "Verify GitHub Secret GDRIVE_FOLDER_ID matches the Reelix_Vault folder owned/opened by the authenticated Google account under the Android/worker OAuth project.",
            "Do NOT create a replacement production vault; confirm Android DriveSettings shows the same folder fingerprint.",
        ]
    if kind == DriveAuthErrorKind.INSUFFICIENT_SCOPE:
        return [
            "Re-authorize Google Drive OAuth consent granting `https://www.googleapis.com/auth/drive.file` scope.",
        ]
    if kind == DriveAuthErrorKind.TRANSIENT_NETWORK:
        return [
            "Transient network/5xx error reaching Google OAuth or Drive API. Safe to retry this workflow run.",
        ]
    return [
        "Verify GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN, and GDRIVE_FOLDER_ID in GitHub Actions secrets.",
    ]


def format_preflight_markdown(report: DriveHealthReport) -> str:
    """Formats a secret-free Markdown report suitable for $GITHUB_STEP_SUMMARY."""
    status_badge = "PASS" if report.ok else "FAIL"
    lines = [
        f"### Reelix Google Drive Preflight: {status_badge}",
        "",
        f"- **Auth Mode:** `{report.auth_mode}`",
        f"- **Account:** `{report.user_email_masked or '<unavailable>'}`",
        f"- **Vault ID (masked):** `{report.vault_folder_masked or '<not set>'}`",
    ]
    if report.vault_name:
        lines.append(f"- **Vault Name:** `{report.vault_name}`")
    if report.ok:
        lines.append(f"- **Jobs Subfolder Accessible:** `{report.jobs_folder_ok}`")
        lines.append(f"- **Status:** {report.message}")
    else:
        err_label = report.error_kind.value if report.error_kind else "UNKNOWN"
        lines.append(f"- **Error Classification:** `{err_label}`")
        lines.append(f"- **Retryable:** `{report.is_retryable}`")
        lines.append(f"- **Details:** {report.message}")
        lines.append("")
        lines.append("#### Recommended Recovery Steps")
        for idx, step in enumerate(_remediation_steps(report), start=1):
            lines.append(f"{idx}. {step}")
    return "\n".join(lines) + "\n"


def _write_step_summary(markdown: str, summary_path: Optional[str]) -> None:
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(markdown)
            fh.write("\n")
    except OSError:
        pass


def run_preflight(
    config: Optional[WorkerConfig] = None,
    summary_path: Optional[str] = None,
    verify_jobs_access: bool = True,
) -> DriveHealthReport:
    """Runs read-only Drive OAuth and Vault preflight checks."""
    cfg = config or WorkerConfig.from_env()
    if cfg.mock_mode:
        report = DriveHealthReport(
            ok=True,
            auth_mode="mock",
            message="REELIX_MOCK_MODE enabled; live Google Drive preflight skipped.",
            vault_folder_masked=mask_identifier(cfg.gdrive_folder_id),
            jobs_folder_ok=True,
        )
    else:
        client = GoogleDriveStorageClient(cfg)
        report = client.verify_auth_and_vault(verify_jobs_access=verify_jobs_access)

    markdown = format_preflight_markdown(report)
    print(markdown)
    target_summary = summary_path if summary_path is not None else os.getenv("GITHUB_STEP_SUMMARY")
    _write_step_summary(markdown, target_summary)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify Google Drive OAuth and Reelix_Vault access")
    parser.add_argument(
        "--skip-jobs-check",
        action="store_true",
        help="Only verify OAuth token and Vault folder metadata without listing jobs/",
    )
    args = parser.parse_args(argv)
    report = run_preflight(verify_jobs_access=not args.skip_jobs_check)
    if report.ok:
        return 0
    return 2 if report.is_retryable else 1


if __name__ == "__main__":
    sys.exit(main())
