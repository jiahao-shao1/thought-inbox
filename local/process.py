#!/usr/bin/env python3
"""Ingest voice recordings (GPU ASR + speaker diarization + voiceprint matching)
and direct text/Markdown notes into daily Markdown journals (encrypted at rest
when VJ_GPG_RECIPIENT is set).

Backends (loaded lazily only when audio files are present):
  - funasr  (default): paraformer-zh + fsmn-vad + ct-punc + cam++ multi-speaker diarization
  - whisper (optional): faster-whisper (great for English / multilingual solo notes)

Usage:
    # Process inbox/ (recommended via local/run_transcribe.sh):
    python local/process.py --backend funasr --device cuda:0

    # Re-process all archived items (backs up journal/ first):
    python local/process.py --backend funasr --device cuda:0 --retranscribe-archive

    # Fill only archived items missing from journal/:
    python local/process.py --backend funasr --device cuda:0 --fill-missing-archive

Layout under $VJ_DATA:
    inbox/                      new uploads (*.m4a/.md/.txt or *.gpg)
    archive/YYYY/MM/<file>      items after ingest (stays encrypted if GPG is on)
    journal/YYYY/YYYY-MM-DD.md  daily Markdown journal (.md.gpg if GPG is on)
    failed/                     files that could not be processed
"""
import argparse
import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vjcrypt
import voiceprints

AUDIO_EXT = {".m4a", ".mp3", ".wav", ".aac", ".caf", ".ogg", ".opus", ".flac"}
TEXT_EXT = {".md", ".txt"}
SUPPORTED_EXT = AUDIO_EXT | TEXT_EXT
STAMP_RE = re.compile(r"(\d{8}T\d{6}(?:[+-]\d{4})?)")
SOURCE_REF_RE = re.compile(r"<!-- (?:audio|source): (.+?) -->")
DIARIZE_MIN_S = float(os.environ.get("VJ_DIARIZE_MIN_S", "30"))
DEFAULT_SPEAKER = os.environ.get("VJ_DEFAULT_SPEAKER", "Me")
WHISPER_MODEL = os.environ.get("VJ_WHISPER_MODEL", "large-v3")


def data_dir() -> Path:
    return Path(os.environ.get("VJ_DATA", "~/thought-inbox-data")).expanduser()


def payload_ext(path: Path) -> str:
    """Extension of the underlying payload, looking through a trailing .gpg."""
    name = path.name[:-4] if path.name.endswith(".gpg") else path.name
    return Path(name).suffix.lower()


audio_ext = payload_ext


def is_text_payload(path: Path) -> bool:
    return payload_ext(path) in TEXT_EXT


def recorded_at(path: Path) -> datetime:
    """Prefer the timestamp in the filename (set by the uploader), else file mtime."""
    m = STAMP_RE.search(path.name)
    if m:
        s = m.group(1)
        fmt = "%Y%m%dT%H%M%S%z" if len(s) > 15 else "%Y%m%dT%H%M%S"
        try:
            dt = datetime.strptime(s, fmt)
            return dt if dt.tzinfo else dt.astimezone()
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime).astimezone()


def duration_s(wav: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(wav)],
        capture_output=True, text=True,
    )
    try:
        return float(out.stdout.strip())
    except ValueError:
        return 0.0


