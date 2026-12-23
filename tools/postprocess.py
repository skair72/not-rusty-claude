#!/usr/bin/env python3
"""
postprocess.py - turn an extracted Bun standalone entry module (cli.original.js)
into a CommonJS file a stock external Bun can require and run.

What it does (see docs/findings.md §6):
  1. Strip the leading `// @bun ...` pragma comment lines so the file starts
     with `(function` — Bun's CJS loader requires that.
  2. Rewrite every `/$bunfs/root/<name>` string literal — whether it appears
     inside a `require(...)` call (native .node addons) or as a bare string
     constant later read via `fs/promises.readFile` (file-loader assets like
     chart.umd.min.js) — to a `require('path').join(__dirname,'assets',...)`
     expression pointing at the extracted assets/ directory on real disk.
  3. Rewrite build-time fileURLToPath()/import.meta.url leaks to __filename.
  4. Append the CJS IIFE invocation so require()-ing the file actually runs it.
  5. Write a one-line sibling cli.js next to it, because Claude's own code
     resolves join(__filename,'..','cli.js') for two MCP self-spawns.
  6. Rewrite the ONE Bun.isStandaloneExecutable gate that guards native image
     processing to `true`, making that branch reachable at all - it is what
     the Read tool needs to resize a large image instead of erroring. Scoped
     to that single call site on purpose: setting the flag globally is
     MEASURED to break Grep - "embedded ripgrep" then means
     "re-exec process.execPath with argv0 rg", process.execPath is bun, and a
     search for a string that exists answers "No matches found". See
     docs/findings.md §10 and
     docs/superpowers/specs/2026-08-23-scoped-image-shim-design.md.
     The site is chosen by SHAPE - the branch's own `if(<gate>())try{` - and
     not by proximity to the anchor, because the nearest gate call to the
     anchor is not necessarily the image branch's own guard. The gate NAME is
     chosen the same way: a file that declares two differently named
     isStandaloneExecutable gates is refused rather than bound to whichever
     one comes first, because "first in file order" picks the gate for the
     same bad reason "nearest to the anchor" picked the site.
     NRC_NO_IMAGE_SHIM set to ANY non-empty value skips this step, so the "as
     shipped" half of that A/B can be regenerated from the same tree. (Any
     non-empty value, matching scripts/build.sh's `[ -n ... ]`; the two must
     agree or a shim FAILURE gets announced as a deliberate opt-out.)
  7. Rewrite the embedded-search gate's inlined EMBEDDED_SEARCH_TOOLS
     constant to `false`, in its declaration only. Native shadows `find` and
     `grep` with its own embedded bfs/ugrep by re-execing process.execPath,
     which is bun here, so every Bash grep printed Bun's help. With the gate
     false the artifact runs what native runs under its own Glob/Grep
     opt-in (any --allowedTools or --tools entry naming Glob or Grep): Glob
     and Grep offered, Bash grep/find the system's. docs/findings.md §10 and
     docs/superpowers/specs/2026-09-23-embedded-search-gate-design.md. Applied
     in both NRC_NO_IMAGE_SHIM modes, and to a code-split tree as well.

check() then validates the transformed code is actually sound. It has SEVEN
fatal conditions:
  a. the output starts with `(function`;
  b. a trailing IIFE invocation was appended;
  c. no /$bunfs/ (or Windows B:/~BUN/) reference survived the rewrite;
  d. every assets/<name> the rewritten code will reach for at runtime is a
     file extract_bun.py actually wrote — the referenced-but-never-extracted
     direction, which is what a whole loader kind dropping out of the
     extractor's accept-set looks like from here;
  e. it is not the case that zero /$bunfs/ literals were rewritten while
     assets/ holds files on disk (the "silently asset-less" outcome a wrong
     VFS prefix produces — see docs/status.md's Windows/PE section);
  f. the image-shim bookkeeping adds up: rewriting one gate call site leaves
     exactly one fewer `<gate>()` call in the file, and rewriting none leaves
     the count untouched. It catches a rewrite that SPREAD - two sites moved,
     or none while one was claimed - so it is fatal, not a note. When no gate
     could be NAMED there is nothing to count: the counts are then reported as
     unknown rather than as zero, and a rewrite claimed against a gate nobody
     named is the same bookkeeping failure and is fatal here too. What it
     cannot catch is a rewrite aimed at the WRONG site: it counts how many
     moved, never which, and one wrong site scores exactly like the right one.
     That is why the site is picked by shape (step 6) and not by distance.
  g. the embedded-search gate was rewritten exactly once, or the build
     shows neither the gate nor any find/grep shadowing marker. A drifted
     declaration or generator, two of either, or a generator guarded by some
     other function while shadowing code is present all refuse: unlike the
     image shim's refusals, shipping one is shipping the bug (step 7).
If any of them fails, main() prints the errors to stderr and exits non-zero
WITHOUT writing cli.original.cjs — a silently-broken output file reaching Bun
surfaces only as the confusing panic "Expected CommonJS module to have a
function wrapper", or worse, as a silent degradation, because Claude's addon
loaders swallow their own failures.

Usage:
  ./postprocess.py <extract-dir>
      <extract-dir> is the output of extract_bun.py: it must contain
      cli.original.js and an assets/ directory. Writes cli.original.cjs and a
      cli.js shim beside it.
"""

import hashlib
import json
import os
import posixpath
import re
import shutil
import sys

# A /$bunfs/root/<name> string literal. This single pattern covers BOTH shapes
# observed in the real minified cli.js (see docs/findings.md §6):
#   require("/$bunfs/root/image-processor.node")   -> native addon
#   var _qo="/$bunfs/root/chart.umd.min.js"        -> file asset read via
#                                                     fs/promises.readFile
# The .node case simply becomes a dynamic require of an absolute path.
BUNFS_LITERAL = re.compile(r"""(['"])/\$bunfs/root/([\w.\-]+)\1""")

# Deliberately WIDER than BUNFS_LITERAL: this is the net that catches what the
# rewriter could not. It used to require the same `root/` segment, which made
# it blind in exactly the cases that matter - a nested path, a different VFS
# root, or the Windows prefix all rewrote to nothing AND flagged nothing. It
# was provably vacuous: neutering it so it could never match left the whole
# suite green. Both real binaries produce zero matches for this wider pattern
# after transform (measured on linux-x64 2.1.222 and darwin-arm64 2.1.239), so
# a hit here means something genuinely new, and check() treats it as fatal.
# `B:/~BUN/` is Bun's Windows VFS prefix - see docs/status.md's Windows/PE
# section for why PE is not shipped.
LEFTOVER_BUNFS = re.compile(r"(?:/\$bunfs/|B:/~BUN/)[^\s'\"`]*")

# Bun's bundler resolves import.meta.url at build time into a literal file://
# URL of the build machine, e.g.
#   nwu.fileURLToPath("file:///home/runner/work/.../setup.ts")
# The optional `ns.` / `(0, ns.fn)` callee prefix must be consumed as well,
# otherwise the replacement yields the syntax error `nwu.__filename`.
FILE_URL_LEAK = re.compile(
    r"(?:\(0,\s*[\w$]+\.fileURLToPath\)|(?:[\w$]+\.)?fileURLToPath)"
    r"\((['\"])file://[^'\"]*\1\)"
)
BUILD_PATH_LEAK = re.compile(r"""['"](/home/runner/[^'"]*)['"]""")

# Two sites in Claude's own code resolve a SIBLING cli.js of the running entry
# module and spawn it as an MCP server (docs/findings.md; reviewer C1/A4):
#   let e=__filename, t=join(e,".."), r=join(t,"cli.js")        --claude-in-chrome-mcp
#   [join(__filename,"..","cli.js"), "--computer-use-mcp"]      --computer-use-mcp
# Our entry module is cli.original.cjs, so both resolve a file that does not
# exist - and the first one PERSISTS that broken path into a Chrome
# native-messaging-host manifest that outlives the session. Renaming the
# artifact would invalidate the whole evidence record, so emit a one-line
# sibling instead. Bun loads this CJS-shaped .js with no package.json, with
# {"type":"commonjs"} and with {"type":"module"} alike.
SHIM_NAME = "cli.js"
SHIM_SOURCE = (
    "// not-rusty-claude: Claude's own code resolves a sibling cli.js for its MCP\n"
    "// self-spawns (--claude-in-chrome-mcp, --computer-use-mcp). Provide it.\n"
    'require("./cli.original.cjs");\n'
)


# --- the scoped image-processing shim ----------------------------------------
#
# Claude asks one question to decide whether it is a Bun standalone. Outside a
# standalone the answer is false everywhere, which is right everywhere except
# one place: native image processing is gated behind it, so the Read tool
# cannot resize a large image and errors instead. Setting the flag globally is
# NOT the fix - measured, docs/findings.md §10: it also makes "embedded
# ripgrep" mean "re-exec process.execPath (= bun) with argv0 rg", and Grep then
# answers "No matches found" for a string that exists. A wrong answer is worse
# than a missing feature, so the rewrite is scoped to a single call site.

# The gate's own declaration, in the two shapes seen in the wild:
#   function CE(){return Bun.isStandaloneExecutable===!0}                linux-x64 2.1.222
#   function AE(){return typeof Bun<"u"&&Bun.isStandaloneExecutable===!0}  darwin-arm64 2.1.239
# The minified name changes between builds, so it is CAPTURED, never
# hard-coded. `[^{}]*?` is what absorbs the `typeof Bun<"u"&&` guard 2.1.239
# added while `[^{}]` keeps the match inside one function body. Measured: one
# match in each of the two extracted entry modules, capturing CE and AE.
STANDALONE_DEF = re.compile(
    r"function\s+([\w$]+)\s*\(\s*\)\s*\{\s*return\s+[^{}]*?"
    r"Bun\.isStandaloneExecutable\s*===\s*!0\s*\}")

# The property that declaration tests, as plain text. Used for one thing only:
# telling the two "no declaration matched" drifts apart in the refusal message,
# so the build stops naming a single cause for every refusal. Measured on this
# host 2026-08-24: it occurs exactly ONCE in the 22,960,130-byte linux-x64
# 2.1.222 entry module - inside the gate declaration itself - so "still
# mentioned, no declaration matched" means STANDALONE_DEF's shape drifted (an
# arrow form, or the gate inlined into its callers), while "not mentioned at
# all" means the flag is gone from the build.
STANDALONE_PROPERTY = "Bun.isStandaloneExecutable"

