# EchoNest

A collaborative music queue system for offices and parties. Users can search for songs, add them to a shared queue, vote on songs, and enjoy features like airhorns and "bender mode" (auto-fill).

**Live at: https://echone.st**

## Features

- Spotify integration for music search and playback
- Install EchoNest in Slack to browse and manage the shared queue, pause or skip tracks for the room, follow along on your own Spotify device, and receive announcements in channels you choose. [Slack setup and commands](docs/slack-bot.md)
- Real-time WebSocket updates for queue changes
- Voting system to promote/demote songs in queue
- "Jam" button for showing appreciation
- Airhorn sound effects
- Bender mode: auto-fills queue with recommendations when empty
- Throwback mode: pulls songs from the same day of week in history
- Guest login system
- Comments on songs

## How It Works

EchoNest is a **shared queue, individual playback** system:

1. Everyone in a Nest can add songs, vote, comment, and jam without linking Spotify.
2. Listeners with Spotify access can optionally sync their own Premium account.
3. Each listener can use the browser as a Spotify Connect device or sync an existing device.

## Getting Started (Users)

1. Open [echone.st](https://echone.st) or a friend's Nest link and click **Sign in with Google**.
2. Choose **Add a song** to search, or vote and comment on the queue.
3. Choose **Listen here** to join the current song in this browser. Spotify Premium and app access are required. Choose **Sync another device** to use an already active Spotify device.

For the full walkthrough (Bender auto-fill, preview tracks, Nests, airhorns, and more), see the **[Getting Started guide](docs/GETTING_STARTED.md)**.

## Quick Start (Docker)

```bash
# Clone the repo
git clone https://github.com/Dbochman/EchoNest.git
cd EchoNest

# Copy and configure
cp config.example.yaml local_config.yaml
# Edit local_config.yaml with your Spotify and Google OAuth credentials

# Start all services
docker compose up --build

# Visit http://localhost:5001
```

## Configuration

### Prerequisites

- Docker and Docker Compose
- Spotify Developer Account
- Google Cloud Console project (for OAuth)

### Setup

1. Copy the example config:
   ```bash
   cp config.example.yaml local_config.yaml
   ```

2. Edit `local_config.yaml` with your credentials:

   **Spotify** (https://developer.spotify.com/dashboard):
   ```yaml
   SPOTIFY_CLIENT_ID: "your-client-id"
   SPOTIFY_CLIENT_SECRET: "your-client-secret"
   SPOTIFY_USERNAME: your-username
   ```
   Add redirect URI: `http://localhost:5001/authentication/spotify_callback`

   **Google OAuth** (https://console.cloud.google.com/apis/credentials):
   ```yaml
   GOOGLE_CLIENT_ID: "your-client-id.apps.googleusercontent.com"
   GOOGLE_CLIENT_SECRET: "your-client-secret"
   ```
   Add redirect URI: `http://localhost:5001/authentication/callback`

   **Access Control:**
   ```yaml
   ALLOWED_EMAIL_DOMAINS:
     - gmail.com
     - yourdomain.com
   ```

## Running Locally (Without Docker)

```bash
# Install dependencies
pip install -r requirements.txt

# Start Redis
redis-server

# Run the app
python run.py
```

## Testing

```bash
# Quick (nest contract tests only)
make test-quick

# Nests + regression suite
make test-nests

# Full suite
make test-all

# Browser playback with simulated Spotify responses
node --test test/spotify-browser.test.js
```

### Diagnosing browser playback

While signed in, open the Nest with `?playback_debug=1` and try **Listen here → Disconnect audio → Listen here**. Remove the query parameter and reload to turn diagnostics off.

Filter the web service logs for `browser_playback`. A random per-connection trace groups SDK events, attempts, elapsed milliseconds and HTTP status codes. A 404 triggers one read-only device check per SDK registration. The browser reports whether its device is listed and active. Device IDs, account details, tracks, tokens and raw error messages stay out of these events. A successful `play_result` means Spotify accepted the request. Look for `state_playing` to confirm the SDK reported playback of the selected track.

## API Endpoints

### Web UI Routes

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/health` | GET | Health check |
| `/playing/` | GET | Current playing song |
| `/queue/` | GET | Current queue |
| `/add_song` | POST | Add a song |
| `/jam` | POST | Jam a song |
| `/blast_airhorn` | POST | Trigger airhorn |
| `/search/v2?q=` | GET | Search Spotify |
| `/admin/stats` | GET | Analytics dashboard (admin-gated) |

### REST API (Bearer token auth)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/api/queue` | GET | Queue with full metadata (votes, jams, comments, duration) |
| `/api/playing` | GET | Now-playing with server timestamp |
| `/api/events` | GET | SSE event stream (queue_update, now_playing, etc.) |
| `/api/stats?days=N` | GET | Analytics: user activity, Spotify API calls, OAuth health |
| `/api/spotify/devices` | GET | List Spotify Connect devices |
| `/api/spotify/transfer` | POST | Transfer playback to a device |
| `/api/spotify/status` | GET | Current playback status |

## Deployment

See [docs/cloud-hosting-plan.md](docs/cloud-hosting-plan.md) for production deployment instructions.

The live instance runs on a $6/month DigitalOcean droplet with:
- Caddy reverse proxy (auto HTTPS)
- Docker Compose (Flask app, Redis, background worker)
- Let's Encrypt SSL certificate

## Architecture

```
┌─────────────────────────────────┐
│           Web Browser               │
│  (Backbone.js + WebSocket client)   │
└───────────────┬─────────────────────┘
                │
┌───────────────▼─────────────────────┐
│         Flask App (app.py)          │
│  - OAuth (Google + Spotify)         │
│  - REST API + WebSocket (gevent)    │
│  - Spotify Connect device control   │
│  - Analytics tracking               │
└───────────────┬─────────────────────┘
                │
┌───────────────▼─────────────────────┐
│         Redis                       │
│  - Queue, votes, jams, sessions     │
│  - Analytics (sorted sets + hashes) │
│  - Nest registry + per-nest keys    │
└───────────────┬─────────────────────┘
                │
┌───────────────▼─────────────────────┐
│    Background Worker (master_player)│
│  - Playback timing + song transitions│
│  - Bender auto-fill + preview warm  │
│  - Nest cleanup (60s loop)          │
└─────────────────────────────────────┘
```

### Key Modules

| File | Purpose |
|------|---------|
| `app.py` | Flask routes, WebSocket handlers, OAuth flows, Spotify Connect endpoints |
| `db.py` | Redis interface (`DB` class), Bender recommendation engine, Spotify API call tracking |
| `analytics.py` | Fire-and-forget Redis-native event tracking (user activity, Spotify API calls, OAuth health) |
| `nests.py` | `NestManager` class, nest lifecycle helpers (`should_delete_nest`, `pubsub_channel`, etc.) |
| `master_player.py` | Background worker: playback timing, Bender preview pre-warm, nest cleanup |
| `history.py` | `PlayHistory` for tracking played songs (powers Throwback feature) |
| `config.py` | YAML config loader with environment variable overrides |
| `static/js/app.js` | Backbone.js frontend |

## History

EchoNest has its roots in **Prosecco**, an internal tool originally developed at [The Echo Nest](https://en.wikipedia.org/wiki/The_Echo_Nest) in Somerville, MA. The name "Prosecco" was chosen as a more appealing alternative to "dogfooding" - the practice of using your own product internally. In this case, it was used to test and refine The Echo Nest's music recommendation algorithms in a real-world office environment.

After Spotify acquired The Echo Nest in 2014, Prosecco was forked and rebranded as **Andre** for use in Spotify's offices. The system continued to evolve, and was later forked again and rebranded as **Highlife** for other internal deployments.

This repository represents the EchoNest branch, which was resurrected from a 2018 snapshot and modernized to Python 3 in 2026. The historical play logs from 2017-2018 power the "Throwback" feature, which suggests songs that were played on the same day of the week years ago.

## Changelog
See `docs/changelog.md` for the resurrection change summary and testing notes.

## License

MIT
