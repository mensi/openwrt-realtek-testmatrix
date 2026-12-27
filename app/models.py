from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

RESERVED_JS_NAMES = frozenset(
    {"__proto__", "proto", "prototype", "constructor", "tostring", "valueof", "hasownproperty"}
)


class DeviceInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slug: str | None = Field(None, max_length=120)
    board_name: str = Field("", max_length=160)
    display_name: str = Field("", max_length=160)
    soc_family: str = Field("unknown", max_length=32)
    soc_model: str = Field("", max_length=64)
    system_type: str = Field("", max_length=160)


class CherryPickInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    patch_id: str | None = Field(None, max_length=64)
    orig_sha: str | None = Field(None, pattern=r"^[0-9a-fA-F]{7,40}\z")
    subject: str = Field(..., min_length=1, max_length=300)
    author_name: str | None = Field(None, max_length=160)
    authored_at: str | None = Field(None, max_length=64)
    pr_number: int | None = Field(None, ge=1, le=10_000_000)
    git_ref: str | None = Field(None, max_length=200)
    note: str | None = Field(None, max_length=500)
    patch: str | None = Field(None, max_length=1_000_000)


class TargetInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    base_commit: str = Field(..., pattern=r"^[0-9a-fA-F]{7,40}\z")
    cherry_picks: list[CherryPickInput] = Field(default_factory=list, max_length=32)
    dirty_tree: bool = False


class RunMetaInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    suite_version: str = Field("", max_length=120)
    scripts_md5: str = Field("", max_length=64)
    started_at: str = Field("", max_length=64)
    finished_at: str = Field("", max_length=64)
    uptime_s: int | None = Field(None, ge=0)
    kernel: str = Field("", max_length=120)
    openwrt_revision: str = Field("", max_length=120)
    openwrt_target: str = Field("", max_length=120)
    loops: int | None = Field(None, ge=0, le=16)
    ports: str = Field("", max_length=200)
    is_partial: bool = False
    selected_tests: str = Field("", max_length=4000)


class CaseResultInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    verdict: str = Field(..., min_length=1, max_length=16)
    name: str = Field(..., max_length=240)
    detail: str = Field("", max_length=300)
    checks: list[str] = Field(default_factory=list, max_length=100)


class TestCountsInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    pass_count: int = Field(0, alias="pass", ge=0, le=100_000)
    fail_count: int = Field(0, alias="fail", ge=0, le=100_000)
    skip_count: int = Field(0, alias="skip", ge=0, le=100_000)
    note_count: int = Field(0, alias="note", ge=0, le=100_000)


class TestFlagsInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kernel: int | None = Field(0, ge=0, le=100_000)
    left: int = Field(0, ge=0, le=100_000)
    timed_out: bool = False


class TestResultInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., pattern=r"^[a-z0-9][a-z0-9_-]{0,63}\z")
    status: Literal["ok", "fail", "skip", "abort"]
    raw_result: str = Field("", max_length=160)
    counts: TestCountsInput = Field(default_factory=TestCountsInput)
    flags: TestFlagsInput = Field(default_factory=TestFlagsInput)
    duration_s: int | None = Field(None, ge=0, le=86400)
    cases: list[CaseResultInput] = Field(default_factory=list, max_length=500)
    kernel_warnings: list[str] = Field(default_factory=list, max_length=100)
    leftover_diff: list[str] = Field(default_factory=list, max_length=100)
    log_txt: str | None = Field(None, max_length=131_072)
    dmesg_txt: str | None = Field(None, max_length=131_072)
    left_txt: str | None = Field(None, max_length=131_072)

    @field_validator("id")
    @classmethod
    def _reject_reserved_test_id(cls, v: str) -> str:
        if v.lower() in RESERVED_JS_NAMES:
            raise ValueError(f"Reserved test id: {v!r}")
        return v


class ReportSubmission(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = Field(1, ge=1, le=10)
    device: DeviceInfo
    target: TargetInput
    run: RunMetaInput = Field(default_factory=RunMetaInput)
    tests: list[TestResultInput] = Field(..., min_length=1, max_length=256)


class TokenCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=80)


class BootstrapLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(..., min_length=1, max_length=256)


class UserAdminUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_approved: bool | None = None
    is_admin: bool | None = None


class CherryPickUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pr_number: int | None = Field(None, ge=1, le=10_000_000)
    git_ref: str | None = Field(None, max_length=200)
    note: str | None = Field(None, max_length=500)
