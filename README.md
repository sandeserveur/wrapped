# Plexamp Wrapped

A Spotify Wrapped-style year in review for your Plex music library.

It reads your Plexamp listening history from Plex (plus Tautulli, if you have it) and turns it into a full-screen, swipeable story, best viewed on a phone.

## What you get

- Total minutes and plays for the year
- Your first track of the year
- Top 5 artists, tracks and albums, with artwork
- The song you put on repeat the most in a single day
- Your most musical month, favorite hour and weekday
- Records: busiest day, longest daily streak, distinct artists and tracks
- With Tautulli: minutes actually listened, skip rate and main player

A year selector lets you browse previous years.

## How it works

- A single `app.py` file using only the Python standard library: no framework, no database.
- History comes from the Plex API (`/status/sessions/history/all`), filtered on one Plex account. Plex doesn't store play durations, so minutes are estimated from track lengths.
- Tautulli, when configured, adds exact durations and skips, but only since it was installed.
- Artwork goes through the server (`/img`), so your Plex token never reaches the browser.
- Results are cached for 10 minutes.

## Setup

```bash
git clone https://github.com/sandeserveur/wrapped.git
cd wrapped
cp .env.example .env
docker compose up -d --build
```

Then open `http://<host>:8710`.

| Variable | Purpose |
|---|---|
| `PLEX_URL` | Plex server address |
| `PLEX_TOKEN` | Plex token ([how to find it](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/)) |
| `PLEX_ACCOUNT` | Plex account id to report on (`1` = server owner) |
| `TAUTULLI_URL`, `TAUTULLI_KEY` | Tautulli address and API key (optional) |
| `TAUTULLI_USER` | Tautulli username to filter on (optional) |
| `TZ` | Time zone used for days and hours, e.g. `Europe/Paris` |

Without Docker: `set -a; . ./.env; set +a; python3 app.py` (Python 3.9+).

## Tests

The test suite uses mocks only (no network, no Plex/Radarr needed) and runs with the standard library or pytest:

```sh
python3 -m unittest discover -s tests
```

## License

MIT
