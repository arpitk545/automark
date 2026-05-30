import logging
import re
import asyncio
import json
import urllib.request
import websockets
from playwright.async_api import Page

logger = logging.getLogger(__name__)


def _build_prompt(question: str, options: list[str], multiple_answers: int) -> str:
    """Build a detailed prompt for fallback use only."""
    prompt = f"Question: {question}\nOptions:\n"
    for i, opt in enumerate(options):
        prompt += f"[{i}] {opt}\n"

    if multiple_answers > 1:
        prompt += (
            f"\nDetermine the best {multiple_answers} options. "
            "Return ONLY comma-separated integer indices, e.g. 0,2. Nothing else."
        )
    else:
        prompt += (
            "\nDetermine the single best option. "
            "Return ONLY the integer index, e.g. 0. Nothing else."
        )

    return prompt


def _strict_parse_indices(text: str, options_count: int, multiple_answers: int) -> list[int]:
    """Parse answer indices from Gemini's response text."""
    if not text:
        return []

    s = str(text)

    # Prefer patterns like [0] or (0)
    bracket_matches = re.findall(r"\[(\d+)\]", s)

    # Note: We deliberately DO NOT fallback to matching raw integers like \b\d+\b
    # because that causes false positives with section numbers (e.g. 3.3.3) or question numbers (Question 2).

    seen = set()
    out: list[int] = []
    for tok in bracket_matches:
        try:
            idx = int(tok)
        except Exception:
            continue
        if 0 <= idx < options_count and idx not in seen:
            seen.add(idx)
            out.append(idx)

    if len(out) > 1:
        return out
    if multiple_answers == 1:
        return out[:1]
    return out[:multiple_answers]


def parse_best_options_by_text(gemini_response: str, options: list[str], multiple_answers: int = 1, current_question_num: int = 1) -> list[int]:
    """Parse option indices by matching option texts against Gemini's response using substring and word overlap."""
    if not gemini_response or not options:
        return []

    response_lower = gemini_response.lower()
    
    # If the response contains answers for multiple questions, isolate the block for the current question
    if current_question_num > 0:
        # Look for "Question {num}" followed by text until the next "Question X" or end of string
        q_block_match = re.search(rf"question\s*{current_question_num}\b(.*?)(?:question\s*\d+\b|$)", response_lower, re.DOTALL)
        if q_block_match:
            response_lower = q_block_match.group(1)
    
    # Try to isolate explicit answers to prevent false positives from reference tables
    # Matches patterns like "Correct Answer: X", "answer for the question is:\n\nX"
    ans_matches = re.findall(r"(?:correct\s+)?answers?(?:\s+for[^\n:]+)?\s*(?:is|are)?\s*[:\-]\s*\*?\*?\s*\n*([^\n]+)", response_lower)
    if ans_matches:
        # Join all extracted answers into a single string for matching
        response_lower = " ".join([m.strip() for m in ans_matches if m.strip()])
    
    # Common stop words to ignore when counting overlaps
    stop_words = {
        "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for", 
        "with", "is", "are", "was", "were", "be", "been", "being", "of", 
        "that", "this", "these", "those", "it", "its", "they", "them", 
        "which", "who", "whom", "as", "by", "from", "about", "into", "through"
    }

    def tokenize(text: str) -> set[str]:
        words = re.findall(r"\b[a-z0-9_-]{2,}\b", text.lower())
        return {w for w in words if w not in stop_words}

    response_tokens = tokenize(response_lower)
    scores = []

    for idx, opt in enumerate(options):
        opt_lower = opt.lower()
        is_sub = False
        if len(opt_lower) > 5 and opt_lower in response_lower:
            is_sub = True
        elif opt_lower in response_lower:
            pattern = r"\b" + re.escape(opt_lower) + r"\b"
            if re.search(pattern, response_lower):
                is_sub = True

        if is_sub:
            score = 1000 + len(opt_lower)
        else:
            opt_tokens = tokenize(opt_lower)
            if not opt_tokens:
                score = 0
            else:
                intersection = opt_tokens.intersection(response_tokens)
                overlap_count = len(intersection)
                jaccard = overlap_count / len(opt_tokens) if opt_tokens else 0
                score = (overlap_count * 10) + (jaccard * 50)
                if overlap_count < 2 and jaccard < 0.5:
                    score = 0

        scores.append((score, idx))

    scores.sort(key=lambda x: x[0], reverse=True)
    matched = [idx for score, idx in scores if score > 0]
    
    exact_matches = [idx for score, idx in scores if score >= 1000]
    if len(exact_matches) > 1:
        return exact_matches
        
    matched = [idx for score, idx in scores if score > 0]
    if not matched:
        return []
    
    # Dynamically group the strongest matches to allow multiple answers
    # if Gemini provided multiple options with similar high match scores.
    best_score = scores[0][0]
    if best_score >= 1000:
        good_matches = [idx for score, idx in scores if score >= 1000]
    else:
        good_matches = [idx for score, idx in scores if score >= best_score * 0.7 and score >= 30]
        if not good_matches:
            good_matches = matched[:1]
            
    return good_matches


