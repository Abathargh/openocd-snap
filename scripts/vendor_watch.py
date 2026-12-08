#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Agentic watcher for the vendor forks (STMicroelectronics, Renesas RZ/G).

An LLM (via OpenRouter) follows the runbook in AGENTS.md using a small set of
sandboxed tools. It looks for new vendor work and for patches that rot against
upstream, refreshes patches/ in a separate git worktree, and writes a result bundle
(.cache/result). With --open-pr it also pushes a branch and opens a draft pull
request for human review; in CI a second job does that with `--publish`, so the
job that runs the LLM and builds untrusted code never holds a write token.

  OPENROUTER_API_KEY   required (agent run only)
  OPENROUTER_MODEL     optional, default anthropic/claude-opus-5.5
  GITHUB_TOKEN         required only to push/open a PR (contents + pull_requests write)

Safety: vendor repos are only cloned/fetched into .cache/ and never modified.
The agent has no shell: git runs with a per-subcommand option allowlist, no hooks,
no user/system config and an environment without secrets (also for build_check).
It can only write README.md and patches/** in the throwaway worktree .cache/pr.
Before anything is committed the staged paths are re-checked (allowed paths only,
no symlinks, no secret values). Your checkout is never touched. The PR is a draft
and is never merged.

Setup:  python3 -m venv .venv && .venv/bin/pip install openrouter
Run:    .venv/bin/python scripts/vendor_watch.py [--open-pr] [--max-steps N]
CI:     scripts/vendor_watch.py --publish <bundle dir>
"""

import argparse
import base64
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import openocd_snap as snap

ROOT = snap.ROOT
CACHE_DIR = ROOT / ".cache"
UPSTREAM = snap.CACHE  # blobless clone; also carries the `stm` remote
RENESAS = CACHE_DIR / "rzg_openocd"
SCRATCH = CACHE_DIR / "scratch"  # writable upstream worktree for re-porting/merging
PR = CACHE_DIR / "pr"  # worktree of this repo where the PR content is built
REPORTS = CACHE_DIR / "reports"

STM_URL = "https://github.com/STMicroelectronics/OpenOCD.git"
RENESAS_URL = "https://github.com/renesas-rz/rzg_openocd.git"

# Every option the agent may pass to git is listed here (full-match regexes).
# Anything starting with "-" that is not listed is rejected, so option
# abbreviations (--open-files-in-p=...) and write/exec options cannot slip through.
LOG_FLAGS = [
    r"-\d+", r"-n", r"--max-count=\d+", r"--oneline", r"--format=.*", r"--pretty=.*",
    r"--date=[\w:-]+", r"--no-merges", r"--merges", r"--reverse", r"--stat",
    r"--shortstat", r"--numstat", r"--name-only", r"--name-status", r"--summary",
    r"-p", r"--patch", r"--no-patch", r"-s", r"--cherry-pick", r"--cherry-mark",
    r"--right-only", r"--left-only", r"--cherry", r"--first-parent", r"--all",
    r"--follow", r"--grep=.*", r"-i", r"--regexp-ignore-case", r"--fixed-strings",
    r"--all-match", r"--since=.*", r"--until=.*", r"--author=.*", r"--abbrev(=\d+)?",
    r"--no-abbrev", r"--abbrev-commit", r"--no-color", r"--diff-filter=[A-Za-z]+",
    r"--no-renames", r"--decorate", r"--graph", r"-[SG].+", r"-w", r"-b",
    r"--ancestry-path", r"--left-right", r"--count", r"--",
]
DIFF_FLAGS = LOG_FLAGS + [
    r"--cached", r"--staged", r"--minimal", r"--patience", r"--histogram", r"-U\d+",
    r"--unified=\d+", r"--check", r"--exit-code", r"-M\d*%?", r"--find-renames(=\d+%?)?",
]
READ_GIT = {
    "log": LOG_FLAGS,
    "show": LOG_FLAGS,
    "diff": DIFF_FLAGS,
    "rev-list": LOG_FLAGS,
    "shortlog": LOG_FLAGS + [r"-e"],
    "grep": [
        r"-n", r"-i", r"-w", r"-e", r"-E", r"-F", r"-P", r"-l", r"-L", r"-c", r"-h",
        r"-H", r"-I", r"-v", r"-[ABC]\d+", r"--line-number", r"--count",
        r"--files-with-matches", r"--fixed-strings", r"--ignore-case", r"--no-color",
        r"--cached", r"--",
    ],
    "rev-parse": [r"--verify", r"-q", r"--short(=\d+)?", r"--abbrev-ref",
                  r"--symbolic-full-name", r"--"],
    "merge-base": [r"--is-ancestor", r"--fork-point", r"-a", r"--all", r"--octopus"],
    "cherry": [r"-v"],
    "ls-tree": [r"-r", r"-l", r"-t", r"-d", r"--name-only", r"--full-tree",
                r"--abbrev(=\d+)?", r"--"],
    "ls-files": [r"-s", r"--stage", r"-m", r"-d", r"--"],
    "cat-file": [r"-e", r"-t", r"-p", r"-s"],
    "describe": [r"--tags", r"--abbrev=\d+", r"--always", r"--match=.*", r"--contains",
                 r"--exact-match", r"--long"],
    "name-rev": [r"--name-only", r"--tags", r"--refs=.*"],
    "status": [r"-s", r"--short", r"--porcelain(=v?\d)?", r"-b", r"--branch",
               r"--untracked-files=(no|normal|all)"],
    "branch": [r"--list", r"-r", r"-a", r"-v", r"-vv", r"--contains=.*", r"--merged",
               r"--no-merged", r"--sort=.*"],
    "tag": [r"--list", r"--contains=.*", r"--sort=.*"],
}
# Subcommands that modify the (scratch) worktree. No -F/-t/-o/--output*/--unsafe-paths/
# --signature-file: they can read or write arbitrary files.
WRITE_GIT = {
    **READ_GIT,
    "am": [r"-3", r"--3way", r"--continue", r"--abort", r"--skip", r"-q", r"--quiet",
           r"--no-gpg-sign"],
    "apply": [r"--check", r"-3", r"--3way", r"--index", r"-R", r"--reverse", r"--stat",
              r"--numstat", r"--summary", r"--include=.*"],
    "merge": [r"--no-commit", r"--no-ff", r"--ff-only", r"--abort", r"--squash",
              r"--no-edit", r"-m", r"-X(ours|theirs)", r"--strategy-option=(ours|theirs)",
              r"--allow-unrelated-histories"],
    "checkout": [r"-b", r"--detach", r"--ours", r"--theirs", r"-q", r"--quiet", r"--"],
    "switch": [r"-c", r"--detach", r"-q", r"--quiet"],
    "commit": [r"-a", r"--all", r"-m", r"--message=.*", r"--amend", r"--no-edit",
               r"--allow-empty", r"-q", r"--no-verify", r"--no-gpg-sign"],
    "add": [r"-A", r"--all", r"-u", r"-N", r"--"],
    "rm": [r"--cached", r"-r", r"-q", r"--"],
    "restore": [r"--staged", r"-S", r"--worktree", r"-W", r"--source=.*", r"--ours",
                r"--theirs", r"--"],
    "reset": [r"--soft", r"--mixed", r"--hard", r"-q", r"--"],
    "cherry-pick": [r"-x", r"-n", r"--no-commit", r"--continue", r"--abort", r"--skip",
                    r"--allow-empty", r"--keep-redundant-commits",
                    r"-X(ours|theirs)", r"--strategy-option=(ours|theirs)"],
    "format-patch": [r"-N", r"--no-numbered", r"-\d+", r"--stdout", r"--no-signature",
                     r"--subject-prefix=.*", r"--start-number=\d+", r"--zero-commit",
                     r"--no-stat", r"-k", r"--keep-subject"],
}
# Branch/tag creation (positional args without --list) is allowed only in scratch.
LISTING = {"branch": "--list", "tag": "--list"}
SECRET_VARS = ("OPENROUTER_API_KEY", "GITHUB_TOKEN")
MAX_OUT = 12000


