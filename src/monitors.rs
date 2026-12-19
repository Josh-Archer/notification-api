//! Named heartbeat monitor configuration.
//!
//! The `poop` monitor always exists and takes its defaults from the legacy
//! `HEARTBEAT_TIMEOUT_SECS`, `DEBOUNCE_SECS`, `OUTAGE_MESSAGE` and
//! `RECOVERY_MESSAGE` variables, so existing deployments do not change. Extra
//! monitors come from `MONITORS_JSON` and `MONITOR_<NAME>_*` variables.
//! Precedence per field: legacy/default < `MONITORS_JSON` < `MONITOR_<NAME>_*`.

use serde::Deserialize;
use std::collections::BTreeMap;

/// Name of the monitor behind the original `/heartbeat/poop` route.
pub const DEFAULT_MONITOR: &str = "poop";

pub(crate) const DEFAULT_TIMEOUT_SECS: u64 = 90;
pub(crate) const DEFAULT_DEBOUNCE_SECS: u64 = 300;
pub(crate) const DEFAULT_OUTAGE_MESSAGE: &str = "❌ Poop Monitor is offline!";
pub(crate) const DEFAULT_RECOVERY_MESSAGE: &str = "✅ Poop Monitor is back online!";

/// Settings for one named monitor.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MonitorConfig {
    pub timeout_secs: u64,
    pub debounce_secs: u64,
    pub outage_message: String,
    pub recovery_message: String,
    /// Per-monitor bearer secret; `None` falls back to `HEARTBEAT_SECRET`.
    pub secret: Option<String>,
}

impl MonitorConfig {
    /// Defaults for a monitor that is not `poop`.
    fn for_name(name: &str, timeout_secs: u64, debounce_secs: u64) -> Self {
        Self {
            timeout_secs,
            debounce_secs,
            outage_message: format!("❌ Monitor '{name}' is offline!"),
            recovery_message: format!("✅ Monitor '{name}' is back online!"),
            secret: None,
        }
    }
}

/// Canonical monitor name: lowercase, `-` folded to `_`. Returns `None` when
/// the name is empty or contains anything but `[A-Za-z0-9_-]`.
pub fn normalize_name(name: &str) -> Option<String> {
    if name.is_empty()
        || !name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
    {
        return None;
    }
    Some(name.to_ascii_lowercase().replace('-', "_"))
}

#[derive(Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct MonitorOverride {
    timeout_secs: Option<u64>,
    debounce_secs: Option<u64>,
    outage_message: Option<String>,
    recovery_message: Option<String>,
    secret: Option<String>,
}

fn non_empty(value: Option<String>) -> Option<String> {
    value.filter(|v| !v.trim().is_empty())
}

/// Parse a timeout/debounce value. Zero is rejected: a zero timeout marks the
/// monitor down a second after every heartbeat, and a zero debounce re-sends
/// the outage alert (and retries failed backends) on every check.
fn parse_secs(key: &str, value: &str) -> Result<u64, String> {
    let secs: u64 = value
        .trim()
        .parse()
        .map_err(|_| format!("{key} must be a number"))?;
    if secs == 0 {
        return Err(format!("{key} must be at least 1"));
    }
    Ok(secs)
}

