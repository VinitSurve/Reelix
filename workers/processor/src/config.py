"""Configuration and environment management for Reelix cloud processor."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional


# Strictly restricted allowlist:
# gemini-3.6-flash is the verified free-tier default (free input and output on Google AI Studio).
# gemini-3.8-flash is an explicitly selectable permitted alternative.
ALLOWED_GEMINI_MODELS = ("gemini-3.6-flash", "gemini-3.8-flash")
DEFAULT_GEMINI_MODEL = "gemini-3.6-flash"


# Groq AI fallback settings
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
FALLBACK_GROQ_MODEL = "openai/gpt-oss-20b"
ALLOWED_GROQ_MODELS = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "llama-3.1-70b-versatile",
    "mixtral-8x7b-32768",
)


@dataclass
class WorkerConfig:
    # Google Gemini AI settings (Strictly restricted to gemini-3.6-flash and gemini-3.8-flash on Free Tier)
    gemini_api_key: Optional[str] = None
    gemini_model: str = DEFAULT_GEMINI_MODEL

    # Groq AI fallback settings (OpenAI GPT-OSS / Qwen / Llama with multi-key rotation)
    groq_api_keys: List[str] = field(default_factory=list)
    groq_model: str = DEFAULT_GROQ_MODEL

    # Google Drive persistent storage settings (OAuth 2.0 on behalf of personal Google account)
    gdrive_client_id: Optional[str] = None
    gdrive_client_secret: Optional[str] = None
    gdrive_refresh_token: Optional[str] = None
    gdrive_access_token: Optional[str] = None

    # Legacy / Shared Drive Service Account settings (optional fallback)
    gdrive_service_account_json: Optional[str] = None
    gdrive_service_account_path: Optional[str] = None
    gdrive_folder_id: Optional[str] = None

    # Firestore coordination settings (Cloud Firestore Spark free tier for transactional queue & leases)
    firestore_project_id: Optional[str] = None
    allow_local_worker: bool = False

    # Processing and execution limits
    max_jobs_per_run: int = 5
    whisper_model: str = "base"
    work_dir: Path = Path("/tmp/reelix_worker")
    runner_id: str = "local-runner"
    lease_timeout_ms: int = 900_000  # 15 minutes lease before an active job can be reclaimed
    heartbeat_interval_seconds: int = 30  # Active renewal cadence during long-running tasks

    # Testing / Dry-run mode
    mock_mode: bool = False

    def __post_init__(self):
        if self.gemini_model not in ALLOWED_GEMINI_MODELS:
            raise ValueError(
                f"Disallowed Gemini model '{self.gemini_model}'. Reelix is strictly restricted to "
                f"the following Google AI Studio free-tier models: {ALLOWED_GEMINI_MODELS}"
            )

    @classmethod
    def from_env(cls) -> WorkerConfig:
        run_id = os.getenv("GITHUB_RUN_ID", "local")
        run_attempt = os.getenv("GITHUB_RUN_ATTEMPT", "1")
        runner_id = f"gha-{run_id}-{run_attempt}" if run_id != "local" else f"local-{os.getpid()}"

        work_dir_env = os.getenv("REELIX_WORK_DIR", "/tmp/reelix_worker")
        work_dir = Path(work_dir_env)
        work_dir.mkdir(parents=True, exist_ok=True)

        groq_keys: List[str] = []
        for env_var in ("GROQ_API_KEY_1", "GROQ_API_KEY_2", "GROQ_API_KEY_3"):
            val = os.getenv(env_var)
            if val and val.strip():
                groq_keys.append(val.strip())
        raw_extra = os.getenv("GROQ_API_KEYS")
        if raw_extra:
            for k in raw_extra.split(","):
                if k.strip() and k.strip() not in groq_keys:
                    groq_keys.append(k.strip())

        raw_mock = (
            os.getenv("REELIX_MOCK_MODE")
            if os.getenv("REELIX_MOCK_MODE") is not None
            else os.getenv("MOCK_STORAGE", "")
        )

        return cls(
            gemini_api_key=os.getenv("GEMINI_API_KEY"),
            gemini_model=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
            groq_api_keys=groq_keys,
            groq_model=os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL),
            gdrive_client_id=os.getenv("GDRIVE_CLIENT_ID"),
            gdrive_client_secret=os.getenv("GDRIVE_CLIENT_SECRET"),
            gdrive_refresh_token=os.getenv("GDRIVE_REFRESH_TOKEN"),
            gdrive_access_token=os.getenv("GDRIVE_ACCESS_TOKEN"),
            gdrive_service_account_json=os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON"),
            gdrive_service_account_path=os.getenv("GDRIVE_SERVICE_ACCOUNT_PATH"),
            gdrive_folder_id=os.getenv("GDRIVE_FOLDER_ID"),
            max_jobs_per_run=int(os.getenv("MAX_JOBS_PER_RUN", "5")),
            whisper_model=os.getenv("WHISPER_MODEL", "base"),
            work_dir=work_dir,
            runner_id=runner_id,
            lease_timeout_ms=int(os.getenv("LEASE_TIMEOUT_MS", "900000")),
            heartbeat_interval_seconds=int(os.getenv("HEARTBEAT_INTERVAL_SECONDS", "30")),
            firestore_project_id=os.getenv("FIRESTORE_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT"),
            allow_local_worker=os.getenv("ALLOW_LOCAL_WORKER") == "1",
            mock_mode=raw_mock.strip().lower() in ("true", "1", "yes"),
        )
