# GameHub — Google Cloud Starter Tier Deployment Guide

This branch (`feat/google-cloud-starter`) configures GameHub to run within Google Cloud's Starter / Free Tier using:

- **Cloud Run** with `--no-build --run-upload --max=1` (zero Cloud Build, single instance for in-memory SSE & UltraSong mailbox)
- **Cloud Firestore** via pure stdlib REST API (`STORAGE_BACKEND=firestore`, zero `grpcio` / `google-cloud-firestore` bloat)
- **In-Memory SSE** (`REALTIME_BACKEND=sse`, zero Pusher dependency)
- **UltraSong Hybrid Store** (in-memory mailbox + `/tmp/ultrasong` temp cache + 3 durable Firestore docs in `ultrasong_meta`)
- **Cloud Logging** (structured JSON stdout logging when `K_SERVICE` is set)

---

## 1. Prerequisites

1. A Google Cloud project with billing enabled (stays within Starter/Free Tier limits with `--max=1` and min instances = 0).
2. `gcloud` CLI authenticated and targeting your project:
   ```bash
   gcloud config set project YOUR_PROJECT_ID
   gcloud config set run/region europe-west1
   ```
3. Enable required APIs:
   ```bash
   gcloud services enable run.googleapis.com firestore.googleapis.com
   ```
4. Create a **Native mode** Firestore database in the same region (e.g. `europe-west1`).

---

## 2. Build `./vendor` with Linux Wheels

Because Cloud Run runs on Linux and `--no-build --run-upload` skips Cloud Build, pre-install the minimal pure-Python dependencies into `./vendor`:

```bash
rm -rf vendor
pip install \
  -r requirements-gcp.txt \
  --target ./vendor \
  --platform manylinux2014_x86_64 \
  --only-binary=:all: \
  --implementation cp \
  --python-version 3.12 \
  --upgrade
```

`requirements-gcp.txt` intentionally contains only:
- `Flask>=2.0.0`
- `gunicorn>=21.0.0`

No `pusher`, no `grpcio`, and no `google-cloud-firestore` are installed.

---

## 3. Configure Firestore Composite Indexes (`game_stats`)

Leaderboard queries (`get_leaderboard`) query the `game_stats` collection filtered by `game_id` and ordered descending by each metric. Create the composite indexes in Firestore:

```bash
# Wins leaderboard
gcloud firestore indexes composite create \
  --collection-group=game_stats \
  --field-config field-path=game_id,order=ascending \
  --field-config field-path=wins,order=descending

# High score leaderboard
gcloud firestore indexes composite create \
  --collection-group=game_stats \
  --field-config field-path=game_id,order=ascending \
  --field-config field-path=high_score,order=descending

# Games played leaderboard
gcloud firestore indexes composite create \
  --collection-group=game_stats \
  --field-config field-path=game_id,order=ascending \
  --field-config field-path=games_played,order=descending
```

*(Adjust/add any additional game-specific metric fields if your leaderboard queries sort by them.)*

---

## 4. Required Environment Variables & Config

Set these environment variables on Cloud Run:

| Variable | Required | Value / Notes |
| --- | --- | --- |
| `STORAGE_BACKEND` | Yes | `firestore` |
| `REALTIME_BACKEND` | Yes | `sse` |
| `GOOGLE_MAPS_API_KEY` | Yes | Existing Maps JS API key (see referrer restrictions below) |
| `PYTHONPATH` | Yes (with `--no-build`) | `/workspace/vendor` (or wherever your uploaded `./vendor` dir resolves) |
| `ASSET_BASE_URL` | Optional | Cloudflare Pages CDN base URL (e.g. `https://gamehub-assets.pages.dev`) |
| `ULTRASONG_PC_KEY` | Optional | UltraSong Hub key (or store in Firestore doc `system_config/ultrasong`) |
| `ULTRASONG_CLIENT_KEY` | Optional | UltraStar Deluxe client key (or `system_config/ultrasong`) |
| `ULTRASONG_USERS` | Optional | Comma-separated allowed usernames (or `system_config/ultrasong`) |
| `ULTRASONG_B2_*` | Optional | `BUCKET`, `ENDPOINT`, `KEY_ID`, `KEY` for Backblaze B2 (or `system_config/ultrasong`) |

> **No Secret Manager required:** Flask's `secret_key` is generated and persisted in Firestore `system_config/app`. UltraSong settings check `os.environ` first and fall back to the cached Firestore document `system_config/ultrasong`.

---

## 5. Deploy to Cloud Run (`--no-build --run-upload --max=1`)

Use **1 gunicorn worker** with **50 threads** and a **3600s timeout** so in-memory SSE connections and UltraSong mailbox state stay consistent within the single instance:

```bash
gunicorn --workers 1 --threads 50 --timeout 3600 --bind 0.0.0.0:$PORT flask_app:app
```

Deploy command:

```bash
gcloud run deploy gamehub \
  --source . \
  --no-build \
  --run-upload \
  --max=1 \
  --min-instances=0 \
  --memory=512Mi \
  --cpu=1 \
  --timeout=3600 \
  --concurrency=50 \
  --allow-unauthenticated \
  --command="gunicorn" \
  --args="--workers,1,--threads,50,--timeout,3600,--bind,0.0.0.0:8080,flask_app:app" \
  --set-env-vars="STORAGE_BACKEND=firestore,REALTIME_BACKEND=sse,GOOGLE_MAPS_API_KEY=YOUR_MAPS_KEY"
```

*(Ensure `.gcloudignore` is present so `.git/`, `tests/`, `.env`, local SQLite DBs, logs, and `data/ultrasong/` are excluded from the upload.)*

Note: If Cloud Run exposes a custom `$PORT` other than `8080`, use `--command=sh` and `--args=-c,gunicorn --workers 1 --threads 50 --timeout 3600 --bind 0.0.0.0:$PORT flask_app:app`.

---

## 6. Restrict `GOOGLE_MAPS_API_KEY`

In **Google Cloud Console → APIs & Services → Credentials → your Maps API key**:

1. Under **Application restrictions**, select **Websites (HTTP referrers)**.
2. Add your Cloud Run domain patterns:
   - `https://*.run.app/*`
   - (Or more tightly: `https://gamehub-*.run.app/*`)
   - Plus any custom domain you attach.
3. Under **API restrictions**, restrict the key to only the Maps APIs GameHub uses (e.g. Maps JavaScript API).

Maps request & penalty logs are automatically emitted as structured JSON to stdout on Cloud Run (`K_SERVICE` is set), appearing in **Cloud Logging** without writing to disk.

---

## 7. Optional: Cloudflare Pages CDN (`ASSET_BASE_URL`)

To offload static assets (sprites, images, Nexus Dex data) from Cloud Run egress:

1. Deploy the static asset directory (`static/` and game static assets) to a Cloudflare Pages project (e.g. `https://gamehub-assets.pages.dev`).
2. Add a `_headers` file for long-lived caching:
   ```
   /*
     Cache-Control: public, max-age=31536000, immutable
     Access-Control-Allow-Origin: *
   ```
3. Set `ASSET_BASE_URL=https://gamehub-assets.pages.dev` on Cloud Run:
   ```bash
   gcloud run services update gamehub \
     --update-env-vars="ASSET_BASE_URL=https://gamehub-assets.pages.dev"
   ```
