"""Read the GitHub knowledge checkout as a JSON catalog without changing it."""
import argparse
import json
from pathlib import Path

from knowledge import Store


def catalog(root: Path, words: str = "") -> dict:
    state = Store(root).state()
    terms = words.casefold().split()

    def matches(entry):
        text = json.dumps(entry, ensure_ascii=False).casefold()
        return all(term in text for term in terms)

    topics = {key: item for key, item in state["topics"].items() if matches([key, item])}
    runs = []
    for path in sorted((root / "knowledge/benchmarks").glob("*/*/index.json")):
        if path.resolve() != path.absolute() or not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("malformed index")
            entry = {"path": relative, **{k: data.get(k) for k in
                     ("suite", "mode", "metric", "evaluator", "totals")}}
            entry["workers"] = [{k: worker.get(k) for k in ("name", "scores", "regressions", "reason")}
                                for worker in data.get("workers", [])]
        except (OSError, ValueError, AttributeError, TypeError):
            entry = {"path": relative, "error": "Unreadable benchmark index"}
        if matches(entry):
            runs.append(entry)
    return {"state_id": state["state_id"], "topics": topics, "benchmarks": runs}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("words", nargs="*")
    args = parser.parse_args()
    print(json.dumps(catalog(Path(__file__).resolve().parents[1], " ".join(args.words)), indent=2))
