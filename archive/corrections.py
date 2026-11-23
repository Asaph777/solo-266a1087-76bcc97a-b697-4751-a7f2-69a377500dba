"""Re-splice correction (清点更正) planning and commit logic.

A correction repairs the coverage index of one archive reel after the film
has been re-spliced physically.  The curator selects one contiguous range of
already archived frames ``[sel_start, sel_end)`` and uploads a count list
stating, in frame intervals, which original-reel frames now occupy which
archive frames inside that range.

Rules implemented here
----------------------
* The count list must tile the *selected archive range* exactly: no gaps, no
  overlaps, no frame outside the selection.
* The original-reel frames it names must be exactly the frames the coverage
  index currently maps into that range, each used once.  A re-splice only
  permutes existing frames; it never introduces, drops or copies frames.
* Only the selected range changes.  Index rows outside it keep their archive
  position, and the reel tail never moves.
* Check and commit are two stages.  The check stage snapshots the index
  fingerprint.  At commit the fingerprint is recomputed; a mismatch (another
  submission changed the reel) rejects the manifest with a "re-check" error.
  Plain tail appends do not touch the selected range, so their fingerprint
  portion still matches and the commit goes through.
* The first-copy order follows the *original* frames.  When an index row is
  split or moved, its ``created_order_id`` is carried over.
* Orders whose retrieval plan intersects the corrected original range are
  rebuilt inside the same transaction.  Any failure rolls everything back,
  leaving index and orders untouched.
* All arithmetic is on half-open intervals ``[start, start + count)``; no
  code iterates over individual frames.
"""

from __future__ import annotations

import bisect
import hashlib
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .core import SubmissionError, _merge_intervals, clean_identifier
from .count_csv import CorrectionRow
from .db import connect

DRAFT_TTL = timedelta(hours=24)


class StaleCorrectionError(SubmissionError):
    """The reel index changed between check and commit; re-check required."""


@dataclass(frozen=True)
class _Seg:
    orig_start: int
    frame_count: int
    arch_start: int
    created_order_id: int | None

    @property
    def orig_end(self) -> int:
        return self.orig_start + self.frame_count

    @property
    def arch_end(self) -> int:
        return self.arch_start + self.frame_count


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _load_reel_id(conn: sqlite3.Connection, orig_reel: str) -> int:
    row = conn.execute(
        "SELECT id FROM reels WHERE orig_reel = ?", (orig_reel,)
    ).fetchone()
    if row is None:
        raise SubmissionError(f"原卷 {orig_reel} 尚未收档，无法更正")
    return row["id"]


def _load_index(conn: sqlite3.Connection, reel_id: int) -> list[_Seg]:
    rows = conn.execute(
        "SELECT orig_start, frame_count, arch_start, created_order_id "
        "FROM archive_segments WHERE reel_id = ? ORDER BY orig_start",
        (reel_id,),
    ).fetchall()
    return [
        _Seg(
            r["orig_start"],
            r["frame_count"],
            r["arch_start"],
            r["created_order_id"],
        )
        for r in rows
    ]


def index_fingerprint(segments) -> str:
    """Stable hash of a reel's coverage index.

    Includes both frame spaces and the first-copy order, so any remap, split,
    merge or new append changes the digest.  At commit the digest over the
    selected range is compared with the check-time snapshot.
    """
    digest = hashlib.sha256()
    for seg in sorted(segments, key=lambda s: s.arch_start):
        digest.update(
            f"{seg.orig_start}:{seg.orig_end}:{seg.arch_start}:"
            f"{seg.arch_end}:{seg.created_order_id}\n".encode("utf-8")
        )
    return digest.hexdigest()


def _fingerprint_for_range(segments, sel_start: int, sel_end: int) -> str:
    inside = [
        s
        for s in segments
        if s.arch_start < sel_end and sel_start < s.arch_end
    ]
    return index_fingerprint(inside)


