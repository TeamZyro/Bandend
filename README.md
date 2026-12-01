# MALL Backend API — Aoi Private Server Engine (26-Dyno Edition)

Backend hosting cluster engine for **Aoi Hosting**. Runs **1 API Controller (`web`)** + **25 Isolated Hosting Nodes (`mall1`–`mall25`)**, with real-time per-node RAM/CPU monitoring, log sanitization (`Private Server` branding), and 1-click Auto-Rehost migration support.

## Architecture (26 Total Processes)
- `web`: Backend API Controller (`launcher.py api`)
- `mall1` .. `mall25`: 25 isolated 512 MB hosting containers (`launcher.py 1` .. `launcher.py 25`)

## Required Config Vars
Set these in your backend server environment:
- `HEROKU_API_KEY`: Your platform API key (auto-discovers app name, URL, config vars, and formation).
- `MALL_API_SECRET`: (Recommended) Shared secret token that matches the **Backend API Secret** in Aoi Hosting Admin Panel.
- `GITHUB_TOKEN`: (Optional) GitHub Personal Access Token for private repositories or higher rate limits.

## Connecting to Aoi Hosting (Vercel) & Auto-Rehost
1. Deploy this repository to your hosting account and enable the `web` process.
2. Open **Aoi Hosting** -> `/admin` (Login: `MrZyro` / `MrXeno`).
3. Go to **Server & Auto-Rehost**, paste your deployed Backend API URL and `MALL_API_SECRET`.
4. Click **Connect & Sync / Auto-Rehost All Apps**.
   - If this is a fresh server, Aoi Hosting connects and reads all 25 slots.
   - If you ever migrate this backend repo to a **new account/server**, simply paste the new URL in Admin Panel and click **Connect & Sync / Auto-Rehost All Apps** — Aoi Hosting automatically transfers every user's repo, env vars, buildpacks, and start commands and boots all active apps on the new server!

## Multi-Runtime Support (Python + Node.js/JS/TS + Go)
Every isolated hosting node (`mall1`–`mall25`) automatically detects and runs mixed workloads without breaking existing Python bots:
- **Python**: Auto-creates an isolated `venv`, installs `requirements.txt` / `pyproject.toml`, and boots via `START_COMMAND`, `Procfile`, or `main.py`/`bot.py`/`__main__.py`.
- **Node.js / JS / TS**: Skips Python `venv` for pure JS/TS repos, installs isolated Node.js 20 LTS (or reuses pre-installed `heroku/nodejs` if present), runs `npm`/`yarn`/`pnpm install` + `npm run build` (if defined), and boots via `START_COMMAND`, `Procfile`, `npm start`, or `index.js`/`bot.js`.
- **Go (Golang)**: Skips Python `venv` for pure Go repos, installs isolated Go 1.23+ toolchain, runs `go mod download` + `go build` (with `GOMEMLIMIT` auto-tuned to dyno RAM), and runs the compiled binary.
- **Optional Speed Boost on Heroku**: You can keep `heroku/python` as the primary buildpack and optionally add `heroku/nodejs` (`heroku buildpacks:add heroku/nodejs`) so Node.js bots boot even faster without downloading Node at runtime.