# The image branch has no name of its own (`if(CE())`), but it ends in a
# distinctive literal. Measured: exactly ONE occurrence in each of the two
# entry modules, and in BOTH the branch's own guard `if(<gate>())try{` starts
# exactly 132 bytes before it (the call itself ends 125 bytes before it) - the
# shape `if(<gate>())try{let r=await Promise.resolve().then(...` is stable
# across two versions and two platforms.
IMAGE_ANCHOR = "Native image processor not available"

# 132 measured, 400 allowed. Wide enough that a minifier renaming locals or
# reordering the try body cannot push the guard out of reach; nowhere near wide
# enough to wander into a neighbouring gate. Measured distance from the image
# gate call to the nearest OTHER gate call site: 506,792 bytes (linux-x64
# 2.1.222) and 1,732,905 bytes (darwin-arm64 2.1.239).
IMAGE_SHIM_WINDOW = 400

# What the gate call is rewritten to. Deliberately the boring `true` and not
# `!0`: this is the one place in a 23 MB minified file that a human will grep
# for when the image path misbehaves.
IMAGE_SHIM_REPLACEMENT = "true"


def _gate_call_re(name):
    r"""`name()` where `name` is not the tail of a longer identifier.

    `(?<![\w$])` rather than `\b`, because `$` is a legal JavaScript
    identifier character but not a regex word character, so `\bCE\(\)` would
    match inside `x$CE()`. Measured on linux-x64 2.1.222: this boundary
    excludes the 4 `isGCE()` / `_checkIsGCE()` lookalikes a bare `CE\(\)`
    search finds. A preceding `.` is deliberately NOT excluded - three real
    call sites per binary are spread-prefixed, `[...CE()?[e]:[...]]`, and
    dropping them from the count would leave the safety invariant blind to a
    rewrite that spread into exactly those.
    """
    return re.compile(r"(?<![\w$])" + re.escape(name) + r"\(\)")


def _image_site_re(name):
    r"""The image branch's OWN guard: `if(<gate>())try{`, call captured.

    Picking the nearest gate call before the anchor is not the same thing as
    picking the image branch's guard, and the difference is the whole safety
    argument. An entry module whose image function has lost its `if(<gate>())`
    but kept the anchor still has a gate call within the window - the next one
    up the file is embedded ripgrep's `if(<gate>()){let r={mode:"embedded"...`
    - and rewriting THAT satisfies the before/after count invariant exactly as
    a correct rewrite does, because the invariant counts how many sites moved
    and never which. check() then returns clean and the build ships a Grep
    that answers "No matches found" for a string that exists
    (docs/findings.md §10). So the site is chosen by SHAPE, not by distance.

    Measured on both real entry modules (linux-x64 2.1.222, darwin-arm64
    2.1.239): the image branch opens a try block - `if(CE())try{` /
    `if(AE())try{` - and that shape occurs exactly ONCE in each of the 23 MB
    and 28 MB files, while the ripgrep site opens a plain `{`. The literal
    `if(` prefix also puts a non-identifier character in front of the name, so
    this cannot match inside `x$CE()`, and it cannot overlap the declaration
    `function CE(){...}` at all.
    """
    return re.compile(r"if\s*\(\s*(" + re.escape(name) + r"\(\))\s*\)\s*try\s*\{")


def _gate_name(code):
    r"""The gate's one minified identifier, or (None, why-not).

    Everything downstream binds to a single NAME: `_image_site_re` looks for
    `if(<name>())try{` and `_count_gate_calls` counts `<name>()`. Choosing that
    name is a selection exactly like choosing the site, and taking the first
    declaration in file order is the same "nearest wins" rule that handed the
    first draft of this shim the embedded-ripgrep gate. Two DIFFERENTLY named
    isStandaloneExecutable gates is enough: declare `ZZ` before `CE`, leave the
    image branch on `if(CE())try{`, and put an `if(ZZ())try{` in the window,
    and the shim rewrites ZZ's branch, reports `applied = 1` with ZZ's call
    count going 1 -> 0, and check() returns clean - a gate nobody inspected
    flipped in a signed binary while image processing is still off. So two
    names is a refusal, symmetric with the duplicated-anchor refusal below and
    for the same reason.

    Two declarations of the SAME name are NOT an ambiguity and must keep
    shimming: every call site in the file still means one gate, and the shape
    rule then picks among sites, which is what it is for.

    Measured on this host 2026-08-23: exactly one match in each real entry
    module - `CE` in the 22,960,130-byte linux-x64 2.1.222 module and `AE` in
    the 28,244,743-byte darwin-arm64 2.1.239 one - so this refusal cannot fire
    on either binary that exists today. Cost of scanning the whole file rather
    than stopping at the first match, measured on those two: 19 ms and 24 ms,
    against a 4.1 s and 5.4 s transform().
    """
    names = sorted({m.group(1) for m in STANDALONE_DEF.finditer(code)})
    if not names:
        # Say WHICH drift this is. The gate is resolved before the anchor is
        # ever looked for, so an unmatched declaration cannot be an anchor
        # problem - and blaming the anchor here is not hypothetical: a build of
        # a linux-x64 2.1.222 binary whose declaration was replaced in place
        # with an equal-length arrow form (`var CE=()=>Bun.isStandalone...`)
        # closed with "Most likely a new Claude release renamed the anchor
        # string" while that same artifact still held the anchor exactly once
        # and 21 live CE() calls (measured here 2026-08-24).
        mentions = code.count(STANDALONE_PROPERTY)
        if mentions:
            return None, (
                "no Bun.isStandaloneExecutable gate DECLARATION matched, but "
                "the property itself is still mentioned %d time(s) - so the "
                "declaration's minified SHAPE drifted (emitted as an arrow, or "
                "inlined into its callers?), and the anchor string is not "
                "implicated. Re-measure STANDALONE_DEF against the new shape"
                % mentions)
        return None, (
            "no Bun.isStandaloneExecutable gate declaration found, and the "
            "property is not mentioned anywhere in this entry module - the "
            "flag is gone from this Claude build, so there is no gate to scope "
            "a rewrite to")
    if len(names) > 1:
        return None, (
            "%d differently-named Bun.isStandaloneExecutable gate declarations "
            "(%s) - refusing to guess which one gates image processing"
            % (len(names), ", ".join(names)))
    return names[0], None


def _count_gate_calls(code, name):
    """How many `name()` CALLS the file contains - the declaration excluded.

    The declaration `function CE(){...}` contains the token `CE()` too, and
    counting it would make the before/after invariant compare two different
    things once the declaration itself moves.
    """
    decl = STANDALONE_DEF.search(code)
    span = decl.span() if decl else (-1, -1)
    return sum(1 for m in _gate_call_re(name).finditer(code)
               if not (span[0] <= m.start() < span[1]))


def _apply_image_shim(code):
    """Rewrite the single image-processing gate call to `true`.

    Returns (code, name, before, after, applied, reason). `name` is the gate's
    minified identifier, or None when the file does not name exactly one gate;
    `reason` is None on success and a short explanation of the refusal
    otherwise. Every refusal path returns the code UNCHANGED: a Claude release
    that renames the anchor should degrade to today's artifact, not fail the
    build - see the design doc's "When the anchor is not found".

    With no gate named, `before` and `after` are None and not 0. Nothing was
    counted in that case, and 0 is not the same statement: it says this entry
    module holds no gate calls at all. Measured false on the drift that
    produces it - the arrow-declaration build described in _gate_name left 21
    live CE() calls in the artifact while the build log said `0 -> 0`.
    """
    name, why = _gate_name(code)
    if name is None:
        return code, None, None, None, 0, why
    before = _count_gate_calls(code, name)

    hits = code.count(IMAGE_ANCHOR)
    # Absent and duplicated are different drifts and get different sentences:
    # build.sh now quotes this reason as its closing headline, and "occurs 0
    # times, not once - refusing to guess which one" told a reader whose anchor
    # had simply been renamed that the tool was declining to choose between
    # occurrences it never found.
    if hits == 0:
        return code, name, before, before, 0, (
            "the anchor %r is not in this entry module at all - it was renamed "
            "or dropped in this Claude release, so there is nothing left to "
            "locate the image branch by. The gate itself is fine: %s() is "
            "declared and has %d call site(s), so this is not declaration "
            "drift" % (IMAGE_ANCHOR, name, before))
    if hits > 1:
        return code, name, before, before, 0, (
            "the anchor %r occurs %d times, not once - refusing to guess which "
            "one guards image processing" % (IMAGE_ANCHOR, hits))

    anchor = code.index(IMAGE_ANCHOR)
    window_start = max(0, anchor - IMAGE_SHIM_WINDOW)
    sites = list(_image_site_re(name).finditer(code, window_start, anchor))
    if not sites:
        return code, name, before, before, 0, (
            "no if(%s())try{ image-gate shape in the %d bytes before the "
            "anchor (measured on linux-x64 2.1.222 and darwin-arm64 2.1.239: "
            "it starts 132 bytes before it). Some OTHER %s() call may well be "
            "in there - embedded ripgrep's is one `if(` away in shape - and "
            "rewriting that one would pass every count this file checks"
            % (name, IMAGE_SHIM_WINDOW, name))
    if len(sites) > 1:
        return code, name, before, before, 0, (
            "%d if(%s())try{ shapes in the %d bytes before the anchor - "
            "refusing to guess which one guards image processing"
            % (len(sites), name, IMAGE_SHIM_WINDOW))

    site = sites[0]
    code = (code[:site.start(1)] + IMAGE_SHIM_REPLACEMENT + code[site.end(1):])
    return code, name, before, _count_gate_calls(code, name), 1, None


