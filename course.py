import logging
import asyncio
import builtins
from playwright.async_api import Page, TimeoutError
from auth import human_delay

logger = logging.getLogger(__name__)

import sys

async def interactive_shell(page: Page):
    """Provides a manual interactive shell when the bot gets stuck, with a 300s auto-continue."""
    logger.warning("Bot is blocked or asked for help. Entering interactive mode...")
    while True:
        sys.stdout.write("[BOT] What should I do? (type 'c' to continue, 'click <selector>' to click, 'eval <js>' to run JS, 'quit' to exit) [auto 'c' in 5s]: ")
        sys.stdout.flush()
        
        cmd = "c"
        
        if sys.platform == 'win32':
            import msvcrt
            start_time = asyncio.get_event_loop().time()
            input_chars = []
            
            while asyncio.get_event_loop().time() - start_time < 5:
                if msvcrt.kbhit():
                    char = msvcrt.getwche()
                    if char == '\r' or char == '\n':
                        print()
                        cmd = ''.join(input_chars)
                        break
                    elif char == '\x08': # backspace
                        if input_chars:
                            input_chars.pop()
                            sys.stdout.write(" \x08")
                            sys.stdout.flush()
                    else:
                        input_chars.append(char)
                else:
                    await asyncio.sleep(0.1)
            
            if not input_chars and (asyncio.get_event_loop().time() - start_time >= 5):
                print("c (auto-continued)")
        else:
            # Fallback for non-Windows (or just use standard input if needed)
            try:
                cmd = await asyncio.wait_for(asyncio.to_thread(builtins.input, ""), timeout=5)
            except asyncio.TimeoutError:
                print("c (auto-continued)")
                cmd = 'c'

        cmd = cmd.strip()
        if not cmd:
            cmd = "c"
            
        if cmd.lower() in ('c', 'continue'):
            break
        elif cmd.lower() in ('q', 'quit', 'exit'):
            raise Exception("User aborted via interactive shell")
        elif cmd.startswith("click"):
            sel = cmd[5:].strip()
            try:
                await page.click(sel)
                print(f"[OK] Clicked '{sel}'")
            except Exception as e:
                print(f"[ERR] Error clicking: {e}")
        elif cmd.startswith("eval"):
            js = cmd[4:].strip()
            try:
                res = await page.evaluate(js)
                print(f"[OK] Result: {res}")
            except Exception as e:
                print(f"[ERR] Error eval: {e}")
        else:
            print("Supported commands: c (continue), click <selector>, eval <js>, q (quit)")


async def scroll_smoothly(page: Page):
    """Smoothly scroll down the page to mimic reading."""
    logger.info("Scrolling through content smoothly...")
    # Attempt to scroll the main body and the main iframe if it exists
    frames = page.frames
    targets = [page]
    if len(frames) > 1:
        # Avoid scrolling tiny iframes, but grab a likely candidate for main content
        for f in frames[1:]:
             targets.append(f)
             
    for target in targets:
        try:
            current_position = await target.evaluate("window.scrollY || document.documentElement.scrollTop")
            last_height = await target.evaluate("document.body.scrollHeight")
            step = 400

            # Only do a few steps if we hit a wall to prevent infinite lock
            max_scrolls = 15
            scroll_count = 0
            
            while current_position < last_height and scroll_count < max_scrolls:
                current_position += step
                await target.evaluate(f"window.scrollTo(0, {current_position})")
                await human_delay(300, 700)
                # It evaluates new height in case of lazy loading
                last_height = await target.evaluate("document.body.scrollHeight")
                scroll_count += 1
        except Exception as e:
            pass

    # Wait a bit after scrolling
    await human_delay(1000, 2000)

