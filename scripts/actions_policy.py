#!/usr/bin/env python3
"""Keep this repo's GitHub Actions execution policies in sync with
`.github/actions-policies.json`.

GitHub "workflow execution protections" (Settings > Actions > Policies) decide
who may trigger a workflow. Every *active* policy whose `workflow_path`
condition matches the workflow file is enforced, and the triggering actor must
be allowed by all of them. A blocked run ends in `startup_failure` with no jobs
and the annotation "Actor is not allowed to trigger Actions workflows"
(issue #63).

Subcommands
  lint                       offline: validate the file, workflow coverage and
                             the `expect` cases (run in CI)
  explain ACTOR WORKFLOW     show which policies apply and the verdict
                             (add --live to use the live policies)
  check                      compare live policies with the file; exit 1 on drift
  apply [--dry-run]          create/update live policies to match the file
                             (needs repo admin; never deletes policies)

Live subcommands call `gh api` (override the binary with $GH_BIN).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

API_VERSION = "2026-03-10"
ALL = "~ALL"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FILE = ROOT / ".github" / "actions-policies.json"
WORKFLOW_DIR = ROOT / ".github" / "workflows"
ENFORCEMENTS = {"active", "disabled", "evaluate"}


class PolicyError(Exception):
    pass


# --------------------------------------------------------------------------- model


def _norm_path(cond: dict | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Normalize a workflow_path condition to (include, exclude).

    A missing condition, an empty include list and ["~ALL"] all mean "every
    workflow not excluded"; they are folded into include == ("~ALL",).
    """
    cond = cond or {}
    include = tuple(sorted(set(cond.get("include") or [])))
    exclude = tuple(sorted(set(cond.get("exclude") or [])))
    if not include:
        include = (ALL,)
    return include, exclude


def _matches(pattern: str, workflow: str) -> bool:
    return pattern == ALL or fnmatch.fnmatchcase(workflow, pattern)


def applies(policy: dict, workflow: str) -> bool:
    """Does a normalized policy target this workflow path?"""
    if policy["enforcement"] != "active":
        return False
    include, exclude = policy["workflow_path"]
    if any(_matches(p, workflow) for p in exclude):
        return False
    return any(_matches(p, workflow) for p in include)


def allows(policy: dict, actor_id: int) -> bool:
    for rule in policy["rules"]:
        if rule["type"] != "restrict_actions_actors":
            continue
        if actor_id not in {a["id"] for a in rule["allowed_actors"]}:
            return False
    return True


def verdict(policies: list[dict], workflow: str, actor_id: int) -> tuple[bool, list[dict]]:
    """Return (allowed, blocking_policies) for actor on workflow."""
    blocking = [p for p in policies if applies(p, workflow) and not allows(p, actor_id)]
    return (not blocking), blocking


def _actor_ref(actors: dict, login: str) -> dict:
    if login not in actors:
        raise PolicyError(f"allowed actor {login!r} is not declared in 'actors'")
    a = actors[login]
    if not isinstance(a.get("id"), int) or a.get("type") not in {"User", "Bot", "Team", "Integration"}:
        raise PolicyError(f"actor {login!r} needs an integer 'id' and a valid 'type'")
    return {"id": a["id"], "type": a["type"]}


