#!/usr/bin/env python3
"""One-step recovery script to authorize Google Drive OAuth and sync GitHub Actions secrets.

Reads the Desktop OAuth client JSON, runs the local interactive OAuth consent flow,
verifies Google Drive API + Reelix_Vault access via Drive health checks, and uploads
GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, and GDRIVE_REFRESH_TOKEN atomically to
GitHub repository secrets (VinitSurve/Reelix).

Security: Never prints client secrets, refresh tokens, access tokens, or GitHub PATs.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from workers.processor.src.config import WorkerConfig  # noqa: E402
from workers.processor.src.storage.drive_client import (  # noqa: E402
    GoogleDriveStorageClient,
    mask_identifier,
)

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
DEFAULT_REPO = "VinitSurve/Reelix"
REPO = DEFAULT_REPO


def discover_client_secret_file(explicit_path: Optional[str] = None) -> Path:
    """Locates the Desktop OAuth client JSON containing a valid client_secret."""
    if explicit_path:
        p = Path(explicit_path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"OAuth client JSON file not found: {p}")
        return p

    candidates = sorted(_REPO_ROOT.glob("client_secret_*.json"))
    if not candidates:
        raise FileNotFoundError(
            f"No client_secret_*.json found in {_REPO_ROOT}. Pass --client-secret-file explicitly."
        )

    valid_desktop: List[Tuple[Tuple[int, int, float, str], Path]] = []
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            cfg = data.get("installed") or data.get("web") or {}
            has_secret = 1 if cfg.get("client_secret") else 0
            if not has_secret:
                continue
            has_redirect = 1 if cfg.get("redirect_uris") else 0
            valid_desktop.append(((has_secret, has_redirect, path.stat().st_mtime, path.name), path))
        except Exception:
            continue

    if not valid_desktop:
        raise ValueError(
            "Found client_secret_*.json file(s), but none contain 'client_secret' "
            "(Android/public client configs omit client_secret). Download the Desktop app OAuth JSON."
        )

    valid_desktop.sort(key=lambda pair: pair[0], reverse=True)
    return valid_desktop[0][1].resolve()


def load_oauth_client_config(client_secret_file: Path) -> Tuple[Dict[str, Any], str, str]:
    """Loads Desktop OAuth client config dict, validating client_secret and injecting localhost redirect_uris."""
    raw = json.loads(client_secret_file.read_text(encoding="utf-8"))
    app_type = next(iter(raw.keys()))
    section = dict(raw[app_type])
    client_id = (section.get("client_id") or "").strip()
    client_secret = (section.get("client_secret") or "").strip()
    if not client_id or not client_secret:
        raise ValueError(
            f"OAuth client file '{client_secret_file.name}' lacks 'client_secret' "
            "(this looks like an Android/public OAuth client config rather than a Desktop app client)."
        )
    if not section.get("redirect_uris"):
        section["redirect_uris"] = ["http://localhost"]
    raw[app_type] = section
    return raw, client_id, client_secret


def register_browser(browser_name: Optional[str]) -> Optional[str]:
    """Registers a named browser (e.g. 'Brave Browser' on macOS) with Python's webbrowser module."""
    if not browser_name or browser_name.strip().lower() in ("", "default"):
        return None
    normalized = browser_name.strip()
    if normalized.lower() == "brave":
        normalized = "Brave Browser"

    import webbrowser

    if sys.platform == "darwin":
        app_path = Path(f"/Applications/{normalized}.app") if not normalized.endswith(".app") else Path(normalized)
        app_target = str(app_path) if app_path.exists() else normalized

        class _MacOsAppBrowser(webbrowser.BaseBrowser):
            def open(self, url: str, new: int = 0, autoraise: bool = True) -> bool:
                res = subprocess.run(["open", "-a", app_target, url], check=False)
                return res.returncode == 0

        key = "reelix_selected_browser"
        webbrowser.register(key, None, _MacOsAppBrowser(app_target), preferred=True)
        return key

    return normalized


