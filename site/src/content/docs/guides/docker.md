---
title: Docker
description: Run Streamline with Docker Compose.
---

Docker is the easiest way to run Streamline on a home server.
The image is published for both x86 and ARM (including Raspberry Pi and Apple silicon) at `ghcr.io/abhichandra21/streamline`.

## Set it up

No source checkout needed; one folder holds everything:

```bash
mkdir -p ~/streamline && cd ~/streamline
curl -fsSLO https://raw.githubusercontent.com/abhichandra21/streamline/master/compose.yaml
mkdir -p config
docker compose up -d
```

1. Copy your export files into `config/data/`, for example `config/data/netflix/export.zip`. See [Watch history](/guides/watch-history/).
2. Open [http://localhost:5051](http://localhost:5051) and follow **Get started** in Settings: add your keys, point at your exports, then build your library. See [Getting started](/getting-started/).

Keys can also go in `.env` (`TMDB_API_KEY` plus one LLM key, such as `ANTHROPIC_API_KEY`), and setup also runs from the terminal with `docker compose run --rm streamline ./recommend setup`.

## Everyday commands

Every `./recommend` command works inside the container:

```bash
docker compose run --rm streamline ./recommend setup --refresh-profile
docker compose run --rm streamline ./recommend setup --refresh-data
docker compose exec streamline ./recommend "gritty British crime drama"
```

If your `compose.yaml` still mounts separate `data/`, `recommender/cache/` and `logs/` folders, follow [Upgrading from the old layout](#upgrading-from-the-old-layout) before you pull: the new image reads everything from `config/` and refuses to start against an empty library.
If the container keeps stopping after an update, `docker compose logs streamline` shows why.

Update to the latest version with:

```bash
docker compose pull
docker compose up -d
```

The version at the bottom of every page shows whether the update took.
Your data never changes during an update: the app only ever writes to the `config/` folder.

## Where your data lives

The container keeps nothing of its own.
Everything is in the `config/` folder next to `compose.yaml`, laid out exactly as in a non-Docker install:

| Folder or file | What it holds |
|---|---|
| `config/data/` | Your exports and `streamline.db` (history, ratings, watchlist, follows, searches), plus `keys.env` from the Settings page |
| `config/recommender/cache/` | TMDB data, descriptions, the taste profile, IMDb ratings |
| `config/logs/` | The app log |
| `config/config.local.yaml` | Your export paths, and anything you change on the Settings page |

The shipped default settings (`config.yaml`) live in the image and update with it.
Back up `config/data/streamline.db`; Plex plays and your ratings exist only there. See [Backups](/guides/backups/).

## Upgrading from the old layout

Older versions kept three separate folders (`data/`, `recommender/cache/`, `logs/`) and mounted `config.yaml` from the checkout.

If you ever edited the mounted `config.yaml` directly, copy those changed values into `config.local.yaml` first: the new layout no longer reads your `config.yaml`, and a lost export path makes the next setup treat that platform as disabled and delete its imported watch history.
For example, this entry from `config.yaml`:

```yaml
platform_paths:
  netflix: data/netflix.zip
```

now belongs in `config.local.yaml` under the same key.

To move an existing install to the new single-folder layout:

```bash
docker compose down
mkdir -p config
mv data logs config.local.yaml config/
mkdir -p config/recommender && mv recommender/cache config/recommender/
```

Then replace `compose.yaml` with the current one (the command above downloads it), and start again with `docker compose pull && docker compose up -d`.

## Notes

- Until the first build finishes, `docker compose ps` shows the container as starting for a few minutes and then unhealthy. That is expected; it turns healthy once the library is built.
- The container runs as user ID 1000. On Linux, if your user has a different ID, set `PUID` and `PGID` in `.env` to your IDs (run `id` to see them).
- For other first-run problems, see [Troubleshooting](/guides/troubleshooting/).
- Set `STREAMLINE_PASSWORD` in `.env` if anyone else can reach the server. See [Running as a service](/guides/running-as-a-service/).
- To build the image yourself instead of pulling it, run `docker build -t ghcr.io/abhichandra21/streamline .` from a checkout, then `docker compose up -d`.
- Outside Docker, the same single-folder option exists: set `STREAMLINE_HOME` to a folder and all app data lives there. See [Configuration](/reference/configuration/).