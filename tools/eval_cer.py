"""Measure recognition accuracy on your own corrected lecture: character error rate (CER).

    python tools/eval_cer.py lecture.m4a reference.txt [--mode auto_cjk_en] [--engine auto|sensevoice-small|large-v3-turbo]

reference.txt is the transcript you corrected by hand (one or more lines, any punctuation). Run it before
and after changing clean-up rules, sentence settings or glossaries: a lower CER is better. Punctuation,
spaces and letter case are ignored; Traditional Chinese is folded to Simplified.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_PUNCT = re.compile(r"[\s\u3000、。，,．.!?！？…・「」『』《》〈〉（）()\[\]【】:：;；\"'“”‘’\-—~～]")


def normalize(text: str) -> str:
    try:
        import zhconv

        text = zhconv.convert(text, "zh-cn")
    except Exception:
        pass
    return _PUNCT.sub("", text).lower()


def edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def cer(hypothesis: str, reference: str) -> float:
    ref, hyp = normalize(reference), normalize(hypothesis)
    return edit_distance(hyp, ref) / max(1, len(ref))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("audio")
    ap.add_argument("reference")
    ap.add_argument("--mode", default="auto_cjk_en", help="language mode: auto_cjk_en | ja | zh | en")
    ap.add_argument("--engine", default="auto")
    ap.add_argument("--out", default="", help="also write the recognised text to this file")
    args = ap.parse_args(argv)

    os.environ.setdefault("CLASSSCRIBE_NO_AUTOLOAD", "1")
    from backend.settings import settings
    from backend.transcriber import DecodeOptions, engine

    t0 = time.time()
    engine.load(settings.get("compute_mode"), args.engine)
    print(f"engine: {engine.info['model']} ({engine.info['device']}) loaded in {time.time() - t0:.1f}s")
    lines: list[str] = []
    t0 = time.time()
    duration, primary = engine.transcribe_file(
        args.audio,
        DecodeOptions(language_mode=args.mode, simplify_zh=settings.get("simplify_zh"), domains=settings.get("glossary_domains")),
        lambda cur, total, res, start, end: res is not None and lines.append(res.text),
    )
    took = time.time() - t0
    hyp = "\n".join(lines)
    ref = Path(args.reference).read_text(encoding="utf-8-sig")
    if args.out:
        Path(args.out).write_text(hyp + "\n", encoding="utf-8")
    score = cer(hyp, ref)
    print(f"audio {duration / 60:.1f} min, decoded in {took:.0f}s ({duration / max(took, 0.01):.1f}× real time), language {primary}")
    print(f"CER {score * 100:.2f}%  ({len(normalize(ref))} reference characters)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