def _validate_selection(
    segments: list[_Seg], sel_start: int, sel_count: int
) -> int:
    if sel_count <= 0:
        raise SubmissionError("所选档案帧段的帧数必须大于 0")
    sel_end = sel_start + sel_count
    # Union of the archived archive-frame intervals, clipped to the selection.
    covered: list[list[int]] = []
    for seg in sorted(segments, key=lambda s: s.arch_start):
        lo = max(seg.arch_start, sel_start)
        hi = min(seg.arch_end, sel_end)
        if hi <= lo:
            continue
        if covered and lo <= covered[-1][1]:
            covered[-1][1] = max(covered[-1][1], hi)
        else:
            covered.append([lo, hi])
    if not covered or covered[0][0] > sel_start:
        raise SubmissionError(
            f"所选档案帧段 [ {sel_start}, {sel_end} ) 的起点尚未收档，"
            "只能更正连续的已收档案帧"
        )
    if len(covered) > 1:
        raise SubmissionError(
            f"所选档案帧段 [ {sel_start}, {sel_end} ) 在档案帧 "
            f"{covered[0][1]} 处包含未收档的空隙，只能更正连续的已收档案帧"
        )
    if covered[0][1] < sel_end:
        raise SubmissionError(
            f"所选档案帧段 [ {sel_start}, {sel_end} ) 超出已收档案范围，"
            f"当前该卷只收到档案帧 {covered[0][1]}"
        )
    return sel_end


def _validate_tiling(
    rows: list[CorrectionRow], sel_start: int, sel_end: int
) -> None:
    """The archive intervals of the count list must tile the selection."""
    problems: list[str] = []
    ordered = sorted(rows, key=lambda r: r.arch_start)
    cursor = sel_start
    for row in ordered:
        if row.arch_start != cursor:
            if row.arch_start < cursor:
                problems.append(
                    f"第 {row.row_index} 行档案帧段 [ {row.arch_start}, "
                    f"{row.arch_end} ) 与其他行重叠"
                )
            else:
                problems.append(
                    f"清点表在档案帧 {cursor} 与 {row.arch_start} 之间存在空隙，"
                    "必须恰好铺满所选档案帧段"
                )
            break
        cursor = row.arch_end
    else:
        if cursor != sel_end:
            problems.append(
                f"清点表只铺到档案帧 {cursor}，所选段结束于 {sel_end}，"
                "必须恰好铺满所选档案帧段"
            )
    if problems:
        raise SubmissionError(problems)


def _segments_in_arch_range(
    segments: list[_Seg], sel_start: int, sel_end: int
) -> list[_Seg]:
    return [
        s
        for s in segments
        if s.arch_start < sel_end and sel_start < s.arch_end
    ]


def _validate_original_coverage(
    rows: list[CorrectionRow],
    segments: list[_Seg],
    sel_start: int,
    sel_end: int,
) -> None:
    """Original frames named by the count list must match the range 1:1."""
    problems: list[str] = []

    # What the index currently says lives inside the selected archive range,
    # expressed as original-reel intervals (split along index row boundaries).
    old_pieces: list[tuple[int, int]] = []
    for seg in _segments_in_arch_range(segments, sel_start, sel_end):
        lo = max(seg.arch_start, sel_start)
        hi = min(seg.arch_end, sel_end)
        offset = lo - seg.arch_start
        old_pieces.append(
            (seg.orig_start + offset, seg.orig_start + offset + (hi - lo))
        )
    old_union = _merge_intervals(old_pieces)

    new_pieces = [(r.orig_start, r.orig_end) for r in rows]
    # Reject overlapping original intervals explicitly, with a clear message.
    for (s1, e1), (s2, e2) in zip(sorted(new_pieces), sorted(new_pieces)[1:]):
        if s2 < e1:
            problems.append(
                f"清点表中原卷帧段 [ {s1}, {e1} ) 与 [ {s2}, {e2} ) 重叠，"
                "每个原卷帧只能使用一次"
            )
            break
    new_union = _merge_intervals(new_pieces)

    if new_union != old_union:
        old_text = "、".join(f"[ {s}, {e} )" for s, e in old_union) or "（空）"
        new_text = "、".join(f"[ {s}, {e} )" for s, e in new_union) or "（空）"
        problems.append(
            "清点表用到的原卷帧与所选档案段当前对应的原卷帧不一致："
            f"当前为 {old_text}，清点表为 {new_text}；"
            "更正只能重排已有的每一个原卷帧，且各用一次"
        )
    if problems:
        raise SubmissionError(problems)


