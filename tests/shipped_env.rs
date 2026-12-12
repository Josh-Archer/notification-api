//! The `.env` baked into the Docker image must not contradict documented defaults.

use std::collections::BTreeMap;

#[test]
fn shipped_env_matches_documented_defaults() {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/.env");
    let text = std::fs::read_to_string(path).expect("read .env");
    let vars: BTreeMap<&str, &str> = text
        .lines()
        .filter_map(|l| l.split_once('='))
        .map(|(k, v)| (k.trim(), v.trim()))
        .collect();
    assert_eq!(vars.get("HEARTBEAT_TIMEOUT_SECS"), Some(&"90"));
    assert_eq!(vars.get("CHECK_INTERVAL_SECS"), Some(&"10"));
    assert_eq!(vars.get("DEBOUNCE_SECS"), Some(&"300"));
}
