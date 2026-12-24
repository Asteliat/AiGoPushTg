//! Text captcha solving: arithmetic, "type this word" instructions and option matching.
//!
//! The solver never guesses. When a prompt is ambiguous, or when the arithmetic does
//! not produce a whole non-negative number, it returns `None` so the caller can notify
//! a human instead of sending a wrong answer into a chat.

use std::sync::LazyLock;

use regex::Regex;

/// A solved captcha: the answer plus how it was derived.
#[derive(Debug, Clone, PartialEq)]
pub struct Solution {
    pub answer: String,
    pub solver: &'static str,
    pub confidence: f32,
}

static WORD_OPERATORS: LazyLock<Vec<(Regex, &'static str)>> = LazyLock::new(|| {
    [
        (r"(?i)\bумножить\s+на\b", "*"),
        (r"(?i)\bумножь\s+на\b", "*"),
        (r"(?i)\bразделить\s+на\b", "/"),
        (r"(?i)\bподелить\s+на\b", "/"),
        (r"(?i)\bраздели\s+на\b", "/"),
        (r"(?i)\bприбавить\b", "+"),
        (r"(?i)\bсложить\b", "+"),
        (r"(?i)\bвычесть\b", "-"),
        (r"(?i)\bотнять\b", "-"),
        (r"(?i)\bплюс\b", "+"),
        (r"(?i)\bминус\b", "-"),
    ]
    .into_iter()
    .map(|(pattern, replacement)| (Regex::new(pattern).expect("valid regex"), replacement))
    .collect()
});

/// A chain of numbers joined by operators, e.g. `7 + 5` or `2*3-1`.
static EXPRESSION: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\d{1,4}(?:\s*[+\-*/]\s*\d{1,4}){1,5}").expect("valid regex"));

/// "сумма чисел 3 и 5", "разность чисел 9 и 4" and friends.
static AGGREGATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(сумм|разност|произведен|частн)\w*\s+чисел\s+(\d{1,4})\s+и\s+(\d{1,4})")
        .expect("valid regex")
});

/// "напишите слово X", "введите код X", "отправьте X".
static INSTRUCTION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"(?i)(?:напиши(?:те)?|введи(?:те)?|отправь(?:те)?|ответь(?:те)?|пришли(?:те)?)\s+(?:слово|код|цифру|число|фразу|текст|символ|букву)?\s*[«"']?(?P<token>[\p{L}\p{N}][\p{L}\p{N}_\-]{0,31})"#,
    )
    .expect("valid regex")
});

static QUOTED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r#"[«"'](?P<token>[^»"'\n]{1,32})[»"']"#).expect("valid regex"));

static VERB: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:напиши(?:те)?|введи(?:те)?|отправь(?:те)?|ответь(?:те)?|пришли(?:те)?)\b")
        .expect("valid regex")
});

/// Words that mean "the prompt did not name the answer": never send them.
const FILLER: &[&str] = &[
    "которое",
    "который",
    "которая",
    "которые",
    "что",
    "как",
    "любое",
    "любой",
    "любая",
    "любые",
    "слово",
    "код",
    "кода",
    "цифру",
    "цифра",
    "число",
    "фразу",
    "фраза",
    "текст",
    "символ",
    "букву",
    "буква",
    "ответ",
    "ответы",
    "ниже",
    "выше",
    "the",
    "word",
    "code",
    "number",
    "text",
    "any",
];

fn normalize(prompt: &str) -> String {
    let mut text = prompt.replace(['\u{00a0}', '\u{202f}'], " ");
    text = text.replace(['×', '✕', '·', '∙'], "*");
    text = text.replace(['÷', '∶'], "/");
    text = text.replace(['−', '–', '—'], "-");
    for (pattern, replacement) in WORD_OPERATORS.iter() {
        text = pattern.replace_all(&text, *replacement).into_owned();
    }
    text
}

fn numeric_solution(value: i64) -> Option<Solution> {
    // Captcha answers are small and non-negative; anything else is a misread prompt.
    if !(0..=99_999).contains(&value) {
        return None;
    }
    Some(Solution {
        answer: value.to_string(),
        solver: "arithmetic",
        confidence: 0.95,
    })
}

/// Evaluate a chain of integers with `*`/`/` before `+`/`-`, rejecting fractions.
fn evaluate(expression: &str) -> Option<i64> {
    let mut numbers: Vec<i64> = Vec::new();
    let mut operators: Vec<char> = Vec::new();
    let mut current = String::new();
    for symbol in expression.chars() {
        if symbol.is_ascii_digit() {
            current.push(symbol);
            continue;
        }
        if symbol.is_whitespace() {
            continue;
        }
        if matches!(symbol, '+' | '-' | '*' | '/') {
            if current.is_empty() {
                return None;
            }
            numbers.push(current.parse().ok()?);
            current.clear();
            operators.push(symbol);
            continue;
        }
        return None;
    }
    if current.is_empty() {
        return None;
    }
    numbers.push(current.parse().ok()?);
    if numbers.len() < 2 || operators.len() + 1 != numbers.len() {
        return None;
    }

    let mut values = vec![numbers[0]];
    let mut additive: Vec<char> = Vec::new();
    for (index, operator) in operators.iter().enumerate() {
        let right = numbers[index + 1];
        match operator {
            '*' => {
                let left = values.pop()?;
                values.push(left.checked_mul(right)?);
            }
            '/' => {
                if right == 0 {
                    return None;
                }
                let left = values.pop()?;
                if left % right != 0 {
                    return None;
                }
                values.push(left / right);
            }
            other => {
                additive.push(*other);
                values.push(right);
            }
        }
    }

    let mut result = values[0];
    for (index, operator) in additive.iter().enumerate() {
        let right = values[index + 1];
        result = match operator {
            '+' => result.checked_add(right)?,
            '-' => result.checked_sub(right)?,
            _ => return None,
        };
    }
    Some(result)
}

