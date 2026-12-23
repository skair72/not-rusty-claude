"""The code-split ESM shape (Claude Code 2.1.280+), hermetically.

Synthetic graphs whose entry record carries format byte 1 (esm), built with
tests/fixtures.py like every other container test, so the whole path -
extract_bun.py's tree + manifest, postprocess.py's context-sensitive rewrite,
and the artifact actually running under stock Bun - is exercised without the
233 MB binary. The shapes mirror what docs/findings.md 14 measured on 2.1.280:
side-effect `import"…"`, `from"…"`, `import("…")`, `import.meta.require("…")`,
`Re("…")` of text modules and addons through a helper chunk, path constants
read with fs, and a module in a subdirectory.
"""

import json
import os
import shutil
import subprocess

import pytest

import fixtures

JS, FILE, TEXT, NAPI = 1, 5, 13, 10
ESM = fixtures.FORMAT_ESM
LATIN1, UTF16 = fixtures.ENC_LATIN1, fixtures.ENC_UTF16LE
ROOT = "/$bunfs/root/"


def js(name, code):
    return (ROOT + name, code.encode("ascii"), JS, ESM, LATIN1)


# A miniature 2.1.280: the entry imports a chunk for its side effects and
# a helper by name; the helper exports `Re = import.meta.require` exactly as
# 2.1.280's shared runtime chunk does; the chunk loads a text module and reads
# a file asset through Re and a path constant, dynamically imports a module
# in a subdirectory, and prints what it got.
HELPER = "var Re=import.meta.require;export{Re};\n"
CHUNK = (
    'import{Re}from"/$bunfs/root/chunk-help.js";'
    'import{readFileSync as r}from"fs";'
    'var t=Re("/$bunfs/root/guide-1.md");'
    'var u=Re("/$bunfs/root/wide-2.md");'
    'var a="/$bunfs/root/asset.txt";'
    'var w={URL:"/$bunfs/root/sub/dir/worker.js"}.URL;'
    'var{deep}=await import("/$bunfs/root/sub/dir/worker.js");'
    'console.log(JSON.stringify({t,u,a:r(a,"utf8"),deep:deep(),w:w.endsWith("/sub/dir/worker.js")}));\n')
WORKER = ('import{Re}from"/$bunfs/root/chunk-help.js";'
          'export function deep(){return Re("/$bunfs/root/guide-1.md").length}\n')
ENTRY = ('// @bun @bytecode\n'
         'import"/$bunfs/root/chunk-main.js";import{Re}from"/$bunfs/root/chunk-help.js";\n')
GUIDE = "# Guide\n\nplain ascii text\n"
WIDE = "# Wide \u2014 caf\u00e9 \u4e2d\u6587 \U0001F600\n"


def graph(entry_code=ENTRY, extra=()):
    mods = [
        js("chunk-help.js", HELPER),
        js("chunk-main.js", CHUNK),
        js("cli", entry_code),
        js("sub/dir/worker.js", WORKER),
        (ROOT + "guide-1.md", GUIDE.encode("ascii"), TEXT, 0, LATIN1),
        (ROOT + "wide-2.md", WIDE.encode("utf-16-le"), TEXT, 0, UTF16),
        (ROOT + "asset.txt", b"ASSET-BYTES\n", FILE, 0, 0),
    ] + list(extra)
    return fixtures.build_payload(mods, entry=2)


