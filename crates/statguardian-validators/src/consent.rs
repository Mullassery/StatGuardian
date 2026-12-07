//! `consent { ... }` checks: validate `consent.v1` records carried in a column.
//!
//! StatGuardian validates consent metadata as it moves between repos; it does
//! not decide consent. The record rules here mirror the reference validator in
//! pyconsent, and a test runs pyconsent's conformance vectors against them.

use std::collections::{BTreeMap, HashMap};

use chrono::{DateTime, FixedOffset, Utc};
use polars::prelude::*;
use serde_json::{Map, Value};
use statguardian_core::ast::{ConsentCheck, ConsentRule, Severity};

use crate::Violation;

const SCHEMA: &str = "consent.v1";
const FIELDS: &[&str] = &[
    "schema",
    "consent_id",
    "subject_id",
    "source",
    "policy_version",
    "consent_revision",
    "jurisdiction",
    "jurisdiction_policy",
    "status",
    "purposes",
    "vendors",
    "collected_at",
    "effective_at",
    "withdrawn_at",
    "expires_at",
    "proof_reference",
    "collection_context",
];
const REQUIRED: &[&str] = &[
    "schema",
    "consent_id",
    "subject_id",
    "source",
    "policy_version",
    "consent_revision",
    "status",
    "purposes",
    "collected_at",
    "effective_at",
];
/// Purposes of pyconsent's default taxonomy.
pub const PURPOSES: &[&str] = &[
    "essential",
    "analytics",
    "personalization",
    "advertising",
    "sale_sharing",
    "marketing_email",
    "marketing_calls",
    "transactional",
];
const STATUSES: &[&str] = &["active", "withdrawn", "expired", "invalidated"];
const CONTEXTS: &[&str] = &[
    "web",
    "app",
    "form",
    "call_centre",
    "in_store",
    "email",
    "api",
    "other",
];

/// The parts of a validated record the checks need.
#[derive(Debug, Clone)]
pub struct ConsentRecord {
    pub subject_id: String,
    pub revision: i64,
    pub status: String,
    pub purposes: BTreeMap<String, String>,
    pub effective_at: DateTime<Utc>,
    pub withdrawn_at: Option<DateTime<Utc>>,
    pub expires_at: Option<DateTime<Utc>>,
}

fn time(value: Option<&Value>, name: &str) -> Result<DateTime<Utc>, String> {
    let text = value
        .and_then(Value::as_str)
        .ok_or_else(|| format!("{name} must be an RFC 3339 timestamp"))?;
    DateTime::<FixedOffset>::parse_from_rfc3339(text)
        .map(|t| t.with_timezone(&Utc))
        .map_err(|_| format!("{name} must be an RFC 3339 timestamp with a timezone"))
}

fn optional_time(object: &Map<String, Value>, name: &str) -> Result<Option<DateTime<Utc>>, String> {
    match object.get(name) {
        None | Some(Value::Null) => Ok(None),
        value => time(value, name).map(Some),
    }
}

fn choice(value: &Value, name: &str) -> Result<String, String> {
    match value {
        Value::Bool(true) => Ok("granted".into()),
        Value::Bool(false) => Ok("denied".into()),
        Value::String(s) if ["granted", "denied", "not_collected"].contains(&s.as_str()) => {
            Ok(s.clone())
        }
        _ => Err(format!(
            "{name} must be granted, denied, not_collected or a boolean"
        )),
    }
}

fn identifier(object: &Map<String, Value>, name: &str) -> Result<String, String> {
    let ok = |s: &str| {
        let mut chars = s.chars();
        matches!(chars.next(), Some(c) if c.is_ascii_alphanumeric())
            && s.len() <= 256
            && chars.all(|c| c.is_ascii_alphanumeric() || "._:@/-".contains(c))
    };
    match object.get(name).and_then(Value::as_str) {
        Some(s) if ok(s) => Ok(s.to_string()),
        _ => Err(format!("{name} must be a non-empty identifier")),
    }
}

fn lower_snake(s: &str) -> bool {
    let mut chars = s.chars();
    matches!(chars.next(), Some(c) if c.is_ascii_lowercase())
        && s.len() <= 64
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
}

fn jurisdiction_ok(s: &str) -> bool {
    let bytes = s.as_bytes();
    if bytes.len() < 2 || !bytes[..2].iter().all(u8::is_ascii_uppercase) {
        return false;
    }
    match &s[2..] {
        "" => true,
        rest => {
            let sub = &rest[1..];
            rest.starts_with('-')
                && (1..=3).contains(&sub.len())
                && sub
                    .chars()
                    .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit())
        }
    }
}

