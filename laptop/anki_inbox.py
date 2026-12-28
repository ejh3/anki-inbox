#!/usr/bin/env python3
"""Import cards from a synced "Anki Inbox" folder into desktop Anki.

  setup      create the folders, import the starter deck and run every minute (macOS)
  run        check the inbox once; this is what the schedule runs
  status     show whether each part is working
  index      rewrite the index of your existing cards now
  build      turn a cards.json file into an .apkg you can import by hand
  uninstall  stop the schedule; keeps your cards and the inbox folder

Needs Python 3.9 or later and the AnkiConnect add-on. Nothing else.
"""

import argparse
import html
import json
import logging
import logging.handlers
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ankideck  # noqa: E402

HOME = Path(os.environ.get("ANKI_INBOX_HOME", Path.home() / ".anki-inbox"))
LABEL = "com.anki-inbox.watcher"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
FOLDER = "Anki Inbox"

GRACE = 5 * 60            # how long an unreadable file may still be syncing
INDEX_EVERY = 6 * 3600    # refresh review stats this often while Anki is open
SYNC_RETRY = 3600         # a failed sync may have shown a dialog, so don't nag
APKG_TRIES = 5
WATCHDOG = 30 * 60        # stop a run that hangs, so the next one can start
TELL_AFTER = 24 * 3600    # say so when cards have waited this long
NOTES_PER_FILE = 400
HARD_LAPSES = 4

log = logging.getLogger("anki-inbox")


class AnkiError(Exception):
    """Anki answered, but refused."""


class AnkiUnreachable(Exception):
    """Anki is closed, busy, or AnkiConnect isn't installed."""


class SetupError(Exception):
    """Something the person has to fix."""


# ---------- settings, state, small helpers ----------

def read_json(path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), "utf-8")
    os.replace(temporary, path)


def load_config():
    config = read_json(HOME / "config.json", None)
    if not config:
        raise SetupError("Not set up yet. Run: python3 laptop/anki_inbox.py setup")
    return config


def load_state():
    """What earlier runs remembered. Anything damaged is forgotten, which is safe."""
    state = {"seen": {}, "imports": [], "sync_due": None, "indexed": 0, "problem": None,
             "last_run": None, "starter": False, "sync_failed": False}
    saved = read_json(HOME / "state.json", {})
    kinds = {"seen": dict, "imports": list, "sync_due": (int, float), "indexed": (int, float),
             "problem": str, "last_run": (int, float), "starter": bool, "sync_failed": bool}
    if isinstance(saved, dict):
        state.update({key: saved[key] for key, kind in kinds.items() if isinstance(saved.get(key), kind)})
    return state


def save_state(state):
    write_json(HOME / "state.json", state)