# --- the embedded-search gate ------------------------------------------------
#
# The native binary embeds bfs and ugrep and picks them by argv[0], so Claude's
# shell snapshot shadows `find` and `grep` with functions that run
#   (exec -a ugrep "$CLAUDE_CODE_EXECPATH" -G --ignore-files --hidden -I ...)
# and CLAUDE_CODE_EXECPATH is process.execPath - here, bun. Every Bash-tool
# grep printed Bun's help text, and exit 1 is how grep says "no matches", so
# Claude reported it as success. Measured 2026-09-23 on 2.1.280 and 2.1.231
# (docs/findings.md §10). Unlike embedded ripgrep, which asks
# Bun.isStandaloneExecutable at runtime and so falls back to the system rg
# here, this gate's first clause is the build-time constant
# EMBEDDED_SEARCH_TOOLS inlined as isEnvTruthy("true"):
#   function zb(){if(!Me("true"))return!1;if($Rr())return!1;return a.CLAUDE_CODE_ENTRYPOINT!=="local-agent"}   2.1.280
#   function HP(){if(!fn("true"))return!1;if(CJi())return!1;return Q.CLAUDE_CODE_ENTRYPOINT!=="local-agent"}  2.1.231
# It has 16 call sites in each build: the shadowing, the removal of the Glob
# and Grep tools, and a dozen prompts that send the model to grep via Bash.
# The constant becomes `false` in the DECLARATION, which is exactly what native
# runs under its own Glob/Grep opt-in ($Rr, the second clause, set by any
# --allowedTools or --tools entry naming Glob or Grep) - measured equal,
# request bodies and tool results, by the design panel.
# Design of record: docs/superpowers/specs/2026-09-23-embedded-search-gate-design.md.
#
# Found by the declaration's WHOLE shape: neither half is unique. Measured on
# the 2.1.280 tree, `Me("true")` occurs 7 times (the other six guard the .md
# walker, ingress persistence, the installer and resume - which flags those
# are is inlined away and only inferred from context) and
# `CLAUDE_CODE_ENTRYPOINT!=="local-agent"` 4 times; the whole shape once, and
# once in 2.1.231. `[\w$.]+` before .CLAUDE_CODE_ENTRYPOINT takes both the
# alias the builds use and a literal `process.env.`.
_SEARCH_GATE_SHAPE = (
    r"function\s+([\w$]+)\s*\(\s*\)\s*\{\s*if\s*\(\s*!\s*(%s)\s*\)\s*return\s*!1\s*;"
    r"\s*if\s*\(\s*[\w$]+\s*\(\s*\)\s*\)\s*return\s*!1\s*;"
    r"\s*return\s+[\w$.]+\.CLAUDE_CODE_ENTRYPOINT\s*!==\s*\"local-agent\"\s*\}")
SEARCH_GATE_DEF = re.compile(_SEARCH_GATE_SHAPE % r'([\w$]+)\s*\(\s*"true"\s*\)')
# Boring and greppable on purpose, like the image shim's `true`:
# `grep -c 'if(!false)return!1'` says whether an artifact carries the rewrite.
SEARCH_GATE_REPLACEMENT = "false"
SEARCH_GATE_OFF = re.compile(_SEARCH_GATE_SHAPE % "false")

# The generator the gate guards, `function gAn(){if(!zb())return null;return[
# "unalias find ...","unalias grep ...",S_e("find","bfs",...),S_e("grep",
# "ugrep",...)]...}`. The rewrite is licensed only because THIS gate guards
# THIS generator, so its guard must call the declared gate, in the same module
# (measured true on both builds; an importing module could call it by any alias).
SHADOW_GEN = re.compile(
    r"function\s+([\w$]+)\s*\(\s*\)\s*\{\s*if\s*\(\s*!\s*([\w$]+)\s*\(\s*\)\s*\)\s*return\s+null\s*;"
    # 2.1.337 computes the guards of the two functions first: `let e=wtr();`.
    # Only that bare call is let through - it cannot return, so the guard
    # before it is still the only thing deciding whether the list is emitted.
    r"(?:\s*let\s+[\w$]+\s*=\s*[\w$]+\s*\(\s*\)\s*;)?"
    r'\s*return\s*\[\s*"unalias find 2>/dev/null \|\| true"\s*,\s*"unalias grep 2>/dev/null \|\| true"')
# What shows shadowing code is present: the generator's own literal, the
# snapshot builder's comment, and the generator's two calls of the
# shadow-function builder, naming the binary each command becomes (1, 2, 1
# and 1 occurrences in each build, measured 2026-09-23). Four independent
# strings, so one drifting release cannot hide the shadowing from all of them.
# NOT the builder's own strings (`exec -a`, `_cc_bin`, `ARGV0=`): the ripgrep
# emitter uses that builder too, so they survive a correct rewrite.
SHADOW_MARKERS = ("unalias grep 2>/dev/null || true",
                  "Shadow find/grep with embedded bfs/ugrep",
                  '"grep","ugrep"', '"find","bfs"')


def _apply_search_gate(codes):
    """Rewrite the embedded-search gate's constant to `false`, or refuse.

    `codes` maps a label (the file, or a module's path under root/) to its
    text; the one module that changes is replaced in the returned dict. The
    report's `errors` are FATAL, unlike the image shim's refusals: a missing
    image shim degrades to an artifact this repo shipped for weeks, while a
    missing gate rewrite ships the bug - the model's primary search path
    answering with Bun's help text, reported as success. Every error leaves
    the code untouched.
    """
    report = {"applied": 0, "name": None, "truthy": None, "module": None,
              "reason": None, "errors": []}
    errors = report["errors"]
    decls = [(k, m) for k, text in codes.items() for m in SEARCH_GATE_DEF.finditer(text)]
    gens = [(k, m) for k, text in codes.items() for m in SHADOW_GEN.finditer(text)]
    markers = sum(text.count(s) for text in codes.values() for s in SHADOW_MARKERS)

    if len(decls) > 1:
        errors.append(
            "the embedded-search gate is declared %d times (%s) - refusing to "
            "guess which one guards the find/grep shadowing. Nothing was written."
            % (len(decls), ", ".join("%s() in %s" % (m.group(1), k) for k, m in decls)))
    if len(gens) > 1:
        errors.append(
            "the find/grep shadow generator occurs %d times (%s) - refusing to "
            "guess which one the embedded-search gate guards. Nothing was written."
            % (len(gens), ", ".join("%s() in %s" % (m.group(1), k) for k, m in gens)))
    if errors:
        return codes, report
    if not decls:
        if markers:
            errors.append(
                "no embedded-search gate declaration matched, but this build still "
                "shadows find/grep (%d marker(s): %s). The declaration's shape "
                "drifted (SEARCH_GATE_DEF, docs/findings.md §10), and shipping it "
                "would run bun as ugrep/bfs for every Bash grep and find, reported "
                "as success. Nothing was written."
                % (markers, " / ".join(s for s in SHADOW_MARKERS
                                       if any(s in t for t in codes.values()))))
        else:
            report["reason"] = ("not applicable: this build has no embedded-search "
                                "gate and no find/grep shadowing")
        return codes, report

    label, decl = decls[0]
    name = decl.group(1)
    report.update(name=name, truthy=decl.group(3), module=label)
    if markers:
        if not gens:
            errors.append(
                "the embedded-search gate %s() was found, but the find/grep shadow "
                "generator it should guard was not, while shadowing code is still "
                "present (%d marker(s)) - the generator's shape drifted "
                "(SHADOW_GEN), so nothing shows that %s() is what guards it. "
                "Nothing was written." % (name, markers, name))
        else:
            glabel, gen = gens[0]
            if glabel != label:
                errors.append(
                    "the embedded-search gate %s() is declared in %s but the find/grep "
                    "shadow generator %s() is in %s, where its guard could be an "
                    "import alias of anything - measured in one module on every "
                    "build so far; re-measure (docs/findings.md §10). Nothing was "
                    "written." % (name, label, gen.group(1), glabel))
            elif gen.group(2) != name:
                errors.append(
                    "the find/grep shadow generator %s() is guarded by %s(), not by "
                    "the embedded-search gate %s(): rewriting %s() would leave the "
                    "shadowing on. Nothing was written."
                    % (gen.group(1), gen.group(2), name, name))
    if errors:
        return codes, report

    text = codes[label]
    text = text[:decl.start(2)] + SEARCH_GATE_REPLACEMENT + text[decl.end(2):]
    left, off = len(SEARCH_GATE_DEF.findall(text)), len(SEARCH_GATE_OFF.findall(text))
    if (left, off) != (0, 1):
        # The selection cannot catch a replacement that did not land where it
        # was aimed, or that spread; only counting the result can.
        errors.append(
            "embedded-search gate bookkeeping is wrong: after rewriting %s() in %s, "
            "%d declaration(s) still carry the inlined constant and %d read `false` "
            "(expected 0 and 1). Nothing was written." % (name, label, left, off))
        return codes, report
    codes = dict(codes)
    codes[label] = text
    report["applied"] = 1
    return codes, report


def _search_gate_line(counts):
    """The build-log line build.sh and scripts/harness.py read."""
    if counts["search_gate"]:
        where = (" in %s" % counts["search_gate_module"]
                 if counts.get("search_gate_module") else "")
        return ("embedded search off    : 1  (gate %s()%s: bun has no embedded "
                "ugrep/bfs; as native under its Glob/Grep opt-in)"
                % (counts["search_gate_name"], where))
    return "embedded search off    : 0  (%s)" % (
        counts["search_gate_reason"] or "refused: see the error below")


def _asset_expr(match):
    name = match.group(2)
    return "require('path').join(__dirname,'assets'," + json.dumps(name) + ")"


def transform(code, image_shim=True):
    """Pure text transform. Returns (new_code, counts).

    image_shim=False skips the scoped isStandaloneExecutable rewrite but still
    measures the gate, so the reporting is identical either way. main() is what
    reads NRC_NO_IMAGE_SHIM; keeping the env var out of here is what lets the
    tests drive both sides of the A/B without mutating os.environ.
    """
    counts = {}
    code, counts["pragma"] = re.subn(r"^(?:\/\/[^\n]*\n)+", "", code, count=1)
    if image_shim:
        code, name, before, after, applied, reason = _apply_image_shim(code)
    else:
        # Measure the gate anyway. The opt-out build has to be comparable to
        # the shimmed one line for line, or the A/B's two build logs differ in
        # ways that have nothing to do with the shim.
        # Same gate-naming rule as the shimmed half, not a second copy of it:
        # an A/B whose two halves disagree about WHICH gate they counted is
        # comparing two different numbers and calling the difference evidence.
        name, _ = _gate_name(code)
        before = after = _count_gate_calls(code, name) if name else None
        applied, reason = 0, "disabled by caller (NRC_NO_IMAGE_SHIM)"
    counts.update(gate_name=name, gate_calls_before=before,
                  gate_calls_after=after, image_shim=applied,
                  image_shim_reason=reason)
    # In both image_shim modes: the opt-out rebuilds the as-shipped half of the
    # image A/B, not the bun-as-ugrep bug.
    codes, search = _apply_search_gate({"cli.original.cjs": code})
    code = codes["cli.original.cjs"]
    counts.update(search_gate=search["applied"], search_gate_name=search["name"],
                  search_gate_truthy=search["truthy"],
                  search_gate_reason=search["reason"],
                  search_gate_errors=search["errors"])
    # the distinct asset basenames the rewritten code will reach for at
    # runtime; check() matches them against what the extractor actually wrote
    counts["asset_names"] = sorted({m.group(2) for m in BUNFS_LITERAL.finditer(code)})
    code, counts["assets"] = BUNFS_LITERAL.subn(_asset_expr, code)
    code, counts["file_urls"] = FILE_URL_LEAK.subn("__filename", code)
    code, counts["iife"] = re.subn(
        r"\}\)\s*$",
        "})(exports, require, module, __filename, __dirname)",
        code)
    counts["build_paths"] = sorted(set(BUILD_PATH_LEAK.findall(code)))
    counts["leftovers"] = sorted(set(LEFTOVER_BUNFS.findall(code)))
    return code, counts