def trunc(s, n=MAX_OUT):
    return (
        s
        if len(s) <= n
        else s[: n // 2] + f"\n...[{len(s) - n} chars cut]...\n" + s[-n // 2 :]
    )


def sandbox_env():
    """Environment for every process the agent can trigger: no secrets, no user/system
    git config, no hooks."""
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(CACHE_DIR),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
    }


def run(cmd, cwd, timeout=300):
    r = subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
        env=sandbox_env(),
    )
    return r.returncode, (r.stdout + r.stderr)


def redact(text):
    for var in SECRET_VARS:
        value = os.environ.get(var)
        if value:
            text = text.replace(value, "[REDACTED]")
    return text


def has_secret(text):
    return any(os.environ.get(v) and os.environ[v] in text for v in SECRET_VARS)


def check_positional(arg):
    """Revisions and paths: no parent traversal; absolute paths only inside the repo."""
    if ".." in arg.replace("\\", "/").split("/"):
        return f"'..' path components are not allowed: {arg}"
    if arg.startswith("/") and ROOT.resolve() not in (Path(arg).resolve(), *Path(arg).resolve().parents):
        return f"path outside the repository: {arg}"
    return None


def validate_git_args(argv, flags):
    """Return an error string, or None if every argument is acceptable."""
    for a in argv[1:]:
        if a.startswith("-"):
            if not any(re.fullmatch(f, a) for f in flags):
                return f"option not allowed for git {argv[0]}: {a}"
        elif (err := check_positional(a)) is not None:
            return err
    return None