def _build_new_segments(
    rows: list[CorrectionRow],
    segments: list[_Seg],
    sel_start: int,
    sel_end: int,
) -> list[_Seg]:
    """Map every count-list row onto first-copy ownership from the old index.

    A new interval may span several old index rows (in original-frame space),
    so each output piece is split at old row boundaries to preserve the
    first-copy order per original frame.
    """
    old_by_orig = sorted(
        _segments_in_arch_range(segments, sel_start, sel_end),
        key=lambda s: s.orig_start,
    )
    old_starts = [s.orig_start for s in old_by_orig]
    new_segments: list[_Seg] = []
    for row in sorted(rows, key=lambda r: r.arch_start):
        cursor = row.orig_start
        arch_cursor = row.arch_start
        while cursor < row.orig_end:
            idx = bisect.bisect_right(old_starts, cursor) - 1
            if idx < 0:  # pragma: no cover - validated above
                raise SubmissionError(
                    f"第 {row.row_index} 行的原卷帧段未被当前索引覆盖"
                )
            old = old_by_orig[idx]
            if old.orig_end <= cursor or old.orig_start > cursor:
                # pragma: no cover - the 1:1 coverage validation rules this out
                raise SubmissionError(
                    f"第 {row.row_index} 行的原卷帧段存在未收档空隙"
                )
            piece_end = min(row.orig_end, old.orig_end)
            count = piece_end - cursor
            new_segments.append(
                _Seg(
                    orig_start=cursor,
                    frame_count=count,
                    arch_start=arch_cursor,
                    created_order_id=old.created_order_id,
                )
            )
            cursor = piece_end
            arch_cursor += count
    return new_segments


def _preview(
    orig_reel: str,
    rows: list[CorrectionRow],
    segments: list[_Seg],
    sel_start: int,
    sel_end: int,
    fingerprint: str,
) -> dict:
    old_rows = []
    for seg in _segments_in_arch_range(segments, sel_start, sel_end):
        lo = max(seg.arch_start, sel_start)
        hi = min(seg.arch_end, sel_end)
        offset = lo - seg.arch_start
        old_rows.append(
            {
                "orig_start": seg.orig_start + offset,
                "orig_end": seg.orig_start + offset + (hi - lo),
                "arch_start": lo,
                "arch_end": hi,
                "frame_count": hi - lo,
            }
        )
    old_rows.sort(key=lambda r: r["arch_start"])
    return {
        "orig_reel": orig_reel,
        "sel_start": sel_start,
        "sel_end": sel_end,
        "frame_count": sel_end - sel_start,
        "fingerprint": fingerprint,
        "old_mapping": old_rows,
        "new_mapping": [
            {
                "row_index": r.row_index,
                "orig_start": r.orig_start,
                "orig_end": r.orig_end,
                "arch_start": r.arch_start,
                "arch_end": r.arch_end,
                "frame_count": r.frame_count,
            }
            for r in sorted(rows, key=lambda r: r.arch_start)
        ],
    }


