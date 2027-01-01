# Knowledge graph

`hermes graph` shows how the things in a project are connected: what depends on a file, why a finding is believed, which pull request a commit belongs to. It works in any Git repository. What differs between projects is one setup file, the **ontology**.

Nothing is stored. The graph is read from the project's files and Git history each time, so it is never out of date. The reasons are in [ADR 0010](../adrs/0010-reusable-knowledge-graph.md).

## Ask

```bash
hermes graph                                   # what there is, and what could not be linked
hermes graph show packet.py                    # everything one step away
hermes graph impact hermes/kernel/worktree.py  # what may be wrong or break if it changes
hermes graph why shared-memory.format          # the proof behind it, and the proof behind that
hermes graph path packet.py '#27'              # how two things are related
hermes graph page                              # one page to click through, in .hermes/graph.html
```

Name a thing by its file name, topic, `#27` for a pull request, or the start of a commit. If the name fits several things, you get the list to choose from. Add `--repo <folder>` for another project, `--json` for a program, `--depth N` to follow more steps.

Agents ask the same questions with the `knowledge_graph` tool of the shared memory server.

The page works offline and sends nothing. It holds the whole graph, so share it only with people who may read the project.

## Use it in another project

Without a setup file you get files, documents, Python imports, commits and pull requests. To add what matters in your project, create `knowledge/ontology.json`. This one adds the addresses of a web app, and which files call them:

```json
{
  "name": "Web shop",
  "include": ["code"],
  "kinds": {
    "Route": {"about": "A web address the app answers.", "mention": "/api/[\\w/-]+"}
  },
  "links": {
    "serves": {"about": "The file answers this address.", "from": "File", "to": "Route", "reverse": "served by", "affects": "to"},
    "calls": {"about": "The file asks for this address.", "from": "File", "to": "Route", "reverse": "called by", "affects": "from"}
  },
  "sources": [
    {"read": "text", "files": "api/*.py", "find": "@app\\.(?P<method>get|post)\\(\"(?P<route>[^\"]+)\"", "make": [
      {"thing": "Route", "id": "{route}", "title": "{method} {route}"},
      {"link": "serves", "from": "File:{_path}", "to": "Route:{route}"}
    ]},
    {"read": "text", "files": "ui/*.js", "make": [
      {"link": "calls", "from": "File:{_path}", "to": ["Route"], "mentions_in": ["_text"]}
    ]}
  ]
}
```

Run `hermes graph` after each change. It names mistakes in the file, rules that never fit anything, and references that lead nowhere. To try a setup file without adding it to the project, use `--ontology <file>`.

[This project's own ontology](../knowledge/ontology.json) is a longer example. It adds findings, topics, decisions and agent runs.

### Kinds

| Setting | Meaning |
| :--- | :--- |
| `about` | One sentence on what it is. Required. |
| `is_a` | The more general kind. A `Document` is a `File`, so every link allowed for a file is allowed for it, and both are named `file:<path>`. |
| `mention` | A pattern that finds its name in text. If the pattern has a group, the group is the name. |
| `paths` | Names are paths, so `guide.md` in `docs/` can mean `docs/guide.md`. |
| `short_ids` | The first 7 or more characters are enough, as with commits. |
| `hub` | Nearly everything is linked to it, so `path` goes around it if it can. |
| `claim` | It is only someone's word until something backs it up. `why` says so. |

### Links

| Setting | Meaning |
| :--- | :--- |
| `about`, `from`, `to`, `reverse` | What it means, the kinds at each end (`Thing` allows any), and how to say it from the other side. Required. |
| `affects` | Which end may be wrong or break when the other changes. `impact` follows these. |
| `proof` | Which end is the proof of the other. `why` follows these. |
| `retires` | The thing at the `to` end no longer counts. It is still shown, but `impact` and `why` skip it. |

### Sources

| `read` | One record for each | Fields |
| :--- | :--- | :--- |
| `json` | object, list item, or line of a `.jsonl` file | the object's own fields |
| `text` | file, or each place `find` fits | `_text`, `_title`, or the named parts of `find` |
| `python` | Python file | `_imports` |
| `files` | file | |
| `commits` | commit | `sha`, `subject`, `date`, `files`, `pull_request`, `pull_title` |

Every file record also has `_path` and `_name`. Other settings: `sort` by a field, `skip_listed_in` a field (leaves out records that another one replaces), `limit` for commits, and `local` to read files that Git ignores.

Each rule in `make` creates a thing or a link. `{field}` is filled in from the record, and a rule is skipped if a field is missing. `each` repeats it for every `{item}` in a list. `match` limits it to records that fit a pattern, and its named parts become fields. `mentions_in` links to everything named in those fields. `optional` means a missing target is normal and not worth reporting.

## Limits

- Only exact references become links. An address or file name that the code puts together while running is not found.
- Imports are read for Python only. Other languages are linked through commits and mentions.
- Renamed files are not followed: links from older commits to the old name are left out.
- Secrets, email addresses, home folders and tailnet addresses are hidden, but other private text in the sources is shown.
- `.git` and `.env` files are never read, nor is anything outside the repository.
