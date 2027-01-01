"""`hermes graph`, its page, and the same questions asked by an agent."""
from __future__ import annotations

import contextlib
import io
import json
import re
import subprocess
import sys
from pathlib import Path

from hermes.cli import main
from tests.test_knowledge_graph import BREAD, RECIPES, SOUP, STOCK, GraphCase

SERVER = Path(__file__).resolve().parent.parent / "scripts" / "knowledge_mcp.py"


class GraphCommand(GraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.write({"knowledge/ontology.json": RECIPES, "recipes/chicken-stock.json": STOCK, "recipes/noodle-soup.json": SOUP, "recipes/garlic-bread.json": BREAD})
        self.commit()

    def ask(self, *args: str, fails: bool = False) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["graph", *args, "--repo", str(self.repo)])
        self.assertEqual(code, 1 if fails else 0, out.getvalue())
        return out.getvalue()

    def test_the_summary_counts_things_and_shows_what_is_missing(self) -> None:
        self.write({"recipes/garlic-bread.json": {**BREAD, "base": ["sour-dough"]}})
        said = self.ask()
        self.assertRegex(said, r"Recipes: 9 things, \d+ links")
        self.assertIn("Ingredient 4", said)
        self.assertIn("uses -> Recipe:sour-dough", said)

    def test_a_rule_that_never_fits_is_named(self) -> None:
        setup = json.loads(json.dumps(RECIPES))
        setup["sources"][0]["make"].append({"thing": "Cook", "id": "{chef}"})
        self.write({"knowledge/ontology.json": setup})
        setup["sources"].append({"read": "text", "files": "recipies/*.md", "make": [{"thing": "Cook", "id": "{_name}"}]})
        self.write({"knowledge/ontology.json": setup})
        said = self.ask()
        self.assertIn("source 1 (json), rule 11 (Cook)", said)
        self.assertIn("source 2 (text): no file matches recipies/*.md", said)

    def test_each_question_gets_an_answer_with_its_source(self) -> None:
        self.assertRegex(self.ask("show", "noodle-soup"), r"uses\n +noodles +\[recipes/noodle-soup\.json\]\n +chicken-stock: Chicken stock +\[recipes/noodle-soup\.json\]")
        impact = self.ask("impact", "chicken")
        self.assertRegex(impact, r"(?s)chicken-stock: Chicken stock.*\n    +noodle-soup: Noodle soup", "a second step is indented")
        self.assertIn("nothing backs it up", self.ask("why", "chicken-stock"))
        self.assertIn("No proof", self.ask("why", "garlic-bread"))
        self.assertIn("used in", self.ask("path", "salt", "chicken"))
        self.write({"recipes/lone-egg.json": {"kind": "recipe", "title": "Egg", "needs": ["egg"]}})
        self.assertIn("not connected", self.ask("path", "egg", "salt"))

    def test_answers_can_be_read_by_a_program(self) -> None:
        self.assertEqual(json.loads(self.ask("--json"))["things"], 9)
        self.assertEqual([n["id"] for n in json.loads(self.ask("impact", "chicken", "--depth", "1", "--json"))], ["recipe:chicken-stock"])
        self.assertIn("nothing is called pizza", json.loads(self.ask("show", "pizza", "--json", fails=True))["error"])

    def test_mistakes_are_explained(self) -> None:
        self.assertIn("nothing is called pizza", self.ask("show", "pizza", fails=True))
        self.assertIn("needs one thing", self.ask("show", fails=True))
        self.assertIn("needs two things", self.ask("path", "salt", fails=True))
        self.write({"knowledge/ontology.json": "{oops"})
        self.assertIn("not valid JSON", self.ask(fails=True))

    def test_it_works_from_a_folder_inside_the_project_and_with_another_setup_file(self) -> None:
        other = self.repo.parent / "other.json"
        other.write_text(json.dumps({"name": "Plain", "include": ["code"]}))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["graph", "--repo", str(self.repo / "recipes")]), 0)
        self.assertIn("Recipes: 9 things", out.getvalue())
        self.assertIn("Plain: ", self.ask("--ontology", str(other)))

    def test_the_page_holds_the_graph_and_nothing_can_break_out_of_it(self) -> None:
        self.write({"recipes/noodle-soup.json": {**SOUP, "title": "</script><script>alert(1)</script><!--"}})
        self.ask("page")
        page = (self.repo / ".hermes" / "graph.html").read_text(encoding="utf-8")
        data = re.search(r'<script type="application/json" id="graph">(.*?)</script>', page, re.S)[1]
        self.assertIn("</script><script>alert(1)</script><!--", json.loads(data)["things"]["recipe:noodle-soup"]["title"])
        self.assertIn("only a claim", json.loads(data)["things"]["tasting:chicken-stock/ben"]["doubt"], "without this the page cannot warn")
        self.assertNotIn("alert(1)</script>", page)
        self.assertIsNone(re.search(r"(?:src|href)=[\"']?https?:|url\(|@import|fetch\(", page), "the page must not load or send anything")
        self.assertEqual(self.git("status", "--porcelain", ".hermes"), "", "the page stays out of Git")

    def test_the_page_is_not_written_through_a_planted_link(self) -> None:
        target = self.repo.parent / "precious.txt"
        target.write_text("keep me")
        (self.repo / ".hermes").mkdir()
        (self.repo / ".hermes" / "graph.html").symlink_to(target)
        self.assertIn("link", self.ask("page", fails=True))
        (self.repo / ".hermes" / "graph.html").unlink()
        (self.repo / ".hermes").rmdir()
        (self.repo / ".hermes").symlink_to(self.repo.parent)
        self.assertIn("link", self.ask("page", fails=True))
        self.assertEqual(target.read_text(), "keep me")
        self.assertFalse((self.repo.parent / "graph.html").exists())
        self.ask("page", "--out", str(self.repo.parent / "mine.html"))
        self.assertIn("Noodle soup", (self.repo.parent / "mine.html").read_text())

    def test_an_agent_can_ask_the_same_questions(self) -> None:
        def call(**args: str) -> tuple[bool, str]:
            line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "knowledge_graph", "arguments": args}})
            done = subprocess.run([sys.executable, str(SERVER), "--agent", "claude", "--root", str(self.repo)], input=line + "\n", capture_output=True, text=True, timeout=30)
            result = json.loads(done.stdout)["result"]
            return not result["isError"], result["content"][0]["text"]

        self.assertEqual(call(question="impact", thing="chicken"), (True, self.ask("impact", "chicken").strip()))
        self.assertIn("Recipes: 9 things", call(question="summary")[1])
        self.assertIn("used in", call(question="path", thing="salt", other="chicken")[1])
        self.assertEqual(call(question="show", thing="pizza")[0], False)
        self.assertEqual(call(question="drop")[0], False)
