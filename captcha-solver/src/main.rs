use std::sync::Arc;

use captcha_solver::api::{self, AppState};
use captcha_solver::ocr::Ocr;
use tokio::net::TcpListener;
use tokio::sync::Mutex;
use tracing::{info, warn};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info".into()),
        )
        .init();

    let port: u16 = std::env::var("PORT")
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(8081);
    let model_path = std::env::var("CAPTCHA_MODEL_PATH")
        .unwrap_or_else(|_| "models/common_old.onnx".to_string());

    let (ocr, model_name) = match Ocr::load(&model_path) {
        Ok(engine) => {
            info!(model = %model_path, "OCR model loaded");
            (Some(Arc::new(Mutex::new(engine))), Some(model_path))
        }
        Err(error) => {
            warn!(model = %model_path, %error, "OCR disabled: text captchas still work");
            (None, None)
        }
    };

    let listener = TcpListener::bind(("0.0.0.0", port)).await?;
    info!(port, "captcha-solver listening");
    axum::serve(listener, api::router(AppState { ocr, model_name }))
        .with_graceful_shutdown(shutdown_signal())
        .await?;
    Ok(())
}

async fn shutdown_signal() {
    let _ = tokio::signal::ctrl_c().await;
}
