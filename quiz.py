import logging
import re
import asyncio
import os
from PIL import Image
try:
    import pytesseract
except Exception:
    pytesseract = None

from playwright.async_api import Page
from ai import get_best_answer
from auth import human_delay

logger = logging.getLogger(__name__)

# Words/phrases that indicate a non-quiz element (cookie banners, consent dialogs, skip buttons)
_JUNK_KEYWORDS = [
    "cookie", "consent", "privacy", "gdpr", "onetrust",
    "targeting cookies", "performance cookies", "functional cookies",
    "strictly necessary", "checkbox label",
    "skip all", "skip question", "skip assessment", "skip",
    "next question", "previous question"
]


def _is_junk_option(text: str) -> bool:
    """Return True if the option text looks like a cookie consent checkbox."""
    lower = text.lower().strip()
    if not lower or lower == "checkbox label":
        return True
    for kw in _JUNK_KEYWORDS:
        if kw in lower:
            return True
    return False


def _is_junk_frame(frame) -> bool:
    """Return True if the frame is a cookie consent/tracking iframe."""
    try:
        url = frame.url.lower()
        for kw in ["cookie", "consent", "onetrust", "privacy", "gdpr",
                    "recaptcha", "google.com/recaptcha"]:
            if kw in url:
                return True
        name = (frame.name or "").lower()
        for kw in ["cookie", "consent", "onetrust"]:
            if kw in name:
                return True
    except Exception:
        pass
    return False


