import contextlib
import io
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import leftovers as lo  # noqa: E402

OLD = time.time() - 30 * lo.DAY


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve() / "home"
        self.home.mkdir()

    def make(self, name, data=b"x", old=True):
        p = self.home / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        if old:
            os.utime(p, (OLD, OLD))
        return p

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("os.geteuid", return_value=1000):
            code = lo.main([args[0], "--home", str(self.home), *map(str, args[1:])])
        return code, out.getvalue()


class Clean(Base):
    def pair(self, partial=2 * lo.MB, done=3 * lo.MB, old=True):
        if done:
            self.make("m.bin", b"a" * done)
        return self.make("m.bin.tmp", b"a" * partial, old)

    def test_dry_run_deletes_nothing(self):
        p = self.pair()
        _, out = self.run_cli("clean", self.home)
        self.assertIn(str(p), out)
        self.assertTrue(p.exists())

    def test_apply_deletes_partial_and_keeps_finished(self):
        p = self.pair()
        with mock.patch.object(lo, "in_use", return_value=False):
            code, _ = self.run_cli("clean", self.home, "--apply", "--yes")
        self.assertEqual(code, 0)
        self.assertFalse(p.exists())
        self.assertTrue((self.home / "m.bin").exists())

    def test_answering_no_deletes_nothing(self):
        p = self.pair()
        with mock.patch("builtins.input", return_value="n"):
            self.run_cli("clean", self.home, "--apply")
        self.assertTrue(p.exists())

    def test_kept_when_only_copy_smaller_sibling_or_recent(self):
        for kw in ({"done": 0}, {"done": lo.MB}, {"old": False}):
            with self.subTest(kw):
                p = self.pair(**kw)
                self.assertFalse(lo.is_stale_partial(str(p), p.stat(), 1))
                for f in self.home.iterdir():
                    f.unlink()

    def test_file_in_use_is_kept(self):
        p = self.pair()
        with mock.patch.object(lo, "in_use", return_value=True):
            code, out = self.run_cli("clean", self.home, "--apply", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("SKIPPED", out)
        self.assertTrue(p.exists())

    def test_real_open_file_is_detected(self):
        p = self.pair()
        with open(p):
            self.assertTrue(lo.in_use(str(p)))

    def test_linked_cache_is_left_alone(self):
        keep = self.make("photos/one.jpg")
        (self.home / ".cache").mkdir()
        (self.home / ".cache/pip").symlink_to(self.home / "photos")
        with mock.patch.object(lo, "in_use", return_value=False):
            self.run_cli("clean", self.home, "--apply", "--yes")
        self.assertTrue(keep.exists())

    def test_exclude(self):
        p = self.pair()
        _, out = self.run_cli("clean", self.home, "--exclude", self.home)
        self.assertNotIn(str(p), out)


class Scan(Base):
    def test_hard_link_is_not_a_duplicate_but_a_copy_is(self):
        a = self.make("a", b"z" * 1000)
        os.link(a, self.home / "b")
        c = self.make("c", b"z" * 1000)
        files = [(str(self.home / n), (self.home / n).stat()) for n in "abc"]
        self.assertEqual(lo.duplicates(files[:2])[0], [])
        groups, complete = lo.duplicates(files, verify=True)
        self.assertTrue(complete)
        self.assertEqual(len(groups), 1)
        self.assertIn(str(c), groups[0][1])

    def test_verify_catches_what_samples_miss(self):
        data = bytearray(8 * lo.MB)
        self.make("a", bytes(data))
        data[2 * lo.MB] = 1
        self.make("b", bytes(data))
        files = [(str(self.home / n), (self.home / n).stat()) for n in "ab"]
        self.assertEqual(len(lo.duplicates(files)[0]), 1)
        self.assertEqual(lo.duplicates(files, verify=True)[0], [])

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_reports_unreadable_folders(self):
        d = self.home / "private"
        d.mkdir(mode=0o000)
        self.addCleanup(d.chmod, 0o700)
        self.assertIn("Not counted: 1", self.run_cli("scan", self.home)[1])


class Organise(Base):
    def test_moves_sorts_indexes_and_undoes(self):
        s = self.make("rgb-setup.sh", b"#!/bin/sh\n# Turns the lights off at night\n")
        e = self.make("nul", b"")
        self.assertIn("Nothing was moved", self.run_cli("organise")[1])
        self.assertTrue(s.exists())
        self.assertEqual(self.run_cli("organise", "--apply")[0], 0)
        dest = self.home / "old-scripts"
        self.assertTrue((dest / "setup/rgb-setup.sh").exists())
        self.assertTrue((dest / "empty/nul").exists())
        self.assertIn("Turns the lights off", (dest / "INDEX.md").read_text())
        self.assertEqual(self.run_cli("undo")[0], 0)
        self.assertTrue(s.exists() and e.exists())

    def test_script_in_use_is_kept(self):
        s = self.make("nightly.sh")
        self.make("bin/start", b"sh ~/nightly.sh\n")
        self.assertIn("keep", self.run_cli("organise", s, "--apply")[1])
        self.assertTrue(s.exists())

    def test_never_overwrites(self):
        for n in range(2):
            s = self.make("zz-tool.sh", str(n).encode())
            self.run_cli("organise", s, "--apply")
        folder = self.home / "old-scripts/scripts"
        self.assertEqual((folder / "zz-tool.sh").read_bytes(), b"0")
        self.assertEqual((folder / "zz-tool-2.sh").read_bytes(), b"1")
        self.make("zz-tool.sh", b"new")
        self.assertEqual(self.run_cli("undo")[0], 1)
        self.assertEqual((self.home / "zz-tool.sh").read_bytes(), b"new")

    def test_auto_ignores_recent_hidden_and_ordinary_files(self):
        self.make("zz-new.sh", old=False)
        self.make(".zz-hidden.sh")
        self.make("letter.odt")
        self.assertIn("Nothing to organise", self.run_cli("organise", "--apply")[1])

    def test_into_must_stay_inside_home(self):
        self.make("zz.sh")
        for bad in ("../out", "/tmp/out"):
            with self.assertRaises(SystemExit):
                self.run_cli("organise", "--apply", "--into", bad)

    def test_refuses_root(self):
        with mock.patch("os.geteuid", return_value=0), self.assertRaises(SystemExit):
            lo.main(["organise"])


class Skill(unittest.TestCase):
    """SKILL.md must load in agents, and every command it shows must exist."""

    def setUp(self):
        self.text = (Path(lo.__file__).resolve().parent / "SKILL.md").read_text()

    def test_frontmatter(self):
        head = self.text.split("---\n")[1]
        fields = dict(line.split(": ", 1) for line in head.strip().splitlines())
        self.assertEqual(fields["name"], "leftovers")
        self.assertLessEqual(len(fields["description"]), 1024)
        # A colon and space inside a plain YAML value would break the file.
        for value in fields.values():
            self.assertNotIn(": ", value)

    def test_commands_parse(self):
        commands = re.findall(r"python3 TOOL ([^`\n]+)", self.text)
        self.assertGreaterEqual(len(commands), 6)
        for c in commands:
            with self.subTest(c):
                lo.build_parser().parse_args(re.sub(r"\[(\w+) \.\.\.\]", "x", c).split())


if __name__ == "__main__":
    unittest.main()
