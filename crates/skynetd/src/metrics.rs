//! Latency/resource metrics and monotonic span instrumentation for `skynetd`.
//!
//! The JSON shape matches `agent/skynet_agent/eval/metrics.py` so daemon and
//! agent spans can be joined by `request_id`, `action_id`, and `frame_id`.
//! Percentiles use the nearest-rank method over every sample; nothing is
//! trimmed or dropped as an outlier.

use std::collections::{BTreeMap, VecDeque};
use std::fmt;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde::{Deserialize, Serialize, Serializer};
use serde_json::{Map, Value, json};

/// Task 18 span names, in canonical order.
pub const SPAN_NAMES: [&str; 12] = [
    "capture",
    "preprocess",
    "model",
    "validate",
    "policy",
    "inject",
    "verify",
    "preempt",
    "structured",
    "route",
    "dispatch",
    "interaction",
];

/// One instrumented phase of an action loop.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SpanName {
    Capture,
    Preprocess,
    Model,
    Validate,
    Policy,
    Inject,
    Verify,
    Preempt,
    Structured,
    Route,
    Dispatch,
    Interaction,
}

impl SpanName {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Capture => "capture",
            Self::Preprocess => "preprocess",
            Self::Model => "model",
            Self::Validate => "validate",
            Self::Policy => "policy",
            Self::Inject => "inject",
            Self::Verify => "verify",
            Self::Preempt => "preempt",
            Self::Structured => "structured",
            Self::Route => "route",
            Self::Dispatch => "dispatch",
            Self::Interaction => "interaction",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "capture" => Some(Self::Capture),
            "preprocess" => Some(Self::Preprocess),
            "model" => Some(Self::Model),
            "validate" => Some(Self::Validate),
            "policy" => Some(Self::Policy),
            "inject" => Some(Self::Inject),
            "verify" => Some(Self::Verify),
            "preempt" => Some(Self::Preempt),
            "structured" => Some(Self::Structured),
            "route" => Some(Self::Route),
            "dispatch" => Some(Self::Dispatch),
            "interaction" => Some(Self::Interaction),
            _ => None,
        }
    }
}

impl fmt::Display for SpanName {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(self.as_str())
    }
}

/// Errors from metric validation or percentile computation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MetricsError {
    EmptySamples,
    NonFiniteSample,
    InvalidPercentile,
    InvalidSpan(String),
    NonMonotonicTimestamps,
}

impl fmt::Display for MetricsError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::EmptySamples => formatter.write_str("at least one sample is required"),
            Self::NonFiniteSample => formatter.write_str("metric samples must be finite"),
            Self::InvalidPercentile => formatter.write_str("percentile p must be in (0, 100]"),
            Self::InvalidSpan(message) => formatter.write_str(message),
            Self::NonMonotonicTimestamps => formatter.write_str("span end_ns must be >= start_ns"),
        }
    }
}

impl std::error::Error for MetricsError {}

/// Count and nearest-rank percentiles for a sample set.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
pub struct PercentileSummary {
    pub n: usize,
    pub p50: f64,
    pub p95: f64,
    pub p99: f64,
}

/// Nearest-rank percentile over all samples.
pub fn percentile(values: &[f64], p: f64) -> Result<f64, MetricsError> {
    if !p.is_finite() || p <= 0.0 || p > 100.0 {
        return Err(MetricsError::InvalidPercentile);
    }
    let ordered = ordered_samples(values)?;
    Ok(ordered_percentile(&ordered, p))
}

fn ordered_samples(values: &[f64]) -> Result<Vec<f64>, MetricsError> {
    if values.is_empty() {
        return Err(MetricsError::EmptySamples);
    }
    let mut ordered = Vec::with_capacity(values.len());
    for value in values {
        if !value.is_finite() {
            return Err(MetricsError::NonFiniteSample);
        }
        ordered.push(*value);
    }
    ordered.sort_by(f64::total_cmp);
    Ok(ordered)
}