async def handle_quiz(page: Page) -> bool:
    """Full quiz automation: Start -> Answer each question -> Submit -> Next -> repeat.
    
    Iterates through ALL non-junk frames looking for quiz elements.
    When it finds a Start button or active quiz, it handles the full flow.
    """

    # Build frame list: main page + all iframes, skip cookie/consent junk
    frames_to_check = [page]
    for f in page.frames[1:]:
        if not _is_junk_frame(f):
            frames_to_check.append(f)

    quiz_processed = False

    for frame in frames_to_check:
        try:
            # ──────────────────────────────────────────
            # STEP 1: Click 'Start' button if present
            # ──────────────────────────────────────────
            start_btn = frame.locator(
                "button:has-text('Start'), a:has-text('Start'), "
                "div[role='button']:has-text('Start'), "
                "button:has-text('Take Assessment'), "
                "button:has-text('Begin'), "
                "button:has-text('Retry')"
            ).first

            try:
                if await start_btn.is_visible(timeout=2000):
                    logger.info("Found 'Start' button! Clicking it...")
                    await start_btn.click(timeout=3000)
                    await human_delay(2000, 3000)
                    quiz_processed = True
                    # Return immediately so the page can load the actual quiz
                    return True
            except Exception:
                pass

            # ──────────────────────────────────────────
            # STEP 2: Loop through all questions
            # ──────────────────────────────────────────
            max_questions = 20
            questions_answered = 0

            for q_round in range(max_questions):
                await human_delay(500, 1000)

                # Re-build frame list each round (frames can detach after Submit)
                active_frame = None
                try:
                    # First check if our current frame is still alive
                    await frame.locator("body").count()
                    active_frame = frame
                except Exception:
                    # Frame detached — try to find a new quiz frame
                    for f in [page] + page.frames[1:]:
                        if _is_junk_frame(f):
                            continue
                        try:
                            await f.locator("body").count()
                            # Check if this frame has quiz content
                            has_question = False
                            for tag in ["h1", "h2", "h3", "h4"]:
                                try:
                                    qh = f.locator(f"{tag}:has-text('Question')").first
                                    if await qh.count() > 0 and await qh.is_visible(timeout=500):
                                        has_question = True
                                        break
                                except Exception:
                                    pass
                            if has_question:
                                active_frame = f
                                break
                        except Exception:
                            continue

                if not active_frame:
                    if questions_answered > 0:
                        logger.info(f"Quiz frame gone. Answered {questions_answered} questions.")
                    break

                # Check if a question is visible
                question_visible = await _is_question_visible(active_frame)
                if not question_visible:
                    # Check if a confirmation screen is visible!
                    handled_confirm = await _handle_confirmation_screen(active_frame)
                    if handled_confirm:
                        logger.info("Handled confirmation screen. Waiting to see if quiz completes...")
                        await human_delay(500, 1000)
                        quiz_processed = True
                        continue

                    if questions_answered > 0:
                        logger.info(f"No more questions. Answered {questions_answered} total.")
                    break

                quiz_processed = True
                questions_answered += 1

                # ── Extract question text ──
                try:
                    q_text = await _extract_question_text(active_frame)
                except Exception:
                    q_text = ""
                
                if not q_text or len(q_text.strip()) < 5:
                    logger.warning("Could not extract question text. Trying Submit to advance...")
                    await _click_submit(active_frame)
                    continue

                # ── Extract options ──
                try:
                    options_texts, option_locators, is_checkbox = await _extract_options(active_frame)
                except Exception:
                    options_texts, option_locators, is_checkbox = [], [], False
                
                if not options_texts:
                    logger.warning("No answer options found. Trying Submit to advance...")
                    await _click_submit(active_frame)
                    continue

                # ── Detect number of answers needed ──
                num_answers = _detect_num_answers(q_text, is_checkbox, len(options_texts))

                # ── Print question info ──
                print(f"\n{'='*60}")
                print(f"QUESTION {questions_answered}:")
                print(f"{q_text.strip()[:300]}")
                print(f"{'-'*60}")
                print("OPTIONS:")
                for idx, opt in enumerate(options_texts):
                    print(f"  [{idx}] {opt}")
                print(f"  -> Need to select: {num_answers} answer(s)")
                print(f"{'='*60}")

                # ── Ask Gemini for the answer ──
                logger.info(f"Asking Gemini for answer (need {num_answers}) for Question {questions_answered}...")
                try:
                    best_indices = await get_best_answer(
                        page, q_text, options_texts, multiple_answers=num_answers, current_question_num=questions_answered
                    )
                except Exception as e:
                    logger.error(f"Gemini error: {e}")
                    best_indices = []

                if not isinstance(best_indices, list):
                    best_indices = [best_indices]

                if not best_indices:
                    logger.warning("Gemini returned no answer! Selecting first option as fallback.")
                    best_indices = [0]

                print(f"\n>> AI SELECTED:")
                for b_idx in best_indices:
                    if 0 <= b_idx < len(options_texts):
                        print(f"   [{b_idx}] {options_texts[b_idx]}")
                print()

                # ── Select the answer(s) ──
                for best_index in best_indices:
                    if 0 <= best_index < len(option_locators):
                        loc = option_locators[best_index]
                        logger.info(f"Selecting [{best_index}]: {options_texts[best_index][:50]}...")

                        try:
                            await loc.scroll_into_view_if_needed(timeout=2000)
                        except Exception:
                            pass
                        await human_delay(100, 300)

                        try:
                            await loc.evaluate("""(el) => {
                                el.scrollIntoView({behavior: 'instant', block: 'center'});
                                el.click();
                                if (el.tagName === 'INPUT') {
                                    el.checked = true;
                                    el.dispatchEvent(new Event('change', {bubbles: true}));
                                    el.dispatchEvent(new Event('input', {bubbles: true}));
                                }
                                // Also try to click the associated label for framework reactivity
                                const id = el.getAttribute('id');
                                if (id) {
                                    const lbl = document.querySelector(`label[for="${id}"]`);
                                    if (lbl) lbl.click();
                                }
                                const parentLbl = el.closest('label');
                                if (parentLbl && parentLbl !== el) parentLbl.click();
                            }""", timeout=2000)
                        except Exception:
                            pass

                        try:
                            await loc.click(force=True, timeout=2000)
                        except Exception:
                            pass

                        await human_delay(100, 200)

                await human_delay(200, 400)

                # ── Click Submit ──
                try:
                    submitted = await _click_submit(active_frame)
                    if submitted:
                        logger.info("Submitted! Waiting for next question...")
                        await human_delay(500, 1000)
                    else:
                        logger.warning("Could not find Submit button.")
                except Exception:
                    logger.warning("Submit failed (frame may have changed).")

                # ── Check for quiz completion ──
                try:
                    if await _is_quiz_complete(active_frame):
                        logger.info("Quiz appears to be complete!")
                        break
                except Exception:
                    pass

            if questions_answered > 0:
                break  # Don't check other frames if we already handled a quiz

        except Exception as e:
            logger.error(f"Quiz handling error in frame: {e}")
            continue

    if quiz_processed:
        logger.info(f"Quiz processing finished.")
    return quiz_processed


# ──────────────────────────────────────────────────────────
# Helper functions
# ──────────────────────────────────────────────────────────

