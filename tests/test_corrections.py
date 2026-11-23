import pytest

from archive.core import (
    SubmissionError,
    get_order,
    reel_state,
    submit_order,
)
from archive.corrections import (
    StaleCorrectionError,
    check_correction,
    commit_correction,
    get_correction,
    index_fingerprint,
    list_corrections,
)
from archive.count_csv import CorrectionRow, parse_count_csv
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


def crow(orig_start, arch_start, count, index=1):
    return CorrectionRow(
        row_index=index,
        orig_start=orig_start,
        arch_start=arch_start,
        frame_count=count,
    )


def submit(db, order_no, rows, film="FILM-A"):
    return submit_order(db, order_no, film, rows)


def seed_simple(db):
    # Original frames 0..30 of R1 land at archive 0..30.
    submit(db, "O1", [row(1, "S1", "R1", 0, 30)])


# ---------------------------------------------------------------- checking

def test_check_does_not_modify_index(db):
    seed_simple(db)
    before = reel_state(db, "R1")
    check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )
    assert reel_state(db, "R1") == before
    # The draft is recorded but nothing is committed yet.
    items = list_corrections(db, "R1")
    assert len(items) == 1 and items[0]["status"] == "draft"


def test_check_preview_lists_old_and_new_mapping(db):
    seed_simple(db)
    preview = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )
    assert preview["sel_start"] == 0 and preview["sel_end"] == 30
    assert [(m["orig_start"], m["arch_start"]) for m in preview["old_mapping"]] == [
        (0, 0)
    ]
    assert [(m["orig_start"], m["arch_start"]) for m in preview["new_mapping"]] == [
        (20, 0),
        (0, 10),
    ]
    assert preview["token"].startswith("CR-")


def test_check_rejects_selection_outside_archived_frames(db):
    seed_simple(db)
    with pytest.raises(SubmissionError) as exc:
        check_correction(db, "R1", 0, 31, [crow(0, 0, 31)])
    assert any("超出已收档案范围" in m for m in exc.value.messages)


def test_check_rejects_selection_with_gap(db):
    submit(db, "O1", [row(1, "S1", "R1", 0, 10)])
    submit(db, "O2", [row(1, "S2", "R1", 20, 10)])  # archive gap 10..20? no:
    # Archive tail is 20; selecting [0,30) first runs past the archived end.
    with pytest.raises(SubmissionError) as exc:
        check_correction(db, "R1", 0, 30, [crow(0, 0, 30)])
    assert any("超出已收档案范围" in m for m in exc.value.messages)


def test_check_rejects_selection_spanning_internal_gap(db):
    # The coverage index always tiles archive frames 0..tail, so an internal
    # gap cannot arise through normal hand-ins; selections past the tail are
    # the reachable rejection path.  A sub-range inside the tail is accepted.
    submit(db, "O1", [row(1, "S1", "R1", 0, 10)])
    submit(db, "O2", [row(1, "S2", "R1", 100, 10)])  # arch 10..20
    with pytest.raises(SubmissionError) as exc:
        check_correction(db, "R1", 0, 25, [crow(0, 0, 25)])
    assert any("超出已收档案范围" in m for m in exc.value.messages)
    preview = check_correction(
        db,
        "R1",
        5,
        10,
        parse_count_csv("原卷起帧,档案起帧,帧数\n100,5,5\n5,10,5\n"),
    )
    assert preview["sel_start"] == 5 and preview["sel_end"] == 15


def test_check_rejects_count_list_that_does_not_tile(db):
    seed_simple(db)
    with pytest.raises(SubmissionError) as exc:
        # Only fills 25 of the 30 selected frames.
        check_correction(db, "R1", 0, 30, [crow(20, 0, 10), crow(0, 10, 15, 2)])
    assert any("恰好铺满" in m for m in exc.value.messages)


