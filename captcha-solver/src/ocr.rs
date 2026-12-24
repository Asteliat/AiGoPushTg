//! Image captcha recognition with the ddddocr ONNX model.
//!
//! The pipeline matches the reference implementation: resize to a height of 64 pixels
//! keeping the aspect ratio, convert to grayscale, normalise, run the model and decode
//! the output with CTC. No network access and no API keys are involved.

use std::path::Path;
use std::sync::{LazyLock, OnceLock};

use image::imageops::FilterType;
use ort::Error as OrtError;
use ort::environment::Environment;
use ort::session::{RunOptions, Session, SessionInputValue, SessionInputs};
use ort::value::{TensorValueType, Value};

static CHARSET: LazyLock<Vec<String>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../assets/charset.json"))
        .expect("charset.json must be a JSON array of strings")
});

static ENVIRONMENT: OnceLock<Environment> = OnceLock::new();

fn environment() -> Result<&'static Environment, OcrError> {
    if ENVIRONMENT.get().is_none() {
        let built = ort::init().build()?;
        let _ = ENVIRONMENT.set(built);
    }
    ENVIRONMENT
        .get()
        .ok_or_else(|| OcrError::Output("ORT environment was not initialised".into()))
}

#[derive(Debug, thiserror::Error)]
pub enum OcrError {
    #[error("image error: {0}")]
    Image(#[from] image::ImageError),
    #[error("onnx runtime error: {0}")]
    Ort(#[from] OrtError),
    #[error("invalid image: {0}")]
    Invalid(String),
    #[error("unexpected model output: {0}")]
    Output(String),
}

/// Recognised text with the mean confidence of the decoded sequence.
#[derive(Debug, Clone, PartialEq)]
pub struct Recognition {
    pub text: String,
    pub confidence: f32,
}

#[derive(Clone, Copy)]
enum Normalization {
    /// Pixel values in `[0, 1]`, as used by the reference implementation.
    Unit,
    /// Pixel values in `[-1, 1]`, as used by older model exports.
    Centered,
}

impl Normalization {
    fn apply(self, pixel: u8) -> f32 {
        let value = f32::from(pixel) / 255.0;
        match self {
            Normalization::Unit => value,
            Normalization::Centered => (value - 0.5) / 0.5,
        }
    }
}

pub struct Ocr {
    session: Session,
}

impl Ocr {
    /// Load the ONNX model. The session is reused for every request.
    pub fn load(path: impl AsRef<Path>) -> Result<Self, OcrError> {
        let session = Session::builder(environment()?)?.commit_from_file(path)?;
        Ok(Self { session })
    }

    /// Recognise a captcha image. Falls back to the alternative normalisation when the
    /// first pass returns nothing, which happens with inverted or washed-out images.
    pub async fn recognize(&mut self, image: &[u8]) -> Result<Recognition, OcrError> {
        for mode in [Normalization::Unit, Normalization::Centered] {
            let recognition = self.run(image, mode).await?;
            if !recognition.text.trim().is_empty() {
                return Ok(recognition);
            }
        }
        Ok(Recognition {
            text: String::new(),
            confidence: 0.0,
        })
    }

    async fn run(&mut self, image: &[u8], mode: Normalization) -> Result<Recognition, OcrError> {
        let decoded = image::load_from_memory(image)?;
        if decoded.width() == 0 || decoded.height() == 0 {
            return Err(OcrError::Invalid("empty image".into()));
        }
        let width = ((decoded.width() as f32) * (64.0 / decoded.height() as f32))
            .round()
            .max(1.0) as u32;
        let resized = decoded.resize_exact(width, 64, FilterType::Lanczos3);
        let gray = resized.to_luma8();
        let data: Vec<f32> = gray
            .pixels()
            .map(|pixel| mode.apply(pixel.0[0]))
            .collect();
        let shape = vec![1usize, 1, gray.height() as usize, gray.width() as usize];
        let input = SessionInputValue::Owned(
            Value::<TensorValueType<f32>>::from_array((shape, data))?.into_dyn(),
        );
        let inputs = SessionInputs::from(vec![("input1", input)]);
        let options = RunOptions::new()?;
        let outputs = self.session.run_async(inputs, &options)?.await?;
        let (_, values) = outputs[0].try_extract_tensor::<f32>()?;
        decode(values)
    }
}

/// CTC decode: drop repeated frames and the blank symbol, map indices to characters.
fn decode(values: &[f32]) -> Result<Recognition, OcrError> {
    let classes = CHARSET.len();
    if classes == 0 || values.len() % classes != 0 {
        return Err(OcrError::Output(format!(
            "unexpected output length {} for {classes} classes",
            values.len()
        )));
    }
    let steps = values.len() / classes;
    let mut text = String::new();
    let mut previous = 0usize;
    let mut confidence_sum = 0.0f32;
    for step in 0..steps {
        let row = &values[step * classes..(step + 1) * classes];
        let mut best = 0usize;
        let mut best_value = f32::NEG_INFINITY;
        for (index, value) in row.iter().enumerate() {
            if *value > best_value {
                best_value = *value;
                best = index;
            }
        }
        // Softmax probability of the winning class; the row maximum normalises it.
        let mut sum = 0.0f32;
        for value in row {
            sum += (*value - best_value).exp();
        }
        if sum > 0.0 {
            confidence_sum += 1.0 / sum;
        }
        if best != previous && best != 0 {
            if let Some(symbol) = CHARSET.get(best) {
                text.push_str(symbol);
            }
        }
        previous = best;
    }
    let confidence = if steps > 0 {
        confidence_sum / steps as f32
    } else {
        0.0
    };
    Ok(Recognition { text, confidence })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn charset_is_loaded() {
        assert!(CHARSET.len() > 1000);
        assert_eq!(CHARSET[0], "");
    }
}
