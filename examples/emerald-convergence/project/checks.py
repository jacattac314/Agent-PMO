"""The checks a solution has to pass. Each runs alone, in its own process: python -I checks.py solution.py NAME"""
import copy
import importlib.util
import sys


def rows(table, *keys):
    return [tuple(row[k] for k in keys) for row in table]


def check_empty(f):
    assert f([]) == []


def check_points(f):
    assert rows(f([("A", "B", 2, 0), ("B", "C", 1, 1)]), "team", "points") == [("A", 3), ("C", 1), ("B", 1)]


def check_totals(f):
    top = f([("A", "B", 3, 1), ("C", "A", 2, 2), ("B", "A", 1, 0)])
    a = next(r for r in top if r["team"] == "A")
    assert {k: a[k] for k in ("played", "won", "drawn", "lost", "gf", "ga", "gd", "points")} == dict(
        played=3, won=1, drawn=1, lost=1, gf=5, ga=4, gd=1, points=4)


def check_exact_keys(f):
    assert set(f([("A", "B", 1, 0)])[0]) == {"team", "played", "won", "drawn", "lost", "gf", "ga", "gd", "points", "rank"}


def check_head_to_head_first(f):
    # A and B are level on points. B has the far better goal difference, but A beat B.
    games = [("A", "B", 1, 0), ("B", "X", 5, 0), ("X", "Y", 3, 0), ("X", "Z", 1, 0)]
    order = [r["team"] for r in f(games)]
    assert order == ["X", "A", "B", "Z", "Y"], order


def check_three_way_tie(f):
    # A, B and X each beat one of the others, so goal difference inside the mini-table decides
    games = [("A", "B", 1, 0), ("B", "X", 5, 0), ("X", "A", 1, 0), ("A", "Q", 0, 0), ("B", "Q", 0, 0), ("X", "Q", 0, 0)]
    order = [r["team"] for r in f(games)]
    assert order == ["B", "A", "X", "Q"], order


def check_mini_table_once(f):
    # A, B, C and D all finish on 6. B beat D, but D leads B on goal difference in the one mini-table.
    games = [("A", "B", 2, 0), ("B", "C", 1, 0), ("C", "A", 3, 0), ("D", "A", 5, 0), ("B", "D", 2, 0), ("C", "D", 0, 1),
             ("A", "Z", 1, 0), ("C", "Z", 1, 0)]
    order = [r["team"] for r in f(games)]
    assert order == ["D", "B", "C", "A", "Z"], order


def check_shared_rank_skips(f):
    games = [("A", "B", 1, 1), ("C", "D", 1, 1), ("E", "F", 2, 0)]
    assert rows(f(games), "team", "rank") == [("E", 1), ("A", 2), ("B", 2), ("C", 2), ("D", 2), ("F", 6)]


def check_name_order(f):
    assert [r["team"] for r in f([("Zed", "Amy", 0, 0)])] == ["Amy", "Zed"]


def check_self_match_ignored(f):
    assert f([("A", " a ", 4, 0)]) == []


def check_negative_goals(f):
    try:
        f([("A", "B", -1, 0)])
    except ValueError:
        return
    raise AssertionError("no ValueError for negative goals")


def check_names_merge(f):
    table = f([(" Rovers", "City", 1, 0), ("rovers ", "CITY", 2, 0)])
    assert rows(table, "team", "played", "points") == [("Rovers", 2, 6), ("City", 2, 0)]


def check_input_untouched(f):
    games = [("A", "B", 1, 0), ("B", "A", 0, 0)]
    before = copy.deepcopy(games)
    f(games)
    assert games == before


CHECKS = {k[6:].replace("_", " "): v for k, v in list(globals().items()) if k.startswith("check_")}

if __name__ == "__main__":
    spec = importlib.util.spec_from_file_location("solution", sys.argv[1])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    CHECKS[sys.argv[2]](module.standings)
