# 0010: One Reusable Knowledge Graph, Described by an Ontology File

- **Status:** Accepted
- **Date:** 2027-01-01
- **Tracks:** `pmo` | `hermes`

## Context

The project keeps two kinds of memory that cannot refer to each other: findings in `knowledge/records/`, and the run history that `hermes run` writes for `hermes lineage`. Nobody can ask which run proved a finding. The findings hold only nine links to each other, although their text, sources and evidence name many pull requests, files and commits. The run history accepts only Hermes's own object types, so no other project can use it.

## Decision

- One graph tool works on any Git repository. Each project describes its graph in `knowledge/ontology.json`: the **kinds** of things, the **links** allowed between them, and the **sources** they are read from. A new project needs no code.
- Ready-made packs hold what projects share. `code` covers files, documents, commits and pull requests. `hermes-runs` covers jobs, agent runs, checks and approvals. Without an ontology file, a project gets the `code` pack.
- Nothing is stored. The graph is read from the sources each time, so it cannot go stale or become a second version of the truth.
- Links come only from exact references: a field, a commit, or text that names a thing that exists. Each link keeps the place it came from. A reference that leads nowhere is left out and reported.
- Each kind of link says what it means for two questions: which end is **affected** when the other changes, and which end is the **proof** of the other.
- An ontology file can only read files inside its repository. It cannot run commands. Secrets and contact details are hidden in everything the graph shows.

## Alternatives Considered

- **Extend the run history in `hermes/kernel/ontology.py`:** least new code, but its types are fixed in Python, and copying findings into it would create a second version of them.
- **A graph database such as Neo4j:** strong queries, but it is a service to run and back up, and the kernel allows no third-party packages. Graphs of this size fit in memory.
- **Let a model extract links from documents:** finds more, but nobody can check where a guessed link came from.

## Consequences

- **Positive:** Findings, files, commits, pull requests and runs can be asked about together, and another project can reuse the tool by writing one file.
- **Negative / Trade-offs:** Reading everything takes longer as history grows, so only the newest 5,000 commits are read by default. A reference that is worded loosely is missed. Old commits are missing in a shallow clone, so links to them are left out and reported.
