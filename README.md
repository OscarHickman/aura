# CI

[![CI](https://github.com/OscarHickman/aura/actions/workflows/ci.yml/badge.svg)](https://github.com/OscarHickman/aura/actions/workflows/ci.yml)
[![Deploy](https://github.com/OscarHickman/aura/actions/workflows/deploy.yml/badge.svg)](https://github.com/OscarHickman/aura/actions/workflows/deploy.yml)

# AURA (Automated Understanding of Research Articles)

A research discovery, synthesis, and group-intelligence platform. AURA fetches papers from **multiple sources** (arXiv, NASA ADS, Semantic Scholar, bioRxiv, and custom RSS feeds), ranks them with a personalised PyTorch preference network, extracts cosmological constraints and LaTeX equations, and delivers daily digests, spoken audio briefings, and weekly journal club decks.

## Key Features

- **Multi-Source Discovery:** Ingest papers from arXiv, NASA ADS (with citation and refereed metadata), Semantic Scholar, bioRxiv, and custom journal RSS feeds.
- **Personalised Ranking & Active Learning:** 5-star ratings, thumbs-up/down, and skips with calibrated negative weights, multi-interest prototype clustering, and an "Explore Boundary" triage mode.
- **Multimodal Extraction & Cosmological Contours:** Parses arXiv LaTeX source tarballs and PDFs to extract equations (KaTeX-rendered), contour figures, and cosmological parameter constraints ($\sigma_8, S_8, \Omega_m, H_0, w_0, w_a, n_s, f\sigma_8, \sum m_\nu$) with automated Planck 2018 & DESI DR1 tension comparisons and 2D contour plots.
- **Lab Group Shared Consensus Feeds:** Differential role-weighted group rankings (`supervisor`, `collaborator`, `postdoc`, `phd_student`, `member`) with inter-rater agreement metrics and consensus badges (`Strong Consensus`, `Supervisor Pick`, `Contested`).
- **Automated Journal Club Packs:** Generates weekly Marp/Reveal.js Markdown slide decks and 16:9 widescreen PDF presentations from top or consensus papers, with optional email distribution to group members.
- **Deep Dive Summaries & Interactive Q&A:** Extracts full-text PDFs for structured summaries (*Background*, *Methods*, *Results*, *Significance*) in Expert or Graduate Student modes, plus RAG-powered paper Q&A.
- **Trend Radar & Weekly Briefs:** Publication velocity heatmaps, sparklines, simulation-code spike alerts, and automated weekly research briefs (`/briefs`).
- **Reference Manager & Lab Sync:** Two-way Zotero sync, Overleaf/Git `.bib` and LaTeX matrix export, and multi-paper comparative synthesis.
- **iOS & Android Mobile Companion App:** React Native (Expo SDK 57) app in [mobile/](mobile/) with one-handed triage, offline reading lists, on-device edge preference inference, `expo-audio` commute briefings, push notifications, and automated Google Play & iOS TestFlight (`macos-26` / Xcode 26) CI pipelines.

See [ACHIEVEMENTS.md](ACHIEVEMENTS.md) for the complete milestone and verification log, and [ROADMAP.md](ROADMAP.md) for status and scope.

## Quick Start

```bash
pip install -r requirements.txt
python run.py fetch
python run.py serve
```

Open `http://127.0.0.1:5000`.

## Main Commands

- `python run.py serve` — Launch the web interface
- `python run.py fetch` — Discovery from all configured sources
- `python run.py summarize --limit 20` — Generate AI summaries
- `python run.py recommend --limit 10` — Print ranked recommendations
- `python run.py extract-multimodal <arxiv_id>` — Extract equations, contour figures, and cosmological parameter constraints
- `python run.py journal-club --group-id 1 --limit 5` — Generate weekly PDF & Markdown journal club slide decks
- `python run.py export-edge --user-id 1` — Export compact on-device preference profile and optional ONNX head
- `python run.py email-digest --top-n 3` — Send daily summary email
- `python run.py weekly-brief` — Generate and email the weekly research brief
- `python run.py retrain` — Full preference model retraining
- `python run.py stats` — System statistics
- `python run.py doctor` — Validate environment, configuration, and dependencies

## Summary Provider Setup

AURA supports multiple LLM providers (Groq, OpenAI, Anthropic, Google). Set your preferred provider and API key:

```bash
export LLM_PROVIDER=groq
export GROQ_API_KEY=your_key_here
```

## Gmail Email Setup

The digest command reads `user_credentials/email_config.json` if it exists, otherwise the `email` section of `config.yaml`. Set `AURA_BASE_URL` (or `base_url` in the email settings) so links in emails point at your server.

Use Gmail SMTP with an app password (not your normal Gmail password):

```json
{
	"smtp_host": "smtp.gmail.com",
	"smtp_port": 587,
	"smtp_username": "your_gmail@gmail.com",
	"smtp_password": "your_16_char_app_password",
	"from_email": "your_gmail@gmail.com",
	"to_email": "recipient@example.com",
	"use_tls": true,
	"use_ssl": false,
	"subject_prefix": "Paper Digest"
}
```

Then run:

```bash
python run.py email-digest --top-n 3
```

## Notes

- Do not store real passwords in README or commit them to git.
- Python 3.10+ required.

## Deployment

### One-Click Cloud Deploy

[![Deploy on Railway](https://railway.app/button.svg)](https://railway.app/new/template?template=https%3A%2F%2Fgithub.com%2FOscarHickman%2Faura)
[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/OscarHickman/aura)

### Docker Compose (Recommended)

Bundle AURA with Redis and Qdrant services in a multi-container stack:

1. Run the interactive setup wizard:
   ```bash
   ./setup.sh
   ```
2. Launch the services:
   ```bash
   docker-compose up -d
   ```

AURA is then served at `http://localhost:5000`.

### Manual Docker (no Compose)

- Build and push an image (or let GitHub Actions build & push to GitHub Container Registry):

```bash
# Build locally and tag (replace OWNER/REPO)
docker build -t ghcr.io/OWNER/REPO:latest .
docker push ghcr.io/OWNER/REPO:latest
```

- On your Ubuntu server (or let Actions deploy via SSH):

```bash
ssh deploy-user@your-server
docker pull ghcr.io/OWNER/REPO:latest
docker stop aura_app || true
docker rm aura_app || true
docker run -d --restart unless-stopped -p 80:5000 --name aura_app ghcr.io/OWNER/REPO:latest
```

GitHub Actions deployment

- The workflow `.github/workflows/deploy.yml` builds and pushes to `ghcr.io/${{ github.repository }}`. To enable the SSH deploy step, set these repository secrets:

- `DEPLOY_SSH_HOST` — your server host or IP
- `DEPLOY_SSH_USER` — SSH user
- `SSH_PRIVATE_KEY` — private key (no passphrase) for `DEPLOY_SSH_USER`
- Optional: `DEPLOY_SSH_PORT`

Manual (no Docker)

1. SSH to your Ubuntu server and install system packages:

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git build-essential
```

2. Clone the repo, create a virtualenv, and install dependencies:

```bash
git clone https://github.com/OWNER/REPO.git
cd REPO
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

3. Run the app (development):

```bash
python run.py serve --config config.yaml
```

4. For production, run with Gunicorn (recommended) — a WSGI entrypoint is provided at `deploy/wsgi.py`:

```bash
# From the repository root
pip install gunicorn
gunicorn "deploy.wsgi:app" -w 1 --threads 8 --timeout 120 -b 0.0.0.0:5000
```

5. (Optional) Create a `systemd` service to run the app on boot. Example service `/etc/systemd/system/aura.service`:

```
[Unit]
Description=AURA service
After=network.target

[Service]
User=youruser
WorkingDirectory=/path/to/REPO
Environment="PATH=/path/to/REPO/.venv/bin"
ExecStart=/path/to/REPO/.venv/bin/gunicorn "aura.web.app:create_app()" -w 1 --threads 8 --timeout 120 -b 0.0.0.0:5000
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Notes

- Replace `OWNER/REPO` and paths with your repository and server details.
- Keep secrets out of the repo; use environment variables or `user_credentials/` for local config.
- The provided GitHub Actions workflow will build and push the image to GHCR and can deploy via SSH when secrets are set.