async def _is_question_visible(frame) -> bool:
    """Check if there's a quiz question currently visible on the page."""
    for tag in ["h1", "h2", "h3", "h4"]:
        try:
            loc = frame.locator(f"{tag}:has-text('Question')").first
            if await loc.count() > 0 and await loc.is_visible(timeout=1500):
                return True
        except Exception:
            pass

    # Check for Submit button + radio/checkbox inputs together
    try:
        submit = frame.locator("button:has-text('Submit')").first
        if await submit.count() > 0 and await submit.is_visible(timeout=1000):
            inputs = frame.locator("input[type='radio'], input[type='checkbox']")
            if await inputs.count() >= 2:
                return True
    except Exception:
        pass

    return False


async def _extract_question_text(frame) -> str:
    """Extract the question text from the quiz page."""
    q_text = ""

    # Strategy 1: Look for question header + following text
    try:
        question_section = frame.locator(
            "h1:has-text('Question'), h2:has-text('Question'), "
            "h3:has-text('Question'), h4:has-text('Question')"
        ).first

        if await question_section.count() > 0 and await question_section.is_visible():
            parent = question_section.locator("xpath=..")
            full_text = await parent.inner_text()
            full_text = re.sub(r"^Question\s+\d+\s*", "", full_text, flags=re.IGNORECASE).strip()
            if len(full_text) > 10:
                q_text = full_text
    except Exception as e:
        logger.debug(f"Question extraction strategy 1 failed: {e}")

    # Strategy 2: Get paragraph text (filter out cookie junk)
    if not q_text or len(q_text) < 10:
        try:
            paragraphs = await frame.locator(
                "p, .question-text, .question-title, .stem, .prompt, "
                "[class*='question-body'], [class*='question-content']"
            ).all()
            texts = []
            for p in paragraphs:
                try:
                    if await p.is_visible():
                        text = (await p.inner_text()).strip()
                        if text and len(text) > 10 and not _is_junk_option(text):
                            texts.append(text)
                except Exception:
                    pass
            if texts:
                q_text = "\n".join(texts[:5])
        except Exception as e:
            logger.debug(f"Question extraction strategy 2 failed: {e}")

    # Strategy 3: OCR fallback
    if (not q_text or len(q_text) < 10) and pytesseract:
        try:
            tesseract_path = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
            if os.path.exists(tesseract_path):
                pytesseract.pytesseract.tesseract_cmd = tesseract_path

            screenshot_path = os.path.join(os.getcwd(), "question_ocr.png")
            await frame.locator("body").screenshot(path=screenshot_path)
            img = Image.open(screenshot_path)
            q_text = pytesseract.image_to_string(img, lang="eng").strip()
        except Exception as e:
            logger.debug(f"OCR extraction failed: {e}")

    # Clean up
    if q_text:
        q_text = q_text.replace('\u200b', '').replace('\u200c', '').replace('\u200d', '').replace('\ufeff', '')
        q_text = "\n".join([line for line in q_text.splitlines() if line.strip()])
        q_text = q_text[:1500]

    return q_text


