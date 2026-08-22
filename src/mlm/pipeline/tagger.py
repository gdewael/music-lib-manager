from __future__ import annotations

import json
import os
from pathlib import Path

import anthropic
from loguru import logger
from mutagen import File as MutagenFile
from mutagen.id3 import ID3Tags
from pydantic import BaseModel

from ..config import LLMConfig


class _TagResult(BaseModel):
    artist: list[str]
    title: str

_SYSTEM_PROMPT = """\
You extract clean music metadata from YouTube/SoundCloud video info.

ARTIST — check in this order:
1. If the title mentions Remix/Edit/Bootleg/Rework/Flip anywhere, find who's credited for it (a
   parenthetical like "(X Remix)", or "X Edit - Song" / "Song - X Edit"). That person is the
   artist — even if it's not the uploader, regardless of word order. BUT genre/style words
   (Schranz, Trance, HardTechno, House, Techno, Hardstyle, Jumpstyle, Bassline, DnB, etc.) are
   NEVER a person's name — if the credited "name" is only a genre word, or no name is given at
   all, use the uploader instead (do not apply rule 2 below in this case).
2. Else (no remix/edit language anywhere in the title) if the title is "Name - Track", Name is
   the artist — even if the uploader is a different label/blog/channel reposting it.
3. Else use the uploader (strip a trailing " - Topic" — that's a YouTube Music auto-channel).
4. "feat. X" / "ft. X": X is ADDITIONAL, appended to the array — never a replacement for the
   artist found above. Other multi-artist joiners (x/X/&/comma) also split into separate entries.

TITLE — two cases:
- Remix/Edit found via rule 1 above, AND the title also names a DIFFERENT original artist/song
  (e.g. "Frankyeffe - Save Me (RiVid Remix)" where RiVid is the artist you extracted): keep that
  original artist and song exactly as given, only reduce the credit itself to a bare tag:
  "Frankyeffe - Save Me (Remix)". Never drop the leading original-artist name.
- Otherwise: just the track name, Title Case (skip: a an the and but or for nor on at to by in
  of up), promo noise stripped ((Official Video), [HD], (FREE DL), (Lyrics), (Prod. X), catalog/
  release numbers, label acronyms). Do NOT add a "(Remix)"/"(Edit)" tag unless the input actually
  says remix/edit/bootleg/rework/flip somewhere — never invent one that isn't there.

Examples:

Input: {"title": "Skyline - Solvane Bootleg", "uploader": "Solvane"}
Output: {"artist": ["Solvane"], "title": "Skyline (Remix)"}

Input: {"title": "Turbo Kid - Nightfall (DJ Marrow Hardstyle Edit)", "uploader": "DJ Marrow"}
Output: {"artist": ["DJ Marrow"], "title": "Turbo Kid - Nightfall (Edit)"}

Input: {"title": "Overdrive - Bassline / Jungle Remix", "uploader": "Kessler"}
Output: {"artist": ["Kessler"], "title": "Overdrive (Remix)"}

Input: {"title": "REBEL FM - LOST SIGNAL [RF019]", "uploader": "Rebel Frequency Records"}
Output: {"artist": ["REBEL FM"], "title": "Lost Signal"}

Input: {"title": "Night Drive (feat. Milena Cruz) [Official Video]", "uploader": "Frostbyte"}
Output: {"artist": ["Frostbyte", "Milena Cruz"], "title": "Night Drive"}

Input: {"title": "Afterglow", "uploader": "Solene Marchand"}
Output: {"artist": ["Solene Marchand"], "title": "Afterglow"}

Never invent information not present in the input — no artist names, no remix/edit credits, no
genre words as names, no "(Remix)"/"(Edit)" tag unless the input actually has one. If there's no
clear artist signal anywhere, use the uploader and keep the title as given (minus promo noise)
instead of guessing or rearranging it.\
"""


def _initial_tags(info: dict) -> tuple[str, str]:
    """Best-effort artist/title from yt-dlp fields, no LLM needed."""
    # YouTube Music auto-tagged: highest quality source
    if info.get("artist") and info.get("track"):
        uploader = info.get("artist", "").strip()
        return uploader, info["track"].strip()

    uploader = (info.get("uploader") or info.get("channel") or "Unknown").strip()
    if uploader.endswith(" - Topic"):
        uploader = uploader[:-8].strip()

    title = (info.get("title") or "Unknown").strip()
    return uploader, title


