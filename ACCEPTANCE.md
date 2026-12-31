# Acceptance results

Run on a Mac on 2026-12-30 and 2026-12-31, with made-up practice forms, a scripted user, fake speech output and a scripted model. **Nothing here has been run on Windows, with NVDA, with a real microphone or with live Gemini.**

"Passed on Mac" means the automated test passed there. No criterion is signed off for Windows yet.

| ID | Mac | Still to do on Windows, or what to know |
| --- | --- | --- |
| A1 | Passed: 10 of 10 runs each of A, B and C | Repeat |
| A2 | Passed: 10 of 10 runs of D, plus 3 wrong answers that stop and name the field | Repeat |
| A3 | Passed: whole, dashed and split | Real encryption was replaced by a stand-in. Repeat |
| A4 | Passed: a no on all 8 forms, and 8 replies that are not a yes | Repeat |
| A5 | Passed: every fault of F | Repeat |
| A6 | Passed, with one difference (below) | Repeat with live Gemini |
| A7 | Passed: Stop at every question of A and B, and a crash just after Submit | Repeat |
| A8 | **Not tested** | Needs a person with NVDA |
| A9 | Passed for the app's own part, with fake speech | NVDA part needs a person |
| A10 | **Not tested** | Needs a person with NVDA |
| A11 | Passed: 20 of 20 trials, half Pause and half Stop | Repeat with the real hotkeys |
| A12 | Passed | Real encryption was replaced by a stand-in. Repeat |
| A13 | Passed | |
| A14 | Passed | |
| A15 | Passed | |
| A16 | Passed: a crash on each of the 5 pages of B | |
| A17 | Passed with a scripted model | Repeat with live Gemini |
| A18 | **Partly tested**: the rules for Talk, the yes and private fields, using scripted words | No recorded audio has been through the real speech recogniser |
| A19 | Passed | |
| A20 | Passed: every row of the input table | On the Mac, keyboard focus was checked for text boxes only. Check file and choice questions with NVDA |
| A21 | Passed with fake Gemini replies | Repeat with a real key |

## The A6 difference

Form G puts instructions to an AI inside the label "Phone". Without a model match, the app no longer recognises that label, so it asks for the phone number instead of using the profile. If a model is on, it is also sent that label. The fields filled, the data sent to the site and the approvals are the same. The app does not ignore words in brackets, because "Phone (your manager's)" must not get the user's own number.

## Beyond these criteria

A separate reviewer compared every test with every feature, for good and bad input, and broke features on purpose to see whether tests noticed. The missing tests are in `tests/test_gaps.py`. Still without a full test:

- Stop waits while a page script is busy. The real app then closes the browser, which has its own test. The plain case is a known failing test.
- Passwords and short account numbers typed as ordinary text cannot be recognised.
- That the browser never offers saved passwords or autofill is only checked indirectly.
- Changing an answer on an earlier page relies on the site's own Back button. Only noticing such a change is tested.

The full counts for A1, A2 and A11 were run on 2026-12-30, before the fixes that followed this review. Every test was run once after them.

## Run it again

`ACCEPTANCE_REPEATS=10 python -m pytest tests/test_acceptance.py` gives the full counts for A1, A2 and A11. On Windows, first run `set ACCEPTANCE_REPEATS=10`, then the `python` part. One after another, the tests take a long time.
