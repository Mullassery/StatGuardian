use indexmap::IndexMap;
use pest::Parser;
use pest_derive::Parser;

use crate::ast::*;
use crate::error::{CoreError, CoreResult};

// SECURITY: Prevent ReDoS (Regular Expression Denial of Service) attacks
const MAX_INPUT_SIZE: usize = 10 * 1024 * 1024; // 10MB input limit

#[derive(Parser)]
#[grammar = "src/parser/grammar.pest"]
pub struct ContractParser;

/// `string_literal` is atomic (`@` in the grammar) so `Pair::as_str()` on it
/// returns the literal text *including* the surrounding double quotes.
/// Every call site that reads a `string_literal` pair's text as a value
/// (rather than re-parsing it) must strip exactly one leading/trailing `"`,
/// or the quotes end up embedded in the value itself.
fn unquote(raw: &str) -> String {
    raw.strip_prefix('"')
        .and_then(|s| s.strip_suffix('"'))
        .unwrap_or(raw)
        .to_string()
}

pub fn parse(input: &str) -> CoreResult<Vec<DataContract>> {
    // Check input size to prevent ReDoS vulnerabilities
    if input.len() > MAX_INPUT_SIZE {
        return Err(CoreError::Parse(Box::new(
            pest::error::Error::<Rule>::new_from_pos(
                pest::error::ErrorVariant::CustomError {
                    message: format!("Input exceeds maximum size of {} bytes", MAX_INPUT_SIZE),
                },
                pest::Position::new(input, 0).unwrap(),
            ),
        )));
    }

    let pairs =
        ContractParser::parse(Rule::contract, input).map_err(|e| CoreError::Parse(Box::new(e)))?;

    let mut contracts = Vec::new();

    for pair in pairs {
        for inner in pair.into_inner() {
            if inner.as_rule() == Rule::dataset_def {
                contracts.push(parse_dataset(inner)?);
            }
        }
    }

    Ok(contracts)
}

fn parse_dataset(pair: pest::iterators::Pair<Rule>) -> CoreResult<DataContract> {
    let mut inner = pair.into_inner();
    let name = inner.next().unwrap().as_str().to_string();
    let mut contract = DataContract::new(name);

    for section in inner {
        if section.as_rule() == Rule::section {
            let inner = section.into_inner().next().unwrap();
            match inner.as_rule() {
                Rule::schema_section => contract.schema = parse_schema(inner)?,
                Rule::quality_section => {
                    let (qr, ccr) = parse_quality(inner)?;
                    contract.quality_rules = qr;
                    contract.cross_column_rules = ccr;
                }
                Rule::stats_section => contract.stats_rules = parse_stats(inner)?,
                Rule::anomaly_section => contract.anomaly_rules = parse_anomalies(inner)?,
                Rule::stream_section => contract.stream_config = Some(parse_stream(inner)?),
                Rule::consent_section => contract.consent = Some(parse_consent(inner)?),
                _ => {}
            }
        }
    }

    Ok(contract)
}

// ── Schema ────────────────────────────────────────────────────────────────────

fn parse_schema(pair: pest::iterators::Pair<Rule>) -> CoreResult<Vec<FieldDef>> {
    let mut fields = Vec::new();
    for field in pair.into_inner() {
        if field.as_rule() == Rule::field_def {
            fields.push(parse_field(field)?);
        }
    }
    Ok(fields)
}

fn parse_field(pair: pest::iterators::Pair<Rule>) -> CoreResult<FieldDef> {
    let mut inner = pair.into_inner();
    let name = inner.next().unwrap().as_str().to_string();
    let data_type = parse_data_type(inner.next().unwrap())?;
    let mut constraints = Vec::new();
    for c in inner {
        if c.as_rule() == Rule::constraint {
            constraints.push(parse_constraint(c)?);
        }
    }
    Ok(FieldDef {
        name,
        data_type,
        constraints,
    })
}

fn parse_data_type(pair: pest::iterators::Pair<Rule>) -> CoreResult<DataType> {
    Ok(match pair.as_str() {
        "int" => DataType::Int,
        "float" => DataType::Float,
        "string" => DataType::String,
        "bool" => DataType::Bool,
        "date" => DataType::Date,
        "datetime" => DataType::Datetime,
        "bytes" => DataType::Bytes,
        other => return Err(CoreError::Unsupported(format!("unknown type: {other}"))),
    })
}

