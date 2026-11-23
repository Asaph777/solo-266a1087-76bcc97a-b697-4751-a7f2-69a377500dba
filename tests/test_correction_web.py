import io
import re

import pytest

from archive.app import create_app
from archive.core import get_order, reel_state
from archive.corrections import check_correction, commit_correction
from archive.count_csv import parse_count_csv
from archive.db import init_db

EDIT = "镜头号,原卷号,起帧,帧数\n"
COUNT = "原卷起帧,档案起帧,帧数\n"


@pytest.fixture()
def app(tmp_path):
    db = tmp_path / "web.sqlite3"
    init_db(db)
    app = create_app(
        {"TESTING": True, "DATABASE": str(db), "SECRET_KEY": "test-secret"}
    )
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


def csrf(client):
    client.get("/")
    with client.session_transaction() as sess:
        return sess["csrf_token"]


def submit(client, order_no, film_no, csv_text):
    return client.post(
        "/submit",
        data={
            "csrf_token": csrf(client),
            "order_no": order_no,
            "film_no": film_no,
            "csv_file": (io.BytesIO(csv_text.encode("utf-8")), "edit.csv"),
        },
        content_type="multipart/form-data",
    )


def check(client, orig_reel, arch_start, frame_count, csv_text):
    return client.post(
        f"/reels/{orig_reel}/corrections/check",
        data={
            "csrf_token": csrf(client),
            "arch_start": str(arch_start),
            "frame_count": str(frame_count),
            "csv_file": (io.BytesIO(csv_text.encode("utf-8")), "count.csv"),
        },
        content_type="multipart/form-data",
    )


def extract_token(body: str) -> str:
    match = re.search(r"CR-[0-9a-f]{16}", body)
    assert match, body
    return match.group(0)


def seed(client):
    resp = submit(client, "ORD-1", "FILM-A", EDIT + "S1,R1,0,30\n")
    assert resp.status_code == 302


def test_reel_page_shows_correction_form(client):
    seed(client)
    body = client.get("/reels/R1").get_data(as_text=True)
    assert "清点更正" in body
    assert "原卷起帧" in body


def test_check_then_commit_full_web_flow(client, app):
    seed(client)
    resp = check(
        client, "R1", 0, 30, COUNT + "20,0,10\n0,10,20\n"
    )
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "核对通过" in body
    token = extract_token(body)

    resp = client.post(
        f"/corrections/{token}/commit",
        data={"csrf_token": csrf(client)},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/corrections/{token}")

    detail = client.get(f"/corrections/{token}")
    assert detail.status_code == 200
    assert "已生效" in detail.get_data(as_text=True)

    data = client.get(f"/api/corrections/{token}").get_json()
    assert data["status"] == "committed"
    assert [(t["orig_start"], t["arch_start"]) for t in data["targets"]] == [
        (20, 0),
        (0, 10),
    ]
    # Snapshot retains the original manifest and first-copy order.
    assert data["snapshot"][0]["created_order_no"] == "ORD-1"
    assert data["affected_orders"] == ["ORD-1"]

    # Order page and JSON reflect the new mapping.
    order = client.get("/api/orders/ORD-1").get_json()
    assert order["correction_no"] == token
    assert [(s["orig_start"], s["arch_start"]) for s in order["shots"][0]["segments"]] == [
        (0, 10),
        (20, 0),
    ]
    page = client.get("/orders/ORD-1").get_data(as_text=True)
    assert "取片顺序已经更正" in page

    # Reel history lists the correction.
    assert token in client.get("/reels/R1").get_data(as_text=True)


def test_check_rejects_bad_count_list_with_400_and_no_change(client, app):
    seed(client)
    before = reel_state(app.config["DATABASE"], "R1")
    resp = check(client, "R1", 0, 30, COUNT + "0,0,10\n")  # only 10 of 30
    assert resp.status_code == 400
    assert "恰好铺满" in resp.get_data(as_text=True)
    assert reel_state(app.config["DATABASE"], "R1") == before


def test_check_rejects_non_numeric_selection(client):
    seed(client)
    resp = client.post(
        "/reels/R1/corrections/check",
        data={
            "csrf_token": csrf(client),
            "arch_start": "x",
            "frame_count": "10",
            "csv_file": (io.BytesIO((COUNT + "0,0,10\n").encode()), "c.csv"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "档案起帧必须是非负整数" in resp.get_data(as_text=True)


def test_check_requires_csv_file(client):
    seed(client)
    resp = client.post(
        "/reels/R1/corrections/check",
        data={"csrf_token": csrf(client), "arch_start": "0", "frame_count": "10"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "请选择要上传的清点 CSV" in resp.get_data(as_text=True)


def test_check_csrf_required(client):
    seed(client)
    resp = client.post(
        "/reels/R1/corrections/check",
        data={
            "arch_start": "0",
            "frame_count": "10",
            "csv_file": (io.BytesIO(b"x"), "c.csv"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400


def test_commit_csrf_required(client, app):
    seed(client)
    token = check_correction(
        app.config["DATABASE"],
        "R1",
        0,
        30,
        parse_count_csv(COUNT + "0,0,10\n10,10,10\n20,20,10\n"),
    )["token"]
    resp = client.post(f"/corrections/{token}/commit", data={})
    assert resp.status_code == 400


def test_stale_commit_returns_409_with_recheck_message(client, app):
    seed(client)
    db = app.config["DATABASE"]
    stale = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv(COUNT + "0,0,10\n10,10,10\n20,20,10\n"),
    )["token"]
    competing = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv(COUNT + "20,0,10\n0,10,20\n"),
    )["token"]
    commit_correction(db, competing)

    resp = client.post(
        f"/corrections/{stale}/commit",
        data={"csrf_token": csrf(client)},
    )
    assert resp.status_code == 409
    body = resp.get_data(as_text=True)
    assert "重新核对" in body
    assert "/reels/R1" in body
    # The index is the competing correction's, untouched by the failed commit.
    state = reel_state(db, "R1")
    by_orig = {(s["orig_start"], s["orig_end"]): s["arch_start"]
               for s in state["segments"]}
    assert by_orig[(20, 30)] == 0


def test_tail_append_after_check_still_commits(client, app):
    seed(client)
    db = app.config["DATABASE"]
    token = check_correction(
        db,
        "R1",
        0,
        30,
        parse_count_csv(COUNT + "20,0,10\n0,10,20\n"),
    )["token"]
    # Another hand-in appends at the tail while the draft is pending.
    submit(client, "ORD-2", "FILM-B", EDIT + "S9,R1,100,5\n")
    resp = client.post(
        f"/corrections/{token}/commit",
        data={"csrf_token": csrf(client)},
    )
    assert resp.status_code == 302
    assert reel_state(db, "R1")["next_frame"] == 35


def test_unknown_correction_routes_404(client):
    assert client.get("/corrections/CR-nope").status_code == 404
    assert client.get("/api/corrections/CR-nope").status_code == 404


def test_check_on_unknown_reel_404(client):
    resp = check(client, "NOPE", 0, 1, COUNT + "0,0,1\n")
    assert resp.status_code == 404


def test_hand_in_continues_during_pending_correction(client, app):
    seed(client)
    # A pending draft must not block normal submissions.
    check(client, "R1", 0, 30, COUNT + "20,0,10\n0,10,20\n")
    resp = submit(client, "ORD-2", "FILM-B", EDIT + "S9,R1,500,7\n")
    assert resp.status_code == 302
    assert get_order(app.config["DATABASE"], "ORD-2") is not None
