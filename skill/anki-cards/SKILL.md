---
name: anki-cards
description: Makes Anki flashcards and adds them to the user's collection through their Google Drive "Anki Inbox" folder. Use for making, adding or improving Anki cards, or questions about what's in their Anki.
---

# Anki cards

Cards reach Anki through a Google Drive folder called `Anki Inbox`. You save one JSON file there. The user's computer imports it within a minute or two, syncs Anki, and updates a text index of the whole collection. You never build a deck file.

```
Anki Inbox/          save new card files here
  index/             what's already in Anki: anki-index.md, plus one file per deck
  done/              imported files
  failed/            rejected files or cards, each with a .error.md giving the reasons
```

## Steps

1. **Look at what's there.** Search Drive for the title `anki-index` and read `anki-index.md`. Then read the file of each deck close to the topic. If no deck name matches, search Drive's full text for the topic. Also list the files directly in `Anki Inbox`: those are waiting to be imported and aren't in the index yet. Drive may show the text with extra backslashes; ignore them.
2. **Plan.** Skip facts that already have a card, even one worded differently. Fill gaps, match the deck names and tags in use, and add a contrast card where a new fact is easy to confuse with an existing one.
3. **Check facts** you aren't sure of before putting them on a card. A wrong card gets memorized.
4. **Show the user every card and wait for their OK.** Don't save anything yet. Number the cards and give the full text of each: front, back, and any hint, why or extra. Show clozes with the hidden parts in bold. For a diagram, show the picture if you can, and list what each mask hides. Name the deck, and mention anything you skipped because it already has a card. Then ask which to change or drop. If they ask for changes, show the changed cards again, unless they say to go ahead. Skip this step only if the user says to, such as "just add them".
5. **Check the file, if you can run code.** Otherwise reread it against the format below. The user's computer runs this same check, so fix everything it reports. If the download is blocked, skip it.
   ```sh
   curl -fsSLO https://raw.githubusercontent.com/ejh3/anki-inbox/main/laptop/ankideck.py
   python3 ankideck.py cards.json
   ```
6. **Save the file**, exactly as checked, in the `Anki Inbox` folder itself, not a subfolder:
   - title: `YYYYMMDD-HHMM-topic.json`
   - content type: `application/json`, as text, with conversion to Google Docs turned **off**
7. **Tell the user** how many cards you saved, and that they'll appear once their computer has synced. Say "saved to the inbox", not "imported", until you've seen the result.
8. **Look for the result later.** You aren't told when a file is rejected. If you can schedule a message to yourself, check once after 30 minutes. Otherwise check the next time the user writes in this chat. See below.

If the user approves only some cards, save only those. An OK covers the cards you showed, not later ones.

## Did it work?

Search Drive for the file's title without `.json`, and see which folder it's in:

| Where | Meaning |
|---|---|
| `done/` only | Every card was imported. Mention it only if the user asked |
| `done/`, plus `…-rejected.json` in `failed/` | The good cards were imported. The bad ones are in the rejected file |
| `failed/` | Nothing was imported |
| Still in `Anki Inbox` | Not imported yet. The computer may be asleep. If it's been over a day, tell the user |

For anything in `failed/`, read the `.error.md` beside it, fix those cards and save **only those** as a new file, with a new title. If you only fixed the format, you don't need a new OK. If the wording or facts changed, show the user first. Then tell the user what went wrong in one line. If the same card fails twice, stop and show the user.

If something is missing:
- **No Drive access, or it can't save files:** give the user the JSON as a file and ask them to put it in `Anki Inbox`.
- **No `Anki Inbox` folder:** the computer side isn't set up. Say so, and don't create the folder.
- **No index, or an old one:** say you couldn't check for existing cards, then carry on. A card that asks exactly the same question updates the old one instead of duplicating it.
- **A recent failure from another chat,** listed in the index: check that a later file didn't already fix it, then offer to fix it.

## What makes a good card

Anki is for keeping what the user has already learned, so make cards from what they studied or discussed, not from everything about a topic. A few good cards beat many.

- **One fact per card.** If an answer could be half right, split it.
- **Make it answerable without context.** Name the subject in the question: "In BGP, …".
- **One possible answer.** Reword questions that several answers would fit.
- **Lists become clozes.** Hide one item and show its neighbours. Never "list all five".
- **Ask why.** For anything with a cause or mechanism, add a "Why …?" card, or use the `why` field.
- **Short answers.** A few words. Explanation goes in `why` or `extra`.
- **Don't give the answer away** through grammar, length or the hint.
- **Separate lookalikes** with a card that asks for the difference.
- **Hard cards** (listed in the index) are usually badly worded. Offer a rewrite. You can only add cards, so tell the user which old card to delete or suspend in Anki.

| To learn | Use |
|---|---|
| A fact, reason or difference | `qa` |
| An exact string: a command, port, constant or spelling | `type` |
| A term and its meaning, if both directions matter | `reversed` |
| A fact in its sentence, a sequence or a list | `cloze` |
| Parts of a diagram, layout or map | `occlusion` |

## File format

```json
{
  "deck": "Networking::EVPN",
  "tags": ["evpn"],
  "source": "RFC 7432",
  "cards": [
    {"type": "qa", "front": "Why …?", "back": "…", "hint": "…", "why": "…"},
    {"type": "type", "front": "Type it: the BGP TCP port", "back": "179"},
    {"type": "reversed", "front": "VTEP", "back": "VXLAN Tunnel Endpoint"},
    {"type": "cloze", "text": "EVPN type {{c1::2}} is {{c2::MAC/IP Advertisement}}.", "extra": "…"},
    {"type": "occlusion", "title": "…", "image": "<svg …>…</svg>", "masks": [{"x": 20, "y": 50, "w": 140, "h": 90}]}
  ]
}
```

- `deck` is required, here or on each card. `::` makes subdecks. `tags` and `source` are optional; a card's `tags` are added to the file's, and its `source` or `deck` replaces the file's.
- Optional: `hint` and `why` on `qa`, `type` and `reversed`; `extra` on `cloze` and `occlusion`. Unknown field names are rejected.
- Fields are HTML. Write `&lt;` and `&amp;` for a literal `<` and `&`. `<b>`, `<code>`, `<pre>` and lists are fine. Scripts are rejected. Newlines become line breaks.
- Math: `\(…\)` inline and `\[…\]` on its own line. In JSON, double each backslash: `"\\(x^2\\)"`.
- **Cloze:** each number makes one card, and gaps that share a number are hidden together. `{{c1::answer::hint}}` shows a hint in the gap. Put a space between `}}` pairs in math.
- **Same question, same card:** saving a card again with the same type and question (or same cloze text or `title`) updates its answer and keeps its review history.
- A bad card is set aside and the others are imported, but broken JSON or an unknown top-level field rejects the whole file. At most 300 cards per file.

### Image occlusion

Draw the diagram as SVG and give the boxes to hide.

- The `<svg>` tag needs `xmlns="http://www.w3.org/2000/svg"` and a `viewBox` that starts at `0 0`.
- Masks use the viewBox's units, and must cover the label completely. Each mask makes one card. Give masks the same `"group"` number to ask them together.
- `"hide": "all"` (the default) covers every mask and asks for one. Use `"hide": "one"` if the other labels don't give the answer away.
- Give the drawing a white background and dark text, since Anki may be in dark mode. Use `font-family="sans-serif"` and leave room around text.
- `title` is the question shown above the image, and must be unique, such as "VXLAN frame: name the hidden header".
- A base64 PNG also works in `image`, with masks in pixels. Only use one if you have the real file.
