# appenzeller-automation

Workflow automation tools for the Appenzeller House RA (Residential
Assistant) team at Yonsei University. RA work involves a lot of repetitive
coordination: collecting sign-ups in Google Forms, setting up KakaoTalk
chatrooms for every program, posting to Career Yonsei, and so on. This repo
collects tools that take those chores over.

## What is here today

- `kakao_room.py`: makes a KakaoTalk group chatroom from a Google Sheet of
  (name, KakaoTalk ID). It adds everyone as friends, flags invalid IDs,
  creates the room, names it, and sends the initial message. New friends are
  renamed with a program code (`MATH Kim Minsu`) so they can be deleted
  after the program ends with `cleanup`. Full docs in
  the [KakaoTalk chatroom maker](#kakaotalk-chatroom-maker) section below.
  macOS only.

## Roadmap

- **Career Yonsei automation.** Automate our recurring posting and
  management tasks on the Career Yonsei website. Unlike KakaoTalk, this is a
  web page, so it can be driven over HTTP (HTML or JSON) instead of clicking
  a desktop UI. That should make it much simpler and more reliable than the
  KakaoTalk accessibility automation, which is why it comes second even
  though it is easier. Not started yet.
- **A proper program.** Today everything runs as terminal commands
  (`python3 kakao_room.py ...`). The plan is to grow this into a properly
  packaged program the RA team can use without touching a shell. The
  `pyproject.toml` is the first step: it makes the repo pip-installable and
  exposes a `kakao-room` command. A friendlier interface (a small app or web
  UI) can come after the Career Yonsei work.
- **More KakaoTalk features as needed**, for example inviting a sheet of
  people into an existing room instead of a new one.

## Install

Stdlib only, no dependencies. Either run the script directly with `python3`,
or install it as a command:

```
pip install -e .
kakao-room doctor
```

## Repo layout

- `kakao_room.py`: the KakaoTalk chatroom maker, one self-contained script.
- `pyproject.toml`: packaging metadata and the `kakao-room` entry point.
- `tests/`: unit tests for the parts that need no KakaoTalk
  (`python3 -m unittest discover -s tests`).
- `reports/`, `debug/` and `ledger.json`: generated at runtime, gitignored on
  purpose. They contain student names and KakaoTalk IDs, never commit them.

---

# KakaoTalk chatroom maker

Makes a KakaoTalk group chatroom from a Google Sheet of (name, KakaoTalk ID).

Given a sheet link, a room name, and an initial message, it:

1. reads the sheet and validates every ID (bad format, empty, phone number,
   open chat link, duplicates)
2. adds each valid ID as a friend through KakaoTalk's "Add friend by ID" dialog
3. flags IDs that do not resolve
4. creates a group chat with everyone that resolved and sets the room name
5. sends the initial message

It drives the KakaoTalk Mac app through macOS accessibility automation, the
same clicks you would do by hand. KakaoTalk has no public API for adding
friends or creating rooms, so this is the only automatable route.

## One-time setup

1. KakaoTalk must be running, logged in, unlocked, main window open.
2. Grant permissions to whatever runs the script (Terminal, iTerm, ...):
   - System Settings > Privacy & Security > Accessibility: enable it.
   - On first run, approve the "wants to control System Events" and
     "wants to control KakaoTalk" prompts (Privacy & Security > Automation
     if you missed them).
3. The sheet must be shared as "Anyone with the link: Viewer". Otherwise
   export it as CSV and use `--csv file.csv`.

## Usage, safest first

`kakao-room <command>` after `pip install -e .`, or
`python3 kakao_room.py <command>` straight from the repo:

```
# check permissions and setup
python3 kakao_room.py doctor

# parse the sheet only, no KakaoTalk interaction
python3 kakao_room.py check --sheet "<sheet url>"

# search one ID in the dialog, adds nobody, good first live test
python3 kakao_room.py lookup --id someid

# search every ID in the sheet, adds nobody, flags invalid ones
python3 kakao_room.py lookup --sheet "<sheet url>"

# re-check only the rows that ended as ui_lost in a previous report
python3 kakao_room.py lookup --retry-from reports/lookup_XXXX.csv

# the whole thing: add friends, create room, send message. It asks for the
# program code (3-4 letters), or pass --tag MATH
python3 kakao_room.py run --sheet "<sheet url>" --tag CDM \
    --room "CDM Major Info Session" \
    --message "This is the CDM major info session chatroom"

# after the program ends: delete the friends that program added
python3 kakao_room.py cleanup --tag CDM --dry-run   # just list them
python3 kakao_room.py cleanup --tag CDM             # type the code to confirm
```

Other commands:

```
# add friends only
python3 kakao_room.py add --sheet "<sheet url>"

# create the room later from a saved add/run report
python3 kakao_room.py create --from-report reports/add_XXXX.csv \
    --room "..." --message "..."

# calibration helpers
python3 kakao_room.py inspect menus
python3 kakao_room.py inspect dump --win 0 --depth 12
```

Useful flags: `--limit N` and `--offset N` to batch, `--delay S` between IDs
(default 3s), `--debug` to save UI dumps on failures, `--yes` to skip the
confirmation prompt.

## Program codes and deleting friends afterwards

`add` and `run` ask for a 3-4 letter program code (`MATH`, `GARD`, ...). Every
person who is **newly** added gets their KakaoTalk name changed to
`<CODE> <their name>` (KakaoTalk limits names to 20 characters, longer ones are
cut). Anyone who was already your friend is never renamed and never recorded,
so `cleanup` can never touch them. Each new friend is also saved to
`ledger.json` the moment they are added.

`cleanup --tag CODE` deletes only people that are in the ledger, were
successfully renamed, and whose name still matches exactly one friend in your
list. You must type the code to confirm. Anything doubtful is skipped and
reported, never guessed: a person whose rename failed, a name shared by two
friends, a friend you already deleted or renamed yourself. Delete those by hand.

A rename is only done when exactly one friend has that exact name, and it is
checked in the friends list afterwards. If the rename fails, that person is
flagged `tag_failed`, left out of the room, and listed for you to invite by
hand.

## How invalid IDs are flagged

Two layers, both end up in the report CSV under `reports/` and in the
FLAGGED section printed at the end:

- Parse time (`check`): empty cell, wrong format (IDs are 4-20 chars of
  a-z 0-9 . _ -), phone numbers, open chat links, duplicates.
- Live search (`lookup`, `add`, `run`): `not_found` means KakaoTalk's ID
  search returned nothing. That is either a wrong ID or a person who turned
  off "allow friend requests by ID", KakaoTalk does not distinguish the two.
  Follow up with those people manually.

Exit code is 2 when anything is flagged.

## Notes and limits

- Verified live against KakaoTalk 26.7.0 (English UI): the add-by-ID flow,
  the room picker selection with counter verification, and single-ID
  lookups. Every step stops with an error instead of guessing, and with
  --debug it saves the UI state it saw to debug/.
- Korean and English UI strings are both in the `KW` table at the top of
  `kakao_room.py`. If a flow cannot find a control, run `inspect menus` or
  `inspect dump` and add the exact string to the matching KW entry.
- Transient UI errors (stale paths, a popover that did not open) are retried
  once per ID, and the loop reopens the main window if it gets hidden
  (KakaoTalk hides it on Esc). After 3 consecutive failures the run stops
  early, rerun those rows with `--retry-from` on the written report.
  `add --retry-from` re-runs ui_lost and add_failed rows.
- Pace: roughly 10-15s per person when adding friends. Do not lower
  `--delay` much. Adding many friends rapidly can trigger a temporary
  restriction from Kakao; the script stops itself if it sees a restriction
  warning and you can resume later with `--offset`.
- People are selected in the room picker by the profile nickname captured
  during the add step, not by the sheet name. A row is clicked only when it
  is the unique row whose name equals that nickname exactly. Partial matches
  (searching 채린 also lists 박채린) and exact namesakes are skipped and
  flagged as ambiguous_name for manual invite, so a wrong person can never
  be selected. Selection failures are flagged, not guessed.
- Regular group chat names in KakaoTalk can display per user, participants
  may see a member-name list until they rename it on their side. If you need
  one shared, guaranteed title, an Open Chat room with an invite link is the
  more standard tool for info sessions.
- The Edit Info and delete dialogs cannot be read by the accessibility API, so
  they are found as screen windows and OK is clicked by position, and the name
  is pasted through the clipboard (typing Korean key by key produces gibberish;
  your clipboard is restored). Before each such step the app checks the dialog
  has the expected size and KakaoTalk is in front, otherwise it stops.
- Do not use the machine while `add`, `create`, `run`, or `cleanup` is driving
  the UI.
- Reports contain names and IDs, keep them local.
