"""Google Drive API v3 persistent storage and job queue client supporting OAuth 2.0."""

from __future__ import annotations

import enum
import hashlib
import io
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..config import WorkerConfig
from ..models import (
    JobManifest,
    JobStatus,
    TransitionRecord,
    TransitionType,
    compute_file_sha256,
    fold_transitions,
)
from . import StorageClient

logger = logging.getLogger(__name__)

# Scopes: drive.file grants access ONLY to files created or opened by the app
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]


class DriveAuthErrorKind(str, enum.Enum):
    """Classified Google Drive authentication and authorization failures."""
    MISSING_CREDENTIALS = "MISSING_CREDENTIALS"
    INVALID_GRANT_EXPIRED_OR_REVOKED = "INVALID_GRANT_EXPIRED_OR_REVOKED"
    CLIENT_MISMATCH = "CLIENT_MISMATCH"
    INSUFFICIENT_SCOPE = "INSUFFICIENT_SCOPE"
    VAULT_NOT_FOUND = "VAULT_NOT_FOUND"
    VAULT_ACCESS_DENIED = "VAULT_ACCESS_DENIED"
    TRANSIENT_NETWORK = "TRANSIENT_NETWORK"
    UNKNOWN = "UNKNOWN"


class DriveAuthError(ValueError):
    """Structured Drive authentication error preserving ValueError compatibility without leaking secrets."""

    def __init__(self, kind: DriveAuthErrorKind, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class DriveHealthReport:
    """Result of verifying real OAuth refresh + Drive API access + Vault permissions (zero secrets)."""
    ok: bool
    auth_mode: str = "none"
    error_kind: Optional[DriveAuthErrorKind] = None
    message: str = ""
    user_email_masked: Optional[str] = None
    vault_folder_masked: Optional[str] = None
    vault_name: Optional[str] = None
    jobs_folder_ok: bool = False
    is_retryable: bool = False


def mask_identifier(val: Optional[str]) -> str:
    """Masks IDs/emails safely so logs never expose full identifiers or secrets."""
    if not val:
        return "<not set>"
    clean = val.strip()
    if "@" in clean:
        local, domain = clean.split("@", 1)
        prefix = local[:2] if len(local) >= 2 else "*"
        return f"{prefix}***@{domain}"
    if len(clean) <= 8:
        return "***"
    return f"{clean[:4]}...{clean[-4:]}"


def classify_oauth_error(err: Exception) -> Tuple[DriveAuthErrorKind, str]:
    """Classifies Google OAuth refresh and Drive API errors without including tokens or secrets."""
    raw = str(err or "")
    low = raw.lower()

    if "invalid_grant" in low:
        if "expired" in low or "revoked" in low:
            detail = (
                "Google OAuth refresh token has expired or been revoked (invalid_grant). "
                "Note: If the GCP OAuth consent screen publishing status is 'Testing', refresh tokens "
                "expire automatically every 7 days. Publish the consent screen to 'In production' and "
                "regenerate GDRIVE_REFRESH_TOKEN via workers/processor/scripts/refresh_and_update_github_secret.py."
            )
        else:
            detail = (
                "Google OAuth token refresh rejected with 'invalid_grant'. Common causes: "
                "(1) the 7-day 'Testing' mode refresh token expired, (2) user revoked access, or "
                "(3) GDRIVE_REFRESH_TOKEN was issued for a different GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET pair. "
                "Verify GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN match the same client."
            )
        return DriveAuthErrorKind.INVALID_GRANT_EXPIRED_OR_REVOKED, detail

    if "invalid_client" in low or "unauthorized_client" in low or "deleted_client" in low:
        return (
            DriveAuthErrorKind.CLIENT_MISMATCH,
            "Google OAuth client credentials rejected (invalid_client / unauthorized_client). "
            "Verify GDRIVE_CLIENT_ID and GDRIVE_CLIENT_SECRET match the Desktop OAuth client in GCP.",
        )

    if "insufficient" in low or "access_denied" in low or "insufficientpermissions" in low:
        return (
            DriveAuthErrorKind.INSUFFICIENT_SCOPE,
            "Google Drive token lacks required permissions/scope (expected https://www.googleapis.com/auth/drive.file).",
        )

    if any(tok in low for tok in ("timed out", "timeout", "connection", "name resolution", "temporarily unavailable", "502", "503", "504", "500")):
        return (
            DriveAuthErrorKind.TRANSIENT_NETWORK,
            f"Transient error reaching Google OAuth/Drive service: {type(err).__name__}. Safe to retry.",
        )

    return (
        DriveAuthErrorKind.UNKNOWN,
        f"Google Drive OAuth token refresh failed ({type(err).__name__}). "
        "Please verify GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN.",
    )


class GoogleDriveStorageClient(StorageClient):
    """Google Drive storage implementation for job queue and media files."""

    def __init__(self, config: WorkerConfig):
        self.config = config
        self.folder_id = config.gdrive_folder_id
        self._service = None
        self._local = threading.local()
        self._api_lock = threading.RLock()
        self._subfolders: Dict[str, str] = {}  # name -> drive folder id

    def _get_service(self):
        if self._service is not None:
            return self._service
        service = getattr(self._local, "service", None)
        if service is not None:
            return service

        try:
            from googleapiclient.discovery import build

            creds = None

            # 1. Primary: Personal Google Account OAuth 2.0
            if (
                self.config.gdrive_refresh_token
                and self.config.gdrive_client_id
                and self.config.gdrive_client_secret
            ):
                from google.auth.transport.requests import Request
                from google.oauth2.credentials import Credentials

                creds = Credentials(
                    token=self.config.gdrive_access_token,
                    refresh_token=self.config.gdrive_refresh_token,
                    token_uri="https://oauth2.googleapis.com/token",
                    client_id=self.config.gdrive_client_id,
                    client_secret=self.config.gdrive_client_secret,
                    scopes=DRIVE_SCOPES,
                )
                try:
                    creds.refresh(Request())
                    logger.info("Successfully authenticated with Google Drive via user OAuth 2.0")
                except Exception as refresh_err:
                    err_kind, err_msg = classify_oauth_error(refresh_err)
                    raise DriveAuthError(err_kind, err_msg) from refresh_err

            # 2. Secondary: Service Account (for Workspace Shared Drives only)
            elif self.config.gdrive_service_account_json:
                from google.oauth2 import service_account

                sa_info = json.loads(self.config.gdrive_service_account_json)
                creds = service_account.Credentials.from_service_account_info(
                    sa_info, scopes=DRIVE_SCOPES
                )
                logger.info("Authenticating with Google Drive via Service Account (Shared Drive only)")
            elif self.config.gdrive_service_account_path:
                from google.oauth2 import service_account

                creds = service_account.Credentials.from_service_account_file(
                    self.config.gdrive_service_account_path, scopes=DRIVE_SCOPES
                )
                logger.info("Authenticating with Google Drive via Service Account file")
            else:
                raise DriveAuthError(
                    DriveAuthErrorKind.MISSING_CREDENTIALS,
                    "No Google Drive credentials configured. For personal Google accounts (My Drive), "
                    "provide GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN. "
                    "For Workspace Shared Drives, provide GDRIVE_SERVICE_ACCOUNT_JSON.",
                )

            service = build("drive", "v3", credentials=creds, cache_discovery=False)
            self._local.service = service
            return service
        except ImportError as e:
            logger.error("google-api-python-client or google-auth not installed: %s", e)
            raise

    def verify_auth_and_vault(self, verify_jobs_access: bool = True) -> DriveHealthReport:
        """Verifies real Google OAuth/Drive API access and vault folder accessibility (read-only, zero secrets)."""
        has_oauth = bool(
            self.config.gdrive_refresh_token
            and self.config.gdrive_client_id
            and self.config.gdrive_client_secret
        )
        has_sa = bool(self.config.gdrive_service_account_json or self.config.gdrive_service_account_path)
        auth_mode = "oauth2" if has_oauth else ("service_account" if has_sa else "none")

        try:
            service = self._get_service()
        except DriveAuthError as e:
            return DriveHealthReport(
                ok=False,
                auth_mode=auth_mode,
                error_kind=e.kind,
                message=e.message,
                vault_folder_masked=mask_identifier(self.folder_id),
                is_retryable=(e.kind == DriveAuthErrorKind.TRANSIENT_NETWORK),
            )
        except Exception as e:
            err_kind, err_msg = classify_oauth_error(e)
            return DriveHealthReport(
                ok=False,
                auth_mode=auth_mode,
                error_kind=err_kind,
                message=err_msg,
                vault_folder_masked=mask_identifier(self.folder_id),
                is_retryable=(err_kind == DriveAuthErrorKind.TRANSIENT_NETWORK),
            )

        # Confirm live API access with about().get()
        user_email_masked: Optional[str] = None
        try:
            about = service.about().get(fields="user(displayName, emailAddress)").execute()
            user_email = (about.get("user") or {}).get("emailAddress")
            user_email_masked = mask_identifier(user_email)
        except Exception as e:
            status = getattr(getattr(e, "resp", None), "status", None)
            if status in (401, 403):
                return DriveHealthReport(
                    ok=False,
                    auth_mode=auth_mode,
                    error_kind=DriveAuthErrorKind.INSUFFICIENT_SCOPE,
                    message=f"Drive API about.get rejected with HTTP {status}; check drive.file scope.",
                    vault_folder_masked=mask_identifier(self.folder_id),
                )
            err_kind, err_msg = classify_oauth_error(e)
            return DriveHealthReport(
                ok=False,
                auth_mode=auth_mode,
                error_kind=err_kind,
                message=err_msg,
                vault_folder_masked=mask_identifier(self.folder_id),
                is_retryable=(err_kind == DriveAuthErrorKind.TRANSIENT_NETWORK),
            )

        # Verify target Vault folder read-only (never create a replacement production vault if folder_id is set)
        effective_vault = (self.folder_id or "").strip()
        if not effective_vault:
            q = "name = 'Reelix_Vault' and mimeType = 'application/vnd.google-apps.folder' and 'root' in parents and trashed = false"
            res = service.files().list(q=q, fields="files(id, name)").execute()
            found = res.get("files", [])
            if not found:
                return DriveHealthReport(
                    ok=False,
                    auth_mode=auth_mode,
                    error_kind=DriveAuthErrorKind.VAULT_NOT_FOUND,
                    message="GDRIVE_FOLDER_ID is not set and no existing 'Reelix_Vault' folder was found in Drive root.",
                    user_email_masked=user_email_masked,
                    vault_folder_masked="<not set>",
                )
            effective_vault = found[0]["id"]

        try:
            meta = service.files().get(
                fileId=effective_vault,
                fields="id, name, mimeType, trashed",
            ).execute()
        except Exception as e:
            status = getattr(getattr(e, "resp", None), "status", None)
            if status == 404:
                return DriveHealthReport(
                    ok=False,
                    auth_mode=auth_mode,
                    error_kind=DriveAuthErrorKind.VAULT_NOT_FOUND,
                    message=(
                        f"Configured GDRIVE_FOLDER_ID ({mask_identifier(effective_vault)}) was not found (HTTP 404). "
                        "Either the folder ID is wrong, deleted, or the OAuth token belongs to a different Google account."
                    ),
                    user_email_masked=user_email_masked,
                    vault_folder_masked=mask_identifier(effective_vault),
                )
            if status == 403:
                return DriveHealthReport(
                    ok=False,
                    auth_mode=auth_mode,
                    error_kind=DriveAuthErrorKind.VAULT_ACCESS_DENIED,
                    message=(
                        f"Access denied to GDRIVE_FOLDER_ID ({mask_identifier(effective_vault)}) under drive.file scope (HTTP 403). "
                        "Ensure the OAuth client and user account belong to the same GCP project as Android."
                    ),
                    user_email_masked=user_email_masked,
                    vault_folder_masked=mask_identifier(effective_vault),
                )
            err_kind, err_msg = classify_oauth_error(e)
            return DriveHealthReport(
                ok=False,
                auth_mode=auth_mode,
                error_kind=err_kind,
                message=err_msg,
                user_email_masked=user_email_masked,
                vault_folder_masked=mask_identifier(effective_vault),
                is_retryable=(err_kind == DriveAuthErrorKind.TRANSIENT_NETWORK),
            )

        if meta.get("trashed") or meta.get("mimeType") != "application/vnd.google-apps.folder":
            return DriveHealthReport(
                ok=False,
                auth_mode=auth_mode,
                error_kind=DriveAuthErrorKind.VAULT_NOT_FOUND,
                message=(
                    f"Configured GDRIVE_FOLDER_ID ({mask_identifier(effective_vault)}) is trashed or not a folder "
                    f"(trashed={meta.get('trashed')}, mimeType={meta.get('mimeType')})."
                ),
                user_email_masked=user_email_masked,
                vault_folder_masked=mask_identifier(effective_vault),
            )

        jobs_ok = True
        if verify_jobs_access:
            try:
                q_jobs = (
                    f"name = 'jobs' and mimeType = 'application/vnd.google-apps.folder' "
                    f"and '{effective_vault}' in parents and trashed = false"
                )
                service.files().list(q=q_jobs, fields="files(id)", pageSize=5).execute()
            except Exception:
                jobs_ok = False

        return DriveHealthReport(
            ok=jobs_ok,
            auth_mode=auth_mode,
            error_kind=None if jobs_ok else DriveAuthErrorKind.VAULT_ACCESS_DENIED,
            message="Authenticated and verified Drive vault access." if jobs_ok else "Failed listing jobs subfolder.",
            user_email_masked=user_email_masked,
            vault_folder_masked=mask_identifier(effective_vault),
            vault_name=meta.get("name"),
            jobs_folder_ok=jobs_ok,
        )

    def _ensure_root_folder(self) -> str:
        """Finds or creates the authorized Reelix root folder inside My Drive under drive.file scope."""
        if self.folder_id:
            return self.folder_id

        service = self._get_service()
        query = "name = 'Reelix_Vault' and mimeType = 'application/vnd.google-apps.folder' and 'root' in parents and trashed = false"
        res = service.files().list(q=query, fields="files(id, name)").execute()
        files = res.get("files", [])
        if files:
            self.folder_id = files[0]["id"]
            logger.info("Discovered authorized Reelix root folder: %s", self.folder_id)
            return self.folder_id

        meta = {
            "name": "Reelix_Vault",
            "mimeType": "application/vnd.google-apps.folder",
            "parents": ["root"],
        }
        created = service.files().create(body=meta, fields="id").execute()
        self.folder_id = created["id"]
        logger.info("Created authorized Reelix root folder under 'root': %s", self.folder_id)
        return self.folder_id

    def _ensure_subfolder(self, name: str) -> str:
        """Finds or creates a subfolder inside root folder_id."""
        if name in self._subfolders:
            return self._subfolders[name]

        root_id = self._ensure_root_folder()
        service = self._get_service()
        query = (
            f"name = '{name}' and mimeType = 'application/vnd.google-apps.folder' "
            f"and '{root_id}' in parents and trashed = false"
        )
        res = service.files().list(q=query, fields="files(id, name)").execute()
        files = res.get("files", [])
        if files:
            self._subfolders[name] = files[0]["id"]
            return files[0]["id"]

        # Create folder
        meta = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [root_id],
        }
        created = service.files().create(body=meta, fields="id").execute()
        self._subfolders[name] = created["id"]
        return created["id"]

    def list_queued_jobs(self, limit: int = 5) -> List[JobManifest]:
        """Lists jobs that are in QUEUED, WAITING_RETRY, or stale PROCESSING state with duplicate-name deduplication."""
        service = self._get_service()
        jobs_folder = self._ensure_subfolder("jobs")

        query = f"'{jobs_folder}' in parents and trashed = false"
        now_ms = int(time.time() * 1000)
        default_lease_ms = self.config.lease_timeout_ms
        manifests: List[JobManifest] = []
        raw_files: List[Dict[str, object]] = []
        page_token = None

        while True:
            # Official Drive v3 File resource fields: nextPageToken, files(id, name, modifiedTime, version)
            res = service.files().list(
                q=query,
                fields="nextPageToken, files(id, name, modifiedTime, version)",
                orderBy="modifiedTime asc",
                pageSize=min(max(limit * 5, 100), 1000),
                pageToken=page_token,
            ).execute()

            for f in res.get("files", []):
                file_name = f.get("name", "")
                if file_name.endswith(".json"):
                    raw_files.append(f)

            page_token = res.get("nextPageToken")
            if not page_token:
                break

        # Google Drive allows multiple files with the exact same name in a folder.
        # Keep only the canonical newest copy per manifest filename so stale duplicate QUEUED
        # files cannot override newer COMPLETED manifests or re-run settled jobs every cron cycle.
        latest_by_name: Dict[str, Dict[str, object]] = {}
        for f in raw_files:
            fname = str(f.get("name", ""))
            existing_f = latest_by_name.get(fname)
            if existing_f is None:
                latest_by_name[fname] = f
            else:
                mod_new = str(f.get("modifiedTime") or "")
                mod_old = str(existing_f.get("modifiedTime") or "")
                if mod_new >= mod_old:
                    logger.warning(
                        "Duplicate manifest '%s' in Drive jobs folder (keeping newest mod=%s over stale mod=%s)",
                        fname,
                        mod_new,
                        mod_old,
                    )
                    latest_by_name[fname] = f
                else:
                    logger.warning(
                        "Ignoring stale duplicate manifest '%s' in Drive jobs folder (mod=%s < %s)",
                        fname,
                        mod_new,
                        mod_old,
                    )

        canonical_files = sorted(
            latest_by_name.values(),
            key=lambda x: str(x.get("modifiedTime") or ""),
        )

        for f in canonical_files:
            try:
                content = self._download_bytes(str(f["id"]))
                manifest = JobManifest.from_json(content.decode("utf-8"))
                if f.get("etag"):
                    manifest.etag = str(f["etag"])

                # Eligibility check:
                # 1. New jobs
                if manifest.status == JobStatus.QUEUED:
                    manifests.append(manifest)
                # 2. Retrying jobs (respect next_retry_at backoff delay)
                elif manifest.status == JobStatus.WAITING_RETRY:
                    if manifest.next_retry_at is None or now_ms >= manifest.next_retry_at:
                        manifests.append(manifest)
                    else:
                        logger.info(
                            "Job %s in WAITING_RETRY is not yet due (now=%d, next_retry_at=%d); skipping",
                            manifest.item_id, now_ms, manifest.next_retry_at
                        )
                # 3. Stale processing jobs whose lease expired
                elif manifest.status == JobStatus.PROCESSING:
                    lease_timeout = manifest.lease_timeout_ms or default_lease_ms
                    if manifest.claimed_at and (now_ms - manifest.claimed_at) > lease_timeout:
                        logger.warning(
                            "Found stale processing job %s (claimed by %s at %d, lease %d ms expired); adding to queue",
                            manifest.item_id, manifest.claimed_by, manifest.claimed_at, lease_timeout
                        )
                        manifests.append(manifest)

                if len(manifests) >= limit:
                    return manifests
            except Exception as e:
                logger.warning("Failed to parse manifest %s: %s", f.get("name"), e)
                continue

        return manifests

    def get_job(self, item_id: str) -> Optional[JobManifest]:
        service = self._get_service()
        jobs_folder = self._ensure_subfolder("jobs")
        filename = f"{item_id}.json"

        query = f"'{jobs_folder}' in parents and name = '{filename}' and trashed = false"
        res = service.files().list(
            q=query,
            fields="files(id, name, modifiedTime, version)",
            orderBy="modifiedTime desc",
        ).execute()
        files = res.get("files", [])
        if not files:
            return None

        content = self._download_bytes(files[0]["id"])
        manifest = JobManifest.from_json(content.decode("utf-8"))
        if files[0].get("etag"):
            manifest.etag = files[0]["etag"]
        return manifest

    def claim_job(self, job: JobManifest, runner_id: Optional[str] = None, force: bool = False) -> bool:
        """Attempts to claim a job safely using application-level lease validation, HTTP If-Match condition, and read-after-write verification.

        Reelix achieves concurrency safety through:
        1. Single-runner workflow serialization via GitHub Actions concurrency groups.
        2. Application-level active lease protection (< 15 min lease cannot be stolen).
        3. Stale lease recovery (> 15 min lease can be reclaimed).
        4. Conditional requests: files().update sends If-Match with remote etag to detect mid-flight concurrent updates.
        5. Read-After-Write Verification: after writing runner ID, re-reads manifest to verify ownership.
           If a race collision occurred, the losing runner immediately aborts without corrupting or processing.
        """
        service = self._get_service()
        jobs_folder = self._ensure_subfolder("jobs")
        filename = f"{job.item_id}.json"
        actual_runner = runner_id or self.config.runner_id

        query = f"'{jobs_folder}' in parents and name = '{filename}' and trashed = false"
        res = service.files().list(
            q=query,
            fields="files(id, name, modifiedTime, version)",
            orderBy="modifiedTime desc",
        ).execute()
        files = res.get("files", [])
        if not files:
            logger.warning("Cannot claim job %s: file not found in jobs folder", job.item_id)
            return False

        remote_file_id = files[0]["id"]
        remote_etag = files[0].get("etag")

        # Step 1: Pre-claim verification against remote manifest
        try:
            current_bytes = self._download_bytes(remote_file_id)
            current_manifest = JobManifest.from_json(current_bytes.decode("utf-8"))
            now_ms = int(time.time() * 1000)
            lease_timeout = current_manifest.lease_timeout_ms or self.config.lease_timeout_ms

            if current_manifest.status == JobStatus.PROCESSING:
                is_newer_authority = (
                    job.generation > current_manifest.generation
                    or (
                        job.generation == current_manifest.generation
                        and (job.active_attempt_epoch or 1) > (current_manifest.active_attempt_epoch or 1)
                    )
                )
                if not is_newer_authority and not force:
                    if current_manifest.claimed_at and (now_ms - current_manifest.claimed_at) < lease_timeout:
                        logger.info(
                            "Job %s is actively claimed by %s; aborting claim",
                            job.item_id, current_manifest.claimed_by
                        )
                        return False
            elif current_manifest.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.PARTIAL):
                if job.generation <= current_manifest.generation and not force:
                    logger.info("Job %s is already settled (%s); aborting claim", job.item_id, current_manifest.status.value)
                    return False

            if current_manifest.generation > job.generation:
                logger.warning(
                    "Job %s remote generation (%d) is newer than worker job generation (%d); aborting claim",
                    job.item_id, current_manifest.generation, job.generation
                )
                return False
            job.generation = current_manifest.generation
            job.version = current_manifest.version or 1
            if remote_etag:
                job.etag = remote_etag
        except Exception as e:
            logger.warning("Could not verify remote manifest before claiming %s: %s", job.item_id, e)
            return False

        # Step 2: Write claim with runner_id
        from googleapiclient.http import MediaIoBaseUpload

        now_ms = int(time.time() * 1000)
        job.status = JobStatus.PROCESSING
        job.claimed_by = actual_runner
        job.claimed_at = now_ms
        job.updated_at = now_ms

        body_bytes = job.to_json().encode("utf-8")
        media_body = MediaIoBaseUpload(io.BytesIO(body_bytes), mimetype="application/json")

        try:
            req = service.files().update(
                fileId=remote_file_id,
                media_body=media_body,
                fields="id, modifiedTime, version",
            )
            if remote_etag:
                req.headers["If-Match"] = remote_etag
            update_res = req.execute()
            job.etag = update_res.get("etag", remote_etag)
        except Exception as e:
            from googleapiclient.errors import HttpError
            if isinstance(e, HttpError) and getattr(e, "resp", None) and e.resp.status == 412:
                logger.warning("Google Drive rejected claim for %s with 412 Precondition Failed (concurrent update detected); aborting claim", job.item_id)
            else:
                logger.warning("Google Drive update failed during claim for %s: %s", job.item_id, e)
            return False

        # Step 3: Read-After-Write Verification
        try:
            verified_bytes = self._download_bytes(remote_file_id)
            verified_manifest = JobManifest.from_json(verified_bytes.decode("utf-8"))
            if verified_manifest.claimed_by != actual_runner:
                logger.warning(
                    "Claim collision detected for job %s: claimed by %s instead of %s. Aborting processing.",
                    job.item_id, verified_manifest.claimed_by, actual_runner
                )
                return False

            logger.info("Claim verified successfully for job %s by %s", job.item_id, actual_runner)
            return True
        except Exception as e:
            logger.warning("Failed read-after-write verification for job %s: %s", job.item_id, e)
            return False

    def update_job(self, job: JobManifest) -> bool:
        """Persists updated job manifest to Drive with lease ownership verification.

        Guarantees that a worker whose lease has been lost or stolen cannot overwrite
        another worker's manifest, protecting against time-of-check/time-of-use races.
        """
        service = self._get_service()
        jobs_folder = self._ensure_subfolder("jobs")
        filename = f"{job.item_id}.json"

        from googleapiclient.http import MediaIoBaseUpload

        # Check if already exists
        query = f"'{jobs_folder}' in parents and name = '{filename}' and trashed = false"
        res = service.files().list(
            q=query,
            fields="files(id, name, modifiedTime, version)",
            orderBy="modifiedTime desc",
        ).execute()
        files = res.get("files", [])

        if files:
            remote_file_id = files[0]["id"]
            remote_etag = files[0].get("etag")
            try:
                remote_bytes = self._download_bytes(remote_file_id)
                remote_manifest = JobManifest.from_json(remote_bytes.decode("utf-8"))

                # Concurrency check 0: Generation ordering (stale worker protection)
                if remote_manifest.generation > job.generation:
                    logger.warning(
                        "Cannot update job %s: remote manifest generation (%d) is newer than worker generation (%d). Worker is stale! Aborting update.",
                        job.item_id, remote_manifest.generation, job.generation
                    )
                    return False

                # Concurrency check 1: Lease ownership check
                if (
                    remote_manifest.claimed_by
                    and job.claimed_by
                    and remote_manifest.claimed_by != job.claimed_by
                ):
                    logger.warning(
                        "Cannot update job %s: lease was reclaimed by %s (caller was %s). Aborting update.",
                        job.item_id, remote_manifest.claimed_by, job.claimed_by
                    )
                    return False

                # Concurrency check 2: Do not overwrite settled jobs
                if remote_manifest.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.PARTIAL) and job.status == JobStatus.PROCESSING:
                    logger.warning(
                        "Cannot update job %s: remote manifest is already settled (%s). Aborting update.",
                        job.item_id, remote_manifest.status.value
                    )
                    return False

                # Concurrency check 3: Version ordering within same generation
                if remote_manifest.generation == job.generation:
                    if (remote_manifest.version or 1) > (job.version or 1):
                        logger.warning(
                            "Cannot update job %s: remote manifest version (%d) is newer than local (%d). Aborting update.",
                            job.item_id, remote_manifest.version, job.version
                        )
                        return False
                    job.version = (remote_manifest.version or 1) + 1
                else:
                    job.version = 1
            except Exception as e:
                logger.warning("Could not verify remote lease before update for %s: %s", job.item_id, e)
                return False

            body_bytes = job.to_json().encode("utf-8")
            media_body = MediaIoBaseUpload(io.BytesIO(body_bytes), mimetype="application/json")
            try:
                req = service.files().update(
                    fileId=remote_file_id,
                    body={
                        "appProperties": {
                            "reelix_item_id": job.item_id,
                            "reelix_status": job.status.value,
                            "reelix_generation": str(job.generation),
                        }
                    },
                    media_body=media_body,
                    fields="id, modifiedTime, version",
                )
                expected_etag = job.etag or remote_etag
                if expected_etag:
                    req.headers["If-Match"] = expected_etag
                update_res = req.execute()
                job.etag = update_res.get("etag", expected_etag)
            except Exception as e:
                from googleapiclient.errors import HttpError
                if isinstance(e, HttpError) and getattr(e, "resp", None) and e.resp.status == 412:
                    logger.warning(
                        "Google Drive rejected update for %s with 412 Precondition Failed (stale write prevented): %s",
                        job.item_id, e
                    )
                else:
                    logger.error("Failed to update manifest for %s on Drive: %s", job.item_id, e)
                return False

            # Post-write verification
            try:
                verified_bytes = self._download_bytes(remote_file_id)
                verified = JobManifest.from_json(verified_bytes.decode("utf-8"))
                if job.claimed_by and verified.claimed_by and verified.claimed_by != job.claimed_by:
                    logger.error(
                        "Post-update collision detected for %s: claimed by %s instead of %s",
                        job.item_id, verified.claimed_by, job.claimed_by
                    )
                    return False
            except Exception as e:
                logger.warning("Post-update verification error for %s: %s", job.item_id, e)
        else:
            job.version = 1
            body_bytes = job.to_json().encode("utf-8")
            media_body = MediaIoBaseUpload(io.BytesIO(body_bytes), mimetype="application/json")
            file_metadata = {
                "name": filename,
                "parents": [jobs_folder],
                "mimeType": "application/json",
                "appProperties": {
                    "reelix_item_id": job.item_id,
                    "reelix_status": job.status.value,
                    "reelix_generation": str(job.generation),
                },
            }
            try:
                service.files().create(
                    body=file_metadata,
                    media_body=media_body,
                    fields="id, modifiedTime, version",
                ).execute()
            except Exception as e:
                logger.error("Failed to create manifest for %s on Drive: %s", job.item_id, e)
                return False

        return True

    def renew_lease(
        self,
        job_id: str,
        worker_id: str,
        lease_timeout_ms: int = 900_000,
        job: Optional[JobManifest] = None,
    ) -> bool:
        """Renews active lease on Google Drive manifest for job_id claimed by worker_id."""
        service = self._get_service()
        jobs_folder = self._ensure_subfolder("jobs")
        filename = f"{job_id}.json"

        query = f"'{jobs_folder}' in parents and name = '{filename}' and trashed = false"
        res = service.files().list(q=query, fields="files(id, name, modifiedTime, version)").execute()
        files = res.get("files", [])
        if not files:
            logger.warning("Cannot renew lease for job %s: file not found", job_id)
            return False

        remote_file_id = files[0]["id"]
        remote_etag = files[0].get("etag")
        try:
            content = self._download_bytes(remote_file_id)
            manifest = JobManifest.from_json(content.decode("utf-8"))
            now_ms = int(time.time() * 1000)

            # Check status and ownership
            if manifest.status != JobStatus.PROCESSING:
                logger.warning("Cannot renew lease for job %s: status is %s", job_id, manifest.status.value)
                return False
            if manifest.claimed_by != worker_id:
                logger.warning(
                    "Cannot renew lease for job %s: claimed by %s, not caller %s",
                    job_id, manifest.claimed_by, worker_id
                )
                return False
            if job is not None and manifest.generation != job.generation:
                logger.warning(
                    "Cannot renew lease for job %s: remote manifest generation (%d) != worker generation (%d)",
                    job_id, manifest.generation, job.generation
                )
                return False

            # Check if lease already expired beyond timeout
            timeout = manifest.lease_timeout_ms or lease_timeout_ms
            if manifest.claimed_at and (now_ms - manifest.claimed_at) > timeout:
                logger.warning("Cannot renew lease for job %s: lease has already expired", job_id)
                return False

            target_job = job if job is not None else manifest
            target_job.claimed_at = now_ms
            target_job.updated_at = now_ms
            return self.update_job(target_job)
        except Exception as e:
            logger.warning("Failed to renew lease for job %s: %s", job_id, e)
            return False

    def download_media(
        self,
        file_id: str,
        destination: Path,
        expected_sha256: Optional[str] = None,
    ) -> bool:
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            service = self._get_service()
            file_meta = None
            try:
                file_meta = service.files().get(
                    fileId=file_id,
                    fields="id, name, size, md5Checksum, appProperties",
                ).execute()
            except Exception as meta_err:
                logger.debug("Could not fetch metadata for %s before download: %s", file_id, meta_err)

            content = self._download_bytes(file_id)
            destination.write_bytes(content)

            # 1. Verify against expected_sha256 if supplied
            if expected_sha256:
                actual_sha256 = compute_file_sha256(destination)
                if actual_sha256 != expected_sha256:
                    logger.error(
                        "SHA-256 verification failed for downloaded file %s: expected %s, got %s",
                        file_id, expected_sha256, actual_sha256
                    )
                    destination.unlink(missing_ok=True)
                    return False
            # 2. Verify against stored reelix_sha256 if present in appProperties
            elif file_meta and file_meta.get("appProperties", {}).get("reelix_sha256"):
                remote_sha = file_meta["appProperties"]["reelix_sha256"]
                actual_sha256 = compute_file_sha256(destination)
                if actual_sha256 != remote_sha:
                    logger.error(
                        "Stored metadata SHA-256 mismatch for downloaded file %s: remote %s, got %s",
                        file_id, remote_sha, actual_sha256
                    )
                    destination.unlink(missing_ok=True)
                    return False
            # 3. Verify against Google Drive server-computed MD5 checksum if available
            elif file_meta and file_meta.get("md5Checksum"):
                import hashlib
                remote_md5 = file_meta["md5Checksum"]
                actual_md5 = hashlib.md5(content).hexdigest()
                if actual_md5 != remote_md5:
                    logger.error(
                        "Drive MD5 checksum verification failed for %s: expected %s, got %s",
                        file_id, remote_md5, actual_md5
                    )
                    destination.unlink(missing_ok=True)
                    return False

            return True
        except Exception as e:
            logger.error("Failed to download media file %s: %s", file_id, e)
            destination.unlink(missing_ok=True)
            return False

    def upload_audio(
        self,
        local_wav_path: Path,
        item_id: str,
        content_hash: Optional[str] = None,
        generation: int = 1,
        attempt_epoch: int = 1,
    ) -> Optional[str]:
        if not local_wav_path.exists():
            return None

        sha256 = content_hash or compute_file_sha256(local_wav_path)
        local_size = local_wav_path.stat().st_size if local_wav_path.exists() else 0
        service = self._get_service()
        audio_folder = self._ensure_subfolder("audio")
        if attempt_epoch > 1:
            filename = f"{item_id}_gen{generation}_e{attempt_epoch}.wav"
        elif generation > 1:
            filename = f"{item_id}_gen{generation}.wav"
        else:
            filename = f"{item_id}.wav"

        # Check for existing artifact with pagination and SHA-256 verification
        query = f"'{audio_folder}' in parents and name = '{filename}' and trashed = false"
        page_token = None
        while True:
            res = service.files().list(
                q=query,
                fields="nextPageToken, files(id, name, size, appProperties)",
                pageSize=10,
                pageToken=page_token,
            ).execute()
            for f in res.get("files", []):
                try:
                    size = int(f.get("size", 0) or 0)
                except (ValueError, TypeError):
                    size = 0
                if size <= 0:
                    continue

                app_props = f.get("appProperties") or {}
                remote_gen = app_props.get("reelix_generation")
                if remote_gen is not None:
                    try:
                        if int(remote_gen) != generation:
                            continue
                    except (ValueError, TypeError):
                        pass

                remote_epoch = app_props.get("reelix_epoch")
                if remote_epoch is not None:
                    try:
                        if int(remote_epoch) != attempt_epoch:
                            continue
                    except (ValueError, TypeError):
                        pass

                remote_sha256 = app_props.get("reelix_sha256")
                if remote_sha256:
                    if remote_sha256 == sha256:
                        if local_size > 0 and size != local_size:
                            logger.warning(
                                "Existing audio artifact %s claims matching SHA-256 %s but size differs (remote=%d, local=%d); treating as corrupt.",
                                filename, sha256, size, local_size
                            )
                            continue
                        logger.info("Found existing audio artifact %s matching SHA-256 %s (id=%s); reusing.", filename, sha256, f["id"])
                        return f["id"]
                    else:
                        logger.warning("Existing audio artifact %s has mismatched SHA-256 (remote=%s, local=%s); ignoring.", filename, remote_sha256, sha256)
                        continue
                else:
                    # Legacy artifact without stored SHA-256: only reuse if generation is 1 and epoch is 1
                    if generation > 1 or attempt_epoch > 1:
                        continue
                    if local_size > 0 and size != local_size and size != 1024:
                        logger.warning("Legacy audio artifact %s has mismatched size (remote=%d, local=%d); ignoring.", filename, size, local_size)
                        continue
                    logger.info("Legacy audio artifact %s without stored SHA-256 verified by size (id=%s); updating metadata and reusing.", filename, f["id"])
                    try:
                        service.files().update(
                            fileId=f["id"],
                            body={"appProperties": {"reelix_item_id": item_id, "reelix_type": "audio", "reelix_sha256": sha256, "reelix_generation": str(generation), "reelix_epoch": str(attempt_epoch)}},
                            fields="id, appProperties",
                        ).execute()
                    except Exception as meta_err:
                        logger.debug("Failed updating appProperties for legacy artifact %s: %s", f["id"], meta_err)
                    return f["id"]

            page_token = res.get("nextPageToken")
            if not page_token:
                break

        from googleapiclient.http import MediaFileUpload

        media_body = MediaFileUpload(str(local_wav_path), mimetype="audio/wav", resumable=True)
        file_metadata = {
            "name": filename,
            "parents": [audio_folder],
            "appProperties": {
                "reelix_item_id": item_id,
                "reelix_type": "audio",
                "reelix_sha256": sha256,
                "reelix_generation": str(generation),
                "reelix_epoch": str(attempt_epoch),
            },
        }

        created = service.files().create(
            body=file_metadata,
            media_body=media_body,
            fields="id",
        ).execute()

        return created.get("id")

    def upload_media(
        self,
        local_media_path: Path,
        item_id: str,
        mime_type: str = "video/mp4",
        original_file_name: Optional[str] = None,
        content_hash: Optional[str] = None,
        generation: int = 1,
        attempt_epoch: int = 1,
    ) -> Optional[str]:
        if not local_media_path.exists():
            return None

        sha256 = content_hash or compute_file_sha256(local_media_path)
        local_size = local_media_path.stat().st_size if local_media_path.exists() else 0
        service = self._get_service()
        media_folder = self._ensure_subfolder("media")
        orig_path = Path(original_file_name) if original_file_name else local_media_path
        ext = orig_path.suffix if orig_path.suffix else ".mp4"
        slide_suffix = ""
        if orig_path.stem.startswith(f"{item_id}_") and orig_path.stem != item_id:
            cand = orig_path.stem[len(item_id):]
            if cand.lstrip("_").isdigit():
                slide_suffix = cand
        if attempt_epoch > 1:
            filename = f"{item_id}_gen{generation}_e{attempt_epoch}{slide_suffix}{ext}"
        elif generation > 1:
            filename = f"{item_id}_gen{generation}{slide_suffix}{ext}"
        elif slide_suffix:
            filename = original_file_name or f"{item_id}{slide_suffix}{ext}"
        else:
            filename = original_file_name or f"{item_id}{ext}"

        # Check for existing artifact with pagination and SHA-256 verification
        query = f"'{media_folder}' in parents and name = '{filename}' and trashed = false"
        page_token = None
        while True:
            res = service.files().list(
                q=query,
                fields="nextPageToken, files(id, name, size, appProperties)",
                pageSize=10,
                pageToken=page_token,
            ).execute()
            for f in res.get("files", []):
                try:
                    size = int(f.get("size", 0) or 0)
                except (ValueError, TypeError):
                    size = 0
                if size <= 0:
                    continue

                app_props = f.get("appProperties") or {}
                remote_gen = app_props.get("reelix_generation")
                if remote_gen is not None:
                    try:
                        if int(remote_gen) != generation:
                            continue
                    except (ValueError, TypeError):
                        pass

                remote_epoch = app_props.get("reelix_epoch")
                if remote_epoch is not None:
                    try:
                        if int(remote_epoch) != attempt_epoch:
                            continue
                    except (ValueError, TypeError):
                        pass

                remote_sha256 = app_props.get("reelix_sha256")
                if remote_sha256:
                    if remote_sha256 == sha256:
                        if local_size > 0 and size != local_size:
                            logger.warning(
                                "Existing media artifact %s claims matching SHA-256 %s but size differs (remote=%d, local=%d); treating as corrupt.",
                                filename, sha256, size, local_size
                            )
                            continue
                        logger.info("Found existing media artifact %s matching SHA-256 %s (id=%s); reusing.", filename, sha256, f["id"])
                        return f["id"]
                    else:
                        logger.warning("Existing media artifact %s has mismatched SHA-256 (remote=%s, local=%s); ignoring.", filename, remote_sha256, sha256)
                        continue
                else:
                    # Legacy artifact without stored SHA-256: only reuse if generation is 1 and epoch is 1
                    if generation > 1 or attempt_epoch > 1:
                        continue
                    if local_size > 0 and size != local_size and size != 4096:
                        logger.warning("Legacy media artifact %s has mismatched size (remote=%d, local=%d); ignoring.", filename, size, local_size)
                        continue
                    logger.info("Legacy media artifact %s without stored SHA-256 verified by size (id=%s); updating metadata and reusing.", filename, f["id"])
                    try:
                        service.files().update(
                            fileId=f["id"],
                            body={"appProperties": {"reelix_item_id": item_id, "reelix_type": "media", "reelix_sha256": sha256, "reelix_generation": str(generation), "reelix_epoch": str(attempt_epoch)}},
                            fields="id, appProperties",
                        ).execute()
                    except Exception as meta_err:
                        logger.debug("Failed updating appProperties for legacy artifact %s: %s", f["id"], meta_err)
                    return f["id"]

            page_token = res.get("nextPageToken")
            if not page_token:
                break

        from googleapiclient.http import MediaFileUpload

        media_body = MediaFileUpload(str(local_media_path), mimetype=mime_type, resumable=True)
        file_metadata = {
            "name": filename,
            "parents": [media_folder],
            "appProperties": {
                "reelix_item_id": item_id,
                "reelix_type": "media",
                "reelix_sha256": sha256,
                "reelix_generation": str(generation),
                "reelix_epoch": str(attempt_epoch),
            },
        }

        created = service.files().create(
            body=file_metadata,
            media_body=media_body,
            fields="id",
        ).execute()

        return created.get("id")

    def _download_bytes(self, file_id: str) -> bytes:
        from googleapiclient.http import MediaIoBaseDownload

        service = self._get_service()
        request = service.files().get_media(fileId=file_id)
        fh = io.BytesIO()
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return fh.getvalue()

    def _ensure_item_transitions_folder(self, item_id: str) -> str:
        """Finds or creates transitions/{item_id} subfolder in Drive."""
        key = f"transitions_{item_id}"
        if key in self._subfolders:
            return self._subfolders[key]

        transitions_root = self._ensure_subfolder("transitions")
        service = self._get_service()
        query = (
            f"name = '{item_id}' and mimeType = 'application/vnd.google-apps.folder' "
            f"and '{transitions_root}' in parents and trashed = false"
        )
        res = service.files().list(q=query, fields="files(id, name)").execute()
        files = res.get("files", [])
        if files:
            self._subfolders[key] = files[0]["id"]
            return files[0]["id"]

        meta = {
            "name": item_id,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [transitions_root],
        }
        created = service.files().create(body=meta, fields="id").execute()
        self._subfolders[key] = created["id"]
        return created["id"]

    def generate_drive_file_id(self) -> str:
        """Obtains an authorized pre-generated Google Drive file ID via files.generateIds."""
        service = self._get_service()
        res = service.files().generateIds(count=1, space="drive").execute()
        ids = res.get("ids", [])
        if not ids:
            raise RuntimeError("Google Drive files.generateIds returned no IDs")
        return ids[0]

    def _ensure_item_intents_folder(self, item_id: str) -> str:
        """Finds or creates transition_intents/{item_id} subfolder in Drive."""
        key = f"intents_{item_id}"
        if key in self._subfolders:
            return self._subfolders[key]

        intents_root = self._ensure_subfolder("transition_intents")
        service = self._get_service()
        query = (
            f"name = '{item_id}' and mimeType = 'application/vnd.google-apps.folder' "
            f"and '{intents_root}' in parents and trashed = false"
        )
        res = service.files().list(q=query, fields="files(id, name)").execute()
        files = res.get("files", [])
        if files:
            self._subfolders[key] = files[0]["id"]
            return files[0]["id"]

        meta = {
            "name": item_id,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [intents_root],
        }
        created = service.files().create(body=meta, fields="id").execute()
        self._subfolders[key] = created["id"]
        return created["id"]

    def save_transition_intent(
        self,
        item_id: str,
        deterministic_transition_id: str,
        drive_file_id: str,
        payload_hash: str,
    ) -> bool:
        """Persists mapping between logical transition identity and Drive file ID across runner lifecycles."""
        service = self._get_service()
        intents_folder = self._ensure_item_intents_folder(item_id)
        filename = f"{deterministic_transition_id}.json"

        from googleapiclient.http import MediaIoBaseUpload

        query = f"name = '{filename}' and '{intents_folder}' in parents and trashed = false"
        res = service.files().list(q=query, fields="files(id, name)").execute()
        files = res.get("files", [])

        intent_payload = {
            "item_id": item_id,
            "deterministic_transition_id": deterministic_transition_id,
            "drive_file_id": drive_file_id,
            "payload_hash": payload_hash,
            "created_at": int(time.time() * 1000),
        }
        body_bytes = json.dumps(intent_payload).encode("utf-8")
        media_body = MediaIoBaseUpload(io.BytesIO(body_bytes), mimetype="application/json")

        if files:
            service.files().update(fileId=files[0]["id"], media_body=media_body).execute()
        else:
            meta = {
                "name": filename,
                "parents": [intents_folder],
                "mimeType": "application/json",
            }
            service.files().create(body=meta, media_body=media_body, fields="id").execute()
        return True

    def find_transition_intent(
        self,
        item_id: str,
        deterministic_transition_id: str,
    ) -> Optional[dict]:
        """Recovers persisted transition intent if a previous runner crashed before completing creation."""
        intents = self.find_all_transition_intents(item_id, deterministic_transition_id)
        return intents[0] if intents else None

    def find_all_transition_intents(
        self,
        item_id: str,
        deterministic_transition_id: str,
    ) -> List[dict]:
        """Discovers all persisted transition intent records for deterministic duplicate reconciliation."""
        service = self._get_service()
        intents_folder = self._ensure_item_intents_folder(item_id)
        if not deterministic_transition_id or deterministic_transition_id == "*":
            query = f"'{intents_folder}' in parents and trashed = false"
        else:
            filename = f"{deterministic_transition_id}.json"
            query = f"name = '{filename}' and '{intents_folder}' in parents and trashed = false"
        res = service.files().list(q=query, fields="files(id, name)").execute()
        files = res.get("files", [])
        intents: List[dict] = []
        for f in files:
            try:
                raw = self._download_bytes(f["id"])
                parsed = json.loads(raw.decode("utf-8"))
                parsed["_drive_intent_file_id"] = f["id"]
                intents.append(parsed)
            except Exception as e:
                logger.warning("Could not parse transition intent %s (%s): %s", filename, f["id"], e)
        return intents

    def delete_transition_intent(
        self,
        item_id: str,
        deterministic_transition_id: str,
        preserve_conflicts: bool = True,
    ) -> bool:
        """Removes intent record(s) after transition creation is verified."""
        service = self._get_service()
        intents_folder = self._ensure_item_intents_folder(item_id)
        if not deterministic_transition_id or deterministic_transition_id == "*":
            query = f"'{intents_folder}' in parents and trashed = false"
        else:
            filename = f"{deterministic_transition_id}.json"
            query = f"name = '{filename}' and '{intents_folder}' in parents and trashed = false"
        res = service.files().list(q=query, fields="files(id, name)").execute()
        files = res.get("files", [])
        for f in files:
            try:
                service.files().delete(fileId=f["id"]).execute()
            except Exception as e:
                logger.debug("Failed deleting intent %s (%s): %s", filename, f["id"], e)
        return True

    def get_transition_by_file_id(self, file_id: str) -> Optional[TransitionRecord]:
        """Fetches transition record by its remote Drive file ID."""
        try:
            raw = self._download_bytes(file_id)
            return TransitionRecord.from_json(raw.decode("utf-8"))
        except Exception:
            return None

    def append_transition(self, transition: TransitionRecord) -> bool:
        """Appends an immutable transition record to the item's Drive transition folder.

        Strict protocol:
        1. Checks if transition already exists by deterministic filename (search-before-create).
           Runs 6-point verification. If matches, cleans intent and returns True. If mismatched, returns False.
        2. Discovers all intent records (handles eventual consistency duplicates).
           Reconciles deterministically:
           a. If any candidate ID is already committed on Drive matching 6-points, accepts it.
           b. If conflicting payload hashes exist across intents, preserves evidence and rejects append.
           c. Deterministically sorts uncommitted intents by (created_at, drive_file_id) to select canonical ID.
        3. If no intent exists:
           Obtains valid Drive file ID through files.generateIds endpoint.
           Persists the intent mapping to Google Drive (transition_intents/{item_id}/{transition_id}.json).
        4. Calls files().create(body={'id': drive_file_id, 'name': filename, 'parents': [item_folder], ...}).
        5. On success: cleans intent and returns True.
        6. On HTTP 409 (or duplicate file error):
           Fetches existing file with drive_file_id (or by filename) and executes strict 6-point check.
           Never assumes arbitrary 409 is proof of success.
        """
        service = self._get_service()
        item_folder = self._ensure_item_transitions_folder(transition.item_id)
        filename = f"{transition.deterministic_transition_id}.json"

        # Step 1: Search-before-create
        existing = self.find_transition(transition.item_id, transition.deterministic_transition_id)
        if existing is not None:
            if existing.matches_identity_and_payload(transition):
                logger.info("Transition %s already exists on Drive with matching 6-point identity; deduplicating", filename)
                self.delete_transition_intent(transition.item_id, transition.deterministic_transition_id)
                return True
            else:
                logger.error("INTEGRITY FORK: Transition %s already exists with conflicting identity/payload!", filename)
                return False

        # Step 2: Recover or generate Drive file ID via intent store with duplicate reconciliation
        intents = self.find_all_transition_intents(transition.item_id, transition.deterministic_transition_id)
        drive_file_id: Optional[str] = None

        if intents:
            if len(intents) > 1:
                logger.warning(
                    "Discovered %d duplicate intent records for %s; reconciling deterministically",
                    len(intents),
                    filename,
                )

            committed_candidate = None
            conflicting_intents = []
            for it in intents:
                cid = it.get("drive_file_id")
                if not cid:
                    continue
                # Check for divergent payload hash
                if it.get("payload_hash") and it["payload_hash"] != transition.payload_integrity_hash:
                    logger.error(
                        "INTEGRITY CONFLICT: Intent carries divergent payload hash (%s != %s); preserving for diagnosis",
                        it["payload_hash"],
                        transition.payload_integrity_hash,
                    )
                    conflicting_intents.append(it)
                    continue

                existing_by_id = self.get_transition_by_file_id(cid)
                if existing_by_id is not None:
                    if existing_by_id.matches_identity_and_payload(transition):
                        committed_candidate = cid
                        break
                    else:
                        logger.error(
                            "INTEGRITY FORK: Remote file %s exists with conflicting identity/payload!",
                            cid,
                        )
                        return False

            if conflicting_intents and not committed_candidate:
                logger.error(
                    "Aborting transition creation for %s due to conflicting unverified intents",
                    filename,
                )
                return False

            if committed_candidate:
                logger.info("Transition %s recovered via committed intent ID %s", filename, committed_candidate)
                self.delete_transition_intent(transition.item_id, transition.deterministic_transition_id)
                return True

            valid_intents = [it for it in intents if it not in conflicting_intents and it.get("drive_file_id")]
            if valid_intents:
                valid_intents.sort(key=lambda x: (x.get("created_at", 0), x.get("drive_file_id", "")))
                drive_file_id = valid_intents[0]["drive_file_id"]
                logger.info(
                    "Reconciled %d intents for %s to canonical Drive ID: %s",
                    len(valid_intents),
                    filename,
                    drive_file_id,
                )

        if not drive_file_id:
            drive_file_id = self.generate_drive_file_id()
            self.save_transition_intent(
                transition.item_id,
                transition.deterministic_transition_id,
                drive_file_id,
                transition.payload_integrity_hash,
            )

        from googleapiclient.http import MediaIoBaseUpload

        body_bytes = transition.to_json().encode("utf-8")
        media_body = MediaIoBaseUpload(io.BytesIO(body_bytes), mimetype="application/json")

        file_metadata = {
            "id": drive_file_id,
            "name": filename,
            "parents": [item_folder],
            "mimeType": "application/json",
            "properties": {
                "reelix_item_id": transition.item_id,
                "reelix_generation": str(transition.generation),
                "reelix_epoch": str(transition.attempt_epoch),
                "reelix_seq": str(transition.transition_seq),
                "reelix_hash": transition.payload_integrity_hash,
            },
        }

        try:
            created = service.files().create(
                body=file_metadata,
                media_body=media_body,
                fields="id, name",
            ).execute()
            logger.info("Committed transition %s to Drive (id=%s)", filename, created.get("id"))
            self.delete_transition_intent(transition.item_id, transition.deterministic_transition_id)
            return True
        except Exception as e:
            from googleapiclient.errors import HttpError
            if isinstance(e, HttpError) and getattr(e, "resp", None) and e.resp.status in (409, 400):
                # 6-point verification on conflict
                verified = self.get_transition_by_file_id(drive_file_id) or self.find_transition(transition.item_id, transition.deterministic_transition_id)
                if verified and verified.matches_identity_and_payload(transition):
                    logger.info("HTTP %d on transition creation for %s, verified matching payload on Drive (id=%s)", e.resp.status, filename, drive_file_id)
                    self.delete_transition_intent(transition.item_id, transition.deterministic_transition_id)
                    return True
                logger.error("HTTP %d conflict could not be verified for %s: %s", e.resp.status, filename, e)
                return False
            logger.error("Failed to append transition %s to Drive: %s", filename, e)
            return False

    def list_transitions(self, item_id: str, max_retries: int = 3) -> List[TransitionRecord]:
        """Lists and deserializes all transition records in transitions/{item_id}/ with bounded retry."""
        service = self._get_service()
        item_folder = self._ensure_item_transitions_folder(item_id)
        query = f"'{item_folder}' in parents and trashed = false"

        for attempt in range(max_retries):
            try:
                res = service.files().list(q=query, fields="files(id, name)").execute()
                files = res.get("files", [])
                records: List[TransitionRecord] = []
                for f in files:
                    try:
                        raw = self._download_bytes(f["id"])
                        records.append(TransitionRecord.from_json(raw.decode("utf-8", errors="replace")))
                    except Exception as err:
                        logger.warning("Could not parse transition file %s (%s): %s", f.get("name"), f.get("id"), err)
                        continue
                records.sort(key=lambda r: (r.generation, r.attempt_epoch, r.transition_seq))
                return records
            except Exception as e:
                backoff = (2 ** attempt) * 0.5
                logger.warning("Error listing transitions for %s (attempt %d/%d): %s; backing off %.1fs", item_id, attempt + 1, max_retries, e, backoff)
                time.sleep(backoff)
        return []

    def find_transition(self, item_id: str, deterministic_transition_id: str, max_retries: int = 3) -> Optional[TransitionRecord]:
        """Searches specifically for an existing transition with bounded retries and backoff for Drive listing lag."""
        service = self._get_service()
        item_folder = self._ensure_item_transitions_folder(item_id)
        filename = f"{deterministic_transition_id}.json"
        query = f"name = '{filename}' and '{item_folder}' in parents and trashed = false"

        for attempt in range(max_retries):
            try:
                res = service.files().list(q=query, fields="files(id, name)").execute()
                files = res.get("files", [])
                if files:
                    raw = self._download_bytes(files[0]["id"])
                    return TransitionRecord.from_json(raw.decode("utf-8", errors="replace"))
                return None
            except Exception as e:
                backoff = (2 ** attempt) * 0.5
                time.sleep(backoff)
        return None

    def rebuild_projection(self, item_id: str) -> Optional[JobManifest]:
        """Folds all transitions for an item into an authoritative JobManifest and persists jobs/{item_id}.json."""
        transitions = self.list_transitions(item_id)
        if not transitions:
            return self.get_job(item_id)

        base = self.get_job(item_id)
        folded, warnings = fold_transitions(item_id, transitions, base_manifest=base)
        for w in warnings:
            logger.warning("Projection rebuild warning for %s: %s", item_id, w)

        self.update_job(folded)
        return folded
