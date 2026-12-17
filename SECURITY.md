# Security

## Reporting a vulnerability

Open a private security advisory on GitHub (Repository → Security → Report a vulnerability). Please do not open a public issue for a vulnerability, and do not include world-model content, credentials or `.env` values in a report.

There is no formal response SLA. Reports are read as they arrive and fixed in the order of their severity.

## Supported versions

| Version | Supported |
| --- | --- |
| 0.1.x | yes |

## What this project does and does not do

- **No accounts, no telemetry, no analytics.** The only outbound requests are to the public feeds and APIs listed in `worldpulse/sources.py`, and to the model backend you configure.
- **Local storage only.** The world model and the user layer are two SQLite files under `data/`, git-ignored and never uploaded by the application.
- **Secrets stay in the environment.** `.env` is git-ignored. The only value read from it by default is `SEC_CONTACT_EMAIL`, which is sent solely in the `User-Agent` of sec.gov requests, as SEC requires. Never print it, never commit it.
- **`wp serve` binds to `127.0.0.1` and has no authentication.** Anyone who can reach the port can read the world model and file corrections. Do not expose it to a network you do not control; put an authenticating proxy in front of it if you must.
- **Model inputs are public content.** Titles and summaries of public items, plus the world model's own rows, are sent to the model backend. Preferences and reading history stay in `user.db` and never enter a prompt.
- **`ops/cloud_daily.sh` pushes the databases to a `data` branch** of the repository's own origin, for running the pipeline on a second machine. Treat that branch as private: it contains everything the model has collected.

## Handling fetched content

Fetched text is third-party content. It is stored as data, never executed, and never interpolated into a shell command. Model output is parsed as JSON against a schema and validated before anything is written; a reply that does not fit is rejected rather than repaired.
