"""Standalone timing process for the optional CrisperWhisper and Nyra runtime."""

from __future__ import annotations

import argparse
import gc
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


def _configure_runtime() -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    import torch

    torch.set_num_threads(4)


def _load_crisper(snapshot: Path | None):
    _configure_runtime()
    from crisperwhisper import CrisperWhisperModel
    from huggingface_hub import snapshot_download

    if snapshot is None:
        snapshot = Path(
            snapshot_download(
                CRISPER_MODEL,
                revision=CRISPER_REVISION,
                local_files_only=True,
            )
        )
    return CrisperWhisperModel(
        str(snapshot), backend="transformers", device="cpu", compute_type="float32"
    )


def _load_aligner():
    _configure_runtime()
    import espeakng_loader
    from nyra_align import Aligner

    os.environ["PHONEMIZER_ESPEAK_LIBRARY"] = espeakng_loader.get_library_path()
    os.environ["ESPEAK_DATA_PATH"] = espeakng_loader.get_data_path()
    return Aligner(device="cpu")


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
        # Use the timestamps actually in the result. A neighboring proposal
        # may be rejected, leaving a different interval in place.
        if index and words[index - 1]["end"] > start:
            continue
        if index + 1 < len(words) and words[index + 1]["start"] < end:
            continue
        words[index].update(start=start, end=end, aligned=True)


def _write_stage(path: Path | None, stage: str) -> None:
    if path is not None:
        try:
            path.write_text(stage, encoding="utf-8")
        except OSError:
            pass


def _segment_duration(audio: Path) -> float:
    import soundfile

    info = soundfile.info(audio)
    if info.samplerate != 16000 or info.channels != 1 or not 0 < info.duration <= 130:
        raise ValueError("Expected one bounded mono 16 kHz segment")
    return float(info.duration)


def _align_and_refine(
    audio: Path,
    words: list[dict],
    aligner,
    duration: float,
    mark,
) -> None:
    if aligner is not None and any(_token(row["text"]) for row in words):
        mark("align")
        aligned = aligner.align(str(audio), " ".join(row["text"] for row in words))
        mark("refine")
        _refine(words, getattr(aligned, "words", None) or [], duration)


def _transcribe(
    audio: Path,
    model,
    aligner=None,
    *,
    stage_path: Path | None = None,
    state: dict[str, object] | None = None,
) -> list[dict]:
    def mark(stage: str) -> None:
        if state is not None:
            state["stage"] = stage
        _write_stage(stage_path, stage)

    mark("audio")
    duration = _segment_duration(audio)
    mark("transcribe")
    try:
        result = model.transcribe(
            str(audio), language="en", mode="verbatim", word_timestamps=True
        )
    except ValueError as exc:
        message = str(exc)
        if "max_target_positions" not in message and "decoder_input_ids" not in message:
            raise
        # CrisperWhisper continuation context can overflow Whisper's 448-token
        # decoder limit on repetitive audio; retry without cross-window context.
        result = model.transcribe(
            str(audio),
            language="en",
            mode="verbatim",
            word_timestamps=True,
            longform_strategy="chunked_lcs",
        )
    words = []
    for word in result.words or []:
        raw_text = getattr(word, "word", None)
        raw_start = getattr(word, "start", None)
        raw_end = getattr(word, "end", None)
        if raw_text is None or raw_start is None or raw_end is None:
            continue
        try:
            start, end = float(raw_start), float(raw_end)
        except (TypeError, ValueError):
            continue
        text = str(raw_text).strip()
        if not text or not math.isfinite(start) or not math.isfinite(end):
            continue
        start = max(0.0, min(duration, start))
        end = max(start, min(duration, end))
        words.append({"text": text, "start": start, "end": end, "aligned": False})
    words.sort(key=lambda row: row["start"])
    if state is not None:
        state["word_count"] = len(words)
    _align_and_refine(audio, words, aligner, duration, mark)
    return words


def _align_words(
    audio: Path,
    raw_words: list[dict],
    aligner,
    *,
    stage_path: Path | None = None,
    state: dict[str, object] | None = None,
) -> list[dict]:
    """Tighten already recognized words within one short clip."""

    def mark(stage: str) -> None:
        if state is not None:
            state["stage"] = stage
        _write_stage(stage_path, stage)

    mark("audio")
    duration = _segment_duration(audio)
    words = []
    previous = 0.0
    for row in raw_words:
        text = str(row["text"]).strip()
        start, end = float(row["start"]), float(row["end"])
        if not text or not math.isfinite(start) or not math.isfinite(end):
            raise ValueError("Invalid recognized word")
        start = max(0.0, min(duration, start))
        end = max(start, min(duration, end))
        if start < previous:
            raise ValueError("Recognized words are out of order")
        previous = start
        words.append({
            "text": text,
            "start": start,
            "end": end,
            "aligned": bool(row.get("aligned", False)),
        })
    if state is not None:
        state["word_count"] = len(words)
    _align_and_refine(audio, words, aligner, duration, mark)
    return words


def _handle_request(request: dict, loaded: dict, snapshot: Path | None, **kwargs):
    audio = Path(request["wav"])
    mode = request.get("mode", "transcribe")
    if mode == "transcribe":
        want_align = bool(request.get("align", False))
        if loaded["model"] is None:
            loaded["model"] = _load_crisper(snapshot)
        if want_align and loaded["aligner"] is None:
            loaded["aligner"] = _load_aligner()
        aligner = loaded["aligner"] if want_align else None
        return _transcribe(audio, loaded["model"], aligner, **kwargs)
    if mode == "align":
        if loaded["aligner"] is None:
            loaded["aligner"] = _load_aligner()
        return _align_words(audio, request["words"], loaded["aligner"], **kwargs)
    raise ValueError("Unsupported timing worker mode")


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
    # One child keeps whichever models were requested warm. CrisperWhisper and
    # Nyra load lazily, so a first-pass transcription never loads the aligner.
    # Results go only to caller-owned files; standard streams can be discarded.
    loaded: dict[str, object] = {"model": None, "aligner": None}
    for line in sys.stdin:
        request = json.loads(line)
        output = Path(request["out"])
        stage_path = output.with_suffix(".stage")
        error_path = output.with_suffix(".error.json")
        state: dict[str, object] = {"stage": "audio", "word_count": 0}
        try:
            words = _handle_request(
                request, loaded, args.snapshot, stage_path=stage_path, state=state
            )
            state["stage"] = "write"
            _write_stage(stage_path, "write")
            partial = output.with_suffix(".partial.json")
            with partial.open("x", encoding="utf-8") as stream:
                json.dump(words, stream, ensure_ascii=False, allow_nan=False)
            partial.rename(output)
        except Exception as error:
            try:
                error_path.write_text(
                    json.dumps({
                        "stage": state["stage"],
                        "error": type(error).__name__,
                        "word_count": state["word_count"],
                    }),
                    encoding="utf-8",
                )
            except OSError:
                pass
            raise
        gc.collect()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(type(error).__name__, file=sys.stderr)
        sys.exit(1)