def check_correction(
    db_path,
    orig_reel: str,
    sel_start: int,
    sel_count: int,
    rows: list[CorrectionRow],
) -> dict:
    """Validate a count list and persist a draft correction.

    The coverage index is not modified.  The draft stores the check-time
    mapping snapshot (also used as the archived original manifest) and the
    index fingerprint.  Returns a preview including the draft token.
    """
    orig_reel = clean_identifier(orig_reel, "原卷号")
    if not isinstance(sel_start, int) or not isinstance(sel_count, int):
        raise SubmissionError("所选档案帧段参数不正确")
    if sel_start < 0:
        raise SubmissionError("档案起帧不能为负数")

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _prune_drafts(conn)
            reel_id = _load_reel_id(conn, orig_reel)
            segments = _load_index(conn, reel_id)
            sel_end = _validate_selection(segments, sel_start, sel_count)
            _validate_tiling(rows, sel_start, sel_end)
            _validate_original_coverage(rows, segments, sel_start, sel_end)
            new_segments = _build_new_segments(
                rows, segments, sel_start, sel_end
            )
            fingerprint = _fingerprint_for_range(
                segments, sel_start, sel_end
            )

            correction_no = "CR-" + secrets.token_hex(8)
            cur = conn.execute(
                "INSERT INTO corrections "
                "(correction_no, reel_id, arch_start, frame_count, status, "
                " index_fingerprint, created_at) VALUES (?, ?, ?, ?, 'draft', "
                " ?, ?)",
                (
                    correction_no,
                    reel_id,
                    sel_start,
                    sel_end - sel_start,
                    fingerprint,
                    _now(),
                ),
            )
            correction_id = cur.lastrowid
            for seg in _segments_in_arch_range(
                segments, sel_start, sel_end
            ):
                conn.execute(
                    "INSERT INTO correction_segments "
                    "(correction_id, orig_start, frame_count, arch_start, "
                    " created_order_id) VALUES (?, ?, ?, ?, ?)",
                    (
                        correction_id,
                        seg.orig_start,
                        seg.frame_count,
                        seg.arch_start,
                        seg.created_order_id,
                    ),
                )
            for row in rows:
                conn.execute(
                    "INSERT INTO correction_targets "
                    "(correction_id, row_index, orig_start, frame_count, "
                    " arch_start) VALUES (?, ?, ?, ?, ?)",
                    (
                        correction_id,
                        row.row_index,
                        row.orig_start,
                        row.frame_count,
                        row.arch_start,
                    ),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    preview = _preview(
        orig_reel, rows, segments, sel_start, sel_end, fingerprint
    )
    preview["token"] = correction_no
    preview["new_segments"] = [
        {
            "orig_start": s.orig_start,
            "frame_count": s.frame_count,
            "arch_start": s.arch_start,
            "created_order_id": s.created_order_id,
        }
        for s in new_segments
    ]
    return preview


def _prune_drafts(conn: sqlite3.Connection) -> None:
    cutoff = (datetime.now(timezone.utc) - DRAFT_TTL).replace(
        microsecond=0
    ).isoformat()
    conn.execute(
        "DELETE FROM corrections WHERE status = 'draft' AND created_at < ?",
        (cutoff,),
    )


def _load_draft(conn: sqlite3.Connection, token: str):
    row = conn.execute(
        "SELECT c.id, c.correction_no, c.reel_id, c.arch_start, "
        "       c.frame_count, c.status, c.index_fingerprint, "
        "       r.orig_reel "
        "FROM corrections c JOIN reels r ON r.id = c.reel_id "
        "WHERE c.correction_no = ?",
        (token,),
    ).fetchone()
    if row is None:
        raise SubmissionError("更正单号无效，请重新选择档案帧段并核对清点表")
    if row["status"] != "draft":
        raise SubmissionError("该更正已提交，请勿重复提交")
    return row


def _rebuild_order(
    conn: sqlite3.Connection,
    order_id: int,
    reel_id: int,
    index: list[_Seg],
    correction_id: int,
) -> None:
    """Recompute one order's copies and retrieval plan from the new index."""
    conn.execute(
        "DELETE FROM order_copies WHERE order_id = ?", (order_id,)
    )
    conn.execute(
        "DELETE FROM shot_segments WHERE order_id = ?", (order_id,)
    )

    shots = conn.execute(
        "SELECT row_index, shot_no, orig_reel, orig_start, frame_count "
        "FROM shots WHERE order_id = ? ORDER BY row_index",
        (order_id,),
    ).fetchall()

    # Reuse the same canonicalisation as a fresh hand-in: plan every shot
    # against the coverage index, then merge the per-reel copies.
    referenced: dict[str, list[tuple[int, int]]] = {}
    orig_starts = [s.orig_start for s in index]
    for shot in shots:
        start, end = shot["orig_start"], shot["orig_start"] + shot["frame_count"]
        pieces: list[tuple[int, int, int]] = []
        cursor = start
        while cursor < end:
            # Index rows are sorted by original start and never overlap, so
            # bisect finds the unique row covering each cursor position.
            i = bisect.bisect_right(orig_starts, cursor) - 1
            if i < 0:  # pragma: no cover - coverage is preserved
                raise SubmissionError(
                    "更正后索引无法覆盖既有镜头，请检查清点表"
                )
            seg = index[i]
            if seg.orig_end <= cursor or seg.orig_start > cursor:
                # pragma: no cover - the count-list validation guarantees
                # the corrected index still covers every archived frame.
                raise SubmissionError(
                    "更正后索引出现空隙，请检查清点表"
                )
            piece_end = min(end, seg.orig_end)
            count = piece_end - cursor
            arch = seg.arch_start + (cursor - seg.orig_start)
            pieces.append((cursor, count, arch))
            cursor = piece_end

        for seg_index, (p_start, p_count, p_arch) in enumerate(pieces):
            conn.execute(
                "INSERT INTO shot_segments "
                "(order_id, row_index, shot_no, orig_reel, seg_index, "
                " orig_start, frame_count, arch_start) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    order_id,
                    shot["row_index"],
                    shot["shot_no"],
                    shot["orig_reel"],
                    seg_index,
                    p_start,
                    p_count,
                    p_arch,
                ),
            )
        referenced.setdefault(shot["orig_reel"], []).append((start, end))

    # Rebuild the manifest.  Only the corrected reel's index is in memory;
    # other reels of this order are read straight from the database.
    for orig_reel, intervals in referenced.items():
        if orig_reel == _reel_orig_name(conn, reel_id):
            ordered = _copies_for_intervals(index, intervals)
            for orig_start, count, arch, created_order_id in ordered:
                conn.execute(
                    "INSERT INTO order_copies "
                    "(order_id, orig_reel, orig_start, frame_count, "
                    " arch_start, is_new) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        order_id,
                        orig_reel,
                        orig_start,
                        count,
                        arch,
                        1 if created_order_id == order_id else 0,
                    ),
                )
        else:
            for iv_start, iv_end in _merge_intervals(intervals):
                for piece in _db_coverage_pieces(
                    conn, reel_id, orig_reel, iv_start, iv_end
                ):
                    conn.execute(
                        "INSERT INTO order_copies "
                        "(order_id, orig_reel, orig_start, frame_count, "
                        " arch_start, is_new) VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            order_id,
                            orig_reel,
                            piece[0],
                            piece[1],
                            piece[2],
                            1 if piece[3] == order_id else 0,
                        ),
                    )

    conn.execute(
        "UPDATE orders SET correction_id = ? WHERE id = ?",
        (correction_id, order_id),
    )