# ---------------------------------------------------------------- environment


def prepare():
    """Fetch everything read-only and create the worktrees. Returns a briefing."""
    snap.sync_upstream()
    if "stm" not in snap.git("remote", check=False).stdout.split():
        snap.git("remote", "add", "stm", STM_URL)
        snap.git("config", "remote.stm.partialclonefilter", "blob:none")
        snap.git("config", "remote.stm.promisor", "true")
    snap.git(
        "fetch", "-q", "--filter=blob:none", "stm", "+refs/heads/*:refs/remotes/stm/*"
    )
    if (RENESAS / ".git").is_dir():
        subprocess.run(["git", "pull", "-q", "--ff-only"], cwd=RENESAS, check=True)
    else:
        subprocess.run(
            ["git", "clone", "-q", "--filter=blob:none", RENESAS_URL, str(RENESAS)],
            check=True,
        )

    stamp = datetime.date.today().strftime("%Y%m%d")
    branch = f"vendor-watch/{stamp}"
    for wt, repo in ((SCRATCH, UPSTREAM), (PR, ROOT)):
        if wt.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt)],
                cwd=repo,
                check=False,
                capture_output=True,
            )
            shutil.rmtree(wt, ignore_errors=True)
    subprocess.run(["git", "worktree", "prune"], cwd=ROOT, check=False)
    snap.git("worktree", "prune")
    snap.git(
        "worktree", "add", "-q", "--detach", str(SCRATCH), snap.resolve("origin/master")
    )
    subprocess.run(
        ["git", "worktree", "add", "-q", "-B", branch, str(PR), "HEAD"],
        cwd=ROOT,
        check=True,
    )
    for d in (SCRATCH,):
        snap.git("config", "user.email", "vendor-watch@localhost", cwd=d)
        snap.git("config", "user.name", "vendor-watch", cwd=d)

    sha_head = snap.resolve("origin/master")
    stm = snap.git("branch", "-r", "--list", "stm/openocd-cubeide-*").stdout.split()
    stm.sort(key=lambda b: [int(x) for x in re.findall(r"\d+", b)])
    pin = snap.current_pin()
    return branch, "\n".join(
        [
            f"upstream: {snap.upstream_url()}",
            f"upstream HEAD: {snap.short(sha_head)} (full: {sha_head})",
            f"current pin: {pin or 'none (edge follows source-branch)'}",
            f"STM branches (newest last): {', '.join(stm[-4:])}",
            f"Renesas clone: {RENESAS_URL} (HEAD {run(['git', 'log', '-1', '--format=%h %ad %s', '--date=short'], RENESAS)[1].strip()})",
            "Repos: 'upstream' is a cache clone with remote refs origin/* and stm/*; "
            "'scratch' is a writable detached worktree at upstream HEAD.",
            f"PR branch to be created: {branch}",
        ]
    )


def safe_rel(base, rel):
    p = (base / rel).resolve()
    if base.resolve() not in (p, *p.parents):
        raise ValueError(f"path escapes {base.name}: {rel}")
    return p


# ---------------------------------------------------------------------- tools


