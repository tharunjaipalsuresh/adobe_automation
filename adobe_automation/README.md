# Adobe Stock Image Automation

Automatically searches Adobe Stock, downloads licensed images via browser, scores them with AI, embeds metadata into the JPEG, and uploads passing images to Google Drive.

## Flow

```
Search Adobe Stock
      ↓
Click Download on each image card (browser automation)
      ↓
AI Quality Scoring (OpenAI vision — scores 1–10)
      ↓
Rejected images → DOWNLOAD_FOLDER/rejected/
      ↓
Passing images → EXIF metadata embedded + file renamed
      ↓
Upload to Google Drive
```

---

## Prerequisites

- Python 3.10+
- A Google Cloud project with the Drive API enabled
- An OpenAI API key (for AI scoring)
- Adobe Stock account with an active license plan

---

## Installation

### 1. Clone the repo

```bash
git clone <repo-url>
cd adobe_automation
```

### 2. Create and activate a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 4. Configure environment

Copy the example env file and fill in your values:

```bash
cp .env.example .env
```

Open `.env` and set:

| Variable | Description |
|---|---|
| `BASE_URL` | Adobe Stock URL e.g. `https://stock.adobe.com/in` |
| `SEARCH_QUERY` | What to search for e.g. `birmingham skyline` |
| `OPEN_API_KEY` | Your OpenAI API key |
| `SCORE_THRESHOLD` | Minimum AI score to keep an image (1–10, default `7`) |
| `MAX_IMAGES` | How many images to download per run (default `10`) |
| `DOWNLOAD_FOLDER` | Where files are saved (default `~/Downloads/adobe_stock`) |
| `LOGIN_EMAIL` | Adobe Stock account email |
| `LOGIN_PASSWORD` | Adobe Stock account password |
| `HEADLESS` | `true` to run without a visible browser window |
| `SCROLL_COUNT` | Scrolls per page to load lazy images (default `3`) |
| `MAX_PAGES` | Max result pages to walk through (default `5`) |
| `GDRIVE_FOLDER_ID` | Google Drive folder ID to upload into |
| `GDRIVE_CLIENT_SECRET` | Path to your OAuth client JSON (default `client_json.json`) |

### 5. Set up Google Drive credentials

**Option A — OAuth (personal account)**

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a project → Enable the **Google Drive API**
3. Create credentials → **OAuth 2.0 Client ID** → Desktop app
4. Download the JSON and save it as `client_json.json` in this folder
5. On first run a browser window will open for you to approve access — `token.json` is then saved automatically for future runs

**Option B — Service Account**

1. Go to Google Cloud Console → IAM & Admin → Service Accounts
2. Create a service account → create a JSON key
3. Save the key as `service_account.json` in this folder
4. Share your Google Drive folder with the service account email address

---

## Running

```bash
python main.py
```

On first run (OAuth only) a browser will open asking you to approve Google Drive access. After that it runs fully automated.

---

## Output

```
~/Downloads/adobe_stock/
├── Birmingham_Town_Hall__Birmingham_United_Kingdom__architecture__blue_hour.jpeg
├── Victoria_Square__Birmingham_United_Kingdom__cityscape__golden_hour.jpeg
└── rejected/
    └── ...images that scored below threshold...
```

Each passing JPEG has metadata embedded directly in its EXIF:
- **Keywords** — AI-generated tags
- **Description** — original title from Adobe Stock
- **Comment** — `score=9.0 | architecture | Birmingham, United Kingdom | blue_hour`
- **Artist** — TripFactory
- **Copyright** — Licensed via Adobe Stock

---

## Environment Variables Reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `BASE_URL` | Yes | — | Adobe Stock search page URL |
| `SEARCH_QUERY` | Yes | — | Search term |
| `OPEN_API_KEY` | Yes | — | OpenAI API key for scoring |
| `SCORE_THRESHOLD` | No | `7` | Minimum score to keep (1–10) |
| `MAX_IMAGES` | No | `10` | Max images to download |
| `DOWNLOAD_FOLDER` | No | `~/Downloads/adobe_stock` | Where downloaded files are saved |
| `LOGIN_EMAIL` | No | — | Adobe Stock email |
| `LOGIN_PASSWORD` | No | — | Adobe Stock password |
| `SESSION_FILE` | No | `.session_state.json` | Login session cache |
| `HEADLESS` | No | `false` | Run browser without UI |
| `SCROLL_COUNT` | No | `3` | Scrolls per page |
| `MAX_PAGES` | No | `5` | Max pages to paginate |
| `MIN_DELAY_S` | No | `1.5` | Min pause between actions (s) |
| `MAX_DELAY_S` | No | `3.5` | Max pause between actions (s) |
| `MAX_RETRIES` | No | `3` | Retry attempts on failure |
| `GDRIVE_FOLDER_ID` | No | — | Google Drive destination folder ID |
| `GDRIVE_CLIENT_SECRET` | No | `client_json.json` | OAuth client secret path |
| `GDRIVE_TOKEN_FILE` | No | `token.json` | Cached OAuth token path |