/// Build the monitor table from environment-style variables.
///
/// `vars` is a snapshot of the environment (name → value). Errors are
/// human-readable startup failures.
pub fn load_monitors(
    vars: &BTreeMap<String, String>,
) -> Result<BTreeMap<String, MonitorConfig>, String> {
    let get = |key: &str| vars.get(key).filter(|v| !v.is_empty()).cloned();
    let secs = |key: &str, default: u64| -> Result<u64, String> {
        match vars.get(key).filter(|v| !v.trim().is_empty()) {
            Some(v) => parse_secs(key, v),
            None => Ok(default),
        }
    };

    let timeout = secs("HEARTBEAT_TIMEOUT_SECS", DEFAULT_TIMEOUT_SECS)?;
    let debounce = secs("DEBOUNCE_SECS", DEFAULT_DEBOUNCE_SECS)?;

    let mut monitors = BTreeMap::new();
    monitors.insert(
        DEFAULT_MONITOR.to_string(),
        MonitorConfig {
            timeout_secs: timeout,
            debounce_secs: debounce,
            outage_message: get("OUTAGE_MESSAGE").unwrap_or_else(|| DEFAULT_OUTAGE_MESSAGE.into()),
            recovery_message: get("RECOVERY_MESSAGE")
                .unwrap_or_else(|| DEFAULT_RECOVERY_MESSAGE.into()),
            secret: None,
        },
    );

    if let Some(json) = get("MONITORS_JSON") {
        let parsed: BTreeMap<String, MonitorOverride> = serde_json::from_str(&json)
            .map_err(|err| format!("MONITORS_JSON must be an object of monitor settings: {err}"))?;
        let mut seen: BTreeMap<String, String> = BTreeMap::new();
        for (raw_name, over) in parsed {
            let name = normalize_name(&raw_name)
                .ok_or_else(|| format!("invalid monitor name '{raw_name}' in MONITORS_JSON"))?;
            if let Some(first) = seen.insert(name.clone(), raw_name.clone()) {
                return Err(format!(
                    "MONITORS_JSON entries '{first}' and '{raw_name}' both normalize to monitor '{name}'"
                ));
            }
            if over.secret.as_deref().is_some_and(|s| s.trim().is_empty()) {
                return Err(format!(
                    "MONITORS_JSON secret for '{raw_name}' is blank; omit it to use HEARTBEAT_SECRET"
                ));
            }
            for (field, value) in [
                ("timeout_secs", over.timeout_secs),
                ("debounce_secs", over.debounce_secs),
            ] {
                if value == Some(0) {
                    return Err(format!(
                        "MONITORS_JSON {field} for '{raw_name}' must be at least 1"
                    ));
                }
            }
            let entry = monitors
                .entry(name.clone())
                .or_insert_with(|| MonitorConfig::for_name(&name, timeout, debounce));
            apply(entry, over);
        }
    }

    // MONITOR_<NAME>_<FIELD> variables; the field suffix is matched first so
    // names may themselves contain underscores.
    const SUFFIXES: [&str; 5] = [
        "_TIMEOUT_SECS",
        "_DEBOUNCE_SECS",
        "_OUTAGE_MESSAGE",
        "_RECOVERY_MESSAGE",
        "_SECRET",
    ];
    for (key, value) in vars {
        let Some(rest) = key.strip_prefix("MONITOR_") else {
            continue;
        };
        let Some(suffix) = SUFFIXES.iter().find(|s| rest.ends_with(**s)) else {
            continue;
        };
        let raw_name = &rest[..rest.len() - suffix.len()];
        let Some(name) = normalize_name(raw_name) else {
            return Err(format!("invalid monitor name in {key}"));
        };
        if value.is_empty() {
            continue;
        }
        if *suffix == "_SECRET" && value.trim().is_empty() {
            return Err(format!("{key} is blank; unset it to use HEARTBEAT_SECRET"));
        }
        let entry = monitors
            .entry(name.clone())
            .or_insert_with(|| MonitorConfig::for_name(&name, timeout, debounce));
        let mut over = MonitorOverride::default();
        match *suffix {
            "_TIMEOUT_SECS" => over.timeout_secs = Some(parse_secs(key, value)?),
            "_DEBOUNCE_SECS" => over.debounce_secs = Some(parse_secs(key, value)?),
            "_OUTAGE_MESSAGE" => over.outage_message = Some(value.clone()),
            "_RECOVERY_MESSAGE" => over.recovery_message = Some(value.clone()),
            _ => over.secret = Some(value.clone()),
        }
        apply(entry, over);
    }

    Ok(monitors)
}