def _reel_orig_name(conn: sqlite3.Connection, reel_id: int) -> str:
    row = conn.execute(
        "SELECT orig_reel FROM reels WHERE id = ?", (reel_id,)
    ).fetchone()
    return row["orig_reel"]


def _copies_for_intervals(
    index: list[_Seg], intervals
) -> list[tuple[int, int, int, int | None]]:
    """Canonical manifest rows for original intervals on one in-memory reel."""
    pieces: list[tuple[int, int, int, int | None]] = []
    for iv_start, iv_end in _merge_intervals(intervals):
        for seg in index:
            if seg.orig_end <= iv_start:
                continue
            if seg.orig_start >= iv_end:
                break
            lo = max(seg.orig_start, iv_start)
            hi = min(seg.orig_end, iv_end)
            if hi > lo:
                pieces.append(
                    (
                        lo,
                        hi - lo,
                        seg.arch_start + (lo - seg.orig_start),
                        seg.created_order_id,
                    )
                )
    merged: list[tuple[int, int, int, int | None]] = []
    for start, count, arch, owner in pieces:
        if merged:
            p_start, p_count, p_arch, p_owner = merged[-1]
            if (
                p_owner == owner
                and p_start + p_count == start
                and p_arch + p_count == arch
            ):
                merged[-1] = (p_start, p_count + count, p_arch, owner)
                continue
        merged.append((start, count, arch, owner))
    return merged