def extracted(extract_bun, tmp_path, payload=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    binary = tmp_path / "claude.elf"
    binary.write_bytes(fixtures.build_elf(payload or graph()))
    out = tmp_path / "x"
    extract_bun.extract(str(binary), str(out))
    return out


# ------------------------------------------------------------------ extract

def test_esm_entry_takes_the_tree_path_and_writes_every_module(extract_bun, tmp_path):
    out = extracted(extract_bun, tmp_path)

    assert not (out / "cli.original.js").exists(), "the legacy output leaked into a tree build"
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["kind"] == "esm-tree"
    assert manifest["entry"] == "cli"
    paths = sorted(m["path"] for m in manifest["modules"])
    assert paths == sorted(["chunk-help.js", "chunk-main.js", "cli", "sub/dir/worker.js",
                            "guide-1.md", "wide-2.md", "asset.txt"])
    # verbatim bytes, subdirectories kept
    assert (out / "original" / "sub" / "dir" / "worker.js").read_text() == WORKER
    assert (out / "original" / "wide-2.md").read_bytes() == WIDE.encode("utf-16-le")
    by = {m["path"]: m for m in manifest["modules"]}
    assert by["wide-2.md"]["encoding"] == "utf16le"
    assert by["guide-1.md"]["encoding"] == "latin1"
    assert by["cli"]["format"] == "esm" and by["asset.txt"]["loader"] == "file"


def test_a_cjs_or_unset_entry_format_keeps_the_legacy_path(extract_bun, tmp_path):
    for fmt in (0, 2):
        payload = fixtures.build_payload([(ROOT + "cli", b"(function(){})", JS, fmt)])
        out = extracted(extract_bun, tmp_path / str(fmt), payload)
        assert (out / "cli.original.js").read_bytes() == b"(function(){})"
        assert not (out / "manifest.json").exists()


def test_only_the_entrys_format_decides(extract_bun, tmp_path):
    """esm chunks behind a cjs entry are still the legacy shape."""
    payload = fixtures.build_payload([
        (ROOT + "cli", b"(function(){})", JS, 2),
        (ROOT + "chunk-a.js", b"export{}", JS, ESM),
    ])
    out = extracted(extract_bun, tmp_path, payload)
    assert (out / "cli.original.js").exists()
    assert not (out / "manifest.json").exists()


@pytest.mark.parametrize("bad", [
    "/$bunfs/root/../escape.js",
    "/$bunfs/root/a/../../escape.js",
    "/$bunfs/root//double.js",
    "/$bunfs/root/",
    "/$bunfs/root/back\\slash.js",
    "/$bunfs/root/./dot.js",
    "/elsewhere/x.js",
    "B:/~BUN/root/win.js",
])
def test_unsafe_or_foreign_module_paths_are_refused(extract_bun, tmp_path, capsys, bad):
    payload = fixtures.build_payload([js("cli", "export{}"), (bad, b"export{}", JS, ESM)])
    binary = tmp_path / "c"
    binary.write_bytes(fixtures.build_elf(payload))
    with pytest.raises(SystemExit):
        extract_bun.extract(str(binary), str(tmp_path / "x"))
    assert "error:" in capsys.readouterr().err
    assert not any(p.name == "escape.js" for p in tmp_path.rglob("*"))


def test_two_modules_with_one_path_are_refused(extract_bun, tmp_path, capsys):
    payload = fixtures.build_payload([js("cli", "export{}"), js("a.js", "1"), js("a.js", "2")])
    binary = tmp_path / "c"
    binary.write_bytes(fixtures.build_elf(payload))
    with pytest.raises(SystemExit):
        extract_bun.extract(str(binary), str(tmp_path / "x"))
    assert "same path" in capsys.readouterr().err


def test_a_file_where_a_directory_must_go_is_refused(extract_bun, tmp_path, capsys):
    payload = fixtures.build_payload([js("cli", "export{}"), js("a", "1"), js("a/b.js", "2")])
    binary = tmp_path / "c"
    binary.write_bytes(fixtures.build_elf(payload))
    with pytest.raises(SystemExit):
        extract_bun.extract(str(binary), str(tmp_path / "x"))
    assert "error:" in capsys.readouterr().err


# ------------------------------------------------------------- postprocess

def run_post(postprocess, out):
    return postprocess.transform_tree(str(out))


def test_references_are_rewired_by_context(extract_bun, postprocess, tmp_path):
    out = extracted(extract_bun, tmp_path)
    totals, errors = run_post(postprocess, out)
    assert errors == []

    root = out / "root"
    entry = (root / "cli.js").read_text()
    assert 'import"./chunk-main.js"' in entry
    assert 'from"./chunk-help.js"' in entry
    main = (root / "chunk-main.js").read_text()
    # Re is the HELPER's import.meta.require: a relative path would resolve
    # against chunk-help.js, so every Re() argument is runtime-absolute
    assert 'Re((import.meta.dirname+"/guide-1.md.cjs"))' in main
    assert 'var a=(import.meta.dirname+"/asset.txt")' in main
    assert '{URL:(import.meta.dirname+"/sub/dir/worker.js")}' in main
    assert 'import("./sub/dir/worker.js")' in main
    worker = (root / "sub" / "dir" / "worker.js").read_text()
    assert 'from"../../chunk-help.js"' in worker
    assert 'Re((import.meta.dirname+"/../../guide-1.md.cjs"))' in worker
    assert "/$bunfs/" not in "".join(p.read_text() for p in root.rglob("*.js"))
    assert totals["text_refs"] == 3


def test_text_modules_become_commonjs_strings_decoded_by_encoding(extract_bun, postprocess, tmp_path):
    out = extracted(extract_bun, tmp_path)
    _, errors = run_post(postprocess, out)
    assert errors == []
    for name, text in (("guide-1.md", GUIDE), ("wide-2.md", WIDE)):
        src = (out / "root" / (name + ".cjs")).read_text()
        assert src.isascii(), "non-ASCII must be escaped so no engine misreads it"
        body = src.split("module.exports = ", 1)[1].rstrip().rstrip(";")
        assert json.loads(body) == text
    assert not (out / "root" / "guide-1.md").exists(), \
        "a raw .md left beside the wrapper is what stock Bun would render to HTML"


def test_the_entry_wrapper_and_package_json(extract_bun, postprocess, tmp_path):
    out = extracted(extract_bun, tmp_path)
    _, errors = run_post(postprocess, out)
    assert errors == []
    lines = [l for l in (out / "cli.js").read_text().splitlines() if l.startswith("import")]
    assert lines == ['import "./bun-ant.mjs";', 'import "./root/cli.js";'], \
        "the polyfill must be imported FIRST: imports evaluate in order"
    assert (out / "bun-ant.mjs").exists() and (out / "bun-ant-cell-segmenter.mjs").exists()
    assert json.loads((out / "package.json").read_text())["type"] == "module"


def test_postprocess_is_rerunnable(extract_bun, postprocess, tmp_path):
    out = extracted(extract_bun, tmp_path)
    assert run_post(postprocess, out)[1] == []
    first = (out / "root" / "chunk-main.js").read_text()
    (out / "root" / "stale.js").write_text("left over")
    assert run_post(postprocess, out)[1] == []
    assert (out / "root" / "chunk-main.js").read_text() == first
    assert not (out / "root" / "stale.js").exists()


@pytest.mark.parametrize("code,fragment", [
    ('import"/$bunfs/root/chunk-gone.js";', "does not contain: chunk-gone.js"),
    ('var p="/$bunfs/root/guide-1.md";', "other than through a call to import.meta.require"),
    ('var s=`/$bunfs/root/tmpl-${1}`;', "survived the rewrite"),
])
def test_what_cannot_be_rewired_fails_the_build(extract_bun, postprocess, tmp_path, code, fragment):
    out = extracted(extract_bun, tmp_path, graph(entry_code=ENTRY + code))
    _, errors = run_post(postprocess, out)
    assert any(fragment in e for e in errors), errors


def test_the_windows_prefix_constant_is_left_alone(extract_bun, postprocess, tmp_path):
    """2.1.280's hooks-worker resolver compares paths against "B:/~BUN/root/"."""
    code = ENTRY + 'var x="B:/~BUN/root/";\n'
    out = extracted(extract_bun, tmp_path, graph(entry_code=code))
    totals, errors = run_post(postprocess, out)
    assert errors == []
    assert totals["prefix_constants"] == 1
    assert 'var x="B:/~BUN/root/"' in (out / "root" / "cli.js").read_text()


def test_a_bare_posix_prefix_is_not_exempt(extract_bun, postprocess, tmp_path):
    """On Linux/macOS it would be the stem of a path built by concatenation."""
    code = ENTRY + 'var y="/$bunfs/root/";var z=y+"asset.txt";\n'
    out = extracted(extract_bun, tmp_path, graph(entry_code=code))
    _, errors = run_post(postprocess, out)
    assert any("survived the rewrite" in e for e in errors), errors


def test_a_tampered_original_is_refused(extract_bun, postprocess, tmp_path):
    out = extracted(extract_bun, tmp_path)
    (out / "original" / "chunk-main.js").write_text("tampered")
    _, errors = run_post(postprocess, out)
    assert any("sha256" in e for e in errors)


def test_an_undecodable_module_is_refused(extract_bun, postprocess, tmp_path):
    odd = (ROOT + "odd.md", b"abc", TEXT, 0, UTF16)   # 3 bytes cannot be UTF-16LE
    out = extracted(extract_bun, tmp_path, graph(extra=[odd]))
    _, errors = run_post(postprocess, out)
    assert any("odd.md" in e for e in errors)


def test_a_missing_polyfill_is_fatal(extract_bun, postprocess, tmp_path, monkeypatch):
    out = extracted(extract_bun, tmp_path)
    monkeypatch.setenv("NRC_BUN_ANT_DIR", str(tmp_path / "nowhere"))
    _, errors = run_post(postprocess, out)
    assert any("polyfill" in e for e in errors)
    assert not (out / "cli.js").exists(), "no entry may be written for a failed build"


def test_main_dispatches_on_the_manifest(extract_bun, tmp_path):
    out = extracted(extract_bun, tmp_path)
    tool = os.path.join(os.path.dirname(__file__), "..", "tools", "postprocess.py")
    r = subprocess.run(["python3", tool, str(out)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "graph shape            : esm" in r.stdout
    assert "image shim applied     : 0" in r.stdout   # build.sh greps this line


# ------------------------------------------------------------- it runs

def test_the_rewired_tree_runs_under_stock_bun(extract_bun, postprocess, bun_bin, tmp_path):
    """End to end: every reference shape resolves, from a directory the
    graph was never built in, under a Bun that has no Bun.ant."""
    out = extracted(extract_bun, tmp_path)
    assert run_post(postprocess, out)[1] == []
    moved = tmp_path / "somewhere else"
    out.rename(moved)
    r = subprocess.run([bun_bin, str(moved / "cli.js")], capture_output=True, text=True,
                       timeout=60, cwd=str(tmp_path), env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    got = json.loads(r.stdout.strip().splitlines()[-1])
    assert got == {"t": GUIDE, "u": WIDE, "a": "ASSET-BYTES\n", "deep": len(GUIDE), "w": True}


def test_two_modules_bound_for_one_output_file_are_refused(extract_bun, postprocess, tmp_path):
    """`cli` gains .js; a real `cli.js` beside it would be overwritten in silence."""
    out = extracted(extract_bun, tmp_path, graph(extra=[js("cli.js", "console.log('CHUNK')")]))
    _, errors = run_post(postprocess, out)
    assert any("would both be written to root/cli.js" in e for e in errors), errors
    assert not (out / "root").exists()


def test_a_text_module_handed_to_anything_but_import_meta_require_is_refused(
        extract_bun, postprocess, tmp_path):
    code = ENTRY + 'import{readFileSync as r}from"fs";var p=r("/$bunfs/root/guide-1.md","utf8");\n'
    out = extracted(extract_bun, tmp_path, graph(entry_code=code))
    _, errors = run_post(postprocess, out)
    assert any("not bound to import.meta.require: r" in e for e in errors), errors


def test_a_file_further_up_the_path_is_refused_not_a_traceback(extract_bun, tmp_path, capsys):
    payload = fixtures.build_payload([js("cli", "export{}"), js("a", "1"), js("a/b/c.js", "2")])
    binary = tmp_path / "c"
    binary.write_bytes(fixtures.build_elf(payload))
    with pytest.raises(SystemExit):
        extract_bun.extract(str(binary), str(tmp_path / "x"))
    assert "needs" in capsys.readouterr().err


def test_post_processing_without_original_says_why_once(extract_bun, postprocess, tmp_path):
    """build.sh deletes original/ after its parser check; a re-run of
    postprocess.py over that build gets one line saying so, not one
    "cannot be read" per module."""
    out = extracted(extract_bun, tmp_path)
    shutil.rmtree(out / "original")
    totals, errors = run_post(postprocess, out)
    assert len(errors) == 1, errors
    assert "NRC_KEEP_ORIGINAL=1" in errors[0]


def test_a_failed_rerun_leaves_the_previous_artifact_whole(extract_bun, postprocess, tmp_path):
    out = extracted(extract_bun, tmp_path)
    assert run_post(postprocess, out)[1] == []
    before = {p.relative_to(out): p.read_bytes() for p in out.rglob("*")
              if p.is_file() and "original" not in p.parts}
    (out / "original" / "chunk-main.js").write_text("tampered")
    assert run_post(postprocess, out)[1] != []
    after = {p.relative_to(out): p.read_bytes() for p in out.rglob("*")
             if p.is_file() and "original" not in p.parts}
    assert after == before, "a failed run changed the artifact it was run over"


def test_a_comment_between_import_and_its_specifier_keeps_it_static(postprocess):
    by = {"a.js": {"path": "a.js", "loader": "js"}}
    code, c = postprocess.transform_module('import/*c*/"/$bunfs/root/a.js";', "sub/m.js", by)
    assert code == 'import/*c*/"../a.js";' and c["specifier"] == 1 and c["expression"] == 0


def test_import_meta_require_of_a_chunk_becomes_relative(postprocess):
    """445 sites on 2.1.280: `import.meta.require("/$bunfs/root/chunk-X.js")`."""
    by = {"chunk-x.js": {"path": "chunk-x.js", "loader": "js"}}
    code, c = postprocess.transform_module(
        'var m=import.meta.require("/$bunfs/root/chunk-x.js");', "sub/dir/m.js", by)
    assert code == 'var m=import.meta.require("../../chunk-x.js");' and c["specifier"] == 1


def test_a_module_reached_by_path_gets_bun_ant_as_its_first_import(
        extract_bun, postprocess, tmp_path):
    """sub/dir/worker.js is referenced by path ({URL:...}), i.e. it starts a realm."""
    out = extracted(extract_bun, tmp_path)
    totals, errors = run_post(postprocess, out)
    assert errors == []
    assert totals["realm_entries"] == ["sub/dir/worker.js"]
    worker = (out / "root" / "sub" / "dir" / "worker.js").read_text()
    assert worker.startswith('import "../../../bun-ant.mjs";\n')
    assert 'import "' not in (out / "root" / "chunk-main.js").read_text()


def test_the_chrome_mcp_self_spawn_gains_the_entry(extract_bun, postprocess, tmp_path):
    spawn = 'function $7e(){return{type:"stdio",command:process.execPath,args:["--claude-in-chrome-mcp"],scope:"dynamic"}}'
    out = extracted(extract_bun, tmp_path, graph(entry_code=ENTRY + spawn + "\n"))
    totals, errors = run_post(postprocess, out)
    assert errors == [] and totals["self_spawns"] == 1
    assert 'args:[process.argv[1],"--claude-in-chrome-mcp"]' in (out / "root" / "cli.js").read_text()


def test_verify_tree_accepts_a_clean_tree_and_catches_a_demoted_import(
        extract_bun, postprocess, bun_bin, tmp_path):
    out = extracted(extract_bun, tmp_path)
    assert run_post(postprocess, out)[1] == []
    tool = os.path.join(os.path.dirname(__file__), "..", "scripts", "verify-tree.js")
    ok = subprocess.run([bun_bin, tool, str(out)], capture_output=True, text=True, timeout=60)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    # a static side-effect import turned into an un-awaited dynamic one still
    # parses - only the import records give it away
    entry = out / "root" / "cli.js"
    entry.write_text(entry.read_text().replace('import"./chunk-main.js"',
                                               'import(import.meta.dirname+"/chunk-main.js")'))
    bad = subprocess.run([bun_bin, tool, str(out)], capture_output=True, text=True, timeout=60)
    assert bad.returncode == 1
    assert json.loads(bad.stdout)["problemCount"] >= 1


# --- what 2.1.337 changed (docs/findings.md 16) -------------------------------

def test_a_path_built_from_a_template_is_rewired_and_reads_the_asset(
        extract_bun, postprocess, bun_bin, tmp_path):
    """2.1.337 reads an addon as `/$bunfs/root/${name}` when a flag is on. It
    must resolve from any directory, so both a top-level chunk and a nested one
    read the asset for real."""
    read = ('import{readFileSync as W}from"fs";'
            'export function gii(e){return W(`/$bunfs/root/${e}`,"utf8")}\n')
    main = ('import{gii as a}from"/$bunfs/root/chunk-t.js";'
            'import{gii as b}from"/$bunfs/root/sub/dir/t.js";'
            'console.log(JSON.stringify([a("asset.txt"),b("asset.txt")]));\n')
    payload = fixtures.build_payload([
        js("chunk-t.js", read), js("sub/dir/t.js", read), js("cli", main),
        (ROOT + "asset.txt", b"ASSET-BYTES\n", FILE, 0, 0)], entry=2)
    out = extracted(extract_bun, tmp_path, payload)
    totals, errors = run_post(postprocess, out)
    assert errors == [] and totals["templates"] == 2
    ran = subprocess.run([bun_bin, str(out / "cli.js")], capture_output=True, text=True,
                         timeout=60, cwd=str(tmp_path))
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout) == ["ASSET-BYTES\n", "ASSET-BYTES\n"]


@pytest.mark.parametrize("shape", [
    "`/$bunfs/root/${e}.md`",        # not a whole module name
    "`/$bunfs/root/sub/${e}`",
    "`/$bunfs/root/${e.f()}`",
    "`x/$bunfs/root/${e}`",
])
def test_any_other_template_path_still_fails_the_build(
        extract_bun, postprocess, tmp_path, shape):
    out = extracted(extract_bun, tmp_path,
                    graph(entry_code=ENTRY + "var f=(e)=>" + shape + ";\n"))
    totals, errors = run_post(postprocess, out)
    assert any("survived the rewrite" in e for e in errors), errors


CHROME = 'var ha="x",t="--claude-in-chrome-mcp";function P(e){return e.args.includes(t)}'
SPAWN_T = 'function Ost(){return{type:"stdio",command:process.execPath,args:[t],scope:"dynamic"}}'


@pytest.mark.parametrize("code,want", [
    (CHROME + SPAWN_T, "args:[process.argv[1],t]"),
    ('var e={type:"stdio",command:process.execPath,args:["--computer-use-mcp"],scope:"dynamic"}',
     'args:[process.argv[1],"--computer-use-mcp"]'),
    ('var b=E.length>0?["env",...E,process.execPath]:[process.execPath],R=[]',
     '?["env",...E,process.execPath,process.argv[1]]:[process.execPath,process.argv[1]],R=[]'),
])
def test_every_self_spawn_shape_gains_the_entry(extract_bun, postprocess, tmp_path, code, want):
    out = extracted(extract_bun, tmp_path, graph(entry_code=ENTRY + code + "\n"))
    totals, errors = run_post(postprocess, out)
    assert errors == [] and totals["self_spawns"] == 1
    assert want in (out / "root" / "cli.js").read_text()


@pytest.mark.parametrize("code", [
    'var t="--other-flag";' + SPAWN_T,                       # some other server
    CHROME + 'function q(){let t="--b"}' + SPAWN_T,          # which `t` is it?
    'import{t}from"/$bunfs/root/chunk-help.js";' + SPAWN_T,   # bound elsewhere
])
def test_a_spawn_whose_flag_cannot_be_proven_is_left_alone(
        extract_bun, postprocess, tmp_path, code):
    out = extracted(extract_bun, tmp_path, graph(entry_code=ENTRY + code + "\n"))
    totals, _ = run_post(postprocess, out)
    assert totals["self_spawns"] == 0
    assert SPAWN_T in (out / "root" / "cli.js").read_text()


# The script host as 2.1.337 ships it (chunk-366kcdb8.js), with a hardening that
# is shorter than Claude's but closes the same doors: intrinsics are frozen, so
# a script cannot install Error.prepareStackTrace.
VM_337 = """import*as o from"vm";
var b=o.runInContext,k=EvalError;function yit(e,t){let r=o.createContext(e,t);return r}function LSn(e){let t=yit(o.constants.DONT_CONTEXTIFY,e);if(b("this",t)!==t)throw Error("This Bun is too old to run scripts. Update Claude Code or Bun.");return t}var _=Symbol("no hook"),awt=Object.freeze({importModuleDynamically:_});function a$e(e,t,r="scripts"){o.runInContext("for(const C of [Object,Function,Error,TypeError,Object.prototype,Function.prototype,Error.prototype,TypeError.prototype])Object.freeze(C)",e)}function X6n(e){o.runInContext("'use strict'; delete Error.captureStackTrace",e)}
export{yit,LSn as host,a$e,X6n,awt};
"""
MODS_337 = """import{yit,a$e as h,awt}from"/$bunfs/root/chunk-vm.js";
var yn=()=>Object.create(null);function Mpl(t){let r=yn(),o=yit(r,{codeGeneration:{strings:!1,wasm:t}});return h(o,awt,"mods"),{sandbox:r,context:o}}
export{Mpl};
"""
# A redefinition that must fail. On stock Bun the TypeError comes from the realm
# the SANDBOX OBJECT was made in, not from the script's.
ESCAPE = """(()=>{'use strict';Object.defineProperty(globalThis,'z',{value:1});let e;
try{Object.defineProperty(globalThis,'z',{value:2})}catch(x){e=x}
const run=(c)=>{try{return c.constructor('return typeof process')()}catch(x){return x.name}};
let E;try{E=Object.getPrototypeOf(e.constructor);E.prepareStackTrace=(x,s)=>s}catch{}
let s;try{s=new E('q').stack}catch{}
return [e.name,run(e.constructor),run(E),typeof s==='object'?run(s.constructor):'text'].join()})()"""


def vm_graph(entry, vm=VM_337, mods=MODS_337):
    return fixtures.build_payload([js("cli", entry), js("chunk-vm.js", vm),
                                   js("chunk-mods.js", mods)], entry=0)


def test_script_contexts_work_on_stock_bun_and_do_not_leak_the_host(
        extract_bun, postprocess, bun_bin, tmp_path):
    """Workflow scripts run in a DONT_CONTEXTIFY context. Stock Bun returns a
    stand-in for it that Claude refuses, and a context around an ordinary object
    hands scripts the host's own Function (the control below). The rewritten
    host and the mods sandboxes do neither."""
    entry = """import{yit,host}from"/$bunfs/root/chunk-vm.js";import{Mpl}from"/$bunfs/root/chunk-mods.js";import*as v from"vm";
const run=v.runInContext,opt={codeGeneration:{strings:!1,wasm:!1}},esc=%s;
const c=host(opt),m=Mpl(!1),out={};
Object.defineProperty(c,"k",{value:1});c.f=2;m.sandbox.given=3;
out.control=run(esc,yit({__proto__:null},opt));
out.script=run(esc,host(opt));out.mod=run(esc,m.context);
out.behaves=[run("this===globalThis",c),run("delete globalThis.Proxy;typeof Proxy",c),
 run("try{(()=>{'use strict';k=2})();1}catch(e){e.name}",c),run("f",c),run("given",m.context),run("var q=5;globalThis.q",c),c.q];
console.log(JSON.stringify(out));
""" % json.dumps(ESCAPE)
    out = extracted(extract_bun, tmp_path, vm_graph(entry))
    totals, errors = run_post(postprocess, out)
    assert errors == []
    assert (totals["context_globals"], totals["mod_sandboxes"]) == (1, 1)
    ran = subprocess.run([bun_bin, str(out / "cli.js")], capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    got = json.loads(ran.stdout)
    assert got["behaves"] == [True, "undefined", "TypeError", 2, 3, 5, 5]
    assert "object" in got["control"].split(","), "the control no longer escapes: re-measure"
    for side in ("script", "mod"):
        name, *reached = got[side].split(",")
        assert name == "TypeError" and "object" not in reached, (side, got[side])


def test_a_bun_that_still_leaks_is_refused_in_claudes_own_words(
        extract_bun, postprocess, bun_bin, tmp_path):
    """The locked realm is judged once per process by what it does. This context
    maker ignores the object it is given, so the leak is still there."""
    vm = VM_337.replace("o.createContext(e,t)",
                        "o.createContext(typeof e==='symbol'?e:{__proto__:null},t)")
    entry = """import{host}from"/$bunfs/root/chunk-vm.js";
try{host({codeGeneration:{strings:!1,wasm:!1}});console.log("made")}catch(e){console.log(e.message)}\n"""
    out = extracted(extract_bun, tmp_path, vm_graph(entry, vm))
    totals, errors = run_post(postprocess, out)
    assert errors == []
    ran = subprocess.run([bun_bin, str(out / "cli.js")], capture_output=True, text=True, timeout=60)
    assert ran.stdout.startswith("This Bun is too old to run scripts"), ran.stdout + ran.stderr


@pytest.mark.parametrize("vm,mods,needle", [
    (VM_337.replace('if(b("this",t)!==t)', "if(!q(t))"), MODS_337, "too old to run scripts"),
    (VM_337.replace('r="scripts"', 'r="x"'), MODS_337, "harden_b"),
    (VM_337, MODS_337.replace("let r=yn(),o=yit(r,", "let r=yn();r.a=1;let o=yit(r,"), "chunk-mods.js"),
], ids=["check", "hardening", "mods"])
def test_a_drifted_script_host_fails_the_build(extract_bun, postprocess, tmp_path, vm, mods, needle):
    """Left alone it ships a build whose workflows die, or whose sandbox leaks."""
    out = extracted(extract_bun, tmp_path, vm_graph(ENTRY, vm, mods))
    totals, errors = run_post(postprocess, out)
    assert any(needle in e for e in errors), errors


TICK_337 = """var si=()=>new Promise((e)=>setImmediate(e));function s(){let{stack:e}=Error();if(typeof e!=="string"||Error.stackTraceLimit<8)return"unread";return e.includes("processTicksAndRejections")?"tick":"clean"}async function hBe(){await void 0;let e=s();while(e!=="clean")await si(),e=e==="tick"?s():"clean"}
"""


def test_the_wait_for_a_clean_stack_ends_on_stock_bun(extract_bun, postprocess, bun_bin, tmp_path):
    """Once process.nextTick has been used, every continuation on stock Bun has
    its tick frame on the stack: Claude's wait never ended, and `return 1` as a
    workflow hung for good. The control is the original loop, bounded."""
    code = TICK_337 + """
await new Promise((r)=>process.nextTick(r));let turns=0;
while(s()!=="clean"&&turns<50)await si(),turns++;
await hBe();const awaited=s();
const chained=await new Promise((r)=>hBe().then(()=>r(s())));
console.log(JSON.stringify([turns,awaited,chained]));process.exit(0);
"""
    out = extracted(extract_bun, tmp_path, fixtures.build_payload([js("cli", code)], entry=0))
    totals, errors = run_post(postprocess, out)
    assert errors == [] and totals["tick_waits"] == 1
    ran = subprocess.run([bun_bin, str(out / "cli.js")], capture_output=True, text=True, timeout=20)
    assert json.loads(ran.stdout) == [50, "clean", "clean"], ran.stderr


def test_a_drifted_wait_for_a_clean_stack_fails_the_build(extract_bun, postprocess, tmp_path):
    code = TICK_337.replace('while(e!=="clean")', 'for(;e!=="clean";)')
    out = extracted(extract_bun, tmp_path, graph(entry_code=ENTRY + code))
    totals, errors = run_post(postprocess, out)
    assert any("TICK_WAIT" in e for e in errors), errors


def test_builtin_plugins_get_the_hooks_the_build_carries(extract_bun, postprocess, tmp_path):
    """Outside a standalone Claude looked for hooks/register.ts in a source tree
    no release contains, so none of 2.1.337's built-in plugins loaded."""
    code = "var Omi=1;var ZI=(e,t,o)=>Fg()?Ko(t,o(),e):{module:t,folder:e};\n"
    out = extracted(extract_bun, tmp_path, graph(entry_code=ENTRY + code))
    totals, errors = run_post(postprocess, out)
    assert errors == [] and totals["builtin_hooks"] == 1
    assert "var ZI=(e,t,o)=>Ko(t,o(),e);" in (out / "root" / "cli.js").read_text()


CATALOG_337 = (
    'var tLi={"//":"Hand-maintained baked-in model catalog",models:[{id:"claude-opus-5",family:"opus"},'
    '{id:"claude-opus-5-5",family:"opus",display_name:"Opus 5.5",knowledge_cutoff:"June 2026",'
    'provider_ids:{first_party:"claude-opus-5-5",bedrock:"us.anthropic.claude-opus-5-5"},'
    'vertex_region_env_var:"VERTEX_REGION_CLAUDE_5_5_OPUS",max_output_tokens:{default:128000}},'
    '{id:"claude-fable-5",fallback_3p:"claude-opus-5-5"}],aliases:{opus:{default:"claude-opus-5-5",'
    'per_provider:{bedrock:"claude-opus-5-5"}}},latest_per_family:{fable:"f",opus:"claude-opus-5-5",x:1}};'
    'var O={"claude-opus-5-5":"opus55"},s_r=["opus55","opus5","opus48"];'
    'var ids=["claude-3-5-haiku","claude-fable-5","claude-opus-5","claude-opus-5-5","claude-sonnet-5"],'
    'age=["claude-opus-4-0","claude-opus-5","claude-opus-5-5","claude-fable-5-2"];'
    'for(let m of tLi.models)if(!ids.includes(m.id))throw Error(m.id+" missing from CATALOG_MODEL_IDS");\n')


def test_opus_5_6_joins_the_catalog_as_the_opus(extract_bun, postprocess, bun_bin, tmp_path):
    out = extracted(extract_bun, tmp_path, graph(
        entry_code=ENTRY + CATALOG_337 + "console.log(JSON.stringify([tLi,O,s_r,age]));\n"))
    totals, errors = run_post(postprocess, out)
    assert errors == [] and totals["models_added"] == 1
    text = (out / "root" / "cli.js").read_text()
    code = text[text.index("var tLi"):]
    ran = subprocess.run([bun_bin, "-e", code], capture_output=True, text=True, timeout=30)
    assert ran.returncode == 0, ran.stderr   # Claude throws on an id it does not list
    catalog, keys, order, age = json.loads(ran.stdout)
    assert age[-1] == "claude-opus-5-6"
    old, new = catalog["models"][1:3]
    assert (old["id"], old["display_name"], old["knowledge_cutoff"]) == ("claude-opus-5-5", "Opus 5.5", "June 2026")
    assert (new["id"], new["display_name"], new["knowledge_cutoff"]) == ("claude-opus-5-6", "Opus 5.6", "October 2026")
    assert new["provider_ids"]["bedrock"] == "us.anthropic.claude-opus-5-6"
    assert new["max_output_tokens"] == old["max_output_tokens"]
    # the alias and "latest" move; what a third-party cloud defaults to does not
    assert catalog["aliases"]["opus"] == {"default": "claude-opus-5-6",
                                          "per_provider": {"bedrock": "claude-opus-5-5"}}
    assert catalog["latest_per_family"]["opus"] == "claude-opus-5-6"
    assert keys["claude-opus-5-6"] == "opus56" and order[:2] == ["opus56", "opus55"]


@pytest.mark.parametrize("old,new,count", [
    ("June 2026", "July 2026", None),                          # not the entry that was measured
    ('["opus55","opus5",', '["opus5","opus55",', None),        # the order list moved
    ('ids=["claude-3-5-haiku",', 'ids=[', None),
    ('{id:"claude-fable-5"', '{id:"claude-opus-5-6"', 0),      # Claude knows it by itself
])
def test_a_changed_catalog_is_not_guessed_at(extract_bun, postprocess, tmp_path, old, new, count):
    out = extracted(extract_bun, tmp_path, graph(entry_code=ENTRY + CATALOG_337.replace(old, new)))
    totals, errors = run_post(postprocess, out)
    assert totals["models_added"] == 0
    assert (errors == []) if count == 0 else any("claude-opus-5-6 cannot be" in e for e in errors), errors


# --- builds compiled ahead of time (2.1.339 and later) ------------------------

@pytest.mark.parametrize("empty", ["cli", "chunk-main.js"])
def test_a_build_without_javascript_source_is_refused(extract_bun, tmp_path, capsys, empty):
    """2.1.339+ keeps the module table and empties the modules. The extractor
    used to write them out as 0-byte files and the whole pipeline reported a
    good build that did nothing."""
    code = {"cli": ENTRY, "chunk-main.js": CHUNK}
    payload = fixtures.build_payload(
        [js(n, "" if n == empty else c) for n, c in code.items()], entry=0)
    with pytest.raises(SystemExit):
        extracted(extract_bun, tmp_path, payload)
    err = capsys.readouterr().err
    assert "ahead of time" in err and extract_bun.LAST_SOURCE_VERSION in err
    assert not (tmp_path / "x").exists(), "a refusal must leave nothing behind"
