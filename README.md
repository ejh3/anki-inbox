# Anki Inbox

Say "make cards about this" in an AI chat, on any device, and the cards show up in Anki on your computer and phone. The chat can also see the cards you already have, so it fills gaps instead of repeating them.

![Four cards made by Anki Inbox: a why question, a cloze, and both sides of an image occlusion card](docs/cards.png)

## How it works

```mermaid
flowchart LR
    chat["Any chat<br>(with the skill)"] -- "saves cards.json" --> inbox[("Google Drive<br>Anki Inbox/")]
    inbox -- "Drive syncs it down" --> script["Script on your computer<br>(runs every minute)"]
    script -- "AnkiConnect" --> anki["Anki"]
    anki -- "AnkiWeb" --> phone["Your phone"]
    script -- "writes index/" --> inbox
    inbox -. "reads what you already have" .-> chat
```

There are two parts:

| Part | What it does | Where it lives |
|---|---|---|
| [`skill/anki-cards/SKILL.md`](skill/anki-cards/SKILL.md) | Tells the AI how to write good cards, check your existing ones and save new ones | Your AI account |
| [`laptop/`](laptop) | Imports the cards, syncs Anki and writes the index | Your computer |

- **Nothing on your computer is exposed to the internet.** It only reads a folder that Google Drive already syncs.
- **Cards wait if your computer is off.** They're imported when it's back. If Anki is closed, the script opens it.
- **Problems don't pass silently.** Bad cards are set aside with the reason while the good ones import, and macOS shows a notification. The chat can read the reason and fix them. Failed imports and syncs are retried.
- **The same question never becomes two cards.** Sending it again updates the answer and keeps your review history.
- **It can only add cards, or update ones it made.** It never deletes cards or edits your own.
- **Cards work on phones.** They use plain templates and Anki's built-in image occlusion, not add-ons.

## Set up

