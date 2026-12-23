#!/usr/bin/env python3
"""leftovers: find, clean and tidy what old projects leave on a disk.

  leftovers.py scan [FOLDER ...]      report only, never changes anything
  leftovers.py clean [FOLDER ...]     list what is safe to delete (add --apply to delete it)
  leftovers.py organise [FILE ...]    list old scripts to file away (add --apply to move them)
  leftovers.py undo                   put the last organised batch back

Python 3.9 or later, Linux or macOS, nothing to install.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

VERSION = "1.1.0"
MB = 1024 * 1024
DAY = 86400
PARTIAL_SUFFIXES = (".tmp", ".part", ".partial", ".crdownload", ".download")
CACHES = (".cache/pip", ".npm/_cacache", ".cache/thumbnails", "Library/Caches/pip")
SCRIPT_SUFFIXES = {".sh", ".bash", ".zsh", ".py", ".pl", ".rb", ".command"}
ARCHIVE_SUFFIXES = {".tgz", ".gz", ".zip", ".xz", ".zst", ".bz2", ".tar"}
INSTALLER_SUFFIXES = {".deb", ".rpm", ".dmg", ".pkg", ".appimage"}
SETUP_WORDS = re.compile(r"setup|install|bootstrap|first-?boot", re.I)
BACKUP_WORDS = re.compile(r"backup|\.bak|\.old$|\.orig$", re.I)
MANIFEST = "manifest.json"


def size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def disk_bytes(st):
    """Space really used on disk (sparse files use less than their length)."""
    return st.st_blocks * 512


class Walk:
    """Walk a folder without following links or crossing onto another disk."""

    def __init__(self, deadline=None, exclude=()):
        self.deadline = deadline
        self.exclude = {os.path.realpath(os.path.expanduser(p)) for p in exclude}
        self.unreadable = []
        self.stopped = False

    def files(self, root):
        root = os.path.realpath(root)
        if root in self.exclude:
            return
        device = os.lstat(root).st_dev
        stack = [root]
        while stack:
            folder = stack.pop()
            if self.deadline and time.monotonic() > self.deadline:
                self.stopped = True
                return
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if entry.path in self.exclude or st.st_dev != device:
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            stack.append(entry.path)
                        elif stat.S_ISREG(st.st_mode):
                            yield entry.path, st
            except OSError:
                self.unreadable.append(folder)


# ---------------------------------------------------------------- finding

def finished_copy(path):
    """For 'film.mkv.part', return 'film.mkv' if that finished file is there."""
    for suffix in PARTIAL_SUFFIXES:
        if path.lower().endswith(suffix):
            return path[: -len(suffix)]
    return None


def is_stale_partial(path, st, min_age_days, now=None):
    """A partial download is stale when a finished file at least as big sits beside it."""
    done = finished_copy(path)
    if not done or st.st_size < MB:
        return False
    if (now or time.time()) - st.st_mtime < min_age_days * DAY:
        return False
    try:
        other = os.lstat(done)
    except OSError:
        return False
    return stat.S_ISREG(other.st_mode) and other.st_size >= st.st_size


def digest(path, full=False):
    h = hashlib.blake2b()
    with open(path, "rb") as f:
        if full:
            for block in iter(lambda: f.read(4 * MB), b""):
                h.update(block)
        else:
            length = os.fstat(f.fileno()).st_size
            for start in (0, max(0, length // 2), max(0, length - MB)):
                f.seek(start)
                h.update(f.read(MB))
    return h.hexdigest()


def duplicates(files, verify=False, deadline=None):
    """Group separate files that look the same. Hard links are one file, so they never count."""
    by_size = defaultdict(dict)
    for path, st in files:
        by_size[st.st_size].setdefault((st.st_dev, st.st_ino), path)
    groups, complete = [], True
    for length, inodes in sorted(by_size.items(), reverse=True):
        if len(inodes) < 2:
            continue
        same = defaultdict(list)
        for path in inodes.values():
            if deadline and time.monotonic() > deadline:
                return groups, False
            try:
                same[digest(path, verify)].append(path)
            except OSError:
                complete = False
        groups += [(length, sorted(p)) for p in same.values() if len(p) > 1]
    return groups, complete


def ollama_shared(home):
    """Models that share files: removing only one of them frees almost nothing."""
    places = [os.environ.get("OLLAMA_MODELS"), str(home / ".ollama/models"),
              "/usr/share/ollama/.ollama/models"]
    owners = defaultdict(set)
    for place in {p for p in places if p}:
        base = Path(place) / "manifests"
        for folder, _, names in os.walk(base):
            for name in names:
                path = Path(folder) / name
                try:
                    layers = json.loads(path.read_text())["layers"]
                    model = ":".join(path.relative_to(base).parts[-2:])
                    for layer in layers:
                        if layer["size"] > 100 * MB:
                            owners[(layer["digest"], layer["size"])].add(model)
                except (OSError, ValueError, KeyError, TypeError):
                    continue
    return [(n, sorted(m)) for (_, n), m in owners.items() if len(m) > 1]


def folder_size(path):
    return sum(disk_bytes(st) for _, st in Walk().files(path))


def in_use(path):
    """True if a program has it open, or if we cannot tell."""
    tool = shutil.which("lsof") or next(
        (p for p in ("/usr/sbin/lsof", "/usr/bin/lsof") if os.path.exists(p)), None)
    if not tool:
        return True
    args = [tool, "-t", "+D", path] if os.path.isdir(path) else [tool, "-t", "--", path]
    try:
        return bool(subprocess.run(args, capture_output=True, timeout=30).stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return True


# ---------------------------------------------------------------- scan

def cmd_scan(a):
    home = Path(a.home).resolve()
    deadline = time.monotonic() + a.max_seconds if a.max_seconds else None
    walk = Walk(deadline, a.exclude)
    for root in a.folders or [str(home)]:
        root = os.path.realpath(os.path.expanduser(root))
        if not os.path.isdir(root):
            print(f"Not a folder: {root}")
            continue
        usage = shutil.disk_usage(root)
        print(f"\n{root}: {size(usage.free)} free of {size(usage.total)}")
        seen, tops, linked, big, partial = set(), defaultdict(int), 0, [], []
        for path, st in walk.files(root):
            key = (st.st_dev, st.st_ino)
            if st.st_nlink > 1:
                if key in seen:
                    linked += disk_bytes(st)
                    continue
                seen.add(key)
            tops[os.path.relpath(path, root).split(os.sep)[0]] += disk_bytes(st)
            if st.st_size >= a.min_size * MB:
                big.append((path, st))
            if is_stale_partial(path, st, a.min_age):
                partial.append((path, st))
        print("  Biggest items")
        for name, n in sorted(tops.items(), key=lambda x: -x[1])[:10]:
            print(f"    {size(n):>9}  {name}")
        if partial:
            print("  Stale partial downloads (the finished file is there too)")
            for path, st in partial:
                print(f"    {size(disk_bytes(st)):>9}  {path}")
        groups, complete = duplicates(big, a.verify, deadline)
        walk.stopped |= not complete
        if groups:
            print("  Duplicates, " + ("every byte compared" if a.verify else
                  "likely: samples match, add --verify to compare every byte"))
            for length, paths in groups:
                print(f"    {size(length):>9}  each")
                for p in paths:
                    print(f"               {p}")
        if linked:
            print(f"  {size(linked)} appears more than once through hard links. It is the same data,"
                  "\n  so deleting one copy frees nothing.")
    caches = [(home / c) for c in CACHES if (home / c).is_dir() and not (home / c).is_symlink()]
    if caches:
        print("\nCaches that rebuild themselves")
        for c in caches:
            print(f"  {size(folder_size(c)):>9}  {c}")
    shared = ollama_shared(home)
    if shared:
        print("\nOllama models sharing one file (removing just one frees almost nothing)")
        for n, models in shared:
            print(f"  {size(n):>9}  {', '.join(models)}")
    if os.path.isdir("/var/cache/apt/archives"):
        print(f"\nPackage cache: {size(folder_size('/var/cache/apt'))}. Clear it with: sudo apt-get clean")
    if walk.unreadable:
        print(f"\nNot counted: {len(walk.unreadable)} folders you cannot read. They may be large:")
        for p in walk.unreadable[:8]:
            print(f"  {p}")
    if walk.stopped:
        print(f"\nINCOMPLETE: stopped after {a.max_seconds} s. Use --max-seconds 0 for a full scan.")
    return 0


# ---------------------------------------------------------------- clean

def cmd_clean(a):
    home = Path(a.home).resolve()
    walk, plan, seen = Walk(exclude=a.exclude), [], set()
    for root in a.folders or [str(home)]:
        root = os.path.expanduser(root)
        if not os.path.isdir(root):
            print(f"Not a folder: {root}")
            continue
        for path, st in walk.files(root):
            if path not in seen and is_stale_partial(path, st, a.min_age):
                seen.add(path)
                plan.append((path, st, disk_bytes(st), "partial download, finished file is there"))
    if not a.no_caches:
        for c in CACHES:
            path = str(home / c)
            # A cache reached through a link could point anywhere, so it is left alone.
            if os.path.isdir(path) and os.path.realpath(path) == path and path not in walk.exclude:
                plan.append((path, os.lstat(path), folder_size(path), "cache, rebuilds itself"))
    if not plan:
        print("Nothing to clean.")
        return 0
    for path, _, n, why in plan:
        print(f"{size(n):>9}  {path}\n           {why}")
    print(f"\nTotal: {size(sum(p[2] for p in plan))}")
    if not a.apply:
        print("Nothing was deleted. Add --apply to delete these.")
        return 0
    if not a.yes and not ask("Delete these permanently? Type yes: "):
        print("Nothing was deleted.")
        return 1
    freed = failed = 0
    for path, before, n, _ in plan:
        try:
            now = os.lstat(path)
            unchanged = (now.st_ino, now.st_dev) == (before.st_ino, before.st_dev)
            if not stat.S_ISDIR(now.st_mode):
                unchanged &= is_stale_partial(path, now, a.min_age)
            if not unchanged:
                raise OSError("it changed since the list was made")
            if in_use(path):
                raise OSError("it is in use, or lsof is missing so that cannot be checked")
            if stat.S_ISDIR(now.st_mode):
                shutil.rmtree(path)
            else:
                os.unlink(path)
            freed += n
            print(f"deleted  {path}")
        except OSError as e:
            failed += 1
            print(f"SKIPPED  {path}: {e}")
    print(f"\nFreed about {size(freed)}." + (f" {failed} skipped." if failed else ""))
    return 1 if failed else 0


def ask(question):
    try:
        return input(question).strip().lower() == "yes"
    except EOFError:
        return False


# ---------------------------------------------------------------- organise

def category(path):
    name, suffix = path.name, path.suffix.lower()
    if path.is_dir():
        return "folders"
    if path.stat().st_size == 0:
        return "empty"
    if BACKUP_WORDS.search(name):
        return "backups"
    if suffix in SCRIPT_SUFFIXES:
        return "setup" if SETUP_WORDS.search(name) else "scripts"
    if suffix == ".log":
        return "logs"
    if suffix in INSTALLER_SUFFIXES:
        return "installers"
    if suffix in ARCHIVE_SUFFIXES:
        return "archives"
    return "other"


def reference_texts(home):
    """Yield (place, text) for the files that commonly start scripts."""
    spots = [home / p for p in ("bin", ".local/bin", ".config/systemd", ".config/autostart",
             "Library/LaunchAgents", ".bashrc", ".bash_profile", ".profile", ".zshrc", ".zprofile")]
    spots += [Path(p) for p in ("/etc/systemd/system", "/etc/cron.d", "/etc/cron.daily",
              "/etc/crontab", "/usr/local/bin", "/usr/local/sbin", "/Library/LaunchDaemons")]
    for spot in spots:
        names = [spot] if spot.is_file() else (
            Path(folder) / n for folder, _, files in os.walk(spot) for n in files)
        for path in names:
            try:
                if path.is_file() and path.stat().st_size < MB:
                    data = path.read_bytes()
                    if b"\0" not in data:
                        yield str(path), data.decode("utf-8", "replace")
            except OSError:
                continue
    try:
        out = subprocess.run(["crontab", "-l"], capture_output=True, timeout=10).stdout
        yield "crontab", out.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired):
        pass


def used_by(path, texts):
    pattern = re.compile(r"(?<![\w.-])" + re.escape(path.name) + r"(?![\w-])")
    me = os.path.realpath(path)
    return [place for place, text in texts
            if not (os.path.realpath(place) + os.sep).startswith(me + os.sep) and pattern.search(text)]


def auto_pick(home, min_age_days):
    """Loose scripts, logs, backups and installers at the top of the home folder."""
    picked = []
    for path in sorted(home.iterdir()):
        if path.name.startswith(".") or path.is_symlink() or not path.is_file():
            continue
        if time.time() - path.stat().st_mtime < min_age_days * DAY:
            continue
        if category(path) != "other":
            picked.append(path)
    return picked


def first_comment(path):
    """The first useful comment line of a script, for the index."""
    if path.suffix.lower() not in SCRIPT_SUFFIXES or not path.is_file():
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for _, line in zip(range(12), f):
                text = line.strip().lstrip("#").strip()
                if line.startswith("#") and not line.startswith("#!") and len(text) > 8:
                    return text[:120].replace("|", "/")
    except OSError:
        pass
    return ""


def load_manifest(dest):
    path = dest / MANIFEST
    return json.loads(path.read_text()) if path.exists() else []


def save_manifest(dest, entries):
    temp = dest / (MANIFEST + ".new")
    temp.write_text(json.dumps(entries, indent=2) + "\n")
    os.replace(temp, dest / MANIFEST)
    lines = ["# Filed away by leftovers", "", "Put the last batch back with `leftovers.py undo`.", "",
             "| Now | Was | What it says it does |", "|---|---|---|"]
    for e in entries:
        now = Path(e["to"])
        if os.path.lexists(now):
            lines.append(f"| {now.relative_to(dest)} | {e['from']} | {first_comment(now)} |")
    (dest / "INDEX.md").write_text("\n".join(lines) + "\n")


def destination(a, home):
    dest = home / a.into
    if dest.is_symlink() or dest.resolve().parent != home:
        sys.exit("--into must be a plain folder name inside the home folder.")
    return dest


def cmd_organise(a):
    home = Path(a.home).resolve()
    dest = destination(a, home)
    chosen = [Path(os.path.abspath(os.path.expanduser(f))) for f in a.files]
    chosen = chosen or auto_pick(home, a.min_age)
    texts = list(reference_texts(home))
    plan, taken = [], set()
    for path in chosen:
        if path.is_symlink() or not path.exists():
            print(f"skip  {path}: missing, or a link")
            continue
        if path == home or path == dest or dest in path.parents or path in dest.parents:
            print(f"skip  {path}: cannot be filed there")
            continue
        users = used_by(path, texts)
        if users and not a.even_if_used:
            print(f"keep  {path}: mentioned in {', '.join(users[:3])}")
            continue
        folder, n = dest / category(path), 1
        target = folder / path.name
        while os.path.lexists(target) or target in taken:
            n += 1
            target = folder / f"{path.stem}-{n}{path.suffix}"
        taken.add(target)
        plan.append((path, target))
    if not plan:
        print("Nothing to organise.")
        return 0
    for path, target in plan:
        print(f"move  {path}\n   -> {target}")
    if not a.apply:
        print("\nNothing was moved. Add --apply to move these.")
        return 0
    dest.mkdir(exist_ok=True)
    entries, failed = load_manifest(dest), 0
    batch = max((e["batch"] for e in entries), default=0) + 1
    for path, target in plan:
        target.parent.mkdir(exist_ok=True)
        # Written down before the move, so an interruption can still be undone.
        entries.append({"batch": batch, "from": str(path), "to": str(target)})
        save_manifest(dest, entries)
        try:
            os.rename(path, target)
        except OSError as e:
            failed += 1
            entries.pop()
            print(f"SKIPPED  {path}: {e.strerror}")
    save_manifest(dest, entries)
    print(f"\nMoved {len(plan) - failed} items into {dest}. Undo with: leftovers.py undo")
    return 1 if failed else 0


def cmd_undo(a):
    dest = destination(a, Path(a.home).resolve())
    entries = load_manifest(dest)
    if not entries:
        print("Nothing to undo.")
        return 0
    batch, left = max(e["batch"] for e in entries), []
    for e in reversed(entries):
        if e["batch"] != batch:
            left.append(e)
        elif not os.path.lexists(e["to"]):
            print(f"gone     {e['to']}")
        elif os.path.lexists(e["from"]):
            print(f"SKIPPED  {e['from']}: something is already there")
            left.append(e)
        else:
            try:
                os.rename(e["to"], e["from"])
                print(f"restored {e['from']}")
            except OSError as err:
                print(f"SKIPPED  {e['from']}: {err.strerror}")
                left.append(e)
    save_manifest(dest, left[::-1])
    return 1 if any(e["batch"] == batch for e in left) else 0


# ---------------------------------------------------------------- command line

def build_parser():
    p = argparse.ArgumentParser(prog="leftovers.py", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=VERSION)
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, func, text, **kw):
        s = sub.add_parser(name, help=text, description=text, **kw)
        s.set_defaults(func=func)
        s.add_argument("--home", default=str(Path.home()), help="home folder to use")
        return s

    s = add("scan", cmd_scan, "Report what uses space. Changes nothing.")
    s.add_argument("folders", nargs="*", help="folders to scan (default: home)")
    s.add_argument("--exclude", action="append", default=[], metavar="PATH")
    s.add_argument("--min-size", type=int, default=50, metavar="MB", help="smallest duplicate to report")
    s.add_argument("--min-age", type=int, default=1, metavar="DAYS")
    s.add_argument("--max-seconds", type=int, default=60, help="stop after this long (0 = no limit)")
    s.add_argument("--verify", action="store_true", help="compare every byte of duplicates (slow)")

    s = add("clean", cmd_clean, "Delete stale partial downloads and caches.")
    s.add_argument("folders", nargs="*", help="folders to search (default: home)")
    s.add_argument("--exclude", action="append", default=[], metavar="PATH")
    s.add_argument("--min-age", type=int, default=1, metavar="DAYS")
    s.add_argument("--no-caches", action="store_true", help="only partial downloads")
    s.add_argument("--apply", action="store_true", help="really delete")
    s.add_argument("--yes", action="store_true", help="with --apply, do not ask")

    s = add("organise", cmd_organise, "File old scripts away in one folder.", aliases=["organize"])
    s.add_argument("files", nargs="*", help="files or folders (default: loose ones in home)")
    s.add_argument("--into", default="old-scripts", metavar="NAME")
    s.add_argument("--min-age", type=int, default=7, metavar="DAYS")
    s.add_argument("--even-if-used", action="store_true", help="move files other scripts mention")
    s.add_argument("--apply", action="store_true", help="really move")

    s = add("undo", cmd_undo, "Put the last organised batch back.")
    s.add_argument("--into", default="old-scripts", metavar="NAME")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.command != "scan" and os.geteuid() == 0:
        sys.exit("Run this as your normal user, not as root.")
    return a.func(a)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
