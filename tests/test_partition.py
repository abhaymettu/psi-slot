import pytest

from psi_slot.partition import (cores_per_slot, default_slots, fence_supported, format_cpu_list, make_partition,
                                parse_cpu_list)


@pytest.mark.parametrize("n,reserve", [(2, {0}), (4, {0}), (5, {0}), (6, {0, 1}), (8, {0, 1}), (64, {0, 1})])
def test_default_reserve_by_size(n, reserve):
    """Claims: C3, C5."""
    p = make_partition(univ=set(range(n)))
    assert p.reserve == reserve
    assert p.data == set(range(n)) - reserve
    assert p.fenced == fence_supported()


def test_reserve_is_lowest_of_universe_not_cpu0():
    """Claims: C2, C3."""
    p = make_partition(univ={4, 5, 6, 7, 9, 11})
    assert p.reserve == {4, 5}
    assert p.data == {6, 7, 9, 11}


def test_override_and_none():
    """Claims: C4, C5."""
    p = make_partition("0-2,5", univ=set(range(8)))
    assert p.reserve == {0, 1, 2, 5} and p.data == {3, 4, 6, 7}
    p = make_partition("none", univ=set(range(8)))
    assert p.reserve == set() and p.data == set(range(8)) and not p.fenced
    p = make_partition("40-41", univ=set(range(8)))  # outside the universe: ignored
    assert p.reserve == set() and not p.fenced


def test_empty_data_set_turns_fence_off():
    """Claims: C6."""
    p = make_partition(univ={0})
    assert p.data == {0} and p.reserve == set() and not p.fenced
    assert "fence off" in p.note
    p = make_partition("0-3", univ=set(range(4)))
    assert p.data == set(range(4)) and not p.fenced


def test_env_reserve(monkeypatch):
    """Claims: C4."""
    monkeypatch.setenv("PSI_SLOT_RESERVE", "0-3")
    assert make_partition(univ=set(range(8))).reserve == {0, 1, 2, 3}


def test_cpu_list_parsing():
    """Claims: C4."""
    assert parse_cpu_list("0-1,4") == {0, 1, 4}
    assert parse_cpu_list(" 3 ") == {3}
    assert parse_cpu_list("") == set()
    for bad in ("a", "1-", "3-1", "1,,2", "-1"):
        with pytest.raises(ValueError):
            parse_cpu_list(bad)
    assert format_cpu_list({0, 1, 2, 5, 7, 8}) == "0-2,5,7-8"
    assert format_cpu_list(set()) == "none"


def test_pool_sizing():
    """Claims: C9, C22."""
    assert default_slots(set(range(6))) == 2
    assert default_slots({0}) == 1
    assert cores_per_slot(set(range(6)), 2) == 3
    assert cores_per_slot(set(range(3)), 4) == 1