def _db_coverage_pieces(
    conn: sqlite3.Connection,
    corrected_reel_id: int,
    orig_reel: str,
    iv_start: int,
    iv_end: int,
) -> list[tuple[int, int, int, int | None]]:
    """Coverage pieces for another (untouched) reel of a rebuilt order."""
    row = conn.execute(
        "SELECT id FROM reels WHERE orig_reel = ?", (orig_reel,)
    ).fetchone()
    if row is None:  # pragma: no cover - shots guarantee the reel exists
        raise SubmissionError(f"原卷 {orig_reel} 的档案卷缺失")
    segs = conn.execute(
        "SELECT orig_start, frame_count, arch_start, created_order_id "
        "FROM archive_segments WHERE reel_id = ? ORDER BY orig_start",
        (row["id"],),
    ).fetchall()
    pieces = []
    for seg in segs:
        if seg["orig_start"] + seg["frame_count"] <= iv_start:
            continue
        if seg["orig_start"] >= iv_end:
            break
        lo = max(seg["orig_start"], iv_start)
        hi = min(seg["orig_start"] + seg["frame_count"], iv_end)
        if hi > lo:
            pieces.append(
                (
                    lo,
                    hi - lo,
                    seg["arch_start"] + (lo - seg["orig_start"]),
                    seg["created_order_id"],
                )
            )
    return pieces


