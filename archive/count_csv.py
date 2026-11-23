"""Count-list (清点 CSV) parsing for archive re-splice corrections.

The uploaded CSV has one header row and then one row per re-spliced piece:

    原卷起帧,档案起帧,帧数
    0,20,10

Every row states that the original-reel frame interval
``[原卷起帧, 原卷起帧+帧数)`` now physically sits at the archive interval
``[档案起帧, 档案起帧+帧数)``.  Only the three numeric columns are read; the
reel itself comes from the archive reel page where the correction is opened.

Column order is fixed, but common header aliases (Chinese or English) are
accepted.  As with the edit-list parser, the whole file is validated before
anything touches the database and all problems are reported together.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from .core import MAX_FRAME, MAX_ROWS, SubmissionError

HEADER_ALIASES = {
    "orig_start": {
        "原卷起帧",
        "原卷起始帧",
        "原卷起",
        "原卷帧",
        "orig_start",
        "source_start",
        "start",
        "in",
        "in_frame",
    },
    "arch_start": {
        "档案起帧",
        "档案起始帧",
        "档案起",
        "档案帧",
        "arch_start",
        "archive_start",
        "dest",
        "dest_start",
    },
    "frame_count": {
        "帧数",
        "长度",
        "帧长",
        "frame_count",
        "count",
        "frames",
        "duration",
    },
}

MAX_UPLOAD_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class CorrectionRow:
    row_index: int
    orig_start: int
    arch_start: int
    frame_count: int

    @property
    def orig_end(self) -> int:
        return self.orig_start + self.frame_count

    @property
    def arch_end(self) -> int:
        return self.arch_start + self.frame_count


def _norm_header(value: str) -> str:
    return (
        (value or "")
        .strip()
        .strip("﻿")
        .replace(" ", "")
        .replace("_", "")
        .lower()
    )


def _header_map(header) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for index, cell in enumerate(header):
        key = _norm_header(cell)
        if not key:
            continue
        for field, aliases in HEADER_ALIASES.items():
            if key in {_norm_header(a) for a in aliases} and field not in mapping:
                mapping[field] = index
    missing = [f for f in HEADER_ALIASES if f not in mapping]
    if missing:
        labels = {
            "orig_start": "原卷起帧",
            "arch_start": "档案起帧",
            "frame_count": "帧数",
        }
        raise SubmissionError(
            "CSV 表头缺少列: " + "、".join(labels[f] for f in missing)
        )
    return mapping


def _parse_int(value, line_no: int, label: str) -> int:
    text = (value or "").strip()
    if text == "":
        raise SubmissionError(f"第 {line_no} 行{label}为空")
    try:
        number = int(text, 10)
    except ValueError:
        raise SubmissionError(
            f"第 {line_no} 行{label}不是整数: {text!r}"
        ) from None
    if number < 0:
        raise SubmissionError(f"第 {line_no} 行{label}不能为负数")
    if number > MAX_FRAME:
        raise SubmissionError(f"第 {line_no} 行{label}超出允许范围")
    return number


def parse_count_csv(data: bytes | str) -> list[CorrectionRow]:
    """Parse count-list bytes/text into validated correction rows."""
    if isinstance(data, bytes):
        if len(data) > MAX_UPLOAD_BYTES:
            raise SubmissionError(
                f"CSV 文件过大（上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB）"
            )
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise SubmissionError("CSV 无法解码，请使用 UTF-8 或 GB18030 编码")
    else:
        text = data
    if not text.strip():
        raise SubmissionError("CSV 文件为空")

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:  # pragma: no cover - guarded by the empty check
        raise SubmissionError("CSV 文件为空") from None
    mapping = _header_map(header)

    rows: list[CorrectionRow] = []
    problems: list[str] = []
    for line_no, record in enumerate(reader, start=2):
        if not any((cell or "").strip() for cell in record):
            continue
        if len(record) < len(header):
            problems.append(
                f"第 {line_no} 行列数不足（{len(record)} < {len(header)}）"
            )
            continue
        try:
            orig_start = _parse_int(
                record[mapping["orig_start"]], line_no, "原卷起帧"
            )
            arch_start = _parse_int(
                record[mapping["arch_start"]], line_no, "档案起帧"
            )
            frame_count = _parse_int(
                record[mapping["frame_count"]], line_no, "帧数"
            )
        except SubmissionError as exc:
            problems.extend(exc.messages)
            continue
        if frame_count <= 0:
            problems.append(f"第 {line_no} 行帧数必须大于 0")
            continue
        if orig_start + frame_count > MAX_FRAME or arch_start + frame_count > MAX_FRAME:
            problems.append(f"第 {line_no} 行帧段超出允许范围")
            continue
        rows.append(
            CorrectionRow(
                row_index=len(rows) + 1,
                orig_start=orig_start,
                arch_start=arch_start,
                frame_count=frame_count,
            )
        )
        if len(rows) > MAX_ROWS:
            problems.append(f"CSV 行数过多（上限 {MAX_ROWS} 行）")
            break

    if problems:
        raise SubmissionError(problems)
    if not rows:
        raise SubmissionError("CSV 中没有有效的清点记录")
    return rows
