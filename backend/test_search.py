"""Checks of how the search orders results by the disciplines chosen (see search.tiers).

Usage: uv run --with pytest pytest test_search.py
"""

import numpy as np

import search

# Five projects by three disciplines: music, mathematics, history.
FILED = np.array(
    [
        [1, 0, 0],  # 0: music
        [1, 1, 0],  # 1: music and mathematics
        [0, 0, 1],  # 2: history
        [1, 1, 1],  # 3: all three
        [0, 1, 0],  # 4: mathematics
    ],
    dtype=bool,
)
RANKED = [0, 1, 2, 3, 4]


def test_no_choice_keeps_the_ranking():
    assert search.tiers(FILED, (), RANKED) == (RANKED, [])


def test_one_choice_only_narrows():
    assert search.tiers(FILED, ((0,),), RANKED) == ([0, 1, 3], [])


def test_two_choices_put_both_first_then_either():
    assert search.tiers(FILED, ((0,), (1,)), RANKED) == ([1, 3, 0, 4], [{"under": 2, "total": 2}, {"under": 1, "total": 2}])


def test_an_empty_first_tier_is_still_told():
    filed = FILED[[0, 2, 4]]
    assert search.tiers(filed, ((0,), (2,)), [0, 1, 2]) == ([0, 1], [{"under": 2, "total": 0}, {"under": 1, "total": 2}])
    assert search.tiers(filed, ((0,), (2,)), []) == ([], [{"under": 2, "total": 0}])


def test_three_choices_make_three_tiers_and_skip_an_empty_lesser_one():
    assert search.tiers(FILED, ((0,), (1,), (2,)), RANKED) == ([3, 1, 0, 2, 4], [{"under": 3, "total": 1}, {"under": 2, "total": 1}, {"under": 1, "total": 3}])
    assert search.tiers(FILED[[0, 2, 3]], ((0,), (1,), (2,)), [0, 1, 2])[1] == [{"under": 3, "total": 1}, {"under": 1, "total": 2}]


def test_an_area_is_met_by_any_of_its_disciplines():
    # Music or mathematics as one choice, with history as another.
    assert search.tiers(FILED, ((0, 1), (2,)), RANKED) == ([3, 0, 1, 2, 4], [{"under": 2, "total": 1}, {"under": 1, "total": 4}])


def test_the_totals_are_python_ints():
    assert all(type(t["total"]) is int for t in search.tiers(FILED, ((0,), (1,)), RANKED)[1])