fn parse_constraint(pair: pest::iterators::Pair<Rule>) -> CoreResult<Constraint> {
    let inner = pair.into_inner().next().unwrap();
    Ok(match inner.as_rule() {
        Rule::not_null => Constraint::NotNull,
        Rule::unique => Constraint::Unique,
        Rule::positive => Constraint::Positive,
        Rule::negative => Constraint::Negative,
        Rule::primary_key => Constraint::PrimaryKey,
        Rule::coerce_constraint => Constraint::Coerce,
        Rule::regex_constraint => {
            let s = inner.into_inner().next().unwrap().as_str();
            Constraint::Regex {
                pattern: unquote(s),
            }
        }
        Rule::between_constraint => {
            let mut nums = inner.into_inner();
            let min = nums.next().unwrap().as_str().parse::<f64>().unwrap();
            let max = nums.next().unwrap().as_str().parse::<f64>().unwrap();
            Constraint::Between { min, max }
        }
        Rule::min_constraint => {
            let v = inner
                .into_inner()
                .next()
                .unwrap()
                .as_str()
                .parse::<f64>()
                .unwrap();
            Constraint::Min { value: v }
        }
        Rule::max_constraint => {
            let v = inner
                .into_inner()
                .next()
                .unwrap()
                .as_str()
                .parse::<f64>()
                .unwrap();
            Constraint::Max { value: v }
        }
        Rule::len_constraint => {
            let mut nums = inner.into_inner();
            let min = nums.next().unwrap().as_str().parse::<f64>().unwrap() as usize;
            let max = nums.next().unwrap().as_str().parse::<f64>().unwrap() as usize;
            Constraint::Len { min, max }
        }
        Rule::enum_constraint => {
            let values = inner.into_inner().map(|p| unquote(p.as_str())).collect();
            Constraint::Enum { values }
        }
        Rule::foreign_key => {
            let mut parts = inner.into_inner();
            let table = parts.next().unwrap().as_str().to_string();
            let column = parts.next().unwrap().as_str().to_string();
            Constraint::ForeignKey { table, column }
        }
        other => {
            return Err(CoreError::Unsupported(format!(
                "unknown constraint: {other:?}"
            )))
        }
    })
}

// ── Quality ───────────────────────────────────────────────────────────────────

fn parse_quality(
    pair: pest::iterators::Pair<Rule>,
) -> CoreResult<(Vec<QualityRule>, Vec<CrossColumnRule>)> {
    let mut quality_rules = Vec::new();
    let mut cross_column_rules = Vec::new();
    for r in pair.into_inner() {
        match r.as_rule() {
            Rule::quality_rule => quality_rules.push(parse_quality_rule(r)?),
            Rule::cross_column_rule => cross_column_rules.push(parse_cross_column_rule(r)?),
            _ => {}
        }
    }
    Ok((quality_rules, cross_column_rules))
}

fn parse_quality_rule(pair: pest::iterators::Pair<Rule>) -> CoreResult<QualityRule> {
    let mut inner = pair.into_inner();

    let first = inner.next().unwrap();
    let (severity, metric_pair) = if first.as_rule() == Rule::severity_prefix {
        let sev = parse_severity(first)?;
        (sev, inner.next().unwrap())
    } else {
        (Severity::default(), first)
    };

    let mut metric_inner = metric_pair.into_inner();
    let metric = parse_metric_fn(metric_inner.next().unwrap())?;
    let column = metric_inner.next().unwrap().as_str().to_string();

    let op = parse_comparison_op(inner.next().unwrap())?;
    let threshold = inner.next().unwrap().as_str().parse::<f64>().unwrap();

    Ok(QualityRule {
        metric,
        column,
        op,
        threshold,
        severity,
    })
}

