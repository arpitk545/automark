# TODO - NetAcad automation bot fixes

## Step 0: Capture current behavior
- [x] Inspect current quiz extraction/click mapping in `quiz.py`.
- [x] Inspect current Gemini scraping + index parsing in `ai.py`.

## Step 1: Improve AI model + answer parsing
- [x] Update `ai.py`:
  - [x] Make model selection configurable via env var (keep current behavior as default).
  - [x] Strictly parse AI output into only option indices (ignore any other digits/text).
  - [x] Filter parsed indices to valid range.
  - [x] Deduplicate indices for multi-answer questions.
  - [x] Add best-effort vision mode (VISION_MODE=1) using a full-page screenshot.



## Step 2: Fix correct option marking alignment
- [ ] Update `quiz.py`:
  - [ ] Ensure `options_texts` ordering matches `option_locators` deterministically within the same quiz block.
  - [ ] Avoid using overly broad locators for option elements.




## Step 3: Validate
- [x] Run: `python -m py_compile ai.py quiz.py main.py`



