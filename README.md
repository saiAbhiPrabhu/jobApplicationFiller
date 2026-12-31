# Job application helper

A Windows app that helps a blind NVDA user complete an online job application, from the job link to a confirmed submission. It reads the form, fills in answers from a saved profile, checks each one, and asks whenever it is unsure. It never presses Submit without a yes for that application.

This is a first version. It has been tested on made-up practice forms on a Mac. It has not yet been tested on Windows, with NVDA or with a live AI model. Do not use it for a real application yet. See `ACCEPTANCE.md` for what has been checked.

## What it does not do

- It never asks for, reads or stores your Social Security number, passwords, bank details or one-time codes. You type those straight into the browser.
- It never solves a CAPTCHA, hides that it is automated, or tries again after a site blocks it.
- It sends no usage data. An AI model is used only if you add a key.

## Set up on Windows

You need 64-bit Windows 10 22H2 or later, 64-bit Python 3.12 and NVDA. Run these in a terminal, in this folder:

1. `python -m venv .venv`
2. `.venv\Scripts\activate`
3. `pip install -r requirements.txt`
4. `playwright install chromium`
5. Download NVDA's controller client from the NVDA project. Put the 64-bit `nvdaControllerClient.dll` in this folder.
6. Start NVDA, then run `python tools/windows_check.py --nvda-dll nvdaControllerClient.dll`. It tests speech, hotkeys, window switching, screen lock and the microphone one at a time. If a check fails, stop there and fix that first.

The first time you use voice, the speech recognition model is downloaded. After that, speech is recognised on your computer and no audio is sent anywhere.

## Start the app

- Practice with made-up forms: `python -m app.main --practice`. Then use the job link `http://127.0.0.1:8765/a/`. Replace `a` with any letter up to `h` for the other forms.
- Real use: `python -m app.main`.

The first start asks for your profile. Use only made-up details while you are testing.

## Hotkeys

- Pause or resume: Ctrl+Alt+Shift+P
- Repeat: Ctrl+Alt+Shift+R
- Done: Ctrl+Alt+Shift+D
- Switch between the app and the browser: Ctrl+Alt+Shift+W
- Stop: Ctrl+Alt+Shift+S
- Talk: Ctrl+Alt+Shift+T

There is no hotkey for Yes, on purpose. You can change hotkeys in Settings; the change works after a restart. While a question is open, use Alt+Tab to reach the browser.

## AI model (optional)

Without a key, the app uses fixed rules and asks you about everything else. To add a key, run `python -m app.main --set-key`. The key is hidden as you type and is kept in the Windows Credential Manager. Never put it in a file in this folder.

- For matching, the model gets field labels, the options offered and the names of profile entries, never your answers.
- Drafting long answers is off until you turn it on in Settings. It then sends the job post, your work and education entries, and suitable saved answers. You hear every draft before it is used.
- For a field with no label, and only with drafting on, it can send a small picture with filled fields covered.
- Spending is limited to 0.50 US dollars per application by default.

## Where things are kept

- Profile and saved sign-ins: encrypted for your Windows account.
- Settings and the list of jobs you applied to: in the same app data folder, not encrypted.
- Receipts: in `AccessibleApply` in your Documents folder. They are not encrypted, so anyone who can open that folder can read them. They stay until you delete them.

The menu has Forget sign-ins, Delete a saved receipt, and Delete all data.

## Known limits

Please read these before using the app on a real application.

- A site can make a button called Next send the application early. If the page shows no sign of this, the app cannot tell before pressing it.
- While filling a field, the app blocks the usual ways a site can send the form. A site that waits longer than 0.3 seconds, or sends data with its own script, can get past this.
- If a page's own script freezes the browser, Stop closes the browser after about 3 seconds. If Submit was already pressed, it waits longer, to check the result.
- If a page does not show the name of an uploaded file, the app waits up to 60 seconds, then asks you to check the file.
- Some real confirmations are reported as unclear, such as unusual wording or a language other than English. The app then warns you before applying to that job again.
- A private number with no useful label is recognised by its shape. This can miss one split over two boxes, or over boxes that are not next to each other.
- A password or a short account number typed as an ordinary answer or profile entry cannot be recognised, so it would be saved. Never type one into the app.
- Text inside pictures cannot be read, so it cannot be hidden in receipt pictures.
- Some hidden trap fields, such as one covered by something else, can look like real fields.
- An invented job title in lowercase can get past the check on drafted answers. Listen to the whole draft.
- Drafts do not use your resume, because the app cannot read text from resume files yet.
- Buttons and dates are recognised in English only.

## Choices made where the requirements were silent

- Every Next needs a summary and a yes, even when nothing on the page needed attention.
- On a page with no sign of steps, a Next or Continue button needs the same yes as Submit.
- Any answer of exactly nine digits is treated as private, except postal codes.
- Demographic, criminal history and date of birth answers are asked each time and never saved.
- Sign-ins keep cookies only, for the exact site of the job link, and only after a yes.
- If the app cannot tell when Windows locks, it will not apply.
- If the browser closes or crashes, the app starts the application again from the job link by itself. Answer no, or press Stop, to end it.
- If hint text inside an empty box is its only label, the app asks you instead of using your profile.
- If an application is interrupted, it starts again from the job link. The app warns you if that job was submitted or may have been.

## For developers

- Tests: `python -m pytest`. They use only local practice pages. Some open a window briefly.
- Off Windows, set `ACCESSIBLEAPPLY_DATA` to an empty folder. There is no speech, and the profile cannot be saved.
- `app/policy.py` issues single-use approvals, `app/filler.py` is the only code that changes a form, and only `app/verifier.py` may call an answer verified.
- To add another AI provider, add a file in `app/models/` and name it in the settings.
