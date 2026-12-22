#!/usr/bin/env python3
"""Ingest voice recordings (local ASR + speaker diarization + voiceprint matching)
and direct text/Markdown notes into daily Markdown journals (encrypted at rest
when VJ_GPG_RECIPIENT is set).

Backends (loaded lazily only when audio files are present):
  - funasr     (default): paraformer-zh + fsmn-vad + ct-punc + cam++ multi-speaker diarization
  - mlx        (Apple Silicon): mlx-audio native STT (Qwen3-ASR / MiMo-V2.5-ASR / etc.);
               <30s solo notes run zero-heavy-dep, >=30s long audio lazily invokes cam++ diarization
  - openai-api (zero heavy deps): OpenAI-compatible POST /v1/audio/transcriptions
               (SGLang-Omni / sglang_omni_mlx / vLLM / OpenAI Audio API) + optional cam++ diarization
  - whisper    (optional): faster-whisper (great for English / multilingual solo notes)

Usage:
    # Process inbox/ (recommended via local/run_transcribe.sh):
    python local/process.py --backend mlx --mlx-model mlx-community/Qwen3-ASR-1.7B-8bit
    python local/process.py --backend openai-api --openai-base-url http://127.0.0.1:8000/v1
    python local/process.py --backend funasr --device cuda:0

    # Re-process all archived items (backs up journal/ first):
    python local/process.py --backend mlx --retranscribe-archive

    # Fill only archived items missing from journal/:
    python local/process.py --backend mlx --fill-missing-archive

Layout under $VJ_DATA:
    inbox/                      new uploads (*.m4a/.md/.txt or *.gpg)
    archive/YYYY/MM/<file>      items after ingest (stays encrypted if GPG is on)
    journal/YYYY/YYYY-MM-DD.md  daily Markdown journal (.md.gpg if GPG is on)
    failed/                     files that could not be processed
"""
from __future__ import annotations
import argparse
import dataclasses
import fcntl
import inspect
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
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
DEFAULT_MLX_MODEL = os.environ.get("VJ_MLX_MODEL", "mlx-community/Qwen3-ASR-1.7B-8bit")
DEFAULT_MLX_LANGUAGE = os.environ.get("VJ_MLX_LANGUAGE", "") or None
DEFAULT_MLX_MAX_TOKENS = int(os.environ.get("VJ_MLX_MAX_TOKENS", "2048"))
DEFAULT_MLX_HOTWORDS = os.environ.get("VJ_MLX_HOTWORDS", "")
DEFAULT_OPENAI_BASE_URL = os.environ.get("VJ_OPENAI_BASE_URL", "http://127.0.0.1:8000/v1")
DEFAULT_OPENAI_MODEL = os.environ.get("VJ_OPENAI_MODEL", "Qwen/Qwen3-ASR-1.7B")
DEFAULT_OPENAI_TIMEOUT = float(os.environ.get("VJ_OPENAI_TIMEOUT", "300"))
DEFAULT_DIARIZE_MODE = os.environ.get("VJ_DIARIZE", "auto")


@dataclasses.dataclass
class BackendConfig:
    backend: str = "funasr"
    device: str = "cuda:0"
    mlx_model: str = DEFAULT_MLX_MODEL
    mlx_language: str | None = DEFAULT_MLX_LANGUAGE
    mlx_max_tokens: int = DEFAULT_MLX_MAX_TOKENS
    mlx_hotwords: list[str] = dataclasses.field(default_factory=list)
    openai_base_url: str = DEFAULT_OPENAI_BASE_URL
    openai_api_key: str = ""
    openai_model: str = DEFAULT_OPENAI_MODEL
    openai_timeout: float = DEFAULT_OPENAI_TIMEOUT
    diarize: str = DEFAULT_DIARIZE_MODE


class LazyDiarizer:
    """Lazily loads fsmn-vad + cam++ + voiceprints only when needed (e.g. >=30s audio)."""

    def __init__(self, device: str):
        self.device = device
        self.loaded = False
        self.available = False
        self.vad_model = None
        self.spk_model = None
        self.vp_db: dict[str, list[float]] = {}

    def ensure_loaded(self) -> bool:
        if self.loaded:
            return self.available
        self.loaded = True
        try:
            diar_dev = self.device
            if diar_dev == "auto":
                diar_dev = "cpu"
            self.vad_model = voiceprints.load_vad_model(diar_dev)
            self.spk_model = voiceprints.load_spk_model(diar_dev)
            self.vp_db = voiceprints.load_voiceprints()
            self.available = True
        except Exception as e:
            print(
                f"[warn] cam++ diarizer unavailable ({e}); falling back to single-speaker ASR",
                file=sys.stderr,
            )
            self.available = False
        return self.available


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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Authorization Bearer tokens are never forwarded cross-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"Refused HTTP {code} redirect to preserve credentials", headers, fp
        )


