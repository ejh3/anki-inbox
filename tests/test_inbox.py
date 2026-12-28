"""The inbox handles good, broken and half-synced files. AnkiConnect is faked."""

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "laptop"))
import anki_inbox  # noqa: E402

CARDS = json.dumps({"deck": "Net", "cards": [{"front": "Q", "back": "A"}]})


class FakeAnki:
    def __init__(self):
        self.calls, self.errors, self.found = [], {}, [1]
        self.note = {"noteId": 1, "cards": [10], "tags": ["net", "anki-inbox"], "modelName": "Basic",
                     "fields": {"Front": {"value": "<b>Q&amp;A</b>", "order": 0},
                                "Back": {"value": "Yes", "order": 1}}}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                action = request["action"]
                fake.calls.append(action)
                body = json.dumps({"result": fake.answer(action, request["params"]),
                                   "error": fake.errors.get(action)}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, action, params):
        return {"findNotes": self.found, "notesInfo": [self.note], "getDecks": {"Net::BGP": [10]},
                "importPackage": True, "deckNames": ["Net"],
                "findCards": [10] if params.get("query") in ("prop:lapses>=1", "prop:lapses>=4") else [],
                }.get(action)


@pytest.fixture
def anki():
    fake = FakeAnki()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def box(tmp_path, monkeypatch, anki):
    monkeypatch.setattr(anki_inbox, "HOME", tmp_path / "home")
    root = tmp_path / "Anki Inbox"
    root.mkdir()
    config = {"root": str(root), "url": anki.url, "launch_anki": False}
    return root, lambda: anki_inbox.locked_run(config)


def names(folder):
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def test_cards_are_imported_synced_and_indexed(box, anki):
    root, run = box
    (root / "a.json").write_text(CARDS)
    run()
    assert names(root / "done") == ["a.json"]
    assert anki.calls.index("importPackage") < anki.calls.index("sync")
    overview = (root / "index/anki-index.md").read_text("utf-8")
    assert "Net::BGP: 1 notes, in `deck Net - BGP.md`" in overview
    assert "1 notes from `a.json` into Net" in overview
    assert "- Q&A | Yes [Basic; #net; lapses 4+]" in (root / "index/deck Net - BGP.md").read_text("utf-8")
    assert "- Q&A | Yes [Basic; #net; lapses 4+] (deck: Net::BGP)" in overview


def test_bad_cards_are_rejected_with_reasons_and_others_still_import(box, anki):
    root, run = box
    (root / "bad.json").write_text('{"deck": "Net", "cards": [{"front": "Q"}]}')  # nothing usable
    (root / "good.json").write_text(CARDS)
    run()
    assert names(root / "failed") == ["bad.json", "bad.json.error.md"]
    assert "card 1: missing back" in (root / "failed/bad.json.error.md").read_text("utf-8")
    assert names(root / "done") == ["good.json"]


def test_good_cards_import_when_others_in_the_file_are_bad(box, anki):
    root, run = box
    cards = [{"front": "Q1"}, {"front": "Q2", "back": "A"}, {"front": "Q2", "back": "B"}]
    (root / "mix.json").write_text(json.dumps({"deck": "Net", "tags": ["t"], "cards": cards}))
    run()
    assert names(root / "done") == ["mix.json"]
    assert names(root / "failed") == ["mix-rejected.json", "mix-rejected.json.error.md"]
    left = json.loads((root / "failed/mix-rejected.json").read_text("utf-8"))
    assert left == {"deck": "Net", "tags": ["t"], "cards": [cards[0], cards[2]]}
    note = (root / "failed/mix-rejected.json.error.md").read_text("utf-8")
    assert "2 of 3 cards" in note and "card 1: missing back" in note and "card 2: asks the same" in note
    overview = (root / "index/anki-index.md").read_text("utf-8")
    assert "1 notes (2 rejected) from `mix.json`" in overview and "mix-rejected.json.error.md" in overview


@pytest.mark.parametrize("name", ["half.json", "half.apkg"])
def test_half_synced_file_waits_then_fails(box, name):
    root, run = box
    (root / name).write_text(CARDS[:20])
    run()
    assert (root / name).exists()
    state = json.loads((anki_inbox.HOME / "state.json").read_text())
    state["seen"][name]["first"] = time.time() - anki_inbox.GRACE - 1
    (anki_inbox.HOME / "state.json").write_text(json.dumps(state))
    run()
    assert names(root / "failed") == [name, f"{name}.error.md"]