/// Solve a text captcha, or `None` when the prompt is not a recognisable task.
pub fn solve_text(prompt: &str) -> Option<Solution> {
    let text = normalize(prompt);

    if let Some(captures) = AGGREGATE.captures(&text) {
        let kind = captures.get(1)?.as_str().to_lowercase();
        let left: i64 = captures.get(2)?.as_str().parse().ok()?;
        let right: i64 = captures.get(3)?.as_str().parse().ok()?;
        let value = if kind.starts_with("сумм") {
            left.checked_add(right)?
        } else if kind.starts_with("разност") {
            left.checked_sub(right)?
        } else if kind.starts_with("произведен") {
            left.checked_mul(right)?
        } else if right != 0 && left % right == 0 {
            left / right
        } else {
            return None;
        };
        return numeric_solution(value);
    }

    // An expression in the prompt is authoritative: never fall back to a word when the
    // arithmetic could not be evaluated, because that would send a wrong answer.
    if EXPRESSION.is_match(&text) {
        let value = EXPRESSION
            .find_iter(&text)
            .find_map(|found| evaluate(found.as_str()))?;
        return numeric_solution(value);
    }

    if let Some(captures) = INSTRUCTION.captures(&text) {
        let token = captures.name("token")?.as_str().trim();
        if !token.is_empty() && !is_filler(token) {
            return Some(Solution {
                answer: token.to_string(),
                solver: "instruction",
                confidence: 0.85,
            });
        }
    }

    if VERB.is_match(&text) {
        if let Some(captures) = QUOTED.captures(&text) {
            let token = captures.name("token")?.as_str().trim();
            if !token.is_empty() && !is_filler(token) {
                return Some(Solution {
                    answer: token.to_string(),
                    solver: "instruction",
                    confidence: 0.8,
                });
            }
        }
    }

    None
}

fn is_filler(token: &str) -> bool {
    let lowered = token.to_lowercase();
    FILLER.contains(&lowered.as_str())
}

/// Drop whitespace from recognised text: captcha codes never contain spaces.
pub fn clean_ocr_answer(text: &str) -> String {
    text.chars().filter(|symbol| !symbol.is_whitespace()).collect()
}

fn canonical(value: &str) -> String {
    value
        .chars()
        .filter(|symbol| symbol.is_alphanumeric())
        .flat_map(|symbol| symbol.to_lowercase())
        .collect()
}

/// Return the option that matches the answer, if any.
pub fn match_option(answer: &str, options: &[String]) -> Option<String> {
    if options.is_empty() {
        return None;
    }
    let target = canonical(answer);
    if let Some(found) = options.iter().find(|option| canonical(option) == target) {
        return Some(found.clone());
    }
    let number: i64 = answer.trim().parse().ok()?;
    options
        .iter()
        .find(|option| {
            option
                .split(|symbol: char| !symbol.is_ascii_digit() && symbol != '-')
                .find_map(|part| part.parse::<i64>().ok())
                == Some(number)
        })
        .cloned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn solves_symbol_arithmetic() {
        assert_eq!(solve_text("Сколько будет 7 + 5?").unwrap().answer, "12");
        assert_eq!(solve_text("Решите пример: 12-4").unwrap().answer, "8");
        assert_eq!(solve_text("2 × 3").unwrap().answer, "6");
        assert_eq!(solve_text("9 / 3").unwrap().answer, "3");
        assert_eq!(solve_text("2+3*4").unwrap().answer, "14");
    }

    #[test]
    fn solves_word_arithmetic() {
        assert_eq!(solve_text("Сколько будет 7 плюс 5").unwrap().answer, "12");
        assert_eq!(solve_text("9 разделить на 3").unwrap().answer, "3");
        assert_eq!(solve_text("сумма чисел 3 и 5").unwrap().answer, "8");
        assert_eq!(solve_text("разность чисел 9 и 4").unwrap().answer, "5");
    }

    #[test]
    fn refuses_ambiguous_arithmetic() {
        assert!(solve_text("Ответьте 5-7").is_none(), "negative result");
        assert!(solve_text("Сколько будет 7 / 2").is_none(), "fraction");
        assert!(solve_text("24/7").is_none(), "not a captcha expression");
    }

    #[test]
    fn extracts_instruction_token() {
        assert_eq!(solve_text("Напишите слово Привет").unwrap().answer, "Привет");
        assert_eq!(solve_text("Введите код 4f9a").unwrap().answer, "4f9a");
        assert_eq!(solve_text("Отправьте «Доступ»").unwrap().answer, "Доступ");
    }

    #[test]
    fn refuses_prompts_without_a_named_answer() {
        assert!(solve_text("Напишите любое слово").is_none());
        assert!(solve_text("Напишите слово, которое начинается на А").is_none());
        assert!(solve_text("Нажмите кнопку ниже").is_none());
        assert!(solve_text("").is_none());
    }

    #[test]
    fn matches_options() {
        let options = vec!["12".to_string(), "7".to_string(), "Отмена".to_string()];
        assert_eq!(match_option("12", &options).unwrap(), "12");
        assert_eq!(match_option("7", &options).unwrap(), "7");
        assert!(match_option("99", &options).is_none());
        assert!(match_option("12", &[]).is_none());
    }

    #[test]
    fn cleans_recognised_text() {
        assert_eq!(clean_ocr_answer(" 4f 9a\n"), "4f9a");
    }
}