async def select_unfinished_course(page: Page) -> bool:
    """Finds and clicks the first enrolled course that isn't 100% complete."""
    url_lower = page.url.lower()
    if any(kw in url_lower for kw in ["launch", "curriculum", "learning/content", "content"]):
        logger.info(f"Already inside a course player ({page.url}). Skipping course selection.")
        return True

    logger.info("Looking for enrolled courses...")
    try:
        # Navigate to Dashboard or click "My Learning" if needed
        logger.info(f"Post-login URL check: {page.url}")
        
        my_learning_locators = page.locator("a:has-text('My Learning'), button:has-text('My Learning'), span:has-text('My Learning')").first
        if await my_learning_locators.count() > 0 and await my_learning_locators.is_visible():
            logger.info("Clicking 'My Learning'...")
            try:
                await my_learning_locators.click()
                await page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            await human_delay(3000, 5000)
        elif "dashboard" not in page.url.lower() and "learning" not in page.url.lower():
            logger.info("Navigating to https://www.netacad.com/dashboard ...")
            try:
                await page.goto("https://www.netacad.com/dashboard", wait_until="domcontentloaded", timeout=10000)
            except Exception:
                pass
            await human_delay(3000, 5000)

        # Wait a bit longer and check if we are on the dashboard
        logger.info(f"Dashboard URL check: {page.url}")
        
        # Extract course cards dynamically using a broader net for the learning cards
        logger.info("Extracting available courses from the page...")
        await human_delay(3000, 5000)
        card_locators = page.locator(".course-card, .card, div[class*='Card'], div:has(> img) ~ div:has(h3), article, .learning-item-card, a.learning-item")
        count = await card_locators.count()
        
        if count == 0:
            logger.warning("Could not auto-detect course cards! Dropping to interactive shell...")
            await interactive_shell(page)
            # After interactive shell, check if we are now in a course player
            url_lower = page.url.lower()
            if any(kw in url_lower for kw in ["launch", "curriculum", "learning/content", "content"]):
                logger.info("Course player detected after interactive session.")
                return True
            logger.warning("Still not inside a course player page. Exiting course selection.")
            return False

        print("\n=== SELECT A COURSE ===")
        options = []
        for i in range(count):
            card = card_locators.nth(i)
            text = await card.inner_text()
            # Try to grab just a clean snippet (e.g., GEC Khagaria...)
            lines = [line.strip() for line in text.split('\n') if line.strip()]
            snippet = " | ".join(lines[:4])
            print(f"[{i}] {snippet}")
            options.append(card)
        print("=======================\n")

        choice = await asyncio.to_thread(builtins.input, "Enter a number to open course (or 'm' for interactive shell): ")
        if choice.lower() == 'm':
            await interactive_shell(page)
            url_lower = page.url.lower()
            return any(kw in url_lower for kw in ["launch", "curriculum", "learning/content", "content"])
            
        try:
            val = int(choice)
            logger.info(f"Clicking option {val}...")
            btn = options[val].locator("a, button, [role='button'], [class*='btn']").first
            if await btn.is_visible():
                await btn.click()
            else:
                await options[val].click()
            await page.wait_for_load_state("domcontentloaded")
            await human_delay(3000, 5000)
            return True
        except Exception as e:
            logger.error(f"Error clicking the chosen course: {e}")
            await interactive_shell(page)
            url_lower = page.url.lower()
            return any(kw in url_lower for kw in ["launch", "curriculum", "learning/content", "content"])

    except Exception as e:
        logger.error(f"Failed to find courses. Current URL: {page.url}")
        await interactive_shell(page)
        url_lower = page.url.lower()
        return any(kw in url_lower for kw in ["launch", "curriculum", "learning/content", "content"])


async def handle_video(page: Page) -> bool:
    """Detects video in lesson, plays it, fast-forwards to the end, and opens transcripts."""
    videos = await page.locator("video").count()
    clicked_any = False
    
    # Also look for iframes that might contain videos
    frames = [page] + page.frames[1:]
    
    for frame in frames:
        try:
            video_locator = frame.locator("video")
            v_count = await video_locator.count()
            if v_count > 0:
                logger.info(f"Detected {v_count} video(s) in this frame. Attempting playback and fast-forward...")
                await human_delay(1000, 2000)
                
                # Play and fast-forward all videos found
                for i in range(v_count):
                    v = video_locator.nth(i)
                    await v.evaluate("""el => {
                        el.muted = true; // Mute to avoid autoplay blocks
                        el.play().catch(e => console.log(e));
                        if (el.duration) {
                            el.currentTime = el.duration - 1.0; // Fast forward to 1 sec before end
                        }
                    }""")
                    logger.info("Video fast-forwarded to completion.")
                clicked_any = True
                
                # Click the Show Transcript button if it exists
                transcript_btn = frame.locator("button:has-text('Transcript'), button:has-text('show transcript'), [aria-label*='Transcript']").first
                if await transcript_btn.is_visible(timeout=1000):
                    logger.info("Clicking Show Transcript...")
                    await transcript_btn.click()
                    await human_delay(1000, 2000)
                    
            # Check for generic big "Play" buttons overlaid on videos
            play_btns = await frame.locator("button.play-button, .vjs-big-play-button, .ytp-large-play-button, [aria-label='Play']").all()
            for btn in play_btns:
                if await btn.is_visible():
                    logger.info("Found a generic overlay Play button. Clicking it...")
                    await btn.click()
                    await human_delay(2000, 3000)
                    clicked_any = True
        except Exception as e:
            pass

    return clicked_any

