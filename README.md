# leftovers

Finds, cleans and tidies what old projects leave on a disk: stale partial downloads, caches, duplicate files and forgotten scripts.

It works as a skill for AI agents such as Claude Code, or as a plain command. It needs Python 3.9 or later on Linux or macOS, and there is nothing else to install.

## Add it to your AI agent

This repository is the skill. Clone it into your agent's skills folder. For Claude Code:

```bash
git clone https://github.com/tvbebroke/leftovers.git ~/.claude/skills/leftovers
```

Other agents that read `SKILL.md` files work the same way with their own skills folder. Then ask in your own words, for example "what is filling up this disk?" or "tidy the old scripts in my home folder".

[SKILL.md](SKILL.md) tells the agent to measure first, show you a list, and delete only what you approve. These are instructions, not a lock, so keep your agent's own permission prompts on.

## Or use it without an agent

```bash
curl -fLO https://raw.githubusercontent.com/tvbebroke/leftovers/v1.1.0/leftovers.py
python3 leftovers.py scan
```

## Commands

| Command | What it does |
|---|---|
| `python3 leftovers.py scan [FOLDER ...]` | Shows what uses the space. Changes nothing. |
| `python3 leftovers.py clean [FOLDER ...]` | Lists stale partial downloads and caches. Add `--apply` to delete them. |
| `python3 leftovers.py organise [FILE ...]` | Lists old scripts, logs, backups and installers lying in your home folder. Add `--apply` to move them into `~/old-scripts`, sorted, with an index. |
| `python3 leftovers.py undo` | Puts the last organised batch back. |

Every command defaults to your home folder. Run any command with `--help` for its options.

`scan` also points out space that only looks reclaimable:

- **Hard links:** two names for the same data. Deleting one frees nothing.
- **Ollama models that share a file:** removing just one frees almost nothing.
- **Folders you cannot read:** they are listed, because they can hide a lot of data.

A scan stops after 60 seconds and says so. Use `--max-seconds 0` for a full one.

## What it will and won't do

- `clean` and `organise` only show a list until you add `--apply`. `clean` then asks you to type `yes`.
- **Deleting with `clean` is permanent.** `undo` only covers `organise`.
- A partial download is deleted only if the finished file is beside it, is at least as big, and the partial has not changed for a day. It does not check that the finished file works.
- The caches it clears are pip, npm and thumbnails. Skip them with `--no-caches`.
- Duplicates are only reported, never deleted.
- `organise` leaves a script where it is if your startup files, services, cron jobs or `bin` folders mention its name. It cannot know about every program, so read the list first.
- It never follows links and never crosses onto another disk.
- `clean` and `organise` refuse to run as root. Without root, it cannot see files that another user's programs have open.

## Tests

```bash
python3 -m unittest discover -s tests
```

## License

MIT
