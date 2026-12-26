"""A known-good answer. It proves the checks can be passed. The models never see it."""


def standings(results):
    names, rows, games = {}, {}, []
    for home, away, hg, ag in results:
        if hg < 0 or ag < 0:
            raise ValueError("goals can't be negative")
        h, a = home.strip().casefold(), away.strip().casefold()
        if h == a:
            continue
        names.setdefault(h, home.strip())
        names.setdefault(a, away.strip())
        games.append((h, a, hg, ag))

    def table(matches, teams):
        t = {k: dict(played=0, won=0, drawn=0, lost=0, gf=0, ga=0, gd=0, points=0) for k in teams}
        for h, a, hg, ag in matches:
            for k, f, g in ((h, hg, ag), (a, ag, hg)):
                r = t[k]
                r["played"] += 1
                r["gf"] += f
                r["ga"] += g
                r["gd"] = r["gf"] - r["ga"]
                r["won" if f > g else "drawn" if f == g else "lost"] += 1
                r["points"] += 3 if f > g else f == g
        return t

    rows = table(games, names)
    keys = {}
    for k, r in rows.items():
        level = {j for j in rows if rows[j]["points"] == r["points"]}
        mini = table([g for g in games if g[0] in level and g[1] in level], level)[k]
        keys[k] = (-r["points"], -mini["points"], -mini["gd"], -r["gd"], -r["gf"])
    order = sorted(rows, key=lambda k: (keys[k], names[k]))
    out = []
    for i, k in enumerate(order):
        rank = out[-1]["rank"] if i and keys[k] == keys[order[i - 1]] else i + 1
        out.append({"team": names[k], **rows[k], "rank": rank})
    return out
