# League standings

Write one Python function, standard library only:

    def standings(results: list[tuple[str, str, int, int]]) -> list[dict]

Each result is `(home, away, home_goals, away_goals)`. Return one dict per team, best first, with exactly these keys:
`team, played, won, drawn, lost, gf, ga, gd, points, rank`.

- A win is 3 points, a draw 1, a loss 0. `gd` is `gf - ga`.
- Order by points, then by results between the teams level on points only (a mini-table of just their matches: points, then goal difference), then overall goal difference, then goals scored, then team name A to Z.
- The mini-table is worked out once per group of teams level on points. It isn't recalculated for smaller groups inside it.
- `rank` starts at 1. Teams share a rank only when everything except the name is equal, and the next rank then skips ahead (1, 2, 2, 4).
- Ignore a result where a team plays itself. Raise `ValueError` for negative goals.
- Strip spaces around team names. Names that differ only in letter case are the same team, shown as first written.
- No results gives an empty list. Don't change the input.
