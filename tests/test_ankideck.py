"""Card files are checked, and real Anki accepts the decks built from them."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "laptop"))
import ankideck  # noqa: E402

STARTER = json.loads((ROOT / "examples/starter.json").read_text("utf-8"))
SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><rect width="9" height="9"/></svg>'


def one(**card):
    return ankideck.parse({"deck": "D", "cards": [card]})[0]


@pytest.mark.parametrize("card, message", [
    ({"front": "q"}, "missing back"),
    ({"front": "q", "back": "a", "frnt": "x"}, "unknown field"),
    ({"type": "essay", "front": "q", "back": "a"}, "unknown type"),
    ({"type": "cloze", "text": "nothing hidden"}, "at least one"),
    ({"front": "q", "back": "<script>x</script>"}, "aren't allowed"),
    ({"front": "q", "back": "<img src=x onerror=alert(1)>"}, "aren't allowed"),
    ({"type": "occlusion", "title": "t", "image": SVG, "masks": [{"x": 90, "y": 0, "w": 20, "h": 5}]},
     "doesn't fit"),
    ({"type": "occlusion", "title": "t", "image": SVG.replace("viewBox", "v"),
      "masks": [{"x": 0, "y": 0, "w": 2, "h": 5}]}, "needs a viewBox"),
    ({"type": "occlusion", "title": "t", "image": "bm90IGEgcG5n", "masks": [{"x": 0, "y": 0, "w": 2, "h": 5}]},
     "only SVG and PNG"),
])
def test_mistakes_are_explained(card, message):
    with pytest.raises(ankideck.SpecError, match=message):
        one(**card)


def test_control_characters_cannot_shift_fields():
    assert one(front="a\x1fb", back="c")["fields"][:2] == ["ab", "c"]


def test_every_problem_is_listed():
    with pytest.raises(ankideck.SpecError) as caught:
        ankideck.parse({"cards": [{"front": "q"}, {"front": "q", "back": "a"}, 7]})
    assert len(caught.value.problems) == 3


def test_command_line_check(tmp_path):
    def check(text):
        (tmp_path / "cards.json").write_text(text, "utf-8")
        done = subprocess.run([sys.executable, str(ROOT / "laptop/ankideck.py"), str(tmp_path / "cards.json")],
                              capture_output=True, text=True)
        return done.returncode, done.stdout

    assert check(json.dumps(STARTER)) == (0, "OK: 5 notes, 11 cards\n")
    code, output = check('{"deck": "D", "cards": [{"front": "q"}]}')
    assert code == 1 and "card 1: missing back" in output
    assert check('{"deck": ')[0] == 1


def test_same_question_keeps_its_id():
    first = one(front="What is  <b>MTU</b>?", back="a")
    assert first["guid"] == one(front="what is mtu?", back="a better answer")["guid"]
    assert first["guid"] != one(type="type", front="What is MTU?", back="a")["guid"]
    assert (one(type="cloze", text="{{c1::A}} is {{c2::B}}")["guid"]
            == one(type="cloze", text="{{c2::A::hint}} is {{c1::B}}")["guid"])


def test_masks_in_a_group_make_one_card():
    masks = [{"x": 0, "y": 0, "w": 5, "h": 5, "group": 1}, {"x": 9, "y": 0, "w": 5, "h": 5, "group": 1}]
    assert one(type="occlusion", title="t", image=SVG, masks=masks)["ords"] == [0]


# ---------- against Anki's own engine ----------

@pytest.fixture
def collection(tmp_path):
    collection_module = pytest.importorskip("anki.collection")
    col = collection_module.Collection(str(tmp_path / "collection.anki2"))
    yield col
    col.close()


def load(col, spec, folder, later=0, monkeypatch=None):
    from anki import import_export_pb2 as pb
    if later:
        now = ankideck.time.time()
        monkeypatch.setattr(ankideck.time, "time", lambda: now + later)
    path = folder / "deck.apkg"
    ankideck.build(spec, path)
    # The options that AnkiConnect uses.
    options = pb.ImportAnkiPackageOptions(merge_notetypes=True, with_scheduling=True, with_deck_configs=True)
    col.import_anki_package(pb.ImportAnkiPackageRequest(package_path=str(path), options=options))


def test_anki_imports_every_card_type(collection, tmp_path):
    load(collection, STARTER, tmp_path)
    assert (collection.note_count(), collection.card_count()) == (5, 11)
    assert collection.fix_integrity()[1]
    media = collection.media.check()
    assert not media.missing and not media.unused
    note = collection.get_note(collection.find_notes('"note:Inbox Image Occlusion"')[0])
    image = collection._backend.get_image_occlusion_note(note.id).note
    assert len(image.occlusions) == 4 and image.occlude_inactive


def test_reimport_updates_and_keeps_progress(collection, tmp_path, monkeypatch):
    load(collection, STARTER, tmp_path)
    card = collection.get_card(collection.find_cards("443")[0])
    card.type = card.queue = 2
    card.ivl, card.reps, card.due = 50, 5, 99
    collection.update_card(card)

    changed = copy.deepcopy(STARTER)
    changed["cards"][1]["why"] = "New explanation"
    load(collection, changed, tmp_path, later=5, monkeypatch=monkeypatch)

    assert (collection.note_count(), collection.card_count()) == (5, 11)
    card = collection.get_card(card.id)
    assert (card.ivl, card.reps, card.note()["Why"]) == (50, 5, "New explanation")
    assert not [m for m in collection.models.all_names_and_ids() if m.name.endswith("+")]
