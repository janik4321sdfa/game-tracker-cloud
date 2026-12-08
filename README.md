# Game & Revenue Tracker

Runs every 15 min on GitHub Actions. Posts CrazyGames / Playgama / itch.io / Poki / QuoteCraft status to Discord.
Tokens are stored AES-256 encrypted in `secrets.enc`; key is the `TRACKER_KEY` repo secret.
