"""The HPC client log is read from its end, and only its summaries are decoded."""

import json

import pytest

from y_web.src.hpc import log_metrics


def _summary(day, slot, **more):
    return json.dumps({"summary_type": "hourly", "day": day, "slot": slot, **more})


@pytest.mark.parametrize("block", [1, 7, 64, 65536])
def test_lines_come_last_first_whatever_the_block(tmp_path, block):
    path = tmp_path / "a.log"
    for text in (b"", b"one", b"one\ntwo\n", b"\n\nthree\nfour"):
        path.write_bytes(text)
        found = list(log_metrics._lines_from_the_end(path, block))
        assert [x for x in found if x] == [x for x in text.split(b"\n")[::-1] if x]


def test_latest_summary_is_found_behind_many_action_lines(tmp_path):
    path = tmp_path / "c_client.log"
    actions = [
        json.dumps({"message": "Agent action completed", "n": i}) for i in range(3000)
    ]
    path.write_text(
        "\n".join(
            [
                _summary(1, 3),
                *actions,
                _summary(2, 5),
                *actions,
                '{"summary_type": "hourly", "da',
            ]
        ),
        encoding="utf-8",
    )
    found = log_metrics.get_latest_hourly_summary_from_client_log(str(path))
    assert (found["day"], found["slot"]) == (2, 5)