def check(code, counts, assets_on_disk=None, asset_names_on_disk=None):
    """Return a list of fatal problems; empty means the output should load.

    assets_on_disk, when given, is the number of files extract_bun.py wrote to
    <extract-dir>/assets (None if that directory does not exist / was not
    checked - e.g. when transform() is exercised in isolation on a text
    snippet with no accompanying assets/ dir on disk).

    asset_names_on_disk, when given, is the set of their names; it lets the
    referenced-but-never-extracted check run. None skips that check for the
    same reason.
    """
    errors = []
    if not code.startswith("(function"):
        errors.append("output does not start with '(function' - Bun's CJS loader "
                      "will panic with 'Expected CommonJS module to have a "
                      "function wrapper'")
    if counts["iife"] == 0:
        # `\})\s*$` is $-anchored, so subn() can never make more than one
        # substitution; 0 is the only failure this can report. That anchor is
        # what makes the sentence above true, so it is pinned by a test of its
        # own (tests/test_postprocess.py::
        # test_only_the_final_wrapper_is_invoked_not_every_closure): without
        # it, an entry with two interior `})` transforms to iife == 3 - the
        # invocation spliced in after every closure - and this branch still
        # reports 0 errors, because it only asks about 0.
        errors.append("no trailing IIFE to invoke - the file does not end in "
                      "'})', so require()-ing it would define the wrapper and "
                      "never run it")
    if counts["leftovers"]:
        errors.append(
            "%d /$bunfs/ reference(s) survived the rewrite: %s - they point "
            "into the standalone's virtual filesystem, which does not exist "
            "outside the native binary, so whatever reads them fails at "
            "runtime (or degrades silently, since both addon loaders swallow "
            "their errors). Widen BUNFS_LITERAL to cover the new shape."
            % (len(counts["leftovers"]), ", ".join(counts["leftovers"])))
    if asset_names_on_disk is not None:
        missing = sorted(set(counts["asset_names"]) - set(asset_names_on_disk))
        if missing:
            errors.append(
                "the rewritten code will require()/readFile() %d asset(s) "
                "that were never extracted: %s. Either extract_bun.py dropped "
                "a loader kind (check its LOADERS table and WRITTEN_LOADERS "
                "against Bun's src/bundler/options.zig) or the two tools were "
                "run against different binaries."
                % (len(missing), ", ".join("assets/" + m for m in missing)))
    if counts["assets"] == 0 and assets_on_disk:
        errors.append(
            "0 /$bunfs/ paths were rewired but assets/ has "
            f"{assets_on_disk} file(s) on disk - BUNFS_LITERAL matched nothing "
            "(wrong VFS prefix for this platform? see docs/status.md's "
            "Windows/PE section) and the output would silently ship without "
            "its assets rather than fail loudly")

    # The scoped image shim's whole safety argument is arithmetic: it claims to
    # have rewritten N gate call sites, so exactly N must have disappeared. If
    # more went missing the text rewrite spread past the site it was aimed at -
    # and the site it would reach first is embedded ripgrep, whose failure mode
    # is not an error but the wrong answer ("No matches found" for a string
    # that exists, docs/findings.md §10). That must never be a warning.
    applied = counts["image_shim"]
    before = counts["gate_calls_before"]
    after = counts["gate_calls_after"]
    if before is None or after is None:
        # No gate was named, so nothing was counted and there is no arithmetic
        # to check - the counts are unknown, deliberately, rather than the 0
        # they used to be (see _apply_image_shim). A claimed rewrite here is
        # not a miscount but a fabrication: every path that fails to name a
        # gate returns the code untouched, so `applied` must be 0. Still part
        # of condition (f) - the bookkeeping has to describe the artifact.
        if applied:
            errors.append(
                "image shim accounting is wrong: it reports %d site(s) "
                "rewritten against a gate that was never identified, so "
                "nothing counted what the rewrite did to the file and nobody "
                "can say which gates this build leaves false - embedded "
                "ripgrep above all. Nothing was written." % applied)
    elif applied not in (0, 1):
        # Reported separately from the arithmetic below because the arithmetic
        # does not catch it: (before, after, applied) = (21, 19, 2) balances
        # perfectly and is still two rewrites in a shim licensed to make one.
        # Saying "went 21 -> 19 (expected 19)" while failing the build reads as
        # a bug in check(), so this branch never quotes an expectation the
        # numbers already meet.
        errors.append(
            "image shim accounting is wrong: it reports %d site(s) rewritten, "
            "and this shim is licensed to rewrite at most ONE (%s() call sites "
            "went %d -> %d). Whatever the extra rewrites hit, nobody can say "
            "which gates this build still leaves false - embedded ripgrep "
            "above all. Nothing was written."
            % (applied, counts["gate_name"], before, after))
    elif after != before - applied:
        errors.append(
            "image shim accounting is wrong: it reports %d site(s) rewritten "
            "but %s() call sites went %d -> %d (expected %d). The rewrite "
            "spread beyond the one call site it was aimed at, so gates this "
            "build deliberately leaves false - embedded ripgrep above all - "
            "may have been flipped too. Nothing was written."
            % (applied, counts["gate_name"], before, after, before - applied))

    # (g) The embedded-search gate: rewritten exactly once, or no sign of it.
    # Anything in between ships Bash grep/find running bun (docs/findings.md
    # §10); _apply_search_gate says which rule failed.
    errors.extend(counts["search_gate_errors"])
    return errors


def die(msg):
    sys.stderr.write(f"error: {msg}\n")
    sys.exit(1)


# --- the esm tree (2.1.280 and later) ----------------------------------------
#
# A code-split build is ~2000 ES modules that import each other by
# /$bunfs/root/<path>. extract_bun.py writes them verbatim under original/ with
# a manifest; this half rewrites every reference so the tree runs from real
# disk under root/, and puts an entry of ours in front of it. See
# docs/findings.md section 14 for every shape measured on 2.1.280.

TREE_SRC = "original"      # extract_bun.TREE_DIR
TREE_OUT = "root"
MANIFEST_NAME = "manifest.json"
MANIFEST_KIND = "esm-tree"
ENTRY_NAME = "cli.js"
# The Bun.ant polyfill (scripts/), copied beside the entry under the same
# names: bun-ant.mjs imports its sibling by relative path.
BUN_ANT_NAME = "bun-ant.mjs"
BUN_ANT_FILES = ("bun-ant.mjs", "bun-ant-cell-segmenter.mjs")

# A quoted /$bunfs/root/ path. Deliberately NOT restricted to basenames the way
# BUNFS_LITERAL is: 2.1.280 keeps one module in a subdirectory
# (src/plugins/functionHooks/hooks-worker/hooks-worker.js).
TREE_REF = re.compile(r"""(["'])/\$bunfs/root/([^"'\s`\\]+)\1""")

# 2.1.337 also builds one such path at run time: `/$bunfs/root/${e}`, where e is
# the file name of an addon (clipboard-napi.node, audio-capture.node; reached
# when the flag tengu_floating_raccoon is on). Only the whole-name form is
# rewired. Files and addons keep their names under root/, so it finds them; a
# text or extensionless module would be ENOENT, never another module's bytes.
TREE_TEMPLATE = re.compile(r"`/\$bunfs/root/\$\{([A-Za-z_$][\w$]*)\}`")

# What precedes a reference decides how it may be rewritten. A static
# `import`/`export ... from` specifier must stay a string literal, so it becomes
# a RELATIVE specifier; so do import() and a require() that resolves against
# the module it is written in. Everything else - a path constant later handed
# to fs, a Worker URL, or a call to `Re`, which is `import.meta.require` of the
# shared helper chunk and so resolves relative to THAT chunk rather than the
# caller - becomes an expression that is absolute at runtime.
# Measured on 2.1.280 (docs/findings.md 14): 119359 `import"`, 17195 `from"`,
# 1196 `import("`, 445 `import.meta.require("`, 84 text + 2 napi `Re("`, 135
# file-asset constants and 264 HOOKS_WORKER_URL values.
_SPEC_BEFORE = re.compile(
    r"(?:(?<![\w$.])from|(?<![\w$.])import|(?<![\w$.])import\s*\(|"
    r"(?<![\w$.])require\s*\(|(?<![\w$])import\.meta\.require\s*\()\s*$")
# The callee of a text-module reference: an identifier or import.meta.require,
# called directly. Which identifiers are acceptable is decided per tree, in
# transform_tree(): only names bound to import.meta.require.
_CALLEE_BEFORE = re.compile(r"(?<![\w$])(import\.meta\.require|(?<!\.)[A-Za-z_$][\w$]*)\s*\(\s*$")
_REQUIRE_BINDING = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*=\s*import\.meta\.require(?![\w$])")
# Comments between a keyword and its specifier (`import/*x*/"a"`) do not change
# what the specifier is, so they are removed before the context is judged.
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)

# Loaders whose modules are JavaScript source this half rewrites, and loaders
# that are copied through untouched. `text` is neither: see _text_module().
TREE_JS_LOADERS = ("js", "jsx", "ts", "tsx")
TREE_COPY_LOADERS = ("file", "napi", "base64", "wasm", "json", "sqlite",
                     "sqlite_embedded")


def _out_path(mod):
    """Where a manifest module lands under root/.

    The entry module of 2.1.280 is `/$bunfs/root/cli`, extensionless. Node
    will not load an extensionless file as an ES module, so JavaScript with no
    extension gains `.js` (and every reference to it follows). A text module
    becomes a CommonJS wrapper, see _text_module().
    """
    rel = mod["path"]
    if mod["loader"] in TREE_JS_LOADERS and "." not in posixpath.basename(rel):
        return rel + ".js"
    if mod["loader"] == "text":
        return rel + ".cjs"
    return rel


