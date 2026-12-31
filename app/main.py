"""Starts everything: python -m app.main [--practice] [--set-key] [--nvda-dll PATH]

The main thread runs the window. The worker thread owns Playwright and the runner. A third
thread owns voice, because recognition takes seconds.
"""

import argparse
import getpass
import json
import logging
import os
import queue
import sys
import threading
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import wx
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from app import signins, storage, user_profile, winlock
from app.announcer import Announcer, FakeOutput, NvdaOutput
from app.config import Config, ConfigError, load_config
from app.handoff import WindowSwitch
from app.interview import edit_profile, run_interview
from app.models.registry import default_provider, get_adapter
from app.prompts import Question, ask_valid, ask_yes_no
from app.reader import install
from app.receipt import delete_run
from app.runner import Commands, Runner
from app.storage import StorageError, SubmissionLog
from app.user_profile import InputError, Profile, clean_choice, clean_job_url
from app.voice import Recognizer, Recorder, VoiceInput
from app.window import AppWindow, parse_hotkey

KEY_SERVICE, KEY_USER = "AccessibleApply", "model_api_key"  # where the model adapter looks

APPLY, EDIT, SETTINGS, RECEIPT = "Apply to a job", "Edit my profile", "Settings", "Delete a saved receipt"
FORGET, DELETE, QUIT = "Forget sign-ins", "Delete all data", "Quit"
MENU = [APPLY, EDIT, SETTINGS, RECEIPT, FORGET, DELETE, QUIT]
NO_NVDA = "NVDA is not running. Start NVDA, then press Done."
NVDA_LOST = "NVDA stopped responding, so I paused. Start NVDA again, then press Pause/Resume."
NO_LOCK_WATCH = "I can't tell when Windows locks, so I will not apply. Close the app and start it again."


def read_key():
    try:
        import keyring

        return keyring.get_password(KEY_SERVICE, KEY_USER)
    except Exception:  # the backend's message could name the key
        return None


def set_key() -> int:
    key = getpass.getpass("Model API key (it is not shown): ").strip()
    if not key:
        print("Nothing was entered, so nothing was saved.")
        return 1
    try:
        import keyring

        keyring.set_password(KEY_SERVICE, KEY_USER, key)
    except Exception as e:
        print(f"The key could not be saved ({type(e).__name__}).")
        return 1
    print("The key is saved in the system's credential store.")
    return 0


def write_setting(path: Path, table: str, key: str, value) -> None:
    data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    (data.setdefault(table, {}) if table else data)[key] = value
    lines = [f"{k} = {json.dumps(v)}" for k, v in data.items() if not isinstance(v, dict)]
    for name, rows in data.items():
        if isinstance(rows, dict):
            lines += [f"[{name}]"] + [f"{k} = {json.dumps(v)}" for k, v in rows.items()]
    storage.atomic_write(path, ("\n".join(lines) + "\n").encode("utf-8"))


class AppCommands(Commands):
    """The runner's commands plus what only the program knows: window, voice and lock."""

    def __init__(self):
        super().__init__()
        self.window = None
        self.busy = False  # a job is running
        self.halted = threading.Event()  # set by Stop, cleared by Start
        self.talks = queue.Queue()  # for the voice thread: a question_id, or None for "locked"

    def talk(self):
        if not self.locked:
            self.talks.put(self.window.question_id)

    def start(self):
        super().start()
        if not self.stopped:
            self.halted.clear()
        if not self.busy:
            self.window.run_active = False  # Start only leads back to the menu

    def stop(self):
        self.started.clear()
        super().stop()
        self.halted.set()

    def pause(self):
        with self._lock:
            self.paused = True
            self.pauses += 1
        self.window.paused = True

    def lock(self):
        super().lock()
        self.window.paused = True
        if self.announcer:
            self.announcer.clear_queue()
        self.talks.put(None)

    def toggle_pause(self):
        was = self.paused
        super().toggle_pause()
        if was and not self.paused and self.announcer:
            self.announcer.reconnect()

    def reset_for_job(self):
        self.paused = self.window.paused = self.locked
        self.stopped = self.change = self.skipping = self.goto = self._in_browser = False
        self.detail = ""