fn parse_cross_column_rule(pair: pest::iterators::Pair<Rule>) -> CoreResult<CrossColumnRule> {
    let mut inner = pair.into_inner();

    let first = inner.next().unwrap();
    let (severity, assert_col_pair) = if first.as_rule() == Rule::severity_prefix {
        (parse_severity(first)?, inner.next().unwrap())
    } else {
        (Severity::default(), first)
    };

    let assert_column = assert_col_pair.as_str().to_string();
    let assert_op = parse_comparison_op(inner.next().unwrap())?;
    let assert_value = parse_literal_value(inner.next().unwrap())?;
    let when_column = inner.next().unwrap().as_str().to_string();
    let when_op = parse_comparison_op(inner.next().unwrap())?;
    let when_value = parse_literal_value(inner.next().unwrap())?;

    Ok(CrossColumnRule {
        assert_column,
        assert_op,
        assert_value,
        when_column,
        when_op,
        when_value,
        severity,
    })
}

fn parse_literal_value(pair: pest::iterators::Pair<Rule>) -> CoreResult<LiteralValue> {
    let inner = pair.into_inner().next().unwrap();
    Ok(match inner.as_rule() {
        Rule::number => LiteralValue::Number(inner.as_str().parse::<f64>().unwrap()),
        Rule::string_literal => LiteralValue::Str(unquote(inner.as_str())),
        Rule::boolean => LiteralValue::Bool(inner.as_str() == "true"),
        other => {
            return Err(CoreError::Unsupported(format!(
                "unknown literal: {other:?}"
            )))
        }
    })
}

fn parse_metric_fn(pair: pest::iterators::Pair<Rule>) -> CoreResult<MetricFn> {
    Ok(match pair.as_str() {
        "completeness" => MetricFn::Completeness,
        "uniqueness" => MetricFn::Uniqueness,
        "validity" => MetricFn::Validity,
        "consistency" => MetricFn::Consistency,
        "freshness" => MetricFn::Freshness,
        "non_null_rate" => MetricFn::NonNullRate,
        other => return Err(CoreError::Unsupported(format!("unknown metric: {other}"))),
    })
}

fn parse_comparison_op(pair: pest::iterators::Pair<Rule>) -> CoreResult<ComparisonOp> {
    Ok(match pair.as_str() {
        ">" => ComparisonOp::Gt,
        "<" => ComparisonOp::Lt,
        ">=" => ComparisonOp::Gte,
        "<=" => ComparisonOp::Lte,
        "==" => ComparisonOp::Eq,
        "!=" => ComparisonOp::Neq,
        other => return Err(CoreError::Unsupported(format!("unknown op: {other}"))),
    })
}

fn parse_severity(pair: pest::iterators::Pair<Rule>) -> CoreResult<Severity> {
    let level = pair.into_inner().next().unwrap().as_str();
    Ok(match level {
        "info" => Severity::Info,
        "warning" => Severity::Warning,
        "error" => Severity::Error,
        "blocking" => Severity::Blocking,
        other => return Err(CoreError::Unsupported(format!("unknown severity: {other}"))),
    })
}

// ── Stats ─────────────────────────────────────────────────────────────────────

fn parse_stats(pair: pest::iterators::Pair<Rule>) -> CoreResult<Vec<StatsRule>> {
    let mut rules = Vec::new();
    for r in pair.into_inner() {
        if r.as_rule() == Rule::stats_rule {
            rules.push(parse_stats_rule(r)?);
        }
    }
    Ok(rules)
}

fn parse_stats_rule(pair: pest::iterators::Pair<Rule>) -> CoreResult<StatsRule> {
    let mut inner = pair.into_inner();

    let first = inner.next().unwrap();
    let (severity, col_pair) = if first.as_rule() == Rule::severity_prefix {
        (parse_severity(first)?, inner.next().unwrap())
    } else {
        (Severity::default(), first)
    };

    let column = col_pair.as_str().to_string();
    let stat = parse_stat_fn(inner.next().unwrap())?;
    let op = parse_comparison_op(inner.next().unwrap())?;
    let threshold = inner.next().unwrap().as_str().parse::<f64>().unwrap();

    Ok(StatsRule {
        column,
        stat,
        op,
        threshold,
        severity,
    })
}

fn parse_stat_fn(pair: pest::iterators::Pair<Rule>) -> CoreResult<StatFn> {
    Ok(match pair.as_str() {
        "mean" => StatFn::Mean,
        "std" => StatFn::Std,
        "median" => StatFn::Median,
        "min" => StatFn::Min,
        "max" => StatFn::Max,
        "p05" => StatFn::P05,
        "p95" => StatFn::P95,
        "p99" => StatFn::P99,
        "p999" => StatFn::P999,
        other => return Err(CoreError::Unsupported(format!("unknown stat fn: {other}"))),
    })
}

