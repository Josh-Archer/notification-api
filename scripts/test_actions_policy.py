#!/usr/bin/env python3
"""Tests for scripts/actions_policy.py (offline; `gh` is faked)."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import actions_policy as ap  # noqa: E402

REPO_FILE = HERE.parent / ".github" / "actions-policies.json"
JOSH, BOT = 5824152, 342792179
REPO = "Josh-Archer/notification-api"

# Live state observed on 2026-12-11: one policy, all workflows, owner only.
BROKEN_LIVE = {
    18380: {
        "id": 18380,
        "name": "Owner-only Actions execution",
        "source_type": "Repository",
        "enforcement": "active",
        "conditions": {"workflow_path": {"include": ["~ALL"], "exclude": []}},
        "rules": [{"type": "restrict_actions_actors",
                   "parameters": {"allowed_actors": [{"id": JOSH, "type": "User"}]}}],
    }
}

FAKE_GH = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys
    state_path = os.environ["FAKE_GH_STATE"]
    state = json.load(open(state_path))
    args = sys.argv[1:]
    method, path = "GET", args[-1]
    if "-X" in args:
        method = args[args.index("-X") + 1]
    body = json.loads(sys.stdin.read()) if method != "GET" else None
    state["calls"].append([method, path, body])
    pols = state["policies"]
    base = "repos/%s/actions/policies" % state["repo"]
    def out(x):
        json.dump(state, open(state_path, "w")); print(json.dumps(x)); sys.exit(0)
    if state.get("fail"):
        json.dump(state, open(state_path, "w")); print("HTTP 500", file=sys.stderr); sys.exit(1)
    if method == "GET" and path.startswith(base + "?"):
        out({"total_count": len(pols), "policies": [
            {"id": p["id"], "name": p["name"], "source_type": p["source_type"]} for p in pols.values()]})
    if method == "GET" and path.startswith(base + "/"):
        out(pols[path.rsplit("/", 1)[1]])
    if method == "POST" and path == base:
        new_id = str(max([int(k) for k in pols] + [0]) + 1)
        pols[new_id] = dict(body, id=int(new_id), source_type="Repository")
        out(pols[new_id])
    if method == "PUT" and path.startswith(base + "/"):
        pid = path.rsplit("/", 1)[1]
        pols[pid].update(body)
        out(pols[pid])
    print("unexpected call %s %s" % (method, path), file=sys.stderr); sys.exit(1)
    """
)


class FakeGh:
    def __init__(self, policies, fail=False):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.state = d / "state.json"
        self.state.write_text(json.dumps({
            "repo": REPO, "calls": [], "fail": fail,
            "policies": {str(k): v for k, v in policies.items()},
        }))
        gh = d / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        self.env = {"GH_BIN": str(gh), "FAKE_GH_STATE": str(self.state)}

    def __enter__(self):
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        return self

    def __exit__(self, *exc):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.dir.cleanup()

    def data(self):
        return json.loads(self.state.read_text())


def run(*argv):
    return ap.main(["--repo", REPO, *argv])