def _text_module(content):
    """A text-loader module as a CommonJS file whose exports ARE the string.

    Measured inside the native 2.1.280 runtime: require() of a text module
    returns the raw string. Stock Bun 1.3.14 returns {default: ...} for a .txt
    file and, for .md, {default: <the markdown RENDERED TO HTML>} - so leaving
    the 84 skills and prompts as plain files would silently feed Claude HTML.
    module.exports = "<text>" is the one shape that returns the same string
    under Bun and Node alike. ensure_ascii keeps U+2028/2029 and lone
    surrogates out of the source text.
    """
    return ("// not-rusty-claude: a text-loader module; require() returns the string.\n"
            "module.exports = " + json.dumps(content, ensure_ascii=True) + ";\n")


# extract_bun.ENCODINGS, by name: how the runtime decodes a module's bytes.
_DECODERS = {"latin1": "latin-1", "utf16le": "utf-16-le", "binary": "utf-8"}

# The Windows VFS prefix on its own is a constant the code compares paths
# against, not a reference to a module - 2.1.280's hooks worker resolver:
# var xdt="B:/~BUN/root/";function Cdt(e){return O()==="windows"&&
# e.startsWith(xdt)?e:new URL(`file://${e}`)}. It is the one such constant
# measured, so it is the one left alone (and counted). A bare POSIX
# "/$bunfs/root/" is NOT exempt: on Linux and macOS it would be the stem of a
# path built by concatenation, which nothing here could rewire.
PREFIX_CONSTANT = re.compile(r"""(["'])B:/~BUN/root/\1""")


def _decode(data, mod):
    """A module's bytes as the runtime would read them, or raise ValueError."""
    codec = _DECODERS.get(mod.get("encoding"))
    if codec is None:
        raise ValueError("unknown content encoding %r" % mod.get("encoding"))
    if codec == "utf-16-le" and len(data) % 2:
        raise ValueError("odd byte count for UTF-16LE")
    return data.decode(codec)


def _relative_specifier(from_dir, target):
    rel = posixpath.relpath(target, from_dir or ".")
    return rel if rel.startswith("../") else "./" + rel


def transform_module(code, rel, by_path):
    """Rewrite every /$bunfs/root/ reference in one ES module.

    `rel` is the module's own OUTPUT path under root/; `by_path` maps each VFS
    path to its manifest entry. Returns (code, counts); counts["missing"] and
    counts["bad_text"] are what check_tree() turns into fatal errors.
    """
    here = posixpath.dirname(rel)
    counts = {"specifier": 0, "expression": 0, "text": 0,
              "missing": set(), "bad_text": set(), "text_callees": set(),
              "realm_entries": set()}

    def sub(m):
        quote, target = m.group(1), m.group(2)
        mod = by_path.get(target)
        if mod is None:
            counts["missing"].add(target)
            return m.group(0)
        out = _out_path(mod)
        before = _BLOCK_COMMENT.sub("", code[max(0, m.start() - 96):m.start()])
        if mod["loader"] == "text":
            # Only ever reached through a require-like call (84 of 84 on
            # 2.1.280, all `Re(...)`). A text path handed to anything else -
            # fs above all - would read the WRAPPER's source instead of the
            # text, so the callee is recorded and transform_tree() accepts it
            # only if it is bound to import.meta.require.
            callee = _CALLEE_BEFORE.search(before)
            if not callee:
                counts["bad_text"].add(target)
                return m.group(0)
            counts["text_callees"].add(callee.group(1))
            counts["text"] += 1
        else:
            if _SPEC_BEFORE.search(before):
                counts["specifier"] += 1
                return quote + _relative_specifier(here, out) + quote
            if mod["loader"] in TREE_JS_LOADERS:
                # JavaScript reached by PATH rather than by import is the entry
                # of another realm - 2.1.280's hooks Worker - which must get
                # Bun.ant too; transform_tree() adds it there.
                counts["realm_entries"].add(target)
        counts["expression"] += 1
        up = posixpath.relpath(out, here or ".")
        return "(import.meta.dirname+" + json.dumps("/" + up) + ")"

    code = TREE_REF.sub(sub, code)
    up = "" if not here else posixpath.relpath(".", here) + "/"
    code, counts["templates"] = TREE_TEMPLATE.subn(
        lambda m: "`${import.meta.dirname}/" + up + "${" + m.group(1) + "}`", code)
    counts["prefix_constants"] = len(PREFIX_CONSTANT.findall(code))
    counts["leftovers"] = sorted(set(LEFTOVER_BUNFS.findall(PREFIX_CONSTANT.sub("", code))))
    counts["build_paths"] = sorted(set(BUILD_PATH_LEAK.findall(code)))
    return code, counts


def _entry_source(entry_out):
    return (
        "// not-rusty-claude: the entry for a code-split (ESM) Claude Code build.\n"
        "// Claude's own entry module is " + TREE_OUT + "/" + entry_out + "; this\n"
        "// file only makes sure Bun.ant exists before any of Claude's modules\n"
        "// evaluate. Bun.ant is a namespace of Anthropic's private Bun build and\n"
        "// stock Bun has none (docs/findings.md 14). Imports evaluate in order.\n"
        'import "./' + BUN_ANT_NAME + '";\n'
        'import "./' + TREE_OUT + "/" + entry_out + '";\n')