async def _extract_options(frame) -> tuple[list[str], list, bool]:
    """Extract answer options from the quiz. Filters out cookie consent junk."""
    options_texts: list[str] = []
    option_locators = []
    is_checkbox = False

    input_locators = await frame.locator(
        "input[type='radio'], input[type='checkbox']"
    ).all()

    if not input_locators:
        input_locators = await frame.locator(
            "[role='radio'], [role='checkbox']"
        ).all()

    if input_locators:
        try:
            checkbox_count = await frame.locator("input[type='checkbox'], [role='checkbox']").count()
            is_checkbox = checkbox_count > 0
        except Exception:
            pass

    for inp_loc in input_locators:
        try:
            if not await inp_loc.is_visible():
                continue
        except Exception:
            continue

        # Check if the closest visual container is visible and in viewport
        try:
            is_truly_visible = await inp_loc.evaluate("""(el) => {
                const container = el.closest('label, [class*="option" i], [class*="choice" i], li, div');
                if (!container) return false;
                const rect = container.getBoundingClientRect();
                const style = window.getComputedStyle(container);
                return rect.width > 0 && 
                       rect.height > 0 && 
                       style.display !== 'none' && 
                       style.visibility !== 'hidden' && 
                       style.opacity !== '0';
            }""")
            if not is_truly_visible:
                continue
        except Exception:
            continue

        option_text = ""
        try:
            option_text = await inp_loc.evaluate(
                """(el) => {
                const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();

                // Method 1: label[for=id]
                const id = el.getAttribute('id');
                if (id) {
                    const container = el.closest('[class*="option" i], [class*="choice" i], [class*="answer" i], li, div');
                    const forLabel = container ? container.querySelector(`label[for="${id}"]`) : document.querySelector(`label[for="${id}"]`);
                    if (forLabel) {
                        const t = norm(forLabel.textContent);
                        if (t) return t;
                    }
                }

                // Method 2: closest <label>
                const closestLabel = el.closest('label');
                if (closestLabel) {
                    const t = norm(closestLabel.textContent);
                    if (t) return t;
                }

                // Method 3: walk up to option container
                const candidates = [
                    el.closest('[class*="option" i]'),
                    el.closest('[class*="answer" i]'),
                    el.closest('[class*="choice" i]'),
                    el.closest('.answer-choice'),
                    el.closest('.mdc-form-field'),
                    el.closest('li'),
                    el.closest('div[class*="card"]'),
                    el.closest('div'),
                    el.parentElement
                ].filter(Boolean);

                for (const c of candidates) {
                    const t = norm(c.textContent);
                    if (t && t.length <= 500) return t;
                }

                // Method 4: parent text
                if (el.parentElement) {
                    const t = norm(el.parentElement.innerText);
                    if (t && t.length <= 500) return t;
                }

                return '';
            }"""
            )
        except Exception:
            option_text = ""

        option_text = re.sub(r"\s+", " ", (option_text or "")).strip()
        option_text = option_text.replace('\u200b', '').replace('\u200c', '').replace('\u200d', '').replace('\ufeff', '')
        
        if not option_text or len(option_text) > 500:
            continue
        if _is_junk_option(option_text):
            logger.debug(f"Skipping junk option: {option_text[:50]}")
            continue

        options_texts.append(option_text)
        option_locators.append(inp_loc)

    return options_texts, option_locators, is_checkbox