async def _find_gemini_sidebar(page: Page):
    """Find Chrome's built-in Gemini sidebar panel via CDP targets.
    
    Returns a dict with 'type' and either 'page' (Playwright Page) or 'url' (websocket url), or None.
    """
    browser = page.context.browser
    if not browser:
        return None

    # Check all existing pages across all contexts
    for ctx in browser.contexts:
        for p in ctx.pages:
            url = p.url.lower()
            try:
                title = (await p.title()).lower()
            except Exception:
                title = ""
            if any(kw in url for kw in [
                "companion", "sidepanel", "glic", "gemini.google.com/prompt", "side-panel"
            ]) or "gemini" in title:
                if "gemini.google.com/app" not in url and not url.startswith("chrome://"):
                    logger.info(f"Found Gemini sidebar page: {url}")
                    return {"type": "page", "page": p}

    # If not found in standard pages, look for webview/page via json endpoint
    try:
        req = urllib.request.urlopen("http://127.0.0.1:9222/json")
        targets = json.loads(req.read().decode("utf-8"))
        for t in targets:
            url = t.get("url", "").lower()
            target_type = t.get("type", "").lower()
            if any(kw in url for kw in ["glic", "companion", "sidepanel", "gemini.google.com/prompt", "side-panel"]) and not url.startswith("chrome://"):
                ws_url = t.get("webSocketDebuggerUrl")
                if ws_url:
                    logger.info(f"Found Gemini target ({target_type}): {url}")
                    return {"type": "ws", "url": ws_url}
    except Exception as e:
        logger.debug(f"JSON endpoint sidebar search error: {e}")

    return None


async def _handle_consent_screens_page(sidebar_page: Page):
    """Detect and click 'OK', 'Okay', 'Got it', 'Get started', 'Agree', or 'Next' buttons in Gemini sidebar Page."""
    consent_selectors = [
        "button:has-text('Got it')",
        "button:has-text('OK')",
        "button:has-text('Okay')",
        "button:has-text('Get started')",
        "button:has-text('Agree')",
        "button:has-text('Accept')",
        "button:has-text('Next')",
        "button:has-text('Continue')",
        "button:has-text('I agree')",
        "button:has-text('Agree and continue')",
        "a:has-text('Got it')",
        "a:has-text('OK')",
        "a:has-text('Okay')",
        "a:has-text('Get started')",
        "span:has-text('Got it')",
        "span:has-text('OK')",
        "span:has-text('Okay')",
        "span:has-text('Get started')",
    ]
    
    for attempt in range(3):
        clicked_any = False
        for sel in consent_selectors:
            try:
                locs = await sidebar_page.locator(sel).all()
                for loc in locs:
                    if await loc.is_visible():
                        btn_text = (await loc.inner_text()).strip()
                        logger.info(f"Found consent/welcome button in page: '{btn_text}' - Clicking it!")
                        await loc.click(force=True)
                        await asyncio.sleep(1.5)
                        clicked_any = True
                        break
            except Exception:
                pass
        if not clicked_any:
            break


