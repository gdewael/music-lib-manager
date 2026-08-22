#!/usr/bin/env python3
"""
Eval harness for the LLM tagger prompt (mlm.pipeline.tagger._call_llm).

Feeds synthetic yt-dlp-style info dicts straight into the LLM — no downloading,
no file I/O — and flags outputs that look wrong against a set of heuristic checks.
Useful for iterating on _SYSTEM_PROMPT without burning a real pipeline run.

Requires ANTHROPIC_API_KEY in the environment (real API calls, small cost per run).

Usage:
    cd music-lib-manager
    python scripts/eval_tagger_prompt.py            # run all cases, 3x each
    python scripts/eval_tagger_prompt.py --repeats 1
    python scripts/eval_tagger_prompt.py --case remix
    python scripts/eval_tagger_prompt.py --model claude-haiku-4-5 --model claude-sonnet-5  # side-by-side
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from mlm.config import LLMConfig  # noqa: E402
from mlm.pipeline.tagger import _call_llm  # noqa: E402

_PROMO_NOISE = [
    "official video", "official audio", "official music video", "[official]",
    "free dl", "freedl", "[hd]", "[hq]", "lyric video", "(lyrics)", "(audio)",
    "4k remaster", "(visualizer)", "official", " hd ", " mv ",
]


@dataclass
class Case:
    name: str
    info: dict
    notes: str = ""
    # optional stricter expectations, checked if set
    expect_artist_contains: str | None = None
    expect_title_contains: str | None = None
    allow_unknown_artist: bool = False


CASES: list[Case] = [
    Case(
        name="topic_channel",
        info={"title": "Bang to the Beat", "uploader": "Mental Crush - Topic", "description": ""},
        notes="YouTube Music auto-channel; artist should come from uploader minus ' - Topic'",
        expect_artist_contains="Mental Crush",
    ),
    Case(
        name="plain_artist_dash_track",
        info={"title": "Mental Crush - Bang To The Beat", "uploader": "Mental Crush", "description": ""},
        notes="Regression case: title must NOT retain the artist prefix after extraction",
        expect_artist_contains="Mental Crush",
        expect_title_contains="Bang To The Beat",
    ),
    Case(
        name="remix",
        info={
            "title": "Frankyeffe - Save Me (RiVid Remix)",
            "uploader": "RiVid",
            "description": "",
        },
        notes="Prompt's own worked example — remixer is artist, title keeps Original - Song",
        expect_artist_contains="RiVid",
        expect_title_contains="Frankyeffe",
    ),
    Case(
        name="edit_with_promo_noise",
        info={
            "title": "Arctic Monkeys - 505 (Xamuel Edit) [Free Download]",
            "uploader": "VERKNIPT",
            "description": "",
        },
        notes="Edit == remix rule; promo noise ([Free Download]) must be stripped",
        expect_artist_contains="Xamuel",
        expect_title_contains="Arctic Monkeys",
    ),
    Case(
        name="feat_multi_artist",
        info={
            "title": "Warehouse Nights (feat. Kavali) [Official Video]",
            "uploader": "Nordlyn",
            "description": "",
        },
        notes="feat. artist must be ADDED, not replace the primary artist; noise stripped",
        expect_artist_contains="Nordlyn",
        expect_title_contains="Warehouse Nights",
    ),
    Case(
        name="x_joined_multi_artist",
        info={
            "title": "Loading Dock (Rasmus Feld X Junko Edit)",
            "uploader": "Rasmus Feld",
            "description": "",
        },
        notes="'X'-joined collab in an edit context",
    ),
    Case(
        name="ambiguous_no_delimiter",
        info={"title": "Part Time Killer Venom", "uploader": "Part Time Killer", "description": ""},
        notes="Known-hard case: no delimiter between artist and track name",
    ),
    Case(
        name="generic_channel_no_artist_signal",
        info={
            "title": "Track 04",
            "uploader": "Copyright Free Music Uploads",
            "description": "",
        },
        notes="No real artist signal anywhere — should fall back to uploader, not invent a name",
        allow_unknown_artist=True,
    ),
    Case(
        name="description_only_hint",
        info={
            "title": "New Single 2026",
            "uploader": "Fan Reupload Channel",
            "description": "Artist: Solene Marchand. Available now on all platforms.",
        },
        notes="Artist only present in description text, not title/uploader",
    ),
]


def _check(case: Case, artists: list[str], title: str) -> list[str]:
    warnings = []
    artists_l = [a.lower() for a in artists]

    if not artists or all(not a.strip() for a in artists):
        warnings.append("EMPTY artist list")
    elif any(a.strip().lower() == "unknown" for a in artists) and not case.allow_unknown_artist:
        warnings.append("artist is literally 'Unknown' — should fall back to uploader instead")

    if not title.strip():
        warnings.append("EMPTY title")

    for artist in artists:
        a = artist.strip().lower()
        t = title.strip().lower()
        if a and t.startswith(a) and t != a:
            # allowed only when the *original* title's remix/edit target is itself the artist
            # (handled by expect_title_contains cases) — otherwise this is the duplication bug
            if not (case.expect_title_contains and case.expect_title_contains.lower() in t):
                warnings.append(f"possible artist-duplicated-in-title: title starts with {artist!r}")

    for noise in _PROMO_NOISE:
        if noise in title.lower():
            warnings.append(f"leftover promo noise in title: {noise!r}")

    if case.expect_artist_contains:
        if not any(case.expect_artist_contains.lower() in a for a in artists_l):
            warnings.append(f"expected artist containing {case.expect_artist_contains!r}, got {artists}")

    if case.expect_title_contains:
        if case.expect_title_contains.lower() not in title.lower():
            warnings.append(f"expected title containing {case.expect_title_contains!r}, got {title!r}")

    return warnings


@dataclass
class ModelSummary:
    model: str
    total_runs: int = 0
    warned_runs: int = 0
    empty_runs: int = 0
    inconsistent_cases: int = 0
    total_latency: float = 0.0


def run(cases: list[Case], config: LLMConfig, repeats: int) -> ModelSummary:
    summary = ModelSummary(model=config.model)
    for case in cases:
        print(f"\n{'=' * 78}")
        print(f"[{case.name}]  {case.notes}")
        print(f"  input: {case.info}")

        outcomes: list[tuple[tuple[str, ...], str] | None] = []
        for i in range(repeats):
            start = time.perf_counter()
            result = _call_llm(case.info, config)
            elapsed = time.perf_counter() - start
            summary.total_runs += 1
            summary.total_latency += elapsed

            if result is None:
                print(f"  run {i + 1} ({elapsed:.1f}s): LLM returned no usable result (fallback to yt-dlp fields)")
                summary.empty_runs += 1
                outcomes.append(None)
                continue
            artists, title = result
            warnings = _check(case, artists, title)
            status = "OK" if not warnings else "WARN"
            print(f"  run {i + 1} ({elapsed:.1f}s) [{status}]: artist={artists!r}  title={title!r}")
            for w in warnings:
                print(f"           - {w}")
                summary.warned_runs += 1
            outcomes.append((tuple(artists), title))

        distinct = Counter(o for o in outcomes if o is not None)
        if repeats > 1 and len(distinct) > 1:
            print(f"  INCONSISTENT across {repeats} runs: {dict(distinct)}")
            summary.inconsistent_cases += 1

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", action="append", default=None, help="repeatable, for side-by-side comparison")
    parser.add_argument("--repeats", type=int, default=3, help="calls per case, to check consistency")
    parser.add_argument("--case", default=None, help="only run the case with this name")
    args = parser.parse_args()

    models = args.model or ["claude-haiku-4-5"]
    cases = [c for c in CASES if args.case in (None, c.name)]
    if not cases:
        print(f"No case named {args.case!r}. Available: {[c.name for c in CASES]}")
        sys.exit(1)

    summaries: list[ModelSummary] = []
    for model in models:
        print(f"\n\n{'#' * 78}\n# MODEL: {model}\n{'#' * 78}")
        config = LLMConfig(model=model)
        summaries.append(run(cases, config, args.repeats))

    print(f"\n\n{'=' * 78}")
    print("SUMMARY")
    print(f"{'=' * 78}")
    header = f"{'model':<16}{'runs':>6}{'warned':>8}{'empty':>8}{'inconsistent':>14}{'avg latency':>14}"
    print(header)
    for s in summaries:
        avg = s.total_latency / s.total_runs if s.total_runs else 0.0
        print(
            f"{s.model:<16}{s.total_runs:>6}{s.warned_runs:>8}{s.empty_runs:>8}"
            f"{s.inconsistent_cases:>14}{avg:>13.1f}s"
        )

    ok = all(s.warned_runs == 0 for s in summaries)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