def tool_git(repo, args):
    dirs = {
        "upstream": (UPSTREAM, READ_GIT),
        "renesas": (RENESAS, READ_GIT),
        "scratch": (SCRATCH, WRITE_GIT),
        "snap": (PR, READ_GIT),
    }
    if repo not in dirs:
        return f"unknown repo {repo!r}; use one of {sorted(dirs)}"
    cwd, allowed = dirs[repo]
    argv = shlex.split(args)
    if not argv or argv[0] not in allowed:
        return f"git subcommand not allowed in {repo}: {argv[:1]}; allowed: {sorted(allowed)}"
    if (err := validate_git_args(argv, allowed[argv[0]])) is not None:
        return err
    listing = LISTING.get(argv[0])
    if listing and repo != "scratch" and listing not in argv:
        return f"git {argv[0]} without {listing} (creating refs) is only allowed in scratch"
    code, out = run(["git", "--no-pager", *argv], cwd)
    return trunc(redact(f"[exit {code}]\n{out}"))


def tool_read_file(area, path, start=1, end=400):
    base = {"scratch": SCRATCH, "renesas": RENESAS, "pr": PR}.get(area)
    if base is None:
        return "area must be scratch, renesas or pr"
    p = safe_rel(base, path)
    if not p.is_file():
        return f"not a file: {path}"
    lines = p.read_text(errors="replace").splitlines()
    chunk = lines[max(start - 1, 0) : end]
    return trunc(
        "\n".join(f"{i}: {l}" for i, l in enumerate(chunk, max(start, 1)))
        + f"\n[{len(lines)} lines total]"
    )


def tool_list_files(area, path="."):
    base = {"scratch": SCRATCH, "renesas": RENESAS, "pr": PR}.get(area)
    if base is None:
        return "area must be scratch, renesas or pr"
    p = safe_rel(base, path)
    if not p.is_dir():
        return f"not a directory: {path}"
    return trunc(
        "\n".join(
            sorted(
                f"{c.name}{'/' if c.is_dir() else ''}"
                for c in p.iterdir()
                if c.name != ".git"
            )
        )
    )


def writable_path(path):
    """Resolve `path` inside the PR worktree; return it only if it is README.md or
    under patches/ after normalisation (no ../ tricks, no symlinks)."""
    p = safe_rel(PR, path)
    rel = p.relative_to(PR.resolve()).as_posix()
    if rel != "README.md" and not rel.startswith("patches/"):
        raise ValueError("writes are limited to README.md and patches/**")
    if (PR / rel).is_symlink():
        raise ValueError("refusing to touch a symlink")
    return p


def tool_write_file(path, content, area="pr"):
    if area == "scratch":
        p = safe_rel(SCRATCH, path)
        rel = p.relative_to(SCRATCH.resolve())
        if ".git" in rel.parts or any(
            (SCRATCH.joinpath(*rel.parts[:i])).is_symlink() for i in range(1, len(rel.parts) + 1)
        ):
            raise ValueError("refusing to write into .git or through a symlink")
    elif area == "pr":
        p = writable_path(path)
    else:
        return "area must be pr or scratch"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return f"wrote {area}:{path} ({len(content)} bytes)"


def tool_apply_patch(patch, three_way=True):
    """git am a patch file from the PR worktree's patches/ onto the scratch branch."""
    p = writable_path(patch)
    if p.suffix != ".patch" or not p.is_file():
        return "patch must be an existing patches/<vendor>/*.patch file"
    argv = ["git", "am", *(["--3way"] if three_way else []), "-q", str(p)]
    code, out = run(argv, SCRATCH)
    return trunc(
        f"[exit {code}]\n{out}"
        + ("\nconflict: edit files with write_file(area='scratch'), `git add`, "
           "`git am --continue` (or `git am --abort`)" if code else "")
    )


def tool_delete_file(path):
    p = writable_path(path)
    if not p.is_file():
        return f"not a file: {path}"
    p.unlink()
    return f"deleted {path}"


def tool_export_series(vendor, revision_range):
    """Replace patches/<vendor>/ with `git format-patch` of a range from scratch."""
    if vendor not in snap.VENDORS:
        return f"vendor must be one of {snap.VENDORS}"
    revs = shlex.split(revision_range)
    if any(a.startswith("-") for a in revs):
        return "options are not allowed in revision_range"
    if any((err := check_positional(a)) for a in revs):
        return err
    tmp = CACHE_DIR / "export"
    shutil.rmtree(tmp, ignore_errors=True)
    code, out = run(
        ["git", "format-patch", "-N", "--no-signature", "-o", str(tmp), *revs],
        SCRATCH,
    )
    files = sorted(tmp.glob("*.patch")) if code == 0 else []
    if code != 0 or not files:
        return f"[exit {code}] no patches exported\n{out}"
    dest = PR / "patches" / vendor
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    for f in files:
        shutil.copy(f, dest / f.name)
    shutil.rmtree(tmp, ignore_errors=True)
    return f"exported {len(files)} patches to patches/{vendor}/:\n" + "\n".join(
        f.name for f in files
    )


