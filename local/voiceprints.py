#!/usr/bin/env python3
"""Encrypted voiceprint store and speaker-cluster matcher using FunASR cam++.

Voiceprints live in ~/.thought-inbox/voiceprints/<name>.json.gpg (or .json if
vjcrypt is disabled), chmod 0700/0600.

CLI usage:
    uv run --python 3.11 --with funasr --with modelscope --with "torch<2.16" --with "torchaudio<2.16" \
        python local/voiceprints.py enroll Me /path/to/sample1.m4a.gpg /path/to/sample2.m4a.gpg
    python local/voiceprints.py enroll Alice /path/to/call.m4a.gpg --start 15 --end 45
    python local/voiceprints.py list
    python local/voiceprints.py remove Alice
"""
from __future__ import annotations
import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import wave
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vjcrypt

DEFAULT_THRESHOLD = float(os.environ.get("VJ_SPK_THRESHOLD", "0.40"))
DEFAULT_CLUSTER_THRESHOLD = float(os.environ.get("VJ_CLUSTER_THRESHOLD", "0.55"))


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


def store_dir() -> Path:
    d = Path(os.environ.get("VJ_VOICEPRINTS_DIR", "~/.thought-inbox/voiceprints")).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return vec
    return [x / norm for x in vec]


def cosine_sim(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def load_spk_model(device: str):
    from funasr import AutoModel
    return AutoModel(model="cam++", device=device, disable_update=True)


def load_vad_model(device: str):
    from funasr import AutoModel
    return AutoModel(model="fsmn-vad", device=device, disable_update=True)


def slice_wav_ms(wav_path: Path, start_ms: int, end_ms: int, out_wav: Path) -> float:
    """Slice [start_ms, end_ms] from a 16kHz mono PCM wav into out_wav; returns duration in seconds."""
    with wave.open(str(wav_path), "rb") as rf:
        nch = rf.getnchannels()
        sw = rf.getsampwidth()
        sr = rf.getframerate()
        nframes = rf.getnframes()
        s_f = max(0, min(nframes, int(start_ms * sr / 1000)))
        e_f = max(s_f, min(nframes, int(end_ms * sr / 1000)))
        if e_f <= s_f:
            return 0.0
        rf.setpos(s_f)
        frames = rf.readframes(e_f - s_f)
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(nch)
        wf.setsampwidth(sw)
        wf.setframerate(sr)
        wf.writeframes(frames)
    return (e_f - s_f) / sr


def _wav_duration_ms(wav_path: Path) -> int:
    with wave.open(str(wav_path), "rb") as rf:
        sr = rf.getframerate()
        return int(round(rf.getnframes() * 1000.0 / sr)) if sr > 0 else 0


def _segment_with_vad(wav_path: Path, vad_model, merge_gap_ms: int = 400,
                      max_seg_ms: int = 12000) -> list[tuple[int, int]]:
    """Run fsmn-vad and return clean (start_ms, end_ms) speech windows for speaker embedding."""
    total_ms = _wav_duration_ms(wav_path)
    if total_ms <= 0:
        return []
    raw_segs: list[tuple[int, int]] = []
    try:
        res = vad_model.generate(input=str(wav_path))
        if res and isinstance(res[0], dict):
            values = res[0].get("value")
            if values is not None:
                if not isinstance(values, (list, tuple)):
                    raise ValueError(f"unexpected fsmn-vad value container: {type(values).__name__}")
                for item in values:
                    if not isinstance(item, (list, tuple)) or len(item) < 2:
                        raise ValueError(f"malformed fsmn-vad segment entry: {item!r}")
                    s_ms, e_ms = int(item[0]), int(item[1])
                    if e_ms > s_ms:
                        raw_segs.append((max(0, s_ms), min(total_ms, e_ms)))
    except Exception as e:
        print(f"[warn] fsmn-vad failed, falling back to fixed windows: {e}", file=sys.stderr)
        raw_segs = [(0, total_ms)]

    if not raw_segs:
        raw_segs = [(0, total_ms)]

    raw_segs.sort()
    # Merge tiny silence gaps (< merge_gap_ms) only when combined span stays <= max_seg_ms
    merged: list[tuple[int, int]] = []
    for s_ms, e_ms in raw_segs:
        if merged and s_ms - merged[-1][1] <= merge_gap_ms and (e_ms - merged[-1][0]) <= max_seg_ms:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e_ms))
        else:
            merged.append((s_ms, e_ms))

    # Split overly long continuous spans (> max_seg_ms) so speaker changes inside long turns are caught
    windows: list[tuple[int, int]] = []
    for s_ms, e_ms in merged:
        cur = s_ms
        while cur < e_ms:
            nxt = min(e_ms, cur + max_seg_ms)
            # Avoid tiny trailing stub (< 1.5s) by extending previous window slightly
            if 0 < (e_ms - nxt) < 1500:
                nxt = e_ms
            windows.append((cur, nxt))
            cur = nxt
    return windows


