import asyncio
import os
import random
import logging
from playwright.async_api import Page, TimeoutError

logger = logging.getLogger(__name__)

async def human_delay(min_ms: int = 1500, max_ms: int = 4000):
    """Wait for a random duration to mimic human behavior."""
    delay = random.uniform(min_ms, max_ms) / 1000.0
    await asyncio.sleep(delay)

async def login(page: Page) -> bool:
    """Automates the login process for NetAcad."""
    email = os.getenv("NETCAD_EMAIL")
    password = os.getenv("NETCAD_PASSWORD")

    if not email or not password:
        logger.error("Missing NETCAD_EMAIL or NETCAD_PASSWORD in .env file.")
        return False

    # Check if already logged in or on courses dashboard / player
    url_lower = page.url.lower()
    is_login_page = "login" in url_lower or "auth.netacad.com" in url_lower or "authenticate" in url_lower or "login-actions" in url_lower
    has_session_keyword = any(kw in url_lower for kw in ["portal", "courses", "skillsforall.com", "learning", "content", "launch", "curriculum", "dashboard"])
    
    if not is_login_page and has_session_keyword:
        logger.info(f"Detected active session ({page.url}). Skipping login.")
        return True

    logger.info("Navigating to login page...")
    for attempt in range(3):
        try:
            await page.goto("https://www.netacad.com/login", wait_until="domcontentloaded")
            break
        except Exception as e:
            logger.warning(f"Failed to navigate (attempt {attempt+1}): {e}")
            await human_delay(2000, 4000)
    else:
        logger.error("Could not reach login page after 3 attempts.")
        return False
        
    try:
        await human_delay(2000, 4000)
        # If we find "My Learning" link/button on the login page (or header), click it to skip login!
        my_learning_selector = "a:has-text('My Learning'), button:has-text('My Learning'), span:has-text('My Learning')"
        my_learning = page.locator(my_learning_selector).first
        if await my_learning.count() > 0 and await my_learning.is_visible():
            logger.info("Found 'My Learning' button on the page! Clicking it to bypass credentials input...")
            await my_learning.click()
            await human_delay(3000, 5000)
            return True

        # If we got redirected directly to learning dashboard after navigating to login, skip credentials input
        if "portal" in page.url or "courses" in page.url:
            logger.info("Redirected directly to dashboard. Skipping login input.")
            return True


        # Note: Selectors must be verified and adjusted against live DOM
        logger.info(f"Page loaded. Current URL: {page.url}")
        logger.info("Entering email...")
        
        # Adding more generic selectors for email input to handle redirects (like PingIdentity, Okta, Cisco ID, Keycloak)
        email_selector = "input#username, input#email, input[type='email'], input[name='email'], input[name='username'], input[name='pf.username'], input#okta-signin-username, input#userInput"
        await page.wait_for_selector(email_selector, timeout=20000)
        await page.fill(email_selector, email) 
        await human_delay(500, 1500)
        await page.keyboard.press("Enter")
        await human_delay(3000, 5000)

        logger.info(f"After email enter. Current URL: {page.url}")
        logger.info("Entering password...")
        password_selector = "input#password, input[type='password'], input[name='password']"
        await page.wait_for_selector(password_selector, timeout=20000)
        await page.fill(password_selector, password)
        await human_delay(500, 1500)
        
        await page.keyboard.press("Enter")
        
        # Wait for dashboard to load
        await page.wait_for_load_state("networkidle")
        logger.info("Login process completed.")
        return True
    except TimeoutError:
        logger.error("Timed out waiting for login elements.")
    except Exception as e:
        logger.error(f"Login failed: {e}")
    
    return False