// ── Anomalies ─────────────────────────────────────────────────────────────────

fn parse_anomalies(pair: pest::iterators::Pair<Rule>) -> CoreResult<Vec<AnomalyRule>> {
    let mut rules = Vec::new();
    for r in pair.into_inner() {
        if r.as_rule() == Rule::anomaly_rule {
            rules.push(parse_anomaly_rule(r)?);
        }
    }
    Ok(rules)
}

fn parse_anomaly_rule(pair: pest::iterators::Pair<Rule>) -> CoreResult<AnomalyRule> {
    let mut inner = pair.into_inner();

    let first = inner.next().unwrap();
    let (severity, fn_pair) = if first.as_rule() == Rule::severity_prefix {
        (parse_severity(first)?, inner.next().unwrap())
    } else {
        (Severity::default(), first)
    };

    let function = parse_anomaly_fn(fn_pair)?;
    let column = inner.next().unwrap().as_str().to_string();

    let mut args = IndexMap::new();
    for arg in inner {
        if arg.as_rule() == Rule::named_arg {
            let mut parts = arg.into_inner();
            let k = parts.next().unwrap().as_str().to_string();
            let v = unquote(parts.next().unwrap().as_str());
            args.insert(k, v);
        }
    }

    Ok(AnomalyRule {
        function,
        column,
        args,
        severity,
    })
}

fn parse_anomaly_fn(pair: pest::iterators::Pair<Rule>) -> CoreResult<AnomalyFn> {
    Ok(match pair.as_str() {
        "detect_outliers" => AnomalyFn::DetectOutliers,
        "detect_nulls" => AnomalyFn::DetectNulls,
        "detect_duplicates" => AnomalyFn::DetectDuplicates,
        "detect_pattern_breaks" => AnomalyFn::DetectPatternBreaks,
        "detect_cardinality_explosion" => AnomalyFn::DetectCardinalityExplosion,
        other => {
            return Err(CoreError::Unsupported(format!(
                "unknown anomaly fn: {other}"
            )))
        }
    })
}

// ── Streaming ─────────────────────────────────────────────────────────────────

fn parse_stream(pair: pest::iterators::Pair<Rule>) -> CoreResult<StreamConfig> {
    let mut cfg = StreamConfig::default();
    // Each item here is a `stream_option` pair (the grammar's alternation
    // wrapper), not directly a `stream_window`/`stream_watermark`/
    // `stream_emit` pair — unwrap one more level to reach the real rule.
    for wrapper in pair.into_inner() {
        let opt = wrapper.into_inner().next().unwrap();
        match opt.as_rule() {
            Rule::stream_window => {
                cfg.window = Some(unquote(opt.into_inner().next().unwrap().as_str()))
            }
            Rule::stream_watermark => {
                cfg.watermark = Some(unquote(opt.into_inner().next().unwrap().as_str()))
            }
            Rule::stream_emit => {
                cfg.emit = Some(unquote(opt.into_inner().next().unwrap().as_str()))
            }
            _ => {}
        }
    }
    Ok(cfg)
}

// ── Consent ───────────────────────────────────────────────────────────────────