fn apply(entry: &mut MonitorConfig, over: MonitorOverride) {
    if let Some(v) = over.timeout_secs {
        entry.timeout_secs = v;
    }
    if let Some(v) = over.debounce_secs {
        entry.debounce_secs = v;
    }
    if let Some(v) = non_empty(over.outage_message) {
        entry.outage_message = v;
    }
    if let Some(v) = non_empty(over.recovery_message) {
        entry.recovery_message = v;
    }
    if let Some(v) = non_empty(over.secret) {
        entry.secret = Some(v.trim().to_string());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vars(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    #[test]
    fn blank_legacy_timing_falls_back_to_defaults() {
        let m = load_monitors(&vars(&[
            ("HEARTBEAT_TIMEOUT_SECS", ""),
            ("DEBOUNCE_SECS", " "),
        ]))
        .unwrap();
        assert_eq!(m["poop"].timeout_secs, 90);
        assert_eq!(m["poop"].debounce_secs, 300);
    }

    #[test]
    fn poop_only_by_default_with_legacy_values() {
        let m = load_monitors(&vars(&[])).unwrap();
        assert_eq!(m.len(), 1);
        let poop = &m["poop"];
        assert_eq!(poop.timeout_secs, 90);
        assert_eq!(poop.debounce_secs, 300);
        assert_eq!(poop.outage_message, DEFAULT_OUTAGE_MESSAGE);
        assert_eq!(poop.recovery_message, DEFAULT_RECOVERY_MESSAGE);
        assert_eq!(poop.secret, None);

        let m = load_monitors(&vars(&[
            ("HEARTBEAT_TIMEOUT_SECS", "15"),
            ("DEBOUNCE_SECS", "40"),
            ("OUTAGE_MESSAGE", "down"),
            ("RECOVERY_MESSAGE", "up"),
        ]))
        .unwrap();
        assert_eq!(m["poop"].timeout_secs, 15);
        assert_eq!(m["poop"].debounce_secs, 40);
        assert_eq!(m["poop"].outage_message, "down");
        assert_eq!(m["poop"].recovery_message, "up");
    }

    #[test]
    fn env_monitors_inherit_legacy_timing_and_get_named_messages() {
        let m = load_monitors(&vars(&[
            ("HEARTBEAT_TIMEOUT_SECS", "15"),
            ("MONITOR_BACKUP_SECRET", "s3"),
            ("MONITOR_CLEANARR_JOB_TIMEOUT_SECS", "3600"),
            ("MONITOR_CLEANARR_JOB_OUTAGE_MESSAGE", "cleanarr down"),
        ]))
        .unwrap();
        assert_eq!(m.len(), 3);
        assert_eq!(m["backup"].timeout_secs, 15);
        assert_eq!(m["backup"].secret.as_deref(), Some("s3"));
        assert_eq!(
            m["backup"].outage_message,
            "❌ Monitor 'backup' is offline!"
        );
        assert_eq!(m["cleanarr_job"].timeout_secs, 3600);
        assert_eq!(m["cleanarr_job"].outage_message, "cleanarr down");
        assert_eq!(m["poop"].secret, None);
    }

    #[test]
    fn json_then_env_precedence_and_poop_override() {
        let m = load_monitors(&vars(&[
            (
                "MONITORS_JSON",
                r#"{"Backup":{"timeout_secs":100,"secret":"j"},"poop":{"timeout_secs":7}}"#,
            ),
            ("MONITOR_BACKUP_TIMEOUT_SECS", "200"),
        ]))
        .unwrap();
        assert_eq!(m["backup"].timeout_secs, 200);
        assert_eq!(m["backup"].secret.as_deref(), Some("j"));
        assert_eq!(m["poop"].timeout_secs, 7);
    }

    #[test]
    fn invalid_config_is_rejected() {
        assert!(load_monitors(&vars(&[("MONITORS_JSON", "[1]")])).is_err());
        assert!(load_monitors(&vars(&[("MONITORS_JSON", r#"{"a/b":{}}"#)])).is_err());
        assert!(load_monitors(&vars(&[("MONITORS_JSON", r#"{"a":{"bogus":1}}"#)])).is_err());
        let err = load_monitors(&vars(&[("MONITOR_X_TIMEOUT_SECS", "nope")])).unwrap_err();
        assert!(err.contains("MONITOR_X_TIMEOUT_SECS must be a number"));
        let err = load_monitors(&vars(&[("HEARTBEAT_TIMEOUT_SECS", "nope")])).unwrap_err();
        assert!(err.contains("HEARTBEAT_TIMEOUT_SECS must be a number"));
    }

    #[test]
    fn blank_per_monitor_secret_is_rejected_not_defaulted() {
        // A whitespace-only secret used to be dropped, so the monitor silently
        // accepted the (broader) HEARTBEAT_SECRET instead.
        let err = load_monitors(&vars(&[("MONITOR_BACKUP_SECRET", "   ")])).unwrap_err();
        assert!(err.contains("MONITOR_BACKUP_SECRET is blank"), "{err}");
        let err =
            load_monitors(&vars(&[("MONITORS_JSON", r#"{"backup":{"secret":" "}}"#)])).unwrap_err();
        assert!(err.contains("secret for 'backup' is blank"), "{err}");
        let err =
            load_monitors(&vars(&[("MONITORS_JSON", r#"{"backup":{"secret":""}}"#)])).unwrap_err();
        assert!(err.contains("is blank"), "{err}");
        // Fully empty env values stay "unset" so images can ship blank defaults.
        let m = load_monitors(&vars(&[("MONITOR_BACKUP_SECRET", "")])).unwrap();
        assert!(!m.contains_key("backup"));
        let m = load_monitors(&vars(&[("MONITORS_JSON", r#"{"backup":{}}"#)])).unwrap();
        assert_eq!(m["backup"].secret, None);
    }

    #[test]
    fn colliding_json_names_are_rejected() {
        let err = load_monitors(&vars(&[(
            "MONITORS_JSON",
            r#"{"Foo-Bar":{"secret":"a"},"foo_bar":{"secret":"b"}}"#,
        )]))
        .unwrap_err();
        assert!(err.contains("both normalize to monitor 'foo_bar'"), "{err}");
    }

    #[test]
    fn zero_timeout_or_debounce_is_rejected_everywhere() {
        for key in [
            "HEARTBEAT_TIMEOUT_SECS",
            "DEBOUNCE_SECS",
            "MONITOR_BACKUP_TIMEOUT_SECS",
            "MONITOR_BACKUP_DEBOUNCE_SECS",
            "MONITOR_POOP_DEBOUNCE_SECS",
        ] {
            for zero in ["0", " 0 ", "00"] {
                let err = load_monitors(&vars(&[(key, zero)])).unwrap_err();
                assert_eq!(err, format!("{key} must be at least 1"));
            }
        }
        for field in ["timeout_secs", "debounce_secs"] {
            let json = format!(r#"{{"Backup":{{"{field}":0}}}}"#);
            let err = load_monitors(&vars(&[("MONITORS_JSON", &json)])).unwrap_err();
            assert_eq!(
                err,
                format!("MONITORS_JSON {field} for 'Backup' must be at least 1")
            );
        }
        // 1 is the smallest accepted value.
        let m = load_monitors(&vars(&[
            ("HEARTBEAT_TIMEOUT_SECS", "1"),
            ("DEBOUNCE_SECS", "1"),
            (
                "MONITORS_JSON",
                r#"{"backup":{"timeout_secs":1,"debounce_secs":1}}"#,
            ),
        ]))
        .unwrap();
        assert_eq!((m["poop"].timeout_secs, m["poop"].debounce_secs), (1, 1));
        assert_eq!(
            (m["backup"].timeout_secs, m["backup"].debounce_secs),
            (1, 1)
        );
    }

    #[test]
    fn name_normalization() {
        assert_eq!(
            normalize_name("Cleanarr-Job").as_deref(),
            Some("cleanarr_job")
        );
        assert_eq!(normalize_name(""), None);
        assert_eq!(normalize_name("a b"), None);
    }
}
