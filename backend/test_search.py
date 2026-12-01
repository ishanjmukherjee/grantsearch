"""Checks of how the search orders results by the disciplines chosen (see search.parts).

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
    assert search.parts(FILED, (), RANKED, False) == (RANKED, None)


def test_one_choice_only_narrows():
    assert search.parts(FILED, ((0,),), RANKED, False) == ([0, 1, 3], None)


def test_two_choices_put_both_first_then_either():
    assert search.parts(FILED, ((0,), (1,)), RANKED, False) == ([1, 3, 0, 4], {"of": 2, "all": 2, "any": 2})


def test_none_under_all_is_still_told():
    filed = FILED[[0, 2, 4]]
    assert search.parts(filed, ((0,), (2,)), [0, 1, 2], False) == ([0, 1], {"of": 2, "all": 0, "any": 2})
    assert search.parts(filed, ((0,), (2,)), [], False) == ([], {"of": 2, "all": 0, "any": 0})


def test_a_querys_ranking_orders_the_rest():
    # Project 1 is filed under two of the three and stays where the ranking put it.
    assert search.parts(FILED, ((0,), (1,), (2,)), RANKED, False) == ([3, 0, 1, 2, 4], {"of": 3, "all": 1, "any": 4})


def test_without_a_query_the_rest_are_by_how_many_they_meet():
    assert search.parts(FILED, ((0,), (1,), (2,)), RANKED, True) == ([3, 1, 0, 2, 4], {"of": 3, "all": 1, "any": 4})
    assert search.parts(FILED, ((0,), (1,), (2,)), [4, 2, 0, 1, 3], True)[0] == [3, 1, 4, 2, 0]


def test_an_area_is_met_by_any_of_its_disciplines():
    # Music or mathematics as one choice, with history as another.
    assert search.parts(FILED, ((0, 1), (2,)), RANKED, False) == ([3, 0, 1, 2, 4], {"of": 2, "all": 1, "any": 4})