fn parse_consent(pair: pest::iterators::Pair<Rule>) -> CoreResult<ConsentRule> {
    let mut column = None;
    let mut purpose_column = None;
    let mut order_by = None;
    let mut checks = Vec::new();
    for item in pair.into_inner() {
        match item.as_rule() {
            Rule::consent_option => {
                let mut parts = item.into_inner();
                let key = parts.next().unwrap().as_str();
                let value = unquote(parts.next().unwrap().as_str());
                match key {
                    "column" => column = Some(value),
                    "purpose_column" => purpose_column = Some(value),
                    _ => order_by = Some(value),
                }
            }
            Rule::consent_check => {
                let mut severity = Severity::Error;
                let mut name = "";
                for part in item.into_inner() {
                    match part.as_rule() {
                        Rule::severity_prefix => severity = parse_severity(part)?,
                        _ => name = part.as_str(),
                    }
                }
                let check = match name {
                    "required" => ConsentCheck::Required,
                    "valid_record" => ConsentCheck::ValidRecord,
                    "monotonic_revision" => ConsentCheck::MonotonicRevision,
                    _ => ConsentCheck::PurposeGranted,
                };
                checks.push((check, severity));
            }
            _ => {}
        }
    }
    let column = column.ok_or_else(|| CoreError::Compile {
        message: "consent section needs column = \"<column>\"".to_string(),
    })?;
    if checks
        .iter()
        .any(|(c, _)| *c == ConsentCheck::PurposeGranted)
        && purpose_column.is_none()
    {
        return Err(CoreError::Compile {
            message: "consent check purpose_granted needs purpose_column".to_string(),
        });
    }
    if checks.is_empty() {
        return Err(CoreError::Compile {
            message: "consent section lists no checks".to_string(),
        });
    }
    Ok(ConsentRule {
        column,
        purpose_column,
        order_by,
        checks,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_DSL: &str = r#"
dataset users {
    schema {
        id: int, not_null, unique, primary_key
        email: string, regex="^[^@]+@[^@]+\.[^@]+$"
        age: int, between(0, 120)
        country: string, not_null
        score: float, min=0.0, max=1.0
    }
    quality {
        completeness(id) > 0.99
        @warning: uniqueness(email) == 1.0
    }
    stats {
        age.mean drift < 0.1
        age.std drift < 0.2
    }
    anomalies {
        detect_outliers(age, method="iqr")
        @blocking: detect_duplicates(id)
    }
}
"#;

    const CROSS_COL_DSL: &str = r#"
dataset orders {
    schema {
        order_id: string, not_null
        amount:   float,  not_null
        status:   string, not_null, enum=["pending","paid","cancelled"]
        discount: float
    }
    quality {
        completeness(order_id) > 0.999
        @blocking: assert amount > 0.0 when status == "paid"
        @warning:  assert discount >= 0.0 when status == "paid"
        assert amount < 10000.0 when status != "cancelled"
    }
}
"#;

    #[test]
    fn test_parse_full_contract() {
        let contracts = parse(SAMPLE_DSL).expect("parse failed");
        assert_eq!(contracts.len(), 1);
        let c = &contracts[0];
        assert_eq!(c.name, "users");
        assert_eq!(c.schema.len(), 5);
        assert_eq!(c.quality_rules.len(), 2);
        assert_eq!(c.cross_column_rules.len(), 0);
        assert_eq!(c.stats_rules.len(), 2);
        assert_eq!(c.anomaly_rules.len(), 2);
    }

    #[test]
    fn test_parse_cross_column_rules() {
        let contracts = parse(CROSS_COL_DSL).expect("parse failed");
        let c = &contracts[0];
        assert_eq!(c.quality_rules.len(), 1);
        assert_eq!(c.cross_column_rules.len(), 3);

        let r0 = &c.cross_column_rules[0];
        assert_eq!(r0.assert_column, "amount");
        assert_eq!(r0.assert_op, ComparisonOp::Gt);
        assert_eq!(r0.assert_value, LiteralValue::Number(0.0));
        assert_eq!(r0.when_column, "status");
        assert_eq!(r0.when_op, ComparisonOp::Eq);
        assert_eq!(r0.when_value, LiteralValue::Str("paid".into()));
        assert_eq!(r0.severity, Severity::Blocking);

        let r2 = &c.cross_column_rules[2];
        assert_eq!(r2.when_op, ComparisonOp::Neq);
        assert_eq!(r2.severity, Severity::Error); // default
    }

    #[test]
    fn test_field_types_and_constraints() {
        let contracts = parse(SAMPLE_DSL).unwrap();
        let schema = &contracts[0].schema;
        assert_eq!(schema[0].name, "id");
        assert!(schema[0].constraints.contains(&Constraint::NotNull));
        assert!(schema[1]
            .constraints
            .iter()
            .any(|c| matches!(c, Constraint::Regex { .. })));
        assert!(schema[2].constraints.iter().any(
            |c| matches!(c, Constraint::Between { min, max } if *min == 0.0 && *max == 120.0)
        ));
    }

    #[test]
    fn test_severity_prefix() {
        let contracts = parse(SAMPLE_DSL).unwrap();
        let quality = &contracts[0].quality_rules;
        assert_eq!(quality[0].severity, Severity::Error);
        assert_eq!(quality[1].severity, Severity::Warning);
    }

    // Regression tests for a quote-stripping bug: `string_literal` is an
    // atomic pest rule, so `Pair::as_str()` on it includes the surrounding
    // `"` characters. `regex=`, `enum=[...]`, and anomaly named args
    // (e.g. `method="iqr"`) each read a `string_literal` pair's raw text
    // directly instead of going through `parse_literal_value`'s unquoting,
    // so the stored value was literally `"^[^@]+@[^@]+\.[^@]+$"` (quotes
    // included) instead of `^[^@]+@[^@]+\.[^@]+$` — which meant the regex,
    // enum, and method constraints never matched anything, for anyone,
    // always. See docs/ROADMAP_HONEST.md "Known regressions" for the
    // original (unfixed) write-up of this bug.
    #[test]
    fn test_regex_constraint_pattern_is_unquoted() {
        let contracts = parse(SAMPLE_DSL).unwrap();
        let email_field = &contracts[0].schema[1];
        let pattern = email_field
            .constraints
            .iter()
            .find_map(|c| match c {
                Constraint::Regex { pattern } => Some(pattern.clone()),
                _ => None,
            })
            .expect("email field should have a Regex constraint");
        assert_eq!(pattern, r"^[^@]+@[^@]+\.[^@]+$");
        assert!(!pattern.starts_with('"') && !pattern.ends_with('"'));
    }

    #[test]
    fn test_enum_constraint_values_are_unquoted() {
        let contracts = parse(CROSS_COL_DSL).unwrap();
        let status_field = &contracts[0].schema[2];
        let values = status_field
            .constraints
            .iter()
            .find_map(|c| match c {
                Constraint::Enum { values } => Some(values.clone()),
                _ => None,
            })
            .expect("status field should have an Enum constraint");
        assert_eq!(values, vec!["pending", "paid", "cancelled"]);
        assert!(values.iter().all(|v| !v.contains('"')));
    }

    #[test]
    fn test_anomaly_named_arg_is_unquoted() {
        let contracts = parse(SAMPLE_DSL).unwrap();
        let outlier_rule = &contracts[0].anomaly_rules[0];
        assert_eq!(
            outlier_rule.args.get("method").map(String::as_str),
            Some("iqr")
        );
    }

    #[test]
    fn test_stream_config_values_are_unquoted() {
        let dsl = r#"
dataset events {
    schema {
        ts: datetime, not_null
    }
    stream {
        window="5m"
        watermark="30s"
        emit="on_watermark"
    }
}
"#;
        let contracts = parse(dsl).unwrap();
        let stream = contracts[0].stream_config.as_ref().expect("stream config");
        assert_eq!(stream.window.as_deref(), Some("5m"));
        assert_eq!(stream.watermark.as_deref(), Some("30s"));
        assert_eq!(stream.emit.as_deref(), Some("on_watermark"));
    }

    #[test]
    fn test_consent_section() {
        let dsl = r#"
dataset events {
    schema { event_id: string, not_null }
    consent {
        column = "consent"
        purpose_column = "purpose"
        order_by = "event_time"
        @blocking: required
        valid_record
        @warning: monotonic_revision
        purpose_granted
    }
}
"#;
        let contract = &parse(dsl).unwrap()[0];
        let consent = contract.consent.as_ref().unwrap();
        assert_eq!(consent.column, "consent");
        assert_eq!(consent.purpose_column.as_deref(), Some("purpose"));
        assert_eq!(consent.order_by.as_deref(), Some("event_time"));
        assert_eq!(
            consent.checks,
            vec![
                (ConsentCheck::Required, Severity::Blocking),
                (ConsentCheck::ValidRecord, Severity::Error),
                (ConsentCheck::MonotonicRevision, Severity::Warning),
                (ConsentCheck::PurposeGranted, Severity::Error),
            ]
        );
    }

    #[test]
    fn test_consent_section_requires_column_and_purpose_column() {
        assert!(parse("dataset d { consent { required } }").is_err());
        assert!(parse("dataset d { consent { column = \"c\" purpose_granted } }").is_err());
        assert!(parse("dataset d { consent { column = \"c\" } }").is_err());
    }
}