class _Watch:
    """The window as the runner sees it, noting that the user signed in during this run."""

    def __init__(self, window):
        self._window, self.runner, self.signed_in_on = window, None, None

    def __getattr__(self, name):
        return getattr(self._window, name)

    def ask(self, question, error=""):
        answer = self._window.ask(question, error)
        # shortcut: told apart by the hand-over's wording; use a runner attribute once it has one
        if question.kind == "handoff" and "sign in" in question.text and answer.action == "done":
            self.signed_in_on = urlsplit(self.runner.page.url).hostname
        return answer


class _CurrentPage:
    """For WindowSwitch: always the runner's page, which changes when it follows a new tab."""

    def __init__(self, watch):
        self._watch = watch

    def bring_to_front(self):
        self._watch.runner.page.bring_to_front()

    def title(self):
        return self._watch.runner.page.title()


class Application:
    def __init__(self, *, output, receipts: Path, practice=False, headless=False, check_speech=False):
        self.output, self.receipts = output, Path(receipts)
        self.practice, self.headless, self.check_speech = practice, headless, check_speech
        self.data = storage.data_dir()
        self.config_error = ""
        try:
            self.config = load_config(self.data / "config.toml")
        except (ConfigError, OSError, UnicodeDecodeError) as e:
            self.config_error = str(e) if isinstance(e, ConfigError) else "I can't read the config file."
            self.config = Config()
        self.commands = AppCommands()
        self.window = None
        self.announcer = Announcer(output, on_message=self._history, on_lost=self._nvda_lost)
        self.commands.announcer = self.announcer
        self.quitting = threading.Event()
        self.lock_watched = True
        self.profile = None
        self._heard_for = 0
        self.voice = VoiceInput(self.announcer, Recorder(), Recognizer(), sound=self._beep,
                                on_result=self._heard)

    def attach(self, window):
        self.window = self.commands.window = window

    # ----- callbacks from other threads

    def _history(self, text):
        if self.window is not None:
            self.window.add_message(text)

    def _nvda_lost(self):
        self.commands.pause()
        self.window.add_message(NVDA_LOST)
        self.window.set_status(NVDA_LOST)

    def _beep(self, name):
        if sys.platform == "win32":
            import winsound

            winsound.Beep(880 if name == "open" else 440, 120)

    def _heard(self, text):
        if not self.commands.locked:
            self.window.voice_result(text, self._heard_for)

    def voice_loop(self):
        while not self.quitting.is_set():
            try:
                try:
                    question_id = self.commands.talks.get(timeout=0.2)
                except queue.Empty:
                    self.voice.tick()
                    continue
                if question_id is None:  # locked: close an open microphone and drop the audio
                    if self.voice.is_open:
                        self.voice.block()
                        self.voice.unblock()
                    continue
                if not self.voice.is_open:
                    self._heard_for = question_id  # the question showing when the microphone opened
                self.voice.press_talk()
            except Exception as e:  # voice must never take the app down, or print what it heard
                self.announcer.say(f"Voice had a problem ({type(e).__name__}).")
        self.voice.block()

    # ----- the worker thread

    def say(self, text):
        self.announcer.say(text)

    def _closed(self, answer) -> bool:
        """A "stop" answer with no Stop command means the window is gone."""
        return answer.action == "stop" and not self.commands.halted.wait(1)

    def _choose(self, text, options):
        a = ask_valid(self.window, Question(text=text, kind="choice", options=options, can_go_back=True),
                      lambda v: clean_choice(str(v), options), self.say)
        return a.value if a.action == "answer" else None

    def work(self):
        """The whole session after the window is up. Returns when the user quits."""
        failures = 0
        try:
            self._startup()
        except Exception as e:  # only the type: the text could hold a value
            self.say(f"Something went wrong while starting ({type(e).__name__}).")
        while not self.quitting.is_set() and failures < 3:
            try:
                if self.commands.stopped:
                    self._wait_for_start()
                    continue
                self.window.set_status("Menu")
                answer = ask_valid(self.window, Question(text="What would you like to do?", kind="choice",
                                                         options=MENU),
                                   lambda v: clean_choice(str(v), MENU), self.say)
                if self._closed(answer):
                    break
                if answer.action == "answer":
                    self._do(answer.value)
                failures = 0
            except Exception as e:
                failures += 1
                self.say(f"Something went wrong inside the app ({type(e).__name__}).")
        self.quitting.set()

    def _wait_for_start(self):
        self.window.set_status("Stopped. Press Start to go back to the menu.")
        self.say("Stopped. Press Start to go back to the menu.")
        while not self.commands.started.wait(0.1):
            if self.quitting.is_set():
                return
        self.commands.started.clear()

    def _startup(self):
        while not self.output_running() and not self.quitting.is_set():
            self.window.set_status(NO_NVDA)
            self.window.add_message(NO_NVDA)
            answer = self.window.ask(Question(text=NO_NVDA, kind="handoff", voice_allowed=False))
            if self._closed(answer):
                return self.quitting.set()
            if self.commands.stopped:
                self._wait_for_start()
        if self.check_speech:
            self.say("Press Enter if you heard this.")
            self.window.ask(Question(text="Speech check. Press Enter if you heard the app say this.",
                                     kind="handoff", voice_allowed=False))
        if self.config_error:
            self.say(self.config_error)
            if not ask_yes_no(self.window, f"{self.config_error} Continue with the default settings?"):
                self.quitting.set()
                return self.window.close_soon()
        self._drop_old_receipts()
        if self.practice:
            self.say("Practice mode. The practice forms start at http://127.0.0.1:8765/a/")
        self.profile = self._load_profile()
        if self.profile is None and not self.commands.stopped:
            self._interview()

    def output_running(self) -> bool:
        try:
            return self.output.is_running()
        except Exception:  # the library is missing or will not load
            return False

    def _load_profile(self):
        path = self.data / "profile.bin"
        if not path.exists():
            return None
        try:
            return user_profile.load_profile(path)
        except (StorageError, ValueError):
            os.replace(path, path.with_suffix(".damaged"))
            self.say("I can't read your saved profile, so I will ask the questions again.")
            return None

    def _save_profile(self, profile):
        self.profile = profile  # kept for this session even if it cannot be saved
        try:
            user_profile.save_profile(profile, self.data / "profile.bin")
        except (StorageError, InputError, OSError) as e:
            why = "" if isinstance(e, OSError) else f" {e}"
            self.say(f"I could not save your profile.{why}")

    def _interview(self):
        done = run_interview(self.window, self.say, need_adult=self.config.provider == default_provider())
        if done is not None:
            self._save_profile(done)

    def _do(self, choice):
        if choice == APPLY:
            self._apply()
        elif choice == EDIT:
            if self.profile is None:
                self._interview()
            elif (new := edit_profile(self.window, self.say, self.profile)) is not None:
                self._save_profile(new)
        elif choice == SETTINGS:
            self._settings()
        elif choice == RECEIPT:
            self._delete_receipt()
        elif choice == FORGET:
            if ask_yes_no(self.window, "Forget every saved sign-in?"):
                storage.forget_sign_ins()
                self.say("Saved sign-ins are forgotten.")
        elif choice == DELETE:
            self._delete_all()
        elif choice == QUIT:
            self.quitting.set()
            self.window.close_soon()

    # ----- one job

    def _apply(self):
        if not self.lock_watched:
            return self.say(NO_LOCK_WATCH)
        if not self.output_running():
            return self.say("NVDA is not running. Start NVDA first.")
        self.announcer.reconnect()  # NVDA may have been restarted since it was last lost
        if self.profile is None:
            self._interview()
            if self.profile is None:
                return

        def check(v):
            return clean_job_url(str(v or ""), allow_test_hosts=self.practice)

        a = ask_valid(self.window, Question(text="Paste the job link, then press Enter.", can_go_back=True,
                                            voice_allowed=False), check, self.say)
        if a.action != "answer":
            return
        before = self._run_folders()
        self.commands.reset_for_job()
        self.commands.busy = self.window.run_active = True
        self.window.set_status("Applying")
        try:
            self._job(a.value)
        except Exception as e:  # Playwright's text can hold values, so only the type is said
            self.say(f"The browser part failed ({type(e).__name__}). The application stopped.")
        finally:
            self.commands.busy = self.window.run_active = False
        self._tell_receipt(self._run_folders() - before)

    def _job(self, url):
        for name in ("DEBUG", "PWDEBUG"):  # Playwright's debug output prints what is typed
            os.environ.pop(name, None)
        host = urlsplit(url).hostname
        with sync_playwright() as p:
            browser = self._launch(p)
            if browser is None:
                return self.say("I couldn't open a browser, so I can't apply. "
                                "Install the Playwright browser, Chrome or Edge.")
            try:
                context = self._context(browser, host)
                install(context)
                watch = _Watch(self.window)
                switch = (WindowSwitch(_CurrentPage(watch), self.window.GetHandle())
                          if sys.platform == "win32" else None)
                adapter = get_adapter(self.config) if read_key() else None
                runner = watch.runner = self.runner = Runner(
                    context.new_page(), url=url, profile=self.profile, config=self.config, prompt=watch,
                    announcer=self.announcer, log=SubmissionLog(self.data / "submissions.json"),
                    adapter=adapter, commands=self.commands, test_mode=self.practice, switch=switch,
                    voice=self.voice, receipts=self.receipts)
                try:
                    runner.run()
                finally:
                    self.announcer.stop_working()
                    if runner.profile != self.profile:
                        self._save_profile(runner.profile)
                self._offer_sign_in(context, host, watch)
            finally:
                try:
                    browser.close()
                except PlaywrightError:
                    pass

    def _launch(self, p):
        for channel in (None, "chrome", "msedge"):  # the bundled browser first
            try:
                return p.chromium.launch(headless=self.headless, channel=channel)
            except PlaywrightError:
                continue
        return None

    def _context(self, browser, host):
        state = signins.load(host)
        if state:
            try:
                return browser.new_context(accept_downloads=False, storage_state=state)
            except PlaywrightError:
                self.say("I couldn't use your saved sign-in, so you may need to sign in again.")
        return browser.new_context(accept_downloads=False)

    def _offer_sign_in(self, context, host, watch):
        # not after a private number was typed, and only for the job link's own host
        if watch.signed_in_on != host or getattr(watch.runner, "_private", True) or self.commands.stopped:
            return
        if not ask_yes_no(self.window, f"Save your sign-in for {host} on this computer for next time?"):
            return
        try:
            saved = signins.save(host, context.storage_state())
        except (PlaywrightError, StorageError, OSError):
            saved = False
        self.say("Your sign-in is saved." if saved else "I couldn't save your sign-in.")

    # ----- receipts, settings, deleting

    def _run_folders(self) -> set:
        return {f for f in self.receipts.iterdir() if f.is_dir()} if self.receipts.is_dir() else set()

    def _tell_receipt(self, new):
        if not new:
            return
        self.say(f"To read the receipt, open the folder {self.receipts}, then {sorted(new)[-1].name}, "
                 "then receipt.html.")
        told = self.data / "receipts_notice"
        if not told.exists():
            self.say("Anyone who can open that folder can read your receipts.")
            storage.atomic_write(told, b"")

    def _remove_run(self, folder) -> bool:
        try:
            delete_run(folder, self.receipts)
            return True
        except (ValueError, OSError):  # not one of ours, or in use
            return False

    def _drop_old_receipts(self):
        days = self.config.proof_retention_days
        if days:
            for folder in self._run_folders():
                if time.time() - folder.stat().st_mtime > days * 86400:
                    self._remove_run(folder)

    def _delete_receipt(self):
        names = sorted((f.name for f in self._run_folders()), reverse=True)
        if not names:
            return self.say("There are no saved receipts.")
        name = self._choose("Which receipt should I delete?", names)
        if name and ask_yes_no(self.window, f"Delete the receipt {name}?"):
            self.say("Deleted." if self._remove_run(self.receipts / name) else "I couldn't delete it.")

    def _delete_all(self):
        if not ask_yes_no(self.window, "Delete your profile, settings, sign-ins, receipts, model key and the "
                                       "record of jobs you applied to? This cannot be undone."):
            return self.say("Nothing was deleted.")
        left = [f for f in self._run_folders() if not self._remove_run(f)]
        try:
            storage.delete_all_data()
        except OSError:
            left.append(self.data)
        try:
            import keyring

            if read_key():
                keyring.delete_password(KEY_SERVICE, KEY_USER)
        except Exception:
            left.append("key")
        self.profile = None
        self.say("Some items could not be deleted." if left else "All data is deleted.")

    def _settings(self):
        if self.config_error:
            return self.say("The config file has an error, so fix or delete it before changing settings.")
        drafting = f"Turn drafting {'off' if self.config.drafting else 'on'}"
        chosen = self._choose("Which setting?", [drafting, "Change a hotkey"])
        path = self.data / "config.toml"
        if chosen == drafting:
            on = not self.config.drafting
            if on and not ask_yes_no(self.window, "Drafting sends the job post and parts of your profile to "
                                                  "the model provider. Turn it on?"):
                return
            write_setting(path, "", "drafting", on)
            self.config = load_config(path)
            self.say(f"Drafting is {'on' if on else 'off'}.")
        elif chosen:
            keys = self.config.hotkeys.model_dump()
            name = self._choose("Which hotkey?", list(keys))
            if not name:
                return

            def check(v):
                text = str(v or "").strip()
                try:
                    wanted = parse_hotkey(text)
                except ValueError as e:
                    raise InputError(str(e)) from None
                if any(n != name and parse_hotkey(t) == wanted for n, t in keys.items()):
                    raise InputError("Another command already uses that hotkey.")
                return text

            a = ask_valid(self.window, Question(text=f"Type the new keys for {name}. It is now {keys[name]}.",
                                                can_go_back=True, voice_allowed=False), check, self.say)
            if a.action == "answer":
                write_setting(path, "hotkeys", name, a.value)
                self.config = load_config(path)
                self.say("Saved. The new hotkey works the next time you start the app.")

    # ----- the main thread

    def run(self):
        app = wx.GetApp() or wx.App(False)
        window = _Window(self.commands, hotkeys=self.config.hotkeys, say=self.announcer.say)
        self.attach(window)
        window.Show()
        window.Raise()
        if failed := window.hotkeys.register_all():
            self.say(f"These hotkeys do not work: {', '.join(failed)}.")
        self.lock_watched = winlock.watch(window.GetHandle(), self.commands)
        if not self.lock_watched:
            self.say(NO_LOCK_WATCH)
        worker = threading.Thread(target=self.work, name="worker", daemon=True)
        listener = threading.Thread(target=self.voice_loop, name="voice", daemon=True)
        worker.start()
        listener.start()
        app.MainLoop()
        self.quitting.set()
        self.commands.stop()
        worker.join(40)  # one navigation can block for 30 seconds
        listener.join(5)
        self.announcer.close()


