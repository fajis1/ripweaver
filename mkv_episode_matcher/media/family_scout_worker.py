"""Standalone worker executed inside the isolated Local Vision Scout runtime.

Scores JPEG frame paths using NudeNet v3 ONNX CPU without logging filenames,
paths, or image bytes.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

FLAGGED_CLASSES = frozenset({
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "FEMALE_BREAST_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "ANUS_EXPOSED",
    "FEMALE_GENITALIA_COVERED",
    "FEMALE_BREAST_COVERED",
    "BUTTOCKS_COVERED",
})


def _score_manifest(manifest_path: Path, threshold: float) -> list[dict[str, object]]:
    from nudenet import NudeDetector

    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("Scout manifest must be a JSON list of frame paths")
    detector = NudeDetector()
    hits: list[dict[str, object]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item:
            continue
        frame_path = Path(item)
        if not frame_path.is_file():
            continue
        detections = detector.detect(str(frame_path))
        best_score = 0.0
        best_label = ""
        for det in detections if isinstance(detections, list) else []:
            if not isinstance(det, dict):
                continue
            label = str(det.get("class") or "")
            score = det.get("score")
            if (
                label in FLAGGED_CLASSES
                and isinstance(score, int | float)
                and not isinstance(score, bool)
                and float(score) >= threshold
                and float(score) > best_score
            ):
                best_score = float(score)
                best_label = label
        if best_score > 0.0:
            hits.append({
                "index": idx,
                "score": round(best_score, 4),
                "label": best_label.lower(),
            })
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--prefetch", action="store_true")
    parser.add_argument("--score-manifest", type=Path, default=None)
    parser.add_argument("--threshold", type=float, default=0.45)
    args = parser.parse_args(argv)

    if args.check:
        import nudenet  # noqa: F401
        import onnxruntime  # noqa: F401

        sys.stdout.write(json.dumps({"ok": True}) + "\n")
        return 0
    if args.prefetch:
        from nudenet import NudeDetector

        NudeDetector()
        sys.stdout.write(json.dumps({"ok": True, "prefetched": True}) + "\n")
        return 0
    if args.score_manifest is not None:
        hits = _score_manifest(args.score_manifest, max(0.05, min(0.99, args.threshold)))
        sys.stdout.write(json.dumps(hits) + "\n")
        return 0
    parser.error("Specify --check, --prefetch, or --score-manifest")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