def _bun_ant_source_dir():
    """Where the polyfill's files are read from: scripts/, or NRC_BUN_ANT_DIR."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.environ.get("NRC_BUN_ANT_DIR") or os.path.join(here, "..", "scripts")


# A self-spawn the native binary makes work simply by BEING the program: it
# runs process.execPath with a flag, and native process.execPath is claude.
# Here it is bun, and `bun --claude-in-chrome-mcp` prints Bun's help and exits
# 0 - measured - so the Claude-in-Chrome MCP server Claude configures for
# itself never starts. Legacy builds reached it through the cli.js sibling;
# 2.1.280's config has no non-standalone branch at all:
#   function $7e(){return{type:"stdio",command:process.execPath,
#                         args:["--claude-in-chrome-mcp"],scope:"dynamic"}}
# so it gains the entry as its first argument, the way every other self-spawn
# in the build already does outside a standalone (`ku()?[]:[process.argv[1]]`).
# Matched as the whole literal shape; the flag stays in args, which is how
# Claude recognises that server elsewhere.
SELF_SPAWNS = (
    ('command:process.execPath,args:["--claude-in-chrome-mcp"]',
     'command:process.execPath,args:[process.argv[1],"--claude-in-chrome-mcp"]'),
    # macOS only: the computer-use MCP server (2.1.337, setupComputerUseMCP)
    ('command:process.execPath,args:["--computer-use-mcp"]',
     'command:process.execPath,args:[process.argv[1],"--computer-use-mcp"]'),
)
# `claude --worktree --tmux` re-runs itself inside tmux:
#   b=E.length>0?["env",...E,process.execPath]:[process.execPath],R=[...]
TMUX_SPAWN = re.compile(
    r'(\?\["env",\.\.\.[\w$]+,process\.execPath)(\]:\[process\.execPath)(\])')
# 2.1.337 moved the Chrome flag into a module constant:
#   var ha="claude-in-chrome",...,t="--claude-in-chrome-mcp"; ...
#   function Ost(){return{type:"stdio",command:process.execPath,args:[t],scope:"dynamic"}}
# The function takes no parameters, so `t` is the module's own - provided the
# module binds that name once, to that flag, which _give_entry() checks.
CONST_SPAWN = re.compile(
    r'(function\s+[\w$]+\(\)\{return\{type:"stdio",command:process\.execPath,args:\[)'
    r'([A-Za-z_$][\w$]*)(\],scope:"dynamic"\}\})')
SPAWN_FLAGS = ("--claude-in-chrome-mcp", "--computer-use-mcp")
# An MCP server config still pointing at a bare process.execPath afterwards.
UNGIVEN_SPAWN = re.compile(
    r'type:"stdio",command:process\.execPath,args:\[(?!process\.argv\[1\])[^\]]{0,80}\]')


def _give_entry(code):
    """Add the entry to every self-spawn in one module. Returns (code, n)."""
    n = 0
    for old, new in SELF_SPAWNS:
        n += code.count(old)
        code = code.replace(old, new)
    code, k = TMUX_SPAWN.subn(r"\1,process.argv[1]\2,process.argv[1]\3", code)
    n += k

    def const(m):
        nonlocal n
        bound = re.findall(r'(?<![\w$.])%s\s*=(?![=>])\s*("[^"]*")?' % re.escape(m.group(2)), code)
        if len(bound) != 1 or bound[0].strip('"') not in SPAWN_FLAGS:
            return m.group(0)
        n += 1
        return m.group(1) + "process.argv[1]," + m.group(2) + m.group(3)

    return CONST_SPAWN.sub(const, code), n


# Claude runs workflow scripts, and the code of installed mods, in node:vm
# contexts it hardens. Stock Bun 1.3.14 gets two things wrong there that
# bun-internal 1.4.6 does not (measured, docs/findings.md 16):
#
#  1. createContext(DONT_CONTEXTIFY) returns a stand-in instead of the context's
#     global. Claude checks for that and refuses ("This Bun is too old to run
#     scripts"), so every workflow would die. The real global is one
#     runInContext("this") away and passes the check, but then
#     `delete globalThis.Proxy` does nothing inside and the hardening throws.
#  2. A context made around an ordinary object behaves - except that a refused
#     redefinition of a global throws a TypeError from the realm that OBJECT was
#     created in. For an object of ours that is the host: its constructor's
#     constructor is the host's Function, and the script is out. The mods
#     sandboxes are made this way in Claude's own code.
#
# So where stock Bun needs an ordinary object, it gets one created in a realm of
# its own: no Function constructors, no code generation, and Claude's own
# hardening applied, without which Error.prepareStackTrace in that realm still
# hands out host objects. A script that provokes the TypeError then holds frozen
# intrinsics of an empty realm. The result is judged by behaviour, once per
# process, and a runtime that fails is refused with Claude's own error.
CONTEXT_MARKER = "This Bun is too old to run scripts"
CONTEXT_HOST = re.compile(
    r'(?P<head>function [\w$]+\((?P<opts>[\w$]+)\)\{let (?P<ctx>[\w$]+)=(?P<make>[\w$]+)'
    r'\((?P<vm>[\w$]+)\.constants\.DONT_CONTEXTIFY,(?P=opts)\);)'
    r'if\((?P<run>[\w$]+)\("this",(?P=ctx)\)!==(?P=ctx)\)'
    r'throw (?P<error>Error\("This Bun is too old to run scripts\.[^"\\]*"\));return (?P=ctx)\}')
CONTEXT_PARTS = {
    "harden_a": r"""function ([\w$]+)\(([\w$]+)\)\{[\w$]+\.runInContext\("'use strict'; delete Error\.captureStackTrace",\2\)\}""",
    "harden_b": r'function ([\w$]+)\([\w$]+,[\w$]+,[\w$]+="scripts"\)\{',
    "no_import": r'(?<![\w$.])([\w$]+)=Object\.freeze\(\{importModuleDynamically:',
}
SANDBOX_NAME = "__nrcSandbox"
SANDBOX_SOURCE = (
    'var __nrcWhole;'
    'function __nrcLocked(){let r=%(make)s({__proto__:null},{codeGeneration:{strings:!1,wasm:!1}}),'
    's=%(run)s("\'use strict\';for(const f of[function(){},function*(){},async()=>{},async function*(){}])'
    'delete Object.getPrototypeOf(f).constructor;({__proto__:null})",r);'
    '%(harden_a)s(r);%(harden_b)s(r,%(no_import)s);return s}'
    'function __nrcJudge(){let t=%(make)s(__nrcLocked(),{codeGeneration:{strings:!1,wasm:!1}}),'
    'v=%(run)s("(()=>{\'use strict\';let e;Object.defineProperty(globalThis,\'x\',{value:1});'
    'try{Object.defineProperty(globalThis,\'x\',{value:2})}catch(x){e=x}'
    'delete globalThis.Proxy;return{__proto__:null,e,p:typeof Proxy}})()",t);'
    'if(v.p!=="undefined"||typeof v.e!=="object")return!1;'
    'for(let p=v.e;p;p=Object.getPrototypeOf(p))if(p===Object.prototype)return!1;return!0}'
    'function __nrcSandbox(){if(!(__nrcWhole??=__nrcJudge()))throw %(error)s;return __nrcLocked()}')


def _lock_contexts(codes):
    """Rewrite the module that makes script contexts, and every module that
    makes one around an object of its own. Returns (codes, counts, errors);
    codes maps the output path to the code. A graph without Claude's check has
    nothing to rewrite."""
    counts = {"context_globals": 0, "mod_sandboxes": 0, "literal_contexts": 0}
    homes = [out for out, code in codes.items() if CONTEXT_MARKER in code]
    if not homes:
        return codes, counts, []
    again = "Re-measure it (docs/findings.md 16); do not remove the check."
    if len(homes) > 1:
        return codes, counts, ["%d modules check a script context's global (%r): %s. %s"
                               % (len(homes), CONTEXT_MARKER, ", ".join(sorted(homes)), again)]
    home, code = homes[0], codes[homes[0]]
    found = list(CONTEXT_HOST.finditer(code))
    if len(found) != 1 or code.count(CONTEXT_MARKER) != 1 or SANDBOX_NAME in code:
        return codes, counts, [
            "%s checks a script context's global (%r) in a shape CONTEXT_HOST does not know "
            "- stock Bun fails that check, so every workflow would die in this build. %s"
            % (home, CONTEXT_MARKER, again)]
    names = found[0].groupdict()
    for part, shape in CONTEXT_PARTS.items():
        hits = [m.group(1) for m in re.finditer(shape, code)]
        if len(hits) != 1:
            return codes, counts, ["%s: CONTEXT_PARTS[%r] matched %d time(s), not once, so script "
                                   "contexts cannot be locked. %s" % (home, part, len(hits), again)]
        names[part] = hits[0]

    exported = {}
    for clause in re.findall(r"export\{([^}]*)\}", code):
        for item in clause.split(","):
            local, _, public = item.strip().partition(" as ")
            exported[local] = public or local
    make = names["make"]
    codes, errors = dict(codes), []

    def sandboxes(out, text, local):
        """Every context made with `local`: around a throwaway literal it only
        runs Claude's own code; around a named object, that object is locked."""
        n = 0
        named = re.compile(r"(let ([\w$]+)=)[\w$]+\(\)(,[\w$]+=%s\(\2,)" % re.escape(local))
        text, n = named.subn(r"\1%s()\3" % SANDBOX_NAME, text)
        calls = re.findall(r"(?<![\w$.])(?<!function )%s\(([^,)]*)" % re.escape(local), text)
        # A literal is safe only because what runs in that context is Claude's
        # own code, which its shape cannot show. So they are counted, and
        # tests/test_integration.py pins how many were read (findings.md 16).
        literal = sum(a in ("{__proto__:null}", "{}") for a in calls)
        counts["literal_contexts"] += literal
        known = literal + sum(a.endswith(".constants.DONT_CONTEXTIFY") for a in calls)
        if known + n != len(calls):
            errors.append("%s makes %d script context(s) in a shape _lock_contexts does not know, "
                          "and on stock Bun code in them could reach the host. %s"
                          % (out, len(calls) - known - n, again))
        return text, n

    for out in sorted(codes):
        if out == home or make not in exported:
            continue
        text = codes[out]
        for clause, spec in re.findall(r'import\{([^}]*)\}from"(\.{1,2}/[^"]+)"', text):
            if posixpath.normpath(posixpath.join(posixpath.dirname(out), spec)) != home:
                continue
            for item in clause.split(","):
                public, _, local = item.strip().partition(" as ")
                if public != exported[make]:
                    continue
                text, n = sandboxes(out, text, local or public)
                if n:
                    at = _after_header(text)
                    text = '%simport{%s}from"%s";\n%s' % (text[:at], SANDBOX_NAME, spec, text[at:])
                    counts["mod_sandboxes"] += n
        codes[out] = text

    code, n = sandboxes(home, code, make)
    counts["mod_sandboxes"] += n
    code = CONTEXT_HOST.sub(
        lambda m: '%sif(%s("this",%s)!==%s)%s=%s(%s(),%s);return %s}%s' % (
            m["head"], m["run"], m["ctx"], m["ctx"], m["ctx"], m["make"], SANDBOX_NAME,
            m["opts"], m["ctx"], SANDBOX_SOURCE % names), code)
    codes[home] = code.rstrip("\n") + "\nexport{%s};\n" % SANDBOX_NAME
    counts["context_globals"] = 1
    return codes, counts, errors


# Claude lets a script run only with bun's own processTicksAndRejections off the
# stack, and waits for that one event-loop turn at a time:
#   async function hBe(){await void 0;let e=s();
#     while(e!=="clean")await si(),e=e==="tick"?s():"clean"}
# On bun-internal 1.4.6 one turn does it. On stock Bun, once anything has called
# process.nextTick, every promise continuation there is runs on top of that
# frame, so the loop never ends and a workflow hangs without a word. The stack is
# clean inside a setImmediate callback; draining the microtasks right there runs
# what waits on this function on that same clean stack (docs/findings.md 16).
TICK_MARKER = '"processTicksAndRejections"'
TICK_WAIT = re.compile(
    r'(async function [\w$]+\(\)\{await void 0;let ([\w$]+)=([\w$]+)\(\);while\(\2!=="clean"\)await )'
    r'[\w$]+\(\)(,\2=\2==="tick"\?\3\(\):"clean"\})')
TICK_TURN = ('new Promise((r)=>setImmediate(()=>{r(),'
             'import.meta.require("bun:jsc").drainMicrotasks()}))')


def _clean_ticks(codes):
    """Returns (codes, count, errors) - see TICK_WAIT."""
    codes, total, errors = dict(codes), 0, []
    for out, code in codes.items():
        if TICK_MARKER not in code:
            continue
        codes[out], n = TICK_WAIT.subn(lambda m: m[1] + TICK_TURN + m[4], code)
        total += n
        if n != 1:
            errors.append(
                "%s waits for a stack without %s in a shape TICK_WAIT does not know (%d matched) "
                "- on stock Bun that wait can last for ever, and every workflow with it. "
                "Re-measure it (docs/findings.md 16)." % (out, TICK_MARKER, n))
    return codes, total, errors


# A built-in plugin (the /diff panel, spinner tips, AGENTS.md ...) hands its hooks
# module over in one of two forms:
#   var ZI=(e,t,o)=>Fg()?Ko(t,o(),e):{module:t,folder:e};
# In a standalone, Ko packs the code and scan the build carries. Anywhere else
# Claude expects its own source tree and looks for <folder>/hooks/register.ts,
# which no release contains: on 2.1.337 every one of the 18 failed to load. The
# packed form is in the extracted graph too, so that is the form it gets.
BUILTIN_HOOKS = re.compile(
    r'(=\(([\w$]+),([\w$]+),([\w$]+)\)=>)[\w$]+\(\)\?([\w$]+\(\3,\4\(\),\2\)):\{module:\3,folder:\2\}')


def _embed_builtin_hooks(codes):
    codes, total = dict(codes), 0
    for out, code in codes.items():
        if ",folder:" in code:
            codes[out], n = BUILTIN_HOOKS.subn(r"\1\5", code)
            total += n
    return codes, total


# Opus 5.6 came with 2.1.354, and nothing after 2.1.337 can be run here. Claude's
# model catalog says how a model is added: "On model launch add one entry to
# `models` below". 2.1.354 sends the same max_tokens, effort, thinking, betas and
# price for 5.6 as for 5.5 (measured against scripts/mock-messages-api.mjs,
# docs/findings.md 16), so the entry is 5.5's with the names and the knowledge
# cutoff 2.1.354 gives it; `opus` and "latest Opus" move to it as they did there.
# What the third-party clouds offer was not measured, so their defaults stay.
# Two lists outside the catalog name every model: the ids the catalog may use
# (without it Claude dies on start), and the models in order of release.
CATALOG_MARKER = "Hand-maintained baked-in model catalog"
NEW_MODEL, NEW_MODEL_FROM = "claude-opus-5-6", "claude-opus-5-5"
NEW_MODEL_TEXT = ((NEW_MODEL_FROM, NEW_MODEL), ("Opus 5.5", "Opus 5.6"),
                  ('knowledge_cutoff:"June 2026"', 'knowledge_cutoff:"October 2026"'),
                  ("VERTEX_REGION_CLAUDE_5_5_OPUS", "VERTEX_REGION_CLAUDE_5_6_OPUS"))

NEW_MODEL_LISTS = (
    ("model ids", re.compile(r'(=\["claude-3-5-haiku",[^\]]*"%s")' % NEW_MODEL_FROM)),
    ("release order", re.compile(r'(=\["claude-opus-4-0",[^\]]*"%s"[^\]]*)(?=\])' % NEW_MODEL_FROM)))