async def handle_interactive_steps(page: Page) -> bool:
    """Clicks through interactive tabs / steps / buttons on the page to trigger completion."""
    frames = [page] + page.frames[1:]
    clicked_any = False
    for frame in frames:
        try:
            # Broadened selector to catch interactive icons, steps, tabs, plus icons, accordion headers
            selectors = "button:has-text('Step'), div.mat-tab-label, button.tab, [role='tab'], .plus-icon, .accordion-header, button.interactive-element, polygon, button:has-text('Analyze'), button:has-text('Submit'), .hotspot, .clickable"
            elements = await frame.locator(selectors).all()
            for i, el in enumerate(elements):
                if await el.is_visible():
                    try:
                        # ANTI-PDF Check: If this element or its link says PDF, skip it entirely!
                        el_html = (await el.evaluate("el => el.outerHTML")).lower()
                        if "pdf" in el_html or "resources" in el_html:
                            continue
                            
                        # Check properties to avoid double clicking tabs
                        is_selected = await el.evaluate("el => el.getAttribute('aria-selected') === 'true' || el.classList.contains('active') || el.classList.contains('selected')")
                        if not is_selected:
                            logger.info(f"Clicking interactive element {i+1}...")
                            await el.scroll_into_view_if_needed()
                            await el.click(force=True)
                            await human_delay(1500, 3000)
                            clicked_any = True
                            
                            # Scroll down slightly after clicking to progress the page height
                            try:
                                await page.mouse.wheel(0, 300)
                            except:
                                pass
                    except Exception as e:
                        pass
        except Exception:
            pass
    return clicked_any

async def handle_pdf_links(page: Page) -> bool:
    """Finds PDF icons or links, clicks them briefly, and comes back."""
    frames = [page] + page.frames[1:]
    clicked_any = False
    for frame in frames:
        try:
            selectors = "a[href$='.pdf'], a:has-text('PDF'), button:has-text('PDF')"
            pdfs = await frame.locator(selectors).all()
            for pdf in pdfs:
                if await pdf.is_visible():
                    # Check if the PDF has the text 'resources' or is in the sidebar
                    pdf_text = (await pdf.inner_text()).lower()
                    if "resources" in pdf_text:
                        logger.info("Ignoring 'Resources' PDF.")
                        continue
                        
                    logger.info("Found a PDF link/icon. Clicking it...")
                    
                    # Create a new page context receiver before clicking in case it opens a new tab
                    async with page.context.expect_page(timeout=5000) as new_page_info:
                        try:
                            # Use evaluate click to prevent navigation blocking
                            await pdf.evaluate("el => { if(el.target !== '_blank') el.target = '_blank'; el.click(); }")
                        except:
                            await pdf.click(modifiers=["Control"])
                            
                    try:
                        new_page = await new_page_info.value
                        await new_page.wait_for_load_state()
                        await human_delay(2000, 3000)
                        logger.info("Closing PDF tab and returning...")
                        await new_page.close()
                    except TimeoutError:
                        logger.info("PDF opened locally or download triggered instead of a new tab.")
                    
                    clicked_any = True
        except Exception:
            pass
    return clicked_any

