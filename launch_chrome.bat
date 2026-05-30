@echo off
:: This script is called by main.py automatically.
:: It launches Chrome with remote debugging on port 9222.
:: Profile 1 is used to preserve your logged-in session.

start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" ^
    --remote-debugging-port=9222 ^
    --user-data-dir="C:\Users\arpit\AppData\Local\Google\Chrome\User Data" ^
    --profile-directory="Profile 1" ^
    --no-first-run ^
    --no-default-browser-check