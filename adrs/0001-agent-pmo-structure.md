# 0001: Establish `Agent-PMO` Repository Structure

- **Status:** Accepted
- **Date:** 2026-12-20
- **Tracks:** `pmo`

## Context

Architecture blueprints for Hermes Agent v2, tri-chat, and the Local-First Voice CLI started in separate external documents, while implementation work spans multiple local repositories and compute surfaces (Mac Studio, MacBook, mobile). A lightweight, version-controlled structure is needed so both human operators and coding agents can navigate specs, decisions, roadmaps, and runbooks consistently.

## Decision

Organize `Agent-PMO` around five top-level artifacts/directories:

- `README.md` — Central index of tracks, upstream links, and repo conventions.
- `ROADMAP.md` — Phased milestones and the cross-track backlog (a separate `TASKS.md` was later merged into it).
- `docs/` — Local Markdown specs and interface contracts per track.
- `adrs/` — Numbered Architecture Decision Records for durable technical trade-offs.
- `runbooks/` — Step-by-step operational and recovery procedures.

## Alternatives Considered

- **Google Docs only:** Easy to comment on, but inaccessible to offline/local agent tooling and lacks git history alongside code.
- **Single monolithic README:** Simple initially, but degrades quickly once specs, ADRs, and runbooks grow across three+ tracks.

## Consequences

- **Positive:** Local agents and operators get a predictable, git-tracked source of truth with minimal ceremony.
- **Negative / Trade-offs:** Requires discipline to mirror major changes between external working documents and `docs/`.
