"""Turn a cards.json spec into an Anki .apkg, using only the standard library.

The note types and every note get permanent IDs, so importing the same card
twice updates it instead of adding a copy. The format is described in skill/anki-cards/SKILL.md.

To check a file without building anything:  python3 ankideck.py cards.json
"""

import base64
import binascii
import hashlib
import html
import json
import random
import re
import sqlite3
import struct
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

TAG = "anki-inbox"
MAX_CARDS = 300
MAX_IMAGE_BYTES = 5_000_000

# Permanent. Changing an ID (or a field list) splits existing cards from new
# ones and forces everyone through a one-way full sync.
_BASE_ID = 1796601600000

_CSS = """.card { font-family: -apple-system, system-ui, "Segoe UI", Roboto, sans-serif;
  font-size: 20px; line-height: 1.45; text-align: center; color: #1b1b1b; background: #fff; }
.card.nightMode, .nightMode .card { color: #e8e8e8; background: #1e1e1e; }
.q { font-weight: 600; }
.hint { margin-top: .8em; font-size: 16px; }
.extra { margin: 1em auto 0; max-width: 34em; text-align: left; font-size: 17px;
  padding: .6em .8em; border-left: 4px solid #5fa784; background: rgba(95, 167, 132, .13); }
.source { margin-top: 1.2em; font-size: 13px; opacity: .6; }
.cloze { font-weight: 700; color: #1f6feb; }
.nightMode .cloze { color: #79b8ff; }
pre { text-align: left; overflow-x: auto; font-size: 16px; }
img { max-width: 100%; }
"""

_HINT = '{{#Hint}}<div class="hint">{{hint:Hint}}</div>{{/Hint}}'
_EXTRA = '{{#Extra}}<div class="extra">{{Extra}}</div>{{/Extra}}'
_WHY = '{{#Why}}<div class="extra"><b>Why:</b> {{Why}}</div>{{/Why}}'
_SOURCE = '{{#Source}}<div class="source">{{Source}}</div>{{/Source}}'

_QA_FIELDS = ["Front", "Back", "Hint", "Why", "Source"]


def _side(prompt, answer):
    front = f'<div class="q">{{{{{prompt}}}}}</div>\n{_HINT}'
    back = (f'<div class="q">{{{{{prompt}}}}}</div>\n<hr id="answer">\n'
            f'<div>{{{{{answer}}}}}</div>\n{_WHY}\n{_SOURCE}')
    return front, back


_IO_CSS = """#image-occlusion-canvas {
  --inactive-shape-color: #ffeba2; --active-shape-color: #ff8e8e;
  --inactive-shape-border: 1px #212121; --active-shape-border: 1px #212121;
  --highlight-shape-color: #ff8e8e00; --highlight-shape-border: 1px #ff8e8e; }
"""

# Anki's own image occlusion template: the script is part of every Anki client.
_IO_FRONT = """{{#Header}}<div class="q">{{Header}}</div>{{/Header}}
<div style="display: none">{{cloze:Occlusion}}</div>
<div id="err"></div>
<div id="image-occlusion-container">
    {{Image}}
    <canvas id="image-occlusion-canvas"></canvas>
</div>
<script>
try {
    anki.imageOcclusion.setup();
} catch (exc) {
    document.getElementById("err").innerHTML = `Error loading image occlusion. Is your Anki version up to date?<br><br>${exc}`;
}
</script>
"""
_IO_BACK = _IO_FRONT + """
<div><button id="toggle">Toggle Masks</button></div>
{{#Back Extra}}<div class="extra">{{Back Extra}}</div>{{/Back Extra}}
{{#Comments}}<div class="source">{{Comments}}</div>{{/Comments}}
"""

# kind -> (id offset, name, fields, [(template name, front, back)], is cloze, css)
NOTE_TYPES = {
    "qa": (1, "Inbox Q&A", _QA_FIELDS,
           [("Card 1", *_side("Front", "Back"))], False, _CSS),
    "type": (2, "Inbox Type-in", _QA_FIELDS,
             [("Card 1",
               f'<div class="q">{{{{Front}}}}</div>\n{_HINT}\n{{{{type:Back}}}}',
               '<div class="q">{{Front}}</div>\n<hr id="answer">\n{{type:Back}}\n'
               f'{_WHY}\n{_SOURCE}')], False, _CSS),
    "reversed": (3, "Inbox Reversed", _QA_FIELDS,
                 [("Forward", *_side("Front", "Back")),
                  ("Backward", *_side("Back", "Front"))], False, _CSS),
    "cloze": (4, "Inbox Cloze", ["Text", "Extra", "Source"],
              [("Cloze", "{{cloze:Text}}", f"{{{{cloze:Text}}}}\n{_EXTRA}\n{_SOURCE}")],
              True, _CSS),
    # Field names and order are Anki's; its image occlusion editor relies on them.
    "occlusion": (5, "Inbox Image Occlusion",
                  ["Occlusion", "Image", "Header", "Back Extra", "Comments"],
                  [("Image Occlusion", _IO_FRONT, _IO_BACK)], True, _CSS + _IO_CSS),
}

