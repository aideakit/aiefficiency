"""TypeScript (tsc) and Vite builds: a proven verdict without a test summary, never a false pass.

Such receipts from Codex hooks were `unknown`: the hook payload carried no exit code, and neither
runner prints a summary the judge knew. Vite prints its own final line `✓ built in <time>`; tsc prints nothing on
success, so its pass still needs a reliable exit code 0."""

import pytest

from aiefficiency.verdict import judge

NPM_TYPECHECK = "npm notice run web-ui@0.1.0 typecheck\nnpm notice run tsc -b --noEmit\n"
CHUNK_WARNING = (
    "dist/assets/index-YmDRfbtJ.js                     986.18 kB │ gzip:   214.12 kB\n"
    "\n[plugin builtin:vite-reporter] \n"
    "(!) Some chunks are larger than 4000 kB after minification. Consider:\n"
    "- Using dynamic import() to code-split the application\n"
    "- Adjust chunk size limit for this warning via build.chunkSizeWarningLimit.\n"
)
VITE_BUILD = (
    "npm notice run web-app@1.0.1 build\nnpm notice run vite build --emptyOutDir=false\n"
    "vite v8.3.6 building client environment for production...\ntransforming...\n"
    + CHUNK_WARNING + "\x1b[32m✓ built in 2.04s\x1b[39m\n"
)
ROLLDOWN_NOTES = (
    "\x1b[33m[PLUGIN_TIMINGS] \x1b[0mJavaScript callbacks ran for 3.5s of this 3.9s build (90%).\n"
    "The slowest callbacks, timed inside each callback (the wait before a callback starts is excluded):\n"
    "  - plugin noo-content load (60%, 2.4s, 307 calls)\n"
    "These rows add up to more than the total. Callbacks can overlap, so the same time counts for more than one row.\n"
    "See https://rolldown.rs/reference/InputOptions.checks#bundlertimings for more details.\n"
)
PS_BUILD = "$env:VITE_API_URL = ''; $env:VITE_PUBLISHED = ''; $env:BASE = './'; $env:SINGLE = ''; npm.cmd run build"
TSC_ERROR = "src/App.tsx(12,7): error TS2322: Type 'string' is not assignable to type 'number'.\n"


# --- the observed receipts -------------------------------------------------------------------------------------------

def test_observed_npm_typecheck_without_exit_code_stays_unknown():
    # Observed: no exit code and no line tsc prints on success. Nothing proves a pass.
    assert judge("npm run typecheck", NPM_TYPECHECK, None)[0] == "unknown"
    assert judge("& './node_modules/.bin/tsc.cmd' -b --noEmit", "", None)[0] == "unknown"


def test_observed_vite_build_in_a_powershell_setup_chain_passes():
    # Environment assignments before the build are setup steps, the build is the one check.
    assert judge(PS_BUILD + " -- --emptyOutDir=false", VITE_BUILD, None) == ("pass", "Vite build: ✓ built in 2.04s")
    assert judge("npm run build", VITE_BUILD.replace("2.04s", "509ms"), None)[0] == "pass"


def test_observed_vite_build_with_trailing_rolldown_notes_passes():
    # Rolldown's timing notes follow the success line.
    assert judge(PS_BUILD, VITE_BUILD + ROLLDOWN_NOTES, None)[0] == "pass"


# --- failures win ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", ["npm run typecheck", "npx tsc -b --noEmit", "& ./node_modules/.bin/tsc.cmd -b"])
@pytest.mark.parametrize("out", [
    TSC_ERROR + "\nFound 1 error.\n",
    TSC_ERROR + "src/b.ts(3,1): error TS2304: Cannot find name 'x'.\n\nFound 2 errors in 2 files.\n\n"
    "Errors  Files\n     1  src/App.tsx:12\n     1  src/b.ts:3\n",
    "src/App.tsx:12:7 - error TS2322: Type 'string' is not assignable to type 'number'.\n",  # --pretty form
    "error TS5083: Cannot read file 'E:/x/tsconfig.json'.\n",
])
@pytest.mark.parametrize("code", [None, 0])
def test_tsc_errors_fail_also_with_exit_zero(cmd, out, code):
    prefix = NPM_TYPECHECK if cmd.startswith("npm") else ""
    assert judge(cmd, prefix + out, code)[0] == "fail"


def test_tsc_error_far_above_the_tail_still_fails():
    out = NPM_TYPECHECK + TSC_ERROR + "noise\n" * 80
    assert judge("npm run typecheck", out, None)[0] == "fail"
    assert judge("npm run typecheck", out, 0)[0] == "fail"


@pytest.mark.parametrize("failure", [
    "error during build:\n[vite]: Rollup failed to resolve import \"x\" from \"src/main.ts\".\n",
    "✗ Build failed in 1.20s\nerror during build:\nBuild failed with 1 error:\n[UNRESOLVED_IMPORT] x\n",
    "Build failed with 2 errors:\nsrc/a.ts:1:0: ERROR: x\n",
    "npm error Lifecycle script `build` failed with error:\nnpm error code 1\n",
])
@pytest.mark.parametrize("code", [None, 0])
def test_vite_failure_signs_win_over_the_success_line(failure, code):
    # A plugin's closeBundle runs after `✓ built in` and can still fail the build.
    assert judge("npm run build", VITE_BUILD + failure, code)[0] == "fail"
    assert judge(PS_BUILD, VITE_BUILD + ROLLDOWN_NOTES + failure, code)[0] == "fail"