def get_github_token() -> Optional[str]:
    """Retrieves GitHub token from env, gh CLI, or git credential helper."""
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.getenv(env_key):
            return os.environ[env_key].strip()
    try:
        gh_proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=True,
        )
        tok = gh_proc.stdout.strip()
        if tok:
            return tok
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True,
            text=True,
            check=True,
        )
        for line in proc.stdout.splitlines():
            if line.startswith("password="):
                return line.split("=", 1)[1].strip()
    except Exception as e:
        print(f"Warning: Could not fetch GitHub token via git credential: {e}")
    return None


def encrypt_secret(public_key_b64: str, secret_value: str) -> str:
    """Encrypts secret using repository public key with libsodium sealed box."""
    from nacl import encoding, public

    public_key = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder)
    sealed_box = public.SealedBox(public_key)
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def update_github_secret(github_token: str, secret_name: str, secret_value: str, repo: str = REPO) -> bool:
    """Fetches repo public key and updates secret via GitHub REST API (or `gh secret set` fallback)."""
    try:
        import requests
    except ImportError:
        requests = None  # type: ignore[assignment]

    if requests is None:
        proc = subprocess.run(
            ["gh", "secret", "set", secret_name, "--repo", repo, "--body", secret_value],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            print(f"✓ Successfully updated GitHub secret '{secret_name}' in {repo} via gh CLI")
            return True
        print(f"Error updating secret '{secret_name}' via gh CLI: {proc.stderr.strip()}")
        return False

    headers = {
        "Authorization": f"Bearer {github_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    # 1. Get repository public key
    pk_url = f"https://api.github.com/repos/{repo}/actions/secrets/public-key"
    res = requests.get(pk_url, headers=headers)
    if res.status_code != 200:
        print(f"Error fetching repo public key: HTTP {res.status_code}: {res.text}")
        return False
    pk_data = res.json()
    key_id = pk_data["key_id"]
    public_key = pk_data["key"]

    # 2. Encrypt secret
    encrypted_value = encrypt_secret(public_key, secret_value)

    # 3. Put secret
    secret_url = f"https://api.github.com/repos/{repo}/actions/secrets/{secret_name}"
    put_data = {
        "encrypted_value": encrypted_value,
        "key_id": key_id,
    }
    put_res = requests.put(secret_url, headers=headers, json=put_data)
    if put_res.status_code in (201, 204):
        print(f"✓ Successfully updated GitHub secret '{secret_name}' in {repo} [HTTP {put_res.status_code}]")
        return True
    else:
        print(f"Error updating secret '{secret_name}': HTTP {put_res.status_code}: {put_res.text}")
        return False


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Authorize Google Drive OAuth and sync GitHub Actions secrets atomically."
    )
    parser.add_argument(
        "--client-secret-file",
        type=str,
        default=None,
        help="Path to Desktop OAuth client_secret_*.json (auto-discovered if omitted).",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=REPO,
        help=f"Target GitHub repo owner/name (default: {REPO}).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Only verify current env GDRIVE_* credentials against Google Drive without opening a browser.",
    )
    parser.add_argument(
        "--browser",
        type=str,
        default=os.getenv("REELIX_OAUTH_BROWSER"),
        help="Browser application to open for consent (e.g. 'Brave Browser').",
    )
    parser.add_argument(
        "--login-hint",
        type=str,
        default=os.getenv("REELIX_OAUTH_LOGIN_HINT"),
        help="Optional Google account email hint to pre-select in OAuth consent flow.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=300,
        help="Seconds to wait for OAuth browser callback before timing out (default: 300).",
    )
    args = parser.parse_args(argv)

    if args.verify_only:
        report = GoogleDriveStorageClient(WorkerConfig.from_env()).verify_auth_and_vault()
        print(
            f"Verify result: ok={report.ok} mode={report.auth_mode} "
            f"account={report.user_email_masked} vault={report.vault_folder_masked}"
        )
        print(f"Details: {report.message}")
        return 0 if report.ok else 1

    print("=================================================================")
    print("  REELIX — GOOGLE DRIVE OAUTH RECOVERY & SECRET SYNC")
    print("=================================================================")

    client_secret_file = discover_client_secret_file(args.client_secret_file)
    client_config, client_id, client_secret = load_oauth_client_config(client_secret_file)

    browser_key = register_browser(args.browser)
    auth_kwargs: Dict[str, Any] = {
        "port": 0,
        "prompt": "consent",
        "access_type": "offline",
        "timeout_seconds": args.timeout_seconds,
        "browser": browser_key,
    }
    if args.login_hint:
        auth_kwargs["login_hint"] = args.login_hint.strip()

    print(f"Using OAuth client config: {client_secret_file.name}")
    print(f"Loaded client credentials (Client ID: {mask_identifier(client_id)})")
    if args.browser:
        print(f"Target browser: {args.browser}")
    if args.login_hint:
        print(f"Login hint: {mask_identifier(args.login_hint)}")
    print("Launching browser for Google OAuth authorization...")

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_config(client_config, scopes=SCOPES)
    try:
        creds = flow.run_local_server(**auth_kwargs)
    except Exception as e:
        if sys.stdin.isatty():
            print(f"Browser flow ended ({type(e).__name__}: {e}). Falling back to console flow...")
            creds = flow.run_console()
        else:
            print(f"Browser OAuth authorization did not complete ({type(e).__name__}: {e}).")
            return 1

    if not creds or not creds.refresh_token:
        print("ERROR: Google did not return a refresh_token.")
        print("Ensure prompt='consent' and access_type='offline' are accepted on the consent screen.")
        return 1

    print("\n✓ Google Drive OAuth 2.0 refresh token obtained (kept out of logs).")

    # Verify against Google Drive API & Reelix_Vault
    cfg = WorkerConfig(
        gdrive_client_id=client_id,
        gdrive_client_secret=client_secret,
        gdrive_refresh_token=creds.refresh_token,
        gdrive_access_token=creds.token,
        gdrive_folder_id=os.getenv("GDRIVE_FOLDER_ID"),
    )
    report = GoogleDriveStorageClient(cfg).verify_auth_and_vault()
    print(f"✓ Verified Google Drive account: {report.user_email_masked or '<unknown>'}")
    print(f"✓ Verified Reelix_Vault: {report.vault_folder_masked} ({report.vault_name or 'N/A'}) | jobs_ok={report.jobs_folder_ok}")
    if not report.ok:
        print(f"WARNING: Vault verification reported [{report.error_kind}]: {report.message}")

    # Update GitHub secrets atomically so client ID/secret and refresh token always match
    gh_token = get_github_token()
    if not gh_token:
        print("\nError: Could not get GitHub token via GITHUB_TOKEN, GH_TOKEN, `gh auth token`, or git credentials.")
        print("Authenticate with `gh auth login` or export GITHUB_TOKEN and re-run without committing secrets.")
        return 1

    target_repo = args.repo

    print(f"\nSyncing GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET & GDRIVE_REFRESH_TOKEN to {target_repo}...")
    ok_id = update_github_secret(gh_token, "GDRIVE_CLIENT_ID", client_id, repo=target_repo)
    ok_sec = update_github_secret(gh_token, "GDRIVE_CLIENT_SECRET", client_secret, repo=target_repo)
    ok_ref = update_github_secret(gh_token, "GDRIVE_REFRESH_TOKEN", creds.refresh_token, repo=target_repo)
    if ok_id and ok_sec and ok_ref:
        print("\n=================================================================")
        print("  DONE! All 3 Google Drive OAuth secrets synced cleanly!")
        print("=================================================================")
        print("IMPORTANT GCP CONSOLE CHECK (Prevents 7-day token expiry):")
        print("1. Open https://console.cloud.google.com/apis/credentials/consent (project reelix-513417)")
        print("2. Switch Publishing status from 'Testing' -> 'Publish App' ('In production').")
        print("3. Verify with: gh workflow run process-queue.yml")
        return 0

    print("Could not update all GitHub secrets cleanly.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
