---
title: Troubleshooting
description: Fixes for the usual first-run problems.
---

Check which version is running first.
It's at the bottom of every page, and `/healthz` returns it as `version`.
After `docker compose pull` and `docker compose up -d`, the version should change.

## The container shows as unhealthy

Before the first build, `/healthz` answers `not ready` and `docker compose ps` shows the container as unhealthy.
That is expected.
Open the app, follow Get started on the Settings page, and it turns healthy once the library is built.

## "Export not found on the server"

Export paths are read from inside the app, relative to its data folder, and must be inside `data/`.
With Docker that folder is `config/` next to `compose.yaml`: put the export under `config/data/` on the host (for example `config/data/netflix.zip`), then enter `data/netflix.zip` in Settings.
Run **Check exports** on the Settings page to see what each export holds without saving anything.

## "Permission denied" in the logs

The container writes only to the `config/` folder.
On Linux, run the container as your own user by adding your IDs to `.env` (run `id` to see them):

```bash
PUID=1001
PGID=1001
```

Then `docker compose up -d` again.
Alternatively, give the folder to user 1000: `sudo chown -R 1000:1000 config`.

## Missing keys

Get started on the Settings page lists what's missing.
You need a TMDB key and a key for the AI provider you picked (Anthropic, Gemini or OpenAI).
Paste them in the Keys section of Settings; they're saved to `data/keys.env` and never shown again in full.
Keys in `.env` work too, but a key saved on the Settings page wins.

## Still stuck

**Logs** in the menu shows the app log, and each setup run writes `logs/setup-<time>.log`.
Open an issue at [github.com/abhichandra21/streamline](https://github.com/abhichandra21/streamline/issues) with the version and the end of that log.