def _reject_json_constant(token: str):
    raise ValueError(f"non-standard JSON constant: {token}")


def _resolve_openai_transcriptions_url(base_url: str) -> str:
    raw = base_url.strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
        _ = parsed.port
    except ValueError:
        raise ValueError("Invalid VJ_OPENAI_BASE_URL (malformed URL)") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid VJ_OPENAI_BASE_URL (must be http or https with host)")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("VJ_OPENAI_BASE_URL must not contain embedded userinfo credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("VJ_OPENAI_BASE_URL must not contain query or fragment")
    if (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            and os.environ.get("VJ_ALLOW_INSECURE_HTTP") != "1"):
        raise ValueError("Remote VJ_OPENAI_BASE_URL requires HTTPS unless VJ_ALLOW_INSECURE_HTTP=1")
    path = parsed.path.rstrip("/")
    if path.endswith("/audio/transcriptions"):
        final_path = path
    elif path.endswith("/v1"):
        final_path = path + "/audio/transcriptions"
    else:
        final_path = path + "/v1/audio/transcriptions"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, final_path, "", ""))


def _transcribe_openai_wav(cfg: BackendConfig, wav_path: Path) -> str:
    """POST a 16kHz mono wav to an OpenAI-compatible /v1/audio/transcriptions endpoint."""
    endpoint = _resolve_openai_transcriptions_url(cfg.openai_base_url)
    boundary = "----ThoughtInboxBoundary" + secrets.token_hex(12)
    wav_bytes = wav_path.read_bytes()

    parts: list[bytes] = []

    def add_field(name: str, value: str):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )

    add_field("model", cfg.openai_model)
    add_field("response_format", "json")
    if cfg.mlx_language:
        add_field("language", cfg.mlx_language)

    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n".encode("utf-8")
        + wav_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json",
    }
    if cfg.openai_api_key:
        headers["Authorization"] = f"Bearer {cfg.openai_api_key}"

    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=cfg.openai_timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuntimeError(f"openai-api unexpected HTTP {status} from {endpoint}")
            raw_bytes = resp.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"openai-api HTTP {e.code} ({e.reason}) from {endpoint}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"openai-api connection error to {endpoint}: {e.reason}") from e

    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise RuntimeError(f"openai-api returned invalid UTF-8 response from {endpoint}") from e

    if not raw.strip():
        raise RuntimeError(f"openai-api returned empty response body from {endpoint}")
    try:
        payload = json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as e:
        raise RuntimeError(f"openai-api returned invalid JSON response from {endpoint}") from e
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        raise RuntimeError(f"openai-api JSON response missing string 'text' field from {endpoint}")
    return payload["text"].strip()


def _transcribe_mlx_wav(cfg: BackendConfig, mlx_model, wav_path: Path) -> str:
    """Run an mlx-audio STT model on a 16kHz mono wav file and return plain text."""
    params = inspect.signature(mlx_model.generate).parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict = {}
    if "max_tokens" in params or accepts_kwargs:
        kwargs["max_tokens"] = cfg.mlx_max_tokens
    if "verbose" in params:
        kwargs["verbose"] = False
    if cfg.mlx_language and ("language" in params or accepts_kwargs):
        kwargs["language"] = cfg.mlx_language
    if cfg.mlx_hotwords and "hotwords" in params:
        kwargs["hotwords"] = cfg.mlx_hotwords

    res = mlx_model.generate(str(wav_path), **kwargs)
    if isinstance(res, list):
        return " ".join(
            (getattr(item, "text", str(item)) or "").strip() for item in res
        ).strip()
    if hasattr(res, "text"):
        return (res.text or "").strip()
    return str(res).strip()


