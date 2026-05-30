import asyncio
import logging
import subprocess
import socket
import os
import time
import sys
from dotenv import load_dotenv
from playwright.async_api import async_playwright

# Reconfigure stdout/stderr to UTF-8 to prevent encoding issues on Windows
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

# Import our modular handlers
from auth import login, human_delay
from course import select_unfinished_course, scroll_smoothly, handle_video, handle_interactive_steps, handle_pdf_links, click_next_lesson
from quiz import handle_quiz

# Setup logging terminal output
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s]  %(message)s",
    datefmt="%H:%M:%S"
)
logger = logging.getLogger("MAIN")

# ── Chrome Configuration ──
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CHROME_PROFILE_DIR = r"C:\Users\arpit\AppData\Local\Google\Chrome\User Data"
CHROME_PROFILE_NAME = "Profile 1"
CDP_PORT = 9222


def kill_other_instances():
    """Kill any other running python instances of main.py to prevent locks."""
    my_pid = os.getpid()
    parent_pid = os.getppid()
    logger.info(f"Checking for other running instances of main.py (current PID: {my_pid}, parent PID: {parent_pid})...")
    try:
        # PowerShell to find and kill other python processes containing 'main.py'
        # Exclude both the current PID and parent PID to prevent self-termination via virtualenv wrappers
        ps_cmd = (
            f"Get-CimInstance Win32_Process -Filter \"Name = 'python.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*main.py*' -and $_.ProcessId -ne {my_pid} -and $_.ProcessId -ne {parent_pid} }} | "
            f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force; Write-Host \"Killed process $_.ProcessId\" }}"
        )
        res = subprocess.run(
            ["powershell", "-Command", ps_cmd],
            capture_output=True,
            text=True
        )
        output = res.stdout.strip()
        if output:
            logger.info(f"Killed other instances: {output}")
    except Exception as e:
        logger.warning(f"Could not kill other python instances: {e}")


def is_chrome_debug_port_open() -> bool:
    """Check if Chrome is already listening on the CDP port."""
    try:
        with socket.create_connection(("127.0.0.1", CDP_PORT), timeout=1):
            return True
    except (ConnectionRefusedError, OSError):
        return False


def kill_existing_chrome():
    """Kill all running Chrome processes so we can relaunch with debugging."""
    logger.info("Closing existing Chrome instances...")
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", "chrome.exe"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Give Windows time to fully release the profile lock files
        time.sleep(3)
    except Exception as e:
        logger.warning(f"Could not kill Chrome processes: {e}")


def launch_chrome_with_debugging(force_restart: bool = True):
    """Launch the real Google Chrome with remote debugging enabled."""
    if is_chrome_debug_port_open():
        if force_restart:
            logger.info(f"Chrome is already running, but force_restart is True. Closing it to start fresh...")
            kill_existing_chrome()
        else:
            logger.info(f"Chrome is already running with debugging on port {CDP_PORT}.")
            return
    else:
        # Chrome is either not running, or running WITHOUT the debug flag.
        kill_existing_chrome()

    logger.info("Launching your real Google Chrome with remote debugging...")
    # Use PowerShell's Start-Process to fully detach Chrome from Python.
    # Python's subprocess.Popen inherits handles that prevent Chrome's
    # debug server from starting. PowerShell Start-Process avoids this.
    ps_cmd = (
        f'Start-Process '
        f'-FilePath "{CHROME_PATH}" '
        f'-ArgumentList '
        f"\'--remote-debugging-port={CDP_PORT}\',"
        f"\'--user-data-dir={CHROME_PROFILE_DIR}\',"
        f"\'--profile-directory={CHROME_PROFILE_NAME}\',"
        f"\'--no-first-run\',"
        f"\'--no-default-browser-check\'"
    )
    subprocess.run(
        ["powershell", "-Command", ps_cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Wait for Chrome to start listening on the debug port
    logger.info("Waiting for Chrome to be ready...")
    for i in range(40):  # up to 20 seconds
        time.sleep(0.5)
        if is_chrome_debug_port_open():
            logger.info("Chrome is ready!")
            return
    raise RuntimeError(
        f"Chrome did not start listening on port {CDP_PORT} within 20 seconds. "
        "Please check that Google Chrome is installed at the configured path."
    )


async def run_bot():
    """Main workflow entrypoint."""
    # Kill any other python instances of main.py first
    kill_other_instances()

    logger.info("Starting automation bot...")
    load_dotenv()

    # Step 0: Make sure real Chrome is running with CDP and force a clean restart
    launch_chrome_with_debugging(force_restart=True)

    async with async_playwright() as p:
        # Connect to the REAL Chrome via Chrome DevTools Protocol
        logger.info(f"Connecting to Chrome on port {CDP_PORT}...")
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        
        # Use the first (default) browser context — this is YOUR real profile
        context = browser.contexts[0]
        
        # Look for a tab that is already on the learning platform
        page = None
        for p in context.pages:
            if any(kw in p.url.lower() for kw in ["netacad", "skillsforall"]):
                page = p
                logger.info(f"Attached to existing active learning tab: {p.url}")
                break
        
        if not page:
            page = context.pages[0] if context.pages else await context.new_page()

        # Bring the browser page/window to the front
        try:
            logger.info("Bringing Chrome window to front...")
            await page.bring_to_front()
            await asyncio.sleep(1)
        except Exception:
            pass

        try:
            # Step 1 & 2: Login to NetAcad
            if not await login(page):
                logger.error("Failed to authenticate. Stopping.")
                return

            await human_delay(3000, 5000)

            # Step 3: Find and select unfinished course
            if not await select_unfinished_course(page):
                logger.info("No actionable courses found. Exiting.")
                return

            logger.info("Entering course module loop...")
            
            # Application Main Loop
            while True:
                # 8. Handle loading screens safely
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=10000)
                except Exception:
                    pass
                await human_delay(2000, 4000)

                # Step 4: Scroll through content
                await scroll_smoothly(page)
                
                # Check for and click interactive tabs / Steps first so elements become visible
                await handle_interactive_steps(page)
                
                # User requested to completely ignore PDF icons, no action taken.
                # await handle_pdf_links(page)
                
                # Step 5: Check and handle video playback
                await handle_video(page)
                
                # Step 6: Identify quiz questions, resolve, highlight, and select
                # ANY questions found will navigate to Gemini automatically due to ai.py's implementation
                await handle_quiz(page)
                
                # Step 7: Proceed to the next lesson
                next_found = await click_next_lesson(page)
                if not next_found:
                    logger.info("Could not advance. Retrying in a moment...")
                    await human_delay(3000, 5000)
                    
        except Exception as e:
            # 8. Handle errors safely
            if str(e) == "User aborted via interactive shell":
                logger.info("User requested to stop the bot from the interactive shell.")
            else:
                logger.error(f"Critical error during automation loop: {e}", exc_info=True)
        finally:
            # Don't close the browser — it's the user's real Chrome!
            # Just disconnect Playwright from it.
            logger.info("Disconnecting from Chrome (browser stays open)...")
            try:
                await browser.close()
            except Exception:
                pass

if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        logger.info("\nBot execution was interrupted by the user.")