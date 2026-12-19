#!/usr/bin/env python3
"""Build the Jinshi manifests and codec latents of Irodori-TTS v5.

Reuses the helpers of ``prepare_albion_v5.py`` (label loading, style captions, codec defaults,
manifest writers and the frame checks) but reads the Jinshi labels, which carry the official
Japanese text with no inline tags and whole-sentence style captions. Three clips are held out
for validation; the labels need no positional text fixes.

``--labels`` can point at ``jinshi_v5_labels_full.json`` (the ear-relabelled v5 set): pass
``--respect-keep`` to train only the clips whose ``keep`` is true, ``--valid-keys`` to hold
three other clips out, and ``--dump-labels`` to write the filtered labels next to the new
manifests. #111 uses that to build ``data/jinshi_v2`` without touching ``data/jinshi``.

Run it with the v5 environment, on the CPU:

    set CUDA_VISIBLE_DEVICES=-1
    tts/irodori-v5/.venv/Scripts/python.exe tools/prepare_jinshi_v5.py
    tts/irodori-v5/.venv/Scripts/python.exe tools/prepare_jinshi_v5.py --selftest
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
V5_ROOT = REPO_ROOT / "tts" / "irodori-v5"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import prepare_albion_v5 as AB  # noqa: E402

SPEAKER_ID = "jinshi"
DEFAULT_LABELS = V5_ROOT / "data" / "jinshi" / "jinshi_v5_labels.json"
DEFAULT_AUDIO_DIR = REPO_ROOT / "tts" / "ref_audio" / "jinshi"
DEFAULT_OUT_DIR = V5_ROOT / "data" / "jinshi"

# Held out from training: three clean clips (featured quality, 5-12 s, no split).
VALID_KEYS = ("016", "021", "044")


def style_captions(clip: str, entry: dict) -> list[str]:
    return AB.style_captions(clip, entry)


def select_labels(labels: dict[str, dict], args: argparse.Namespace) -> dict[str, dict]:
    """Labels to train on: everything, or only the clips the ear pass kept."""
    if not args.respect_keep:
        return labels
    kept = {clip: entry for clip, entry in labels.items() if entry.get("keep")}
    dropped = sorted(set(labels) - set(kept))
    if not kept:
        AB._fail("--respect-keep dropped every clip")
    if dropped:
        print(f"--respect-keep drops {len(dropped)} clip(s): {', '.join(dropped)}")
    return kept


def valid_keys(args: argparse.Namespace) -> tuple[str, ...]:
    """The held-out clips: the CLI list, or the pinned three of the v5 set."""
    keys = tuple(x.strip() for x in str(args.valid_keys).split(",") if x.strip())
    return keys or VALID_KEYS


def manifest_row(clip: str, text: str, latent_rel: str, num_frames: int, styles: list[str]) -> dict:
    return {
        "text": text,
        "latent_path": latent_rel,
        "num_frames": num_frames,
        "style_captions": styles,
        "speaker_id": SPEAKER_ID,
    }


def prepare(args: argparse.Namespace) -> int:
    normalize_text, _strip = AB.import_upstream()
    labels = select_labels(AB.load_labels(args.labels), args)
    keys = valid_keys(args)
    if args.dump_labels:
        args.dump_labels.parent.mkdir(parents=True, exist_ok=True)
        args.dump_labels.write_text(
            json.dumps(labels, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"labels dump: {args.dump_labels} ({len(labels)} entries)")

    clips = list(labels)
    missing_valid = [key for key in keys if key not in labels]
    if missing_valid:
        AB._fail(f"validation clips absent from the labels: {missing_valid}")

    audio_paths = {clip: args.audio_dir / f"{clip}.wav" for clip in clips}
    missing_audio = [str(path) for path in audio_paths.values() if not path.is_file()]
    if missing_audio:
        AB._fail(f"audio missing: {missing_audio}")

    latent_dir = args.out_dir / "latents"
    latent_dir.mkdir(parents=True, exist_ok=True)

    codec = AB.load_codec(args.device)
    print(f"codec: sr={codec.sample_rate} latent_dim={codec.latent_dim} device={codec.device}")

    rows: list[dict] = []
    normalized: dict[str, str] = {}
    changed: list[str] = []
    mismatched: list[str] = []
    for clip in clips:
        raw = labels[clip].get("text_tagged")
        if not isinstance(raw, str) or not raw:
            AB._fail(f"{clip}: text_tagged is missing or empty")
        text = normalize_text(raw, preserve_tags=True).strip()
        normalized[clip] = text
        if text != raw:
            changed.append(clip)

        latent_path = latent_dir / f"{clip}.pt"
        if not (args.skip_existing and latent_path.is_file()):
            import torch

            latent = codec.encode_file(audio_paths[clip])
            if latent.ndim != 3 or latent.shape[0] != 1:
                AB._fail(f"{clip}: unexpected latent shape {tuple(latent.shape)}")
            torch.save(latent[0].contiguous(), latent_path)

        num_frames = AB._latent_frames(latent_path)
        seconds = AB._wav_seconds(audio_paths[clip])
        delta = abs(num_frames - seconds * AB.FRAMES_PER_SECOND)
        if delta > AB.FRAME_TOLERANCE:
            mismatched.append(f"{clip}: {num_frames} frames vs {seconds * AB.FRAMES_PER_SECOND:.1f}")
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
        AB._fail("num_frames disagrees with the clip length: " + "; ".join(mismatched))

    train_rows = [row for row, clip in zip(rows, clips, strict=True) if clip not in keys]
    valid_rows = [row for row, clip in zip(rows, clips, strict=True) if clip in keys]
    AB.write_jsonl(args.out_dir / "train.jsonl", train_rows)
    AB.write_jsonl(args.out_dir / "valid.jsonl", valid_rows)

    print(f"clips={len(rows)} train={len(train_rows)} valid={len(valid_rows)}")
    print(f"valid clips: {', '.join(keys)}")
    print(f"latents: {latent_dir}")
    print(f"train: {args.out_dir / 'train.jsonl'}")
    print(f"valid: {args.out_dir / 'valid.jsonl'}")
    if changed:
        print(f"normalization changed {len(changed)} of {len(rows)} texts:")
        for clip in changed:
            print(f"  {clip}: {labels[clip]['text_tagged']!r} -> {normalized[clip]!r}")
    else:
        print("normalization changed no text")
    return 0


def selftest(args: argparse.Namespace) -> int:
    """Check the labels and the written manifests without encoding anything."""
    normalize_text, strip_annotation_tags = AB.import_upstream()
    labels = select_labels(AB.load_labels(args.labels), args)
    keys = valid_keys(args)
    failures: list[str] = []

    total_clips = len(labels)
    if len(keys) != 3:
        failures.append("expected three validation clips")
    if len(set(keys)) != 3:
        failures.append("validation clips are not distinct")
    missing_valid = [key for key in keys if key not in labels]
    if missing_valid:
        failures.append(f"validation clips absent from the labels: {missing_valid}")
    expected_train = total_clips - len(keys)

    train_path = args.out_dir / "train.jsonl"
    valid_path = args.out_dir / "valid.jsonl"
    for path in (train_path, valid_path):
        if not path.is_file():
            failures.append(f"missing manifest: {path}")
    if failures:
        return AB._report(failures)

    train = AB._read_manifest(train_path, failures)
    valid = AB._read_manifest(valid_path, failures)
    if len(train) != expected_train:
        failures.append(f"train.jsonl has {len(train)} rows, expected {expected_train}")
    if len(valid) != len(keys):
        failures.append(f"valid.jsonl has {len(valid)} rows, expected {len(keys)}")

    clip_of: dict[str, str] = {}
    for row in train + valid:
        clip = Path(row["latent_path"]).stem
        if clip in clip_of:
            failures.append(f"{clip} appears in both manifests or twice")
        clip_of[clip] = row["latent_path"]
    if len(clip_of) != total_clips:
        failures.append(f"manifests hold {len(clip_of)} distinct clips, expected {total_clips}")
    if {Path(row["latent_path"]).stem for row in valid} != set(keys):
        failures.append("valid.jsonl is not exactly the three held-out clips")

    for clip in labels:
        raw = labels[clip].get("text_tagged")
        if not isinstance(raw, str) or not raw.strip():
            failures.append(f"{clip}: text_tagged is missing or empty")
            continue
        # The v2 labels carry inline style tags on purpose; check they are balanced and
        # that the spoken text they wrap is not empty.
        if raw.count("[") != raw.count("]") or raw.count("<") != raw.count(">"):
            failures.append(f"{clip}: text_tagged has unbalanced tags")
        if not strip_annotation_tags(raw).strip():
            failures.append(f"{clip}: text_tagged is only tags")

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
        frames = AB._latent_frames(latent_path)
        if frames != row["num_frames"]:
            failures.append(f"{clip}: num_frames {row['num_frames']} != latent {frames} frames")
        seconds = AB._wav_seconds(args.audio_dir / f"{clip}.wav")
        if abs(frames - seconds * AB.FRAMES_PER_SECOND) > AB.FRAME_TOLERANCE:
            failures.append(
                f"{clip}: {frames} frames vs {seconds * AB.FRAMES_PER_SECOND:.2f} from the wav"
            )
        if clip in labels:
            expected = normalize_text(labels[clip]["text_tagged"], preserve_tags=True).strip()
            if row["text"] != expected:
                failures.append(f"{clip}: manifest text is not the normalized label text")
            spoken = strip_annotation_tags(row["text"]).strip()
            plain = normalize_text(strip_annotation_tags(labels[clip]["text_tagged"])).strip()
            if spoken != plain:
                failures.append(f"{clip}: text without tags differs from the normalized label")

    return AB._report(failures)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    parser.add_argument("--audio-dir", type=Path, default=DEFAULT_AUDIO_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--respect-keep", action="store_true",
                        help="Train only the labels whose 'keep' is true (the ear pass).")
    parser.add_argument("--valid-keys", default="",
                        help="Comma separated held-out clips; default: the pinned three.")
    parser.add_argument("--dump-labels", type=Path, default=None,
                        help="Write the (filtered) labels this run uses to this path.")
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
        help="Check the labels and the written manifests; encodes nothing.",
    )
    args = parser.parse_args()
    return selftest(args) if args.selftest else prepare(args)


if __name__ == "__main__":
    raise SystemExit(main())