_COMMON = {"type", "tags", "deck", "source"}
_QA_KEYS = _COMMON | {"front", "back", "hint", "why"}
_KEYS = {  # kind -> (allowed, required)
    "qa": (_QA_KEYS, ["front", "back"]),
    "type": (_QA_KEYS, ["front", "back"]),
    "reversed": (_QA_KEYS, ["front", "back"]),
    "cloze": (_COMMON | {"text", "extra"}, ["text"]),
    "occlusion": (_COMMON | {"title", "image", "masks", "hide", "extra"},
                  ["title", "image", "masks"]),
}

_QA_KINDS = ("qa", "type", "reversed")

_CLOZE = re.compile(r"\{\{c(\d+)::")
_ACTIVE_HTML = re.compile(
    r"<\s*(script|iframe|object|embed|link|meta|base|form)\b|javascript:|<[^>]*\son\w+\s*=", re.I)


class SpecError(ValueError):
    """The spec is wrong. `problems` lists everything found, not just the first."""

    def __init__(self, problems):
        self.problems = problems
        super().__init__("\n".join(problems))


# ---------- validation ----------

def _text(value):
    """Fields are HTML. Plain newlines become <br>, except around <pre> blocks."""
    # Anki separates fields with \x1f, so a stray control character would shift them.
    value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(value).replace("\r\n", "\n")).strip()
    return value if "<pre" in value.lower() else value.replace("\n", "<br>")


