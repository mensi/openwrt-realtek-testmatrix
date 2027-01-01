from __future__ import annotations

import datetime
import gzip
import io
import json
import re
import tarfile
import zlib
from pathlib import PurePosixPath
from typing import Any

from app.models import (
    RESERVED_JS_NAMES,
    CaseResultInput,
    CherryPickInput,
    DeviceInfo,
    ReportSubmission,
    RunMetaInput,
    TargetInput,
    TestCountsInput,
    TestFlagsInput,
    TestResultInput,
)

MAX_DECOMPRESSED_TAR_BYTES = 16 * 1024 * 1024
MAX_RAW_FILE_BYTES = 2 * 1024 * 1024
MAX_TOTAL_EXTRACTED_BYTES = 16 * 1024 * 1024
MAX_TAR_MEMBERS = 500
MAX_LOG_BYTES = 65536
MAX_CASES_PER_TEST = 500
MAX_CHECKS_PER_CASE = 100
MAX_TESTS_PER_REPORT = 256
_GZIP_CHUNK_BYTES = 65536

TEST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}\Z")
INFO_LINE_RE = re.compile(r"^([A-Z0-9_]+)=(?:'([^']*)'|\"([^\"]*)\"|(.*))\Z")
CASE_RE = re.compile(r"^(PASS|FAIL|SKIP|NOTE|ABORT): (.*)$")
SUBCHECK_RE = re.compile(r"^      - (.*)$")
RESULTS_ROW_RE = re.compile(
    r"^([a-z0-9][a-z0-9_-]*)\s+\S+\s+\S+\s+\S+\s+"
    r"(\d+|-)\s+(\d+|-)\s+(\d+|-)\s+(\d+|-)\s+"
    r"(\d+|\?|-)\s+(\d+|-)\s+(\d+|-)\s+(.+)$"
)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
KBAD_RE = re.compile(
    r"WARNING:|BUG:|Oops|Call Trace|refcount|use-after-free|"
    r"possible (?:circular|recursive)|inconsistent lock state|"
    r"blocked for more than|rcu[^\n]{0,120}stall|unregister_netdevice: waiting"
)
FIXED_METADATA_FILES = frozenset({"info", "results", "DONE", "total", "results.json"})
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}\Z")


def _strip_ctrl(text: str) -> str:
    return CTRL_RE.sub("", ANSI_RE.sub("", text))