async def is_sidebar_active_item_completed(page: Page) -> bool:
    """Checks the left sidebar to ensure the currently active section has a green completed mark."""
    logger.info("Checking sidebar to ensure current section is marked as complete...")
    try:
        # Evaluate via JS: Look for the active link in the sidebar, then check if it contains a green/check indicator
        is_completed = await page.evaluate("""() => {
            // Find the active item in the sidebar
            let activeItem = document.querySelector('.active, [aria-current="page"], .selected, li.current');
            if (!activeItem) activeItem = document.activeElement;
            
            // If we can't definitively find it, we'll try to find an item with 'module' or a tree structure
            if (!activeItem) {
                // look for visually highlighted tree elements
                let highlights = document.querySelectorAll('.active-tree-node, .tree-node-selected');
                if (highlights.length > 0) activeItem = highlights[0];
            }
            if (!activeItem) return true;
            
            // Check if active item or its parent has a green checkmark, check, success status, or the icon itself is green
            let html = activeItem.outerHTML + (activeItem.parentElement ? activeItem.parentElement.outerHTML : '');
            let hasGreen = html.includes('success') || html.includes('check') || html.includes('green') || html.includes('completed') || html.includes('100%') || html.includes('is-completed') || html.includes('node-completed') || html.includes('icon-completed');
            
            // also check computed style for colors that are green or if any child SVG represents a checkmark (often <svg> inside <mat-icon>)
            if (!hasGreen) {
                let svgs = activeItem.querySelectorAll('svg, img');
                for (let i=0; i<svgs.length; i++) {
                    if (svgs[i].outerHTML.includes('check') || svgs[i].outerHTML.includes('success')) {
                        hasGreen = true; break;
                    }
                }
            }
            return hasGreen;
        }""")
        
        if is_completed:
            logger.info("Sidebar indicates current section IS COMPLETE.")
        else:
            logger.info("Sidebar indicates current section is NOT YET COMPLETED. Need to finish tasks on page!")
            
        return is_completed
    except Exception as e:
        logger.warning(f"Could not verify sidebar completion: {e}")
        return True # Default to true so we don't dead-lock

async def advance_via_sidebar(page: Page) -> bool:
    """Fallback method: parses the entire sidebar to find the very first UNCOMPLETED lesson, and clicks it."""
    try:
        logger.info("Attempting to switch to the first UNCOMPLETED module via the sidebar...")
        clicked = await page.evaluate("""() => {
            // Find all possible sidebar items that we can click mathematically, including tree nodes
            let items = Array.from(document.querySelectorAll('a.learning-item, li.section-item a, .sidebar-link, a[role="menuitem"], .tree-node, .nav-item'));
            // Filter out items that are not clickable to prevent errors
            items = items.filter(el => el.offsetHeight > 0 || el.innerText.trim().length > 0);
            
            for (let el of items) {
                // Check if it's already marked green/completed
                let html = el.outerHTML + (el.parentElement ? el.parentElement.outerHTML : '');
                let hasGreen = html.includes('success') || html.includes('check') || html.includes('green') || html.includes('completed') || html.includes('100%') || html.includes('is-completed') || html.includes('node-completed') || html.includes('icon-completed');
                
                if (!hasGreen) {
                    let svgs = el.querySelectorAll('svg, img');
                    for (let i=0; i<svgs.length; i++) {
                        if (svgs[i].outerHTML.includes('check') || svgs[i].outerHTML.includes('success') || svgs[i].outerHTML.includes('completed')) {
                            hasGreen = true; break;
                        }
                    }
                }
                
                // If we found an item that is NOT green, this is the one we want to jump to!
                if (!hasGreen) {
                    el.scrollIntoView({behavior: 'smooth', block: 'center'});
                    el.click();
                    return true;
                }
            }
            return false;
        }""")
        if clicked:
            await human_delay(2000, 4000)
            return True
    except Exception as e:
        logger.debug(f"Sidebar advance failed: {e}")
    return False

async def click_next_lesson(page: Page) -> bool:
    """Finds and clicks the 'Next' lesson button (`>` or Next text).
    Always tries to advance — does NOT block on sidebar completion status."""
    url_lower = page.url.lower()
    if not any(kw in url_lower for kw in ["launch", "curriculum", "learning/content", "content"]):
        logger.warning("Not inside a course player page. Cannot advance lesson.")
        return False

    try:
        # Try advancing via sidebar first (jump to next unfinished lesson)
        if await advance_via_sidebar(page):
            logger.info("Advanced using sidebar to the next unfinished lesson.")
            return True

        # Check all possible frames because NetAcad puts content in an iframe
        frames_to_check = [page] + page.frames[1:]
        
        for frame in frames_to_check:
            try:
                next_btn = frame.locator(
                    "button:has-text('Next'), a:has-text('Next'), "
                    "button[aria-label*='Next'], button[aria-label*='next'], "
                    ".next-btn, button:has([data-icon='chevron-right']), "
                    "svg[class*='chevron-right'], svg[data-icon='chevron-right'], "
                    "button[aria-label='Next topic']"
                ).last
                if await next_btn.is_visible(timeout=2000):
                    logger.info("Clicking Next lesson arrow/button...")
                    await human_delay(1000, 2500)
                    await next_btn.click()
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except Exception:
                        pass
                    return True
            except Exception:
                continue

        logger.warning("Could not find Next button. Trying to advance anyway...")
        return False
    except Exception as e:
        logger.error(f"Error clicking next lesson: {e}")
        return False