def tool_check_series():
    """Apply patches/ of the PR worktree on upstream HEAD, via the existing helper."""
    results = snap_check_in(PR)
    return "\n".join(f"{s:<9} {p}" for p, s in results)


def snap_check_in(tree):
    """Apply tree's patch series in a throwaway worktree of the upstream cache."""
    out = []
    wt = CACHE_DIR / "check"
    shutil.rmtree(wt, ignore_errors=True)
    snap.git("worktree", "prune")
    snap.git(
        "worktree", "add", "-q", "--detach", str(wt), snap.resolve("origin/master")
    )
    try:
        for v in snap.VENDORS:
            for p in sorted((tree / "patches" / v).glob("*.patch")):
                patch = snap.Patch.parse(p)
                patch.path = p
                out.append((f"patches/{v}/{p.name}", snap.classify(wt, patch)))
    finally:
        snap.git("worktree", "remove", "--force", str(wt), check=False)
    return out


def tool_build_check():
    """Slow: configure + build scratch, run --version."""
    steps = [
        ["./bootstrap"],
        [
            "./configure",
            "--enable-internal-jimtcl",
            "--enable-stlink",
            "--disable-werror",
        ],
        ["make", f"-j{os.cpu_count() or 2}"],
    ]
    for s in steps:
        code, out = run(s, SCRATCH, timeout=3000)
        if code != 0:
            errs = "\n".join(l for l in out.splitlines() if "error" in l or "***" in l)
            return trunc(f"FAILED: {' '.join(s)} (exit {code})\n{errs or out[-3000:]}")
    code, out = run(["./src/openocd", "--version"], SCRATCH)
    drv = run(
        ["sh", "-c", "strings src/openocd | grep -c -E 'stm32h5x|stldr'"], SCRATCH
    )[1].strip()
    return f"build OK\n{out}\nstm32h5x/stldr strings: {drv}"


def tool_set_pin(sha):
    if (
        not re.fullmatch(r"[0-9a-f]{40}", sha)
        or snap.git("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode != 0
    ):
        return "sha must be a full 40-char commit hash existing upstream"
    f = PR / "snap" / "snapcraft.yaml"
    text = f.read_text()
    if not re.search(r"^\s*source-commit:", text, re.M):
        return "snapcraft.yaml has no source-commit (edge follows source-branch); nothing to pin"
    f.write_text(re.sub(r"^(\s*source-commit:).*$", rf"\g<1> {sha}", text, flags=re.M))
    return f"source-commit set to {sha}"


FINAL = {}
NOTES = []  # agent commentary, used for the report if the run does not finish


def tool_finish(report, create_pr, pr_title=""):
    FINAL.update(report=report, create_pr=create_pr, pr_title=pr_title)
    return "ok"


def fn(name, desc, props, required):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }


