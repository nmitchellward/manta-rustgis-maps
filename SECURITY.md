# Security policy

## Reporting a problem
Please report a vulnerability privately, through this repository's "Report a vulnerability" button
(GitHub private vulnerability reporting), and not in a public issue. Include what you ran, what you expected and what happened.
These are small local tools, so expect a reply on a best-effort basis.

## What these tools touch
- They log in to a Manta API (by default `http://localhost:8000/v1`) and read results from Manta's S3 store, using credentials from your environment or from Manta's `backend/.env`. They never print, log or write those credentials.
- They download two public datasets over HTTPS (see `data/SOURCES.md`) and write only inside this folder's `data/` and your study folders.
- They run `rustgis-cli` with arguments as a list, never through a shell.

## Please do
- Keep the default `manta-admin` login for a local Manta only. Set `MANTA_USER`, `MANTA_PASSWORD` and an `https` `MANTA_API` for anything shared.
- Never commit `backend/.env`, `.env*` files or keys. The `.gitignore` excludes them; check `git status` before you push.
- Treat run results and downloaded data as untrusted input: the tools parse them as data only and never run them.

## Maintainer checklist for a public copy
- Turn on secret scanning and push protection, private vulnerability reporting, and Dependabot alerts (Settings, Code security).
- Protect `main`: require a pull request and block force pushes.