def load_desired(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise PolicyError(f"cannot read {path}: {e}") from e
    actors = data.get("actors") or {}
    policies = []
    names = set()
    for raw in data.get("policies") or []:
        name = raw.get("name")
        if not name:
            raise PolicyError("every policy needs a name")
        if name in names:
            raise PolicyError(f"duplicate policy name {name!r}")
        names.add(name)
        if raw.get("enforcement") not in ENFORCEMENTS:
            raise PolicyError(f"{name}: enforcement must be one of {sorted(ENFORCEMENTS)}")
        wp = raw.get("workflow_path")
        if not isinstance(wp, dict) or "include" not in wp or "exclude" not in wp:
            raise PolicyError(f"{name}: workflow_path needs 'include' and 'exclude' lists")
        if ALL in wp["include"] and len(wp["include"]) > 1:
            raise PolicyError(f"{name}: '~ALL' cannot be combined with other include patterns")
        if ALL in wp["exclude"]:
            raise PolicyError(f"{name}: '~ALL' is not allowed in exclude")
        if not wp["include"] and not wp["exclude"]:
            raise PolicyError(f"{name}: workflow_path needs at least one pattern (use ['~ALL'])")
        logins = raw.get("allowed_actors") or []
        if not logins:
            raise PolicyError(f"{name}: allowed_actors must not be empty")
        allowed = [_actor_ref(actors, login) for login in logins]
        policies.append(
            {
                "name": name,
                "enforcement": raw["enforcement"],
                "workflow_path": _norm_path(wp),
                "raw_workflow_path": {"include": list(wp["include"]), "exclude": list(wp["exclude"])},
                "rules": [{"type": "restrict_actions_actors", "allowed_actors": allowed}],
            }
        )
    if not policies:
        raise PolicyError("no policies declared")
    return {"actors": actors, "policies": policies, "expect": data.get("expect") or []}


def normalize_live(detail: dict) -> dict:
    rules = []
    for r in detail.get("rules") or []:
        if r.get("type") == "restrict_actions_actors":
            allowed = (r.get("parameters") or {}).get("allowed_actors") or []
            rules.append(
                {
                    "type": r["type"],
                    "allowed_actors": [{"id": a["id"], "type": a["type"]} for a in allowed],
                }
            )
        else:
            rules.append({"type": r.get("type"), "parameters": r.get("parameters")})
    return {
        "id": detail.get("id"),
        "name": detail.get("name"),
        "enforcement": detail.get("enforcement"),
        "source_type": detail.get("source_type"),
        "workflow_path": _norm_path((detail.get("conditions") or {}).get("workflow_path")),
        "rules": rules,
    }


def _rules_key(rules: list[dict]):
    out = []
    for r in rules:
        if r["type"] == "restrict_actions_actors":
            out.append((r["type"], tuple(sorted((a["id"], a["type"]) for a in r["allowed_actors"]))))
        else:
            out.append((r["type"], json.dumps(r.get("parameters"), sort_keys=True)))
    return sorted(out)


def diff_policy(desired: dict, live: dict) -> list[str]:
    diffs = []
    if desired["enforcement"] != live["enforcement"]:
        diffs.append(f"enforcement {live['enforcement']} -> {desired['enforcement']}")
    if desired["workflow_path"] != live["workflow_path"]:
        diffs.append(f"workflow_path {list(map(list, live['workflow_path']))} -> {list(map(list, desired['workflow_path']))}")
    if _rules_key(desired["rules"]) != _rules_key(live["rules"]):
        diffs.append(f"rules {_rules_key(live['rules'])} -> {_rules_key(desired['rules'])}")
    return diffs


def api_body(desired: dict) -> dict:
    return {
        "name": desired["name"],
        "enforcement": desired["enforcement"],
        "conditions": {"workflow_path": desired["raw_workflow_path"]},
        "rules": [
            {"type": r["type"], "parameters": {"allowed_actors": r["allowed_actors"]}}
            for r in desired["rules"]
        ],
    }


def workflow_files(directory: Path = WORKFLOW_DIR) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(
        f".github/workflows/{p.name}" for p in directory.iterdir() if p.suffix in {".yml", ".yaml"}
    )


def resolve_actor(actors: dict, who: str) -> int:
    if who in actors:
        return actors[who]["id"]
    if who.isdigit():
        return int(who)
    raise PolicyError(f"unknown actor {who!r}: declare it in 'actors' or pass a numeric id")


def check_expectations(policies: list[dict], desired: dict) -> list[str]:
    errors = []
    for case in desired["expect"]:
        actor_id = resolve_actor(desired["actors"], case["actor"])
        ok, blocking = verdict(policies, case["workflow"], actor_id)
        if ok != bool(case["allowed"]):
            why = ", ".join(repr(p["name"]) for p in blocking) or "no policy blocks it"
            errors.append(
                f"{case['actor']} on {case['workflow']}: expected "
                f"{'allowed' if case['allowed'] else 'blocked'}, got "
                f"{'allowed' if ok else 'blocked'} ({why})"
            )
    return errors


def lint(desired: dict, workflows: list[str]) -> list[str]:
    errors = []
    for wf in workflows:
        if not any(applies(p, wf) for p in desired["policies"]):
            errors.append(f"{wf} is not targeted by any active policy (anyone with write access could run it)")
    for p in desired["policies"]:
        include, exclude = p["workflow_path"]
        for pat in include + exclude:
            if pat != ALL and workflows and not any(fnmatch.fnmatchcase(w, pat) for w in workflows):
                errors.append(f"{p['name']}: pattern {pat!r} matches no workflow file")
    errors += check_expectations(desired["policies"], desired)
    return errors


# --------------------------------------------------------------------------- GitHub


def default_repo() -> str | None:
    if os.environ.get("GH_REPO"):
        return os.environ["GH_REPO"]
    try:
        url = subprocess.run(
            ["git", "-C", str(ROOT), "remote", "get-url", "origin"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


def gh_api(path: str, method: str = "GET", body: dict | None = None):
    cmd = [os.environ.get("GH_BIN", "gh"), "api", "-H", f"X-GitHub-Api-Version: {API_VERSION}"]
    if method != "GET":
        cmd += ["-X", method, "--input", "-"]
    cmd.append(path)
    proc = subprocess.run(
        cmd, input=json.dumps(body) if body is not None else None, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise PolicyError(f"gh api {method} {path} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def fetch_live(repo: str) -> list[dict]:
    listing = gh_api(f"repos/{repo}/actions/policies?per_page=100") or {}
    out = []
    for item in listing.get("policies") or []:
        if item.get("source_type", "Repository") != "Repository":
            # Inherited org/enterprise policies are enforced but not managed here.
            detail = gh_api(item["_links"]["self"]["href"].split("api.github.com/", 1)[-1])
        else:
            detail = gh_api(f"repos/{repo}/actions/policies/{item['id']}")
        out.append(normalize_live(detail))
    return out


def plan(desired: dict, live: list[dict]) -> tuple[list, list, list]:
    by_name = {p["name"]: p for p in live if p.get("source_type") in (None, "Repository")}
    creates, updates = [], []
    for d in desired["policies"]:
        cur = by_name.get(d["name"])
        if cur is None:
            creates.append(d)
        else:
            diffs = diff_policy(d, cur)
            if diffs:
                updates.append((d, cur, diffs))
    wanted = {d["name"] for d in desired["policies"]}
    extras = [p for p in live if p["name"] not in wanted]
    return creates, updates, extras


# --------------------------------------------------------------------------- CLI


def cmd_lint(args, desired) -> int:
    errors = lint(desired, workflow_files(Path(args.workflows)))
    for e in errors:
        print(f"error: {e}", file=sys.stderr)
    if not errors:
        print(f"ok: {len(desired['policies'])} policies cover {len(workflow_files(Path(args.workflows)))} workflows; "
              f"{len(desired['expect'])} expectations hold")
    return 1 if errors else 0


def cmd_explain(args, desired) -> int:
    policies = fetch_live(args.repo) if args.live else desired["policies"]
    actor_id = resolve_actor(desired["actors"], args.actor)
    ok, blocking = verdict(policies, args.workflow, actor_id)
    for p in policies:
        if applies(p, args.workflow):
            print(f"applies: {p['name']} -> {'allows' if allows(p, actor_id) else 'BLOCKS'} {args.actor}")
    print(f"{args.actor} on {args.workflow}: {'ALLOWED' if ok else 'BLOCKED'}")
    return 0 if ok else 3


def cmd_check(args, desired) -> int:
    live = fetch_live(args.repo)
    creates, updates, extras = plan(desired, live)
    problems = 0
    for d in creates:
        print(f"missing: {d['name']}")
        problems += 1
    for d, _cur, diffs in updates:
        print(f"drift: {d['name']}: " + "; ".join(diffs))
        problems += 1
    for p in extras:
        print(f"extra live policy (not in file): {p['name']} [{p.get('source_type')}]")
    for e in check_expectations(live, desired):
        print(f"live: {e}")
        problems += 1
    if not problems:
        print(f"ok: live policies on {args.repo} match {args.file}")
    return 1 if problems else 0


def cmd_apply(args, desired) -> int:
    live = fetch_live(args.repo)
    creates, updates, extras = plan(desired, live)
    # Create first, then update: a new scoped allow-policy never widens access
    # while the broad owner-only policy still covers the same workflow.
    for d in creates:
        print(f"{'would create' if args.dry_run else 'create'}: {d['name']}")
        if not args.dry_run:
            gh_api(f"repos/{args.repo}/actions/policies", "POST", api_body(d))
    for d, cur, diffs in updates:
        print(f"{'would update' if args.dry_run else 'update'}: {d['name']}: " + "; ".join(diffs))
        if not args.dry_run:
            gh_api(f"repos/{args.repo}/actions/policies/{cur['id']}", "PUT", api_body(d))
    for p in extras:
        print(f"left alone (not in file): {p['name']}")
    if not creates and not updates:
        print("nothing to do")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", default=str(DEFAULT_FILE))
    ap.add_argument("--repo", default=None, help="owner/name (default: $GH_REPO or git origin)")
    ap.add_argument("--workflows", default=str(WORKFLOW_DIR))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("lint")
    ex = sub.add_parser("explain")
    ex.add_argument("actor")
    ex.add_argument("workflow")
    ex.add_argument("--live", action="store_true")
    sub.add_parser("check")
    ap_apply = sub.add_parser("apply")
    ap_apply.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    try:
        desired = load_desired(Path(args.file))
        if args.cmd in {"check", "apply"} or getattr(args, "live", False):
            args.repo = args.repo or default_repo()
            if not args.repo:
                raise PolicyError("cannot determine the repo; pass --repo owner/name")
        return {"lint": cmd_lint, "explain": cmd_explain, "check": cmd_check, "apply": cmd_apply}[args.cmd](args, desired)
    except PolicyError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