def embedded_creation_time(audio: Path) -> datetime | None:
    """Extract container creation_time tag (e.g. Apple Voice Memos .m4a) via ffprobe."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time",
         "-of", "default=nw=1:nk=1", str(audio)],
        capture_output=True, text=True,
    )
    raw = out.stdout.strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        if dt.year < 2015:
            return None
        return dt
    except ValueError:
        return None


def resolve_recorded_at(path: Path, embedded: datetime | None) -> datetime:
    """Resolve the true recording timestamp.

    Priority:
      1. Explicit client-provided timestamp (-orig marker from ssh-ingest.sh).
      2. Embedded audio creation_time if >5 min earlier than upload time
         (automatically preserves original date/time for backfilled Voice Memos).
      3. Filename timestamp / file mtime.
    """
    upload_dt = recorded_at(path)
    if "-orig" in path.name or embedded is None:
        return upload_dt
    target_tz = upload_dt.tzinfo
    emb_local = embedded.astimezone(target_tz) if target_tz else embedded.astimezone()
    if (upload_dt - emb_local).total_seconds() > 300:
        return emb_local
    return upload_dt


def load_models(backend: str, device: str):
    if backend == "whisper":
        from faster_whisper import WhisperModel
        w_dev = "cuda" if device.startswith("cuda") else "cpu"
        compute_type = "float16" if w_dev == "cuda" else "int8"
        return WhisperModel(WHISPER_MODEL, device=w_dev, compute_type=compute_type), None, {}

    from funasr import AutoModel
    asr_model = AutoModel(
        model="paraformer-zh",
        vad_model="fsmn-vad",
        punc_model="ct-punc",
        spk_model="cam++",
        device=device,
        disable_update=True,
    )
    # Workaround FunASR 1.4.x + umap-learn bug on long recordings:
    # umap_hdbscan_cluster passes a torch.Tensor whose dtype trips np.issubdtype.
    cb = getattr(asr_model, "cb_model", None)
    if cb is not None and hasattr(cb, "umap_hdbscan_cluster"):
        orig_umap = cb.umap_hdbscan_cluster

        def _patched_umap(X, *args, **kwargs):
            if hasattr(X, "detach"):
                X = X.detach().cpu().numpy()
            return orig_umap(X, *args, **kwargs)

        cb.umap_hdbscan_cluster = _patched_umap

    spk_model = voiceprints.load_spk_model(device)
    vp_db = voiceprints.load_voiceprints()
    return asr_model, spk_model, vp_db


def _join_text(a: str, b: str) -> str:
    if not a:
        return b
    if not b:
        return a
    if a[-1].isascii() and (a[-1].isalnum() or a[-1] in ".!?,;:") and b[0].isascii() and b[0].isalnum():
        return a + " " + b
    return a + b


def format_turns(sentence_info: list[dict], spk_map: dict[int, str]) -> tuple[str, list[str], int]:
    """Merge consecutive sentences by speaker into readable paragraphs."""
    turns: list[tuple[str, str]] = []
    seen_speakers: list[str] = []
    for seg in sentence_info:
        txt = (seg.get("text") or "").strip()
        if not txt:
            continue
        cid = int(seg.get("spk", 0))
        label = spk_map.get(cid, "Speaker 1")
        if label not in seen_speakers:
            seen_speakers.append(label)
        if turns and turns[-1][0] == label:
            turns[-1] = (label, _join_text(turns[-1][1], txt))
        else:
            turns.append((label, txt))

    if not turns:
        return "", [DEFAULT_SPEAKER], 0
    if len(seen_speakers) == 1:
        return "".join(t for _, t in turns), seen_speakers, 1
    body = "\n\n".join(f"**[{spk}]**: {txt}" for spk, txt in turns)
    return body, seen_speakers, len(turns)


def transcribe(backend: str, asr_model, spk_model, vp_db: dict[str, list[float]], audio: Path) -> dict:
    """Decrypt inside a 0700 tempdir, convert to 16kHz mono wav, and run ASR + diarization."""
    with tempfile.TemporaryDirectory() as td:
        os.chmod(td, 0o700)
        src = audio
        if audio.name.endswith(".gpg"):
            src = Path(td) / ("in" + audio_ext(audio))
            vjcrypt.decrypt_file(audio, src)
        embedded_dt = embedded_creation_time(src)
        wav = Path(td) / "a.wav"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src),
             "-ac", "1", "-ar", "16000", str(wav)],
            check=True,
        )
        dur = duration_s(wav)

        if backend == "whisper":
            segments, _ = asr_model.transcribe(str(wav), vad_filter=True)
            text = " ".join(s.text.strip() for s in segments if s.text.strip()).strip()
            return {
                "text": text,
                "dur": dur,
                "embedded_dt": embedded_dt,
                "speakers": [DEFAULT_SPEAKER],
                "turns": 1 if text else 0,
                "scores": {},
            }

        res = asr_model.generate(input=str(wav), batch_size_s=300)
        sinfo = res[0].get("sentence_info") if (res and isinstance(res[0], dict)) else None
        raw_text = "".join(r.get("text", "") for r in res).strip()

        if dur < DIARIZE_MIN_S or not sinfo:
            label, sim = voiceprints.match_single_wav(
                wav, spk_model, vp_db, default_name=DEFAULT_SPEAKER
            )
            return {
                "text": raw_text,
                "dur": dur,
                "embedded_dt": embedded_dt,
                "speakers": [label],
                "turns": 1 if raw_text else 0,
                "scores": {label: round(sim, 3)},
            }

        spk_map, raw_scores = voiceprints.match_clusters(wav, sinfo, spk_model, vp_db)
        body, speakers, n_turns = format_turns(sinfo, spk_map)
        named_scores = {spk_map[cid]: round(sc, 3) for cid, sc in raw_scores.items()}
        return {
            "text": body or raw_text,
            "dur": dur,
            "embedded_dt": embedded_dt,
            "speakers": speakers,
            "turns": n_turns,
            "scores": named_scores,
        }


def ingest_text(note_path: Path) -> dict:
    """Decrypt (if .gpg) and read a Markdown / plain-text thought without loading ASR models."""
    if note_path.name.endswith(".gpg"):
        raw = vjcrypt.decrypt_bytes(note_path.read_bytes()).decode("utf-8", errors="replace")
    else:
        raw = note_path.read_text(encoding="utf-8", errors="replace")
    text = raw.strip()
    ext = payload_ext(note_path)
    source_label = "Note" if ext == ".md" else "Text"
    return {
        "kind": "text",
        "text": text,
        "source_label": source_label,
        "embedded_dt": None,
    }


def _unique_dest(dest_dir: Path, filename: str) -> Path:
    """Return a non-colliding path inside dest_dir so archives are never overwritten."""
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    if filename.endswith(".gpg"):
        inner = Path(filename[:-4])
        stem, ext = inner.stem, inner.suffix + ".gpg"
    else:
        p = Path(filename)
        stem, ext = p.stem, p.suffix
    idx = 2
    while True:
        candidate = dest_dir / f"{stem}-{idx}{ext}"
        if not candidate.exists():
            return candidate
        idx += 1


def archive(f: Path, when: datetime, root: Path) -> Path:
    dest_dir = root / "archive" / when.strftime("%Y/%m")
    dest_dir.mkdir(parents=True, exist_ok=True)
    if vjcrypt.enabled() and not f.name.endswith(".gpg"):
        dest = _unique_dest(dest_dir, f.name + ".gpg")
        vjcrypt.write_atomic(dest, vjcrypt.encrypt_bytes(f.read_bytes()))
        f.unlink()
    else:
        dest = _unique_dest(dest_dir, f.name)
        f.rename(dest)
    return dest


def format_entry(when: datetime, text: str, dur: float, archived: Path, root: Path,
                 speakers: list[str] | None = None) -> str:
    rel = archived.relative_to(root)
    spk_suffix = f" · {', '.join(speakers)}" if speakers else ""
    return (
        f"\n<!-- entry: {when:%H:%M:%S} -->\n"
        f"## {when:%H:%M:%S %z} · {dur:.0f}s{spk_suffix}\n\n"
        f"{text or '(no speech detected)'}\n\n<!-- audio: {rel} -->\n"
    )


def format_text_entry(when: datetime, text: str, archived: Path, root: Path,
                      source_label: str = "Note") -> str:
    rel = archived.relative_to(root)
    return (
        f"\n<!-- entry: {when:%H:%M:%S} -->\n"
        f"## {when:%H:%M:%S %z} · {source_label}\n\n"
        f"{text or '(empty note)'}\n\n<!-- source: {rel} -->\n"
    )


def append_entry(when: datetime, text: str, dur: float, archived: Path, root: Path,
                 speakers: list[str] | None = None, entry_md: str | None = None):
    day_key = when.strftime("%Y-%m-%d")
    year = root / "journal" / when.strftime("%Y")
    year.mkdir(parents=True, exist_ok=True)
    entry = entry_md if entry_md is not None else format_entry(
        when, text, dur, archived, root, speakers=speakers
    )
    suffix = ".md.gpg" if vjcrypt.enabled() else ".md"
    day = year / f"{day_key}{suffix}"
    _merge_day_entries(day, day_key, [(when, entry)])


ENTRY_MARKER_RE = re.compile(r"(?=\n<!-- entry: \d{2}:\d{2}:\d{2} -->\n)")
LEGACY_HEADER_RE = re.compile(r"(?=\n## \d{2}:\d{2}:\d{2} [+-]\d{4} · )")


def _normalize_legacy_block(raw: str) -> tuple[str, str]:
    """Upgrade a legacy journal block to carry an explicit <!-- entry: HH:MM:SS --> marker."""
    m = re.search(r"## (\d{2}:\d{2}:\d{2})", raw)
    key = m.group(1) if m else "99:99:99"
    body = raw.lstrip("\n")
    if not body.endswith("\n"):
        body += "\n"
    return key, f"\n<!-- entry: {key} -->\n{body}"


def _split_journal_blocks(txt: str) -> list[tuple[str, str]]:
    """Split a daily journal into (HH:MM:SS, block) pairs without splitting user Markdown.

    Also cleanly separates and upgrades any legacy entries that appear before or
    after modern <!-- entry: HH:MM:SS --> blocks in mixed-version daily journals.
    """
    blocks: list[tuple[str, str]] = []
    if "\n<!-- entry: " in txt:
        parts = ENTRY_MARKER_RE.split(txt)
        preamble = parts[0]
        if LEGACY_HEADER_RE.search(preamble):
            for legacy in LEGACY_HEADER_RE.split(preamble)[1:]:
                blocks.append(_normalize_legacy_block(legacy))
        for part in parts[1:]:
            m = re.search(r"<!-- entry: (\d{2}:\d{2}:\d{2}) -->", part)
            key = m.group(1) if m else "99:99:99"
            # If a legacy entry was previously appended after this modern entry,
            # peel it off using the strict full machine-header pattern (timestamp + tz + " · ").
            # Skip past this block's own header line before searching for trailing legacy blocks.
            first_hdr = re.search(r"\n## \d{2}:\d{2}:\d{2} [+-]\d{4} · ", part)
            search_from = first_hdr.end() if first_hdr else 0
            tail_match = LEGACY_HEADER_RE.search(part, search_from)
            if tail_match:
                modern_part = part[:tail_match.start()]
                trailing = part[tail_match.start():]
                blocks.append((key, modern_part if modern_part.endswith("\n") else modern_part + "\n"))
                for legacy in LEGACY_HEADER_RE.split(trailing)[1:]:
                    blocks.append(_normalize_legacy_block(legacy))
            else:
                blocks.append((key, part if part.endswith("\n") else part + "\n"))
    else:
        for part in LEGACY_HEADER_RE.split(txt)[1:]:
            blocks.append(_normalize_legacy_block(part))
    return blocks


def _merge_day_entries(day_path: Path, day_key: str, new_entries: list[tuple[datetime, str]]):
    """Merge new entries into an existing daily journal, keeping entries sorted by HH:MM:SS."""
    existing_blocks: list[tuple[str, str]] = []
    if day_path.exists():
        existing_blocks = _split_journal_blocks(vjcrypt.read_text(day_path))

    for when, md in new_entries:
        existing_blocks.append((when.strftime("%H:%M:%S"), md))
    existing_blocks.sort(key=lambda x: x[0])

    content = f"# {day_key}\n" + "".join(b for _, b in existing_blocks)
    day_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if vjcrypt.enabled():
        vjcrypt.write_atomic(day_path, vjcrypt.encrypt_bytes(content.encode()))
    else:
        vjcrypt.write_atomic(day_path, content.encode())


def retranscribe_archive(root: Path, backend: str, device: str):
    """Back up journal/, re-process every file in archive/, and rebuild daily journals."""
    arch_root = root / "archive"
    files = sorted(
        f for f in arch_root.rglob("*")
        if f.is_file() and not f.name.startswith(".") and payload_ext(f) in SUPPORTED_EXT
    )
    if not files:
        print("no archived files found")
        return

    journal_dir = root / "journal"
    if journal_dir.exists():
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        backup_dir = root / f"journal.bak-{stamp}"
        shutil.copytree(journal_dir, backup_dir)
        os.chmod(backup_dir, 0o700)
        print(f"backed up existing journal/ -> {backup_dir}")

    has_audio = any(payload_ext(f) in AUDIO_EXT for f in files)
    asr_model, spk_model, vp_db = load_models(backend, device) if has_audio else (None, None, {})
    by_day: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    ok = failed = multi = 0
    for idx, f in enumerate(files, 1):
        try:
            if is_text_payload(f):
                info = ingest_text(f)
                when = recorded_at(f)
                entry_md = format_text_entry(when, info["text"], f, root, source_label=info["source_label"])
                by_day[when.strftime("%Y-%m-%d")].append((when, entry_md))
                ok += 1
                print(
                    f"[{idx}/{len(files)}] {f.name} -> {when:%Y-%m-%d %H:%M} · "
                    f"{info['source_label']} · {len(info['text'])} chars",
                    flush=True,
                )
                continue
            info = transcribe(backend, asr_model, spk_model, vp_db, f)
        except Exception as e:
            failed += 1
            print(f"[{idx}/{len(files)}] FAILED {f.name}: {e}", file=sys.stderr)
            continue
        when = resolve_recorded_at(f, info["embedded_dt"])
        entry_md = format_entry(when, info["text"], info["dur"], f, root, speakers=info["speakers"])
        by_day[when.strftime("%Y-%m-%d")].append((when, entry_md))
        ok += 1
        if len(info["speakers"]) >= 2:
            multi += 1
        print(
            f"[{idx}/{len(files)}] {f.name} -> {when:%Y-%m-%d %H:%M} · {info['dur']:.0f}s · "
            f"speakers={info['speakers']} · turns={info['turns']} · {len(info['text'])} chars",
            flush=True,
        )

    new_journal = root / "journal.new"
    if new_journal.exists():
        shutil.rmtree(new_journal)
    new_journal.mkdir(mode=0o700, parents=True)

    for day_key, items in sorted(by_day.items()):
        items.sort(key=lambda x: x[0])
        year_dir = new_journal / day_key[:4]
        year_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        content = f"# {day_key}\n" + "".join(md for _, md in items)
        if vjcrypt.enabled():
            dest = year_dir / f"{day_key}.md.gpg"
            vjcrypt.write_atomic(dest, vjcrypt.encrypt_bytes(content.encode()))
        else:
            dest = year_dir / f"{day_key}.md"
            vjcrypt.write_atomic(dest, content.encode())

    if journal_dir.exists():
        shutil.rmtree(journal_dir)
    new_journal.rename(journal_dir)
    print(f"DONE: ok={ok}/{len(files)}, failed={failed}, multi_speaker={multi}, days={len(by_day)}")


def fill_missing_archive(root: Path, backend: str, device: str):
    """Process only archived files not yet referenced in journal/ and merge chronologically."""
    journal_dir = root / "journal"
    present_rels: set[str] = set()
    if journal_dir.exists():
        for jf in journal_dir.rglob("*.md*"):
            if jf.is_file() and jf.name.endswith((".md", ".md.gpg")):
                present_rels.update(SOURCE_REF_RE.findall(vjcrypt.read_text(jf)))

    arch_root = root / "archive"
    missing = sorted(
        f for f in arch_root.rglob("*")
        if f.is_file() and not f.name.startswith(".") and payload_ext(f) in SUPPORTED_EXT
        and str(f.relative_to(root)) not in present_rels
    )
    if not missing:
        print("all archived files are already present in journal/")
        return

    print(f"found {len(missing)} missing archived files to process")
    has_audio = any(payload_ext(f) in AUDIO_EXT for f in missing)
    asr_model, spk_model, vp_db = load_models(backend, device) if has_audio else (None, None, {})
    by_day: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    ok = failed = multi = 0
    for idx, f in enumerate(missing, 1):
        try:
            if is_text_payload(f):
                info = ingest_text(f)
                when = recorded_at(f)
                entry_md = format_text_entry(when, info["text"], f, root, source_label=info["source_label"])
                by_day[when.strftime("%Y-%m-%d")].append((when, entry_md))
                ok += 1
                print(
                    f"[{idx}/{len(missing)}] {f.name} -> {when:%Y-%m-%d %H:%M} · "
                    f"{info['source_label']} · {len(info['text'])} chars",
                    flush=True,
                )
                continue
            info = transcribe(backend, asr_model, spk_model, vp_db, f)
        except Exception as e:
            failed += 1
            print(f"[{idx}/{len(missing)}] FAILED {f.name}: {e}", file=sys.stderr)
            continue
        when = resolve_recorded_at(f, info["embedded_dt"])
        entry_md = format_entry(when, info["text"], info["dur"], f, root, speakers=info["speakers"])
        by_day[when.strftime("%Y-%m-%d")].append((when, entry_md))
        ok += 1
        if len(info["speakers"]) >= 2:
            multi += 1
        print(
            f"[{idx}/{len(missing)}] {f.name} -> {when:%Y-%m-%d %H:%M} · {info['dur']:.0f}s · "
            f"speakers={info['speakers']} · turns={info['turns']} · {len(info['text'])} chars",
            flush=True,
        )

    for day_key, items in sorted(by_day.items()):
        suffix = ".md.gpg" if vjcrypt.enabled() else ".md"
        day_path = journal_dir / day_key[:4] / f"{day_key}{suffix}"
        _merge_day_entries(day_path, day_key, items)

    print(f"FILL DONE: ok={ok}/{len(missing)}, failed={failed}, multi_speaker={multi}, updated_days={len(by_day)}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--backend", choices=["funasr", "whisper"],
                   default=os.environ.get("VJ_BACKEND", "funasr"))
    p.add_argument("--device", default=os.environ.get("VJ_DEVICE", "cuda:0"))
    p.add_argument("--retranscribe-archive", action="store_true",
                   help="Back up journal/ and re-process all files in archive/")
    p.add_argument("--fill-missing-archive", action="store_true",
                   help="Process only archived files missing from journal/ and merge")
    a = p.parse_args()

    root = data_dir()
    inbox = root / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    lock = open(root / ".process.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another run is in progress")
        return

    if a.retranscribe_archive:
        retranscribe_archive(root, a.backend, a.device)
        return
    if a.fill_missing_archive:
        fill_missing_archive(root, a.backend, a.device)
        return

    files = sorted(f for f in inbox.iterdir()
                   if f.is_file() and not f.name.startswith(".") and payload_ext(f) in SUPPORTED_EXT)
    if not files:
        return
    has_audio = any(payload_ext(f) in AUDIO_EXT for f in files)
    asr_model, spk_model, vp_db = load_models(a.backend, a.device) if has_audio else (None, None, {})
    for f in files:
        try:
            if is_text_payload(f):
                info = ingest_text(f)
                when = recorded_at(f)
            else:
                info = transcribe(a.backend, asr_model, spk_model, vp_db, f)
                when = resolve_recorded_at(f, info["embedded_dt"])
            dest = archive(f, when, root)
        except Exception as e:
            if f.exists():
                (root / "failed").mkdir(exist_ok=True)
                f.rename(root / "failed" / f.name)
            print(f"FAILED {f.name}: {e}", file=sys.stderr)
            continue

        try:
            if info.get("kind") == "text":
                entry_md = format_text_entry(when, info["text"], dest, root, source_label=info["source_label"])
                append_entry(when, info["text"], 0.0, dest, root, entry_md=entry_md)
                print(
                    f"{f.name} -> {when:%Y-%m-%d %H:%M} · "
                    f"{info['source_label']} · {len(info['text'])} chars"
                )
            else:
                append_entry(when, info["text"], info["dur"], dest, root, speakers=info["speakers"])
                print(
                    f"{f.name} -> {when:%Y-%m-%d %H:%M} · {info['dur']:.0f}s · "
                    f"speakers={info['speakers']} · turns={info['turns']} · {len(info['text'])} chars"
                )
        except Exception as e:
            print(
                f"JOURNAL WRITE FAILED for archived {dest.relative_to(root)}: {e} "
                "(file safely archived; re-run with --fill-missing-archive to recover)",
                file=sys.stderr,
            )


if __name__ == "__main__":
    main()