class _Window(AppWindow):
    def close_soon(self):
        wx.CallAfter(self.Close)

    def _confirm_close(self) -> bool:
        # the menu is a pending question too, and closing there stops no application
        return not self.commands.busy or super()._confirm_close()


def _quiet_hook(kind, *_):
    """An exception's text or locals could hold what the user typed, so only its type is shown."""
    print(f"Internal error: {getattr(kind, '__name__', 'unknown')}", file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.main")
    ap.add_argument("--practice", action="store_true", help="start the made-up practice forms")
    ap.add_argument("--set-key", action="store_true", help="store the model API key, then exit")
    ap.add_argument("--nvda-dll", default=str(Path(__file__).resolve().parent.parent / "nvdaControllerClient.dll"),
                    help="path to NVDA's 64-bit controller client library")
    args = ap.parse_args(argv)
    if args.set_key:
        return set_key()
    sys.excepthook = _quiet_hook
    threading.excepthook = lambda a: _quiet_hook(a.exc_type)
    logging.getLogger("asyncio").setLevel(logging.CRITICAL)
    servers = None
    if args.practice:
        from practice_forms.server import start_servers

        try:
            servers = start_servers()
        except OSError:
            print("The practice forms could not start. Is another copy running?", file=sys.stderr)
            return 1
    app = wx.App(False)
    windows = sys.platform == "win32"
    try:
        data = storage.data_dir()
        receipts = (Path(wx.StandardPaths.Get().GetDocumentsDir()) / "AccessibleApply"
                    if windows else data / "receipts")
        program = Application(output=NvdaOutput(args.nvda_dll) if windows else FakeOutput(),
                              receipts=receipts, practice=args.practice, check_speech=windows)
        if not windows:
            print("Not Windows: no speech, hotkeys or encrypted storage. Messages show in the window.")
        program.run()
    except StorageError as e:
        wx.MessageBox(str(e), "Job application helper")
        return 1
    finally:
        if servers:
            servers.stop()
        del app
    return 0


if __name__ == "__main__":
    sys.exit(main())