fn ordered_percentile(ordered: &[f64], p: f64) -> f64 {
    let fraction = p / 100.0;
    let rank = ((fraction * ordered.len() as f64).ceil() as usize).max(1);
    ordered[rank.saturating_sub(1).min(ordered.len() - 1)]
}

/// Return `n`, `p50`, `p95`, and `p99` over all samples.
pub fn percentile_summary(values: &[f64]) -> Result<PercentileSummary, MetricsError> {
    let ordered = ordered_samples(values)?;
    Ok(PercentileSummary {
        n: ordered.len(),
        p50: ordered_percentile(&ordered, 50.0),
        p95: ordered_percentile(&ordered, 95.0),
        p99: ordered_percentile(&ordered, 99.0),
    })
}

/// Correlation identifiers attached to a span.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CorrelationIds {
    pub request_id: Option<String>,
    pub action_id: Option<String>,
    pub frame_id: Option<String>,
}

impl CorrelationIds {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn request(mut self, id: impl Into<String>) -> Self {
        self.request_id = Some(id.into());
        self
    }

    pub fn action(mut self, id: impl Into<String>) -> Self {
        self.action_id = Some(id.into());
        self
    }

    pub fn frame(mut self, id: impl Into<String>) -> Self {
        self.frame_id = Some(id.into());
        self
    }
}

/// One completed monotonic-time span.
#[derive(Debug, Clone, PartialEq)]
pub struct Span {
    pub span_id: String,
    pub name: SpanName,
    pub start_ns: u64,
    pub end_ns: u64,
    pub request_id: Option<String>,
    pub action_id: Option<String>,
    pub frame_id: Option<String>,
    pub attributes: Map<String, Value>,
}

impl Span {
    pub fn duration_ms(&self) -> f64 {
        (self.end_ns.saturating_sub(self.start_ns)) as f64 / 1_000_000.0
    }

    /// Wire shape shared with the Python `Span.to_dict()` schema.
    pub fn to_json(&self) -> Value {
        json!({
            "span_id": self.span_id,
            "name": self.name.as_str(),
            "start_ns": self.start_ns,
            "end_ns": self.end_ns,
            "duration_ms": self.duration_ms(),
            "request_id": self.request_id,
            "action_id": self.action_id,
            "frame_id": self.frame_id,
            "attributes": self.attributes,
        })
    }
}

impl Serialize for Span {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        self.to_json().serialize(serializer)
    }
}

/// Same Linux clock as Python time.monotonic_ns() in the same time namespace.
fn default_clock_ns() -> u64 {
    let ts = rustix::time::clock_gettime(rustix::time::ClockId::Monotonic);
    ts.tv_sec as u64 * 1_000_000_000 + ts.tv_nsec as u64
}

type ClockFn = Arc<dyn Fn() -> u64 + Send + Sync>;

struct RecorderInner {
    spans: VecDeque<Span>,
    counter: u64,
}

/// Collect completed spans without background I/O or global locks.
pub struct SpanRecorder {
    clock_ns: ClockFn,
    inner: Mutex<RecorderInner>,
    exported_calls: AtomicU64,
}

impl Default for SpanRecorder {
    fn default() -> Self {
        Self::new()
    }
}

impl fmt::Debug for SpanRecorder {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("SpanRecorder")
            .field("spans", &self.snapshot().len())
            .finish()
    }
}

impl SpanRecorder {
    pub fn new() -> Self {
        Self::with_clock_ns(Arc::new(default_clock_ns))
    }

    /// Construct a recorder with an injected monotonic clock (for tests).
    pub fn with_clock_ns(clock_ns: ClockFn) -> Self {
        Self {
            clock_ns,
            inner: Mutex::new(RecorderInner {
                spans: VecDeque::new(),
                counter: 0,
            }),
            exported_calls: AtomicU64::new(0),
        }
    }