def test_cards_wait_while_anki_is_closed(box, anki, monkeypatch):
    root, run = box
    (root / "a.json").write_text(CARDS)
    monkeypatch.setattr(anki_inbox.Anki, "ready", lambda self: False)
    run()
    assert (root / "a.json").exists() and "importPackage" not in anki.calls


def test_busy_anki_is_retried(box, anki):
    root, run = box
    (root / "a.json").write_text(CARDS)
    anki.errors["importPackage"] = "Close the affected editor"
    for _ in range(anki_inbox.APKG_TRIES + 2):
        run()
    assert (root / "a.json").exists()
    anki.errors.clear()
    run()
    assert names(root / "done") == ["a.json"]


def test_failed_sync_is_retried_later_not_every_minute(box, anki):
    root, run = box
    (root / "a.json").write_text(CARDS)
    anki.errors["sync"] = "offline"
    run()
    run()
    assert anki.calls.count("sync") == 1
    state = json.loads((anki_inbox.HOME / "state.json").read_text())
    state["sync_due"] = time.time() - 1
    (anki_inbox.HOME / "state.json").write_text(json.dumps(state))
    anki.errors.clear()
    run()
    assert anki.calls.count("sync") == 2
    assert json.loads((anki_inbox.HOME / "state.json").read_text())["sync_due"] is None


def test_idle_run_leaves_anki_alone(box, anki):
    root, run = box
    run()  # writes the first index
    anki.calls.clear()
    run()
    assert anki.calls == []


def test_missing_folder_is_reported(box):
    root, run = box
    root.rmdir()
    assert "FileNotFoundError" in run()["problem"]


def test_deleted_decks_leave_the_index(box, anki):
    root, run = box
    (root / "index").mkdir()
    (root / "index/deck Old.md").write_text("# Old")
    run()
    assert names(root / "index") == ["anki-index.md", "deck Net - BGP.md"]


def test_macos_background_job(tmp_path, monkeypatch):
    commands = []

    def fake_run(command, **options):
        commands.append(command[:2])
        return anki_inbox.subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(anki_inbox, "HOME", tmp_path)
    monkeypatch.setattr(anki_inbox, "PLIST", tmp_path / "LaunchAgents/job.plist")
    monkeypatch.setattr(anki_inbox, "lasting_python", lambda: "/usr/bin/python3")
    monkeypatch.setattr(anki_inbox, "build_app", lambda launcher: tmp_path / "Anki Inbox")
    monkeypatch.setattr(anki_inbox.subprocess, "run", fake_run)
    monkeypatch.setattr(anki_inbox.os, "getuid", lambda: 501, raising=False)
    anki_inbox.install_schedule()
    job = anki_inbox.plistlib.loads(anki_inbox.PLIST.read_bytes())
    assert job["StartInterval"] == 60
    assert job["MaterializeDatalessFiles"] is True  # or online-only files can't be read
    assert job["ProgramArguments"] == [str(tmp_path / "Anki Inbox")]
    assert anki_inbox.shlex.split((tmp_path / "app/run.sh").read_text("utf-8").splitlines()[1]) == [
        "exec", "/usr/bin/python3", str(tmp_path / "app/anki_inbox.py"), "run", "--quiet"]
    assert commands == [["launchctl", "bootout"], ["launchctl", "bootstrap"]]


@pytest.mark.parametrize("content", [
    b"[" * 100_000,
    b"null",
    b'{"deck": 5, "cards": [{"front": "q", "back": "a"}]}',
    b'{"deck": "D", "cards": {"front": "q"}}',
    b'{"deck": "D", "cards": [{"front": "<br>", "back": "a"}]}',
    b'{"deck": "D", "cards": [{"front": "\\ud800", "back": "a"}]}',
    CARDS.encode("utf-16"),
])
def test_hostile_file_never_blocks_the_next_one(box, content):
    root, run = box
    (root / "a-bad.json").write_bytes(content)
    (root / "b-good.json").write_text(CARDS)
    run()
    assert names(root / "done") == ["b-good.json"]


