# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project status

This repository (`WMS-Terry-MVP`, per README.md) is at its initial commit and contains no source code yet: no language, framework, build system, test runner, or linter has been chosen. Do not assume a stack; confirm it with the user before scaffolding.

Once code is added, update this file with:
- Build, lint, and test commands (including how to run a single test).
- The high-level architecture that spans multiple files.

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues (`JeterChan/WMS-Terry-MVP`), managed with `gh`. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