You need a Mac, [Anki](https://apps.ankiweb.net), a free [AnkiWeb](https://ankiweb.net) account, [Google Drive for desktop](https://www.google.com/drive/download/) and Python 3.9 or later. For Windows and Linux, see [below](#windows-and-linux).

### 1. Your computer

1. In Anki, open **Tools > Add-ons > Get Add-ons** and enter `2055492159` to install [AnkiConnect](https://ankiweb.net/shared/info/2055492159). Restart Anki.
2. Sync Anki on **every** device, so no reviews are left behind. Setup adds new note types, and some versions of Anki then need a one-time full sync, which replaces what's on your other devices.
3. With Anki open, run:

   ```sh
   git clone https://github.com/ejh3/anki-inbox.git
   cd anki-inbox
   python3 laptop/anki_inbox.py setup
   ```

4. This adds a five-note starter deck, with one of each card type. If Anki asks which way to sync, choose **Upload to AnkiWeb**.
5. Sync your phone. If it asks, choose **Download from AnkiWeb**. Look through the starter deck there, then delete it if you like.

macOS says that "Anki Inbox" can run in the background. That's this script. If macOS asks whether Anki Inbox can access files in Google Drive, allow it. Then check that everything works:

```sh
python3 laptop/anki_inbox.py status
```

### 2. Your AI

**Claude:** Connect Google Drive in Claude's settings. Then add [`SKILL.md`](skill/anki-cards/SKILL.md) as a skill, by uploading the `skill/anki-cards` folder as a zip. It then works in every chat.

**ChatGPT:** Connect the Google Drive plugin. Then open **Plugins > Skills > Add > Create with editor** and paste in the text of `SKILL.md`. This was tested on the web with a Plus plan in December 2026; other plans and the mobile app haven't been tried. ChatGPT may not be able to download the card checker, in which case your computer still checks the cards when they arrive.

**Other AIs:** Give the AI the text of `SKILL.md`. It needs to be able to *save files* to Google Drive, not just read them. If it can't, it can still write the JSON for you to put in the folder.

### 3. Try it

> Make a few Anki cards about what we just discussed.

The chat shows you the cards and saves them once you say OK. To skip the review, say "just add them".

Other things to ask:

- "What do I already have in Anki about BGP? What's missing?"
- "Which cards do I keep failing? Rewrite the worst ones."
- "Turn this diagram into image occlusion cards."

## Card types

| Type | Good for |
|---|---|
| `qa` | Facts, reasons and differences, with an optional hint and a "why" on the back |
| `type` | Exact strings that you type in, such as commands and port numbers |
| `reversed` | Terms and meanings, asked both ways |
| `cloze` | Facts in context, sequences and lists |
| `occlusion` | Parts of a diagram, which the AI can draw itself |

The [starter file](examples/starter.json) has one of each. The [skill](skill/anki-cards/SKILL.md#file-format) describes the format. To check a file, or make a deck by hand without the inbox:

```sh
python3 laptop/ankideck.py examples/starter.json
python3 laptop/anki_inbox.py build examples/starter.json starter.apkg
```

## If something's wrong

Run `python3 laptop/anki_inbox.py status` first. The log is `~/.anki-inbox/anki-inbox.log`.

| Problem | Fix |
|---|---|
| `Operation not permitted` | macOS is blocking the script. Allow **Anki Inbox** in **System Settings > Privacy & Security > Files & Folders**. If it isn't listed, open **Full Disk Access**, click **+**, press **Cmd+Shift+G** and add `~/.anki-inbox/Anki Inbox.app` |
| Files stay in the inbox | Your computer is asleep, Anki has a dialog or editor open, or AnkiConnect is missing |
| Cards are on your computer but not your phone | Click **Sync** in Anki to see why it failed, then sync your phone |
| Files land in `failed/` | Each has an `.error.md` beside it with the reason. Ask any chat to "fix my failed Anki cards". A file ending in `-rejected.json` holds only the bad cards; the rest were imported |
| "More than one Google Drive" | Run `setup --folder` with the path you want |

To update, run `git pull`, then `setup` again. To remove it, run `python3 laptop/anki_inbox.py uninstall`. Your cards stay.

## Good to know

- **The index is a plain-text copy of your cards in Google Drive.** Any AI that you connect to Drive can read it. Don't share the `Anki Inbox` folder: anyone who can add files to it can add cards to your Anki.
- **The index can be a little behind.** It's rewritten after each import, and every six hours while Anki is open.
- **If you edit a card in Anki and the AI later sends the same question, your edit is replaced.**
- **Any synced folder works,** such as Dropbox or iCloud Drive, if your AI can save files there: `setup --folder "/path/to/Anki Inbox"`.

### Windows and Linux

The script is written to work there but is untested, and only macOS gets the background job set up for you. Run `setup`, then schedule the command it prints to run every minute.

- **Windows:** `schtasks /Create /SC MINUTE /TN AnkiInbox /TR "<the command>"`
- **Linux:** add `* * * * * DISPLAY=:0 <the command>` to `crontab -e`. Google has no Drive app for Linux, so sync the folder with something like rclone.

## Why it's built this way

| Choice | Reason |
|---|---|
| A Drive folder instead of a public server | Any chat can reach it, nothing on your computer is exposed, and cards wait safely while it's asleep |
| Chats save JSON, not Anki decks | It's plain text, so a chat doesn't need to run code or upload binary files, and one script builds every card the same way |
| Fixed IDs for note types and notes | Cards from any chat merge cleanly, instead of creating duplicates or "Basic+" note types |
| A text index instead of a synced collection | Anki warns against [syncing its folder with another service](https://docs.ankiweb.net/manual/files.md), which can corrupt it |
| No Python packages | Nothing to install, and nothing to break when Python or Anki updates |

## Development

```sh
python3 -m pip install pytest anki
python3 -m pytest
```

The tests import decks into Anki's real engine and run the inbox against a fake AnkiConnect. Don't change the IDs or field lists in [`ankideck.py`](laptop/ankideck.py): existing cards depend on them.

[MIT licence](LICENSE)