def _detect_num_answers(q_text: str, is_checkbox: bool, total_options: int) -> int:
    """Detect how many answers to select from the question text."""
    word_to_num = {
        "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    }

    match = re.search(
        r"(?:choose|select)\s+(two|three|four|five|six|seven|eight|nine|ten|\d+)",
        q_text,
        re.IGNORECASE,
    )

    if match:
        val = match.group(1).lower()
        return word_to_num.get(val, int(val) if val.isdigit() else 1)

    return 1


async def _handle_confirm_submit_checkbox(frame) -> bool:
    """Find any confirmation checkboxes (e.g. 'I confirm', 'Yes, I want to submit', 'This is my own work') and check/click them."""
    try:
        checkboxes = await frame.locator("input[type='checkbox'], [role='checkbox']").all()
        checked_any = False
        for cb in checkboxes:
            if not await cb.is_visible():
                continue
            
            text = await cb.evaluate("""(el) => {
                const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                
                const id = el.getAttribute('id');
                if (id) {
                    const lbl = document.querySelector(`label[for="${id}"]`);
                    if (lbl) return norm(lbl.textContent);
                }
                const closestLbl = el.closest('label');
                if (closestLbl) return norm(closestLbl.textContent);
                
                if (el.parentElement) return norm(el.parentElement.innerText);
                return '';
            }""")
            
            if any(kw in text for kw in ["confirm", "submit", "yes", "agree", "own work", "honesty"]):
                logger.info(f"Found confirmation checkbox: '{text[:100]}' - Ticking it!")
                await cb.evaluate("""(el) => {
                    if (el.tagName === 'INPUT') {
                        el.checked = true;
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                    } else {
                        el.click();
                    }
                }""")
                try:
                    await cb.click(force=True)
                except Exception:
                    pass
                checked_any = True
                
        return checked_any
    except Exception as e:
        logger.debug(f"Error handling confirm submit checkbox: {e}")
        return False


async def _handle_confirmation_screen(frame) -> bool:
    """Detects and handles any confirmation screen/popup (checkboxes + submit buttons)."""
    # 1. Tick confirmation checkboxes first
    ticked = await _handle_confirm_submit_checkbox(frame)
    
    # 2. Look for final submit/finish buttons
    submit_selectors = [
        "button:has-text('Submit Assessment')",
        "button:has-text('Submit Exam')",
        "button:has-text('Finish attempt')",
        "button:has-text('Finish assessment')",
        "button:has-text('Confirm Submit')",
        "button:has-text('Confirm')",
        "button:has-text('Submit')",
        "a:has-text('Submit Assessment')",
        "a:has-text('Finish attempt')",
        "a:has-text('Confirm')",
    ]
    
    clicked = False
    for sel in submit_selectors:
        try:
            btn = frame.locator(sel).first
            if await btn.count() > 0 and await btn.is_visible(timeout=1000):
                is_disabled = await btn.evaluate(
                    "el => el.disabled || el.classList.contains('disabled') || "
                    "el.getAttribute('aria-disabled') === 'true'"
                )
                if not is_disabled:
                    logger.info(f"Clicking final confirmation button: {sel}...")
                    await btn.click()
                    clicked = True
                    break
        except Exception:
            continue
            
    return ticked or clicked


async def _click_submit(frame) -> bool:
    """Click the Submit button on the quiz page."""
    # Ensure any confirmation checkbox is checked first
    await _handle_confirm_submit_checkbox(frame)
    proceed_selectors = [
        "button:has-text('Check')",
        "button[title*='Check' i]",
        "[aria-label*='Check' i]",
        "button:has-text('Next Question')",
        "button:has-text('Next')",
        "button[title*='Next' i]",
        "[aria-label*='Next' i]",
    ]

    final_submit_selectors = [
        "button:has-text('Submit Assessment')",
        "button:has-text('Submit Exam')",
        "button:has-text('Finish attempt')",
        "button:has-text('Finish assessment')",
        "button:has-text('Confirm Submit')",
        "button:has-text('Confirm')",
        "button:has-text('Submit')",
        "a:has-text('Submit Assessment')",
        "a:has-text('Finish attempt')",
        "a:has-text('Confirm')",
        "a:has-text('Submit')",
        "div[role='button']:has-text('Submit')",
        "button[type='submit']",
        "button[title*='Submit' i]",
        "[aria-label*='Submit' i]",
    ]

    # Try Proceed buttons first (Check, Next) so we don't submit prematurely
    for sel in proceed_selectors:
        try:
            btn = frame.locator(sel).first
            if await btn.count() > 0 and await btn.is_visible(timeout=1500):
                is_disabled = await btn.evaluate(
                    "el => el.disabled || el.classList.contains('disabled') || el.getAttribute('aria-disabled') === 'true'"
                )
                if not is_disabled:
                    logger.info(f"Clicking Proceed/Check button: {sel}")
                    await btn.click()
                    return True
        except Exception:
            continue

    # If no Proceed buttons, try Final Submit buttons
    for sel in final_submit_selectors:
        try:
            btn = frame.locator(sel).first
            if await btn.count() > 0 and await btn.is_visible(timeout=1500):
                # Wait up to 3 seconds for the button to become enabled (e.g. after checking verification box)
                is_disabled = True
                for _ in range(6):
                    is_disabled = await btn.evaluate(
                        "el => el.disabled || el.classList.contains('disabled') || "
                        "el.getAttribute('aria-disabled') === 'true'"
                    )
                    if not is_disabled:
                        break
                    await asyncio.sleep(0.5)

                if not is_disabled:
                    logger.info(f"Clicking Final Submit button: {sel}")
                    await btn.click()
                    return True
        except Exception:
            continue

    for fallback_text in ["Check", "Next", "Submit"]:
        try:
            # Try a very generic click on anything containing the text if it looks like a button
            btn = frame.locator(f"button:has-text('{fallback_text}'), a:has-text('{fallback_text}'), .btn:has-text('{fallback_text}'), [role='button']:has-text('{fallback_text}')").first
            if await btn.count() > 0 and await btn.is_visible(timeout=1000):
                logger.info(f"Clicking fallback {fallback_text} button...")
                await btn.click()
                return True
        except Exception:
            pass

    return False


async def _is_quiz_complete(frame) -> bool:
    """Check if the quiz has been completed."""
    completion_indicators = [
        "text=Your Score",
        "text=Quiz Complete",
        "text=Results",
        "text=You scored",
        "text=Exam Complete",
        "text=Assessment Complete",
        "text=Review your answers",
        "text=Score Report",
    ]

    for sel in completion_indicators:
        try:
            loc = frame.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible(timeout=500):
                return True
        except Exception:
            pass

    return False