def notify(text):
    """Show a macOS notification, since nobody is watching a background job."""
    if sys.platform == "darwin":
        script = ["on run argv", 'display notification (item 1 of argv) with title "Anki Inbox"', "end run"]
        try:
            subprocess.run(["osascript", *(part for line in script for part in ("-e", line)), text],
                           capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass


def write_if_changed(path, text):
    """Write in place: replacing the file could give it a new ID in Google Drive."""
    try:
        if path.read_text("utf-8") == text:
            return
    except (OSError, ValueError):
        pass
    path.write_text(text, "utf-8")


def stamp(seconds=None):
    moment = datetime.fromtimestamp(seconds) if seconds else datetime.now()
    return moment.strftime("%Y-%m-%d %H:%M")


def start_logging(quiet=False):
    HOME.mkdir(parents=True, exist_ok=True)
    handlers = [logging.handlers.RotatingFileHandler(
        HOME / "anki-inbox.log", maxBytes=500_000, backupCount=1, encoding="utf-8")]
    if not quiet:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", handlers=handlers)


# ---------- Anki ----------

class Anki:
    """A client for the AnkiConnect add-on (its version 6 API)."""

    def __init__(self, config):
        self.url = config.get("url", "http://127.0.0.1:8765")
        self.key = config.get("api_key")
        # Never send these requests through a system proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, action, timeout=120, **params):
        body = {"action": action, "version": 6, "params": params}
        if self.key:
            body["key"] = self.key
        request = urllib.request.Request(
            self.url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=timeout) as response:
                answer = json.loads(response.read())
        except (OSError, ValueError) as error:
            raise AnkiUnreachable(str(error))
        if answer.get("error"):
            raise AnkiError(str(answer["error"]))
        return answer.get("result")

    def ready(self):
        """True once AnkiConnect answers and a profile's collection is open."""
        try:
            self.call("deckNames", timeout=5)
            return True
        except (AnkiUnreachable, AnkiError):
            return False


def launch_anki():
    if sys.platform == "darwin":
        command = ["open", "-g", "-a", "Anki"]
    elif os.name == "nt":
        command = [str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Anki/anki.exe")]
    else:
        command = ["anki"]
    try:
        subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except OSError as error:
        log.info("Couldn't start Anki: %s", error)
        return False


def ensure_anki(anki, config, wait=90):
    if anki.ready():
        return True
    if not config.get("launch_anki", True) or not launch_anki():
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(3)
        if anki.ready():
            return True
    return False


# ---------- inbox ----------

def inbox_files(root):
    """Files waiting to be imported, oldest first."""
    waiting = []
    for path in root.iterdir():
        name = path.name.lower()
        if path.is_file() and not name.startswith((".", "~")) and name != "desktop.ini":
            waiting.append(path)
    return sorted(waiting, key=lambda path: (path.stat().st_mtime, path.name))


def move(path, folder):
    folder.mkdir(exist_ok=True)
    target = folder / path.name
    if target.exists():
        target = folder / f"{path.stem}-{int(time.time() * 1000)}{path.suffix}"
    shutil.move(str(path), str(target))
    return target


def explain(target, title, problems, advice):
    """Leave a note beside a rejected file, for a chat to read."""
    reason = "\n".join(f"- {problem}" for problem in problems)
    target.with_name(target.name + ".error.md").write_text(
        f"# {title} ({stamp()})\n\n{reason}\n\n{advice}\n", "utf-8")
    return reason


def reject(root, path, problems):
    """Move a file to failed/ with the reasons."""
    target = move(path, root / "failed")
    reason = explain(target, f"{path.name} wasn't imported", problems,
                     "No cards from this file were added. Fix it and save it to the inbox as a new file.")
    log.info("Rejected %s:\n%s", path.name, reason)
    notify(f"{path.name} wasn't imported. The reason is in the failed folder.")


def set_aside(root, path, spec, bad):
    """Save just the bad cards to failed/, when the rest of their file was imported."""
    folder = root / "failed"
    folder.mkdir(exist_ok=True)
    target = folder / f"{path.stem}-rejected.json"
    # Renumbered to match the new file, which holds only these cards.
    problems = [f"card {index}: {problem.split(': ', 1)[1]}"
                for index, problem in enumerate(bad.values(), 1)]
    cards = [spec["cards"][number - 1] for number in bad]
    target.write_text(json.dumps({**spec, "cards": cards}, indent=2), "utf-8")
    reason = explain(target, f"{len(bad)} of {len(spec['cards'])} cards in {path.name} weren't imported",
                     problems, f"The other cards were added. The ones listed here are in `{target.name}`. "
                     "Fix them and save only them to the inbox as a new file.")
    log.info("Set aside %d card(s) from %s:\n%s", len(bad), path.name, reason)
    notify(f"{len(bad)} of {len(spec['cards'])} cards in {path.name} weren't imported. "
           "The reasons are in the failed folder.")


class NotReady(Exception):
    """The file can't be read yet. It may still be syncing."""


def prepare(path, folder):
    """Return (.apkg path, notes, spec, bad cards). A ready-made deck has no notes or spec."""
    suffix = path.suffix.lower()
    if suffix == ".apkg":
        try:
            with zipfile.ZipFile(path) as package:
                broken = package.testzip()
        except zipfile.BadZipFile as error:
            raise NotReady(f"not a valid Anki deck: {error}")
        if broken:
            raise NotReady(f"damaged Anki deck: {broken}")
        # Anki gets a local copy, so it never needs access to the synced folder.
        copy = Path(folder) / "deck.apkg"
        shutil.copyfile(path, copy)
        return copy, None, None, {}
    if suffix not in (".json", ".txt"):
        raise ankideck.SpecError([
            f"{path.suffix or 'This'} files can't be imported. Save cards as a plain .json file"
            " (not a Google Doc), or an .apkg deck."])
    try:
        spec = json.loads(path.read_text("utf-8-sig"))
    except ValueError as error:
        raise NotReady(f"not valid JSON: {error}")
    deck = Path(folder) / "deck.apkg"
    notes, bad = ankideck.check(spec)
    if not notes:
        raise ankideck.SpecError(list(bad.values()))
    ankideck.write_apkg(notes, deck)
    return deck, notes, spec, bad


def import_file(root, path, anki, config, state):
    """Try one file. Returns True if its cards are now in Anki."""
    seen = state["seen"].setdefault(path.name, {"first": time.time(), "tries": 0})
    if not seen.get("imported"):
        with tempfile.TemporaryDirectory() as folder:
            try:
                deck, notes, spec, bad = prepare(path, folder)
            except NotReady as error:
                if time.time() - seen["first"] > GRACE:
                    reject(root, path, [str(error)])
                return False
            except ankideck.SpecError as error:
                reject(root, path, error.problems)
                return False
            if not ensure_anki(anki, config):
                raise AnkiUnreachable("Anki isn't open, or AnkiConnect isn't installed")
            try:
                if anki.call("importPackage", path=str(deck), timeout=300) is False:
                    raise AnkiError("Anki couldn't import the deck")
            except AnkiError as error:
                seen["tries"] += 1
                # Decks built here are sound, so Anki is just busy. Others may be broken.
                if notes is None and seen["tries"] >= APKG_TRIES:
                    reject(root, path, [f"Anki refused the deck: {error}"])
                else:
                    log.info("Anki didn't accept %s yet, will retry: %s", path.name, error)
                return False
            if notes is not None:
                # Don't take Anki's word for it: imported notes count as edited today.
                found = anki.call("findNotes", query=f"tag:{ankideck.TAG} edited:1")
                if len(found) < len(notes):
                    seen["tries"] += 1
                    if seen["tries"] >= APKG_TRIES:
                        reject(root, path, ["Anki accepted the cards, but they aren't in the collection"])
                    return False
        if bad:
            set_aside(root, path, spec, bad)
        count = f"{len(notes)} notes" if notes is not None else "an .apkg deck"
        if bad:
            count += f" ({len(bad)} rejected)"
        decks = ", ".join(sorted({note["deck"] for note in notes})) if notes else ""
        state["imports"] = ([{"at": stamp(), "file": path.name, "what": count, "decks": decks}]
                            + state["imports"])[:20]
        # Saved now, so that a crash from here on can't lose the sync or the index.
        seen["imported"] = True
        state["sync_due"], state["indexed"] = time.time(), 0
        save_state(state)
        log.info("Imported %s from %s", count, path.name)
    move(path, root / "done")
    return True


def sync(anki, state):
    try:
        anki.call("sync", timeout=900)
        state["sync_due"], state["sync_failed"] = None, False
        log.info("Synced with AnkiWeb")
        return True
    except (AnkiError, AnkiUnreachable) as error:
        if not state.get("sync_failed"):
            notify("New cards are in Anki on this computer, but syncing to AnkiWeb failed.")
        state["sync_failed"] = True
        state["sync_due"] = time.time() + SYNC_RETRY
        log.info("Cards are in Anki, but syncing failed; will retry in an hour: %s", error)
        return False


# ---------- index ----------

def plain(value, limit=200):
    value = re.sub(r'<img[^>]*src="?([^">\s]+)[^>]*>', r"[image \1]", value)
    value = re.sub(r"<(style|script)\b.*?</\1>", " ", value, flags=re.S | re.I)
    value = html.unescape(re.sub(r"<[^>]+>", " ", value))
    value = re.sub(r"\s+", " ", value).strip()
    return value if len(value) <= limit else value[:limit - 1] + "…"


def note_line(note, lapses, suspended):
    fields = sorted(note["fields"].items(), key=lambda item: item[1]["order"])
    if any("image-occlusion:" in item[1]["value"] for item in fields):
        fields = [item for item in fields if "image-occlusion:" not in item[1]["value"]]
    text = " | ".join(filter(None, (plain(field["value"]) for _, field in fields[:3])))
    notes = [note["modelName"]]
    if note["tags"]:
        notes.append(" ".join("#" + tag for tag in note["tags"] if tag != ankideck.TAG) or None)
    if lapses:
        notes.append(f"lapses {lapses}+")
    if suspended:
        notes.append("suspended")
    return f"- {text} [{'; '.join(filter(None, notes))}]"


def chunks(items, size=500):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def write_index(root, anki, state):
    """List every note as text, so that any chat can see what's already there."""
    note_ids = sorted(anki.call("findNotes", query="deck:*"))
    notes, deck_of = [], {}
    for batch in chunks(note_ids):
        found = [note for note in anki.call("notesInfo", notes=batch) if note.get("cards")]
        notes += found
        by_deck = anki.call("getDecks", cards=[note["cards"][0] for note in found]) if found else {}
        for deck, cards in by_deck.items():
            deck_of.update(dict.fromkeys(cards, deck))
    lapses = {}
    for threshold in (1, 2, HARD_LAPSES, 8, 16):
        for card in anki.call("findCards", query=f"prop:lapses>={threshold}"):
            lapses[card] = threshold
    suspended = set(anki.call("findCards", query="is:suspended"))

    decks, hard, tags = {}, [], {}
    for note in notes:
        worst = max((lapses.get(card, 0) for card in note["cards"]), default=0)
        line = note_line(note, worst, all(card in suspended for card in note["cards"]))
        deck = deck_of.get(note["cards"][0], "Unknown")
        decks.setdefault(deck, []).append(line)
        if worst >= HARD_LAPSES:
            hard.append((worst, f"{line} (deck: {deck})"))
        for tag in note["tags"]:
            tags[tag] = tags.get(tag, 0) + 1

    folder = root / "index"
    folder.mkdir(exist_ok=True)
    listing, written = [], {"anki-index.md"}
    for deck in sorted(decks, key=str.casefold):
        lines = decks[deck]
        base = "deck " + re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "-", deck.replace("::", " - "))[:100]
        parts = list(chunks(lines, NOTES_PER_FILE))
        names = []
        for number, part in enumerate(parts, 1):
            name = f"{base}{f' ({number} of {len(parts)})' if len(parts) > 1 else ''}.md"
            while name.casefold() in {other.casefold() for other in written}:
                name = name[:-3] + "_.md"
            written.add(name)
            names.append(name)
            write_if_changed(folder / name, f"# {deck}\n\n" + "\n".join(part) + "\n")
        listing.append(f"- {deck}: {len(lines)} notes, in {', '.join(f'`{n}`' for n in names)}")
    for old in folder.glob("deck *.md"):
        if old.name not in written:
            old.unlink()

    hard.sort(key=lambda item: -item[0])
    common = sorted(tags.items(), key=lambda item: (-item[1], item[0]))[:60]
    recent = [f"- {item['at']}: {item['what']} from `{item['file']}`"
              + (f" into {item['decks']}" if item["decks"] else "") for item in state["imports"]]
    failed = root / "failed"
    failures = sorted(p.name for p in failed.glob("*.error.md")) if failed.exists() else []
    sections = [
        ("Decks", listing), ("Recent imports", recent),
        ("Failed imports (reasons are in `failed/`)", [f"- `{name}`" for name in failures[-20:]]),
        (f"Hardest cards (failed {HARD_LAPSES} or more times)", [line for _, line in hard[:40]]),
        ("Common tags", ["- " + ", ".join(f"{tag} ({count})" for tag, count in common)] if common else []),
    ]
    text = (f"# What's in Anki\n\nUpdated {stamp()}. {len(notes)} notes in {len(decks)} decks. "
            "Written automatically, so edits here are overwritten. "
            "Each line in a deck file is one note: its first fields, then its type, tags and stats.\n")
    for title, lines in sections:
        text += f"\n## {title}\n\n" + ("\n".join(lines) or "None") + "\n"
    (folder / "anki-index.md").write_text(text, "utf-8")
    state["indexed"] = time.time()
    log.info("Indexed %d notes in %d decks", len(notes), len(decks))


# ---------- run ----------

def import_waiting(root, anki, config, state):
    """Import what's in the inbox. One bad file never holds up the others."""
    waiting = inbox_files(root)
    state["seen"] = {path.name: state["seen"][path.name] for path in waiting
                     if isinstance(state["seen"].get(path.name), dict)
                     and {"first", "tries"} <= set(state["seen"][path.name])}
    for path in waiting:
        try:
            import_file(root, path, anki, config, state)
        except AnkiUnreachable as error:
            log.info("%d file(s) waiting: %s", len(waiting), error)
            seen = state["seen"][path.name]
            if time.time() - seen["first"] > TELL_AFTER and not seen.get("told"):
                seen["told"] = True
                notify("Cards have been waiting for a day. Is Anki able to open?")
            break
        except OSError as error:  # Drive may be offline or still downloading it
            log.info("Can't read or move %s yet, will retry: %s", path.name, error)
        except Exception as error:
            log.exception("Unexpected problem with %s", path.name)
            try:
                reject(root, path, [f"Unexpected problem: {type(error).__name__}: {error}"])
            except OSError:
                pass


def rejected_files(root):
    return sorted(path.name for path in (root / "failed").glob("*.error.md"))


def run_once(config):
    root = Path(config["root"])
    state = load_state()
    problem = None
    anki = Anki(config)
    try:
        before = rejected_files(root)
        import_waiting(root, anki, config, state)
        if state["sync_due"] and time.time() >= state["sync_due"] and anki.ready():
            sync(anki, state)
        stale = time.time() - state["indexed"] > INDEX_EVERY
        if (stale or rejected_files(root) != before) and anki.ready():
            state["indexed"] = 0  # if this fails, try again next minute
            write_index(root, anki, state)
    except (AnkiError, AnkiUnreachable) as error:
        log.info("Couldn't update the index, will retry: %s", error)
    except Exception as error:
        problem = f"{type(error).__name__}: {error}"
        if state["problem"] != problem:  # once, not every minute
            log.exception("This check failed")
            notify(f"The inbox check failed: {error}")
    finally:
        state["problem"], state["last_run"] = problem, time.time()
        save_state(state)
    return state


def locked_run(config):
    """Run once, unless another run (such as a slow sync) is still going."""
    HOME.mkdir(parents=True, exist_ok=True)
    with open(HOME / "lock", "w") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.info("Another run is still going")
            return None
        if hasattr(signal, "SIGALRM"):
            signal.alarm(WATCHDOG)
        try:
            return run_once(config)
        finally:
            if hasattr(signal, "SIGALRM"):
                signal.alarm(0)


# ---------- setup ----------

def find_drive():
    """Google Drive for desktop's My Drive folder."""
    home = Path.home()
    found = [path / "My Drive" for path in sorted((home / "Library/CloudStorage").glob("GoogleDrive-*"))]
    found += [home / "My Drive", home / "Google Drive/My Drive", Path("G:/My Drive")]
    # Drive also links ~/Google Drive to its real folder, so count each folder once.
    found = list(dict.fromkeys(path.resolve() for path in found if path.is_dir()))
    if len(found) == 1:
        return found[0]
    if found:
        raise SetupError("Found more than one Google Drive. Pick one with --folder:\n"
                         + "\n".join(f'  --folder "{path / FOLDER}"' for path in found))
    raise SetupError("Couldn't find Google Drive. Install Google Drive for desktop and sign in, or "
                     f'pass any synced folder: --folder "/path/to/{FOLDER}"')


def lasting_python():
    """A Python that Homebrew upgrades and deleted virtual environments won't remove."""
    apple = "/usr/bin/python3"
    try:
        # Without the developer tools, running Apple's Python opens an installer.
        subprocess.run(["xcode-select", "-p"], check=True, capture_output=True, timeout=20)
        subprocess.run([apple, "-c", "import sys; sys.exit(sys.version_info < (3, 9))"],
                       check=True, capture_output=True, timeout=60)
        return apple
    except (OSError, subprocess.SubprocessError):
        return getattr(sys, "_base_executable", None) or sys.executable


def write_launcher():
    """The shell script that starts one check."""
    launcher = HOME / "app/run.sh"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    command = [lasting_python(), str(HOME / "app/anki_inbox.py"), "run", "--quiet"]
    launcher.write_text("#!/bin/sh\nexec " + " ".join(map(shlex.quote, command)) + "\n", "utf-8")
    launcher.chmod(0o755)
    return launcher


def build_app(launcher):
    """Build a small app that runs the launcher, and return its program.

    macOS names background jobs, and gives them access to files, by program. With its own
    app, this shows up as "Anki Inbox" and nothing else that uses Python gets its access.
    """
    app = HOME / f"{FOLDER}.app"
    program = app / "Contents/MacOS" / FOLDER
    quoted = json.dumps(shlex.quote(str(launcher)), ensure_ascii=False)
    # An error would open a dialog every minute, so it's ignored here and logged by the script.
    source = f"try\ndo shell script {quoted}\nend try\n"
    made_from = HOME / "app-source.txt"
    # A rebuilt app loses its file access, so keep the one that's there if it's the same.
    if program.exists() and made_from.exists() and made_from.read_text("utf-8") == source:
        return program
    if app.exists():
        shutil.rmtree(app)
    try:
        subprocess.run(["osacompile", "-o", str(app), "-e", source],
                       check=True, capture_output=True, text=True, timeout=120)
        info_path = app / "Contents/Info.plist"
        info = plistlib.loads(info_path.read_bytes())
        (app / "Contents/MacOS" / info["CFBundleExecutable"]).rename(program)
        info.update({
            "CFBundleExecutable": FOLDER, "CFBundleName": FOLDER, "CFBundleDisplayName": FOLDER,
            "CFBundleIdentifier": LABEL, "LSUIElement": True,  # no Dock icon
            "NSFileProviderDomainUsageDescription":
                "Anki Inbox reads new cards from your synced folder and saves a list of your cards there.",
        })
        info_path.write_bytes(plistlib.dumps(info))
        subprocess.run(["codesign", "--force", "--sign", "-", str(app)],
                       check=True, capture_output=True, text=True, timeout=120)
    except (OSError, KeyError, subprocess.SubprocessError) as error:
        raise SetupError(f"Couldn't build the background app: {getattr(error, 'stderr', None) or error}")
    made_from.write_text(source, "utf-8")
    return program


def install_schedule():
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [str(build_app(write_launcher()))],
        "AssociatedBundleIdentifiers": [LABEL],
        "StartInterval": 60,
        "RunAtLoad": True,
        # Let the job download files that Drive keeps online-only. Without this, reading
        # one fails with "Resource deadlock avoided".
        "MaterializeDatalessFiles": True,
        "StandardErrorPath": str(HOME / "launchd-errors.log"),
    }))
    target = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{target}/{LABEL}"], capture_output=True)
    for attempt in range(5):  # macOS may still be removing the old job
        result = subprocess.run(["launchctl", "bootstrap", target, str(PLIST)],
                                capture_output=True, text=True)
        if result.returncode == 0:
            break
        time.sleep(1)
    if result.returncode:
        raise SetupError(f"macOS refused the background job: {result.stderr.strip()}")