def _object_at(code, i):
    """The {...} literal starting at i (no brace occurs inside its strings)."""
    depth = 0
    for j in range(i, len(code)):
        depth += {"{": 1, "}": -1}.get(code[j], 0)
        if depth == 0:
            return code[i:j + 1]
    return None


def _add_model(codes):
    """Returns (codes, applied, errors). A graph without the catalog, or whose
    catalog has the model already, is left alone."""
    homes = [o for o, c in codes.items() if CATALOG_MARKER in c]
    if not homes or any('{id:"%s"' % NEW_MODEL in codes[o] for o in homes):
        return codes, 0, []
    out, code = homes[0], codes[homes[0]]
    at = code.find('{id:"%s"' % NEW_MODEL_FROM)
    entry = _object_at(code, at) if at >= 0 else None
    new = entry
    for old, text in NEW_MODEL_TEXT:
        if entry and old not in entry:
            entry = None
        new = new.replace(old, text) if entry else None
    edits = [] if not entry else [
        (entry, entry + "," + new),
        ('aliases:{opus:{default:"%s"' % NEW_MODEL_FROM, 'aliases:{opus:{default:"%s"' % NEW_MODEL),
        (',opus:"%s",' % NEW_MODEL_FROM, ',opus:"%s",' % NEW_MODEL),
        ('"%s":"opus55"' % NEW_MODEL_FROM, '"%s":"opus55","%s":"opus56"' % (NEW_MODEL_FROM, NEW_MODEL)),
        ('["opus55","opus5",', '["opus56","opus55","opus5",')]
    bad = [old[:60] for old, _ in edits if code.count(old) != 1]
    if len(homes) != 1 or not entry or bad:
        return codes, 0, ["%s: the model catalog has changed shape, so %s cannot be added (%s). "
                          "Re-measure it (docs/findings.md 16)."
                          % (out, NEW_MODEL, "; ".join(bad) or "no usable %s entry" % NEW_MODEL_FROM)]
    for old, text in edits:
        code = code.replace(old, text)
    codes = dict(codes, **{out: code})
    for what, shape in NEW_MODEL_LISTS:
        hits = [o for o, c in codes.items() if '"%s"' % NEW_MODEL_FROM in c and shape.search(c)]
        if len(hits) != 1 or len(shape.findall(codes[hits[0]])) != 1:
            return codes, 0, ["the list of %s was found in %d module(s), not one, so %s cannot be "
                              "added and Claude would not start. Re-measure it (docs/findings.md 16)."
                              % (what, len(hits), NEW_MODEL)]
        codes[hits[0]] = shape.sub(r'\1,"%s"' % NEW_MODEL, codes[hits[0]])
    return codes, 1, []


STAGE_NAME = ".root.partial"


def _after_header(code):
    """Offset just past the file's leading `//` comment lines (the pragma and
    the licence header), where an import can go without displacing them."""
    i = 0
    while code.startswith("//", i) or code.startswith("\n", i):
        nl = code.find("\n", i)
        if nl < 0:
            return len(code)
        i = nl + 1
    return i