class SemanticsTest(unittest.TestCase):
    def setUp(self):
        self.desired = ap.load_desired(REPO_FILE)

    def test_committed_file_lints_clean(self):
        self.assertEqual(ap.lint(self.desired, ap.workflow_files()), [])

    def test_bot_allowed_on_ci_only(self):
        pols = self.desired["policies"]
        self.assertTrue(ap.verdict(pols, ".github/workflows/ci.yml", BOT)[0])
        self.assertFalse(ap.verdict(pols, ".github/workflows/docker-publish.yml", BOT)[0])
        self.assertTrue(ap.verdict(pols, ".github/workflows/docker-publish.yml", JOSH)[0])
        # A workflow added later falls under the owner-only policy by default.
        self.assertFalse(ap.verdict(pols, ".github/workflows/new.yml", BOT)[0])

    def test_broken_live_state_blocks_bot_on_ci(self):
        live = [ap.normalize_live(p) for p in BROKEN_LIVE.values()]
        ok, blocking = ap.verdict(live, ".github/workflows/ci.yml", BOT)
        self.assertFalse(ok)
        self.assertEqual([p["name"] for p in blocking], ["Owner-only Actions execution"])

    def test_layering_requires_every_applicable_policy(self):
        a = {"name": "a", "enforcement": "active", "workflow_path": (("~ALL",), ()),
             "rules": [{"type": "restrict_actions_actors", "allowed_actors": [{"id": JOSH, "type": "User"}]}]}
        b = dict(a, name="b", rules=[{"type": "restrict_actions_actors", "allowed_actors": [
            {"id": JOSH, "type": "User"}, {"id": BOT, "type": "User"}]}])
        self.assertFalse(ap.verdict([a, b], ".github/workflows/ci.yml", BOT)[0])
        self.assertTrue(ap.verdict([dict(a, enforcement="disabled"), b], ".github/workflows/ci.yml", BOT)[0])
        self.assertTrue(ap.verdict([dict(a, enforcement="evaluate"), b], ".github/workflows/ci.yml", BOT)[0])

    def test_missing_condition_and_empty_include_mean_all(self):
        self.assertEqual(ap._norm_path(None), (("~ALL",), ()))
        self.assertEqual(ap._norm_path({"include": [], "exclude": ["x"]}), (("~ALL",), ("x",)))

    def test_glob_patterns(self):
        p = {"name": "g", "enforcement": "active",
             "workflow_path": ((".github/workflows/ci*.yml",), ()), "rules": []}
        self.assertTrue(ap.applies(p, ".github/workflows/ci.yml"))
        self.assertFalse(ap.applies(p, ".github/workflows/docker-publish.yml"))

    def test_lint_flags_uncovered_workflow_and_dead_pattern(self):
        d = ap.load_desired(REPO_FILE)
        d["policies"] = [p for p in d["policies"] if p["name"].startswith("Scoped")]
        d["expect"] = []
        errs = ap.lint(d, [".github/workflows/ci.yml", ".github/workflows/docker-publish.yml"])
        self.assertTrue(any("docker-publish.yml is not targeted" in e for e in errs), errs)
        errs = ap.lint(ap.load_desired(REPO_FILE), [".github/workflows/docker-publish.yml"])
        self.assertTrue(any("matches no workflow file" in e for e in errs), errs)

    def test_lint_flags_failed_expectation(self):
        d = ap.load_desired(REPO_FILE)
        d["expect"].append({"workflow": ".github/workflows/docker-publish.yml",
                            "actor": "archer-grok-bots", "allowed": True})
        errs = ap.lint(d, ap.workflow_files())
        self.assertEqual(len(errs), 1)
        self.assertIn("expected allowed, got blocked", errs[0])

    def test_load_rejects_bad_files(self):
        bad = [
            {"actors": {}, "policies": []},
            {"actors": {}, "policies": [{"name": "x", "enforcement": "active",
                                          "workflow_path": {"include": ["~ALL"], "exclude": []},
                                          "allowed_actors": ["ghost"]}]},
            {"actors": {"j": {"id": 1, "type": "User"}}, "policies": [{"name": "x", "enforcement": "on",
                "workflow_path": {"include": ["~ALL"], "exclude": []}, "allowed_actors": ["j"]}]},
            {"actors": {"j": {"id": 1, "type": "User"}}, "policies": [{"name": "x", "enforcement": "active",
                "workflow_path": {"include": ["~ALL", "a"], "exclude": []}, "allowed_actors": ["j"]}]},
            {"actors": {"j": {"id": 1, "type": "User"}}, "policies": [{"name": "x", "enforcement": "active",
                "workflow_path": {"include": [], "exclude": []}, "allowed_actors": ["j"]}]},
        ]
        for i, data in enumerate(bad):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
                json.dump(data, f)
            try:
                with self.assertRaises(ap.PolicyError, msg=f"case {i}"):
                    ap.load_desired(Path(f.name))
            finally:
                os.unlink(f.name)


class LiveTest(unittest.TestCase):
    def test_check_reports_drift_on_broken_state(self):
        with FakeGh(BROKEN_LIVE):
            self.assertEqual(run("check"), 1)

    def test_apply_fixes_broken_state_then_check_is_clean(self):
        with FakeGh(BROKEN_LIVE) as fake:
            self.assertEqual(run("apply"), 0)
            calls = fake.data()["calls"]
            writes = [(m, p) for m, p, _ in calls if m != "GET"]
            # The scoped allow-policy is created before the owner-only policy is narrowed.
            self.assertEqual(writes, [
                ("POST", f"repos/{REPO}/actions/policies"),
                ("PUT", f"repos/{REPO}/actions/policies/18380"),
            ])
            post_body = next(b for m, _, b in calls if m == "POST")
            self.assertEqual(post_body["conditions"]["workflow_path"]["include"], [".github/workflows/ci.yml"])
            self.assertEqual({a["id"] for a in post_body["rules"][0]["parameters"]["allowed_actors"]}, {JOSH, BOT})
            self.assertEqual(run("check"), 0)
            self.assertEqual(run("explain", "archer-grok-bots", ".github/workflows/ci.yml", "--live"), 0)
            self.assertEqual(run("explain", "archer-grok-bots", ".github/workflows/docker-publish.yml", "--live"), 3)
            # Idempotent: a second apply writes nothing.
            n = len(fake.data()["calls"])
            self.assertEqual(run("apply"), 0)
            self.assertTrue(all(m == "GET" for m, _, _ in fake.data()["calls"][n:]))

    def test_dry_run_writes_nothing(self):
        with FakeGh(BROKEN_LIVE) as fake:
            self.assertEqual(run("apply", "--dry-run"), 0)
            self.assertTrue(all(m == "GET" for m, _, _ in fake.data()["calls"]))

    def test_extra_live_policies_are_left_alone(self):
        live = dict(BROKEN_LIVE)
        live[99] = dict(BROKEN_LIVE[18380], id=99, name="Something else",
                        enforcement="disabled")
        with FakeGh(live) as fake:
            self.assertEqual(run("apply"), 0)
            self.assertFalse(any(p.endswith("/99") for m, p, _ in fake.data()["calls"] if m != "GET"))

    def test_api_error_is_reported(self):
        with FakeGh(BROKEN_LIVE, fail=True):
            self.assertEqual(run("check"), 2)

    def test_cli_lint_entrypoint(self):
        out = subprocess.run([sys.executable, str(HERE / "actions_policy.py"), "lint"],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
