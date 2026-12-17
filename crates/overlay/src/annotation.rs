//! Overlay annotation primitives and pure state validation.

use std::fmt;

use serde::{Deserialize, Serialize};

/// Fixed radius used when rendering point annotations.
pub const DEFAULT_POINT_RADIUS: f64 = 6.0;
/// Default font size for text annotations.
pub const DEFAULT_TEXT_SIZE: f64 = 16.0;
/// Maximum text annotation length.
pub const MAX_TEXT_CHARS: usize = 1024;

fn default_text_size() -> f64 {
    DEFAULT_TEXT_SIZE
}

/// Supported non-interactive annotation commands.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum Annotation {
    Point {
        x: f64,
        y: f64,
    },
    Circle {
        x: f64,
        y: f64,
        radius: f64,
    },
    Text {
        x: f64,
        y: f64,
        text: String,
        #[serde(default = "default_text_size")]
        size: f64,
    },
    Clear,
}

impl Annotation {
    /// Validate geometry and text before the annotation enters overlay state.
    pub fn validate(&self) -> Result<(), AnnotationError> {
        match self {
            Self::Point { x, y } => validate_point("point", *x, *y),
            Self::Circle { x, y, radius } => {
                validate_point("circle", *x, *y)?;
                if !radius.is_finite() || *radius <= 0.0 {
                    return Err(AnnotationError(format!(
                        "circle radius must be finite and positive, got {radius}"
                    )));
                }
                Ok(())
            }
            Self::Text { x, y, text, size } => {
                validate_point("text", *x, *y)?;
                if text.is_empty() {
                    return Err(AnnotationError(
                        "text annotation must not be empty".to_owned(),
                    ));
                }
                if text.chars().count() > MAX_TEXT_CHARS {
                    return Err(AnnotationError(format!(
                        "text annotation exceeds {MAX_TEXT_CHARS} characters"
                    )));
                }
                if !size.is_finite() || *size <= 0.0 || *size > 512.0 {
                    return Err(AnnotationError(format!(
                        "text size must be finite and in (0, 512], got {size}"
                    )));
                }
                Ok(())
            }
            Self::Clear => Ok(()),
        }
    }
}

fn validate_point(kind: &str, x: f64, y: f64) -> Result<(), AnnotationError> {
    if !x.is_finite() || !y.is_finite() {
        return Err(AnnotationError(format!(
            "{kind} coordinates must be finite, got ({x}, {y})"
        )));
    }
    Ok(())
}

/// Validation error for an annotation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnnotationError(pub String);

impl fmt::Display for AnnotationError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for AnnotationError {}

/// Pure overlay annotation state. GTK rendering reads this state; control
/// commands mutate it only through validation.
#[derive(Debug, Clone, Default)]
pub struct OverlayState {
    annotations: Vec<Annotation>,
    revision: u64,
    clear_count: u64,
}

impl OverlayState {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn annotations(&self) -> &[Annotation] {
        &self.annotations
    }

    pub fn revision(&self) -> u64 {
        self.revision
    }

    pub fn clear_count(&self) -> u64 {
        self.clear_count
    }

    pub fn point_count(&self) -> usize {
        self.annotations
            .iter()
            .filter(|item| matches!(item, Annotation::Point { .. }))
            .count()
    }

    pub fn circle_count(&self) -> usize {
        self.annotations
            .iter()
            .filter(|item| matches!(item, Annotation::Circle { .. }))
            .count()
    }

    pub fn text_count(&self) -> usize {
        self.annotations
            .iter()
            .filter(|item| matches!(item, Annotation::Text { .. }))
            .count()
    }

    /// Validate and apply one annotation (or clear all annotations).
    pub fn apply(&mut self, annotation: Annotation) -> Result<(), AnnotationError> {
        match annotation {
            Annotation::Clear => {
                self.clear();
                Ok(())
            }
            other => {
                other.validate()?;
                self.annotations.push(other);
                self.revision = self.revision.saturating_add(1);
                Ok(())
            }
        }
    }

    /// Clear all annotations (used by the explicit clear command and by stop).
    pub fn clear(&mut self) {
        self.annotations.clear();
        self.revision = self.revision.saturating_add(1);
        self.clear_count = self.clear_count.saturating_add(1);
    }
}