async def _open_gemini_sidebar(page: Page):
    """Try to open Chrome's Gemini sidebar using various methods.
    
    If auto-opening fails, polls and waits for the user to open it manually.
    Returns a dict with type and page/url info, or None.
    """
    browser = page.context.browser
    if not browser:
        return None

    # Method 1: Already open? Check existing pages/targets
    sidebar = await _find_gemini_sidebar(page)
    if sidebar:
        logger.info("Gemini sidebar already open!")
        if sidebar["type"] == "page":
            await _handle_consent_screens_page(sidebar["page"])
        return sidebar

    # Method 2: Try keyboard shortcuts to open the companion panel
    try:
        await page.bring_to_front()
        await asyncio.sleep(0.5)
    except Exception:
        pass

    shortcuts = [
        "Alt+g",
        "Alt+G",
        "Control+Shift+Space",
    ]
    
    for shortcut in shortcuts:
        try:
            logger.info(f"Trying keyboard shortcut: {shortcut}")
            await page.keyboard.press(shortcut)
            await asyncio.sleep(3)
            
            sidebar = await _find_gemini_sidebar(page)
            if sidebar:
                logger.info(f"Gemini sidebar opened via {shortcut}!")
                if sidebar["type"] == "page":
                    await _handle_consent_screens_page(sidebar["page"])
                return sidebar
        except Exception:
            pass

    # Method 3: Fallback - Wait for manual sidebar open
    logger.info("==================================================================")
    logger.info("Gemini sidebar not detected. PLEASE OPEN 'Ask Gemini' MANUALLY.")
    logger.info("Click the Gemini icon in Chrome's top toolbar or open it.")
    logger.info("The bot will wait for you to open it...")
    logger.info("==================================================================")

    for attempt in range(45):  # Wait up to 90 seconds
        sidebar = await _find_gemini_sidebar(page)
        if sidebar:
            logger.info("Gemini sidebar detected! Continuing...")
            if sidebar["type"] == "page":
                await _handle_consent_screens_page(sidebar["page"])
            return sidebar
        await asyncio.sleep(2)

    logger.warning("Timed out waiting for Gemini sidebar to be opened manually.")
    return None