def setup(args):
    root = Path(args.folder).expanduser().resolve() if args.folder else find_drive() / FOLDER
    config = {**read_json(HOME / "config.json", {}), "root": str(root)}
    anki = Anki(config)
    if not anki.ready():
        raise SetupError("Can't reach Anki. Open it, then install AnkiConnect: Tools > Add-ons > "
                         "Get Add-ons, code 2055492159. Restart Anki and run setup again.")
    for name in ("done", "failed", "index"):
        (root / name).mkdir(parents=True, exist_ok=True)
    source, app = Path(__file__).resolve().parent, HOME / "app"
    if source != app.resolve():
        app.mkdir(parents=True, exist_ok=True)
        for name in ("anki_inbox.py", "ankideck.py"):
            shutil.copyfile(source / name, app / name)
    write_json(HOME / "config.json", config)
    log.info("Inbox folder: %s", root)

    state = load_state()
    if not state.get("starter"):
        starter = source.parent / "examples/starter.json"
        # Pull in reviews from other devices, in case the new note types need a full sync.
        if not sync(anki, state):
            if not args.no_sync:
                raise SetupError("Anki couldn't sync with AnkiWeb. Sign in by clicking Sync in Anki, "
                                 "then run setup again. If you don't use AnkiWeb, add --no-sync.")
        log.info("\nAdding the starter deck. If Anki asks which way to sync, choose UPLOAD TO ANKIWEB.\n"
                 "On your phone, sync afterwards and choose DOWNLOAD.\n")
        with tempfile.TemporaryDirectory() as folder:
            deck = Path(folder) / "starter.apkg"
            ankideck.build(json.loads(starter.read_text("utf-8")), deck)
            anki.call("importPackage", path=str(deck))
        state["starter"] = True
        save_state(state)
        if not args.no_sync:
            sync(anki, state)
    write_index(root, anki, state)
    save_state(state)

    if sys.platform == "darwin":
        install_schedule()
        log.info("\nDone. The inbox is checked every minute. If macOS asks to let Anki Inbox access files "
                 "in Google Drive, allow it. Check with: python3 laptop/anki_inbox.py status")
    else:
        log.info("\nDone. Now schedule this to run every minute (see the README):\n  %s %s run --quiet",
                 sys.executable, app / "anki_inbox.py")