S = {"type": "string"}
TOOLS = {
    "git": (
        tool_git,
        fn(
            "git",
            "Run an allowlisted git subcommand (no shell). repo: upstream|renesas (read-only), "
            "scratch (writable upstream worktree: am, merge, checkout, commit, format-patch...), "
            "snap (read-only view of this repo's PR worktree).",
            {
                "repo": S,
                "args": {
                    "type": "string",
                    "description": "e.g. 'log --oneline -20 -- src/flash/nor'",
                },
            },
            ["repo", "args"],
        ),
    ),
    "read_file": (
        tool_read_file,
        fn(
            "read_file",
            "Read a text file with line numbers. area: scratch|renesas|pr.",
            {
                "area": S,
                "path": S,
                "start": {"type": "integer"},
                "end": {"type": "integer"},
            },
            ["area", "path"],
        ),
    ),
    "list_files": (
        tool_list_files,
        fn(
            "list_files",
            "List a directory. area: scratch|renesas|pr.",
            {"area": S, "path": S},
            ["area"],
        ),
    ),
    "write_file": (
        tool_write_file,
        fn(
            "write_file",
            "Write a whole file. area=pr (default): PR worktree, only README.md and patches/** "
            "(patches/patches.yaml, README.md). area=scratch: the upstream scratch worktree, "
            "used to resolve conflicts and re-port patches (never published; then git add/commit).",
            {"path": S, "content": S, "area": {"type": "string", "enum": ["pr", "scratch"]}},
            ["path", "content"],
        ),
    ),
    "apply_patch": (
        tool_apply_patch,
        fn(
            "apply_patch",
            "git am --3way one current patch file (e.g. patches/stm/0001-....patch from the PR "
            "worktree) onto the scratch branch. scratch cannot otherwise see those files. "
            "On conflict resolve with write_file(area=scratch), git add, git am --continue.",
            {"patch": S, "three_way": {"type": "boolean"}},
            ["patch"],
        ),
    ),
    "delete_file": (
        tool_delete_file,
        fn(
            "delete_file",
            "Delete a file in the PR worktree (README.md, patches/** only).",
            {"path": S},
            ["path"],
        ),
    ),
    "export_series": (
        tool_export_series,
        fn(
            "export_series",
            "Replace patches/<vendor>/ in the PR worktree with git format-patch -N "
            "output of a revision range in scratch (e.g. 'NEWPIN..HEAD' or 'abc123..def456'). "
            "Run once per vendor.",
            {"vendor": S, "revision_range": S},
            ["vendor", "revision_range"],
        ),
    ),
    "check_series": (
        tool_check_series,
        fn(
            "check_series",
            "Apply the PR worktree's patches/ series onto upstream HEAD and report "
            "OK/UPSTREAM/PARTIAL/FAIL per patch. Call after export_series.",
            {},
            [],
        ),
    ),
    "build_check": (
        tool_build_check,
        fn(
            "build_check",
            "Slow (minutes). Bootstrap/configure/make the scratch tree and smoke test. "
            "Only meaningful when scratch holds the final patched tree.",
            {},
            [],
        ),
    ),
    "set_pin": (
        tool_set_pin,
        fn(
            "set_pin",
            "Set source-commit in snap/snapcraft.yaml of the PR worktree (only if the repo "
            "already pins; never invent a hash).",
            {"sha": S},
            ["sha"],
        ),
    ),
    "finish": (
        tool_finish,
        fn(
            "finish",
            "End the run. report: short markdown summary (old/new pin, per-patch status, "
            "vendor commits imported or skipped, build result, open questions for the reviewer). "
            "create_pr: true only if patches/ or related files changed and are verified.",
            {"report": S, "create_pr": {"type": "boolean"}, "pr_title": S},
            ["report", "create_pr"],
        ),
    ),
}


# ----------------------------------------------------------------- agent loop

SYSTEM = """You are a maintenance agent for the openocd-snap repository. Your job: detect new \
work in the vendor forks (STMicroelectronics OpenOCD branches, Renesas rzg_openocd patch series) \
and patches that no longer apply to upstream OpenOCD, and refresh patches/ accordingly so a human \
can review a pull request.

Environment differences from the runbook below: you have no shell. Use the provided tools only. \
The runbook's 'tmp/' scratch dir is the 'scratch' worktree (upstream HEAD, detached). \
Work there like this: apply our current patches with apply_patch (it can read the PR \
worktree's patches/); import vendor commits with git cherry-pick or merge from the stm/* \
refs; resolve conflicts or re-port by editing whole files with write_file(area=scratch), then \
git add and git commit / git am --continue. Then export_series to the PR worktree. \
Your results are written to the PR worktree with export_series, \
write_file (patches/patches.yaml, README.md) and set_pin. Do not commit or push: the harness does \
that after you call finish. Skip runbook steps 7 (snapcraft pack) and 'ask only if not \
discoverable' questions: decide, and record doubts in the report. If nothing relevant is new and \
every patch is OK, call finish with create_pr=false. Be economical: prefer targeted git queries \
over reading large outputs. Never invent hashes. Verify with check_series (and build_check when \
patch content changed) before finishing with create_pr=true. If you cannot finish (blocked, out \
of budget), call finish with create_pr=false and explain what is left; do not run out silently. \
You have a budget of {max_steps} steps; at step {warn_at} you will be reminded.

=== RUNBOOK (AGENTS.md) ===
"""


