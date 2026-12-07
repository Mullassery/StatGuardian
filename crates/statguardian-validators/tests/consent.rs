//! Consent checks, and agreement with pyconsent's conformance vectors.
//! `fixtures/consent-vectors.v1.json` is a copy of pyconsent's
//! `vectors/evaluate.v1.json`; refresh it when pyconsent changes.

use chrono::{DateTime, Utc};
use polars::prelude::*;
use serde_json::{json, Value};
use statguardian_core::ast::{ConsentCheck, ConsentRule, Severity};
use statguardian_validators::consent::{parse_record, purpose_block};
use statguardian_validators::ConsentValidator;

const VECTORS: &str = include_str!("fixtures/consent-vectors.v1.json");

fn now() -> DateTime<Utc> {
    "2026-12-07T12:00:00Z".parse().unwrap()
}

#[test]
fn record_validation_agrees_with_pyconsent_vectors() {
    let vectors: Value = serde_json::from_str(VECTORS).unwrap();
    let mut checked = 0;
    for case in vectors["cases"].as_array().unwrap() {
        let record = &case["record"];
        if record.is_null() {
            continue;
        }
        let expected_valid = case["expect"]["reason"] != "invalid_record";
        assert_eq!(
            parse_record(record).is_ok(),
            expected_valid,
            "{}",
            case["name"]
        );
        checked += 1;
    }
    assert!(checked >= 25);
}

#[test]
fn purpose_checks_agree_with_pyconsent_vectors() {
    // StatGuardian checks the purpose only (no destinations, vendors, cache or
    // revision context), so compare the vectors whose outcome needs nothing else.
    let vectors: Value = serde_json::from_str(VECTORS).unwrap();
    let mut checked = 0;
    for case in vectors["cases"].as_array().unwrap() {
        let policy = &case["policy"];
        let plain = case["fetched_at"].is_null()
            && case["latest_known_revision"].is_null()
            && policy["minimize_for"].as_array().unwrap().is_empty()
            && policy["current_policy_version"].is_null()
            && policy["max_record_age_seconds"].is_null();
        let reason = case["expect"]["reason"].as_str().unwrap();
        let destination_reasons = [
            "vendor_denied",
            "vendor_not_collected",
            "unknown_destination",
            "purpose_not_served_by_destination",
        ];
        if !plain
            || case["record"].is_null()
            || reason == "invalid_record"
            || reason == "legal_basis"
            || destination_reasons.contains(&reason)
        {
            continue;
        }
        let record = parse_record(&case["record"]).unwrap();
        let blocked = purpose_block(&record, case["purpose"].as_str().unwrap(), now());
        assert_eq!(
            blocked.is_none(),
            case["expect"]["outcome"] == "ALLOW",
            "{}: {blocked:?}",
            case["name"]
        );
        checked += 1;
    }
    assert!(checked >= 10, "only {checked} vectors applied");
}

fn record(subject: &str, revision: i64, purposes: Value) -> String {
    json!({
        "schema": "consent.v1", "consent_id": "c", "subject_id": subject, "source": "cmp",
        "policy_version": "2026.1", "consent_revision": revision, "status": "active",
        "purposes": purposes, "collected_at": "2026-12-01T00:00:00Z",
        "effective_at": "2026-12-01T00:00:00Z"
    })
    .to_string()
}

fn rule(checks: &[ConsentCheck]) -> ConsentRule {
    ConsentRule {
        column: "consent".into(),
        purpose_column: Some("purpose".into()),
        order_by: Some("event_time".into()),
        checks: checks.iter().map(|c| (*c, Severity::Blocking)).collect(),
    }
}

fn frame() -> DataFrame {
    df!(
        "consent" => [
            Some(record("s1", 1, json!({"analytics": "granted"}))),
            None,
            Some(r#"{"schema":"consent.v1"}"#.to_string()),
            Some(record("s1", 3, json!({"analytics": "granted", "advertising": "denied"}))),
            Some(record("s1", 2, json!({"analytics": "granted"}))),
        ],
        "purpose" => ["analytics", "analytics", "analytics", "advertising", "analytics"],
        "event_time" => ["2026-12-07T01", "2026-12-07T02", "2026-12-07T03", "2026-12-07T04", "2026-12-07T05"],
    )
    .unwrap()
}

fn rows(violations: &[statguardian_validators::Violation], check: &str) -> Vec<usize> {
    violations
        .iter()
        .find(|v| v.check == check)
        .map(|v| v.row_indices.clone())
        .unwrap_or_default()
}

#[test]
fn each_check_reports_its_rows() {
    let violations = ConsentValidator::validate_at(
        &frame(),
        &rule(&[
            ConsentCheck::Required,
            ConsentCheck::ValidRecord,
            ConsentCheck::MonotonicRevision,
            ConsentCheck::PurposeGranted,
        ]),
        now(),
    );
    assert_eq!(rows(&violations, "consent_required"), vec![1]);
    assert_eq!(rows(&violations, "consent_valid_record"), vec![2]);
    // Revision 2 arrives after revision 3 for the same subject.
    assert_eq!(rows(&violations, "consent_monotonic_revision"), vec![4]);
    // Missing (1), invalid (2) and denied advertising (3) are not granted.
    assert_eq!(rows(&violations, "consent_purpose_granted"), vec![1, 2, 3]);
    assert!(violations.iter().all(|v| v.severity == Severity::Blocking));
}

#[test]
fn clean_data_has_no_violations() {
    let df = df!(
        "consent" => [record("s1", 1, json!({"analytics": true})), record("s1", 2, json!({"analytics": true}))],
        "purpose" => ["analytics", "analytics"],
        "event_time" => ["1", "2"],
    )
    .unwrap();
    let violations = ConsentValidator::validate_at(
        &df,
        &rule(&[
            ConsentCheck::Required,
            ConsentCheck::ValidRecord,
            ConsentCheck::MonotonicRevision,
            ConsentCheck::PurposeGranted,
        ]),
        now(),
    );
    assert!(violations.is_empty(), "{violations:?}");
}

#[test]
fn missing_column_is_blocking() {
    let df = df!("other" => [1]).unwrap();
    let violations = ConsentValidator::validate_at(&df, &rule(&[ConsentCheck::Required]), now());
    assert_eq!(violations.len(), 1);
    assert!(violations[0].is_blocking());
}