def status(config):
    root = Path(config["root"])
    state = load_state()
    ok = True

    def show(good, text):
        nonlocal ok
        ok = ok and good
        print(("OK    " if good else "FIX   ") + text)

    try:
        waiting = inbox_files(root)
        show(True, f"Inbox folder: {root} ({len(waiting)} waiting)")
    except OSError as error:
        show(False, f"Can't read the inbox folder: {error}")
    ready = Anki(config).ready()
    show(ready, "Anki is open and AnkiConnect answers" if ready else
         "Can't reach Anki. It may be closed (it's opened when cards arrive), or AnkiConnect is missing")
    if sys.platform == "darwin":
        loaded = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
                                capture_output=True).returncode == 0
        if loaded:
            try:
                python = shlex.split((HOME / "app/run.sh").read_text("utf-8").splitlines()[-1])[1]
            except (OSError, IndexError, ValueError):
                python = "unknown"
            if not Path(python).exists():
                show(False, f"The background job's Python is gone ({python}). Run setup again")
        show(loaded, "Background job is loaded" if loaded else "Background job isn't loaded. Run setup again")
    last = state.get("last_run")
    recent = bool(last) and time.time() - last < 300
    show(recent, f"Last check: {stamp(last) if last else 'never'}")
    if state.get("problem"):
        show(False, f"The last check failed: {state['problem']}")
    if state["sync_failed"]:
        show(False, "The last AnkiWeb sync failed. Click Sync in Anki to see why")
    failures = list((root / "failed").glob("*.error.md"))
    if failures:
        show(False, f"{len(failures)} rejected file(s), with reasons, in {root / 'failed'}")
    for item in state.get("imports", [])[:3]:
        print(f"      {item['at']}: {item['what']} from {item['file']}")
    print(f"      Log: {HOME / 'anki-inbox.log'}")
    return 0 if ok else 1