def commit_correction(db_path, token: str) -> dict:
    """Apply a checked correction atomically and return its report."""
    token = clean_identifier(token, "更正单号")
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            draft = _load_draft(conn, token)
            reel_id = draft["reel_id"]
            sel_start = draft["arch_start"]
            sel_end = sel_start + draft["frame_count"]

            segments = _load_index(conn, reel_id)
            current_fingerprint = _fingerprint_for_range(
                segments, sel_start, sel_end
            )
            if current_fingerprint != draft["index_fingerprint"]:
                raise StaleCorrectionError(
                    "所选档案段的映射自核对后已变化，请重新核对清点表后再提交"
                )

            # The committed new mapping comes from the count-list rows stored
            # nowhere yet — rebuild it from the draft's target layout, which
            # the check stage validated.  Re-read the count rows from the
            # correction payload via a dedicated table populated at check.
            new_rows = _draft_target_rows(conn, draft["id"])
            new_segments = _build_new_segments(
                new_rows, segments, sel_start, sel_end
            )

            # Replace the index inside the selected archive range only.
            # Whole index rows that intersect the range are removed; the
            # pieces sticking out on either side are reinserted unchanged
            # (same frames, same archive position, same first-copy owner),
            # then the corrected rows fill the selection.
            touched = _segments_in_arch_range(
                segments, sel_start, sel_end
            )
            outside_pieces: list[_Seg] = []
            for seg in touched:
                if seg.arch_start < sel_start:
                    count = sel_start - seg.arch_start
                    outside_pieces.append(
                        _Seg(
                            orig_start=seg.orig_start,
                            frame_count=count,
                            arch_start=seg.arch_start,
                            created_order_id=seg.created_order_id,
                        )
                    )
                if seg.arch_end > sel_end:
                    offset = sel_end - seg.arch_start
                    outside_pieces.append(
                        _Seg(
                            orig_start=seg.orig_start + offset,
                            frame_count=seg.arch_end - sel_end,
                            arch_start=sel_end,
                            created_order_id=seg.created_order_id,
                        )
                    )
            conn.execute(
                "DELETE FROM archive_segments "
                "WHERE reel_id = ? AND arch_start < ? AND ? < arch_start + "
                "frame_count",
                (reel_id, sel_end, sel_start),
            )
            for seg in [*outside_pieces, *new_segments]:
                conn.execute(
                    "INSERT INTO archive_segments "
                    "(reel_id, orig_start, frame_count, arch_start, "
                    " created_order_id) VALUES (?, ?, ?, ?, ?)",
                    (
                        reel_id,
                        seg.orig_start,
                        seg.frame_count,
                        seg.arch_start,
                        seg.created_order_id,
                    ),
                )

            refreshed = _load_index(conn, reel_id)

            # Every order touching the corrected original range gets its
            # retrieval plan rebuilt.  Find them through the archived
            # pre-correction snapshot (the exact frames that moved).
            affected_ids = [
                r["order_id"]
                for r in conn.execute(
                    "SELECT DISTINCT o.id AS order_id FROM orders o "
                    "JOIN shots s ON s.order_id = o.id "
                    "WHERE s.orig_reel = ? AND EXISTS ( "
                    "  SELECT 1 FROM correction_segments cs "
                    "  WHERE cs.correction_id = ? "
                    "    AND s.orig_start < cs.orig_start + cs.frame_count "
                    "    AND cs.orig_start < s.orig_start + s.frame_count"
                    ") ORDER BY o.id",
                    (draft["orig_reel"], draft["id"]),
                ).fetchall()
            ]
            for order_id in affected_ids:
                _rebuild_order(
                    conn, order_id, reel_id, refreshed, draft["id"]
                )

            conn.execute(
                "UPDATE corrections SET status = 'committed', "
                "committed_at = ? WHERE id = ?",
                (_now(), draft["id"]),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return get_correction(db_path, token)


def _draft_target_rows(conn, correction_id: int) -> list[CorrectionRow]:
    rows = conn.execute(
        "SELECT orig_start, frame_count, arch_start "
        "FROM correction_targets WHERE correction_id = ? "
        "ORDER BY arch_start",
        (correction_id,),
    ).fetchall()
    return [
        CorrectionRow(
            row_index=i + 1,
            orig_start=r["orig_start"],
            arch_start=r["arch_start"],
            frame_count=r["frame_count"],
        )
        for i, r in enumerate(rows)
    ]


def get_correction(db_path, correction_no: str) -> dict | None:
    conn = connect(db_path)
    try:
        draft = conn.execute(
            "SELECT c.id, c.correction_no, c.reel_id, c.arch_start, "
            "       c.frame_count, c.status, c.created_at, c.committed_at, "
            "       r.orig_reel "
            "FROM corrections c JOIN reels r ON r.id = c.reel_id "
            "WHERE c.correction_no = ?",
            (correction_no,),
        ).fetchone()
        if draft is None:
            return None
        snapshot = conn.execute(
            "SELECT cs.orig_start, cs.frame_count, cs.arch_start, "
            "       o.order_no AS created_order_no "
            "FROM correction_segments cs "
            "LEFT JOIN orders o ON o.id = cs.created_order_id "
            "WHERE cs.correction_id = ? ORDER BY cs.arch_start",
            (draft["id"],),
        ).fetchall()
        targets = conn.execute(
            "SELECT orig_start, frame_count, arch_start "
            "FROM correction_targets WHERE correction_id = ? "
            "ORDER BY arch_start",
            (draft["id"],),
        ).fetchall()
        affected = conn.execute(
            "SELECT o.order_no FROM orders o "
            "WHERE o.correction_id = ? ORDER BY o.id",
            (draft["id"],),
        ).fetchall()
        return {
            "correction_no": draft["correction_no"],
            "orig_reel": draft["orig_reel"],
            "arch_start": draft["arch_start"],
            "arch_end": draft["arch_start"] + draft["frame_count"],
            "frame_count": draft["frame_count"],
            "status": draft["status"],
            "created_at": draft["created_at"],
            "committed_at": draft["committed_at"],
            "snapshot": [
                {
                    "orig_start": s["orig_start"],
                    "orig_end": s["orig_start"] + s["frame_count"],
                    "arch_start": s["arch_start"],
                    "arch_end": s["arch_start"] + s["frame_count"],
                    "frame_count": s["frame_count"],
                    "created_order_no": s["created_order_no"],
                }
                for s in snapshot
            ],
            "targets": [
                {
                    "orig_start": t["orig_start"],
                    "orig_end": t["orig_start"] + t["frame_count"],
                    "arch_start": t["arch_start"],
                    "arch_end": t["arch_start"] + t["frame_count"],
                    "frame_count": t["frame_count"],
                }
                for t in targets
            ],
            "affected_orders": [r["order_no"] for r in affected],
        }
    finally:
        conn.close()


def list_corrections(db_path, orig_reel: str, limit: int = 50) -> list[dict]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT c.correction_no, c.arch_start, c.frame_count, c.status, "
            "       c.created_at, c.committed_at "
            "FROM corrections c JOIN reels r ON r.id = c.reel_id "
            "WHERE r.orig_reel = ? ORDER BY c.id DESC LIMIT ?",
            (orig_reel, limit),
        ).fetchall()
        return [
            {
                "correction_no": r["correction_no"],
                "arch_start": r["arch_start"],
                "arch_end": r["arch_start"] + r["frame_count"],
                "frame_count": r["frame_count"],
                "status": r["status"],
                "created_at": r["created_at"],
                "committed_at": r["committed_at"],
            }
            for r in rows
        ]
    finally:
        conn.close()