/// Strictly validate one `consent.v1` record.
pub fn parse_record(value: &Value) -> Result<ConsentRecord, String> {
    let object = value
        .as_object()
        .ok_or("consent record must be a JSON object")?;
    if object.get("schema").and_then(Value::as_str) != Some(SCHEMA) {
        return Err(format!("unsupported consent schema; expected {SCHEMA}"));
    }
    let unknown: Vec<&String> = object
        .keys()
        .filter(|k| !FIELDS.contains(&k.as_str()))
        .collect();
    if !unknown.is_empty() {
        return Err(format!("unknown fields in consent record: {unknown:?}"));
    }
    let missing: Vec<&&str> = REQUIRED
        .iter()
        .filter(|k| {
            matches!(object.get(**k), None | Some(Value::Null))
                || object.get(**k) == Some(&Value::String(String::new()))
        })
        .collect();
    if !missing.is_empty() {
        return Err(format!("missing required fields: {missing:?}"));
    }
    let revision = match object.get("consent_revision") {
        Some(Value::Number(n)) if n.as_i64().is_some_and(|r| r >= 1) => n.as_i64().unwrap(),
        _ => return Err("consent_revision must be an integer >= 1".into()),
    };
    let status = object["status"].as_str().unwrap_or_default().to_string();
    if !STATUSES.contains(&status.as_str()) {
        return Err(format!("status must be one of {STATUSES:?}"));
    }
    let raw_purposes = object["purposes"]
        .as_object()
        .filter(|m| !m.is_empty())
        .ok_or("purposes must be a non-empty object")?;
    let mut purposes = BTreeMap::new();
    for (name, value) in raw_purposes {
        if !PURPOSES.contains(&name.as_str()) {
            return Err(format!("unknown purpose '{name}'"));
        }
        purposes.insert(name.clone(), choice(value, &format!("purposes.{name}"))?);
    }
    match object.get("vendors") {
        None | Some(Value::Null) => {}
        Some(Value::Object(vendors)) => {
            for (name, value) in vendors {
                if !lower_snake(name) {
                    return Err(format!("vendor id '{name}' must be lower_snake_case"));
                }
                choice(value, &format!("vendors.{name}"))?;
            }
        }
        Some(_) => return Err("vendors must be an object".into()),
    }
    let collected_at = time(object.get("collected_at"), "collected_at")?;
    let effective_at = time(object.get("effective_at"), "effective_at")?;
    if effective_at < collected_at {
        return Err("effective_at cannot be earlier than collected_at".into());
    }
    let withdrawn_at = optional_time(object, "withdrawn_at")?;
    let expires_at = optional_time(object, "expires_at")?;
    if status == "withdrawn" && withdrawn_at.is_none() {
        return Err("a withdrawn record requires withdrawn_at".into());
    }
    if status == "active" && withdrawn_at.is_some() {
        return Err("an active record cannot carry withdrawn_at".into());
    }
    if expires_at.is_some_and(|e| e <= effective_at) {
        return Err("expires_at must be later than effective_at".into());
    }
    if let Some(j) = object.get("jurisdiction").filter(|v| !v.is_null()) {
        if !j.as_str().is_some_and(jurisdiction_ok) {
            return Err("jurisdiction must be ISO 3166 (e.g. IN, US-CA)".into());
        }
    }
    if let Some(c) = object.get("collection_context").filter(|v| !v.is_null()) {
        if !c.as_str().is_some_and(|c| CONTEXTS.contains(&c)) {
            return Err(format!("collection_context must be one of {CONTEXTS:?}"));
        }
    }
    for name in ["jurisdiction_policy", "proof_reference"] {
        if let Some(v) = object.get(name).filter(|v| !v.is_null()) {
            if !v.as_str().is_some_and(|s| !s.is_empty() && s.len() <= 512) {
                return Err(format!("{name} must be a non-empty string (max 512 chars)"));
            }
        }
    }
    if !object["policy_version"]
        .as_str()
        .is_some_and(|s| s.len() <= 64)
    {
        return Err("policy_version must be a string (max 64 chars)".into());
    }
    for name in ["consent_id", "source"] {
        identifier(object, name)?;
    }
    Ok(ConsentRecord {
        subject_id: identifier(object, "subject_id")?,
        revision,
        status,
        purposes,
        effective_at,
        withdrawn_at,
        expires_at,
    })
}

/// Why a record does not grant `purpose` at `now`, or `None` when it does.
pub fn purpose_block(record: &ConsentRecord, purpose: &str, now: DateTime<Utc>) -> Option<String> {
    if !PURPOSES.contains(&purpose) {
        return Some(format!("unknown purpose '{purpose}'"));
    }
    if record.status == "withdrawn" || record.withdrawn_at.is_some_and(|w| w <= now) {
        return Some("withdrawn".into());
    }
    if record.status != "active" {
        return Some(record.status.clone());
    }
    if record.expires_at.is_some_and(|e| e <= now) {
        return Some("expired".into());
    }
    if record.effective_at > now {
        return Some("not_yet_effective".into());
    }
    match record.purposes.get(purpose).map(String::as_str) {
        Some("granted") => None,
        Some("denied") => Some("purpose_denied".into()),
        _ => Some("purpose_not_collected".into()),
    }
}