async def _interact_with_sidebar(sidebar_info: dict, prompt: str) -> str:
    """Type a prompt into the Gemini sidebar and get the response."""
    if sidebar_info["type"] == "page":
        # Handle standard page-based sidebar
        sidebar_page = sidebar_info["page"]
        await _handle_consent_screens_page(sidebar_page)
        
        # Find the input box in the sidebar
        input_box = None
        input_selectors = [
            "textarea",
            "div[contenteditable='true']",
            "[role='textbox']",
            "rich-textarea .ql-editor",
            "rich-textarea",
            "input[type='text']",
        ]
        
        for _ in range(15):
            for sel in input_selectors:
                try:
                    locs = await sidebar_page.locator(sel).all()
                    for loc in locs:
                        if await loc.is_visible():
                            input_box = loc
                            break
                except Exception:
                    pass
                if input_box:
                    break
            if input_box:
                break
            await asyncio.sleep(1)
        
        if not input_box:
            logger.warning("Could not find input box in Gemini sidebar page.")
            return ""
        
        logger.info(f"Typing into Gemini sidebar page: '{prompt}'")
        await input_box.click()
        await asyncio.sleep(0.1)
        await sidebar_page.keyboard.insert_text(prompt)
        
        logger.info("Adding spaces with 1-second delays as requested...")
        await asyncio.sleep(1.0)
        await sidebar_page.keyboard.press("Space")
        await asyncio.sleep(1.0)
        await sidebar_page.keyboard.press("Space")
        
        await sidebar_page.keyboard.press("Enter")
        
        # Wait for response
        logger.info("Waiting for Gemini sidebar response...")
        await asyncio.sleep(5)
        
        response_selectors = [
            ".message-content",
            "[class*='response']",
            "[class*='answer']",
            "model-response",
            ".markdown-body",
            "[class*='message-text']",
            "[class*='model-response']",
            ".response-container",
        ]
        
        answer_text = ""
        previous_text = ""
        stable_count = 0
        
        for _ in range(20):
            for sel in response_selectors:
                try:
                    loc = sidebar_page.locator(sel).last
                    if await loc.count() > 0:
                        text = await loc.inner_text()
                        if text and len(text) > 5:
                            answer_text = text
                            break
                except Exception:
                    pass
            
            if not answer_text:
                try:
                    all_text = await sidebar_page.locator("body").inner_text()
                    if all_text and len(all_text) > 50:
                        answer_text = all_text
                except Exception:
                    pass
            
            if answer_text and answer_text == previous_text:
                stable_count += 1
                if stable_count >= 2:
                    break
            else:
                previous_text = answer_text
                stable_count = 0
            
            await asyncio.sleep(1.5)
        
        logger.info(f"Gemini sidebar response: {answer_text[:150]}...")
        return answer_text

    elif sidebar_info["type"] == "ws":
        # Handle websocket-based webview sidebar
        ws_url = sidebar_info["url"]
        logger.info("Connecting to Gemini webview sidebar via WebSocket...")
        
        try:
            async with websockets.connect(ws_url) as ws:
                msg_id = 1
                
                async def cdp_call(method, params=None):
                    nonlocal msg_id
                    req_id = msg_id
                    msg_id += 1
                    await ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
                    while True:
                        resp = json.loads(await ws.recv())
                        if resp.get("id") == req_id:
                            return resp
                
                async def cdp_eval(expression):
                    return await cdp_call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
                
                # Dismiss any consent screen inside webview
                logger.info("Checking for consent/welcome screen inside webview...")
                consent_js = """
                (function() {
                    const words = ['got it', 'ok', 'okay', 'get started', 'agree', 'accept', 'next', 'continue', 'i agree', 'agree and continue'];
                    let clicked = false;
                    const elements = Array.from(document.querySelectorAll('button, a, span, div[role="button"]'));
                    for (const el of elements) {
                        const text = (el.textContent || '').trim().toLowerCase();
                        const isMatch = words.some(w => text === w || (w.length > 2 && text.includes(w)));
                        if (isMatch) {
                            try {
                                el.click();
                                clicked = true;
                            } catch(e) {}
                        }
                    }
                    return clicked;
                })()
                """
                await cdp_eval(consent_js)
                await asyncio.sleep(1.0)
                
                # Get the old response text so we know when the new one arrives
                read_response_js = """
                (function() {
                    const msgs = Array.from(document.querySelectorAll('.message-content, [class*="message-content"], [data-test-id*="message-content"], model-response, .markdown-body'));
                    if (msgs.length > 0) {
                        return msgs[msgs.length - 1].innerText;
                    }
                    return document.body.innerText;
                })()
                """
                res = await cdp_eval(read_response_js)
                old_last_text = res.get("result", {}).get("result", {}).get("value", "")

                # Enter prompt using robust JS execution first (extremely reliable for Angular/React)
                logger.info(f"Inserting prompt into Gemini webview sidebar: '{prompt}'")
                type_js = f"""
                (function() {{
                    const editor = document.querySelector('div[contenteditable=true], rich-textarea div[contenteditable=true]');
                    const textarea = document.querySelector('textarea, rich-textarea textarea, input[type="text"]');
                    if (editor) {{
                        editor.focus();
                        document.execCommand('selectAll', false, null);
                        document.execCommand('delete', false, null);
                        document.execCommand('insertText', false, {json.dumps(prompt)});
                        editor.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        editor.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        return "Typed contenteditable";
                    }} else if (textarea) {{
                        textarea.focus();
                        textarea.value = {json.dumps(prompt)};
                        textarea.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        textarea.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        return "Typed textarea";
                    }}
                    return "No input element found";
                }})()
                """
                type_res = await cdp_eval(type_js)
                input_success = type_res.get("result", {}).get("result", {}).get("value", "")
                logger.info(f"Input method result: {input_success}")
                
                logger.info("Adding spaces with 1-second delays via CDP as requested...")
                await asyncio.sleep(1.0)
                await cdp_call("Input.dispatchKeyEvent", {
                    "type": "keyDown", "text": " ", "unmodifiedText": " ", "key": " "
                })
                await cdp_call("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": " "
                })
                
                await asyncio.sleep(1.0)
                await cdp_call("Input.dispatchKeyEvent", {
                    "type": "keyDown", "text": " ", "unmodifiedText": " ", "key": " "
                })
                await cdp_call("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": " "
                })
                
                logger.info("Attempting to click submit/send button...")
                submit_js = """
                (function() {
                    const selectors = [
                        'button[aria-label*="Send" i]',
                        'button[aria-label*="Submit" i]',
                        '.send-button',
                        '.send-area-button',
                        'rich-textarea ~ button',
                        'rich-textarea + button',
                        'button:has(svg)',
                        'button[type="submit"]',
                        '[data-test-id="go-live-button"] button'
                    ];
                    for (const sel of selectors) {
                        try {
                            const btn = document.querySelector(sel);
                            if (btn && !btn.disabled) {
                                btn.click();
                                return "Clicked selector: " + sel;
                            }
                        } catch(e) {}
                    }
                    const buttons = Array.from(document.querySelectorAll('button'));
                    for (const btn of buttons) {
                        try {
                            const html = btn.innerHTML.toLowerCase();
                            const label = (btn.getAttribute('aria-label') || '').toLowerCase();
                            const txt = btn.innerText.toLowerCase();
                            if (html.includes('send') || html.includes('submit') || label.includes('send') || label.includes('submit') || txt.includes('send') || txt.includes('submit')) {
                                btn.click();
                                return "Clicked by text analysis: " + btn.outerHTML.substring(0, 100);
                            }
                        } catch(e) {}
                    }
                    return "No button clicked";
                })()
                """
                sub_res = await cdp_eval(submit_js)
                logger.info(f"Submit click result: {sub_res.get('result', {}).get('result', {}).get('value', 'unknown')}")
                await asyncio.sleep(0.5)
                
                # Natively press Enter key via CDP as a final submission fallback
                logger.info("Pressing Enter natively as submission fallback...")
                await cdp_call("Input.dispatchKeyEvent", {
                    "type": "keyDown", "windowsVirtualKeyCode": 13, "unmodifiedText": "\\r", "text": "\\r", "key": "Enter", "code": "Enter"
                })
                await cdp_call("Input.dispatchKeyEvent", {
                    "type": "keyUp", "windowsVirtualKeyCode": 13, "key": "Enter", "code": "Enter"
                })
                await asyncio.sleep(0.5)
                
                # Read response with stable-text checking
                logger.info("Waiting for Gemini webview response...")
                await asyncio.sleep(5)
                
                read_response_js = """
                (function() {
                    const msgs = Array.from(document.querySelectorAll('.message-content, [class*="message-content"], [data-test-id*="message-content"], model-response, .markdown-body'));
                    if (msgs.length > 0) {
                        return msgs[msgs.length - 1].innerText;
                    }
                    return document.body.innerText;
                })()
                """
                
                answer_text = ""
                previous_text = ""
                stable_count = 0
                
                for _ in range(40):
                    res = await cdp_eval(read_response_js)
                    text = res.get("result", {}).get("result", {}).get("value", "")
                    
                    # Ensure it's not empty and different from the PREVIOUS question's answer
                    if text and len(text.strip()) > 5 and text != old_last_text:
                        answer_text = text
                    
                    if answer_text and answer_text == previous_text:
                        stable_count += 1
                        if stable_count >= 2:
                            break
                    elif answer_text:
                        previous_text = answer_text
                        stable_count = 0
                    
                    await asyncio.sleep(1.5)
                
                logger.info(f"Gemini webview response: {answer_text[:150]}...")
                return answer_text
                
        except Exception as e:
            logger.error(f"WebSocket interaction failed: {e}")
            return ""

    return ""


