use std::sync::Arc;

use axum::body::Body;
use axum::http::Request;
use base64::Engine as _;
use captcha_solver::api::{AppState, router};
use captcha_solver::ocr::Ocr;
use http_body_util::BodyExt;
use tokio::sync::Mutex;
use tower::ServiceExt;

fn text_state() -> AppState {
    AppState {
        ocr: None,
        model_name: None,
    }
}

async fn post(app: axum::Router, body: serde_json::Value) -> serde_json::Value {
    let request = Request::builder()
        .method("POST")
        .uri("/v1/solve")
        .header("content-type", "application/json")
        .body(Body::from(body.to_string()))
        .expect("request builds");
    let response = app.oneshot(request).await.expect("response");
    assert_eq!(response.status(), 200);
    let bytes = response
        .into_body()
        .collect()
        .await
        .expect("body")
        .to_bytes();
    serde_json::from_slice(&bytes).expect("json")
}

#[tokio::test]
async fn health_reports_state() {
    let request = Request::builder()
        .uri("/health")
        .body(Body::empty())
        .expect("request builds");
    let response = router(text_state()).oneshot(request).await.expect("response");
    assert_eq!(response.status(), 200);
    let bytes = response
        .into_body()
        .collect()
        .await
        .expect("body")
        .to_bytes();
    let json: serde_json::Value = serde_json::from_slice(&bytes).expect("json");
    assert_eq!(json["status"], "ok");
    assert_eq!(json["ocr"], false);
}

#[tokio::test]
async fn solves_text_captcha() {
    let json = post(
        router(text_state()),
        serde_json::json!({"kind": "text", "prompt": "Сколько будет 7 + 5?"}),
    )
    .await;
    assert_eq!(json["solved"], true);
    assert_eq!(json["answer"], "12");
    assert_eq!(json["solver"], "arithmetic");
    assert!(json["confidence"].as_f64().unwrap() > 0.9);
}

#[tokio::test]
async fn refuses_unknown_text_captcha() {
    let json = post(
        router(text_state()),
        serde_json::json!({"kind": "text", "prompt": "Нажмите кнопку ниже"}),
    )
    .await;
    assert_eq!(json["solved"], false);
    assert!(json["answer"].is_null());
}

#[tokio::test]
async fn picks_matching_option() {
    let json = post(
        router(text_state()),
        serde_json::json!({
            "kind": "text",
            "prompt": "Сколько будет 7 + 5?",
            "options": ["7", "12", "Отмена"],
        }),
    )
    .await;
    assert_eq!(json["solved"], true);
    assert_eq!(json["answer"], "12");
}

#[tokio::test]
async fn reports_answer_that_matches_no_option() {
    let json = post(
        router(text_state()),
        serde_json::json!({
            "kind": "text",
            "prompt": "Сколько будет 7 + 5?",
            "options": ["7", "9"],
        }),
    )
    .await;
    assert_eq!(json["solved"], false);
    assert_eq!(json["raw"], "12");
}

#[tokio::test]
async fn image_without_model_is_reported() {
    let json = post(
        router(text_state()),
        serde_json::json!({"kind": "image", "image_base64": "aGk="}),
    )
    .await;
    assert_eq!(json["solved"], false);
    assert!(json["reason"].as_str().unwrap().contains("OCR"));
}

#[tokio::test]
async fn recognises_fixture_images() {
    let manifest = std::path::Path::new(env!("CARGO_MANIFEST_DIR"));
    let model = manifest.join("models/common_old.onnx");
    if !model.exists() {
        eprintln!("model file is missing, skipping OCR test");
        return;
    }
    let engine = Ocr::load(&model).expect("model loads");
    let state = AppState {
        ocr: Some(Arc::new(Mutex::new(engine))),
        model_name: Some("common_old.onnx".into()),
    };
    for (fixture, expected) in [
        ("captcha_4f9a.png", "4f9a"),
        ("captcha_7X2B.png", "7X2B"),
    ] {
        let path = manifest.join("tests").join("fixtures").join(fixture);
        let bytes = std::fs::read(&path).expect("fixture is readable");
        let encoded = base64::engine::general_purpose::STANDARD.encode(&bytes);
        let json = post(
            router(state.clone()),
            serde_json::json!({"kind": "image", "image_base64": encoded}),
        )
        .await;
        assert_eq!(json["solved"], true, "fixture {fixture}: {json}");
        assert_eq!(json["answer"], expected, "fixture {fixture}: {json}");
        assert_eq!(json["solver"], "ocr", "fixture {fixture}: {json}");
    }
}
