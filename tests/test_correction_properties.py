"""Randomised invariant checks for re-splice corrections."""

import random

import pytest

from archive.core import get_order, reel_state, submit_order
from archive.corrections import check_correction, commit_correction
from archive.count_csv import CorrectionRow
from archive.db import init_db


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "archive.sqlite3"
    init_db(path)
    return path


def row(index, shot, reel, start, count):
    return {
        "row_index": index,
        "shot_no": shot,
        "orig_reel": reel,
        "orig_start": start,
        "frame_count": count,
    }


def _assert_index_is_bijection(state, expected_orig_union, expected_tail):
    segments = state["segments"]
    # Original intervals partition the referenced set without overlap.
    orig = sorted((s["orig_start"], s["orig_end"]) for s in segments)
    for (s1, e1), (s2, _e2) in zip(orig, orig[1:]):
        assert e1 <= s2
    merged = []
    for s, e in orig:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    assert merged == expected_orig_union

    # Archive intervals tile 0..tail contiguously.
    arch = sorted((s["arch_start"], s["arch_end"]) for s in segments)
    cursor = 0
    for s, e in arch:
        assert s == cursor
        cursor = e
    assert cursor == state["next_frame"] == expected_tail

    # Every frame count is conserved and the mapping is length preserving.
    assert sum(e - s for s, e in orig) == sum(
        e - s for s, e in arch
    )


def test_random_corrections_preserve_all_invariants(db):
    rng = random.Random(20261124)
    order_no = 0

    def next_order_no():
        nonlocal order_no
        order_no += 1
        return f"O{order_no}"

    # Build an initial archive: reel R1 receives several contiguous batches.
    submit_order(
        db,
        next_order_no(),
        "FILM",
        [row(1, "S1", "R1", 0, 120)],
    )
    for _ in range(8):
        start = rng.randrange(0, 120)
        count = rng.randint(1, 120 - start)
        submit_order(
            db,
            next_order_no(),
            "FILM",
            [row(1, "Sx", "R1", start, count)],
        )

    tail = reel_state(db, "R1")["next_frame"]
    assert tail == 120

    for _ in range(15):
        state = reel_state(db, "R1")
        # Pick a contiguous selected sub-range of the archive.
        sel_start = rng.randrange(0, tail)
        sel_end = rng.randrange(sel_start + 1, tail + 1)

        # Derive the current original frame occupying each archive position
        # (interval-wise), then permute the archive pieces.
        current = []
        for seg in state["segments"]:
            lo = max(seg["arch_start"], sel_start)
            hi = min(seg["arch_end"], sel_end)
            if hi > lo:
                offset = lo - seg["arch_start"]
                current.append(
                    (
                        seg["orig_start"] + offset,
                        seg["orig_start"] + offset + (hi - lo),
                        lo,
                        hi,
                    )
                )
        current.sort(key=lambda t: t[2])
        # Cut into random pieces along the existing boundaries plus new ones.
        cuts = {sel_start, sel_end}
        for _s, _e, a0, a1 in current:
            cuts.add(a0)
            cuts.add(a1)
        for _ in range(rng.randint(0, 3)):
            cuts.add(rng.randint(sel_start + 1, sel_end - 1))
        cuts = sorted(cuts)
        # For every archive sub-piece [a0, a1) find the original interval
        # currently mapped there, walking the index rows in order.
        piece_orig = []
        seg_idx = 0
        ordered = sorted(current, key=lambda t: t[2])
        for a0, a1 in zip(cuts, cuts[1:]):
            cursor = a0
            while cursor < a1:
                while seg_idx < len(ordered) and ordered[seg_idx][3] <= cursor:
                    seg_idx += 1
                o0, o1, ca0, ca1 = ordered[seg_idx]
                assert ca0 <= cursor < ca1
                step = min(a1, ca1) - cursor
                off = cursor - ca0
                piece_orig.append((o0 + off, o0 + off + step))
                cursor += step
        assert sum(e - s for s, e in piece_orig) == sel_end - sel_start
        # Permute the original-frame pieces and lay them back down in order so
        # the archive intervals still tile the selection exactly.
        perm = piece_orig[:]
        rng.shuffle(perm)
        rows = []
        arch_cursor = sel_start
        for i, (o0, o1) in enumerate(perm):
            rows.append(
                CorrectionRow(
                    row_index=i + 1,
                    orig_start=o0,
                    arch_start=arch_cursor,
                    frame_count=o1 - o0,
                )
            )
            arch_cursor += o1 - o0
        assert arch_cursor == sel_end
        preview = check_correction(db, "R1", sel_start, sel_end - sel_start, rows)
        report = commit_correction(db, preview["token"])
        assert report["status"] == "committed"

        new_state = reel_state(db, "R1")
        # Tail and the set of archived original frames never change.
        assert new_state["next_frame"] == tail
        orig_union = sorted(
            (s["orig_start"], s["orig_end"]) for s in state["segments"]
        )
        merged = []
        for s, e in orig_union:
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        _assert_index_is_bijection(new_state, merged, tail)

        # Every order's retrieval plan still rebuilds its original frame order.
        for order in range(1, order_no + 1):
            report = get_order(db, f"O{order}")
            if report is None:
                continue
            for shot in report["shots"]:
                if shot["orig_reel"] != "R1":
                    continue
                cursor = shot["orig_start"]
                for seg in shot["segments"]:
                    assert seg["orig_start"] == cursor
                    # The archive location must match the new index.
                    match = [
                        s
                        for s in new_state["segments"]
                        if s["orig_start"] <= cursor < s["orig_end"]
                    ]
                    assert match
                    s = match[0]
                    assert seg["arch_start"] == s["arch_start"] + (
                        cursor - s["orig_start"]
                    )
                    cursor = seg["orig_end"]
                assert cursor == shot["orig_end"]
