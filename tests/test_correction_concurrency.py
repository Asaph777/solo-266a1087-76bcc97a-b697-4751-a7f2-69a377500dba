"""Concurrency checks for re-splice corrections and hand-ins."""

import threading

import pytest

from archive.core import reel_state, submit_order
from archive.corrections import (
    StaleCorrectionError,
    check_correction,
    commit_correction,
)
from archive.count_csv import parse_count_csv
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


def test_concurrent_corrections_only_one_commits(db):
    submit_order(db, "O1", "FILM", [row(1, "S1", "R1", 0, 100)])
    token_a = check_correction(
        db,
        "R1",
        0,
        100,
        parse_count_csv("原卷起帧,档案起帧,帧数\n50,0,50\n0,50,50\n"),
    )["token"]
    token_b = check_correction(
        db,
        "R1",
        0,
        100,
        parse_count_csv(
            "原卷起帧,档案起帧,帧数\n"
            "0,0,25\n75,25,25\n25,50,25\n50,75,25\n"
        ),
    )["token"]

    results = {}
    barrier = threading.Barrier(2)

    def worker(name, token):
        barrier.wait()
        try:
            commit_correction(db, token)
            results[name] = "ok"
        except StaleCorrectionError:
            results[name] = "stale"

    threads = [
        threading.Thread(target=worker, args=("a", token_a)),
        threading.Thread(target=worker, args=("b", token_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert sorted(results.values()) == ["ok", "stale"]

    state = reel_state(db, "R1")
    # Archive frames still tile 0..100 and the tail never moves.
    arch = sorted((s["arch_start"], s["arch_end"]) for s in state["segments"])
    cursor = 0
    for start, end in arch:
        assert start == cursor
        cursor = end
    assert cursor == state["next_frame"] == 100
    orig = sorted((s["orig_start"], s["orig_end"]) for s in state["segments"])
    for (s1, e1), (s2, _e2) in zip(orig, orig[1:]):
        assert e1 <= s2
    assert (orig[0][0], orig[-1][1]) == (0, 100)


def test_correction_racing_with_tail_appending_handin(db):
    # A correction and a tail-only hand-in commit at the same time.  Both must
    # succeed (the hand-in does not change the corrected range), and the tail
    # must reflect the appended frames while the remap stays in place.
    submit_order(db, "O1", "FILM", [row(1, "S1", "R1", 0, 50)])
    token = check_correction(
        db,
        "R1",
        0,
        50,
        parse_count_csv("原卷起帧,档案起帧,帧数\n25,0,25\n0,25,25\n"),
    )["token"]

    outcome = {}
    barrier = threading.Barrier(2)

    def correct():
        barrier.wait()
        try:
            commit_correction(db, token)
            outcome["correction"] = "ok"
        except BaseException as exc:  # noqa: BLE001
            outcome["correction"] = exc

    def handin():
        barrier.wait()
        try:
            submit_order(db, "O2", "FILM", [row(1, "S2", "R1", 200, 10)])
            outcome["handin"] = "ok"
        except BaseException as exc:  # noqa: BLE001
            outcome["handin"] = exc

    threads = [threading.Thread(target=correct), threading.Thread(target=handin)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert outcome == {"correction": "ok", "handin": "ok"}
    state = reel_state(db, "R1")
    assert state["next_frame"] == 60
    by_orig = {(s["orig_start"], s["orig_end"]): s["arch_start"]
               for s in state["segments"]}
    assert by_orig[(25, 50)] == 0
    assert by_orig[(0, 25)] == 25
    assert by_orig[(200, 210)] == 50
