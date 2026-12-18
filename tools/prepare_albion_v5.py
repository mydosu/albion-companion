#!/usr/bin/env python3
"""Build the Albion manifests and codec latents of Irodori-TTS v5.

Reads ``tts/irodori-v5/data/albion/albion_v5_labels.json`` (read-only), applies the nine text
corrections that were checked against the recordings with ASR, normalizes the text with the
upstream function, encodes every clip on the CPU with the upstream codec and writes
``train.jsonl`` / ``valid.jsonl`` plus one latent per clip.

The nine corrections are positional and each must match exactly once; a miss stops the run
instead of writing a manifest that no longer matches its audio.

Encoding mirrors ``prepare_manifest.py``: the same ``DACVAECodec.load`` defaults
(deterministic encode, loudness normalized to -16 dB in the codec) and the same
``encode_file`` path (decode, resample to the codec rate, normalize, encode). Only the
dataset layer of that script is skipped: it needs ``datasets``/Hugging Face, which fails on
Windows (upstream issue #68).

Run it with the v5 environment, on the CPU:

    set CUDA_VISIBLE_DEVICES=-1
    tts/irodori-v5/.venv/Scripts/python.exe tools/prepare_albion_v5.py
    tts/irodori-v5/.venv/Scripts/python.exe tools/prepare_albion_v5.py --selftest
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
V5_ROOT = REPO_ROOT / "tts" / "irodori-v5"

DEFAULT_LABELS = REPO_ROOT / "tts" / "irodori-v5" / "data" / "albion" / "albion_v5_labels.json"
DEFAULT_AUDIO_DIR = REPO_ROOT / "tts" / "ref_audio" / "albion"
DEFAULT_OUT_DIR = V5_ROOT / "data" / "albion"

SPEAKER_ID = "albion"
# Held out from training: the same five clips as albion_manifest_rich_v2valid.jsonl.
VALID_KEYS = ("002", "024", "037", "039", "070")

# (clip, text to replace, replacement). The recordings say the replacement, not the label.
FIXES: tuple[tuple[str, str, str], ...] = (
    ("015", "は、はいっ、", "あ、はいっ、"),
    ("026", "先輩であることには変わりは", "先輩であることに変わりは"),
    ("028-b", "うぅ、指揮官との", "指揮官との"),
    # The tail belongs to clip 030-b; [shaky gasp] stays with 030-a.
    ("030-a", "は、はい！うん！", ""),
    ("030-b", "そうですね！", "は、はい！うん！そうですね！"),
    ("044", "（ぺこり", ""),
    ("047", "教えてもらってもいいですけど", "教えてもらったのはいいですけど"),
    ("052-b", "えへへ、指揮官の", "指揮官の"),
    ("074", "あぅ…ごめんなさい", "ごめんなさい"),
)

# Frames per second of audio in a latent; from the codec, restated to avoid importing it.
FRAMES_PER_SECOND = 25
# Allowed distance between num_frames and the clip length, in frames.
FRAME_TOLERANCE = 2


def _fail(message: str) -> None:
    raise SystemExit(f"error: {message}")


def load_labels(path: Path) -> dict[str, dict]:
    if not path.is_file():
        _fail(f"labels not found: {path}")
    with path.open(encoding="utf-8") as labels_file:
        labels = json.load(labels_file)
    if not isinstance(labels, dict) or not labels:
        _fail(f"labels must be a non-empty object of clip -> entry: {path}")
    return labels


def apply_fixes(labels: dict[str, dict]) -> dict[str, str]:
    """Return clip -> corrected tagged text, with every fix applied exactly once."""
    fixed: dict[str, str] = {}
    for clip, entry in labels.items():
        text = entry.get("text_tagged")
        if not isinstance(text, str) or not text:
            _fail(f"{clip}: text_tagged is missing or empty")
        fixed[clip] = text

    for clip, old, new in FIXES:
        if clip not in fixed:
            _fail(f"fix target {clip} is not in the labels")
        hits = fixed[clip].count(old)
        if hits != 1:
            _fail(f"{clip}: expected exactly one {old!r}, found {hits}")
        fixed[clip] = fixed[clip].replace(old, new, 1)
    return fixed


def style_captions(clip: str, entry: dict) -> list[str]:
    ja = entry.get("style_ja")
    en = entry.get("style_en")
    if not isinstance(ja, list) or len(ja) != 3 or not all(isinstance(s, str) and s for s in ja):
        _fail(f"{clip}: style_ja must be three non-empty Japanese captions")
    if not isinstance(en, list) or len(en) != 2 or not all(isinstance(s, str) and s for s in en):
        _fail(f"{clip}: style_en must be two non-empty English captions")
    return list(ja) + list(en)


def import_upstream() -> tuple:
    """The upstream text normalization and codec, imported from the v5 tree."""
    if str(V5_ROOT) not in sys.path:
        sys.path.insert(0, str(V5_ROOT))
    from irodori_tts.text_normalization import normalize_text, strip_annotation_tags

    return normalize_text, strip_annotation_tags


def load_codec(device: str):
    """The codec with the settings ``prepare_manifest.py`` uses (its defaults)."""
    if str(V5_ROOT) not in sys.path:
        sys.path.insert(0, str(V5_ROOT))
    from irodori_tts.codec import DACVAECodec

    return DACVAECodec.load(
        device=device,
        deterministic_encode=True,
        deterministic_decode=True,
        normalize_db=-16.0,
    )


def manifest_row(clip: str, text: str, latent_rel: str, num_frames: int, styles: list[str]) -> dict:
    return {
        "text": text,
        "latent_path": latent_rel,
        "num_frames": num_frames,
        "style_captions": styles,
        "speaker_id": SPEAKER_ID,
    }


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as out_file:
        for row in rows:
            out_file.write(json.dumps(row, ensure_ascii=False) + "\n")


def prepare(args: argparse.Namespace) -> int:
    normalize_text, _strip = import_upstream()
    labels = load_labels(args.labels)
    fixed = apply_fixes(labels)

    clips = list(labels)
    missing_valid = [key for key in VALID_KEYS if key not in fixed]
    if missing_valid:
        _fail(f"validation clips absent from the labels: {missing_valid}")

    audio_paths = {clip: args.audio_dir / f"{clip}.wav" for clip in clips}
    missing_audio = [str(path) for path in audio_paths.values() if not path.is_file()]
    if missing_audio:
        _fail(f"audio missing: {missing_audio}")

    latent_dir = args.out_dir / "latents"
    latent_dir.mkdir(parents=True, exist_ok=True)

    codec = load_codec(args.device)
    print(f"codec: sr={codec.sample_rate} latent_dim={codec.latent_dim} device={codec.device}")

    rows: list[dict] = []
    normalized: dict[str, str] = {}
    changed: list[str] = []
    mismatched: list[str] = []
    for clip in clips:
        raw = fixed[clip]
        text = normalize_text(raw, preserve_tags=True).strip()
        normalized[clip] = text
        if text != raw:
            changed.append(clip)

        latent_path = latent_dir / f"{clip}.pt"
        if not (args.skip_existing and latent_path.is_file()):
            import torch

            latent = codec.encode_file(audio_paths[clip])
            if latent.ndim != 3 or latent.shape[0] != 1:
                _fail(f"{clip}: unexpected latent shape {tuple(latent.shape)}")
            torch.save(latent[0].contiguous(), latent_path)

        num_frames = _latent_frames(latent_path)
        seconds = _wav_seconds(audio_paths[clip])
        delta = abs(num_frames - seconds * FRAMES_PER_SECOND)
        if delta > FRAME_TOLERANCE:
            mismatched.append(f"{clip}: {num_frames} frames vs {seconds * FRAMES_PER_SECOND:.1f}")
        rows.append(
            manifest_row(
                clip,
                text,
                f"latents/{clip}.pt",
                num_frames,
                style_captions(clip, labels[clip]),
            )
        )

    if mismatched:
        _fail("num_frames disagrees with the clip length: " + "; ".join(mismatched))

    train_rows = [row for row, clip in zip(rows, clips, strict=True) if clip not in VALID_KEYS]
    valid_rows = [row for row, clip in zip(rows, clips, strict=True) if clip in VALID_KEYS]
    write_jsonl(args.out_dir / "train.jsonl", train_rows)
    write_jsonl(args.out_dir / "valid.jsonl", valid_rows)

    print(f"clips={len(rows)} train={len(train_rows)} valid={len(valid_rows)}")
    print(f"latents: {latent_dir}")
    print(f"train: {args.out_dir / 'train.jsonl'}")
    print(f"valid: {args.out_dir / 'valid.jsonl'}")
    if changed:
        print(f"normalization changed {len(changed)} of {len(rows)} texts:")
        for clip in changed:
            print(f"  {clip}: {fixed[clip]!r} -> {normalized[clip]!r}")
    else:
        print("normalization changed no text")
    return 0


def _latent_frames(latent_path: Path) -> int:
    import torch

    latent = torch.load(latent_path, map_location="cpu", weights_only=True)
    if latent.ndim != 2:
        _fail(f"{latent_path}: latent must be (frames, dim), got {tuple(latent.shape)}")
    return int(latent.shape[0])


def _wav_seconds(path: Path) -> float:
    import soundfile as sf

    return float(sf.info(str(path)).duration)


def selftest(args: argparse.Namespace) -> int:
    """Check the fixes and the written manifests without encoding anything."""
    normalize_text, strip_annotation_tags = import_upstream()
    labels = load_labels(args.labels)
    fixed = apply_fixes(labels)
    failures: list[str] = []

    total_clips = len(labels)
    if len(VALID_KEYS) != 5:
        failures.append("expected five validation clips")
    missing_valid = [key for key in VALID_KEYS if key not in fixed]
    if missing_valid:
        failures.append(f"validation clips absent from the labels: {missing_valid}")
    expected_train = total_clips - len(VALID_KEYS)

    # Every fix matched exactly once (apply_fixes raises otherwise); the fixes are what
    # makes the text differ from the labels.
    changed = [clip for clip in labels if fixed[clip] != labels[clip]["text_tagged"]]
    expected_changed = {clip for clip, _old, _new in FIXES}
    if set(changed) != expected_changed:
        failures.append(f"fixes changed {sorted(changed)}, expected {sorted(expected_changed)}")

    train_path = args.out_dir / "train.jsonl"
    valid_path = args.out_dir / "valid.jsonl"
    for path in (train_path, valid_path):
        if not path.is_file():
            failures.append(f"missing manifest: {path}")
    if failures:
        return _report(failures)

    train = _read_manifest(train_path, failures)
    valid = _read_manifest(valid_path, failures)
    if len(train) != expected_train:
        failures.append(f"train.jsonl has {len(train)} rows, expected {expected_train}")
    if len(valid) != len(VALID_KEYS):
        failures.append(f"valid.jsonl has {len(valid)} rows, expected {len(VALID_KEYS)}")

    clip_of: dict[str, str] = {}
    for row in train + valid:
        clip = Path(row["latent_path"]).stem
        if clip in clip_of:
            failures.append(f"{clip} appears in both manifests or twice")
        clip_of[clip] = row["latent_path"]
    if len(clip_of) != total_clips:
        failures.append(f"manifests hold {len(clip_of)} distinct clips, expected {total_clips}")
    if {Path(row["latent_path"]).stem for row in valid} != set(VALID_KEYS):
        failures.append("valid.jsonl is not exactly the five held-out clips")

    for row in train + valid:
        clip = Path(row["latent_path"]).stem
        for key in ("text", "latent_path", "num_frames", "style_captions", "speaker_id"):
            if key not in row:
                failures.append(f"{clip}: missing key {key}")
        if "voice_captions" in row:
            failures.append(f"{clip}: voice_captions must not be written")
        if row.get("speaker_id") != SPEAKER_ID:
            failures.append(f"{clip}: speaker_id is {row.get('speaker_id')!r}")
        styles = row.get("style_captions")
        if not isinstance(styles, list) or len(styles) != 5 or any(
            not isinstance(style, str) or not style for style in (styles or [])
        ):
            failures.append(f"{clip}: style_captions must be five non-empty strings")
        if not isinstance(row.get("num_frames"), int) or row["num_frames"] <= 0:
            failures.append(f"{clip}: num_frames is not a positive int")
            continue
        latent_path = args.out_dir / row["latent_path"]
        if not latent_path.is_file():
            failures.append(f"{clip}: latent missing: {latent_path}")
            continue
        frames = _latent_frames(latent_path)
        if frames != row["num_frames"]:
            failures.append(f"{clip}: num_frames {row['num_frames']} != latent {frames} frames")
        seconds = _wav_seconds(args.audio_dir / f"{clip}.wav")
        if abs(frames - seconds * FRAMES_PER_SECOND) > FRAME_TOLERANCE:
            failures.append(
                f"{clip}: {frames} frames vs {seconds * FRAMES_PER_SECOND:.2f} from the wav"
            )
        if clip in fixed:
            expected = normalize_text(fixed[clip], preserve_tags=True).strip()
            if row["text"] != expected:
                failures.append(f"{clip}: manifest text is not the normalized fixed text")
            spoken = strip_annotation_tags(row["text"]).strip()
            plain = normalize_text(strip_annotation_tags(fixed[clip])).strip()
            if spoken != plain:
                failures.append(f"{clip}: text without tags differs from the normalized label")

    return _report(failures)


def _read_manifest(path: Path, failures: list[str]) -> list[dict]:
    rows: list[dict] = []
    with path.open(encoding="utf-8") as manifest:
        for line_number, line in enumerate(manifest, start=1):
            if not line.strip():
                failures.append(f"{path.name}:{line_number} is blank")
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as error:
                failures.append(f"{path.name}:{line_number} is not JSON: {error}")
    return rows


def _report(failures: list[str]) -> int:
    if failures:
        print(f"selftest FAILED ({len(failures)})")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("selftest OK: fixes, row counts, fields, latent frames and texts")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--audio-dir", type=Path, default=DEFAULT_AUDIO_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument(
        "--device",
        default="cpu",
        help="Codec device. The default keeps the GPU free; this step needs no GPU.",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Reuse a latent that is already on disk instead of encoding it again.",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Check the fixes and the written manifests; encodes nothing.",
    )
    args = parser.parse_args()
    return selftest(args) if args.selftest else prepare(args)


if __name__ == "__main__":
    raise SystemExit(main())
