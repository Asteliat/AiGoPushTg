//! HTTP API: one endpoint that answers "what should the account send?".

use std::sync::Arc;

use axum::extract::{DefaultBodyLimit, State};
use axum::routing::{get, post};
use axum::{Json, Router};
use base64::Engine as _;
use base64::engine::general_purpose::STANDARD as BASE64;
use serde::{Deserialize, Serialize};
use tokio::sync::Mutex;

use crate::ocr::Ocr;
use crate::text::{self, Solution};

/// Longest accepted request body: captcha images are a few kilobytes.
const MAX_BODY_BYTES: usize = 8 * 1024 * 1024;

#[derive(Clone)]
pub struct AppState {
    pub ocr: Option<Arc<Mutex<Ocr>>>,
    pub model_name: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum SolveRequest {
    /// A prompt that asks for a typed answer, e.g. "Сколько будет 7 + 5?".
    Text {
        prompt: String,
        #[serde(default)]
        options: Vec<String>,
    },
    /// An image that contains the answer, optionally with buttons to choose from.
    Image {
        #[serde(default)]
        image_base64: String,
        #[serde(default)]
        options: Vec<String>,
    },
}

#[derive(Debug, Serialize)]
pub struct SolveResponse {
    pub solved: bool,
    pub answer: Option<String>,
    pub solver: Option<String>,
    pub confidence: f32,
    pub reason: String,
    /// The recognised image text before post-processing, for operator diagnostics.
    pub raw: Option<String>,
}

impl SolveResponse {
    fn unsolved(reason: impl Into<String>) -> Self {
        Self {
            solved: false,
            answer: None,
            solver: None,
            confidence: 0.0,
            reason: reason.into(),
            raw: None,
        }
    }
}

pub fn router(state: AppState) -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/v1/solve", post(solve))
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .with_state(state)
}

async fn health(State(state): State<AppState>) -> Json<serde_json::Value> {
    Json(serde_json::json!({
        "status": "ok",
        "ocr": state.ocr.is_some(),
        "model": state.model_name,
    }))
}

async fn solve(State(state): State<AppState>, Json(request): Json<SolveRequest>) -> Json<SolveResponse> {
    let response = match request {
        SolveRequest::Text { prompt, options } => respond_text(&prompt, &options),
        SolveRequest::Image {
            image_base64,
            options,
        } => respond_image(&state, &image_base64, &options).await,
    };
    Json(response)
}

fn respond_text(prompt: &str, options: &[String]) -> SolveResponse {
    let Some(solution) = text::solve_text(prompt) else {
        return SolveResponse::unsolved("в тексте нет распознаваемой задачи");
    };
    finish(solution, options, None)
}

async fn respond_image(state: &AppState, image_base64: &str, options: &[String]) -> SolveResponse {
    let Some(ocr) = state.ocr.as_ref() else {
        return SolveResponse::unsolved("OCR-модель не загружена");
    };
    if image_base64.trim().is_empty() {
        return SolveResponse::unsolved("изображение не передано");
    }
    let bytes = match BASE64.decode(image_base64.trim()) {
        Ok(bytes) => bytes,
        Err(error) => return SolveResponse::unsolved(format!("base64: {error}")),
    };
    let recognition = {
        let mut engine = ocr.lock().await;
        match engine.recognize(&bytes).await {
            Ok(recognition) => recognition,
            Err(error) => return SolveResponse::unsolved(format!("OCR: {error}")),
        }
    };
    let raw = recognition.text.clone();
    if raw.trim().is_empty() {
        return SolveResponse {
            solved: false,
            answer: None,
            solver: Some("ocr".into()),
            confidence: recognition.confidence,
            reason: "OCR вернул пустой текст".into(),
            raw: Some(raw),
        };
    }

    // An arithmetic task drawn as an image: solve the recognised expression instead of
    // sending the raw characters.
    if let Some(solution) = text::solve_text(&raw) {
        if solution.solver == "arithmetic" {
            let mut response = finish(solution, options, Some(raw));
            response.solver = Some("ocr+arithmetic".into());
            response.confidence = response.confidence.min(recognition.confidence);
            return response;
        }
    }

    let solution = Solution {
        answer: text::clean_ocr_answer(&raw),
        solver: "ocr",
        confidence: recognition.confidence,
    };
    finish(solution, options, Some(raw))
}

fn finish(solution: Solution, options: &[String], raw: Option<String>) -> SolveResponse {
    if options.is_empty() {
        return SolveResponse {
            solved: true,
            answer: Some(solution.answer),
            solver: Some(solution.solver.to_string()),
            confidence: solution.confidence,
            reason: "решено".into(),
            raw,
        };
    }
    match text::match_option(&solution.answer, options) {
        Some(option) => SolveResponse {
            solved: true,
            answer: Some(option),
            solver: Some(solution.solver.to_string()),
            confidence: solution.confidence,
            reason: "решено, вариант совпал".into(),
            raw,
        },
        None => SolveResponse {
            solved: false,
            answer: None,
            solver: Some(solution.solver.to_string()),
            confidence: solution.confidence,
            reason: format!("ответ «{}» не совпал с вариантами", solution.answer),
            raw: raw.or(Some(solution.answer)),
        },
    }
}
