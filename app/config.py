from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent.parent


def _safe_chmod(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except PermissionError:
        logger.debug("Skipping chmod %o on externally managed path %s", mode, path)


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _load_or_create_secret(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        _safe_chmod(path, 0o600)
        return path.read_text(encoding="utf-8").strip()
    val = secrets.token_urlsafe(32)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (val + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return val
    except FileExistsError:
        _safe_chmod(path, 0o600)
        return path.read_text(encoding="utf-8").strip()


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
    public_base_url: str = field(default_factory=lambda: os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/"))
    trust_proxy_headers: bool = field(default_factory=lambda: _env_bool("TRUST_PROXY_HEADERS", False))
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
    admin_github_ids: set[int] = field(
        default_factory=lambda: {
            int(u.strip())
            for u in os.environ.get("ADMIN_GITHUB_IDS", "").split(",")
            if u.strip().isdigit()
        }
    )
    allow_all_github_users: bool = field(default_factory=lambda: _env_bool("ALLOW_ALL_GITHUB_USERS", False))
    disable_bootstrap_auth: bool = field(default_factory=lambda: _env_bool("DISABLE_BOOTSTRAP_AUTH", False))
    bootstrap_admin_token: str = field(default_factory=lambda: os.environ.get("BOOTSTRAP_ADMIN_TOKEN", "").strip())
    secret_key: str = field(default_factory=lambda: os.environ.get("SECRET_KEY", "").strip())
    git_sync_interval_s: int = field(default_factory=lambda: int(os.environ.get("GIT_SYNC_INTERVAL_S", "300")))
    max_report_bytes: int = field(default_factory=lambda: int(os.environ.get("MAX_REPORT_BYTES", str(5 * 1024 * 1024))))
    max_default_body_bytes: int = field(default_factory=lambda: int(os.environ.get("MAX_DEFAULT_BODY_BYTES", "65536")))

    def __post_init__(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        _safe_chmod(self.data_dir, 0o700)
        (self.data_dir / "reports").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "patches").mkdir(parents=True, exist_ok=True)
        if not self.secret_key:
            self.secret_key = _load_or_create_secret(self.data_dir / "secret_key.txt")
        if self.disable_bootstrap_auth:
            self.bootstrap_admin_token = ""
        elif self.bootstrap_admin_token:
            if len(self.bootstrap_admin_token) < 16:
                raise ValueError("BOOTSTRAP_ADMIN_TOKEN must be at least 16 characters")
        else:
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

    @property
    def bootstrap_enabled(self) -> bool:
        return bool(not self.disable_bootstrap_auth and self.bootstrap_admin_token)
