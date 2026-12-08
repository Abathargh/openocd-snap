#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Track upstream OpenOCD against the vendor patch series in patches/.

  status                show pin, distance from upstream HEAD, upstream changes in patched files
  check [REF]           apply the series to REF (default origin/master); report each patch
  pin REF [--stable]    check REF, then set source-commit (and grade: stable)
  flows [--update]      compare boards/ flash flows with their ArduinoCore-zephyr originals

Patch states reported by `check`:
  OK        applies cleanly
  UPSTREAM  already in upstream (reverse-applies): should be removed
  PARTIAL   some files already upstream, the rest conflict: re-port
  FAIL      conflicts: re-port by hand (see AGENTS.md)
A hint is added when upstream history contains a commit with the patch's subject.
"""

import argparse
import inspect
import re
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
YAML = ROOT / "snap" / "snapcraft.yaml"
CACHE = ROOT / ".cache" / "upstream"
VENDORS = ("stm", "renesas")  # application order
FLOWS_REPO = "https://raw.githubusercontent.com/arduino/ArduinoCore-zephyr"
VARIANT = "variants/arduino_ventuno_q_stm32h5f5xx"
# boards/ copy -> verbatim upstream file (the flows the Arduino tooling uses)
FLOWS = {
    "boards/arduino_ventuno_q_flash_bootloader.cfg": f"{VARIANT}/flash_bootloader.cfg",
    "boards/arduino_ventuno_q_flash_sketch.cfg": f"{VARIANT}/flash_sketch.cfg",
}


def git(*args, cwd=CACHE, check=True):
    return subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=check
    )


def die(msg, code=2):
    print(msg, file=sys.stderr)
    sys.exit(code)


def upstream_url():
    m = re.search(
        r"^\s*source:\s*(https://\S*openocd\S*\.git)\s*$",
        YAML.read_text(),
        re.MULTILINE,
    )
    return m.group(1) if m else die(f"cannot find upstream url in {YAML}")


def current_pin():
    m = re.search(
        r"^\s*source-commit:\s*([0-9a-f]{40})", YAML.read_text(), re.MULTILINE
    )
    return m.group(1) if m else None


def sync_upstream():
    """Create or refresh the blobless upstream clone in .cache/upstream."""
    if (CACHE / ".git").is_dir():
        git(
            "fetch",
            "-q",
            "--tags",
            "--force",
            "origin",
            "+refs/heads/master:refs/remotes/origin/master",
        )
    else:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "git",
                "clone",
                "-q",
                "--filter=blob:none",
                "--no-checkout",
                upstream_url(),
                str(CACHE),
            ],
            check=True,
        )


def resolve(ref):
    r = git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
    return r.stdout.strip() if r.returncode == 0 else die(f"unknown ref: {ref}")


def short(sha):
    return git("log", "-1", "--format=%h %ad %s", "--date=short", sha).stdout.strip()


def series():
    return [p for v in VENDORS for p in sorted((ROOT / "patches" / v).glob("*.patch"))]


@dataclass
class Patch:
    path: Path
    subject: str = ""
    files: list = field(default_factory=list)

    @classmethod
    def parse(cls, path):
        text = path.read_text(errors="replace")
        m = re.search(
            r"^Subject: (?:\[PATCH[^\]]*\]\s*)?(.*?)\n(?=\S)",
            text,
            re.MULTILINE | re.DOTALL,
        )
        subject = " ".join(m.group(1).split()) if m else path.stem
        files = list(
            dict.fromkeys(re.findall(r"^diff --git a/(\S+) b/", text, re.MULTILINE))
        )
        return cls(path, subject, files)

    @property
    def name(self):
        return str(self.path.relative_to(ROOT))


def upstream_subject_hit(patch, pin, ref):
    """Short sha of an upstream commit (pin..ref) with the same subject, if any."""
    if not pin:
        return None
    r = git(
        "log",
        "--format=%h",
        "--fixed-strings",
        f"--grep={patch.subject}",
        "-1",
        f"{pin}..{ref}",
        check=False,
    )
    return r.stdout.strip() or None


def classify(wt, patch):
    """Apply patch in worktree wt; return OK, UPSTREAM, PARTIAL or FAIL.

    A successful patch stays applied, so later patches in the series are tested
    on top of it, as in the real build.
    """
    before = git("rev-parse", "HEAD", cwd=wt).stdout
    am = git(
        "-c",
        "user.name=check",
        "-c",
        "user.email=check@localhost",
        "am",
        "--3way",
        "-q",
        str(patch.path),
        cwd=wt,
        check=False,
    )
    if am.returncode == 0:
        # "No changes -- Patch already applied": am succeeds without creating a commit
        return "UPSTREAM" if git("rev-parse", "HEAD", cwd=wt).stdout == before else "OK"
    git("am", "--abort", cwd=wt, check=False)
    # the 3-way apply left nothing behind; test what is already in the tree
    done = [
        f
        for f in patch.files
        if git(
            "apply",
            "--reverse",
            "--check",
            f"--include={f}",
            str(patch.path),
            cwd=wt,
            check=False,
        ).returncode
        == 0
    ]
    if len(done) == len(patch.files):
        return "UPSTREAM"
    return "PARTIAL" if done else "FAIL"


def run_check(ref):
    """Shared by `check` and `pin`: apply the series to REF, print the per-patch
    result and return a list of (Patch, state, upstream_commit_hint)."""
    sync_upstream()
    sha = resolve(ref)
    pin = current_pin()
    print(f"base: {short(sha)}")
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        wt = Path(tmp) / "wt"
        git("worktree", "add", "-q", "--detach", str(wt), sha)
        try:
            for p in map(Patch.parse, series()):
                state = classify(wt, p)
                hint = (
                    upstream_subject_hit(p, pin, sha) if state != "OK" or pin else None
                )
                results.append((p, state, hint))
        finally:
            git("worktree", "remove", "--force", str(wt), check=False)
            git("worktree", "prune", check=False)
    notes = {
        "UPSTREAM": "already upstream: remove it",
        "PARTIAL": "partly upstream: re-port",
        "FAIL": "conflicts: re-port, or drop if superseded",
    }
    for p, state, hint in results:
        line = f"{state:<9} {p.name}"
        if state in notes:
            line += f"  ({notes[state]})"
        if hint and state != "UPSTREAM":
            line += f"  [upstream commit {hint} has the same subject]"
        print(line)
    return results


def report_upstreamed(results):
    upstreamed = [p for p, state, _ in results if state == "UPSTREAM"]
    if upstreamed:
        print(
            "\nThese patches are already in upstream; remove them from patches/ "
            "(and patches/patches.yaml):"
        )
        for p in upstreamed:
            print(f"  {p.name}")
    return upstreamed


def cmd_status(_):
    """`status`: read-only summary of where the snap stands against upstream.

    Prints upstream HEAD, the last release tag, the pinned commit (if any), how
    many commits the pin is behind, and which files our patches touch that changed
    upstream since the pin (the patches most likely to break on a bump).
    """
    sync_upstream()
    pin, head = current_pin(), resolve("origin/master")
    tag = git(
        "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", head
    ).stdout.strip()
    print(f"upstream: {upstream_url()}")
    print(f"head:     {short(head)}")
    print(f"last tag: {tag}")
    if not pin:
        print("base:     source-branch (follows HEAD)")
        return 0
    print(f"base:     {short(pin)} (pinned)")
    print(
        f"behind:   {git('rev-list', '--count', f'{pin}..{head}').stdout.strip()} commits"
    )
    touched = {f for p in map(Patch.parse, series()) for f in p.files}
    changed = git("diff", "--name-only", pin, head).stdout.split()
    hit = sorted(touched.intersection(changed))
    print("upstream changes in files our patches touch:" + ("" if hit else " none"))
    for f in hit:
        print(f"  {f}")
    return 0


def cmd_check(args):
    """`check [REF]`: dry-run the whole patch series against REF.

    Applies every patch in patches/ (stm, then renesas) to REF in a scratch
    worktree and prints OK / UPSTREAM / PARTIAL / FAIL for each. Changes nothing in
    the repo; exits 0 only if every patch applies cleanly.
    """
    results = run_check(args.ref)
    report_upstreamed(results)
    return 0 if all(s == "OK" for _, s, _ in results) else 1


def cmd_pin(args):
    """`pin REF [--stable]`: pin snap/snapcraft.yaml to REF.

    Refuses unless every patch is OK on REF, then writes the full commit hash to
    `source-commit` (replacing `source-branch` if present). With --stable it also
    sets `grade: stable`. Used on the stable branch to promote a tested commit.
    """
    results = run_check(args.ref)
    if report_upstreamed(results) or any(s != "OK" for _, s, _ in results):
        die("patches need attention; fix patches/ first", 1)
    sha = resolve(args.ref)
    text = YAML.read_text()
    if re.search(r"^\s*source-commit:", text, re.MULTILINE):
        text = re.sub(
            r"^(\s*source-commit:).*$", rf"\g<1> {sha}", text, flags=re.MULTILINE
        )
    else:
        text = re.sub(
            r"^(\s*)source-branch:.*$",
            rf"\g<1>source-commit: {sha}",
            text,
            flags=re.MULTILINE,
        )
    if args.stable:
        text = re.sub(r"^grade:.*$", "grade: stable", text, flags=re.MULTILINE)
    YAML.write_text(text)
    print(f"pinned {YAML.relative_to(ROOT)} to {sha}")
    return 0


def cmd_flows(args):
    """`flows [REF] [--update]`: detect drift of the flash flows in boards/.

    Downloads the verbatim upstream files listed in FLOWS from ArduinoCore-zephyr
    at REF (default main) and compares them with our copies. Prints OK/DRIFT and
    exits 1 on drift; --update overwrites the local copies instead.
    """
    drift = 0
    for local, remote in FLOWS.items():
        url = f"{FLOWS_REPO}/{args.ref}/{remote}"
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                upstream = r.read().decode()
        except OSError as e:
            die(f"cannot fetch {url}: {e}")
        path = ROOT / local
        have = path.read_text() if path.exists() else None
        if have == upstream:
            print(f"OK     {local}")
        elif args.update:
            path.write_text(upstream)
            print(f"UPDATED {local}")
        else:
            print(f"DRIFT  {local}  (differs from {remote}@{args.ref})")
            drift += 1
    return 1 if drift else 0


def add_command(sub, fn, *arguments):
    """Register `fn` as a subcommand; its docstring provides the --help text."""
    name = fn.__name__.removeprefix("cmd_")
    doc = inspect.cleandoc(fn.__doc__)
    parser = sub.add_parser(
        name,
        help=doc.splitlines()[0].split(": ", 1)[1],
        description=doc,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for flags, kwargs in arguments:
        parser.add_argument(*flags, **kwargs)
    parser.set_defaults(fn=fn)


def build_parser():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")
    add_command(sub, cmd_status)
    add_command(sub, cmd_check, (["ref"], {
        "nargs": "?",
        "default": "origin/master",
        "help": "commit/branch to test (default: origin/master)",
    }))
    add_command(sub, cmd_pin,
        (["ref"], {"help": "commit/branch to pin"}),
        (["--stable"], {"action": "store_true", "help": "also set grade: stable"}),
    )
    add_command(sub, cmd_flows,
        (["ref"], {
            "nargs": "?",
            "default": "main",
            "help": "ArduinoCore-zephyr ref (default: main)",
        }),
        (["--update"], {
            "action": "store_true",
            "help": "overwrite local copies with upstream",
        }),
    )
    return ap


def main():
    ap = build_parser()
    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        sys.exit(2)
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