def diarize_wav(
    wav_path: Path,
    vad_model,
    spk_model,
    voiceprints: dict[str, list[float]],
    threshold: float = DEFAULT_THRESHOLD,
    cluster_threshold: float = DEFAULT_CLUSTER_THRESHOLD,
    max_turn_s: float = 45.0,
) -> tuple[list[dict], list[str], dict[str, float]]:
    """Diarize a 16kHz mono wav using fsmn-vad + cam++ embeddings and enrolled voiceprints.

    Returns:
      turns: list of {"start_ms": int, "end_ms": int, "speaker": str}
      speakers: ordered list of unique speaker names appearing in turns
      named_scores: {speaker_name: cosine_similarity_score}
    """
    windows = _segment_with_vad(wav_path, vad_model)
    if not windows:
        return [], [], {}

    # Extract cam++ embedding per VAD window (inside 0700 tempdir)
    seg_embs: list[tuple[int, int, list[float] | None]] = []
    with tempfile.TemporaryDirectory() as td:
        os.chmod(td, 0o700)
        for idx, (s_ms, e_ms) in enumerate(windows):
            emb = None
            if (e_ms - s_ms) >= 500:
                seg_wav = Path(td) / f"seg_{idx}.wav"
                dur = slice_wav_ms(wav_path, s_ms, e_ms, seg_wav)
                if dur >= 0.45:
                    try:
                        emb = extract_embedding(spk_model, seg_wav)
                    except Exception:
                        emb = None
            seg_embs.append((s_ms, e_ms, emb))

    # Online centroid clustering on L2-normalized cam++ embeddings (pure Python, zero sklearn/umap dep)
    clusters: list[dict] = []  # [{"sum": list[float], "centroid": list[float], "count": int}]
    sentence_info: list[dict] = []
    last_cid = 0
    for s_ms, e_ms, emb in seg_embs:
        if emb is None:
            cid = last_cid
        elif not clusters:
            cid = 0
            clusters.append({"sum": list(emb), "centroid": list(emb), "count": 1})
        else:
            best_cid, best_sim = max(
                ((i, cosine_sim(emb, c["centroid"])) for i, c in enumerate(clusters)),
                key=lambda x: x[1],
            )
            if best_sim >= cluster_threshold:
                cid = best_cid
                c = clusters[cid]
                c["sum"] = [a + b for a, b in zip(c["sum"], emb)]
                c["count"] += 1
                c["centroid"] = l2_normalize(c["sum"])
            else:
                cid = len(clusters)
                clusters.append({"sum": list(emb), "centroid": list(emb), "count": 1})
        last_cid = cid
        sentence_info.append({"start": s_ms, "end": e_ms, "spk": cid})

    spk_map, raw_scores = match_clusters(
        wav_path, sentence_info, spk_model, voiceprints, threshold=threshold
    )

    # Merge consecutive same-speaker windows into clean turns, capped at max_turn_s
    max_turn_ms = int(max_turn_s * 1000)
    turns: list[dict] = []
    speakers: list[str] = []
    for seg in sentence_info:
        spk = spk_map.get(seg["spk"], "Speaker 1")
        if spk not in speakers:
            speakers.append(spk)
        s_ms, e_ms = seg["start"], seg["end"]
        if (
            turns
            and turns[-1]["speaker"] == spk
            and (max(turns[-1]["end_ms"], e_ms) - turns[-1]["start_ms"]) <= max_turn_ms
        ):
            turns[-1]["end_ms"] = max(turns[-1]["end_ms"], e_ms)
        else:
            turns.append({"start_ms": s_ms, "end_ms": e_ms, "speaker": spk})

    named_scores = {spk_map[cid]: round(sc, 3) for cid, sc in raw_scores.items() if cid in spk_map}
    return turns, speakers, named_scores


def extract_embedding(spk_model, wav_path: Path) -> list[float]:
    res = spk_model.generate(input=str(wav_path))
    if not res or "spk_embedding" not in res[0]:
        raise RuntimeError(f"cam++ returned no spk_embedding for {wav_path}")
    emb = res[0]["spk_embedding"]
    if hasattr(emb, "detach"):
        emb = emb.detach().cpu().reshape(-1).tolist()
    else:
        emb = [float(x) for x in emb]
    return l2_normalize([float(x) for x in emb])


def load_voiceprints() -> dict[str, list[float]]:
    """Load all enrolled voiceprints as {name: l2_normalized_embedding}."""
    d = store_dir()
    out: dict[str, list[float]] = {}
    for p in sorted(d.iterdir()):
        if not (p.name.endswith(".json.gpg") or p.name.endswith(".json")):
            continue
        try:
            data = json.loads(vjcrypt.read_text(p))
            name = data["name"]
            emb = l2_normalize([float(x) for x in data["embedding"]])
            out[name] = emb
        except Exception as e:
            print(f"[warn] failed to load voiceprint {p.name}: {e}", file=sys.stderr)
    return out


