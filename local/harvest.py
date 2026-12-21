#!/usr/bin/env python3
"""Monthly harvest: feed a month of voice notes to an LLM and write a synthesis report.

Usage:
    python3 local/harvest.py            # last month
    python3 local/harvest.py 2026-01    # specific month
    python3 local/harvest.py 2026-01 --dry-run

The LLM is any command that reads a prompt on stdin and prints the answer, set via
VJ_LLM_CMD (default: `claude -p`). Output goes to $VJ_DATA/reports/YYYY-MM.md[.gpg].
"""
import argparse
import os
import shlex
import subprocess
import sys
from datetime import date
from pathlib import Path

PROMPT = """Below are my voice notes from the past month (auto-transcribed, may contain minor typos).
Please synthesize a monthly harvest report:

1. Recurring themes (cite 1-2 quotes with dates per theme).
2. Ideas that evolved or contradicted earlier thoughts.
3. Energy & mood trajectory: peak days, low days, and correlates.
4. Commitments I mentioned but appear not to have followed through on.
5. Recurring bottlenecks or behavioral patterns, with evidence.
6. Three high-leverage questions worth reflecting on next month.

Be direct, concrete, and evidence-based. Explicitly label speculation.

=== NOTES START ===
{notes}
=== NOTES END ===
"""


def load_env_if_present():
    env_file = Path(os.environ.get("VJ_ENV_FILE", "~/.thought-inbox/env")).expanduser()
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), os.path.expandvars(v.strip().strip('"').strip("'")))


def data_dir() -> Path:
    return Path(os.environ.get("VJ_DATA", "~/thought-inbox-data")).expanduser()


def last_month() -> str:
    t = date.today().replace(day=1)
    return f"{t.year - 1}-12" if t.month == 1 else f"{t.year}-{t.month - 1:02d}"


def main():
    load_env_if_present()
    p = argparse.ArgumentParser()
    p.add_argument("month", nargs="?", default=None, help="YYYY-MM, default last month")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    month = a.month or last_month()

    root = data_dir()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import vjcrypt

    days = sorted(
        p for p in (root / "journal" / month[:4]).glob(f"{month}-*.md*")
        if p.name.endswith((".md", ".md.gpg"))
    )
    if not days:
        raise SystemExit(f"no journal entries for {month}")

    notes = "\n\n".join(vjcrypt.read_text(d) for d in days)
    prompt = PROMPT.format(notes=notes)
    if a.dry_run:
        print(prompt)
        return

    cmd = shlex.split(os.environ.get("VJ_LLM_CMD", "claude -p"))
    out = subprocess.run(cmd, input=prompt, capture_output=True, text=True, check=True).stdout
    dest = root / "reports" / f"{month}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    report = f"# {month} Monthly Harvest\n\nBased on {len(days)} days of voice notes.\n\n{out}"
    if vjcrypt.enabled():
        dest = dest.with_name(dest.name + ".gpg")
        vjcrypt.write_atomic(dest, vjcrypt.encrypt_bytes(report.encode()))
    else:
        dest.write_text(report)
        os.chmod(dest, 0o600)
    print("wrote", dest)


if __name__ == "__main__":
    main()