def load_models(cfg: BackendConfig):
    if cfg.backend == "openai-api":
        # Validate URL early; no heavy local model loaded.
        _resolve_openai_transcriptions_url(cfg.openai_base_url)
        return None, LazyDiarizer(cfg.device), {}

    if cfg.backend == "mlx":
        from mlx_audio.stt import load as mlx_stt_load
        asr_model = mlx_stt_load(cfg.mlx_model)
        return asr_model, LazyDiarizer(cfg.device), {}

    if cfg.backend == "whisper":
        from faster_whisper import WhisperModel
        w_dev = "cuda" if cfg.device.startswith("cuda") else "cpu"
        compute_type = "float16" if w_dev == "cuda" else "int8"
        return WhisperModel(WHISPER_MODEL, device=w_dev, compute_type=compute_type), LazyDiarizer(cfg.device), {}

    from funasr import AutoModel
    funasr_kwargs = {
        "model": "paraformer-zh",
        "vad_model": "fsmn-vad",
        "punc_model": "ct-punc",
        "device": cfg.device,
        "disable_update": True,
    }
    if cfg.diarize != "off":
        funasr_kwargs["spk_model"] = "cam++"
    asr_model = AutoModel(**funasr_kwargs)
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

    if cfg.diarize == "off":
        return asr_model, None, {}
    spk_model = voiceprints.load_spk_model(cfg.device)
    vp_db = voiceprints.load_voiceprints()
    return asr_model, spk_model, vp_db


def _transcribe_single_wav(cfg: BackendConfig, asr_model, wav: Path) -> str:
    if cfg.backend == "mlx":
        return _transcribe_mlx_wav(cfg, asr_model, wav)
    if cfg.backend == "openai-api":
        return _transcribe_openai_wav(cfg, wav)
    if cfg.backend == "whisper":
        segments, _ = asr_model.transcribe(str(wav), vad_filter=True)
        return " ".join(s.text.strip() for s in segments if s.text.strip()).strip()
    raise ValueError(f"Unsupported backend for single-wav transcription: {cfg.backend}")


def _transcribe_bounded_wav(cfg: BackendConfig, asr_model, wav: Path, dur: float, td: str,
                            max_chunk_s: float = 45.0) -> str:
    """Transcribe wav directly, slicing into <=max_chunk_s chunks when long to protect LLM-ASR context."""
    if dur <= max_chunk_s:
        return _transcribe_single_wav(cfg, asr_model, wav)
    total_ms = int(round(dur * 1000))
    chunk_ms = int(round(max_chunk_s * 1000))
    chunks: list[str] = []
    cur = 0
    idx = 0
    while cur < total_ms:
        nxt = min(total_ms, cur + chunk_ms)
        c_wav = Path(td) / f"chunk_{idx}.wav"
        if voiceprints.slice_wav_ms(wav, cur, nxt, c_wav) >= 0.25:
            piece = _transcribe_single_wav(cfg, asr_model, c_wav)
            if piece:
                chunks.append(piece)
        cur = nxt
        idx += 1
    return "\n\n".join(chunks).strip()