def save_voiceprint(name: str, samples: list[dict]):
    d = store_dir()
    dim = len(samples[0]["embedding"])
    centroid = [0.0] * dim
    for s in samples:
        for i, v in enumerate(s["embedding"]):
            centroid[i] += v
    centroid = l2_normalize(centroid)
    payload = {
        "name": name,
        "model": "cam++",
        "dim": dim,
        "embedding": centroid,
        "samples": samples,
        "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode()
    if vjcrypt.enabled():
        dest = d / f"{name}.json.gpg"
        vjcrypt.write_atomic(dest, vjcrypt.encrypt_bytes(raw))
    else:
        dest = d / f"{name}.json"
        vjcrypt.write_atomic(dest, raw)
    return dest, centroid


def _extract_wav_segments(wav_path: Path, segments_ms: list[tuple[int, int]],
                          out_wav: Path, max_s: float = 30.0) -> float:
    """Concatenate up to max_s seconds of speech segments from a 16kHz mono PCM wav."""
    with wave.open(str(wav_path), "rb") as rf:
        nch = rf.getnchannels()
        sw = rf.getsampwidth()
        sr = rf.getframerate()
        nframes = rf.getnframes()
        raw_audio = rf.readframes(nframes)

    frame_bytes = nch * sw
    ordered = sorted(segments_ms, key=lambda x: (x[1] - x[0]), reverse=True)
    chunks: list[bytes] = []
    total_frames = 0
    max_frames = int(max_s * sr)
    for start_ms, end_ms in ordered:
        s_f = max(0, min(nframes, int(start_ms * sr / 1000)))
        e_f = max(s_f, min(nframes, int(end_ms * sr / 1000)))
        if e_f <= s_f:
            continue
        take = min(e_f - s_f, max_frames - total_frames)
        if take <= 0:
            break
        chunks.append(raw_audio[s_f * frame_bytes:(s_f + take) * frame_bytes])
        total_frames += take
        if total_frames >= max_frames:
            break

    if total_frames == 0:
        return 0.0

    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(nch)
        wf.setsampwidth(sw)
        wf.setframerate(sr)
        wf.writeframes(b"".join(chunks))
    return total_frames / sr


def match_single_wav(wav_path: Path, spk_model, voiceprints: dict[str, list[float]],
                     threshold: float = DEFAULT_THRESHOLD, default_name: str = "Me") -> tuple[str, float]:
    """Match a single-speaker wav against enrolled voiceprints."""
    if not voiceprints:
        return default_name, 0.0
    try:
        emb = extract_embedding(spk_model, wav_path)
    except Exception:
        return default_name, 0.0
    best_name, best_sim = max(
        ((name, cosine_sim(emb, ref)) for name, ref in voiceprints.items()),
        key=lambda x: x[1],
    )
    if best_sim >= threshold:
        return best_name, best_sim
    return default_name, best_sim


def match_clusters(wav_path: Path, sentence_info: list[dict], spk_model,
                   voiceprints: dict[str, list[float]],
                   threshold: float = DEFAULT_THRESHOLD) -> tuple[dict[int, str], dict[int, float]]:
    """Map FunASR numeric spk cluster IDs to speaker names (enrolled or Speaker N)."""
    cluster_order: list[int] = []
    cluster_segs: dict[int, list[tuple[int, int]]] = {}
    for seg in sentence_info:
        cid = int(seg.get("spk", 0))
        if cid not in cluster_segs:
            cluster_order.append(cid)
            cluster_segs[cid] = []
        s_ms = int(seg.get("start", 0))
        e_ms = int(seg.get("end", 0))
        if e_ms > s_ms:
            cluster_segs[cid].append((s_ms, e_ms))

    cluster_embs: dict[int, list[float]] = {}
    if voiceprints:
        with tempfile.TemporaryDirectory() as td:
            os.chmod(td, 0o700)
            for cid in cluster_order:
                c_wav = Path(td) / f"spk_{cid}.wav"
                dur = _extract_wav_segments(wav_path, cluster_segs[cid], c_wav, max_s=30.0)
                if dur >= 0.5:
                    try:
                        cluster_embs[cid] = extract_embedding(spk_model, c_wav)
                    except Exception:
                        pass

    candidates: list[tuple[float, int, str]] = []
    for cid, emb in cluster_embs.items():
        for name, ref in voiceprints.items():
            sim = cosine_sim(emb, ref)
            if sim >= threshold:
                candidates.append((sim, cid, name))
    candidates.sort(reverse=True)

    assigned: dict[int, str] = {}
    scores: dict[int, float] = {}
    used_names: set[str] = set()
    for sim, cid, name in candidates:
        if cid in assigned or name in used_names:
            continue
        assigned[cid] = name
        scores[cid] = sim
        used_names.add(name)

    unk_idx = 1
    for cid in cluster_order:
        if cid not in assigned:
            assigned[cid] = f"Speaker {unk_idx}"
            unk_idx += 1
            if cid in cluster_embs and voiceprints:
                scores[cid] = max(cosine_sim(cluster_embs[cid], ref) for ref in voiceprints.values())
            else:
                scores[cid] = 0.0
    return assigned, scores


def _audio_to_wav(src: Path, dst_wav: Path, start: float | None = None, end: float | None = None) -> float:
    with tempfile.TemporaryDirectory() as td:
        os.chmod(td, 0o700)
        dec = src
        if src.name.endswith(".gpg"):
            ext = Path(src.name[:-4]).suffix or ".m4a"
            dec = Path(td) / ("in" + ext)
            vjcrypt.decrypt_file(src, dec)
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y"]
        if start is not None:
            cmd += ["-ss", str(start)]
        if end is not None:
            cmd += ["-to", str(end)]
        cmd += ["-i", str(dec), "-ac", "1", "-ar", "16000", str(dst_wav)]
        subprocess.run(cmd, check=True)
    with wave.open(str(dst_wav), "rb") as wf:
        return wf.getnframes() / wf.getframerate()


def cmd_enroll(args):
    spk_model = load_spk_model(args.device)
    d = store_dir()
    existing_samples: list[dict] = []
    if args.append:
        for suffix in (".json.gpg", ".json"):
            cand = d / f"{args.name}{suffix}"
            if cand.exists():
                existing_samples = json.loads(vjcrypt.read_text(cand)).get("samples", [])
                break

    new_samples: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        os.chmod(td, 0o700)
        for i, fp in enumerate(args.files):
            p = Path(fp).expanduser()
            wav = Path(td) / f"s_{i}.wav"
            dur = _audio_to_wav(p, wav, start=args.start, end=args.end)
            emb = extract_embedding(spk_model, wav)
            new_samples.append({
                "source": p.name,
                "dur_s": round(dur, 2),
                "embedding": emb,
            })
            print(f"  enrolled sample: {p.name} ({dur:.1f}s)")

    all_samples = existing_samples + new_samples
    if len(all_samples) >= 2:
        sims = []
        for i in range(len(all_samples)):
            for j in range(i + 1, len(all_samples)):
                sims.append(cosine_sim(all_samples[i]["embedding"], all_samples[j]["embedding"]))
        print(f"  pairwise self-similarity: min={min(sims):.3f}, max={max(sims):.3f}")

    dest, _ = save_voiceprint(args.name, all_samples)
    print(f"saved voiceprint '{args.name}' ({len(all_samples)} samples) -> {dest}")


def cmd_list(_args):
    d = store_dir()
    items = sorted(p for p in d.iterdir() if p.name.endswith((".json.gpg", ".json")))
    if not items:
        print("(no enrolled voiceprints)")
        return
    for p in items:
        data = json.loads(vjcrypt.read_text(p))
        n = len(data.get("samples", []))
        upd = data.get("updated", "?")
        print(f"  {data['name']:12s}  samples={n}  updated={upd}  file={p.name}")


def cmd_remove(args):
    d = store_dir()
    removed = False
    for suffix in (".json.gpg", ".json"):
        cand = d / f"{args.name}{suffix}"
        if cand.exists():
            cand.unlink()
            print(f"removed {cand}")
            removed = True
    if not removed:
        print(f"voiceprint not found: {args.name}", file=sys.stderr)


def main():
    load_env_if_present()
    p = argparse.ArgumentParser(description="Manage encrypted voiceprints for thought-inbox")
    sub = p.add_subparsers(dest="cmd", required=True)

    pe = sub.add_parser("enroll", help="Enroll a speaker from one or more audio files")
    pe.add_argument("name", help="Speaker name, e.g. Me or Alice")
    pe.add_argument("files", nargs="+", help="Audio files (.m4a, .m4a.gpg, .wav, ...)")
    pe.add_argument("--device", default=os.environ.get("VJ_DEVICE", "cuda:0"))
    pe.add_argument("--start", type=float, default=None, help="Optional start time in seconds")
    pe.add_argument("--end", type=float, default=None, help="Optional end time in seconds")
    pe.add_argument("--append", action="store_true", help="Append samples to existing voiceprint")
    pe.set_defaults(func=cmd_enroll)

    pl = sub.add_parser("list", help="List enrolled voiceprints")
    pl.set_defaults(func=cmd_list)

    pr = sub.add_parser("remove", help="Remove a voiceprint")
    pr.add_argument("name")
    pr.set_defaults(func=cmd_remove)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
