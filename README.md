# Spot2Plex

Sync Spotify playlists to a Plex music library using TorBox and Prowlarr, routed through NordVPN.

## How it works

1. Open the web UI and connect your Spotify account
2. Paste a playlist URL (or browse your playlists, or upload a CSV)
3. Click **Sync Now** — Spot2Plex searches Prowlarr, sends matches to TorBox, downloads completed files, and organizes them into a Plex-friendly directory
4. Point Plex at the `Liked/` folder — done
5. Re-import or re-sync anytime; only new tracks are downloaded

## Stack

| Container | Purpose | Port |
|-----------|---------|------|
| **NordVPN** | WireGuard VPN gateway for all traffic | — |
| **Prowlarr** | Torrent/usenet indexer aggregator | `9696` |
| **Spot2Plex** | Web UI + orchestrator | `5000` |

## Setup

### 1. Clone and configure

```bash
git clone https://github.com/jaybeehan/Spot2Plex.git
cd Spot2Plex
cp .env.example .env
```

Edit `.env` with your keys:
- **NORDVPN_TOKEN** — from https://my.nordaccount.com/ → Services → NordVPN → Access token
- **TORBOX_API_KEY** — from https://torbox.app/settings
- **SPOTIFY_CLIENT_ID / SECRET** — register a free app at https://developer.spotify.com/dashboard, set the redirect URI to `http://<your-nas-ip>:5000/callback`

### 2. Start the stack

```bash
docker compose up -d
```

Wait for NordVPN to connect (`docker compose logs nordvpn`).

### 3. Configure Prowlarr

1. Open `http://<nas-ip>:9696`
2. Set up authentication (Settings → General)
3. Copy the API key into `.env` as `PROWLARR_API_KEY`
4. Add indexers (Indexers → Add Indexer)
5. `docker compose up -d` to reload

### 4. Use the web UI

Open `http://<nas-ip>:5000`:

1. **Connect Spotify** — one-time OAuth, lets you paste playlist URLs or browse your library
2. **Import a playlist** — paste a URL, pick from your library, or upload a CSV
3. **Sync Now** — searches, downloads, and organizes automatically
4. **Re-sync later** — import again with an updated playlist; only new tracks are processed

### 5. Point Plex at the library

Add a Music library in Plex pointing to the `Liked/` directory.

## CLI (optional)

The CLI still works for scripting or one-off use:

```bash
# Sync a CSV
docker compose exec spot2plex python -m spot2plex sync /app/data/playlist.csv

# Check status
docker compose exec spot2plex python -m spot2plex status

# Scan existing files into DB (prevents re-downloading)
docker compose exec spot2plex python -m spot2plex scan /Liked

# Manually add an album
docker compose exec spot2plex python -m spot2plex add "Artist" --album "Album Name"
```

## Manual additions

Drop files into `Liked/` using the standard structure:

```
Liked/
  Artist Name/
    Album Name/
      01 - Track.flac
```

Then run `spot2plex scan` (or via CLI) so the DB knows about them.

## CSV format

The web UI and CLI both auto-detect two formats:

- **Exportify** (from https://exportify.app/): `Track URI`, `Track Name`, `Artist Name(s)`, `Album Name`, etc.
- **Simple CSV**: any CSV with `artist`, `track` (or `track_name`), and `album` columns

## Quality preference

Set `QUALITY` in `.env`: `flac` (prefer lossless), `mp3`, or `any` (default).

## Directory structure

```
Spot2Plex/
├── docker-compose.yml
├── .env                  # your keys (not committed)
├── config/prowlarr/      # Prowlarr data (not committed)
├── data/                 # SQLite DB (not committed)
│   └── spot2plex.db
├── Liked/                # output — mount this in Plex
└── spot2plex/            # the app
    ├── templates/
    ├── web.py            # Flask web UI
    ├── spotify.py        # Spotify API client
    ├── prowlarr.py       # Prowlarr search
    ├── torbox.py         # TorBox download
    ├── organizer.py      # file tagging + Plex structure
    ├── csv_parser.py     # CSV import
    └── db.py             # SQLite tracking
```