async def get_best_answer(
    page: Page,
    question: str,
    options: list[str],
    multiple_answers: int = 1,
    current_question_num: int = 1,
) -> list[int]:
    """Use Chrome's built-in Gemini sidebar to answer quiz questions.
    
    Flow:
    1. Open/find Chrome's Ask Gemini sidebar
    2. Type "solve and give me correct answer" + index formatting instructions
    3. Read the response
    4. Parse answer indices
    
    Returns:
    Daily standard:
      - list[int]: 0-based indices into `options`.
    """

    # Try to open/find the Gemini sidebar
    sidebar = await _open_gemini_sidebar(page)
    
    answer_text = ""
    
    if sidebar:
        # User requested to NOT send dynamic questions/options and only send the exact prompt with a space at the end
        sidebar_prompt = (
            "solve and give me correct answer"
        )
        
        answer_text = await _interact_with_sidebar(sidebar, sidebar_prompt)
    else:
        logger.warning("Could not open Chrome Gemini sidebar.")
        logger.info("The sidebar may need to be opened manually first.")
        logger.info("Please click 'Ask Gemini' in Chrome's toolbar, then restart the bot.")
    
    if not answer_text:
        # Last resort: try to parse answer from question text itself
        logger.warning("No Gemini response. Using fallback logic...")
        return [0]  # Default to first option
    
    indices = _strict_parse_indices(
        answer_text, options_count=len(options), multiple_answers=multiple_answers
    )
    if not indices:
        logger.info("Strict index parsing found no options in Gemini response. Trying text-similarity fallback...")
        indices = parse_best_options_by_text(answer_text, options, multiple_answers, current_question_num)
    
    # If the question calls for multiple answers, allow returning all matched indices without capping to 1
    if len(indices) >= 1:
        logger.info(f"Matched indices: {indices}")
        return indices
        
    logger.warning("Could not match any answer. Defaulting to [0].")
    return [0]