def agent(client, model, briefing, max_steps):
    messages = [
        {
            "role": "system",
            "content": SYSTEM.replace("{max_steps}", str(max_steps)).replace(
                "{warn_at}", str(max_steps - 10)
            )
            + (ROOT / "AGENTS.md").read_text(),
        },
        {
            "role": "user",
            "content": "Run the vendor watch now.\n\n"
            + briefing
            + "\n\nCurrent patches/patches.yaml:\n"
            + (ROOT / "patches/patches.yaml").read_text(),
        },
    ]
    schemas = [t[1] for t in TOOLS.values()]
    for step in range(1, max_steps + 1):
        res = client.chat.send(
            model=model, messages=messages, tools=schemas, temperature=0
        )
        msg = res.choices[0].message
        calls = msg.tool_calls or []
        entry = {"role": "assistant", "content": msg.content or ""}
        if calls:
            entry["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {
                        "name": c.function.name,
                        "arguments": c.function.arguments,
                    },
                }
                for c in calls
            ]
        messages.append(entry)
        if msg.content:
            print(f"\n[{step}] {msg.content.strip()}")
            NOTES.append(msg.content.strip())
        if not calls:
            messages.append(
                {"role": "user", "content": "Continue using tools, or call finish."}
            )
            continue
        for c in calls:
            name = c.function.name
            try:
                kwargs = json.loads(c.function.arguments or "{}")
                out = (
                    TOOLS[name][0](**kwargs)
                    if name in TOOLS
                    else f"unknown tool {name}"
                )
            except Exception as e:  # report tool errors to the model, do not crash
                out = f"error: {type(e).__name__}: {e}"
            print(f"[{step}] {name}({c.function.arguments[:150]}) -> {out[:200]!r}")
            messages.append({"role": "tool", "tool_call_id": c.id, "content": out})
        if FINAL:
            return True
        if step == max_steps - 10:
            messages.append({
                "role": "user",
                "content": "Only 10 steps left. Wrap up: verify what you have and call "
                "finish (create_pr=false with a clear explanation if it is not ready).",
            })
    return False


# ------------------------------------------------------------------ PR output


def origin_slug():
    url = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
    return m.group(1) if m else snap.die(f"origin is not a GitHub remote: {url}")


def push_env():
    """Credentials are injected only for the push (never persisted in .git/config)."""
    env = dict(os.environ)
    token = os.environ.get("GITHUB_TOKEN")
    url = subprocess.run(
        ["git", "remote", "get-url", "origin"], cwd=ROOT, text=True, capture_output=True
    ).stdout.strip()
    if token and url.startswith("https://github.com/"):
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
            GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}",
        )
    return env


def open_pr(workdir, branch, title, body):
    token = os.environ.get("GITHUB_TOKEN") or snap.die(
        "GITHUB_TOKEN is required to open a PR"
    )
    slug = origin_slug()
    subprocess.run(
        ["git", "push", "-u", "origin", branch], cwd=workdir, check=True, env=push_env()
    )
    base = subprocess.run(
        ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        cwd=ROOT,
        text=True,
        capture_output=True,
    ).stdout.strip()
    base = base.removeprefix("origin/") or "main"
    req = urllib.request.Request(
        f"https://api.github.com/repos/{slug}/pulls",
        method="POST",
        data=json.dumps(
            {"title": title, "head": branch, "base": base, "body": body, "draft": True}
        ).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)["html_url"]


ALLOWED_CHANGES = re.compile(r"^(README\.md|snap/snapcraft\.yaml|patches/.+)$")
BRANCH_RE = re.compile(r"^vendor-watch/\d{8}$")
RESULT = CACHE_DIR / "result"  # hand-off bundle: changes.diff + meta.json


def git_in(cwd, *args, check=True):
    return subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=check
    )


def stage_allowed(cwd):
    """Stage only the paths the agent may change; refuse anything else or any secret."""
    git_in(cwd, "add", "--", "patches", "README.md", "snap/snapcraft.yaml")
    names = git_in(cwd, "diff", "--cached", "--name-only", "-z").stdout.split("\0")
    bad = [n for n in names if n and not ALLOWED_CHANGES.match(n)]
    modes = git_in(cwd, "diff", "--cached", "--raw", "-z").stdout
    if bad or re.search(r":\d+ (120000|160000) ", modes):
        snap.die(f"unexpected changes staged: {bad or 'symlink/submodule'}")
    if has_secret(git_in(cwd, "diff", "--cached").stdout):
        snap.die("a secret value appears in the staged changes; aborting")
    return [n for n in names if n]


def commit(cwd, title):
    git_in(
        cwd,
        "-c",
        "user.name=vendor-watch",
        "-c",
        "user.email=vendor-watch@localhost",
        "commit",
        "-q",
        "-m",
        f"{title}\n\nGenerated by scripts/vendor_watch.py "
        f"({os.environ.get('OPENROUTER_MODEL', DEFAULT_MODEL)}).\n\n"
        "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>",
    )