def _trim_text(text: str, limit: int = MAX_LOG_BYTES) -> str:
    cleaned = _strip_ctrl(text)
    raw = cleaned.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        return cleaned
    head = raw[: limit // 2].decode("utf-8", errors="ignore")
    tail = raw[-(limit // 2) :].decode("utf-8", errors="ignore")
    return f"{head}\n... [truncated {len(raw) - limit} bytes] ...\n{tail}"


def _valid_timestamp(ts: str) -> str:
    val = _strip_ctrl(ts).strip()
    if not val:
        return ""
    norm = val.replace(" ", "T")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    elif not re.search(r"[+-]\d{2}:?\d{2}\Z", norm):
        norm += "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(norm)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    dt = dt.astimezone(datetime.timezone.utc)
    if dt.year < 2020:
        return ""
    max_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=10)
    if dt > max_dt:
        return ""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _infer_soc(system_type: str, target: str) -> tuple[str, str]:
    text = f"{system_type} {target}".upper()
    m = re.search(r"(RTL(?:838|839|930|931)[0-9A-Z]*)", text)
    model = m.group(1) if m else ""
    for prefix, fam in (
        ("RTL838", "RTL838x"),
        ("RTL839", "RTL839x"),
        ("RTL930", "RTL930x"),
        ("RTL931", "RTL931x"),
    ):
        if prefix in text:
            return fam, model
    return "unknown", model


def _extract_rev_sha(rev: str) -> str:
    m = re.search(r"-([0-9a-f]{7,40})\b", rev or "", re.IGNORECASE)
    return m.group(1).lower() if m else ""


def _parse_int_or_none(token: str) -> int | None:
    if token in ("-", "?", ""):
        return None
    return int(token)


def _status_from_raw_result(raw_result: str) -> str:
    if raw_result == "ok":
        return "ok"
    if raw_result.startswith("SKIP"):
        return "skip"
    if raw_result.startswith("ABORT"):
        return "abort"
    return "fail"


def _bounded_decompress_if_gzip(raw_bytes: bytes) -> bytes:
    if len(raw_bytes) < 2 or raw_bytes[:2] != b"\x1f\x8b":
        return raw_bytes
    chunks: list[bytes] = []
    total = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gz:
            while True:
                chunk = gz.read(_GZIP_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DECOMPRESSED_TAR_BYTES:
                    raise ValueError(
                        f"Decompressed archive exceeds limit of {MAX_DECOMPRESSED_TAR_BYTES} bytes"
                    )
                chunks.append(chunk)
    except ValueError:
        raise
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError(f"Invalid gzip archive: {exc}") from exc
    out = b"".join(chunks)
    chunks.clear()
    return out


def _is_whitelisted_filename(name: str) -> bool:
    if name in FIXED_METADATA_FILES:
        return True
    for ext in (".txt", ".dmesg", ".left"):
        if name.endswith(ext):
            tid = name[: -len(ext)]
            if tid == "run" or tid.lower() in RESERVED_JS_NAMES:
                return False
            return bool(TEST_ID_RE.match(tid))
    return False


def extract_log_files_from_archive(raw_bytes: bytes) -> dict[str, bytes]:
    if not raw_bytes:
        raise ValueError("Archive is empty")
    tar_bytes = _bounded_decompress_if_gzip(raw_bytes)

    raw_entries: dict[str, bytes] = {}
    member_count = 0
    total_extracted = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tar:
            for member in tar:
                member_count += 1
                if member_count > MAX_TAR_MEMBERS:
                    raise ValueError(f"Archive exceeds maximum member limit ({MAX_TAR_MEMBERS})")
                orig_name = member.name
                if "\x00" in orig_name:
                    raise ValueError("Archive contains unsafe path with NUL byte")
                norm = orig_name.replace("\\", "/")
                parts = PurePosixPath(norm).parts
                if ".." in parts:
                    raise ValueError(f"Archive contains unsafe path: {orig_name!r}")
                if not member.isreg():
                    continue
                while norm.startswith("./") or norm.startswith("/"):
                    norm = norm[2:] if norm.startswith("./") else norm[1:]
                if not norm:
                    continue
                if member.size < 0 or member.size > MAX_RAW_FILE_BYTES:
                    raise ValueError(
                        f"Archive member {norm!r} exceeds limit of {MAX_RAW_FILE_BYTES} bytes"
                    )
                f = tar.extractfile(member)
                if f is None:
                    continue
                data = f.read(MAX_RAW_FILE_BYTES + 1)
                if len(data) > MAX_RAW_FILE_BYTES:
                    raise ValueError(
                        f"Archive member {norm!r} exceeds limit of {MAX_RAW_FILE_BYTES} bytes"
                    )
                total_extracted += len(data)
                if total_extracted > MAX_TOTAL_EXTRACTED_BYTES:
                    raise ValueError(
                        f"Archive exceeds total extracted limit ({MAX_TOTAL_EXTRACTED_BYTES} bytes)"
                    )
                raw_entries[norm] = data
    except ValueError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ValueError(f"Invalid tar archive: {exc}") from exc
    finally:
        del tar_bytes

    if not raw_entries:
        return {}

    # Strip a single common top-level directory (e.g. "realtek-tests/")
    prefixes = {n.split("/", 1)[0] for n in raw_entries if "/" in n}
    if len(prefixes) == 1 and all("/" in n for n in raw_entries):
        prefix = next(iter(prefixes)) + "/"
        raw_entries = {n[len(prefix) :]: data for n, data in raw_entries.items()}

    files: dict[str, bytes] = {}
    for name, data in raw_entries.items():
        if "/" in name:
            continue
        if _is_whitelisted_filename(name):
            files[name] = data
    return files


def parse_info_file(text: str) -> dict[str, str]:
    info: dict[str, str] = {}
    for line in _strip_ctrl(text).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = INFO_LINE_RE.match(line)
        if not m:
            continue
        key = m.group(1)
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else (m.group(4) or ""))
        info[key] = val.strip()
    return info


def parse_done_file(text: str) -> tuple[str, int | None]:
    clean = _strip_ctrl(text).strip()
    finished_at = ""
    uptime_s: int | None = None
    m_dt = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", clean)
    if m_dt:
        finished_at = _valid_timestamp(m_dt.group(1))
    m_up = re.search(r"\bup (\d+)", clean)
    if m_up:
        uptime_s = int(m_up.group(1))
    return finished_at, uptime_s


def parse_results_file(text: str) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for line in _strip_ctrl(text).splitlines():
        m = RESULTS_ROW_RE.match(line.strip())
        if not m:
            continue
        tid = m.group(1)
        if tid.lower() in RESERVED_JS_NAMES or not TEST_ID_RE.match(tid):
            continue
        p_cnt = _parse_int_or_none(m.group(2)) or 0
        f_cnt = _parse_int_or_none(m.group(3)) or 0
        s_cnt = _parse_int_or_none(m.group(4)) or 0
        n_cnt = _parse_int_or_none(m.group(5)) or 0
        k_cnt = _parse_int_or_none(m.group(6))
        l_cnt = _parse_int_or_none(m.group(7)) or 0
        dur_s = _parse_int_or_none(m.group(8))
        raw_res = _strip_ctrl(m.group(9)).strip()
        if raw_res.endswith(", from before"):
            raw_res = raw_res[: -len(", from before")].strip()
        rows[tid] = {
            "id": tid,
            "status": _status_from_raw_result(raw_res),
            "raw_result": raw_res[:160],
            "counts": {"pass": p_cnt, "fail": f_cnt, "skip": s_cnt, "note": n_cnt},
            "flags": {
                "kernel": k_cnt,
                "left": l_cnt,
                "timed_out": "TIME" in raw_res,
            },
            "duration_s": dur_s,
        }
    return rows


def parse_cases(txt: str) -> list[CaseResultInput]:
    cases: list[dict[str, Any]] = []
    for line in _strip_ctrl(txt).splitlines():
        m = CASE_RE.match(line)
        if m:
            if len(cases) >= MAX_CASES_PER_TEST:
                break
            verdict, rest = m.group(1), m.group(2)
            if verdict in ("PASS", "FAIL"):
                parts = re.split(r"  +", rest, maxsplit=1)
                name = parts[0].strip()[:240]
                detail = parts[1].strip()[:300] if len(parts) > 1 else ""
            else:
                name = rest.strip()[:240]
                detail = ""
            cases.append({"verdict": verdict, "name": name, "detail": detail, "checks": []})
            continue
        sm = SUBCHECK_RE.match(line)
        if sm and cases and len(cases[-1]["checks"]) < MAX_CHECKS_PER_CASE:
            cases[-1]["checks"].append(sm.group(1).strip()[:500])
    return [CaseResultInput.model_validate(c) for c in cases]


def _reconstruct_test_from_logs(
    tid: str,
    txt: str,
    dmesg: str,
    left: str,
    cases: list[CaseResultInput],
) -> TestResultInput:
    p_cnt = sum(1 for c in cases if c.verdict == "PASS")
    f_cnt = sum(1 for c in cases if c.verdict == "FAIL")
    s_cnt = sum(1 for c in cases if c.verdict == "SKIP")
    n_cnt = sum(1 for c in cases if c.verdict == "NOTE")
    has_abort = any(c.verdict == "ABORT" for c in cases)

    kwarns = [_strip_ctrl(ln)[:400] for ln in dmesg.splitlines() if KBAD_RE.search(ln[:1024])][:20]
    left_lines = [_strip_ctrl(ln)[:400] for ln in left.splitlines() if ln.strip()][:30]

    raw_res = "ok"
    if p_cnt == 0 and s_cnt > 0:
        first_skip = next((c.name for c in cases if c.verdict == "SKIP"), "")
        raw_res = f"SKIP ({first_skip[:64]})" if first_skip else "SKIP"
    if left_lines:
        raw_res = "LEFT"
    if p_cnt + f_cnt + s_cnt == 0:
        raw_res = "ABORT"
    if f_cnt > 0:
        raw_res = "FAIL"
    if has_abort:
        first_ab = next((c.name for c in cases if c.verdict == "ABORT"), "")
        raw_res = f"ABORT ({first_ab[:64]})" if first_ab else "ABORT"
    if kwarns:
        raw_res = f"KERNEL, {raw_res}"

    return TestResultInput(
        id=tid,
        status=_status_from_raw_result(raw_res),  # type: ignore[arg-type]
        raw_result=raw_res[:160],
        counts=TestCountsInput(**{"pass": p_cnt, "fail": f_cnt, "skip": s_cnt, "note": n_cnt}),
        flags=TestFlagsInput(kernel=len(kwarns), left=len(left_lines), timed_out=False),
        duration_s=None,
        cases=cases,
        kernel_warnings=kwarns,
        leftover_diff=left_lines,
        log_txt=_trim_text(txt) if txt else None,
        dmesg_txt=_trim_text(dmesg) if dmesg else None,
        left_txt=_trim_text(left) if left else None,
    )


def _parse_suite_version(raw_tests: str) -> tuple[str, str]:
    clean = raw_tests.strip()[:512]
    if not clean:
        return "", ""
    if clean.endswith(")") and "(sum " in clean:
        left, right = clean.rsplit("(sum ", 1)
        md5_part = right[:-1].strip()
        if re.fullmatch(r"[0-9a-fA-F]{6,64}", md5_part):
            return left.strip()[:120], md5_part.lower()
    return clean[:120], ""


def _build_cherry_picks(pr_numbers: list[int] | None, note: str | None) -> list[CherryPickInput]:
    clean_note = _strip_ctrl(note).strip()[:500] if note else None
    prs = list(dict.fromkeys(pr_numbers or []))
    if prs:
        return [
            CherryPickInput(
                patch_id=f"pr-{n}",
                pr_number=n,
                subject=f"OpenWrt PR #{n}",
                note=clean_note,
            )
            for n in prs
        ]
    if clean_note:
        return [
            CherryPickInput(
                subject=clean_note[:300],
                note=clean_note,
            )
        ]
    return []


def _parse_legacy_results_json(
    files: dict[str, bytes],
    *,
    base_commit: str | None,
    pr_numbers: list[int] | None,
    note: str | None,
    device_slug: str | None,
    device_name: str | None,
    board_name: str | None,
    soc_family: str | None,
    soc_model: str | None,
    dirty: bool,
) -> tuple[ReportSubmission, list[str]] | None:
    raw = files.get("results.json")
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    warnings: list[str] = ["Parsed from legacy results.json"]
    dev_raw = data.get("device") if isinstance(data.get("device"), dict) else {}
    rel_raw = data.get("openwrt_release") if isinstance(data.get("openwrt_release"), dict) else {}
    sys_type = _strip_ctrl(str(dev_raw.get("system_type") or ""))
    rev = _strip_ctrl(str(rel_raw.get("revision") or ""))
    target_str = _strip_ctrl(str(rel_raw.get("target") or ""))
    inf_fam, inf_model = _infer_soc(sys_type, target_str)

    resolved_base = (base_commit or "").strip().lower() or _extract_rev_sha(rev)
    if not resolved_base or not HEX_SHA_RE.match(resolved_base):
        raise ValueError(
            "Could not determine OpenWrt base commit from archive; pass ?base_commit=<sha>"
        )

    raw_tests = data.get("tests")
    if not isinstance(raw_tests, list):
        raise ValueError("Invalid tests list in legacy results.json")
    tests_in: list[TestResultInput] = []
    seen_ids: set[str] = set()
    for entry in raw_tests:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get("id") or "")
        if tid.lower() in RESERVED_JS_NAMES or not TEST_ID_RE.match(tid):
            continue
        if tid in seen_ids:
            continue
        if len(tests_in) >= MAX_TESTS_PER_REPORT:
            raise ValueError(f"Archive exceeds maximum of {MAX_TESTS_PER_REPORT} tests")
        seen_ids.add(tid)
        txt = files.get(f"{tid}.txt", b"").decode("utf-8", errors="replace")
        dmesg = files.get(f"{tid}.dmesg", b"").decode("utf-8", errors="replace")
        left = files.get(f"{tid}.left", b"").decode("utf-8", errors="replace")
        t_dict = dict(entry)
        if txt and not t_dict.get("log_txt"):
            t_dict["log_txt"] = _trim_text(txt)
        if dmesg and not t_dict.get("dmesg_txt"):
            t_dict["dmesg_txt"] = _trim_text(dmesg)
        if left and not t_dict.get("left_txt"):
            t_dict["left_txt"] = _trim_text(left)
        tests_in.append(TestResultInput.model_validate(t_dict))

    if not tests_in:
        raise ValueError("No valid test results found in legacy results.json")

    finished_at = _valid_timestamp(str(data.get("finished_at") or ""))
    if not finished_at:
        finished_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    sub = ReportSubmission(
        schema_version=1,
        device=DeviceInfo(
            slug=device_slug or None,
            board_name=(board_name or str(dev_raw.get("board_name") or ""))[:160],
            display_name=(device_name or str(dev_raw.get("model") or dev_raw.get("board_name") or ""))[:160],
            soc_family=(soc_family or inf_fam)[:32],
            soc_model=(soc_model or inf_model)[:64],
            system_type=sys_type[:160],
        ),
        target=TargetInput(
            base_commit=resolved_base,
            cherry_picks=_build_cherry_picks(pr_numbers, note),
            dirty_tree=dirty,
        ),
        run=RunMetaInput(
            suite_version=_strip_ctrl(str(data.get("suite_version") or ""))[:120],
            scripts_md5=_strip_ctrl(str(data.get("scripts_md5") or ""))[:64],
            started_at=_valid_timestamp(str(data.get("started_at") or "")),
            finished_at=finished_at,
            uptime_s=data.get("uptime_s") if isinstance(data.get("uptime_s"), int) else None,
            kernel=_strip_ctrl(str(data.get("kernel") or ""))[:120],
            openwrt_revision=rev[:120],
            openwrt_target=target_str[:120],
            loops=data.get("loops") if isinstance(data.get("loops"), int) else None,
            ports=_strip_ctrl(str(data.get("ports") or ""))[:200],
            is_partial=bool(data.get("is_partial")) or len(tests_in) < 20,
            selected_tests=_strip_ctrl(str(data.get("selected_tests") or ""))[:4000],
        ),
        tests=tests_in,
    )
    return sub, warnings


def parse_log_archive(
    raw_bytes: bytes,
    *,
    known_order: list[str] | None = None,
    base_commit: str | None = None,
    pr_numbers: list[int] | None = None,
    note: str | None = None,
    device_slug: str | None = None,
    device_name: str | None = None,
    board_name: str | None = None,
    soc_family: str | None = None,
    soc_model: str | None = None,
    dirty: bool = False,
) -> tuple[ReportSubmission, list[str]]:
    files = extract_log_files_from_archive(raw_bytes)
    if not files:
        raise ValueError("Archive contains no recognized run-all.sh log files")

    has_info = "info" in files
    has_results = "results" in files
    if not has_info and not has_results and "results.json" in files:
        legacy = _parse_legacy_results_json(
            files,
            base_commit=base_commit,
            pr_numbers=pr_numbers,
            note=note,
            device_slug=device_slug,
            device_name=device_name,
            board_name=board_name,
            soc_family=soc_family,
            soc_model=soc_model,
            dirty=dirty,
        )
        if legacy is not None:
            return legacy

    warnings: list[str] = []
    info: dict[str, str] = {}
    if has_info:
        info = parse_info_file(files["info"].decode("utf-8", errors="replace"))
    else:
        warnings.append("Missing info file; device and revision inferred from overrides")

    results_rows: dict[str, dict[str, Any]] = {}
    if has_results:
        results_rows = parse_results_file(files["results"].decode("utf-8", errors="replace"))

    done_finished = ""
    uptime_s: int | None = None
    if "DONE" in files:
        done_finished, uptime_s = parse_done_file(files["DONE"].decode("utf-8", errors="replace"))

    started_at = _valid_timestamp(info.get("START", ""))
    if info.get("START") and not started_at:
        warnings.append("Ignored invalid/unsynced switch START timestamp (<2020)")
    finished_at = done_finished
    if not finished_at:
        finished_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    suite_version, scripts_md5 = _parse_suite_version(info.get("TESTS", ""))
    ports = _strip_ctrl(info.get("PORTS", "")).strip()
    loops = (len(ports.split()) // 2) if ports else None
    if loops is not None and loops > 16:
        loops = 16
    selected_tests = _strip_ctrl(info.get("ONLY", "")).strip()
    rev = _strip_ctrl(info.get("DISTRIB_REVISION", "")).strip()
    openwrt_target = _strip_ctrl(info.get("DISTRIB_TARGET", "")).strip()
    sys_type = _strip_ctrl(info.get("SOC", "")).strip()
    inf_fam, inf_model = _infer_soc(sys_type, openwrt_target)

    resolved_base = (base_commit or "").strip().lower() or _extract_rev_sha(rev)
    if not resolved_base or not HEX_SHA_RE.match(resolved_base):
        raise ValueError(
            "Could not determine OpenWrt base commit from archive; pass ?base_commit=<sha>"
        )

    # Union test IDs from results (preserving order) and *.txt logs (ordered by catalog then alpha)
    txt_ids = sorted(name[:-4] for name in files if name.endswith(".txt"))
    order_index = {tid: idx for idx, tid in enumerate(known_order or [])}
    txt_ids.sort(key=lambda t: (order_index.get(t, 10_000), t))

    ordered_ids: list[str] = list(results_rows.keys())
    seen = set(ordered_ids)
    for tid in txt_ids:
        if tid not in seen:
            ordered_ids.append(tid)
            seen.add(tid)

    if not ordered_ids:
        raise ValueError("Archive contains no test results or per-test .txt logs")
    if len(ordered_ids) > MAX_TESTS_PER_REPORT:
        raise ValueError(f"Archive exceeds maximum of {MAX_TESTS_PER_REPORT} tests")

    tests_out: list[TestResultInput] = []
    for tid in ordered_ids:
        txt = files.get(f"{tid}.txt", b"").decode("utf-8", errors="replace")
        dmesg = files.get(f"{tid}.dmesg", b"").decode("utf-8", errors="replace")
        left = files.get(f"{tid}.left", b"").decode("utf-8", errors="replace")
        cases = parse_cases(txt) if txt else []

        row = results_rows.get(tid)
        if row is not None:
            kwarns = [_strip_ctrl(ln)[:400] for ln in dmesg.splitlines() if KBAD_RE.search(ln[:1024])][:20]
            left_lines = [_strip_ctrl(ln)[:400] for ln in left.splitlines() if ln.strip()][:30]
            tests_out.append(
                TestResultInput(
                    id=tid,
                    status=row["status"],
                    raw_result=row["raw_result"],
                    counts=TestCountsInput(**row["counts"]),
                    flags=TestFlagsInput(**row["flags"]),
                    duration_s=row["duration_s"],
                    cases=cases,
                    kernel_warnings=kwarns,
                    leftover_diff=left_lines,
                    log_txt=_trim_text(txt) if txt else None,
                    dmesg_txt=_trim_text(dmesg) if dmesg else None,
                    left_txt=_trim_text(left) if left else None,
                )
            )
        else:
            tests_out.append(_reconstruct_test_from_logs(tid, txt, dmesg, left, cases))

    total_expected: int | None = None
    if "total" in files:
        total_raw = _strip_ctrl(files["total"].decode("utf-8", errors="replace")).strip()
        if total_raw.isdigit():
            total_expected = int(total_raw)

    is_partial = bool(selected_tests) or len(tests_out) < 20 or (
        total_expected is not None and len(tests_out) < total_expected
    )

    resolved_board = (board_name or info.get("BOARD", "")).strip()
    resolved_model = (device_name or info.get("MODEL", "") or resolved_board).strip()

    sub = ReportSubmission(
        schema_version=1,
        device=DeviceInfo(
            slug=(device_slug or "").strip() or None,
            board_name=resolved_board[:160],
            display_name=resolved_model[:160],
            soc_family=(soc_family or inf_fam).strip()[:32],
            soc_model=(soc_model or inf_model).strip()[:64],
            system_type=sys_type[:160],
        ),
        target=TargetInput(
            base_commit=resolved_base,
            cherry_picks=_build_cherry_picks(pr_numbers, note),
            dirty_tree=dirty,
        ),
        run=RunMetaInput(
            suite_version=suite_version,
            scripts_md5=scripts_md5,
            started_at=started_at,
            finished_at=finished_at,
            uptime_s=uptime_s,
            kernel=_strip_ctrl(info.get("KERNEL", "")).strip()[:120],
            openwrt_revision=rev[:120],
            openwrt_target=openwrt_target[:120],
            loops=loops,
            ports=ports[:200],
            is_partial=is_partial,
            selected_tests=selected_tests[:4000],
        ),
        tests=tests_out,
    )
    return sub, warnings
