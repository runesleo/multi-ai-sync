import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ai_sync_audit as a  # noqa: E402


def touch(path: Path, age_hours: float, now: float, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    t = now - age_hours * 3600
    os.utime(path, (t, t))


def iso(now: float, hours_ago: float) -> str:
    return (datetime.fromtimestamp(now, timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def git(repo: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    base = {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        **os.environ,
    }
    if env:
        base.update(env)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, env=base,
    )


def init_temp_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    return path


def commit_at(repo: Path, message: str, when: float, branch: str | None = None) -> None:
    if branch:
        has_head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"],
            capture_output=True,
        ).returncode == 0
        if has_head:
            git(repo, "checkout", "-B", branch)
        else:
            git(repo, "checkout", "--orphan", branch)
    (repo / "receipt.txt").write_text(message + "\n")
    git(repo, "add", "receipt.txt")
    stamp = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S +0000")
    git(repo, "commit", "-m", message, env={
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
    })


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.now = time.time()

    def tearDown(self):
        self.tmp.cleanup()

    def audit(self, *agents, **top):
        return a.audit({"agents": list(agents), **top}, now=self.now)

    def test_ok_stale_missing_and_skipped(self):
        touch(self.d / "chat/a.txt", 1, self.now)
        touch(self.d / "out/p1/latest.json", 50, self.now)
        r = self.audit({"name": "bot", "chat": str(self.d / "chat/*.txt"),
                        "results": str(self.d / "out/*/latest.json"), "memory": str(self.d / "mem/bot.md")},
                       {"name": "chat-only", "chat": str(self.d / "chat/*.txt")}, max_age_hours=36)
        bot, chat_only = r["agents"]
        self.assertEqual([bot[l]["status"] for l in a.LAYERS], [a.OK, a.STALE, a.MISSING])
        self.assertEqual(bot["gaps"], ["results", "memory"])
        self.assertEqual((chat_only["results"]["status"], chat_only["gaps"]), (a.SKIPPED, []))
        self.assertFalse(r["ok"])

    def test_every_mode_reports_each_stale_file(self):
        for i in range(13):
            touch(self.d / f"out/p{i}/latest.json", 1 if i < 2 else 50, self.now)
        pattern = str(self.d / "out/*/latest.json")
        newest = self.audit({"name": "t", "results": pattern})["agents"][0]["results"]
        self.assertEqual(newest["status"], a.OK)  # newest mode hides the 11 stale ones — by design
        every = self.audit({"name": "t", "results": pattern, "results_mode": "every"})["agents"][0]
        self.assertEqual(every["results"]["status"], a.STALE)
        self.assertEqual(len(every["results"]["patterns"][0]["stale"]), 11)
        self.assertIn("11/13 file(s) older than", "\n".join(a.gap_lines(every)))

    def test_list_of_patterns_flags_one_missing(self):
        touch(self.d / "p1/latest.json", 1, self.now)
        r = self.audit({"name": "t", "results": [str(self.d / "p1/latest.json"), str(self.d / "p2/latest.json")]})
        self.assertEqual(r["agents"][0]["results"]["status"], a.MISSING)

    def test_content_timestamp_beats_fresh_mtime(self):
        p = self.d / "latest.json"
        p.write_text(json.dumps({"observed_at": "2020-01-01T00:00:00Z"}))  # just copied: mtime is now
        row = self.audit({"name": "x", "results": str(p), "results_time_field": "observed_at"})["agents"][0]
        self.assertEqual((row["results"]["status"], row["results"]["patterns"][0]["time_source"]), (a.STALE, "content"))

    def test_unusable_content_timestamp_is_a_gap_not_mtime(self):
        p = self.d / "latest.json"
        for body in ["not json", "[1, 2]", json.dumps({"other": 1}), json.dumps({"observed_at": "soon"}),
                     json.dumps({"observed_at": iso(self.now, -48)})]:  # last one: two days in the future
            p.write_text(body)
            row = self.audit({"name": "x", "results": str(p), "results_time_field": "observed_at"})["agents"][0]
            self.assertEqual(row["results"]["status"], a.UNREADABLE, body)

    def test_jsonl_content_timestamp_uses_newest_line(self):
        p = self.d / "session.jsonl"
        # Fresh mtime, but content says the latest event is 50h old.
        lines = [
            json.dumps({"observed_at": iso(self.now, 80), "role": "user"}),
            "",  # blank lines ignored
            "not-json",
            json.dumps({"observed_at": iso(self.now, 50), "role": "assistant"}),
            json.dumps({"other": 1}),
        ]
        p.write_text("\n".join(lines) + "\n")
        row = self.audit({"name": "x", "chat": str(p), "chat_time_field": "observed_at",
                          "max_age_hours": 36})["agents"][0]
        self.assertEqual((row["chat"]["status"], row["chat"]["patterns"][0]["time_source"]),
                         (a.STALE, "content"))
        self.assertAlmostEqual(row["chat"]["newest_age_hours"], 50.0, delta=0.2)

    def test_jsonl_without_usable_timestamp_is_unreadable(self):
        p = self.d / "session.jsonl"
        p.write_text(json.dumps({"msg": "hi"}) + "\n" + json.dumps([1, 2]) + "\n")
        row = self.audit({"name": "x", "chat": str(p), "chat_time_field": "observed_at"})["agents"][0]
        self.assertEqual(row["chat"]["status"], a.UNREADABLE)

    def test_markdown_front_matter_content_timestamp(self):
        p = self.d / "memory.md"
        p.write_text("---\n"
                     "title: tracker\n"
                     f'observed_at: "{iso(self.now, 50)}"\n'
                     "---\n"
                     "# Memory\nbody\n")
        row = self.audit({"name": "x", "memory": str(p), "memory_time_field": "observed_at",
                          "max_age_hours": 36})["agents"][0]
        self.assertEqual((row["memory"]["status"], row["memory"]["patterns"][0]["time_source"]),
                         (a.STALE, "content"))
        self.assertAlmostEqual(row["memory"]["newest_age_hours"], 50.0, delta=0.2)

    def test_markdown_front_matter_unusable_is_a_gap(self):
        cases = [
            "# no front matter\n",
            "---\ntitle: only\n---\nbody\n",
            "---\nobserved_at: soon\n---\n",
            "---\nobserved_at: 2020-01-01T00:00:00Z\n",  # unclosed
        ]
        p = self.d / "memory.md"
        for body in cases:
            p.write_text(body)
            row = self.audit({"name": "x", "memory": str(p), "memory_time_field": "observed_at"})["agents"][0]
            self.assertEqual(row["memory"]["status"], a.UNREADABLE, body)

    def test_parse_time_formats(self):
        base = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()
        for s in ["2026-01-02T03:04:05Z", "2026-01-02T03:04:05z", "2026-01-02T03:04:05+0000",
                  "2026-01-02T11:04:05+08:00", "2026-01-02T03:04:05.123456789Z", "2026-01-02 03:04:05",
                  "2026-01-02T03:04:05"]:  # no offset → UTC, not local time
            self.assertAlmostEqual(a.parse_time(s), base, delta=1, msg=s)
        for n in [base, base * 1e3, base * 1e6, base * 1e9]:
            self.assertAlmostEqual(a.parse_time(n), base, delta=1)
        for bad in [None, True, "", "yesterday", -5]:
            self.assertIsNone(a.parse_time(bad))

    def test_age_at_limit_is_ok(self):
        touch(self.d / "m.md", 26, self.now)
        self.assertTrue(self.audit({"name": "x", "memory": str(self.d / "m.md"), "max_age_hours": 26})["ok"])

    def test_recursive_glob_includes_top_level(self):
        touch(self.d / "o/top.md", 1, self.now)
        touch(self.d / "o/deep/er/r.md", 1, self.now)
        r = self.audit({"name": "x", "results": str(self.d / "o/**/*.md")})
        self.assertEqual(r["agents"][0]["results"]["files"], 2)

    def test_bad_configs(self):
        p = str(self.d / "x")
        for cfg in [[], {"agents": []}, {"agents": None}, {"agents": [{"chat": p}]},
                    {"agents": [{"name": "x"}]}, {"agents": [{"name": "x", "chat": None}]},
                    {"agents": [{"name": "x", "chat": ["a", 3]}]}, {"max_age_hours": None, "agents": [{"name": "x", "chat": p}]},
                    {"agents": [{"name": "x", "chat": p, "chat_mode": "all"}]}]:
            with self.assertRaises(a.ConfigError, msg=cfg):
                a.audit(cfg, now=self.now)

    def test_cli_exit_codes_and_json_stdout(self):
        touch(self.d / "m.md", 1, self.now)
        cfg = self.d / "c.json"

        def run(obj=None, *args):
            if obj is not None:
                cfg.write_text(obj if isinstance(obj, str) else json.dumps(obj))
            return subprocess.run([sys.executable, str(ROOT / "ai_sync_audit.py"), "--config", str(cfg), *args],
                                  capture_output=True, text=True)

        p = run({"agents": [{"name": "x", "memory": str(self.d / "m.md")}]}, "--json")
        self.assertEqual(p.returncode, 0)
        self.assertTrue(json.loads(p.stdout)["ok"])
        p = run({"agents": [{"name": "x", "memory": str(self.d / "nope.md")}]})
        self.assertEqual(p.returncode, 1)
        self.assertIn("x / memory: MISSING", p.stdout)
        self.assertEqual(run("[]").returncode, 2)
        self.assertEqual(run("{bad json").returncode, 2)
        p = run({"agents": [{"name": "x", "chat": None}]})
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("Traceback", p.stderr)
        cfg.unlink()
        self.assertEqual(run().returncode, 2)

    def test_init_does_not_overwrite(self):
        cfg = self.d / "ai-sync.json"
        with open(os.devnull, "w") as null:
            old, sys.stdout = sys.stdout, null
            try:
                self.assertEqual(a.main(["--init", "--config", str(cfg)]), 0)
            finally:
                sys.stdout = old
        self.assertTrue(json.loads(cfg.read_text())["agents"])
        self.assertEqual(a.main(["--init", "--config", str(cfg)]), 2)

    def test_git_commit_time_ok_stale_and_missing(self):
        repo = init_temp_repo(self.d / "repo")
        fresh = self.now - 2 * 3600
        stale = self.now - 50 * 3600
        commit_at(repo, "fresh work", fresh, branch="agent/fresh")
        commit_at(repo, "old work", stale, branch="agent/stale")
        # Touch a loose ref file to a "fresh" mtime — audit must ignore it.
        ref_path = repo / ".git" / "refs" / "heads" / "agent" / "stale"
        os.utime(ref_path, (self.now, self.now))

        row = self.audit({
            "name": "git-bot",
            "results": ["agent/fresh", "agent/stale", "agent/missing"],
            "results_git_dir": str(repo),
            "results_mode": "every",
            "max_age_hours": 36,
        })["agents"][0]
        results = row["results"]
        self.assertEqual(results["status"], a.MISSING)  # one missing ref is a gap
        by_ref = {p["pattern"]: p for p in results["patterns"]}
        self.assertEqual(by_ref["agent/fresh"]["status"], a.OK)
        self.assertEqual(by_ref["agent/fresh"]["time_source"], "commit")
        self.assertEqual(by_ref["agent/stale"]["status"], a.STALE)
        self.assertEqual(by_ref["agent/stale"]["time_source"], "commit")
        self.assertAlmostEqual(by_ref["agent/stale"]["newest_age_hours"], 50.0, delta=0.2)
        self.assertEqual(by_ref["agent/missing"]["status"], a.MISSING)

        fresh_only = self.audit({
            "name": "git-bot",
            "results": "agent/fresh",
            "results_git_dir": str(repo),
            "max_age_hours": 36,
        })["agents"][0]["results"]
        self.assertEqual(fresh_only["status"], a.OK)
        self.assertEqual(fresh_only["patterns"][0]["time_source"], "commit")
        # A list of refs is like a list of exact paths: each is checked; one STALE
        # ref makes the layer STALE even in default newest mode.
        both = self.audit({
            "name": "git-bot",
            "results": ["agent/fresh", "agent/stale"],
            "results_git_dir": str(repo),
            "max_age_hours": 36,
        })["agents"][0]["results"]
        self.assertEqual(both["status"], a.STALE)

    def test_git_commit_time_not_ref_mtime(self):
        repo = init_temp_repo(self.d / "repo2")
        commit_at(repo, "old", self.now - 80 * 3600, branch="agent/old")
        ref_path = repo / ".git" / "refs" / "heads" / "agent" / "old"
        os.utime(ref_path, (self.now, self.now))  # looks brand new as a file
        row = self.audit({
            "name": "git-bot",
            "results": "agent/old",
            "results_git_dir": str(repo),
            "max_age_hours": 36,
        })["agents"][0]
        self.assertEqual(row["results"]["status"], a.STALE)
        self.assertEqual(row["results"]["patterns"][0]["time_source"], "commit")

    def test_git_dir_rejects_time_field_and_bad_dir(self):
        with self.assertRaises(a.ConfigError):
            self.audit({"name": "x", "results": "main", "results_git_dir": str(self.d),
                        "results_time_field": "observed_at"})
        with self.assertRaises(a.ConfigError):
            self.audit({"name": "x", "results": "main", "results_git_dir": ""})
        row = self.audit({
            "name": "x",
            "results": "main",
            "results_git_dir": str(self.d / "not-a-repo"),
        })["agents"][0]
        self.assertEqual(row["results"]["status"], a.UNREADABLE)

    def test_commit_time_helper_reads_authored_epoch(self):
        repo = init_temp_repo(self.d / "repo3")
        when = self.now - 12 * 3600
        commit_at(repo, "mid", when, branch="agent/mid")
        got = a.commit_time(str(repo), "agent/mid")
        self.assertIsNotNone(got)
        self.assertAlmostEqual(got, when, delta=2)
        self.assertIsNone(a.commit_time(str(repo), "no/such/ref"))


if __name__ == "__main__":
    unittest.main()
