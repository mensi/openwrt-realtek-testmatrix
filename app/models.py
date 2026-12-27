from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class DeviceInfo(BaseModel):
    slug: str | None = None
    board_name: str = ""
    display_name: str = ""
    soc_family: str = "unknown"
    soc_model: str = ""
    system_type: str = ""


class CherryPickInput(BaseModel):
    patch_id: str | None = None
    orig_sha: str | None = None
    subject: str = Field(..., min_length=1, max_length=300)
    author_name: str | None = None
    authored_at: str | None = None
    pr_number: int | None = None
    git_ref: str | None = None
    note: str | None = None
    patch: str | None = None


class TargetInput(BaseModel):
    base_commit: str = Field(..., min_length=7, max_length=40)
    cherry_picks: list[CherryPickInput] = Field(default_factory=list)
    dirty_tree: bool = False


class RunMetaInput(BaseModel):
    suite_version: str = ""
    scripts_md5: str = ""
    started_at: str = ""
    finished_at: str = ""
    uptime_s: int | None = None
    kernel: str = ""
    openwrt_revision: str = ""
    openwrt_target: str = ""
    loops: int | None = None
    ports: str = ""
    is_partial: bool = False
    selected_tests: str = ""


class CaseResultInput(BaseModel):
    verdict: str
    name: str
    detail: str = ""
    checks: list[str] = Field(default_factory=list)


class TestCountsInput(BaseModel):
    pass_count: int = Field(0, alias="pass")
    fail_count: int = Field(0, alias="fail")
    skip_count: int = Field(0, alias="skip")
    note_count: int = Field(0, alias="note")

    model_config = {"populate_by_name": True}


class TestFlagsInput(BaseModel):
    kernel: int | None = 0
    left: int = 0
    timed_out: bool = False


class TestResultInput(BaseModel):
    id: str = Field(..., min_length=1, max_length=120)
    status: Literal["ok", "fail", "skip", "abort"]
    raw_result: str = ""
    counts: TestCountsInput = Field(default_factory=TestCountsInput)
    flags: TestFlagsInput = Field(default_factory=TestFlagsInput)
    duration_s: int | None = None
    cases: list[CaseResultInput] = Field(default_factory=list)
    kernel_warnings: list[str] = Field(default_factory=list)
    leftover_diff: list[str] = Field(default_factory=list)
    log_txt: str | None = None
    dmesg_txt: str | None = None
    left_txt: str | None = None


class ReportSubmission(BaseModel):
    schema_version: int = 1
    device: DeviceInfo
    target: TargetInput
    run: RunMetaInput = Field(default_factory=RunMetaInput)
    tests: list[TestResultInput] = Field(..., min_length=1)
    extra: dict[str, Any] = Field(default_factory=dict)


class TokenCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)


class BootstrapLoginRequest(BaseModel):
    token: str = Field(..., min_length=1)


class UserAdminUpdate(BaseModel):
    is_approved: bool | None = None
    is_admin: bool | None = None


class CherryPickUpdate(BaseModel):
    pr_number: int | None = None
    git_ref: str | None = None
    note: str | None = None