def pr_body(report):
    return (
        report + "\n\n---\n_Generated by `scripts/vendor_watch.py`. Review every patch "
        "before merging; nothing was built into a snap._"
    )


def clean_title(title):
    return redact(" ".join(title.split()))[:100] or "Refresh vendor patches"


def write_report(report, path=None):
    """Print the report and save it (default: .cache/reports/<timestamp>.md)."""
    report = redact(report)
    path = Path(path) if path else REPORTS / f"{datetime.datetime.now():%Y%m%d-%H%M%S}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report)
    print(f"\n=== REPORT ({path}) ===\n{report}")
    return report


def finalize(branch, open_now, report_path=None):
    report = write_report(FINAL["report"], report_path)
    if not FINAL["create_pr"] or not stage_allowed(PR):
        print("\nNo changes to propose.")
        return 0
    title = clean_title(FINAL["pr_title"])
    shutil.rmtree(RESULT, ignore_errors=True)
    RESULT.mkdir(parents=True)
    (RESULT / "changes.diff").write_text(git_in(PR, "diff", "--cached", "--binary").stdout)
    (RESULT / "meta.json").write_text(
        json.dumps({"branch": branch, "title": title, "body": pr_body(report)})
    )
    print(f"\nwrote {RESULT.relative_to(ROOT)}/ (changes.diff, meta.json)")
    commit(PR, title)
    print(f"committed on branch {branch} (worktree {PR.relative_to(ROOT)})")
    if open_now:
        print("PR:", open_pr(PR, branch, title, pr_body(report)))
    else:
        print("not pushing (--open-pr pushes; CI uses --publish from a separate job)")
    return 0


def publish(bundle):
    """Apply an agent-produced bundle to this checkout, re-validate it, then push and
    open a draft PR. Runs without any LLM or untrusted code."""
    bundle = Path(bundle)
    meta = json.loads((bundle / "meta.json").read_text())
    if not BRANCH_RE.match(meta["branch"]):
        snap.die(f"bad branch name in bundle: {meta['branch']!r}")
    git_in(ROOT, "checkout", "-q", "-B", meta["branch"])
    git_in(ROOT, "apply", "--index", "--binary", str(bundle / "changes.diff"))
    if not stage_allowed(ROOT):
        snap.die("bundle contains no changes")
    title = clean_title(meta["title"])
    commit(ROOT, title)
    print("PR:", open_pr(ROOT, meta["branch"], title, redact(meta["body"])))
    return 0


DEFAULT_MODEL = "anthropic/claude-opus-5.5"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--open-pr", action="store_true", help="push the branch and open a draft PR"
    )
    ap.add_argument("--max-steps", type=int, default=80)
    ap.add_argument(
        "--report",
        metavar="PATH",
        help="where to save the markdown report (default: .cache/reports/<timestamp>.md)",
    )
    ap.add_argument(
        "--publish",
        metavar="DIR",
        help="no agent: apply a result bundle (changes.diff, meta.json) to this "
        "checkout, validate it, push and open a draft PR (used by CI's second job)",
    )
    args = ap.parse_args()
    if args.publish:
        sys.exit(publish(args.publish))
    from openrouter import OpenRouter

    key = os.environ.get("OPENROUTER_API_KEY") or snap.die(
        "OPENROUTER_API_KEY is not set"
    )
    model = os.environ.get("OPENROUTER_MODEL", DEFAULT_MODEL)
    branch, briefing = prepare()
    print(briefing, f"\nmodel: {model}", sep="\n")
    with OpenRouter(api_key=key) as client:
        done = agent(client, model, briefing, args.max_steps)
    if not done:
        write_report(
            f"# Vendor watch: INCOMPLETE\n\nThe agent did not call `finish` within "
            f"{args.max_steps} steps. Nothing was proposed.\n\nLast notes from the agent:\n\n"
            + "\n\n".join(NOTES[-5:]),
            args.report,
        )
        snap.die(
            f"agent did not finish within {args.max_steps} steps; "
            f"inspect {PR.relative_to(ROOT)} and {SCRATCH.relative_to(ROOT)}",
            1,
        )
    sys.exit(finalize(branch, args.open_pr, args.report))


if __name__ == "__main__":
    main()
