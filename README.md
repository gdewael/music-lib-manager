# music-lib-manager (mlm)

A manager for a self-hosted music library built from YouTube, SoundCloud, Spotify playlists, and pre-existing local collections.
For every source, polls for changes and downloads (or copies) new tracks, dedupes them against the library, and tags them (mood/genre via Essentia, cleaned artist/title via Claude API).
The resulting library is served through [Navidrome](https://www.navidrome.org/).

> **Note:** This codebase is largely agent-assisted, proceed at own discretion.

## Prerequisites

- Docker + Docker Compose v2 (`docker compose version`)
- ~3GB RAM free for Essentia.
- An [Anthropic Console](https://console.anthropic.com) account with an API key.

## Quick start

```bash
cd music-lib-manager
cp .env.example .env
cp config.example.yaml config.yaml
$EDITOR .env config.yaml       # see below for what to fill in
docker compose up -d --build
```

Then, **one-time only**:
Open `http://localhost:4533` and create the Navidrome admin account through its web UI.
Use the *same* username/password as `NAVIDROME_USERNAME`/`NAVIDROME_PASSWORD` in `.env`.

## Configuring `.env`

| Variable | What it does |
|---|---|
| `MUSIC_ROOT` | **Required.** Parent host directory — see layout below. |
| `STAGING_DIR` | Scratch space for in-progress downloads. Safe to leave as `./staging`. |
| `NAVIDROME_USERNAME` | Must match the admin account you create in Navidrome's web UI. Default `admin`. |
| `NAVIDROME_PASSWORD` | Must match the admin account you create in Navidrome's web UI. |
| `NAVIDROME_PORT` | Host port Navidrome's web UI/API is exposed on. Default `4533`. |
| `NAVIDROME_URL` | Only needed if `mlm` should talk to a Navidrome instance other than the one this `docker-compose.yml` starts. Default `http://navidrome:4533` (the bundled service's internal address). |
| `ANTHROPIC_API_KEY` | **Required.** Used to clean up artist/title tags via Claude Haiku. |
| `LOG_LEVEL` | Optional — `DEBUG`/`INFO`/`WARNING`/`ERROR`. Default `INFO`. |

### `MUSIC_ROOT` layout

```
$MUSIC_ROOT/
├── library/       # flat folder where all music files land
├── playlists/     # one .m3u per source, auto-imported by Navidrome as real playlists
└── embeddings.db  # per-track Essentia embeddings
```

## Configuring `config.yaml`

This is where your playlists (and any local folder) live.
`config.example.yaml` has one of each source type, delete the ones you don't need, add as many as you want of each:

```yaml
sources:
  - type: youtube_playlist
    url: "https://www.youtube.com/playlist?list=PLxxx"
    name: "My youtube playlist"
    poll_interval_minutes: 60

  - type: soundcloud_likes
    url: "https://soundcloud.com/username/likes"
    name: "My soundcloud likes"
    poll_interval_minutes: 30

  - type: soundcloud_playlist
    url: "https://soundcloud.com/username/sets/my-set"
    name: "Party music"
    poll_interval_minutes: 120

  - type: spotify_playlist
    url: "https://open.spotify.com/playlist/xxx"
    name: "Roadtrip music"
    poll_interval_minutes: 120

  - type: local_folder
    url: "/external/my-library"    # must match a bind mount you add — see the section below
    name: "My existing library"
    poll_interval_minutes: 1440    # rescan for files added to the folder later
```

`poll_interval_minutes` is how often mlm re-checks that source for new tracks.
Every source is also polled once immediately on startup.
Every source gets its own playlist in Navidrome, named after the `name` field (required)

>  **Note on DRM tracks**: A fair number of tracks may be DRM protected, making them impossible for `yt-dlp` to download them without involved work-arounds. Here, when soundcloud/spotify DRM protection is encountered for a track, a fallback search of is performed on youtube.

> **Note**: Private playlists are not supported

## Configuring `docker-compose.yml`

Everything in it is driven from `.env`.
The only things you should consider adding / changing:
- Adding a `local_folder` source (see below).
- Changing navidrome port (default `4533`)

## Adding or changing sources on the fly

Sources are only read from `config.yaml` at startup — there's no hot-reload or API to add one without a restart.
The restart itself is cheap:

```bash
$EDITOR config.yaml            # add/remove/edit a `sources:` entry
docker compose restart mlm     # no rebuild needed — config.yaml is a live-mounted file
```

The new source starts polling immediately on restart (same as any source at startup).

## Using a pre-existing local library

A `local_folder` source watches a directory on the host and runs every file in it through the same pipeline as a fresh download: queued, deduplicated, tagged, and copied into `library/`.
Every `local_folder` should have a bind mount defined for the docker container:

```yaml
# Add to mlm volumes in docker-compose.yml:
- /path/on/host/to/your/library:/external/my-library:ro
```

Each folder you want watched needs its own mount line.
Use `:ro` for read-only access: original files are never modified or moved, the files that end up in Navidrome are copies with potentially changed metadata (e.g. tags).

```yaml
# Add to config.yaml:
- type: local_folder
  url: "/external/my-library"   # the container-side path from the mount above, not the host path
  name: "My existing library"
  poll_interval_minutes: 1440   # rescan for files added to the folder later
```

> **Note**: Tags from local folder are not re-used. The copies are run through the tagging pipeline.

> **Note**: Everything transcodes to Opus by default, including lossless FLAC/WAV. Set `download.preserve_lossless: true` in `config.yaml` to keep lossless files untouched.

## Monitoring

```bash
docker compose logs -f mlm         # pipeline activity: polls, fetches, tags, errors
docker compose ps                  # service status
```

## Troubleshooting

- **A track never shows up**: check `docker compose logs mlm` for its URL — dedup
  (already-owned), a failed YouTube fallback, or a download error are the usual causes.
- **Tracks are tagged with raw, uncleaned titles**: check `docker compose logs mlm` for
  `Anthropic API key is missing or invalid` — confirm `ANTHROPIC_API_KEY` is set in `.env`
  and is a real Console key (not a claude.ai/Claude Code login). The pipeline degrades
  gracefully on any API failure (falls back to the original title/uploader) rather than
  failing the track, so this fails silently unless you check the logs.
- **Tags look off for one track**: the LLM tagger isn't perfect, especially on titles
  with no clear "Artist - Title" delimiter.
- **Navidrome doesn't see new tracks**: it's triggered automatically after each
  processed batch via the Subsonic API, but only if `NAVIDROME_URL`/`NAVIDROME_USERNAME`/
  `NAVIDROME_PASSWORD` in `.env` are correct (see the one-time setup step above).
  Navidrome also rescans on its own schedule regardless.
- **A source's playlist is missing or incomplete**: playlists are written best-effort,
  append-only, as items finish processing — check `docker compose logs mlm` for that
  source's activity, and confirm `playlists_dir` in `config.yaml` matches where Navidrome
  is looking (`$MUSIC_ROOT/playlists` by default).
