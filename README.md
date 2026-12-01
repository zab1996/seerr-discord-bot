# Seerr Discord Bot

Search movies and TV shows from Discord, preview IMDb / Rotten Tomatoes critic scores via OMDb, and send requests to your [Seerr](https://seerr.dev/) (or Overseerr-compatible) instance. This is a very basic and simple discord bot with no arr's integration. The point of this bot was to just view movies/shows in discord and be able to send a request to seerr quickly. If your arrs/program is setup to handle seerr requests properly it works great. This should also work for jellyfin. For example I use Seerr -> Cli_Debird -> Plex

![Search result with request button](docs/example-request.png)

![Already available — no request button](docs/example-available.png)

![Public request confirmation](docs/example-submitted.png)

## Features

- `!search <name>` and `/search` hybrid commands
- Result picker → rich embed with poster, plot, IMDb + RT Critics
- Request button (optional custom emoji) — hidden when already available
- TV shows: choose all seasons or a specific season before requesting
- Public confirmation when a request is submitted
- Optional predb.net scene-release feed (movies + TV) posted as compact title links without embeds

## Requirements

- Python 3.11+
- A Discord bot application
- A running Seerr / Overseerr instance and API key
- A free [OMDb API key](http://www.omdbapi.com/apikey.aspx)

## Setup

### 1. Create the Discord bot

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) → **New Application**.
2. Open **Bot** → **Add Bot** → copy the token.
3. Enable **Message Content Intent** (required for `!search`).
4. Invite the bot with scopes `bot` and `applications.commands`, and permissions to Send Messages, Embed Links, Use External Emojis, and Use Application Commands. The SceneReleases destination channel also requires View Channel and Send Messages.

### 2. Seerr API key

In Seerr: **Settings → API** → create/copy an API key.

Requests are created as the API-key user. Use an account with request (and auto-approve, if you want) permissions.

### 3. OMDb

Register at [omdbapi.com](http://www.omdbapi.com/apikey.aspx) and copy your key.

### 4. Optional custom emoji

Upload a logo as a custom emoji on your server. Put the numeric ID in `SEERR_EMOJI_ID` and the name in `SEERR_EMOJI_NAME`.

### 5. Configure and run (local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# edit .env with your tokens and URLs
python bot.py
```

### 6. Docker / Dockge

Create a `.env` file from `.env.example`, then use this complete Compose stack.
It builds directly from the public GitHub repository and does not require a
local source-code path:

```yaml
services:
  seerr-bot:
    build:
      context: https://github.com/zab1996/seerr-discord-bot.git#main
    image: seerr-discord-bot:latest
    container_name: seerr-bot
    restart: unless-stopped
    env_file:
      - .env
    volumes:
      - seerr-bot-data:/app/data
    extra_hosts:
      - "host.docker.internal:host-gateway"
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"

volumes:
  seerr-bot-data:
```

Start it with:

```bash
docker compose up -d --build
docker compose logs -f seerr-bot
```

Compose loads all bot settings from `.env` through `env_file`; do not put secrets
directly in `compose.yaml` or commit your `.env` file.

To download newer code from GitHub later, rebuild and recreate the service:

```bash
docker compose build --no-cache
docker compose up -d
```

Set `SEERR_URL` to something the container can reach (`http://host.docker.internal:5055` for Seerr on the host, or `http://seerr:5055` on a shared Docker network).

Set `DISCORD_GUILD_ID` to your server ID for **instant** slash commands (global sync can take up to an hour).

## Environment variables

| Variable | Required | Description |
|----------|----------|-------------|
| `DISCORD_TOKEN` | yes | Bot token |
| `SEERR_URL` | yes | Base URL (no trailing slash) |
| `SEERR_API_KEY` | yes | Seerr/Overseerr API key |
| `OMDB_API_KEY` | yes | OMDb API key |
| `DISCORD_GUILD_ID` | no | Server ID for instant slash sync |
| `COMMAND_PREFIX` | no | Default `!` |
| `LIBRARY_NAME` | no | Availability label (default `Library`) |
| `REQUEST_BUTTON_LABEL` | no | Request button text (default `Request`) |
| `SEERR_EMOJI_NAME` | no | Custom emoji name |
| `SEERR_EMOJI_ID` | no | Custom emoji snowflake ID |
| `SCENE_RELEASES_CHANNEL_ID` | no | Channel that receives new predb.net scene releases |
| `SCENE_RELEASES_SECTIONS` | no | Comma-separated predb.net section prefixes (default `TV-,X264,X265,BLURAY,UHD,DVDR,XVID`) |



## Usage

```
!search Inception
/search query:The Office
```

1. Pick a result from the dropdown.
2. Review the embed (IMDb / RT Critics when OMDb has data).
3. Click the request button if the title is not already available.

### SceneReleases feed

Set `SCENE_RELEASES_CHANNEL_ID` to enable the feed. The bot polls the public
[predb.net](https://predb.net) API every 5 minutes and posts new movie and TV
scene releases, oldest first, as `` `SECTION` [Release.Name](predb.net link) ``.
Discord embeds and mentions are disabled. Nuked releases are skipped, as are
releases in `TV-*` sections named by air date with no season/episode marker
(predb.net files sports broadcasts such as `Liiga.2026.11.28.A.vs.B` there).
Only English releases are posted: names with an audio-language tag after the
episode or year (`MULTi`, `DUAL`, `FRENCH`, `iTALiAN`, `GERMAN`, `NORDiC`, ...)
are skipped. Untagged scene releases are English by convention.

Releases found in the same poll are grouped: every episode of a show season (or
every release of a movie, or every episode of an absolute-numbered show such as
`Show.E0129`) becomes one message, with one line per quality
variant and a link for each episode:

```
`TV-HD-X264` **Show Name** S03
• EXTENDED.1080p.BluRay.x264-GRP: [E01](…) [E02](…) [E03](…)
• EXTENDED.720p.BluRay.x264-GRP: [E01](…) [E02](…)
```

Releases whose names cannot be parsed, and groups with a single release, use the
single-line format above. Releases that arrive in different polls are posted
separately.

Use `/scene on` or `/scene off` to turn posting on or off (`/scene` alone shows
the current status). By default only members with Manage Server can use it;
server admins can change that under Server Settings → Integrations. The setting
is saved in the state file and survives restarts. Turning posting back on
resumes from the present: it posts the five newest releases rather than
everything released while it was off.

Sections are matched by case-insensitive prefix using `SCENE_RELEASES_SECTIONS`.
The default covers `TV-*`, `X264*`, `X265*`, `BLURAY*`, `UHD*`, `DVDR*` and
`XVID*`; add prefixes such as `DOCU` or `ANiME` to include more.

On its first run the bot posts the five newest matching releases. After that it
remembers the highest release ID it has processed and pages back (up to 500
releases) to catch up after downtime. If predb.net responds with HTTP 403 or
429, the bot honors `Retry-After` and backs off exponentially (up to 6 hours).

Progress is stored in `data/scene_releases_state.json`. Keep the `data` directory
persistent between deployments. The provided `seerr-bot-data` volume does so.

## Project layout

```
bot.py              # entrypoint
config.py           # env loading
cogs/search.py      # search command + Discord UI
cogs/scene_releases.py # background predb.net scene release feed
services/seerr.py   # Seerr API client
services/omdb.py    # OMDb client
services/predb_feed.py # predb.net client, section filter, and persistent state
compose.yaml        # Docker / Dockge
```

## Notes

- OMDb free tier exposes RT **critic** scores only (audience/Popcornmeter is not available).
- Interactive menus time out after 10 minutes.
- Compatible with Seerr and Overseerr-style `/api/v1` endpoints.
