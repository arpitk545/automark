# NetAcad Automation Bot

This bot automates the process of going through Cisco NetAcad courses. It can automatically log in, select unfinished courses, smoothly scroll through content, play videos, and use the Puter AI API to answer quiz questions.

## Requirements

- Python 3.8+
- Google Chrome / Chromium

## Setup Instructions

1. Install the required Python packages:
   ```bash
   pip install -r requirements.txt
   ```
2. Install Playwright browsers:
   ```bash
   playwright install chromium
   ```
3. Copy `.env.example` to `.env` and fill in your credentials (including Puter API Key):
   ```bash
   cp .env.example .env
   ```
4. Run the bot:
   ```bash
   python main.py
   ```

## Disclaimer

This bot is for educational purposes only. Automated interaction might violate the platform's terms of service.