    /// Begin a span; it is completed and stored when the guard is dropped.
    pub fn start(&self, name: SpanName, ids: CorrelationIds) -> ActiveSpan<'_> {
        ActiveSpan {
            recorder: self,
            name,
            start_ns: (self.clock_ns)(),
            ids,
            attributes: Map::new(),
            finished: false,
        }
    }

    /// Record a completed span with explicit timestamps.
    pub fn record(
        &self,
        name: SpanName,
        start_ns: u64,
        end_ns: u64,
        ids: CorrelationIds,
        attributes: Map<String, Value>,
    ) -> Result<Span, MetricsError> {
        if end_ns < start_ns {
            return Err(MetricsError::NonMonotonicTimestamps);
        }
        let mut inner = self.inner.lock().expect("metrics lock");
        inner.counter += 1;
        let span = Span {
            span_id: format!("span-{}", inner.counter),
            name,
            start_ns,
            end_ns,
            request_id: ids.request_id,
            action_id: ids.action_id,
            frame_id: ids.frame_id,
            attributes,
        };
        // A daemon can outlive many sessions. Keep the latest spans only.
        if inner.spans.len() == 4096 {
            inner.spans.pop_front();
        }
        inner.spans.push_back(span.clone());
        Ok(span)
    }

    pub fn snapshot(&self) -> Vec<Span> {
        self.inner
            .lock()
            .expect("metrics lock")
            .spans
            .iter()
            .cloned()
            .collect()
    }

    pub fn export(&self) -> Vec<Value> {
        self.exported_calls.fetch_add(1, Ordering::Relaxed);
        self.snapshot().iter().map(Span::to_json).collect()
    }

    pub fn export_json(&self) -> Value {
        Value::Array(self.export())
    }

    pub fn clear(&self) {
        let mut inner = self.inner.lock().expect("metrics lock");
        inner.spans.clear();
        inner.counter = 0;
    }

    pub fn len(&self) -> usize {
        self.inner.lock().expect("metrics lock").spans.len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn export_count(&self) -> u64 {
        self.exported_calls.load(Ordering::Relaxed)
    }

    fn finish(
        &self,
        name: SpanName,
        start_ns: u64,
        ids: CorrelationIds,
        attributes: Map<String, Value>,
    ) {
        let end_ns = (self.clock_ns)().max(start_ns);
        let _ = self.record(name, start_ns, end_ns, ids, attributes);
    }
}

/// RAII handle for one span. Dropping records the span exactly once.
pub struct ActiveSpan<'a> {
    recorder: &'a SpanRecorder,
    pub name: SpanName,
    pub start_ns: u64,
    pub ids: CorrelationIds,
    pub attributes: Map<String, Value>,
    finished: bool,
}

impl ActiveSpan<'_> {
    pub fn set_attribute(&mut self, key: impl Into<String>, value: impl Into<Value>) {
        self.attributes.insert(key.into(), value.into());
    }

    /// Complete the span explicitly (idempotent with Drop).
    pub fn finish(mut self) {
        self.finish_once();
    }

    fn finish_once(&mut self) {
        if self.finished {
            return;
        }
        self.finished = true;
        self.recorder.finish(
            self.name,
            self.start_ns,
            self.ids.clone(),
            std::mem::take(&mut self.attributes),
        );
    }
}

impl Drop for ActiveSpan<'_> {
    fn drop(&mut self) {
        self.finish_once();
    }
}

/// Group spans by span name.
pub fn spans_by_name(spans: &[Span]) -> BTreeMap<SpanName, Vec<Span>> {
    let mut grouped: BTreeMap<SpanName, Vec<Span>> = BTreeMap::new();
    for span in spans {
        grouped.entry(span.name).or_default().push(span.clone());
    }
    grouped
}

/// Per-span-name nearest-rank summaries over completed spans.
pub fn span_latency_summary(spans: &[Span]) -> BTreeMap<String, PercentileSummary> {
    let mut summary = BTreeMap::new();
    for name in SPAN_NAMES {
        let Some(span_name) = SpanName::parse(name) else {
            continue;
        };
        let values: Vec<f64> = spans
            .iter()
            .filter(|span| span.name == span_name)
            .map(Span::duration_ms)
            .collect();
        if let Ok(stats) = percentile_summary(&values) {
            summary.insert(name.to_owned(), stats);
        }
    }
    summary
}

