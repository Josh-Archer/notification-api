//! Guard the Actions execution policies declared in `.github/actions-policies.json`.
//!
//! A repo-level "Owner-only Actions execution" policy covering every workflow
//! made all runs triggered by `archer-grok-bots` end in `startup_failure`
//! (issue #63). These tests keep the declared policies covering every workflow
//! file and keep CI runnable by the bot. See `docs/actions-policies.md`.

use std::process::Command;

fn run_python(args: &[&str]) {
    let output = Command::new("python3")
        .args(args)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .output()
        .expect("spawn python3");
    if !output.status.success() {
        panic!(
            "python3 {:?} failed ({})\n--- stdout ---\n{}\n--- stderr ---\n{}",
            args,
            output.status,
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[test]
fn declared_actions_policies_lint_clean() {
    run_python(&["scripts/actions_policy.py", "lint"]);
}

#[test]
fn actions_policy_tool_unit_tests() {
    run_python(&["scripts/test_actions_policy.py"]);
}

#[test]
fn ci_workflow_is_runnable_by_bot_account() {
    let raw = std::fs::read_to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/.github/actions-policies.json"
    ))
    .expect("read actions-policies.json");
    let v: serde_json::Value = serde_json::from_str(&raw).expect("valid JSON");
    let bot_ok = v["expect"]
        .as_array()
        .expect("expect list")
        .iter()
        .any(|c| {
            c["workflow"] == ".github/workflows/ci.yml"
                && c["actor"] == "archer-grok-bots"
                && c["allowed"] == true
        });
    assert!(
        bot_ok,
        "actions-policies.json must keep an expectation that archer-grok-bots can run ci.yml (#63)"
    );
}
