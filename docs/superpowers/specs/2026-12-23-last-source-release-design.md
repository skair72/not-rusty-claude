# 2.1.337 on stock Bun, and Opus 5.6 on top of it

**Date:** 2026-12-23
**Status:** design of record for branch `claude/2-1-357`.
The user-facing record is [findings.md](../../findings.md) §16.

## Goal

Run the current stable Claude Code under stock Bun 1.3.14, with Opus 5.6.
Older releases need not be supported.

## Constraint found

From 2.1.339 on, no public channel has Claude Code's JavaScript: npm, the
release endpoint, the Agent SDK and the editor extension all ship machine code
(findings §16). Stable (2.1.352) and latest (2.1.357) therefore cannot run on
any Bun but the one they are linked with. The target is 2.1.337, the newest
release with source.

## Options considered

| Option | Verdict |
|---|---|
| Extract the source or its strings from a compiled release | not possible: only text constants survive |
| Load the compiled image in stock Bun | not attempted: Bun 1.5.0 documents that it refuses files from another version, and the image is built for Anthropic's private Bun |
| Patch text inside Anthropic's executable and run that | works for others, but runs Anthropic's Bun, which defeats the project |
| **2.1.337 as the base, newer things added as rewrites** | chosen |

## Decisions

1. **Refuse compiled binaries early and by name**, in `extract_bun.py` and,
   before the download, in `make binary`, which defaults to 2.1.337. One
   constant, `LAST_SOURCE_VERSION`, in both; a test keeps them equal.
2. **Give script contexts a locked realm** instead of removing Claude's check.
   The check protects a sandbox, and the obvious ways past it are worse than
   failing: the real global leaves the hardening unable to delete anything, and
   a context around a host object lets a script reach the host.
3. **Every rewrite fails the build when its shape drifts.** Two exceptions only
   lose a feature and are reported in the build log, where `make harness` fails
   on them: the built-in plugin hooks and an MCP self-spawn it cannot prove.
4. **Opus 5.6 is a catalog entry, not a request rewrite.** Claude's own code
   then derives the parameters, the menu and the price. The values are 5.5's
   because native 2.1.354 sends the same ones for both.
5. **The version the build reports stays 2.1.337.** If Anthropic's service
   refuses old versions, that is its decision to make, and this project does not
   disguise the version to get around it.

## Verification

`make harness` against native 2.1.337, with three additions: `script` (what code
in Claude's contexts can reach, asked through Claude's own functions on both
sides), a workflow turn, and `agentic:opus-5.6` / `agentic:builtin-hooks`. Both
sides are pinned to Opus 5.5 elsewhere, since only the build knows 5.6.
