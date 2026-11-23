import pytest

from archive.core import SubmissionError
from archive.count_csv import parse_count_csv

HEADER = "原卷起帧,档案起帧,帧数\n"


def test_parse_basic_count_csv():
    rows = parse_count_csv(
        (HEADER + "20,0,10\n0,10,20\n").encode("utf-8")
    )
    assert [(r.orig_start, r.arch_start, r.frame_count) for r in rows] == [
        (20, 0, 10),
        (0, 10, 20),
    ]
    assert rows[0].orig_end == 30 and rows[0].arch_end == 10


def test_parse_utf8_bom_and_gb18030():
    for encoding in ("utf-8-sig", "gb18030"):
        rows = parse_count_csv((HEADER + "7,3,8\n").encode(encoding))
        assert rows[0].orig_start == 7
        assert rows[0].arch_start == 3


def test_header_aliases_and_english():
    text = "orig_start,arch_start,frame_count\n1,2,3\n"
    rows = parse_count_csv(text)
    assert (rows[0].orig_start, rows[0].arch_start, rows[0].frame_count) == (
        1,
        2,
        3,
    )
    text2 = "原卷起帧, 档案起帧, 帧数\n1,2,3\n"
    assert parse_count_csv(text2)[0].frame_count == 3


def test_blank_lines_ignored_and_row_index_compacted():
    text = HEADER + "\n1,0,2\n\n3,2,4\n  \n"
    rows = parse_count_csv(text)
    assert [r.row_index for r in rows] == [1, 2]


def test_crlf_and_quoted_fields():
    text = '原卷起帧,档案起帧,帧数\r\n"2","0",6\r\n'
    rows = parse_count_csv(text)
    assert (rows[0].orig_start, rows[0].arch_start) == (2, 0)


@pytest.mark.parametrize(
    "text,needle",
    [
        ("", "为空"),
        ("原卷起帧,档案起帧\n1,2\n", "缺少列"),
        (HEADER + "x,0,10\n", "不是整数"),
        (HEADER + "-1,0,10\n", "不能为负数"),
        (HEADER + "0,0,0\n", "帧数必须大于 0"),
        (HEADER + "\n", "没有有效"),
        (HEADER + "1,0\n", "列数不足"),
    ],
)
def test_invalid_csv_rejected_with_row_context(text, needle):
    with pytest.raises(SubmissionError) as exc:
        parse_count_csv(text)
    assert any(needle in m for m in exc.value.messages)


def test_all_errors_reported_at_once():
    text = HEADER + "x,0,10\na,b,0\n"
    with pytest.raises(SubmissionError) as exc:
        parse_count_csv(text)
    assert len(exc.value.messages) == 2