def test_check_rejects_overlapping_archive_ranges(db):
    seed_simple(db)
    with pytest.raises(SubmissionError) as exc:
        check_correction(db, "R1", 0, 30, [crow(0, 0, 20), crow(5, 15, 15, 2)])
    assert any("重叠" in m for m in exc.value.messages)


def test_check_rejects_unknown_original_frames(db):
    seed_simple(db)
    # Original frame 30 is not part of the selected range.
    with pytest.raises(SubmissionError) as exc:
        check_correction(db, "R1", 0, 30, [crow(20, 0, 10), crow(1, 10, 20, 2)])
    assert any("不一致" in m for m in exc.value.messages)


def test_check_rejects_missing_original_frame(db):
    seed_simple(db)
    # Drops original frame 0 entirely and uses frame 0..29 partially.
    with pytest.raises(SubmissionError):
        check_correction(db, "R1", 0, 30, [crow(1, 0, 29), crow(29, 29, 1, 2)])


def test_check_on_unknown_reel_rejected(db):
    with pytest.raises(SubmissionError):
        check_correction(db, "NOPE", 0, 1, [crow(0, 0, 1)])


# ---------------------------------------------------------------- committing

def test_commit_remaps_only_selected_range_and_keeps_tail(db):
    seed_simple(db)
    token = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )["token"]
    report = commit_correction(db, token)
    assert report["status"] == "committed"
    state = reel_state(db, "R1")
    # Original frames keep their identity; archive locations are permuted.
    by_orig = {(s["orig_start"], s["orig_end"]): s["arch_start"]
               for s in state["segments"]}
    assert by_orig[(20, 30)] == 0
    assert by_orig[(0, 20)] == 10
    # Tail does not move: a correction reuses existing archive frames.
    assert state["next_frame"] == 30


def test_commit_rebuilds_order_retrieval_plan_to_new_locations(db):
    seed_simple(db)
    token = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )["token"]
    commit_correction(db, token)
    order = get_order(db, "O1")
    # Reading the segments in order must still rebuild original frames 0..30.
    segs = order["shots"][0]["segments"]
    assert [(s["orig_start"], s["orig_end"], s["arch_start"]) for s in segs] == [
        (0, 20, 10),
        (20, 30, 0),
    ]
    assert order["correction_no"] == token


def test_first_copy_order_follows_original_frames(db):
    submit(db, "O1", [row(1, "S1", "R1", 0, 10)])
    submit(db, "O2", [row(1, "S2", "R1", 10, 10)])
    token = check_correction(
        db,
        "R1",
        5,
        10,
        parse_count_csv("原卷起帧,档案起帧,帧数\n10,5,5\n5,10,5\n"),
    )["token"]
    commit_correction(db, token)
    owners = {
        (s["orig_start"], s["orig_end"]): s["created_order_no"]
        for s in reel_state(db, "R1")["segments"]
    }
    # Original 0..10 was first copied by O1, 10..20 by O2 — regardless of
    # where the re-splice moved them.
    assert owners[(0, 5)] == "O1"
    assert owners[(5, 10)] == "O1"
    assert owners[(10, 15)] == "O2"
    assert owners[(15, 20)] == "O2"


def test_later_hand_in_reuses_new_mapping(db):
    seed_simple(db)
    token = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )["token"]
    commit_correction(db, token)
    report = submit(db, "O2", [row(1, "S2", "R1", 0, 10)])
    # Original 0..10 now lives at archive 10..20 and is reused, not recopied.
    seg = report["shots"][0]["segments"][0]
    assert (seg["arch_start"], seg["arch_end"]) == (10, 20)
    assert report["copies"][0]["is_new"] is False
    assert reel_state(db, "R1")["next_frame"] == 30