def _transcribe_with_optional_diarize(
    cfg: BackendConfig, asr_model, diarizer: LazyDiarizer, wav: Path, dur: float,
    embedded_dt: datetime | None, td: str,
) -> dict:
    """Run modern ASR (mlx / openai-api / whisper) with on-demand cam++ diarization."""
    want_diarize = (
        cfg.diarize == "always"
        or (cfg.diarize == "auto" and dur >= DIARIZE_MIN_S)
    )

    if not want_diarize or not diarizer.ensure_loaded():
        text = _transcribe_bounded_wav(cfg, asr_model, wav, dur, td)
        return {
            "text": text,
            "dur": dur,
            "embedded_dt": embedded_dt,
            "speakers": [DEFAULT_SPEAKER],
            "turns": 1 if text else 0,
            "scores": {},
        }

    # Diarize via fsmn-vad + cam++ clustering -> transcribe each speaker turn
    turns_meta, speakers, named_scores = voiceprints.diarize_wav(
        wav, diarizer.vad_model, diarizer.spk_model, diarizer.vp_db
    )
    if not turns_meta or len(speakers) <= 1:
        label = speakers[0] if speakers else DEFAULT_SPEAKER
        if not speakers:
            label, sim = voiceprints.match_single_wav(
                wav, diarizer.spk_model, diarizer.vp_db, default_name=DEFAULT_SPEAKER
            )
            named_scores = {label: round(sim, 3)}
        # Still slice long single-speaker audio if > 45s to keep LLM-ASR context bounded
        if turns_meta and dur > 45.0:
            chunks: list[str] = []
            for idx, t in enumerate(turns_meta):
                t_wav = Path(td) / f"turn_{idx}.wav"
                if voiceprints.slice_wav_ms(wav, t["start_ms"], t["end_ms"], t_wav) >= 0.25:
                    piece = _transcribe_single_wav(cfg, asr_model, t_wav)
                    if piece:
                        chunks.append(piece)
            text = "\n\n".join(chunks).strip()
        else:
            text = _transcribe_bounded_wav(cfg, asr_model, wav, dur, td)
        return {
            "text": text,
            "dur": dur,
            "embedded_dt": embedded_dt,
            "speakers": [label],
            "turns": 1 if text else 0,
            "scores": named_scores,
        }

    # Multi-speaker turns: slice each turn in the 0700 tempdir (with slight safe padding
    # clamped against neighbor midpoints so trailing syllables aren't clipped)
    total_ms = int(round(dur * 1000))
    pad_ms = 120
    merged_turns: list[tuple[str, str]] = []
    seen_speakers: list[str] = []
    for idx, t in enumerate(turns_meta):
        prev_end = turns_meta[idx - 1]["end_ms"] if idx > 0 else 0
        next_start = turns_meta[idx + 1]["start_ms"] if idx + 1 < len(turns_meta) else total_ms
        s_ms = max(0, max(t["start_ms"] - pad_ms, (prev_end + t["start_ms"]) // 2 if idx > 0 else 0))
        e_ms = min(total_ms, min(t["end_ms"] + pad_ms, (t["end_ms"] + next_start) // 2 if idx + 1 < len(turns_meta) else total_ms))
        t_wav = Path(td) / f"turn_{idx}.wav"
        if voiceprints.slice_wav_ms(wav, s_ms, e_ms, t_wav) < 0.25:
            continue
        piece = _transcribe_single_wav(cfg, asr_model, t_wav)
        if not piece:
            continue
        spk = t["speaker"]
        if spk not in seen_speakers:
            seen_speakers.append(spk)
        if merged_turns and merged_turns[-1][0] == spk:
            merged_turns[-1] = (spk, _join_text(merged_turns[-1][1], piece))
        else:
            merged_turns.append((spk, piece))

    if not merged_turns:
        return {
            "text": "",
            "dur": dur,
            "embedded_dt": embedded_dt,
            "speakers": [DEFAULT_SPEAKER],
            "turns": 0,
            "scores": named_scores,
        }
    if len(seen_speakers) == 1:
        return {
            "text": "".join(txt for _, txt in merged_turns),
            "dur": dur,
            "embedded_dt": embedded_dt,
            "speakers": seen_speakers,
            "turns": 1,
            "scores": named_scores,
        }
    body = "\n\n".join(f"**[{spk}]**: {txt}" for spk, txt in merged_turns)
    return {
        "text": body,
        "dur": dur,
        "embedded_dt": embedded_dt,
        "speakers": seen_speakers,
        "turns": len(merged_turns),
        "scores": named_scores,
    }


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


def transcribe(cfg: BackendConfig, asr_model, spk_model, vp_db: dict[str, list[float]], audio: Path) -> dict:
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

        if cfg.backend in ("mlx", "openai-api", "whisper"):
            return _transcribe_with_optional_diarize(
                cfg, asr_model, spk_model, wav, dur, embedded_dt, td
            )

        res = asr_model.generate(input=str(wav), batch_size_s=300)
        sinfo = res[0].get("sentence_info") if (res and isinstance(res[0], dict)) else None
        raw_text = "".join(r.get("text", "") for r in res).strip()

        if cfg.diarize == "off" or dur < DIARIZE_MIN_S or not sinfo:
            if cfg.diarize == "off":
                label, sim = DEFAULT_SPEAKER, 0.0
            else:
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


def retranscribe_archive(root: Path, cfg: BackendConfig, *, allow_partial=False):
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
    has_audio = any(payload_ext(f) in AUDIO_EXT for f in files)
    asr_model, spk_model, vp_db = load_models(cfg) if has_audio else (None, None, {})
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
            info = transcribe(cfg, asr_model, spk_model, vp_db, f)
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

    if failed and (not allow_partial or not ok):
        print(
            f"ABORT: {failed} archived files failed; keeping existing journal/ untouched",
            file=sys.stderr,
        )
        return 1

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

    # Rename the original in place so legacy plaintext is never copied.
    backup_dir = None
    if journal_dir.exists():
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
        backup_dir = root / f"journal.bak-{stamp}"
        os.chmod(journal_dir, 0o700)
        journal_dir.rename(backup_dir)
    try:
        new_journal.rename(journal_dir)
    except OSError:
        if backup_dir:
            backup_dir.rename(journal_dir)
        raise
    if backup_dir:
        print(f"backed up existing journal/ -> {backup_dir}")
    print(f"DONE: ok={ok}/{len(files)}, failed={failed}, multi_speaker={multi}, days={len(by_day)}")
    return int(failed > 0)


def fill_missing_archive(root: Path, cfg: BackendConfig):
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
    asr_model, spk_model, vp_db = load_models(cfg) if has_audio else (None, None, {})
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
            info = transcribe(cfg, asr_model, spk_model, vp_db, f)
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
    return int(failed > 0)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--backend", choices=["funasr", "whisper", "mlx", "openai-api"],
                   default=os.environ.get("VJ_BACKEND", "funasr"))
    p.add_argument("--device", default=os.environ.get("VJ_DEVICE", "cuda:0"),
                   help="Device for FunASR/Whisper/CAM++ diarizer (e.g. cuda:0, mps, cpu)")
    p.add_argument("--mlx-model", default=DEFAULT_MLX_MODEL,
                   help="HuggingFace repo or local dir for --backend mlx (e.g. mlx-community/Qwen3-ASR-1.7B-8bit)")
    p.add_argument("--mlx-language", default=DEFAULT_MLX_LANGUAGE,
                   help="Optional language hint for mlx / openai-api (e.g. zh, en; omit for auto)")
    p.add_argument("--mlx-max-tokens", type=int, default=DEFAULT_MLX_MAX_TOKENS,
                   help="Max generation tokens for --backend mlx")
    p.add_argument("--mlx-hotwords", default=DEFAULT_MLX_HOTWORDS,
                   help="Optional comma-separated domain hotwords for mlx models that support hotwords")
    p.add_argument("--openai-base-url", default=DEFAULT_OPENAI_BASE_URL,
                   help="Base URL for --backend openai-api (e.g. http://127.0.0.1:8000/v1 for SGLang-Omni)")
    p.add_argument("--openai-model", default=DEFAULT_OPENAI_MODEL,
                   help="Model name sent to POST /v1/audio/transcriptions")
    p.add_argument("--diarize", choices=["auto", "always", "off"], default=DEFAULT_DIARIZE_MODE,
                   help="Speaker diarization mode: auto (>=VJ_DIARIZE_MIN_S), always, or off")
    p.add_argument("--retranscribe-archive", "--rebuild", action="store_true",
                   help="Back up journal/ and re-process all files in archive/")
    p.add_argument("--fill-missing-archive", action="store_true",
                   help="Process only archived files missing from journal/ and merge")
    p.add_argument("--allow-partial-rebuild", action="store_true",
                   help="Replace the entire journal with successful entries even on failure")
    a = p.parse_args()
    try:
        vjcrypt.enabled()
        if a.backend == "openai-api":
            _resolve_openai_transcriptions_url(a.openai_base_url)
    except (RuntimeError, ValueError) as exc:
        p.error(str(exc))

    hotwords = [w.strip() for w in (a.mlx_hotwords or "").split(",") if w.strip()]
    cfg = BackendConfig(
        backend=a.backend,
        device=a.device,
        mlx_model=a.mlx_model,
        mlx_language=a.mlx_language,
        mlx_max_tokens=a.mlx_max_tokens,
        mlx_hotwords=hotwords,
        openai_base_url=a.openai_base_url,
        openai_api_key=os.environ.get("VJ_OPENAI_API_KEY", ""),
        openai_model=a.openai_model,
        openai_timeout=DEFAULT_OPENAI_TIMEOUT,
        diarize=a.diarize,
    )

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
        return retranscribe_archive(root, cfg, allow_partial=a.allow_partial_rebuild)
    if a.fill_missing_archive:
        return fill_missing_archive(root, cfg)

    files = sorted(f for f in inbox.iterdir()
                   if f.is_file() and not f.name.startswith(".") and payload_ext(f) in SUPPORTED_EXT)
    if not files:
        return
    has_audio = any(payload_ext(f) in AUDIO_EXT for f in files)
    asr_model, spk_model, vp_db = load_models(cfg) if has_audio else (None, None, {})
    failed = 0
    for f in files:
        try:
            if is_text_payload(f):
                info = ingest_text(f)
                when = recorded_at(f)
            else:
                info = transcribe(cfg, asr_model, spk_model, vp_db, f)
                when = resolve_recorded_at(f, info["embedded_dt"])
            dest = archive(f, when, root)
        except Exception as e:
            failed += 1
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
            failed += 1
            print(
                f"JOURNAL WRITE FAILED for archived {dest.relative_to(root)}: {e} "
                "(file safely archived; re-run with --fill-missing-archive to recover)",
                file=sys.stderr,
            )
    return int(failed > 0)


if __name__ == "__main__":
    sys.exit(main())
