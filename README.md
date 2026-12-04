# music-lib-manager (mlm)

![music-lib-manager](docs/banner.png)

Builds a self-hosted music library from YouTube, SoundCloud and Spotify playlists and local folders.
It polls each source, downloads (or copies) new tracks, dedupes them by audio fingerprint, and tags them: genre/mood via Essentia, clean artist/title via Claude.
The library is served by [Navidrome](https://www.navidrome.org/), with one playlist per source.

> **Note:** This codebase is largely agent-assisted, proceed at own discretion.

## Prerequisites

- Docker + Docker Compose v2
- ~3 GB free RAM (Essentia)
- An [Anthropic Console](https://console.anthropic.com) API key

## Quick start

```bash
cp .env.example .env                 # set MUSIC_ROOT, ANTHROPIC_API_KEY, passwords
cp config.example.yaml config.yaml   # set your sources
cp Caddyfile.example Caddyfile       # only edit it if you use remote access
docker compose up -d --build
```

Then, once: open `http://localhost:4533` and create the Navidrome admin account with the same credentials as `NAVIDROME_USERNAME`/`NAVIDROME_PASSWORD` in `.env`.

## `.env`

| Variable | Default | Purpose |
|---|---|---|
| `MUSIC_ROOT` | **required** | Host folder holding `library/`, `playlists/` (one `.m3u` per source) and `embeddings.db` |
| `ANTHROPIC_API_KEY` | **required** | Artist/title cleanup via Claude Haiku |
| `NAVIDROME_USERNAME` / `NAVIDROME_PASSWORD` | `admin` / – | Navidrome admin account, used to trigger library scans |
| `NAVIDROME_PORT` | `4533` | Navidrome host port |
| `NAVIDROME_URL` | `http://navidrome:4533` | Only change to use a Navidrome outside this compose file |
| `WEB_PORT` / `WEB_USERNAME` / `WEB_PASSWORD` | `8090` / `admin` / – | Web UI. **Set a password**: the UI can edit config and delete files |
| `NAVIDROME_PUBLIC_URL` | `http://<host>:NAVIDROME_PORT` | Target of the web UI's *Open Navidrome* button |
| `MAP_REFRESH_HOURS` | `72` | Music map is recomputed at most this often, and only if the library changed |
| `MAP_UMAP_*` | see `.env.example` | Music-map layout tuning |
| `SUBSONIC_FUNNEL_PORT` | `8080` | Loopback port for [remote access](#remote-access-via-tailscale-funnel) |
| `STAGING_DIR` | `./staging` | Scratch space for in-progress downloads |
| `LOG_LEVEL` | `INFO` | |

## `config.yaml`

`config.example.yaml` has one source of each type: `youtube_playlist`, `soundcloud_likes`, `soundcloud_playlist`, `spotify_playlist`, `local_folder`.
Keep the ones you need and add as many as you like. Each has a `url`, a `name` (also the Navidrome playlist name) and a `poll_interval_minutes`; every source is also polled on startup.

- Private playlists aren't supported.
- Tracks that are DRM-protected on SoundCloud, and all Spotify tracks, are found and downloaded from YouTube instead.
- Everything is transcoded to Opus. Set `download.preserve_lossless: true` to keep lossless local files as-is.

Config changes take effect after `docker compose restart mlm`, or use the web UI's *Save & restart worker*.

### Local folders

A `local_folder` source runs an existing collection through the same pipeline; originals are never modified.
Mount each folder read-only in `docker-compose.override.yml` (start from `docker-compose.override.example.yml`; it's gitignored and merged automatically):

```yaml
services:
  mlm:
    volumes:
      - /path/on/host/to/your/library:/external/my-library:ro
```

Then set that source's `url` to the container path, `/external/my-library`. Existing tags are not reused: files are retagged like any download.

## Web UI

`http://<host>:8090`

![Music map in the web UI](docs/map_example.png)

- **Music map**: every song placed by audio similarity (UMAP of its Essentia embedding), coloured by genre. Click a song to play it, see similar songs, or fix it.
- **Library**: search and play tracks; replace a wrongly downloaded song from a URL (in place, so Navidrome keeps stars, play counts and playlists); edit tags; delete tracks; retry failed downloads.
- **Config**: edit `config.yaml` with validation and backups, then restart the worker.

## Remote access via Tailscale Funnel

The `caddy` service exposes **only** Navidrome's Subsonic API (`/rest/*`) to the internet via [Tailscale Funnel](https://tailscale.com/kb/1223/funnel), behind an extra Basic Auth password. Everything else returns 404, and Navidrome's web UI stays LAN/tailnet-only. Caddy listens on `127.0.0.1` only.

1. In Navidrome, create a dedicated **non-admin** user for remote clients.
2. Hash a separate Basic Auth password and put it in `Caddyfile` in place of `<bcrypt hash>`:
   ```bash
   docker compose run --rm caddy caddy hash-password --plaintext 'your-strong-password'
   ```
3. `docker compose up -d`, then on the host:
   ```bash
   sudo tailscale funnel --bg 8080
   tailscale funnel status          # shows your public https://<host>.<tailnet>.ts.net URL
   ```
4. In Symfonium (or another Subsonic client), use that URL with the non-admin user, and enable *Proxy Authentication → Send basic authentication headers* with `proxyuser` and the step 2 password.
5. Check from outside your tailnet: `https://<host>.<tailnet>.ts.net/` should return 404, and `/rest/ping.view?u=USER&p=PASS&v=1.16.1&c=test` with Basic Auth should return `ok`.

Turn it off with `sudo tailscale funnel --bg 8080 off`.
Subsonic has no 2FA, so use strong, unique passwords and keep the images updated (`docker compose pull && docker compose up -d`).

## Monitoring and troubleshooting

```bash
docker compose logs -f mlm    # polls, downloads, tagging, errors
docker compose logs -f web    # web UI, music map
```

- **Track missing**: search the `mlm` logs for its URL. It was usually a duplicate, a failed YouTube fallback, or a download error.
- **Raw, uncleaned titles**: look for `Anthropic API key is missing or invalid`. The key must be a Console key, not a claude.ai login. API failures fall back to the original title silently.
- **Navidrome doesn't see new tracks**: check the `NAVIDROME_*` credentials. Navidrome also rescans on its own schedule.