def uninstall():
    if sys.platform == "darwin":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
        PLIST.unlink(missing_ok=True)
    for name in ("app", f"{FOLDER}.app", "app-source.txt", "config.json", "state.json", "lock"):
        path = HOME / name
        shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
    print(f"Removed. Your cards and inbox folder are untouched. Logs are still in {HOME}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    command = commands.add_parser("setup")
    command.add_argument("--folder", help=f'inbox folder, if not "{FOLDER}" in Google Drive')
    command.add_argument("--no-sync", action="store_true", help="for people who don't use AnkiWeb")
    commands.add_parser("run").add_argument("--quiet", action="store_true", help="only write to the log file")
    for name in ("status", "index", "uninstall"):
        commands.add_parser(name)
    command = commands.add_parser("build")
    command.add_argument("spec", type=Path)
    command.add_argument("deck", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "build":
            notes = ankideck.build(json.loads(args.spec.read_text("utf-8-sig")), args.deck)
            print(f"Wrote {len(notes)} notes to {args.deck}")
        elif args.command == "uninstall":
            uninstall()
        elif args.command == "status":
            return status(load_config())
        else:
            start_logging(quiet=getattr(args, "quiet", False))
            if args.command == "setup":
                setup(args)
            elif args.command == "run":
                locked_run(load_config())
            else:
                config = load_config()
                state = load_state()
                write_index(Path(config["root"]), Anki(config), state)
                save_state(state)
    except (SetupError, AnkiError, AnkiUnreachable, ankideck.SpecError, OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
