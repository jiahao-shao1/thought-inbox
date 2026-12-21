#!/usr/bin/env python3
"""Weekly digest: summarize a week of voice notes with an LLM and write a Markdown report.

Usage:
    python3 local/weekly_digest.py                # last completed ISO week (Mon-Sun)
    python3 local/weekly_digest.py --this-week    # current ISO week so far
    python3 local/weekly_digest.py 2026-W03       # specific ISO week
    python3 local/weekly_digest.py --days 7       # rolling last 7 days
    python3 local/weekly_digest.py --dry-run      # print prompt without calling LLM
    python3 local/weekly_digest.py --stdout       # print report to stdout

Reads $VJ_DATA/journal/YYYY/YYYY-MM-DD.md[.gpg] via vjcrypt, writes
$VJ_DATA/reports/weekly/<label>.md[.gpg].
"""
import argparse
import os
import re
import shlex
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

PROMPT = """Below are my voice notes from this week (auto-transcribed, may contain minor typos).
Please write a concise, direct weekly digest (400-700 words):

1. **Core themes** (2-4 themes, citing key quotes or dates).
2. **Energy & mood curve**: high/low days and likely triggers.
3. **Open loops / commitments**: things I said I would do or think through that remain unfinished.
4. **1-2 concrete adjustments for next week** (strictly grounded in the notes; mark speculation explicitly).

=== NOTES START ({label}, {n_days} days) ===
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


def resolve_dates(week_arg: str | None, this_week: bool, rolling_days: int | None) -> tuple[str, list[date]]:
    today = date.today()
    if rolling_days is not None:
        start = today - timedelta(days=rolling_days - 1)
        dates = [start + timedelta(days=i) for i in range(rolling_days)]
        return f"rolling-{start:%Y-%m-%d}_to_{today:%Y-%m-%d}", dates

    if week_arg:
        m = re.fullmatch(r"(\d{4})-W(\d{2})", week_arg)
        if not m:
            raise SystemExit(f"invalid ISO week format: {week_arg} (expected YYYY-Www)")
        iso_year, iso_week = int(m.group(1)), int(m.group(2))
        monday = date.fromisocalendar(iso_year, iso_week, 1)
        return week_arg, [monday + timedelta(days=i) for i in range(7)]

    if this_week:
        iso_year, iso_week, _ = today.isocalendar()
        monday = date.fromisocalendar(iso_year, iso_week, 1)
        return f"{iso_year}-W{iso_week:02d}", [monday + timedelta(days=i) for i in range(7)]

    ref = today - timedelta(days=7)
    iso_year, iso_week, _ = ref.isocalendar()
    monday = date.fromisocalendar(iso_year, iso_week, 1)
    return f"{iso_year}-W{iso_week:02d}", [monday + timedelta(days=i) for i in range(7)]


def main():
    load_env_if_present()
    p = argparse.ArgumentParser()
    p.add_argument("week", nargs="?", default=None, help="ISO week YYYY-Www (default: last week)")
    p.add_argument("--this-week", action="store_true", help="Summarize current ISO week so far")
    p.add_argument("--days", type=int, default=None, help="Summarize rolling last N days")
    p.add_argument("--dry-run", action="store_true", help="Print prompt only")
    p.add_argument("--stdout", action="store_true", help="Also print generated report to stdout")
    p.add_argument("--no-save", action="store_true", help="Do not write report file")
    a = p.parse_args()

    label, dates = resolve_dates(a.week, a.this_week, a.days)
    root = data_dir()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import vjcrypt

    found: list[Path] = []
    for d in dates:
        year_dir = root / "journal" / f"{d.year}"
        for suffix in (".md.gpg", ".md"):
            cand = year_dir / f"{d:%Y-%m-%d}{suffix}"
            if cand.exists():
                found.append(cand)
                break

    if not found:
        print(f"no journal entries for {label} ({dates[0]}..{dates[-1]})", file=sys.stderr)
        return

    notes = "\n\n".join(vjcrypt.read_text(f) for f in found)
    prompt = PROMPT.format(label=label, n_days=len(found), notes=notes)
    if a.dry_run:
        print(prompt)
        return

    cmd = shlex.split(os.environ.get("VJ_LLM_CMD", "claude -p"))
    out = subprocess.run(cmd, input=prompt, capture_output=True, text=True, check=True).stdout.strip()
    report = (
        f"# {label} Weekly Voice Digest\n\n"
        f"- Range: {dates[0]} to {dates[-1]} ({len(found)} days with entries)\n\n"
        f"{out}\n"
    )
    if a.stdout:
        print(report)
    if not a.no_save:
        dest = root / "reports" / "weekly" / f"{label}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        if vjcrypt.enabled():
            dest = dest.with_name(dest.name + ".gpg")
            vjcrypt.write_atomic(dest, vjcrypt.encrypt_bytes(report.encode()))
        else:
            dest.write_text(report)
            os.chmod(dest, 0o600)
        print("wrote", dest)


if __name__ == "__main__":
    main()