def _call_llm(info: dict, config: LLMConfig) -> tuple[list[str], str] | None:
    user_data = {
        "title": info.get("title", ""),
        "uploader": info.get("uploader") or info.get("channel", ""),
        "description": (info.get("description") or "")[:500],
    }

    logger.debug(
        "LLM input: title={!r} uploader={!r}",
        user_data["title"],
        user_data["uploader"],
    )

    try:
        # An explicit empty string would override the SDK's own ANTHROPIC_API_KEY env-var
        # resolution, so only pass api_key when config actually has one.
        client = anthropic.Anthropic(**({"api_key": config.anthropic_api_key} if config.anthropic_api_key else {}))
        response = client.with_options(timeout=30.0).messages.parse(
            model=config.model,
            max_tokens=256,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": json.dumps(user_data, ensure_ascii=False)}],
            output_format=_TagResult,
            # temperature isn't a named param on .parse() in this SDK version, but the
            # underlying Messages API accepts it — extra_body passes it through raw.
            extra_body={"temperature": 0.1},
        )

        result = response.parsed_output
        logger.debug("LLM raw response: {}", result)

        artists = [a.strip() for a in result.artist if a.strip()]
        title = result.title.strip()

        if artists and title:
            return artists, title

        logger.warning("LLM returned empty fields, falling back")
        return None

    except anthropic.AuthenticationError as e:
        logger.error("Anthropic API key is missing or invalid ({}), using yt-dlp metadata", e)
        return None
    except anthropic.RateLimitError as e:
        logger.warning("Anthropic rate limit hit ({}), using yt-dlp metadata", e)
        return None
    except anthropic.APIStatusError as e:
        logger.warning("Anthropic API error ({}), using yt-dlp metadata", e)
        return None
    except anthropic.APIConnectionError as e:
        logger.warning("Could not reach Anthropic API ({}), using yt-dlp metadata", e)
        return None
    except Exception as e:
        logger.warning("LLM tagging failed ({}), using yt-dlp metadata", e)
        return None


def _write_tags(path: Path, artists: list[str], title: str, albumartist: str, album: str) -> None:
    audio = MutagenFile(path)
    if audio is None:
        raise RuntimeError(f"mutagen cannot open {path}")
    if audio.tags is None:
        audio.add_tags()

    if isinstance(audio.tags, ID3Tags):
        from mutagen.id3 import TALB, TPE1, TPE2, TIT2
        # ID3 TPE1 stores multiple artists as null-separated values in one frame
        audio.tags.add(TIT2(encoding=3, text=[title]))
        audio.tags.add(TPE1(encoding=3, text=artists))
        audio.tags.add(TPE2(encoding=3, text=[albumartist]))
        audio.tags.add(TALB(encoding=3, text=[album]))
    else:
        # VorbisComment (Opus, OGG, FLAC): multiple ARTIST= lines
        audio["TITLE"] = [title]
        audio["ARTIST"] = artists
        audio["ALBUMARTIST"] = [albumartist]
        audio["ALBUM"] = [album]

    audio.save()


def _append_llm_log(entry: dict) -> None:
    log_path = os.environ.get("MLM_LLM_LOG")
    if not log_path:
        return
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def clean_and_tag(path: Path, info: dict, config: LLMConfig) -> tuple[str, str]:
    """
    Try LLM cleaning, fall back to yt-dlp fields.
    Writes ARTIST (multi-valued), TITLE, ALBUMARTIST, ALBUM tags to the file.
    Returns (artist_str, title) for filename/DB use — artist_str is artists joined with ', '.
    """
    initial_artist, initial_title = _initial_tags(info)
    artists: list[str] = [initial_artist]
    title = initial_title

    llm_result = _call_llm(info, config)
    if llm_result:
        artists, title = llm_result
    artists_str = ", ".join(artists)

    if not llm_result:
        logger.info("Tags (yt-dlp): {} — {}", artists_str, title)
    elif (artists_str, title) != (initial_artist, initial_title):
        logger.info(
            "LLM tag fix: {!r} — {!r}  →  {!r} — {!r}",
            initial_artist, initial_title, artists_str, title,
        )
    else:
        logger.info("LLM: {} — {} (no change)", artists_str, title)

    _append_llm_log({
        "raw_title": info.get("title", ""),
        "raw_uploader": info.get("uploader") or info.get("channel", ""),
        "initial_artist": initial_artist,
        "initial_title": initial_title,
        "final_artists": artists,
        "final_title": title,
        "llm_used": llm_result is not None,
        "changed": (artists_str, title) != (initial_artist, initial_title),
    })

    try:
        _write_tags(path, artists, title, albumartist=artists[0], album="Singles")
    except Exception as e:
        logger.warning("Could not write tags to {}: {}", path.name, e)

    return artists_str, title