def transform_tree(d):
    """Build root/, the entry and the polyfill from original/ + manifest.json.

    Returns (totals, errors). root/ is built in a staging directory and only
    replaces the previous one on success, so a failed run - including an
    in-place re-run over an existing artifact - leaves the previous artifact
    whole: root/, cli.js and the polyfill all from the same run.
    """
    with open(os.path.join(d, MANIFEST_NAME), encoding="utf-8") as fh:
        manifest = json.load(fh)
    errors = []
    if manifest.get("kind") != MANIFEST_KIND:
        return {}, ["%s is not an %s manifest" % (MANIFEST_NAME, MANIFEST_KIND)]
    modules = manifest["modules"]
    by_path = {m["path"]: m for m in modules}
    src_root = os.path.join(d, manifest.get("tree", TREE_SRC))
    if not os.path.isdir(src_root):
        # one line, not one "cannot be read" per module
        return {}, ["%s is gone: build.sh removes the verbatim extraction once the "
                    "parser check has passed. Rebuild instead (NRC_KEEP_ORIGINAL=1 "
                    "keeps it)." % src_root]
    totals = {"modules": len(modules), "js": 0, "text": 0, "copied": 0,
              "specifier": 0, "expression": 0, "text_refs": 0,
              "prefix_constants": 0, "self_spawns": 0, "templates": 0,
              "context_globals": 0, "mod_sandboxes": 0, "literal_contexts": 0, "tick_waits": 0, "builtin_hooks": 0, "models_added": 0, "ungiven_spawns": [], "realm_entries": [],
              "leftovers": [], "build_paths": set()}

    # Two modules must never land on one file: `cli` gains .js and a text
    # module gains .cjs, so `cli` + `cli.js`, or `p.md` + `p.md.cjs`, would.
    # The second would overwrite the first in silence. Refused before any
    # byte is written.
    placed = {}
    for mod in modules:
        out = _out_path(mod)
        key = out.lower() if sys.platform == "darwin" else out
        if key in placed:
            errors.append("modules %s and %s would both be written to root/%s"
                          % (placed[key], mod["path"], out))
        placed[key] = mod["path"]
    if errors:
        return totals, errors

    missing, bad_text, undecodable, unknown = set(), set(), [], []
    callees, realm_entries, js_out = set(), set(), {}
    bindings = {"import.meta.require", "require"}
    blobs = {}
    for mod in modules:
        src = os.path.join(src_root, *mod["path"].split("/"))
        try:
            with open(src, "rb") as fh:
                data = fh.read()
        except OSError as e:
            errors.append("module %s is in the manifest but cannot be read (%s)"
                          % (mod["path"], e.strerror))
            continue
        if hashlib.sha256(data).hexdigest() != mod["sha256"]:
            errors.append("%s does not match the manifest's sha256 - original/ "
                          "and manifest.json come from different extractions"
                          % mod["path"])
            continue
        out = _out_path(mod)
        if mod["loader"] in TREE_JS_LOADERS:
            try:
                code = _decode(data, mod)
            except ValueError as e:
                undecodable.append("%s (%s)" % (mod["path"], e))
                continue
            bindings |= set(_REQUIRE_BINDING.findall(code))
            code, c = transform_module(code, out, by_path)
            code, n = _give_entry(code)
            totals["self_spawns"] += n
            totals["ungiven_spawns"] += ["%s: %s" % (out, x) for x in UNGIVEN_SPAWN.findall(code)]
            totals["templates"] += c["templates"]
            totals["prefix_constants"] += c["prefix_constants"]
            missing |= c["missing"]
            bad_text |= c["bad_text"]
            callees |= c["text_callees"]
            realm_entries |= c["realm_entries"]
            totals["specifier"] += c["specifier"]
            totals["expression"] += c["expression"]
            totals["text_refs"] += c["text"]
            totals["leftovers"] += ["%s: %s" % (out, x) for x in c["leftovers"]]
            totals["build_paths"] |= set(c["build_paths"])
            js_out[mod["path"]] = (out, code)
        elif mod["loader"] == "text":
            try:
                text = _decode(data, mod)
            except ValueError as e:
                undecodable.append("%s (%s)" % (mod["path"], e))
                continue
            blobs[out] = _text_module(text).encode("utf-8")
            totals["text"] += 1
        elif mod["loader"] in TREE_COPY_LOADERS:
            blobs[out] = data
            totals["copied"] += 1
        else:
            unknown.append("%s (loader %s)" % (mod["path"], mod["loader"]))

    # Every JavaScript module reached by path starts a realm of its own (the
    # hooks Worker on 2.1.280), and the native runtime's Worker has Bun.ant as
    # much as its main thread does. The polyfill goes in as that module's
    # first import - evaluated before anything it imports - and is inert
    # wherever Bun.ant already exists.
    for vfs in sorted(realm_entries):
        out, code = js_out[vfs]
        rel = posixpath.relpath(BUN_ANT_NAME, posixpath.dirname(TREE_OUT + "/" + out))
        at = _after_header(code)
        js_out[vfs] = (out, code[:at] + 'import "' + rel + '";\n' + code[at:])
        totals["realm_entries"].append(out)
    totals["js"] = len(js_out)

    # The embedded-search gate, across the whole graph: on 2.1.280 it is
    # declared, and guards the find/grep shadowing, in chunk-1xqpf2j8.js, and
    # four other chunks import it. Only over a COMPLETE graph: with a module
    # unread, "no gate here" would be a claim about modules nobody looked at
    # (the build fails on the unread module anyway).
    unread = len(modules) - (len(js_out) + totals["text"] + totals["copied"])
    if unread:
        search = {"applied": 0, "name": None, "module": None, "errors": [],
                  "reason": "not checked: %d module(s) could not be read, so the "
                            "embedded-search gate was not looked for" % unread}
    else:
        codes, search = _apply_search_gate({out: code for out, code in js_out.values()})
        for vfs, (out, _) in js_out.items():
            js_out[vfs] = (out, codes[out])
        codes, counts, problems = _lock_contexts({out: code for out, code in js_out.values()})
        codes, counts["tick_waits"], more = _clean_ticks(codes)
        problems += more
        codes, counts["builtin_hooks"] = _embed_builtin_hooks(codes)
        codes, counts["models_added"], more = _add_model(codes)
        problems += more
        for vfs, (out, _) in js_out.items():
            js_out[vfs] = (out, codes[out])
        totals.update(counts)
        errors.extend(problems)
    totals.update(search_gate=search["applied"], search_gate_name=search["name"],
                  search_gate_module=search["module"],
                  search_gate_reason=search["reason"])
    errors.extend(search["errors"])

    entry = by_path.get(manifest.get("entry"))
    entry_out = _out_path(entry) if entry else None
    if entry is None or entry["loader"] not in TREE_JS_LOADERS:
        errors.append("the manifest's entry %r is not a JavaScript module in it"
                      % manifest.get("entry"))
    if undecodable:
        errors.append("%d module(s) could not be decoded with their recorded "
                      "content encoding and were not written: %s"
                      % (len(undecodable), ", ".join(sorted(undecodable))))
    if unknown:
        errors.append("%d module(s) have a loader this tool does not know how "
                      "to place, so they were not written: %s. Add the loader "
                      "to TREE_COPY_LOADERS once it is known to be read as raw "
                      "bytes." % (len(unknown), ", ".join(sorted(unknown))))
    if missing:
        errors.append("%d /$bunfs/root/ reference(s) name a module the graph "
                      "does not contain: %s - they would fail at runtime"
                      % (len(missing), ", ".join(sorted(missing))))
    stray = sorted(callees - bindings)
    if bad_text or stray:
        errors.append("text module(s) reached other than through a call to "
                      "import.meta.require (or a name bound to it): %s%s - "
                      "rewiring them to the .cjs wrapper would hand that code "
                      "a JavaScript file instead of the text"
                      % (", ".join(sorted(bad_text)) or "-",
                         "; callee(s) not bound to import.meta.require: "
                         + ", ".join(stray) if stray else ""))
    if totals["leftovers"]:
        errors.append("%d /$bunfs/ reference(s) survived the rewrite: %s. "
                      "Widen TREE_REF to cover the new shape."
                      % (len(totals["leftovers"]), "; ".join(totals["leftovers"][:20])))
    written = totals["js"] + totals["text"] + totals["copied"]
    if not errors and written != len(modules):
        errors.append("wrote %d of %d modules" % (written, len(modules)))

    src_dir = _bun_ant_source_dir()
    for name in BUN_ANT_FILES:
        if not os.path.isfile(os.path.join(src_dir, name)):
            errors.append("the Bun.ant polyfill file %s is missing from %s - "
                          "without it the TUI cannot render (docs/findings.md "
                          "14)" % (name, src_dir))
    if errors:
        return totals, errors

    stage = os.path.join(d, STAGE_NAME)
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    try:
        for out, code in js_out.values():
            blobs[out] = code.encode("utf-8")
        for out, data in blobs.items():
            dest = os.path.join(stage, *out.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(data)
        out_root = os.path.join(d, TREE_OUT)
        if os.path.isdir(out_root):
            shutil.rmtree(out_root)
        os.rename(stage, out_root)
    finally:
        if os.path.isdir(stage):
            shutil.rmtree(stage)

    for name in BUN_ANT_FILES:
        shutil.copyfile(os.path.join(src_dir, name), os.path.join(d, name))
    with open(os.path.join(d, ENTRY_NAME), "w", encoding="utf-8") as fh:
        fh.write(_entry_source(entry_out))
    # Node decides .js module type from the nearest package.json; Bun does not
    # need it. Scoped to this directory, and .cjs files stay CommonJS.
    with open(os.path.join(d, "package.json"), "w", encoding="utf-8") as fh:
        fh.write('{\n  "private": true,\n  "type": "module"\n}\n')
    totals["entry"] = TREE_OUT + "/" + entry_out
    return totals, errors


def main_tree(d):
    totals, errors = transform_tree(d)
    if totals:
        print("graph shape            : esm (code-split)")
        print(f"modules                : {totals['modules']} "
              f"({totals['js']} js rewritten, {totals['text']} text wrapped, "
              f"{totals['copied']} copied)")
        print(f"specifiers made relative: {totals['specifier']}")
        print(f"paths made runtime-abs : {totals['expression']} "
              f"(of which text-module requires: {totals['text_refs']})")
        print(f"VFS prefix constants   : {totals['prefix_constants']} "
              "(left alone: the Windows prefix, compared against, not a path)")
        print(f"paths built at run time: {totals['templates']}  "
              "(`/$bunfs/root/${name}`, resolved against root/)")
        print(f"self-spawns given entry: {totals['self_spawns']}  "
              "(process.execPath is bun here, not claude)")
        print(f"script context globals : {totals['context_globals']}  "
              f"(and {totals['mod_sandboxes']} mod sandbox(es), made in a locked realm; "
              f"{totals['literal_contexts']} more run only Claude's own code)")
        print(f"waits for a clean stack: {totals['tick_waits']}  "
              "(before a script runs; stock bun needs its own way there)")
        print(f"built-in plugin hooks  : {totals['builtin_hooks']}  "
              "(loaded from the build, not from Anthropic's source tree)")
        print(f"models added           : {totals['models_added']}  "
              f"({NEW_MODEL if totals['models_added'] else 'none'})")
        print(f"realms given Bun.ant   : {len(totals['realm_entries'])}  "
              f"({', '.join(totals['realm_entries']) or 'none'})")
        print("image shim applied     : 0  (not applicable: this build has no "
              "native image processor to gate; images go through Bun.Image)")
        if "search_gate" in totals:
            print(_search_gate_line(totals))
        for path in sorted(totals["build_paths"]):
            sys.stderr.write(f"note: build-machine path still present: {path}\n")
        for spawn in totals["ungiven_spawns"]:
            sys.stderr.write(
                "warning: an MCP server Claude spawns as itself was not given the "
                "entry, so it will run bare bun and never start: %s\n" % spawn)
        if totals["self_spawns"] == 0 and not totals["ungiven_spawns"]:
            sys.stderr.write(
                "warning: no self-spawn was found to give the entry to; if this "
                "release still spawns process.execPath with --claude-in-chrome-mcp, "
                "that server will run `bun --claude-in-chrome-mcp` and never start\n")
    if re.search(r"[#?%]", os.path.abspath(d)):
        # The hooks Worker's URL is built as new URL(`file://${path}`), so an
        # install path containing these reads as a fragment, a query or an
        # escape and the Worker is started from the wrong file.
        sys.stderr.write(
            "warning: %s contains '#', '?' or '%%'; Claude builds the hooks "
            "worker's URL as file://<path> without encoding it, so function "
            "hooks will not start from here. Move the artifact.\n"
            % os.path.abspath(d))
    if errors:
        for e in errors:
            sys.stderr.write(f"error: {e}\n")
        sys.exit(1)
    print(f"wrote: {os.path.join(d, ENTRY_NAME)}  (entry: Bun.ant polyfill, "
          f"then {totals['entry']})")
    print(f"wrote: {os.path.join(d, TREE_OUT)}/")


def main():
    if len(sys.argv) != 2:
        die("usage: postprocess.py <extract-dir>")
    d = sys.argv[1]
    if os.path.isfile(os.path.join(d, MANIFEST_NAME)):
        main_tree(d)
        return
    src = os.path.join(d, "cli.original.js")
    if not os.path.isfile(src):
        die(f"{src} not found - run extract_bun.py first")

    assets_dir = os.path.join(d, "assets")
    asset_names = set()
    assets_on_disk = None
    if os.path.isdir(assets_dir):
        asset_names = set(os.listdir(assets_dir))
        assets_on_disk = len(asset_names)
    else:
        sys.stderr.write("warning: no assets/ dir; native/file modules will be missing\n")

    with open(src, "r", encoding="utf-8", errors="replace") as fh:
        code = fh.read()
    orig_len = len(code)

    # Read here and not in transform(): transform() stays a pure function of
    # its input, which is what lets the tests drive both halves of the
    # docs/findings.md §10 A/B in one process.
    # ANY non-empty value opts out, not just "1", because build.sh decides
    # which of its two "NOT APPLIED" messages to print with `[ -n ... ]`. Under
    # the old `!= "1"` rule, NRC_NO_IMAGE_SHIM=true meant "shim it" here and
    # "opt-out" there: a shim that genuinely FAILED to find its gate would be
    # announced as deliberate, and nobody would look. One rule, both files.
    image_shim = not os.environ.get("NRC_NO_IMAGE_SHIM")
    code, counts = transform(code, image_shim=image_shim)
    errors = check(code, counts, assets_on_disk, asset_names)

    print(f"pragma block stripped  : {counts['pragma']}")
    print(f"/$bunfs/ paths rewired : {counts['assets']}")
    print(f"file:// leaks rewritten: {counts['file_urls']}")
    print(f"IIFE invocations added : {counts['iife']}  (expected 1)")
    # Loud either way, on stdout, because "the shim quietly did nothing" and
    # "the shim worked" produce artifacts that differ only when you happen to
    # Read a large image. build.sh greps the third line.
    print(f"image shim gate        : {counts['gate_name']}")
    if counts["gate_calls_before"] is None:
        # Not "0 -> 0". No gate was named, so no call site was ever counted,
        # and zeros here are a claim about this artifact that is measured
        # false: building a linux-x64 2.1.222 binary whose gate declaration had
        # been replaced in place by an equal-length arrow form printed
        # `0 -> 0` for an entry module that still held 21 live CE() calls
        # (measured on this host 2026-08-24).
        print("image shim call sites  : not counted (no gate identified)")
    else:
        print(f"image shim call sites  : {counts['gate_calls_before']} -> "
              f"{counts['gate_calls_after']}")
    # "(expected 1)" would be a lie in the opt-out build, where 0 is the whole
    # point; build.sh's sed only reads the number, so the tail is free text.
    print(f"image shim applied     : {counts['image_shim']}  "
          + ("(expected 1)" if image_shim else "(opt-out: NRC_NO_IMAGE_SHIM set)"))
    if counts["image_shim_reason"] is not None:
        # The CAUSE, on stdout, only when there is one - build.sh tees stdout
        # and reads this line for its closing headline. Before it existed that
        # headline named one cause ("a new Claude release renamed the anchor
        # string") for every refusal, including the drifted-declaration one
        # where the anchor was measured present exactly once. Omitted entirely
        # in a shimmed build so the log of the default build is unchanged.
        print(f"image shim not applied : {counts['image_shim_reason']}")
    print(_search_gate_line(counts))
    print(f"size: {orig_len} -> {len(code)} bytes")

    # Diagnostics belong ABOVE the write: printed after "wrote:" they read as
    # commentary on a finished artifact rather than as reasons to look at it.
    for path in counts["build_paths"]:
        sys.stderr.write(f"note: build-machine path still present: {path}\n")
    for entry in sorted(asset_names):
        if entry not in code:
            sys.stderr.write(f"note: extracted asset never referenced: {entry}\n")
    if counts["image_shim"] == 0:
        # Not fatal: an artifact without the shim is exactly as good as every
        # artifact this repo shipped before it existed. Failing here would turn
        # a renamed string upstream into an outage.
        sys.stderr.write(
            "warning: image shim NOT applied (%s); the Read tool will error on "
            "images that need resizing, as it does in the unshimmed build\n"
            % counts["image_shim_reason"])

    if errors:
        for e in errors:
            sys.stderr.write(f"error: {e}\n")
        sys.exit(1)

    out = os.path.join(d, "cli.original.cjs")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(code)
    print(f"wrote: {out}")

    shim = os.path.join(d, SHIM_NAME)
    with open(shim, "w", encoding="utf-8") as fh:
        fh.write(SHIM_SOURCE)
    print(f"wrote: {shim}  (sibling for Claude's MCP self-spawns)")


if __name__ == "__main__":
    main()
