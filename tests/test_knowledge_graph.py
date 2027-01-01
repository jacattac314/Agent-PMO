"""One graph tool for any project: what differs between projects is only the ontology file."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes.kernel.graph import build_graph
from hermes.kernel.graph_schema import OntologyError, load_ontology
from hermes.kernel.graph_sources import file_pattern
from hermes.kernel.ontology import record_run_lineage

ROOT = Path(__file__).resolve().parent.parent

# A project that has nothing to do with software.
RECIPES = {
    "name": "Recipes",
    "kinds": {
        "Recipe": {"about": "Something to cook.", "mention": "[a-z]+-[a-z]+"},
        "Soup": {"is_a": "Recipe", "about": "A recipe eaten with a spoon."},
        "Ingredient": {"about": "Something to buy."},
        "Cook": {"about": "Who wrote it.", "hub": True},
        "Tasting": {"about": "Someone tried a recipe.", "claim": True},
    },
    "links": {
        "uses": {"about": "A recipe needs an ingredient.", "from": "Recipe", "to": ["Ingredient", "Recipe"], "reverse": "used in", "affects": "from"},
        "written by": {"about": "Who wrote it.", "from": "Recipe", "to": "Cook", "reverse": "wrote"},
        "tasted in": {"about": "A tasting is the proof that a recipe works.", "from": "Recipe", "to": "Tasting", "reverse": "tried", "proof": "to"},
        "replaces": {"about": "A newer recipe.", "from": "Recipe", "to": "Recipe", "reverse": "replaced by", "retires": True},
        "goes with": {"about": "Named in the notes.", "from": "Recipe", "to": "Recipe", "reverse": "goes with"},
    },
    "sources": [
        {"read": "json", "files": "recipes/*.json", "make": [
            {"thing": "{kind}", "id": "{_name}", "title": "{title}", "keep": ["minutes", "notes"]},
            {"thing": "Ingredient", "id": "{item}", "each": "needs"},
            {"thing": "Cook", "id": "{cook}"},
            {"thing": "Tasting", "id": "{_name}/{item.by}", "title": "{item.verdict}", "each": "tastings"},
            {"link": "uses", "from": "Recipe:{_name}", "to": "Ingredient:{item}", "each": "needs"},
            {"link": "uses", "from": "Recipe:{_name}", "to": "Recipe:{item}", "each": "base"},
            {"link": "written by", "from": "Recipe:{_name}", "to": "Cook:{cook}"},
            {"link": "tasted in", "from": "Recipe:{_name}", "to": "Tasting:{_name}/{item.by}", "each": "tastings"},
            {"link": "replaces", "from": "Recipe:{_name}", "to": "Recipe:{replaces}"},
            {"link": "goes with", "from": "Recipe:{_name}", "to": ["Recipe"], "mentions_in": ["notes"]}]},
    ],
}
STOCK = {"kind": "recipe", "title": "Chicken stock", "needs": ["chicken", "salt"], "cook": "ana", "tastings": [{"by": "ben", "verdict": "good"}]}
SOUP = {"kind": "soup", "title": "Noodle soup", "needs": ["noodles"], "base": ["chicken-stock"], "cook": "ana", "minutes": 30, "notes": "Serve with garlic-bread, not plain-rice."}
BREAD = {"kind": "recipe", "title": "Garlic bread", "needs": ["bread", "salt"], "cook": "ana"}


class GraphCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="hermes-graph-")
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "project"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                              cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, files: dict[str, object]) -> None:
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")

    def commit(self, message: str = "change") -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def graph(self):
        return build_graph(self.repo, load_ontology(self.repo))

    @staticmethod
    def linked(graph, thing: str) -> set[tuple[str, str]]:
        return {(n["link"], n["id"]) for n in graph.around(graph.find(thing))}


class AnyProject(GraphCase):
    def setUp(self) -> None:
        super().setUp()
        self.write({"knowledge/ontology.json": RECIPES, "recipes/chicken-stock.json": STOCK, "recipes/noodle-soup.json": SOUP,
                    "recipes/garlic-bread.json": BREAD})
        self.commit()

    def test_things_get_their_kind_title_and_links_from_the_ontology_file(self) -> None:
        graph = self.graph()
        soup = graph.things["recipe:noodle-soup"]
        self.assertEqual((soup["kind"], soup["title"], soup["props"]["minutes"]), ("Soup", "Noodle soup", "30"))
        self.assertEqual(self.linked(graph, "noodle-soup"), {("uses", "ingredient:noodles"), ("uses", "recipe:chicken-stock"), ("written by", "cook:ana"),
                                                            ("goes with", "recipe:garlic-bread")})
        self.assertEqual(self.linked(graph, "salt"), {("used in", "recipe:chicken-stock"), ("used in", "recipe:garlic-bread")})

    def test_every_link_says_where_it_came_from(self) -> None:
        graph = self.graph()
        self.assertTrue(graph.links)
        for link in graph.links:
            self.assertRegex(link["where"][0], r"^recipes/[\w-]+\.json$")

    def test_impact_follows_only_links_that_pass_a_change_on(self) -> None:
        hit = {(n["id"], n["depth"]) for n in self.graph().impact("ingredient:chicken")}
        self.assertEqual(hit, {("recipe:chicken-stock", 1), ("recipe:noodle-soup", 2)})
        self.assertEqual({n["id"] for n in self.graph().impact("ingredient:chicken", depth=1)}, {"recipe:chicken-stock"})

    def test_why_shows_the_proof_and_says_when_it_is_only_a_claim(self) -> None:
        graph = self.graph()
        self.assertEqual([(n["id"], n["doubt"]) for n in graph.why("recipe:chicken-stock")], [("tasting:chicken-stock/ben", "only a claim: nothing backs it up")])
        self.assertEqual(graph.why("recipe:garlic-bread"), [])

    def test_path_goes_through_a_shared_hub_only_as_a_last_resort(self) -> None:
        graph = self.graph()
        ends = [(s["from"], s["to"]) for s in graph.path("ingredient:noodles", "ingredient:chicken")]
        self.assertEqual(ends, [("recipe:noodle-soup", "ingredient:noodles"), ("recipe:noodle-soup", "recipe:chicken-stock"),
                                ("recipe:chicken-stock", "ingredient:chicken")])
        self.write({"recipes/plain-rice.json": {"kind": "recipe", "title": "Rice", "needs": ["rice"], "cook": "ana"}, "recipes/noodle-soup.json": {**SOUP, "notes": ""}})
        self.assertIn("cook:ana", {s["to"] for s in self.graph().path("ingredient:rice", "ingredient:noodles")})
        self.write({"recipes/lone-egg.json": {"kind": "recipe", "title": "Egg", "needs": ["egg"]}})
        self.assertEqual(self.graph().path("ingredient:egg", "ingredient:noodles"), [])

    def test_path_prefers_a_longer_way_over_one_through_a_hub(self) -> None:
        chain = {f"recipes/{a}.json": {"kind": "recipe", "title": a, "cook": "ana", "base": [b]} for a, b in (("one-a", "two-a"), ("two-a", "three-a"), ("three-a", "four-a"))}
        self.write({**chain, "recipes/four-a.json": {"kind": "recipe", "title": "four-a", "cook": "ana"}})
        self.assertEqual([s["link"] for s in self.graph().path("recipe:one-a", "recipe:four-a")], ["uses", "uses", "uses"])

    def test_a_short_name_that_fits_two_things_is_not_guessed(self) -> None:
        setup = json.loads(json.dumps(RECIPES))
        setup["kinds"]["Recipe"]["short_ids"] = True
        self.write({"knowledge/ontology.json": setup, "recipes/apple-pie-one.json": {"kind": "recipe", "title": "1"}, "recipes/apple-pie-two.json": {"kind": "recipe", "title": "2"},
                    "recipes/menu.json": {"kind": "recipe", "title": "Menu", "base": ["apple-pie", "noodle-s"]}})
        graph = self.graph()
        self.assertEqual(self.linked(graph, "recipe:menu"), {("uses", "recipe:noodle-soup")})
        self.assertEqual([x["what"] for x in graph.left_out], ["uses -> Recipe:apple-pie"])

    def test_the_most_exact_kind_wins_whatever_the_order(self) -> None:
        setup = json.loads(json.dumps(RECIPES))
        setup["sources"][0]["make"].append({"thing": "Recipe", "id": "{_name}"})
        self.write({"knowledge/ontology.json": setup})
        self.assertEqual(self.graph().things["recipe:noodle-soup"]["kind"], "Soup")

    def test_a_huge_file_is_reported_instead_of_read(self) -> None:
        with mock.patch("hermes.kernel.graph_sources.MAX_BYTES", 150):
            self.assertIn({"what": "recipes/noodle-soup.json", "why": "the file is too large to read", "where": "recipes/noodle-soup.json"}, self.graph().left_out)

    def test_a_replaced_thing_stays_visible_but_proves_and_passes_on_nothing(self) -> None:
        self.write({"recipes/better-stock.json": {"kind": "recipe", "title": "Better", "needs": ["chicken"], "replaces": "chicken-stock"}})
        graph = self.graph()
        self.assertTrue(graph.things["recipe:chicken-stock"]["retired"])
        self.assertEqual({n["id"] for n in graph.impact("ingredient:chicken")}, {"recipe:better-stock"})

    def test_a_loop_does_not_hang(self) -> None:
        self.write({"recipes/chicken-stock.json": {**STOCK, "base": ["noodle-soup"]}})
        self.assertIn("recipe:noodle-soup", {n["id"] for n in self.graph().impact("recipe:chicken-stock", depth=99)})

    def test_a_reference_that_leads_nowhere_is_reported_and_left_out(self) -> None:
        self.write({"recipes/garlic-bread.json": {**BREAD, "base": ["sour-dough", "sour-dough"]}})
        graph = self.graph()
        self.assertEqual([(x["what"], x["where"]) for x in graph.left_out], [("uses -> Recipe:sour-dough", "recipes/garlic-bread.json")])

    def test_a_link_between_the_wrong_kinds_is_left_out(self) -> None:
        bad = json.loads(json.dumps(RECIPES))
        bad["sources"][0]["make"].append({"link": "written by", "from": "Cook:{cook}", "to": "Recipe:{_name}"})
        self.write({"knowledge/ontology.json": bad})
        self.assertIn("written by cannot go from Cook", self.graph().left_out[0]["why"])

    def test_one_broken_file_does_not_hide_the_rest(self) -> None:
        self.write({"recipes/broken.json": "{oops", "recipes/number.json": 7})
        self.git("add", "-A")
        graph = self.graph()
        self.assertEqual({x["where"] for x in graph.left_out}, {"recipes/broken.json", "recipes/number.json"})
        self.assertIn("recipe:noodle-soup", graph.things)

    def test_an_unclear_name_lists_the_choices_instead_of_guessing(self) -> None:
        self.write({"recipes/salt.json": {"kind": "recipe", "title": "Just salt"}})
        self.git("add", "-A")
        with self.assertRaisesRegex(LookupError, "ingredient:salt.*recipe:salt"):
            self.graph().find("salt")
        with self.assertRaisesRegex(LookupError, "recipe:noodle-soup"):
            self.graph().find("noodle")
        self.assertEqual(self.graph().find("recipe:salt"), "recipe:salt")

    def test_secrets_and_contact_details_are_hidden(self) -> None:
        token = "gh" + "p_" + "a1B2" * 9
        self.write({"recipes/noodle-soup.json": {**SOUP, "title": f"Ask me@private.test with {token}", "notes": "call 100.101.2.3"},
                    "recipes/me@private.test.json": {**BREAD, "cook": "me@private.test"}, "recipes/you.json": {**BREAD, "cook": "you@private.test"}})
        graph = self.graph()
        for private in ("me@private.test", "you@private.test", token, "100.101.2.3"):
            self.assertNotIn(private, json.dumps(graph.to_dict()))
        hidden = [i for i in graph.things if i.startswith("cook:") and i != "cook:ana"]
        self.assertEqual(hidden, ["cook:[hidden]-1", "cook:[hidden]-2"], "two people stay two people, and the name gives no clue")

    def test_a_field_in_the_data_is_never_mistaken_for_one_the_tool_adds(self) -> None:
        setup = json.loads(json.dumps(RECIPES))
        setup["sources"][0]["make"][0] |= {"keep": ["path", "_path"]}
        self.write({"knowledge/ontology.json": setup, "recipes/noodle-soup.json": {**SOUP, "path": "from the data", "_path": "forged"}})
        self.assertEqual(self.graph().things["recipe:noodle-soup"]["props"], {"path": "from the data", "_path": "recipes/noodle-soup.json"})


class OntologyFile(GraphCase):
    def refuses(self, change, why: str) -> None:
        setup = json.loads(json.dumps(RECIPES))
        change(setup)
        self.write({"knowledge/ontology.json": setup})
        with self.assertRaisesRegex(OntologyError, why):
            load_ontology(self.repo)

    def test_mistakes_are_named(self) -> None:
        self.refuses(lambda s: s["links"]["uses"].update(to="Spice"), "uses.*unknown kind.*Spice")
        self.refuses(lambda s: s["links"]["uses"].update(affects="both"), "uses.*affects")
        self.refuses(lambda s: s["links"]["uses"].pop("reverse"), "uses.*reverse")
        self.refuses(lambda s: s["kinds"]["Recipe"].update(is_a="Soup"), "is_a.*loop")
        self.refuses(lambda s: s["kinds"]["Recipe"].update(mention="["), "Recipe.*mention")
        self.refuses(lambda s: s["kinds"]["Recipe"].update(colour="red"), "Recipe.*colour")
        self.refuses(lambda s: s["sources"][0].update(read="shell"), "read.*shell")
        self.refuses(lambda s: s["sources"][0]["make"][4].update(link="eats"), "unknown link.*eats")
        self.refuses(lambda s: s["sources"][0]["make"][4].update(to="Spice:{item}"), "unknown kind.*Spice")
        self.refuses(lambda s: s.update(include=["nope"]), "nope.*code")
        self.write({"knowledge/ontology.json": "{oops"})
        with self.assertRaisesRegex(OntologyError, "not valid JSON"):
            load_ontology(self.repo)

    def test_file_patterns_mean_what_they_mean_elsewhere(self) -> None:
        names = ["adrs/0001-a.md", "adrs/README.md", "adrs/old/0002-b.md", "a.md", "x[1].md"]
        for glob, wanted in (("adrs/[0-9]*.md", names[:1]), ("adrs/[!0-9]*.md", names[1:2]), ("**/*.md", names), ("adrs/**", names[:3]), ("?.md", ["a.md"]), ("x[[]1].md", names[4:])):
            with self.subTest(glob):
                self.assertEqual([n for n in names if file_pattern(glob).fullmatch(n)], wanted)

    def test_it_cannot_read_outside_the_project(self) -> None:
        for files in ("../*.json", "/etc/*.json", "recipes/../../*.json"):
            self.refuses(lambda s, f=files: s["sources"][0].update(files=f), "outside")
        for files in (".git/*", "**/.env", ".env.local"):
            self.refuses(lambda s, f=files: s["sources"][0].update(files=f, local=True), "private")
        everything = {"kinds": RECIPES["kinds"], "sources": [{"read": "text", "files": "**/*", "local": True, "make": [{"thing": "Recipe", "id": "{_path}"}]}]}
        self.write({"knowledge/ontology.json": everything, ".env": "PASSWORD=x", "config/.env.local": "PASSWORD=x"})
        self.assertEqual(set(self.graph().things), {"recipe:knowledge/ontology.json"})
        (self.repo.parent / "secret.json").write_text(json.dumps(STOCK))
        (self.repo / "recipes").mkdir(exist_ok=True)
        (self.repo / "recipes" / "link.json").symlink_to(self.repo.parent / "secret.json")
        self.write({"knowledge/ontology.json": RECIPES})
        self.git("add", "recipes")  # not everything: the Mac sandbox lets nobody read .env files
        self.assertNotIn("recipe:link", self.graph().things)


    def test_the_example_in_the_guide_works(self) -> None:
        guide = (ROOT / "docs" / "knowledge-graph.md").read_text(encoding="utf-8")
        self.write({"knowledge/ontology.json": guide.split("```json\n")[1].split("```")[0], "api/main.py": '@app.get("/api/cart")\n', "ui/cart.js": "fetch('/api/cart')"})
        graph = self.graph()
        self.assertEqual([n["id"] for n in graph.impact("file:api/main.py")], ["route:/api/cart", "file:ui/cart.js"])
        self.assertEqual(graph.unused, [])


class CodeProject(GraphCase):
    def test_without_an_ontology_file_a_repository_still_gets_a_graph(self) -> None:
        self.write({"app.py": "x = 1\n", "odd näme.py": "", "docs/guide.md": "# The `guide`\n\nThis is docs/guide.md. See #7, then start with app.py.\n",
                    "old.py": "", ".gitignore": "*.log\n", "debug.log": ""})
        first = self.commit("Add the app (#7)")
        self.git("checkout", "-qb", "work")
        self.write({"app.py": "x = 2\n"})
        (self.repo / "old.py").unlink()
        inner = self.commit("Change it")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "work", "-m", "Merge pull request #8 from me/work\n\nMake x two")
        graph = self.graph()
        self.assertEqual((graph.things["file:docs/guide.md"]["kind"], graph.things["file:docs/guide.md"]["title"]), ("Document", "The guide"))
        self.assertEqual(self.linked(graph, "app.py"), {("changed in", f"commit:{first}"), ("changed in", f"commit:{inner}"), ("mentioned in", "file:docs/guide.md")})
        self.assertIn("file:odd näme.py", graph.things)
        self.assertNotIn("file:debug.log", graph.things)
        self.assertEqual(graph.left_out, [], "a file that was deleted since is not a broken reference")
        self.assertEqual(graph.things["pull-request:8"]["title"], "Make x two")
        self.assertIn(("part of", "pull-request:8"), self.linked(graph, inner[:8]))
        self.assertIn(("mentions", "pull-request:7"), self.linked(graph, "guide.md"))
        self.assertEqual(graph.find("#8"), "pull-request:8")
        self.assertNotIn("file:docs/guide.md", {n["id"] for n in graph.around("file:docs/guide.md")}, "naming yourself is not a link")
        self.assertEqual([n["id"] for n in graph.impact("file:app.py")], ["file:docs/guide.md"])

    def test_changing_a_python_file_reaches_the_files_that_import_it(self) -> None:
        self.write({"src/shop/__init__.py": "", "src/shop/price.py": "import json\n", "src/shop/cart.py": "from .price import total\nfrom . import tax\n",
                    "src/shop/tax.py": "def late():\n    import shop.price\n", "tests/test_cart.py": "from shop.cart import Cart\nfrom shop import VERSION\n",
                    "src/shop/deep/price.py": "", "src/shop/deep/sale.py": "from ..price import total\n", "broken.py": "def (:\n"})
        self.git("add", "-A")
        graph = self.graph()
        self.assertEqual({(n["id"], n["depth"]) for n in graph.impact("file:src/shop/price.py")},
                         {("file:src/shop/cart.py", 1), ("file:src/shop/tax.py", 1), ("file:src/shop/deep/sale.py", 1), ("file:tests/test_cart.py", 2)})
        self.assertIn(("imports", "file:src/shop/__init__.py"), self.linked(graph, "test_cart.py"))
        self.assertEqual([(x["what"], x["why"]) for x in graph.left_out], [("broken.py", "not valid Python")])

    def test_strange_commit_messages_cannot_break_or_forge_the_history(self) -> None:
        self.write({"a.py": ""})
        odd = self.commit("odd \x1e\x1f message\n\nbody \x1f\x1ef\x1ec\x1fb.py")
        graph = self.graph()
        self.assertEqual(self.linked(graph, odd), {("changes", "file:a.py")})

    def test_a_commit_belongs_to_the_pull_request_it_was_first_merged_with(self) -> None:
        self.write({"a.py": ""})
        self.commit("start")
        for branch, name in (("outer", "b.py"), ("inner", "c.py")):
            self.git("checkout", "-qb", branch)
            self.write({name: ""})
            last = self.commit(f"add {name}")
        self.git("checkout", "-q", "outer")
        self.git("merge", "-q", "--no-ff", "inner", "-m", "Merge pull request #2 from me/inner")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "outer", "-m", "Merge pull request #1 from me/outer")
        self.assertIn(("part of", "pull-request:2"), self.linked(self.graph(), last))

    def test_it_says_when_part_of_the_history_is_missing(self) -> None:
        self.write({"a.py": "1"})
        self.commit("one")
        self.write({"a.py": "2"})
        self.commit("two")
        self.assertEqual(self.graph().notes, [])
        copy = self.repo.parent / "copy"
        self.git("clone", "-q", "--depth", "1", f"file://{self.repo}", str(copy))
        self.assertIn("only part of its Git history", build_graph(copy, load_ontology(copy)).notes[0])
        setup = {"include": ["code"], "sources": [{"read": "commits", "limit": 1, "make": [{"thing": "Commit", "id": "{sha}"}]}]}
        self.write({"knowledge/ontology.json": setup})
        self.assertIn("newest 1 commits", self.graph().notes[0])

    def test_a_setup_file_can_pick_things_out_of_text(self) -> None:
        setup = {"include": ["code"], "kinds": {"Route": {"about": "A web address the app answers.", "mention": "/api/[\\w/-]+"}},
                 "links": {"serves": {"about": "The file answers it.", "from": "File", "to": "Route", "reverse": "served by", "affects": "to"},
                           "calls": {"about": "The file asks for it.", "from": "File", "to": "Route", "reverse": "called by", "affects": "from"}},
                 "sources": [{"read": "text", "files": "server.py", "find": "@app\\.(?P<method>get|post)\\(\"(?P<route>[^\"]+)\"", "make": [
                                 {"thing": "Route", "id": "{route}", "title": "{method} {route}"}, {"link": "serves", "from": "File:{_path}", "to": "Route:{route}"}]},
                             {"read": "text", "files": "ui.js", "make": [{"link": "calls", "from": "File:{_path}", "to": ["Route"], "mentions_in": ["_text"]}]}]}
        self.write({"knowledge/ontology.json": setup, "server.py": "import price\n@app.get(\"/api/cart\")\ndef cart(): ...\n@app.post(\"/api/pay\")\ndef pay(): ...\n",
                    "price.py": "", "ui.js": "fetch('/api/pay')"})
        self.git("add", "-A")
        graph = self.graph()
        self.assertEqual({t["title"] for t in graph.things.values() if t["kind"] == "Route"}, {"get /api/cart", "post /api/pay"})
        self.assertEqual(next(k["where"] for k in graph.links if k["to"] == "route:/api/pay" and k["link"] == "serves"), ["server.py:4"])
        self.assertIn(("file:ui.js", 3), {(n["id"], n["depth"]) for n in graph.impact("file:price.py", depth=3)})
        for bad, why in (("(", "find is not a valid pattern"), ("get", "find needs a named part")):
            setup["sources"][0]["find"] = bad
            self.write({"knowledge/ontology.json": setup})
            with self.assertRaisesRegex(OntologyError, why):
                load_ontology(self.repo)

    def test_an_empty_repository_is_an_empty_graph(self) -> None:
        self.assertEqual(self.graph().things, {})

    def test_a_folder_without_git_is_refused_clearly(self) -> None:
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(OntologyError, "not a Git repository"):
            build_graph(Path(folder), load_ontology(Path(folder)))


class AgentPmo(GraphCase):
    """This repository's own ontology."""

    def finding(self, **more: object) -> dict:
        return {"topic": "calc.adds", "kind": "fact", "value": "yes", "claim": "add() in calc.py adds.", "agent": "claude", "source": "docs",
                "recorded_at": "2027-01-01T00:00:00Z", "confidence": "high", "evidence": [], "depends_on": [], "supersedes": [], **more}

    def test_a_finding_leads_to_the_run_that_proved_it(self) -> None:
        self.write({"calc.py": "", "knowledge/ontology.json": (ROOT / "knowledge" / "ontology.json").read_text(encoding="utf-8")})
        merged = self.commit("Hermes verified merge")
        record_run_lineage(
            self.repo / ".hermes" / "ontology.jsonl", repo_name="project", base_branch="main", task_id="run-1234abcd", task_title="Fix add()",
            wt_branch="b", base_commit="0" * 40, agent_name="claude", agent_exit=0, sandbox_backend="srt", verdict_status="verified",
            secret_findings=0, problems=[], approval_id="ap-1", approved=True, commit_sha=merged, merged=True)
        self.write({"knowledge/records/calc.adds--claude-1.json": self.finding(kind="defect", value="no"),
                    "knowledge/records/calc.adds--claude-2.json": self.finding(
                        supersedes=["calc.adds--claude-1"], evidence=[{"check": "the tests", "result": "pass", "ref": merged[:7]}]),
                    "knowledge/records/task.ship--gemini-3.json": self.finding(topic="task.ship", kind="task", value="open", agent="gemini", depends_on=["calc.adds"])})
        self.commit("Record it")
        graph = self.graph()
        self.assertEqual(graph.things["topic:calc.adds"]["kind"], "Fact")
        self.assertEqual(graph.things["topic:calc.adds"]["title"], "calc.adds", "agents may disagree, so a topic does not show one answer as the truth")
        self.assertEqual([n["doubt"] for n in graph.why("topic:task.ship")], ["only a claim: nothing backs it up"])
        self.assertFalse(any(n["doubt"] for n in graph.why("topic:calc.adds")))
        proof = [n["id"] for n in graph.why("topic:calc.adds")]
        self.assertEqual(proof, ["file:knowledge/records/calc.adds--claude-2.json", f"commit:{merged}", "approval:ap-1", "check:run-1234abcd",
                                 "agent-run:run-1234abcd", "job:run-1234abcd"])
        self.assertIn("topic:task.ship", {n["id"] for n in graph.impact("file:calc.py", depth=3)})
        self.assertEqual(graph.left_out, [])

    def test_proof_that_cannot_be_seen_here_is_not_called_no_proof(self) -> None:
        proof = {"check": "the tests", "result": "pass"}
        self.write({"knowledge/ontology.json": (ROOT / "knowledge" / "ontology.json").read_text(encoding="utf-8"), "a.py": ""})
        here = self.commit()
        self.write({"knowledge/records/a--claude-1.json": self.finding(topic="a.one", evidence=[{**proof, "ref": "0123abc"}]),
                    "knowledge/records/b--claude-2.json": self.finding(topic="b.two", evidence=[{**proof, "ref": "0123abc"}, {**proof, "ref": here}])})
        self.git("add", "-A")
        graph = self.graph()
        self.assertEqual([n["doubt"] for n in graph.why("topic:a.one")], ["its proof is named but is not in this copy"])
        self.assertEqual([n["doubt"] for n in graph.why("topic:b.two")], ["", ""])

    def test_this_repository_builds_and_its_findings_are_connected(self) -> None:
        graph = build_graph(ROOT, load_ontology(ROOT))
        findings = [i for i, t in graph.things.items() if t["kind"] == "Finding"]
        self.assertEqual(len(findings), len(list((ROOT / "knowledge" / "records").glob("*.json"))))
        loose = [i for i in findings if not any(n["link"] == "is about" for n in graph.around(i)) and not graph.things[i]["retired"]]
        self.assertEqual(loose, [])
        self.assertTrue(all("lead" in x["why"] for x in graph.left_out), [x for x in graph.left_out if "lead" not in x["why"]][:3])


if __name__ == "__main__":
    unittest.main()