def test_tail_append_between_check_and_commit_still_commits(db):
    seed_simple(db)
    token = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )["token"]
    # A concurrent hand-in only appends new frames at the tail.
    submit(db, "O9", [row(1, "S9", "R1", 100, 5)])
    report = commit_correction(db, token)
    assert report["status"] == "committed"
    state = reel_state(db, "R1")
    assert state["next_frame"] == 35
    # Appended frames outside the selected range are untouched.
    tail_seg = [s for s in state["segments"] if s["orig_start"] == 100][0]
    assert tail_seg["arch_start"] == 30


def test_changed_mapping_between_check_and_commit_is_rejected(db):
    seed_simple(db)
    stale = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n0,0,10\n10,10,10\n20,20,10\n"),
    )["token"]
    other = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )["token"]
    commit_correction(db, other)
    with pytest.raises(StaleCorrectionError):
        commit_correction(db, stale)
    # The stale draft is still recorded and can be inspected/re-checked.
    assert get_correction(db, stale)["status"] == "draft"


def test_failed_commit_leaves_index_and_orders_untouched(db):
    seed_simple(db)
    before = reel_state(db, "R1")
    before_order = get_order(db, "O1")
    with pytest.raises(SubmissionError):
        commit_correction(db, "CR-doesnotexist")
    assert reel_state(db, "R1") == before
    assert get_order(db, "O1") == before_order


def test_correction_cannot_be_committed_twice(db):
    seed_simple(db)
    token = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )["token"]
    commit_correction(db, token)
    with pytest.raises(SubmissionError) as exc:
        commit_correction(db, token)
    assert any("请勿重复提交" in m for m in exc.value.messages)


def test_other_reel_orders_are_not_rebuilt(db):
    seed_simple(db)
    submit(db, "O2", [row(1, "S2", "R2", 0, 4)])
    token = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv("原卷起帧,档案起帧,帧数\n20,0,10\n0,10,20\n"),
    )["token"]
    commit_correction(db, token)
    assert get_order(db, "O2")["correction_no"] is None
    report = get_correction(db, token)
    assert report["affected_orders"] == ["O1"]


def test_snapshot_keeps_original_manifest_with_first_copy(db):
    submit(db, "O1", [row(1, "S1", "R1", 0, 10)])
    submit(db, "O2", [row(1, "S2", "R1", 10, 10)])
    token = check_correction(
        db,
        "R1",
        0,
        20,
        parse_count_csv("原卷起帧,档案起帧,帧数\n10,0,10\n0,10,10\n"),
    )["token"]
    commit_correction(db, token)
    report = get_correction(db, token)
    snapshot = report["snapshot"]
    assert [(s["orig_start"], s["arch_start"]) for s in snapshot] == [
        (0, 0),
        (10, 10),
    ]
    assert [s["created_order_no"] for s in snapshot] == ["O1", "O2"]
    # Targets record the applied manifest.
    assert [(t["orig_start"], t["arch_start"]) for t in report["targets"]] == [
        (10, 0),
        (0, 10),
    ]


def test_huge_frame_counts_use_interval_math(db):
    span = 50_000_000
    submit(db, "O1", [row(1, "S1", "R1", 0, span)])
    token = check_correction(
        db, "R1", 0, span, [crow(0, 0, span)]
    )["token"]
    commit_correction(db, token)
    assert reel_state(db, "R1")["next_frame"] == span


def test_fingerprint_changes_when_index_changes():
    segs = [crow(0, 0, 10)]
    # _Seg-like objects expose the same properties the fingerprint reads.
    class S:
        def __init__(self, o, a, c):
            self.orig_start = o
            self.arch_start = a
            self.frame_count = c
            self.created_order_id = None

        @property
        def orig_end(self):
            return self.orig_start + self.frame_count

        @property
        def arch_end(self):
            return self.arch_start + self.frame_count

    a = [S(0, 0, 10)]
    b = [S(0, 5, 10)]
    assert index_fingerprint(a) != index_fingerprint(b)
    assert index_fingerprint(a) == index_fingerprint([S(0, 0, 10)])
    del segs
