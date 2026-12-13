#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""End-to-end AirDrop-adapter check: the real CLI, a fake `owly`, no radio.

    scripts/selftest-airdrop.py                     # run from the source tree
    scripts/selftest-airdrop.py --bin dist/unidrop-*/bin/unidrop

Unit tests call the adapter directly. This runs the *installed commands* the
way a user would — `unidrop doctor`, `unidrop discover`, `unidrop send` — with a
stand-in `owly` first on PATH, and then checks what that stand-in was actually
asked to do:

* the radio lease is taken once, before anything else, and released with
  SIGINT at the end;
* discovery turns owly's JSON into device rows;
* `send` addresses the receiver by owly's id, not by its display name;
* a machine without owly still reports the reason instead of crashing.

What this cannot prove is that a real iPhone accepts the transfer: that needs
owly on real hardware. It proves the seam, which is the part this project owns.

Exit status 0 means every check passed.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from fake_owly import FAKE  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((label, ok, detail))
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{': ' + detail if detail else ''}")


#: How to invoke unidrop; `--bin` replaces this with a bundled launcher, so the
#: shipped copy is what gets exercised in CI.
COMMAND = [sys.executable, "-m", "unidrop.cli"]


def run(args: list[str], env: dict, seconds: float = 90) -> subprocess.CompletedProcess:
    return subprocess.run([*COMMAND, *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=seconds)


def events(log: Path, kind: str | None = None) -> list:
    found = []
    if not log.exists():
        return found
    for line in log.read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if kind is None or entry["kind"] == kind:
            found.append(entry["payload"])
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", help="unidrop launcher to test instead of the source tree")
    parsed = parser.parse_args(argv)
    if parsed.bin:
        COMMAND[:] = shlex.split(parsed.bin)
        # A bundled launcher brings its own package; PYTHONPATH must not leak
        # the checkout into it, or the test would prove the wrong file works.
        os.environ.pop("PYTHONPATH", None)

    with tempfile.TemporaryDirectory(prefix="unidrop-airdrop-") as folder:
        home = Path(folder)
        binaries = home / "bin"
        binaries.mkdir()
        fake = binaries / "owly"
        fake.write_text(FAKE.format(python=sys.executable))
        fake.chmod(0o755)
        log = home / "owly.log"
        log.write_text("")

        env = {
            **os.environ,
            "PATH": f"{binaries}:{os.environ.get('PATH', '')}",
            **({} if parsed.bin else {"PYTHONPATH": str(ROOT / "src")}),
            "FAKE_OWLY_LOG": str(log),
            "FAKE_OWLY_MODE": "ok",
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_STATE_HOME": str(home / "state"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_DOWNLOAD_DIR": str(home / "downloads"),
        }

        print("doctor")
        result = run(["doctor"], env)
        check("doctor finds owly on PATH", "AirDrop (owly)" in result.stdout
              and "ok   AirDrop" in result.stdout, result.stdout.strip().splitlines()[2]
              if result.stdout else result.stderr[-200:])

        print("discover")
        result = run(["discover", "--seconds", "4"], env)
        check("two receivers are listed", "'s iPhone" in result.stdout
              and "Kitchen iPad" in result.stdout, result.stdout.strip()[-160:])
        check("discovery exits 0 when it found something", result.returncode == 0,
              f"exit {result.returncode}")

        print("send")
        payload = home / "payload.bin"
        payload.write_bytes(b"unidrop" * 512)
        result = run(["send", "--to", "Jane", str(payload)], env)
        check("a fragment of the name is enough", result.returncode == 0,
              result.stdout.strip().splitlines()[-1] if result.stdout else result.stderr[-200:])
        sent = events(log, "sent")
        check("owly was asked to send", bool(sent), str(sent[-1]) if sent else "nothing logged")
        if sent:
            check("the target is owly's id, not the display name",
                  sent[-1]["to"] == "aaaa1111", f"sent to {sent[-1]['to']!r}")
            check("the payload path is passed through",
                  sent[-1]["files"] == [str(payload)], str(sent[-1]["files"]))

        print("teardown")
        # `discover` and `send` are separate runs, so there is one lease each;
        # the invariant is that none of them is left behind.
        radio = [argv for argv in events(log, "argv") if argv[:2] == ["radio", "up"]]
        signals = events(log, "radio-signal")
        check("a lease is taken for every run", len(radio) >= 2, f"{len(radio)} times")
        check("every lease is given back with SIGINT",
              len(signals) == len(radio) and set(signals) == {2},
              f"{len(signals)} released of {len(radio)} taken: {signals}")

        print("without owly")
        bare = {**env, "PATH": "/usr/bin:/bin"}
        result = run(["doctor"], bare)
        check("a missing owly is a reason, not a crash",
              "github.com/t4t5/owly" in result.stdout, result.stdout.strip()[-160:])

    failed = [label for label, ok, _ in CHECKS if not ok]
    print()
    print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