def test_nonzero_exit_still_fails():
    assert judge("npm run build", VITE_BUILD, 1) == ("fail", "exit 1")
    assert judge("npm run typecheck", NPM_TYPECHECK, 2) == ("fail", "exit 2")


# --- what is not proof -----------------------------------------------------------------------------------------------

def test_tsc_success_needs_a_reliable_exit_code():
    assert judge("npm run typecheck", NPM_TYPECHECK, 0) == ("pass", "exit 0")
    assert judge("npx tsc -b --noEmit", "", 0) == ("pass", "exit 0")
    # Compound and windowed forms: the exit code is not tsc's, and tsc has no success line.
    assert judge("npm run lint; npm run typecheck", NPM_TYPECHECK, 0)[0] == "unknown"
    assert judge("npx tsc -b --noEmit; echo tsc_exit=$?", NPM_TYPECHECK + "tsc_exit=0\n", 0)[0] == "unknown"
    assert judge("npx tsc -b --noEmit 2>&1 | tail -20", "", 0)[0] == "unknown"


def test_vite_success_line_needs_the_script_to_end_in_vite_build():
    built = "vite v8.3.6 building client environment for production...\n✓ built in 2.04s\n"
    # Without the npm echo the script behind `npm run build` is unknown.
    assert judge("npm run build", built, None)[0] == "unknown"
    # A step after vite build decides the script's exit code: its outcome is not shown by the Vite line.
    for script in ("vite build && node scripts/post.js", "vite build; node scripts/post.js",
                   "vite build || true", "vite build | cat"):
        out = f"npm notice run app@1.0.0 build\nnpm notice run {script}\n" + built
        assert judge("npm run build", out, None)[0] == "unknown", script
    # A postbuild script runs after the build.
    out = VITE_BUILD + "\n> app@1.0.0 postbuild\n> node scripts/post.js\ndone\n"
    assert judge("npm run build", out, None)[0] == "unknown"
    # The usual chain before the build: a failed `tsc -b` stops it before Vite prints anything.
    out = "\n> app@1.0.0 build\n> tsc -b && vite build\n\n" + built
    assert judge("npm run build", out, None)[0] == "pass"
    # A compound command around the build is not one check.
    assert judge("npm run lint; npm run build", VITE_BUILD, None)[0] == "unknown"


def test_vite_success_line_must_be_complete_and_near_the_end():
    assert judge("npm run build", VITE_BUILD, None, output_complete=False)[0] == "unknown"
    assert judge("npm run build", VITE_BUILD.replace("✓ built in 2.04s", "✓ built in"), None)[0] == "unknown"
    assert judge("npm run build", VITE_BUILD + "log line\n" * 80, None)[0] == "unknown"


@pytest.mark.parametrize("cmd,out", [
    ("tsc -w", "[12:00:00] Found 0 errors. Watching for file changes.\n"),
    ("npm run typecheck", "npm notice run app@1.0.0 typecheck\nnpm notice run tsc -b --watch\n"),
    ("npm run build", "npm notice run app@1.0.0 build\nnpm notice run vite build --watch\n✓ built in 2.04s\n"),
    ("npm run build", "npm notice run app@1.0.0 build\nnpm notice run vite build -w\n✓ built in 2.04s\n"),
    ("npm run build", "npm notice run app@1.0.0 build\nnpm notice run vite preview\n✓ built in 2.04s\n"),
    ("npm run build", "npm notice run app@1.0.0 build\nnpm notice run vite\n✓ built in 2.04s\n"),
])
def test_watch_dev_and_preview_get_no_new_verdict(cmd, out):
    assert judge(cmd, out, None)[0] == "unknown"
    assert judge(cmd, out, 0) == ("pass", "exit 0")  # unchanged: a reliable exit 0 decided before as well


def test_mixed_pytest_and_vite_output_keeps_the_existing_behaviour():
    built = "✓ built in 2.04s\n"
    # pytest is the runner: a printed Vite line changes nothing.
    assert judge("uv run pytest -q", built + "3 passed in 1.20s\n", 0)[0] == "pass"
    assert judge("uv run pytest -q", built + "1 failed, 2 passed in 1.20s\n", 0)[0] == "fail"
    # A failed test run inside a build script still wins over the Vite line.
    out = "npm notice run app@1.0.0 build\nnpm notice run sh run_tests.sh && vite build\n1 failed in 0.50s\n" + built
    assert judge("npm run build", out, None)[0] == "fail"
    assert judge("npm run build", out, 0)[0] == "unknown"
    # Also when the test summary is above the last 60 lines: the build's line does not cover the test run.
    far = out.replace(built, "noise\n" * 70 + built)
    assert judge("npm run build", far, None)[0] == "unknown"
