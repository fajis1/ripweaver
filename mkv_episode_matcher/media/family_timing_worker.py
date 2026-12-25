"""Standalone timing process for the optional CrisperWhisper and Nyra runtime."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

CRISPER_MODEL = "nyralabs/CrisperWhisper2.0_small"
CRISPER_REVISION = "bcaecf0a584a1f600d8897fe6032b9e2e56429a7"
NYRA_MODEL = "nyralabs/nyra_forced_aligner_en"


def _token(word: str) -> str:
    return re.sub(r"[^\w']", "", word.casefold().replace("’", "'"))


def _load_models(snapshot: Path | None):
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import espeakng_loader
    import torch
    from crisperwhisper import CrisperWhisperModel
    from huggingface_hub import snapshot_download
    from nyra_align import Aligner

    os.environ["PHONEMIZER_ESPEAK_LIBRARY"] = espeakng_loader.get_library_path()
    os.environ["ESPEAK_DATA_PATH"] = espeakng_loader.get_data_path()
    torch.set_num_threads(4)
    if snapshot is None:
        snapshot = Path(
            snapshot_download(
                CRISPER_MODEL,
                revision=CRISPER_REVISION,
                local_files_only=True,
            )
        )
    return (
        CrisperWhisperModel(
            str(snapshot), backend="transformers", device="cpu", compute_type="float32"
        ),
        Aligner(device="cpu"),
    )


def _refine(words: list[dict], aligned: list, duration: float) -> None:
    original = [_token(row["text"]) for row in words]
    refined = [_token(row.word) for row in aligned]
    proposed: dict[int, tuple[float, float]] = {}
    for before, after, count in SequenceMatcher(
        None, original, refined, autojunk=False
    ).get_matching_blocks():
        for offset in range(count):
            word = words[before + offset]
            match = aligned[after + offset]
            coordinates = float(match.start), float(match.end)
            if (
                original[before + offset]
                and 0 <= coordinates[0] < coordinates[1] <= duration
                and abs(coordinates[0] - word["start"]) <= 0.65
                and abs(coordinates[1] - word["end"]) <= 0.65
            ):
                proposed[before + offset] = coordinates
    for index, (start, end) in proposed.items():
        # Accept only when the match stays inside the recognized neighbors' bounds.
        if index and proposed.get(index - 1, (0, words[index - 1]["end"]))[1] > start:
            continue
        if (
            index + 1 < len(words)
            and proposed.get(index + 1, (words[index + 1]["start"], 0))[0] < end
        ):
            continue
        words[index].update(start=start, end=end, aligned=True)


def _transcribe(audio: Path, model, aligner) -> list[dict]:
    import soundfile

    info = soundfile.info(audio)
    if info.samplerate != 16000 or info.channels != 1 or not 0 < info.duration <= 130:
        raise ValueError("Expected one bounded mono 16 kHz segment")
    result = model.transcribe(
        str(audio), language="en", mode="verbatim", word_timestamps=True
    )
    words = []
    for word in result.words or []:
        start, end = float(word.start), float(word.end)
        text = str(word.word).strip()
        if not text or not math.isfinite(start) or not math.isfinite(end):
            continue
        start = max(0.0, min(info.duration, start))
        end = max(start, min(info.duration, end))
        words.append({"text": text, "start": start, "end": end, "aligned": False})
    words.sort(key=lambda row: row["start"])
    if words:
        aligned = aligner.align(str(audio), " ".join(row["text"] for row in words))
        _refine(words, aligned.words, info.duration)
    return words


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--prefetch", action="store_true")
    args = parser.parse_args()
    if args.check or args.prefetch:
        from importlib.metadata import version

        from huggingface_hub import snapshot_download

        for package in (
            "crisperwhisper",
            "nyra-forced-aligner",
            "soundfile",
            "espeakng-loader",
            "torch",
        ):
            version(package)
        if args.snapshot is None:
            snapshot_download(
                CRISPER_MODEL, revision=CRISPER_REVISION, local_files_only=args.check
            )
        elif not (args.snapshot / "config.json").is_file():
            raise ValueError("Missing CrisperWhisper model configuration")
        snapshot_download(NYRA_MODEL, local_files_only=args.check)
        return
    model, aligner = _load_models(args.snapshot)
    # One child keeps the models warm for all audio chunks. Results go only
    # to caller-owned files; standard streams can be discarded.
    for line in sys.stdin:
        request = json.loads(line)
        audio = Path(request["wav"])
        output = Path(request["out"])
        words = _transcribe(audio, model, aligner)
        partial = output.with_suffix(".partial.json")
        with partial.open("x", encoding="utf-8") as stream:
            json.dump(words, stream, ensure_ascii=False, allow_nan=False)
        partial.rename(output)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(type(error).__name__, file=sys.stderr)
        sys.exit(1)
