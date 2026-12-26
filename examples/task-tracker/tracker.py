"""Small task tracker with JSON persistence and a command-line interface."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PRIORITIES = ("low", "med", "high")
FIELDS = {"id": int, "title": str, "priority": str, "done": bool}


def normalize_priority(priority: str) -> str:
    value = priority.strip().lower()
    if value not in PRIORITIES:
        raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}; got {priority!r}")
    return value


class TaskStore:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.tasks: list[dict] = self._load()

    def _load(self) -> list[dict]:
        if not self.path.exists():
            return []
        try:
            tasks = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"{self.path} is not valid JSON: {exc}") from exc
        if not isinstance(tasks, list) or not all(
            isinstance(t, dict) and all(type(t.get(k)) is kind for k, kind in FIELDS.items())
            for t in tasks
        ):
            raise ValueError(f"{self.path} is not a task list")
        return tasks

    def _save(self) -> None:
        # Replace in one step so an interrupted write cannot truncate the task file.
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.tasks, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, title: str, priority: str = "med") -> dict:
        title = title.strip()
        if not title:
            raise ValueError("title must not be blank")
        task = {
            "id": max((t["id"] for t in self.tasks), default=0) + 1,
            "title": title,
            "priority": normalize_priority(priority),
            "done": False,
        }
        self.tasks.append(task)
        self._save()
        return task

    def complete(self, task_id: int) -> dict:
        for task in self.tasks:
            if task["id"] == task_id:
                task["done"] = True
                self._save()
                return task
        raise KeyError(task_id)

    def filter_by_priority(self, priority: str) -> list[dict]:
        wanted = normalize_priority(priority)
        return [t for t in self.tasks if t["priority"] == wanted]


def format_task(task: dict) -> str:
    return f"{task['id']} [{'x' if task['done'] else ' '}] ({task['priority']}) {task['title']}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", default="tasks.json", help="task file (default: ./tasks.json)")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="add a task")
    add.add_argument("title")
    add.add_argument("--priority", default="med", help="low, med or high")
    done = commands.add_parser("done", help="mark a task complete")
    done.add_argument("id", type=int)
    listing = commands.add_parser("list", help="list tasks")
    listing.add_argument("--priority", help="only show this priority")
    args = parser.parse_args(argv)

    try:
        store = TaskStore(args.file)
        if args.command == "add":
            tasks = [store.add(args.title, args.priority)]
        elif args.command == "done":
            tasks = [store.complete(args.id)]
        elif args.priority is not None:
            tasks = store.filter_by_priority(args.priority)
        else:
            tasks = store.tasks
    except KeyError as exc:
        print(f"error: no task with id {exc.args[0]}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    for task in tasks:
        print(format_task(task))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
