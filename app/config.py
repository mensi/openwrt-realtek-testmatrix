from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _load_or_create_secret(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    val = secrets.token_urlsafe(32)
    path.write_text(val + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return val


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data"))))
    openwrt_git_url: str = field(
        default_factory=lambda: os.environ.get("OPENWRT_GIT_URL", "https://github.com/openwrt/openwrt.git")
    )
    openwrt_reference_repo: Path | None = field(
        default_factory=lambda: (
            Path(os.environ["OPENWRT_REFERENCE_REPO"])
            if os.environ.get("OPENWRT_REFERENCE_REPO")
            else (Path("/workspace/openwrt") if Path("/workspace/openwrt/.git").exists() else None)
        )
    )
    agent_tests_json: Path = field(
        default_factory=lambda: Path(
            os.environ.get(
                "AGENT_TESTS_JSON",
                "/workspace/openwrt-realtek-agent/tests/tests.json",
            )
        )
    )
    default_tests_json: Path = field(default_factory=lambda: BASE_DIR / "app" / "default_tests.json")
    github_client_id: str = field(default_factory=lambda: os.environ.get("GITHUB_CLIENT_ID", "").strip())
    github_client_secret: str = field(default_factory=lambda: os.environ.get("GITHUB_CLIENT_SECRET", "").strip())
    github_redirect_uri: str = field(default_factory=lambda: os.environ.get("GITHUB_REDIRECT_URI", "").strip())
    admin_github_users: set[str] = field(
        default_factory=lambda: {
            u.strip().lower()
            for u in os.environ.get("ADMIN_GITHUB_USERS", "").split(",")
            if u.strip()
        }
    )
    allow_all_github_users: bool = field(default_factory=lambda: _env_bool("ALLOW_ALL_GITHUB_USERS", False))
    bootstrap_admin_token: str = field(default_factory=lambda: os.environ.get("BOOTSTRAP_ADMIN_TOKEN", "").strip())
    secret_key: str = field(default_factory=lambda: os.environ.get("SECRET_KEY", "").strip())
    git_sync_interval_s: int = field(default_factory=lambda: int(os.environ.get("GIT_SYNC_INTERVAL_S", "300")))
    max_report_bytes: int = field(default_factory=lambda: int(os.environ.get("MAX_REPORT_BYTES", str(5 * 1024 * 1024))))

    def __post_init__(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "reports").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "patches").mkdir(parents=True, exist_ok=True)
        if not self.secret_key:
            self.secret_key = _load_or_create_secret(self.data_dir / "secret_key.txt")
        if not self.bootstrap_admin_token:
            self.bootstrap_admin_token = _load_or_create_secret(self.data_dir / "bootstrap_admin_token.txt")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "testmatrix.sqlite3"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def patches_dir(self) -> Path:
        return self.data_dir / "patches"

    @property
    def openwrt_mirror_dir(self) -> Path:
        return self.data_dir / "openwrt.git"

    @property
    def github_oauth_configured(self) -> bool:
        return bool(self.github_client_id and self.github_client_secret)
