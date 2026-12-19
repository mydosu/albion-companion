#!/usr/bin/env python3
"""Build the v5 manifests, labels and codec latents of one speaker from its manifest.

Reuses the helpers of ``prepare_albion_v5.py`` (label loading, style captions, codec
defaults, manifest writers and the frame checks). The input is the per-speaker clip
manifest written by the voice crawl (``tts/irodori-v5/data/<id>/manifest.jsonl``): one
row per clip with ``file`` (relative to the data directory), ``text_ja`` (the official
Japanese text), ``category``, ``duration_s``, ``sample_rate`` and the quality metrics.

The labels file (``<id>_v5_labels.json``) is generated here, not hand written:
``text_tagged`` is the official text with no inline tags, and ``style_ja`` (3) /
``style_en`` (2) are whole-sentence captions of the clip category. Three whole dialogue
clips of 5-12 s are held out for validation by the fixed rule below; the clips of the
reference audio of ``tts/ref_audio/<id>`` never become validation clips.

Sample rate and channel count are left to the codec: ``encode_file`` mixes to mono and
resamples to the codec rate, the same path ``prepare_albion_v5.py`` uses.

Run it with the v5 environment, on the CPU:

    set CUDA_VISIBLE_DEVICES=-1
    tts/irodori-v5/.venv/Scripts/python.exe tools/prepare_speaker_v5.py --id aemeath
    tts/irodori-v5/.venv/Scripts/python.exe tools/prepare_speaker_v5.py --id aemeath --selftest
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

# Whole-sentence captions per clip category: three Japanese, two English, no inline tags.
CATEGORY_STYLES: dict[str, dict[str, list[str]]] = {
    "dialogue": {
        "style_ja": [
            "落ち着いた自然な声で、丁寧に",
            "穏やかでやわらかい口調で、はっきり丁寧に伝える",
            "無理のない自然な速さで、相手に語りかけるように",
        ],
        "style_en": [
            "A calm, natural, polite delivery at a measured, unhurried pace.",
            "calm, natural, polite, gentle, clear articulation",
        ],
    },
    "monologue": {
        "style_ja": [
            "静かに独り言のように、落ち着いて",
            "少し声をひそめて、考えを確かめるように呟く",
            "ゆっくり、間をとりながら語りかけるように",
        ],
        "style_en": [
            "A quiet, introspective delivery murmured to herself at a slow, even pace.",
            "soft, introspective, thoughtful, unhurried, quiet",
        ],
    },
    "battle": {
        "style_ja": [
            "戦いの中で、力強くはっきりと言い切る",
            "気迫のある強い声で、歯切れよく短く",
            "相手に負けないよう、よく通る声で圧をかけるように",
        ],
        "style_en": [
            "A forceful, commanding combat delivery: strong projection, crisp and driven.",
            "forceful, battle-ready, crisp, commanding, energetic",
        ],
    },
    "intimate": {
        "style_ja": [
            "親しみを込めて、柔らかく近い距離感で",
            "甘やかすように、やさしく響かせる",
            "ゆったりと、相手に寄り添う声で",
        ],
        "style_en": [
            "A warm, affectionate, close delivery with a gentle, soothing tone.",
            "warm, intimate, affectionate, gentle, relaxed",
        ],
    },
    "breath": {
        "style_ja": [
            "短い息遣いを、そのまま自然に",
            "息を漏らすように、小さくやわらかく",
            "音を伸ばさず、息のままに呟く",
        ],
        "style_en": [
            "A short, breathy utterance, natural and unforced, with a soft sigh.",
            "breathy, soft, short, natural",
        ],
    },
}

# Validation rule: a whole (unsplit) dialogue clip of 5-12 s that is not a reference clip,
# with asr_recall >= 0.9 and spk_sim >= 0.8, ranked by asr_recall then spk_sim then file
# name; the first three are held out. VALID_CLIPS pins the outcome of that rule.
VALID_SECONDS = (5.0, 12.0)
VALID_MIN_ASR_RECALL = 0.9
VALID_MIN_SPK_SIM = 0.8
VALID_CLIPS: dict[str, tuple[str, ...]] = {
    "aemeath": ("076", "071", "077"),
    "velina": ("432", "331", "118"),
}
VALID_COUNT = 3
SPLIT_MARKER = "由长条切分"

# Sample rate the codec encodes at; other rates are resampled by encode_file.
CODEC_RATE = 48000


def _fail(message: str) -> None:
    raise SystemExit(f"error: {message}")


def load_manifest(path: Path) -> list[dict]:
    """Rows of the clip manifest, in file order, with the required fields checked."""
    if not path.is_file():
        _fail(f"manifest not found: {path}")
    rows: list[dict] = []
    with path.open(encoding="utf-8") as manifest:
        for line_number, line in enumerate(manifest, start=1):
            if not line.strip():
                _fail(f"{path}:{line_number} is blank")
            try:
                row = json.loads(line)
            except json.JSONDecodeError as error:
                _fail(f"{path}:{line_number} is not JSON: {error}")
            if not isinstance(row, dict):
                _fail(f"{path}:{line_number} is not an object")
            for key in ("file", "text_ja", "category", "duration_s", "sample_rate"):
                if key not in row:
                    _fail(f"{path}:{line_number} is missing {key}")
            rows.append(row)
    if not rows:
        _fail(f"{path} is empty")
    return rows


def clip_key(row: dict) -> str:
    return Path(row["file"]).stem


def build_labels(rows: list[dict]) -> dict[str, dict]:
    """clip -> label entry; the text is the official one and the captions follow the category."""
    labels: dict[str, dict] = {}
    for row in rows:
        clip = clip_key(row)
        if clip in labels:
            _fail(f"{clip}: the manifest holds the clip twice")
        text = row.get("text_ja")
        if not isinstance(text, str) or not text.strip():
            _fail(f"{clip}: text_ja is missing or empty")
        if any(char in text for char in "[]<>"):
            _fail(f"{clip}: text_ja carries inline tags: {text!r}")
        if text != text.strip():
            _fail(f"{clip}: text_ja has leading or trailing whitespace")
        category = row.get("category")
        styles = CATEGORY_STYLES.get(category)
        if styles is None:
            _fail(f"{clip}: category {category!r} has no style captions")
        source = row.get("text_source") or "official"
        labels[clip] = {
            "text_tagged": text,
            "style_ja": list(styles["style_ja"]),
            "style_en": list(styles["style_en"]),
            "category": category,
            "confidence": "high",
            "note": f"官方日文原文（{source}）；整句风格按 category={category} 归类，未标句内语气标签。",
        }
    return labels


def valid_candidates(rows: list[dict], ref_clips: set[str]) -> list[str]:
    """Clips the validation rule allows, best first."""
    allowed = []
    for row in rows:
        if row.get("category") != "dialogue":
            continue
        clip = clip_key(row)
        if clip in ref_clips:
            continue
        if SPLIT_MARKER in (row.get("note") or ""):
            continue
        seconds = float(row["duration_s"])
        if not VALID_SECONDS[0] <= seconds <= VALID_SECONDS[1]:
            continue
        if float(row.get("asr_recall") or 0.0) < VALID_MIN_ASR_RECALL:
            continue
        if float(row.get("spk_sim") or 0.0) < VALID_MIN_SPK_SIM:
            continue
        allowed.append(row)
    allowed.sort(key=lambda row: (-float(row.get("asr_recall") or 0.0),
                                  -float(row.get("spk_sim") or 0.0),
                                  row["file"]))
    return [clip_key(row) for row in allowed]


def reference_clips(ref_dir: Path) -> set[str]:
    """Clip keys of the reference audio files (``ref01_051.wav`` -> ``051``)."""
    if not ref_dir.is_dir():
        return set()
    keys = set()
    for path in sorted(ref_dir.glob("*.wav")):
        key = path.stem.split("_")[-1]
        if key:
            keys.add(key)
    return keys


def select_valid(rows: list[dict], speaker_id: str, ref_clips: set[str]) -> tuple[str, ...]:
    """The held-out clips: the pinned tuple of this speaker, checked against the rule."""
    ranked = valid_candidates(rows, ref_clips)
    if len(ranked) < VALID_COUNT:
        _fail(f"only {len(ranked)} clips pass the validation rule: {ranked}")
    picked = tuple(ranked[:VALID_COUNT])
    pinned = VALID_CLIPS.get(speaker_id)
    if pinned is not None and tuple(pinned) != picked:
        _fail(f"{speaker_id}: the rule picks {picked} but VALID_CLIPS pins {pinned}")
    return picked


def write_labels(path: Path, labels: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(labels, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def manifest_row(clip: str, text: str, latent_rel: str, num_frames: int, styles: list[str],
                 speaker_id: str) -> dict:
    return {
        "text": text,
        "latent_path": latent_rel,
        "num_frames": num_frames,
        "style_captions": styles,
        "speaker_id": speaker_id,
    }


def prepare(args: argparse.Namespace) -> int:
    normalize_text, _strip = AB.import_upstream()
    rows_in = load_manifest(args.manifest)
    rows_in = sorted(rows_in, key=lambda row: clip_key(row))
    labels = build_labels(rows_in)
    clips = list(labels)
    valid_keys = select_valid(rows_in, args.id, reference_clips(args.ref_dir))

    audio_paths = {clip: args.data_dir / row["file"] for row, clip in zip(rows_in, clips,
                                                                        strict=True)}
    missing_audio = [str(path) for path in audio_paths.values() if not path.is_file()]
    if missing_audio:
        _fail(f"audio missing: {missing_audio}")

    write_labels(args.labels, labels)
    print(f"labels: {args.labels} ({len(labels)} entries)")

    latent_dir = args.out_dir / "latents"
    latent_dir.mkdir(parents=True, exist_ok=True)

    codec = AB.load_codec(args.device)
    print(f"codec: sr={codec.sample_rate} latent_dim={codec.latent_dim} device={codec.device}")

    manifest_rows: list[dict] = []
    changed: list[str] = []
    mismatched: list[str] = []
    resampled: list[str] = []
    for row, clip in zip(rows_in, clips, strict=True):
        raw = labels[clip]["text_tagged"]
        text = normalize_text(raw, preserve_tags=True).strip()
        if text != raw:
            changed.append(clip)

        latent_path = latent_dir / f"{clip}.pt"
        if not (args.skip_existing and latent_path.is_file()):
            import torch

            latent = codec.encode_file(audio_paths[clip])
            if latent.ndim != 3 or latent.shape[0] != 1:
                _fail(f"{clip}: unexpected latent shape {tuple(latent.shape)}")
            torch.save(latent[0].contiguous(), latent_path)

        num_frames = AB._latent_frames(latent_path)
        seconds = AB._wav_seconds(audio_paths[clip])
        delta = abs(num_frames - seconds * AB.FRAMES_PER_SECOND)
        if delta > AB.FRAME_TOLERANCE:
            mismatched.append(f"{clip}: {num_frames} frames vs {seconds * AB.FRAMES_PER_SECOND:.1f}")
        if int(row["sample_rate"]) != CODEC_RATE:
            resampled.append(f"{clip}:{row['sample_rate']}")
        manifest_rows.append(
            manifest_row(
                clip,
                text,
                f"latents/{clip}.pt",
                num_frames,
                AB.style_captions(clip, labels[clip]),
                args.id,
            )
        )

    if mismatched:
        _fail("num_frames disagrees with the clip length: " + "; ".join(mismatched))

    train_rows = [row for row, clip in zip(manifest_rows, clips, strict=True)
                  if clip not in valid_keys]
    valid_rows = [row for row, clip in zip(manifest_rows, clips, strict=True)
                  if clip in valid_keys]
    AB.write_jsonl(args.out_dir / "train.jsonl", train_rows)
    AB.write_jsonl(args.out_dir / "valid.jsonl", valid_rows)

    category_counts = []
    for category in CATEGORY_STYLES:
        count = sum(1 for row in rows_in if row["category"] == category)
        if count:
            category_counts.append(f"{category}={count}")
    print(f"clips={len(manifest_rows)} train={len(train_rows)} valid={len(valid_rows)}")
    print(f"valid clips: {', '.join(valid_keys)}")
    print("categories: " + ", ".join(category_counts))
    print(f"latents: {latent_dir}")
    print(f"train: {args.out_dir / 'train.jsonl'}")
    print(f"valid: {args.out_dir / 'valid.jsonl'}")
    if resampled:
        print(f"resampled by the codec ({len(resampled)}): {', '.join(resampled)}")
    else:
        print(f"all clips are {CODEC_RATE} Hz")
    if changed:
        print(f"normalization changed {len(changed)} of {len(manifest_rows)} texts:")
        for clip in changed:
            print(f"  {clip}: {labels[clip]['text_tagged']!r} -> "
                  f"{normalize_text(labels[clip]['text_tagged'], preserve_tags=True).strip()!r}")
    else:
        print("normalization changed no text")
    return 0


def selftest(args: argparse.Namespace) -> int:
    """Check the labels and the written manifests without encoding anything."""
    normalize_text, strip_annotation_tags = AB.import_upstream()
    rows_in = sorted(load_manifest(args.manifest), key=lambda row: clip_key(row))
    labels = build_labels(rows_in)
    failures: list[str] = []
    valid_keys = select_valid(rows_in, args.id, reference_clips(args.ref_dir))
    total_clips = len(labels)

    if len(valid_keys) != VALID_COUNT:
        failures.append(f"expected {VALID_COUNT} validation clips, got {len(valid_keys)}")
    if len(set(valid_keys)) != VALID_COUNT:
        failures.append("validation clips are not distinct")

    labels_path = args.labels
    if not labels_path.is_file():
        failures.append(f"missing labels file: {labels_path}")
    else:
        try:
            written = json.loads(labels_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            written = None
            failures.append(f"labels file is not JSON: {error}")
        if written is not None and written != labels:
            failures.append("labels file differs from the labels the manifest generates")

    train_path = args.out_dir / "train.jsonl"
    valid_path = args.out_dir / "valid.jsonl"
    for path in (train_path, valid_path):
        if not path.is_file():
            failures.append(f"missing manifest: {path}")
    if failures:
        return _report(failures)

    expected_train = total_clips - VALID_COUNT
    train = AB._read_manifest(train_path, failures)
    valid = AB._read_manifest(valid_path, failures)
    if len(train) != expected_train:
        failures.append(f"train.jsonl has {len(train)} rows, expected {expected_train}")
    if len(valid) != VALID_COUNT:
        failures.append(f"valid.jsonl has {len(valid)} rows, expected {VALID_COUNT}")

    clip_of: dict[str, str] = {}
    for row in train + valid:
        clip = Path(row["latent_path"]).stem
        if clip in clip_of:
            failures.append(f"{clip} appears in both manifests or twice")
        clip_of[clip] = row["latent_path"]
    if len(clip_of) != total_clips:
        failures.append(f"manifests hold {len(clip_of)} distinct clips, expected {total_clips}")
    if {Path(row["latent_path"]).stem for row in valid} != set(valid_keys):
        failures.append("valid.jsonl is not exactly the held-out clips")

    audio_of = {clip_key(row): args.data_dir / row["file"] for row in rows_in}
    for clip, entry in labels.items():
        raw = entry.get("text_tagged")
        if not isinstance(raw, str) or not raw:
            failures.append(f"{clip}: text_tagged is missing or empty")
            continue
        if any(char in raw for char in "[]<>"):
            failures.append(f"{clip}: text_tagged carries inline tags")
        if entry.get("category") not in CATEGORY_STYLES:
            failures.append(f"{clip}: category {entry.get('category')!r} has no captions")

    for row in train + valid:
        clip = Path(row["latent_path"]).stem
        for key in ("text", "latent_path", "num_frames", "style_captions", "speaker_id"):
            if key not in row:
                failures.append(f"{clip}: missing key {key}")
        if "voice_captions" in row:
            failures.append(f"{clip}: voice_captions must not be written")
        if row.get("speaker_id") != args.id:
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
        if clip not in audio_of:
            failures.append(f"{clip}: no audio in the manifest")
            continue
        if not audio_of[clip].is_file():
            failures.append(f"{clip}: audio missing: {audio_of[clip]}")
            continue
        seconds = AB._wav_seconds(audio_of[clip])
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

    return _report(failures)


def _report(failures: list[str]) -> int:
    if failures:
        print(f"selftest FAILED ({len(failures)})")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("selftest OK: labels, row counts, fields, latent frames and texts")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--id", required=True, help="Speaker id (data/<id>/ and outputs/<id>_*).")
    parser.add_argument("--manifest", type=Path, default=None,
                        help="Clip manifest; default: data/<id>/manifest.jsonl.")
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="Base of the manifest 'file' paths; default: data/<id>.")
    parser.add_argument("--out-dir", type=Path, default=None,
                        help="Manifest and latent output; default: data/<id>.")
    parser.add_argument("--labels", type=Path, default=None,
                        help="Labels file to write; default: <out-dir>/<id>_v5_labels.json.")
    parser.add_argument("--ref-dir", type=Path, default=None,
                        help="Reference audio dir; default: ref_audio/<id>.")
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
    data_dir = V5_ROOT / "data" / args.id
    args.data_dir = args.data_dir or data_dir
    args.out_dir = args.out_dir or data_dir
    args.manifest = args.manifest or data_dir / "manifest.jsonl"
    args.labels = args.labels or args.out_dir / f"{args.id}_v5_labels.json"
    args.ref_dir = args.ref_dir or REPO_ROOT / "tts" / "ref_audio" / args.id
    return selftest(args) if args.selftest else prepare(args)


if __name__ == "__main__":
    raise SystemExit(main())