def _image(value):
    """Return (bytes, extension, width, height) for inline SVG or a base64 PNG."""
    if not isinstance(value, str):
        raise ValueError("image must be a string: inline <svg> markup or a base64 PNG")
    value = value.strip()
    if "<svg" in value[:1000]:
        if _ACTIVE_HTML.search(value) or "<!ENTITY" in value:
            raise ValueError("image: scripts and event handlers aren't allowed in SVG")
        try:
            root = ElementTree.fromstring(value.encode("utf-8"))
        except ElementTree.ParseError as error:
            raise ValueError(f"image: not valid SVG ({error})")
        if root.tag != "{http://www.w3.org/2000/svg}svg":
            raise ValueError('image: the <svg> tag needs xmlns="http://www.w3.org/2000/svg"')
        try:
            left, top, width, height = map(float, re.split(r"[\s,]+", root.get("viewBox", "").strip()))
        except ValueError:
            raise ValueError('image: the <svg> tag needs a viewBox, such as viewBox="0 0 800 300"')
        if (left, top) != (0, 0) or width <= 0 or height <= 0:
            raise ValueError("image: the viewBox must start at 0 0 and have a positive size")
        # Without these, some clients draw the image at a default size.
        root.set("width", f"{width:g}")
        root.set("height", f"{height:g}")
        ElementTree.register_namespace("", "http://www.w3.org/2000/svg")
        return ElementTree.tostring(root), "svg", width, height
    try:
        data = base64.b64decode(re.sub(r"^data:image/png;base64,|\s", "", value), validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("image must be inline <svg> markup or a base64 PNG")
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("image: only SVG and PNG are supported")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("image: larger than 5 MB")
    return (data, "png", *struct.unpack(">II", data[16:24]))


def _masks(masks, width, height, hide):
    """Anki's occlusion text. Masks that share a group are asked together."""
    if not isinstance(masks, list) or not masks:
        raise ValueError("masks must be a non-empty list")
    lines = []
    for number, mask in enumerate(masks, 1):
        try:
            x, y, w, h = (float(mask[key]) for key in "xywh")
            group = int(mask.get("group", number))
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            raise ValueError(f"mask {number} needs numbers for x, y, w and h")
        if not (w > 0 and h > 0 and x >= 0 and y >= 0
                and x + w <= width + 0.5 and y + h <= height + 0.5):
            raise ValueError(f"mask {number} doesn't fit inside the {width:g} x {height:g} image")
        if not 1 <= group <= 499:
            raise ValueError(f"mask {number}: group must be 1 to 499")
        shape = (f"rect:left={x / width:.4f}:top={y / height:.4f}"
                 f":width={w / width:.4f}:height={h / height:.4f}")
        lines.append(f"{{{{c{group}::image-occlusion:{shape}{':oi=1' if hide == 'all' else ''}}}}}")
    return "<br>".join(lines)


def _key(kind, text):
    """A note's identity: its type plus its question, ignoring formatting."""
    text = re.sub(r"\{\{c\d+::(.*?)(?:::[^{}]*)?\}\}", r"\1", text)
    text = re.sub(r"</?(b|i|u|em|strong|code|span|sub|sup)\b[^>]*>", "", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return hashlib.sha256(f"{kind}\n{text}".encode()).hexdigest()[:20]


def _tag_list(value):
    if not isinstance(value, list) or not all(isinstance(tag, str) for tag in value):
        raise ValueError("tags must be a list of strings")
    return [re.sub(r"\s+", "-", tag.strip()) for tag in value if tag.strip()]


def _parse_card(card, spec):
    if not isinstance(card, dict):
        raise ValueError("must be an object")
    kind = card.get("type", "qa")
    if not isinstance(kind, str) or kind not in _KEYS:
        raise ValueError(f"unknown type {kind!r}; use one of {', '.join(_KEYS)}")
    allowed, required = _KEYS[kind]
    unknown = sorted(set(card) - allowed)
    if unknown:
        raise ValueError(f"unknown field(s) for a {kind} card: {', '.join(unknown)}")
    missing = [key for key in required if not card.get(key)]
    if missing:
        raise ValueError(f"missing {', '.join(missing)}")
    for key in allowed - {"tags", "masks", "image"}:
        if isinstance(card.get(key), (dict, list)):
            raise ValueError(f"{key} must be text")
        if _ACTIVE_HTML.search(str(card.get(key, ""))):
            raise ValueError(f"{key}: scripts and embedded pages aren't allowed")

    deck = card.get("deck") or spec.get("deck")
    if not isinstance(deck, str) or not all(part.strip() for part in deck.split("::")):
        raise ValueError('needs a deck, such as "Networking::EVPN"')
    get = lambda key: _text(card.get(key) or "")
    source = _text(card.get("source") or spec.get("source") or "")
    media = None

    if kind == "cloze":
        fields = [get("text"), get("extra"), source]
        numbers = {int(n) for n in _CLOZE.findall(fields[0])}
        if not numbers or not all(1 <= n <= 499 for n in numbers):
            raise ValueError("cloze text needs at least one {{c1::answer}}")
        ords, identity = sorted(n - 1 for n in numbers), fields[0]
    elif kind == "occlusion":
        hide = card.get("hide", "all")
        if hide not in ("all", "one"):
            raise ValueError('hide must be "all" or "one"')
        data, extension, width, height = _image(card["image"])
        occlusion = _masks(card["masks"], width, height, hide)
        name = f"anki-inbox-{hashlib.sha256(data).hexdigest()[:16]}.{extension}"
        media = (name, data)
        fields = [occlusion, f'<img src="{name}">', get("title"), get("extra"), source]
        ords = sorted({int(n) - 1 for n in _CLOZE.findall(occlusion)})
        identity = fields[2]
    else:
        fields = [get("front"), get("back"), get("hint"), get("why"), source]
        ords, identity = list(range(len(NOTE_TYPES[kind][3]))), fields[0]

    for name, value in (("question", identity), ("answer", fields[1])):
        if not re.sub(r"<(?!img\b)[^>]*>|&nbsp;|\s", "", value) and (name == "question" or kind in _QA_KINDS):
            raise ValueError(f"the {name} is blank")

    tags = _tag_list(spec.get("tags") or []) + _tag_list(card.get("tags") or [])
    return {
        "kind": kind, "guid": _key(kind, identity), "fields": fields, "ords": ords,
        "deck": "::".join(part.strip() for part in deck.split("::")),
        "tags": list(dict.fromkeys(tags + [TAG])), "media": media,
    }


def check(spec):
    """Return (good notes, {card number: what's wrong with it}).

    Raises SpecError if the problem is with the file as a whole.
    """
    if not isinstance(spec, dict) or not isinstance(spec.get("cards"), list) or not spec["cards"]:
        raise SpecError(['The file must be an object with a non-empty "cards" list.'])
    unknown = sorted(set(spec) - {"deck", "tags", "source", "cards"})
    problems = [f"unknown top-level field(s): {', '.join(unknown)}"] if unknown else []
    if len(spec["cards"]) > MAX_CARDS:
        problems.append(f"more than {MAX_CARDS} cards in one file")
    if problems:
        raise SpecError(problems)
    notes, bad = {}, {}
    for number, card in enumerate(spec["cards"], 1):
        try:
            note = _parse_card(card, spec)
        except ValueError as error:
            bad[number] = f"card {number}: {error}"
            continue
        if note["guid"] in notes:
            bad[number] = f"card {number}: asks the same question as an earlier card in this file"
        else:
            notes[note["guid"]] = note
    return list(notes.values()), bad


def parse(spec):
    """Return a spec's notes. Raises SpecError, listing every problem, if any card is bad."""
    notes, bad = check(spec)
    if bad:
        raise SpecError(list(bad.values()))
    return notes


# ---------- .apkg writing ----------

_SCHEMA = """
CREATE TABLE col (id integer primary key, crt integer not null, mod integer not null,
  scm integer not null, ver integer not null, dty integer not null, usn integer not null,
  ls integer not null, conf text not null, models text not null, decks text not null,
  dconf text not null, tags text not null);
CREATE TABLE notes (id integer primary key, guid text not null, mid integer not null,
  mod integer not null, usn integer not null, tags text not null, flds text not null,
  sfld integer not null, csum integer not null, flags integer not null, data text not null);
CREATE TABLE cards (id integer primary key, nid integer not null, did integer not null,
  ord integer not null, mod integer not null, usn integer not null, type integer not null,
  queue integer not null, due integer not null, ivl integer not null, factor integer not null,
  reps integer not null, lapses integer not null, left integer not null, odue integer not null,
  odid integer not null, flags integer not null, data text not null);
CREATE TABLE revlog (id integer primary key, cid integer not null, usn integer not null,
  ease integer not null, ivl integer not null, lastIvl integer not null, factor integer not null,
  time integer not null, type integer not null);
CREATE TABLE graves (usn integer not null, oid integer not null, type integer not null);
CREATE INDEX ix_notes_usn on notes (usn);
CREATE INDEX ix_cards_usn on cards (usn);
CREATE INDEX ix_revlog_usn on revlog (usn);
CREATE INDEX ix_cards_nid on cards (nid);
CREATE INDEX ix_cards_sched on cards (did, queue, due);
CREATE INDEX ix_revlog_cid on revlog (cid);
CREATE INDEX ix_notes_csum on notes (csum);
"""

_LATEX_PRE = ("\\documentclass[12pt]{article}\n\\special{papersize=3in,5in}\n"
              "\\usepackage[utf8]{inputenc}\n\\usepackage{amssymb,amsmath}\n\\pagestyle{empty}\n"
              "\\setlength{\\parindent}{0in}\n\\begin{document}\n")


def _note_type(kind):
    offset, name, fields, templates, cloze, css = NOTE_TYPES[kind]
    ident = _BASE_ID + offset
    occlusion = kind == "occlusion"
    model = {
        "id": ident, "name": name, "type": int(cloze), "mod": _BASE_ID // 1000, "usn": -1,
        "sortf": 2 if occlusion else 0, "did": None, "css": css, "tags": [], "vers": [],
        "latexPre": _LATEX_PRE, "latexPost": "\\end{document}", "latexsvg": False,
        "req": [[index, "any", [0]] for index in range(len(templates))],
        "flds": [{"name": field, "ord": index, "sticky": False, "rtl": False, "font": "Arial",
                  "size": 20, "media": [], "id": ident * 100 + index,
                  # Marks Anki's special fields, which its occlusion editor looks up.
                  **({"tag": index, "preventDeletion": index < 4} if occlusion else {})}
                 for index, field in enumerate(fields)],
        "tmpls": [{"name": title, "ord": index, "qfmt": front, "afmt": back, "bqfmt": "",
                   "bafmt": "", "did": None, "id": ident * 100 + 50 + index}
                  for index, (title, front, back) in enumerate(templates)],
    }
    if occlusion:
        model["originalStockKind"] = 6
    return model


def _deck(ident, name, now):
    return {"id": ident, "name": name, "mod": now, "usn": -1, "conf": 1, "dyn": 0, "desc": "",
            "collapsed": False, "browserCollapsed": False, "extendNew": 0, "extendRev": 0,
            "newToday": [0, 0], "revToday": [0, 0], "lrnToday": [0, 0], "timeToday": [0, 0]}


def write_apkg(notes, path):
    """Write notes from parse() to an .apkg file."""
    now = int(time.time())
    decks = {1: _deck(1, "Default", now)}
    deck_ids = {"Default": 1}
    for note in notes:
        parts = note["deck"].split("::")
        for depth in range(1, len(parts) + 1):
            name = "::".join(parts[:depth])
            if name not in deck_ids:
                digest = hashlib.sha256(name.casefold().encode()).digest()
                deck_ids[name] = 10 ** 12 + int.from_bytes(digest[:5], "big")
                decks[deck_ids[name]] = _deck(deck_ids[name], name, now)
    models = {kind: _note_type(kind) for kind in dict.fromkeys(note["kind"] for note in notes)}

    # Spread IDs out, so two decks built in the same second don't collide.
    next_id = now * 1000 - random.randrange(10 ** 9)
    media = {}
    with tempfile.TemporaryDirectory() as folder:
        database = Path(folder) / "collection.anki2"
        db = sqlite3.connect(database)
        db.executescript(_SCHEMA)
        db.execute("INSERT INTO col VALUES (1,?,?,?,11,0,0,0,?,?,?,?,'{}')", (
            now, now * 1000, now * 1000,
            json.dumps({"nextPos": 1, "curDeck": 1, "activeDecks": [1], "schedVer": 2}),
            json.dumps({str(model["id"]): model for model in models.values()}),
            json.dumps({str(ident): deck for ident, deck in decks.items()}),
            json.dumps({"1": {"id": 1, "name": "Default", "mod": 0, "usn": 0, "maxTaken": 60,
                              "autoplay": True, "timer": 0, "replayq": True, "dyn": False,
                              "new": {"bury": False, "delays": [1, 10], "initialFactor": 2500,
                                      "ints": [1, 4, 0], "order": 1, "perDay": 20},
                              "rev": {"bury": False, "ease4": 1.3, "ivlFct": 1, "maxIvl": 36500,
                                      "perDay": 200, "hardFactor": 1.2},
                              "lapse": {"delays": [10], "leechAction": 1, "leechFails": 8,
                                        "minInt": 1, "mult": 0}}})))
        for position, note in enumerate(notes, 1):
            model = models[note["kind"]]
            sort_field = re.sub(r"<[^>]+>", "", note["fields"][model["sortf"]])
            first = re.sub(r"<[^>]+>", "", note["fields"][0])
            next_id += 1
            note_id = next_id
            db.execute("INSERT INTO notes VALUES (?,?,?,?,-1,?,?,?,?,0,'')", (
                note_id, note["guid"], model["id"], now, f" {' '.join(note['tags'])} ",
                "\x1f".join(note["fields"]), sort_field,
                int(hashlib.sha1(first.encode()).hexdigest()[:8], 16)))
            for ord_ in note["ords"]:
                next_id += 1
                db.execute("INSERT INTO cards VALUES (?,?,?,?,?,-1,0,0,?,0,0,0,0,0,0,0,0,'')",
                           (next_id, note_id, deck_ids[note["deck"]], ord_, now, position))
            if note["media"]:
                media[note["media"][0]] = note["media"][1]
        db.commit()
        db.close()
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
            package.write(database, "collection.anki2")
            package.writestr("media", json.dumps({str(i): name for i, name in enumerate(media)}))
            for index, data in enumerate(media.values()):
                package.writestr(str(index), data)


def build(spec, path):
    """Check a spec, write its .apkg and return the notes in it."""
    notes = parse(spec)
    write_apkg(notes, path)
    return notes


def main():
    if len(sys.argv) != 2:
        print("Usage: python3 ankideck.py cards.json", file=sys.stderr)
        return 2
    try:
        notes = parse(json.loads(Path(sys.argv[1]).read_text("utf-8-sig")))
    except (OSError, ValueError, RecursionError) as error:
        print(f"Not ready to save:\n{error}")
        return 1
    print(f"OK: {len(notes)} notes, {sum(len(note['ords']) for note in notes)} cards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