def test_unreadable_file_waits_without_blocking(box, monkeypatch):
    root, run = box
    (root / "a.json").write_text(CARDS)
    (root / "b.json").write_text(CARDS)
    prepare = anki_inbox.prepare

    def offline(path, folder):
        if path.name == "a.json":
            raise OSError("Resource deadlock avoided")
        return prepare(path, folder)

    monkeypatch.setattr(anki_inbox, "prepare", offline)
    run()
    assert (root / "a.json").exists() and names(root / "done") == ["b.json"]


@pytest.mark.parametrize("damaged", ["", "[]", '{"seen": null, "imports": 5}', '{"seen": {"a.json": 1}}'])
def test_damaged_memory_is_forgotten(box, damaged):
    root, run = box
    anki_inbox.HOME.mkdir()
    (anki_inbox.HOME / "state.json").write_text(damaged)
    (root / "a.json").write_text(CARDS)
    run()
    assert names(root / "done") == ["a.json"]


def test_crash_after_import_still_syncs_and_does_not_import_twice(box, anki, monkeypatch):
    root, run = box
    (root / "a.json").write_text(CARDS)

    def crash(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(anki_inbox, "move", crash)
        with pytest.raises(KeyboardInterrupt):
            run()
    assert "sync" not in anki.calls
    run()
    assert names(root / "done") == ["a.json"]
    assert (anki.calls.count("importPackage"), anki.calls.count("sync")) == (1, 1)


def test_cards_that_never_arrive_are_not_called_done(box, anki):
    root, run = box
    (root / "a.json").write_text(CARDS)
    anki.found = []
    for _ in range(anki_inbox.APKG_TRIES):
        run()
    assert names(root / "done") == []
    assert names(root / "failed") == ["a.json", "a.json.error.md"]


def test_only_one_run_at_a_time(box, monkeypatch):
    root, run = box
    inner = []
    monkeypatch.setattr(anki_inbox, "run_once", lambda config: inner.append(anki_inbox.locked_run(config)))
    run()
    assert inner == [None]


def test_problems_notify_once(box, monkeypatch):
    root, run = box
    said = []
    monkeypatch.setattr(anki_inbox, "notify", said.append)
    root.rmdir()
    run()
    run()
    assert len(said) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="links need extra rights on Windows")
def test_google_drive_link_is_not_a_second_drive(tmp_path, monkeypatch):
    monkeypatch.setattr(anki_inbox.Path, "home", lambda: tmp_path)
    storage = tmp_path / "Library/CloudStorage"
    drive = storage / "GoogleDrive-a@example.com"
    (drive / "My Drive").mkdir(parents=True)
    (tmp_path / "Google Drive").symlink_to(drive)
    assert anki_inbox.find_drive() == (drive / "My Drive").resolve()

    (storage / "GoogleDrive-b@example.com/My Drive").mkdir(parents=True)
    with pytest.raises(anki_inbox.SetupError, match="more than one"):
        anki_inbox.find_drive()


@pytest.mark.skipif(sys.platform == "win32", reason="the launcher is a shell script")
def test_launcher_runs_the_script(tmp_path, monkeypatch):
    home = tmp_path / "it's a home"
    (home / "app").mkdir(parents=True)
    (home / "app/anki_inbox.py").write_text("import sys; print(sys.argv[1:])")
    monkeypatch.setattr(anki_inbox, "HOME", home)
    monkeypatch.setattr(anki_inbox, "lasting_python", lambda: sys.executable)
    done = anki_inbox.subprocess.run([str(anki_inbox.write_launcher())], capture_output=True, text=True)
    assert done.stdout.strip() == "['run', '--quiet']"


@pytest.mark.skipif(sys.platform != "darwin", reason="builds a Mac app")
def test_mac_app_runs_the_launcher_and_is_kept(tmp_path, monkeypatch):
    home = tmp_path / "it's a home"
    home.mkdir()
    monkeypatch.setattr(anki_inbox, "HOME", home)
    launcher = home / "run.sh"
    launcher.write_text(f"#!/bin/sh\ntouch {anki_inbox.shlex.quote(str(home / 'ran'))}\nexit 1\n")
    launcher.chmod(0o755)
    program = anki_inbox.build_app(launcher)
    anki_inbox.subprocess.run(["codesign", "--verify", "--strict", str(home / "Anki Inbox.app")], check=True)
    anki_inbox.subprocess.run([str(program)], timeout=60)
    assert program.name == "Anki Inbox" and (home / "ran").exists()

    built = program.stat().st_mtime_ns
    assert anki_inbox.build_app(launcher).stat().st_mtime_ns == built