/// Model-only inference latency in milliseconds.
pub fn model_only_latency_ms(spans: &[Span]) -> Vec<f64> {
    spans
        .iter()
        .filter(|span| span.name == SpanName::Model)
        .map(Span::duration_ms)
        .collect()
}

/// Per-action latency from earliest `capture` start to latest `inject` end.
///
/// Only actions with both a `capture` and an `inject` span are included;
/// incomplete actions are not fabricated.
pub fn click_loop_latency_ms(spans: &[Span]) -> Vec<f64> {
    let mut by_action = BTreeMap::new();
    for span in spans {
        if let Some(action_id) = span.action_id.as_deref() {
            let key = (
                span.request_id.as_deref(),
                action_id,
                span.frame_id.as_deref(),
            );
            by_action.entry(key).or_insert_with(Vec::new).push(span);
        }
    }
    let mut values = Vec::new();
    for group in by_action.values() {
        let capture_start = group
            .iter()
            .filter(|span| span.name == SpanName::Capture)
            .map(|span| span.start_ns)
            .min();
        let inject_end = group
            .iter()
            .filter(|span| {
                span.name == SpanName::Inject
                    && span.attributes.get("ok").and_then(Value::as_bool) != Some(false)
            })
            .map(|span| span.end_ns)
            .max();
        if let (Some(start), Some(end)) = (capture_start, inject_end)
            && end >= start
        {
            values.push((end - start) as f64 / 1_000_000.0);
        }
    }
    values
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn click_loop_rejects_unrelated_and_failed_dispatches() {
        let recorder = SpanRecorder::new();
        let ids = CorrelationIds::new().request("r").action("a").frame("4");
        recorder.start(SpanName::Capture, ids.clone()).finish();
        recorder
            .start(SpanName::Inject, ids.clone().request("other"))
            .finish();
        recorder
            .start(SpanName::Inject, ids.clone().frame("5"))
            .finish();
        let mut failed = recorder.start(SpanName::Inject, ids);
        failed.set_attribute("ok", false);
        failed.finish();
        assert!(click_loop_latency_ms(&recorder.snapshot()).is_empty());
    }

    fn ticks(values: &[u64]) -> ClockFn {
        let values: Arc<Mutex<Vec<u64>>> = Arc::new(Mutex::new(values.to_vec()));
        Arc::new(move || {
            let mut guard = values.lock().expect("ticks");
            if guard.is_empty() { 0 } else { guard.remove(0) }
        })
    }

    #[test]
    fn percentile_uses_nearest_rank_without_trimming() {
        assert_eq!(percentile(&[1.0, 2.0, 3.0, 4.0, 100.0], 50.0), Ok(3.0));
        assert_eq!(percentile(&[1.0, 2.0, 3.0, 4.0, 100.0], 95.0), Ok(100.0));
        assert_eq!(percentile(&[1.0, 2.0, 3.0, 4.0, 100.0], 99.0), Ok(100.0));
        assert_eq!(percentile(&[1.0, 2.0, 3.0, 4.0, 100.0], 100.0), Ok(100.0));
    }

    #[test]
    fn percentile_summary_reports_count_and_percentiles() {
        let summary = percentile_summary(&[1.0, 2.0, 3.0, 4.0, 100.0]).expect("summary");
        assert_eq!(summary.n, 5);
        assert_eq!(summary.p50, 3.0);
        assert_eq!(summary.p95, 100.0);
        assert_eq!(summary.p99, 100.0);
    }

    #[test]
    fn percentile_rejects_empty_invalid_and_non_finite_inputs() {
        assert_eq!(percentile(&[], 50.0), Err(MetricsError::EmptySamples));
        assert_eq!(
            percentile(&[1.0], 0.0),
            Err(MetricsError::InvalidPercentile)
        );
        assert_eq!(
            percentile(&[1.0], 101.0),
            Err(MetricsError::InvalidPercentile)
        );
        assert_eq!(
            percentile(&[1.0], f64::NAN),
            Err(MetricsError::InvalidPercentile)
        );
        assert_eq!(
            percentile(&[f64::INFINITY], 50.0),
            Err(MetricsError::NonFiniteSample)
        );
    }

    #[test]
    fn span_names_match_task18_interface() {
        assert_eq!(
            SPAN_NAMES,
            [
                "capture",
                "preprocess",
                "model",
                "validate",
                "policy",
                "inject",
                "verify",
                "preempt",
                "structured",
                "route",
                "dispatch",
                "interaction"
            ]
        );
        for name in SPAN_NAMES {
            assert_eq!(SpanName::parse(name).expect(name).as_str(), name);
        }
        assert_eq!(SpanName::parse("unknown"), None);
    }

    #[test]
    fn recorder_uses_monotonic_clock_and_correlation_ids() {
        let recorder = SpanRecorder::with_clock_ns(ticks(&[
            1_000_000, 3_000_000, // capture start/end
            3_100_000, 8_000_000, // model start/end
        ]));
        {
            let mut span = recorder.start(
                SpanName::Capture,
                CorrelationIds::new()
                    .request("req-1")
                    .action("act-1")
                    .frame("frame-1"),
            );
            span.set_attribute("seq", 7);
        }
        {
            let mut span = recorder.start(
                SpanName::Model,
                CorrelationIds::new()
                    .request("req-1")
                    .action("act-1")
                    .frame("frame-1"),
            );
            span.set_attribute("retries", 0);
        }
        let spans = recorder.snapshot();
        assert_eq!(spans.len(), 2);
        assert_eq!(spans[0].duration_ms(), 2.0);
        assert_eq!(spans[1].duration_ms(), 4.9);
        assert_eq!(spans[0].request_id.as_deref(), Some("req-1"));
        assert_eq!(spans[0].action_id.as_deref(), Some("act-1"));
        assert_eq!(spans[0].frame_id.as_deref(), Some("frame-1"));
        assert_eq!(spans[0].span_id, "span-1");
        assert_eq!(spans[1].span_id, "span-2");
        let exported = recorder.export();
        assert_eq!(exported[1]["span_id"], "span-2");
        assert_eq!(exported[1]["duration_ms"], 4.9);
        assert_eq!(recorder.export_count(), 1);
    }

    #[test]
    fn model_only_and_click_loop_latency_are_distinct() {
        let recorder = SpanRecorder::with_clock_ns(ticks(&[
            1_000_000, 3_000_000, // capture
            3_000_000, 8_000_000, // model
            8_000_000, 9_000_000, // inject
        ]));
        let ids = CorrelationIds::new().action("act-1");
        recorder.start(SpanName::Capture, ids.clone()).finish();
        recorder.start(SpanName::Model, ids.clone()).finish();
        recorder.start(SpanName::Inject, ids).finish();
        let spans = recorder.snapshot();
        assert_eq!(model_only_latency_ms(&spans), vec![5.0]);
        assert_eq!(click_loop_latency_ms(&spans), vec![8.0]);
        let summary = span_latency_summary(&spans);
        assert_eq!(summary["capture"].p50, 2.0);
        assert_eq!(summary["model"].p95, 5.0);
        assert_eq!(summary["inject"].p99, 1.0);
        assert!(!summary.contains_key("verify"));
    }

    #[test]
    fn incomplete_actions_are_not_fabricated() {
        let recorder = SpanRecorder::with_clock_ns(ticks(&[1_000_000, 2_000_000]));
        recorder
            .start(
                SpanName::Capture,
                CorrelationIds::new().action("act-incomplete"),
            )
            .finish();
        assert!(click_loop_latency_ms(&recorder.snapshot()).is_empty());
    }

    #[test]
    fn record_rejects_backwards_timestamps() {
        let recorder = SpanRecorder::new();
        assert_eq!(
            recorder.record(SpanName::Policy, 10, 9, CorrelationIds::new(), Map::new()),
            Err(MetricsError::NonMonotonicTimestamps)
        );
        assert!(recorder.is_empty());
    }
}
