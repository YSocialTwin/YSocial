"""Copies per configuration in the experiment matrix."""

from pathlib import Path

from y_web.routes.admin.sub.experiments._crud import (
    MATRIX_MAX_COPIES,
    _matrix_build_copy_names,
    _matrix_parse_copies,
)

TEMPLATE = (
    Path(__file__).resolve().parents[1] / "templates/admin/experiment_matrix.html"
)


def test_the_number_of_copies_is_a_bounded_positive_integer():
    assert [_matrix_parse_copies(raw) for raw in (None, "", "x", "0", "-3", " 4 ")] == [
        1,
        1,
        1,
        1,
        1,
        4,
    ]
    assert _matrix_parse_copies("100000") == MATRIX_MAX_COPIES


def test_copies_are_numbered_from_one():
    free = lambda name: False
    assert _matrix_build_copy_names("base__a", 3, free) == [
        "base__a_1",
        "base__a_2",
        "base__a_3",
    ]
    assert _matrix_build_copy_names("base__a", 1, free) == ["base__a"]


def test_a_taken_name_moves_the_whole_set_of_copies():
    assert _matrix_build_copy_names("base", 2, {"base_2"}.__contains__) == [
        "base_v2_1",
        "base_v2_2",
    ]
    assert _matrix_build_copy_names("base", 1, {"base"}.__contains__) == ["base_2"]


def test_long_names_keep_the_copy_number():
    taken = set()
    for _ in range(3):  # configurations whose names were cut to the same text
        names = _matrix_build_copy_names("n" * 50, 12, taken.__contains__)
        assert len(set(names)) == 12 and not taken & set(names)
        assert all(len(name) <= 50 for name in names)
        assert names[-1].endswith("_12")
        taken.update(names)


def test_the_page_asks_for_the_number_of_copies():
    html = TEMPLATE.read_text(encoding="utf-8")
    assert 'name="num_copies"' in html
    assert 'id="matrix-total-experiments"' in html