fn strings(df: &DataFrame, column: &str) -> Result<Vec<Option<String>>, String> {
    let series = df
        .column(column)
        .map_err(|_| format!("column '{column}' not found"))?
        .as_materialized_series()
        .cast(&DataType::String)
        .map_err(|e| e.to_string())?;
    let chunked = series.str().map_err(|e| e.to_string())?;
    Ok(chunked.iter().map(|v| v.map(str::to_string)).collect())
}

pub struct ConsentValidator;

impl ConsentValidator {
    pub fn validate(df: &DataFrame, rule: &ConsentRule) -> Vec<Violation> {
        Self::validate_at(df, rule, Utc::now())
    }

    pub fn validate_at(df: &DataFrame, rule: &ConsentRule, now: DateTime<Utc>) -> Vec<Violation> {
        let column = &rule.column;
        let raw = match strings(df, column) {
            Ok(values) => values,
            Err(message) => {
                return vec![Violation::new(
                    column,
                    "consent_column",
                    message,
                    Severity::Blocking,
                )]
            }
        };
        let parsed: Vec<Option<Result<ConsentRecord, String>>> = raw
            .iter()
            .map(|v| {
                v.as_ref().map(|text| {
                    serde_json::from_str::<Value>(text)
                        .map_err(|_| "not valid JSON".to_string())
                        .and_then(|value| parse_record(&value))
                })
            })
            .collect();

        let mut violations = Vec::new();
        for (check, severity) in &rule.checks {
            let (rows, detail): (Vec<usize>, String) = match check {
                ConsentCheck::Required => (
                    (0..parsed.len()).filter(|i| parsed[*i].is_none()).collect(),
                    "rows without a consent record (missing consent is not consent)".into(),
                ),
                ConsentCheck::ValidRecord => {
                    let bad: Vec<(usize, &String)> = parsed
                        .iter()
                        .enumerate()
                        .filter_map(|(i, p)| match p {
                            Some(Err(e)) => Some((i, e)),
                            _ => None,
                        })
                        .collect();
                    let first = bad.first().map(|(_, e)| (*e).clone()).unwrap_or_default();
                    (
                        bad.iter().map(|(i, _)| *i).collect(),
                        format!("invalid consent.v1 records (first: {first})"),
                    )
                }
                ConsentCheck::MonotonicRevision => {
                    match Self::revision_regressions(df, rule, &parsed) {
                        Ok(rows) => (
                            rows,
                            "consent_revision decreases for a subject (a stale record follows a newer one)"
                                .into(),
                        ),
                        Err(message) => (Vec::new(), message),
                    }
                }
                ConsentCheck::PurposeGranted => {
                    let purpose_column = rule.purpose_column.as_deref().unwrap_or_default();
                    match strings(df, purpose_column) {
                        Ok(purposes) => {
                            let mut reasons: BTreeMap<String, usize> = BTreeMap::new();
                            let rows: Vec<usize> = (0..parsed.len())
                                .filter(|i| {
                                    let reason = match (&parsed[*i], &purposes[*i]) {
                                        (_, None) => Some("no purpose".to_string()),
                                        (None, _) => Some("no_record".to_string()),
                                        (Some(Err(_)), _) => Some("invalid_record".to_string()),
                                        (Some(Ok(record)), Some(purpose)) => {
                                            purpose_block(record, purpose, now)
                                        }
                                    };
                                    if let Some(reason) = reason {
                                        *reasons.entry(reason).or_default() += 1;
                                        true
                                    } else {
                                        false
                                    }
                                })
                                .collect();
                            (
                                rows,
                                format!("rows whose purpose is not granted: {reasons:?}"),
                            )
                        }
                        Err(message) => (Vec::new(), message),
                    }
                }
            };
            let failed = rows.len();
            if failed > 0 || detail.contains("not found") {
                violations.push(
                    Violation::new(
                        column,
                        check.name(),
                        format!("{failed} {detail}"),
                        severity.clone(),
                    )
                    .with_rows(rows)
                    .with_values(failed as f64, 0.0),
                );
            }
        }
        violations
    }

    fn revision_regressions(
        df: &DataFrame,
        rule: &ConsentRule,
        parsed: &[Option<Result<ConsentRecord, String>>],
    ) -> Result<Vec<usize>, String> {
        let mut order: Vec<usize> = (0..parsed.len()).collect();
        if let Some(order_by) = &rule.order_by {
            let keys = strings(df, order_by)?;
            order.sort_by(|a, b| keys[*a].cmp(&keys[*b]));
        }
        let mut highest: HashMap<&str, i64> = HashMap::new();
        let mut rows = Vec::new();
        for i in order {
            if let Some(Ok(record)) = &parsed[i] {
                let entry = highest.entry(record.subject_id.as_str()).or_insert(0);
                if record.revision < *entry {
                    rows.push(i);
                } else {
                    *entry = record.revision;
                }
            }
        }
        rows.sort_unstable();
        Ok(rows)
    }
}
