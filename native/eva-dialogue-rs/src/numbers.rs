//! Single Dutch calculations, with bounded fixed-point inputs and no expression evaluator.
use pyo3::prelude::*;
use pyo3::types::PyString;

const SCALE: i128 = 10_000;

// Eight integer digits and four fractional digits keep even a scaled product below 10^29.
fn number(text: &str) -> Option<i128> {
    let unsigned = text.strip_prefix('-').unwrap_or(text);
    let (whole, part) = unsigned.split_once(',').unwrap_or((unsigned, "0"));
    if !(1..=8).contains(&whole.len()) || !(1..=4).contains(&part.len())
        || !whole.bytes().chain(part.bytes()).all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let value = whole.parse::<i128>().ok()? * SCALE
        + part.parse::<i128>().ok()? * 10i128.pow(4 - part.len() as u32);
    Some(if text.starts_with('-') { -value } else { value })
}

fn unit(name: &str) -> Option<(char, i128, &str, &str)> {
    Some(match name {
        "seconde" | "seconden" => ('t', 1, "seconde", "seconden"),
        "minuut" | "minuten" => ('t', 60, "minuut", "minuten"),
        "uur" => ('t', 3600, "uur", "uur"),
        "dag" | "dagen" => ('t', 86400, "dag", "dagen"),
        "mm" | "millimeter" => ('l', 1, "millimeter", "millimeter"),
        "cm" | "centimeter" => ('l', 10, "centimeter", "centimeter"),
        "m" | "meter" => ('l', 1000, "meter", "meter"),
        "km" | "kilometer" => ('l', 1_000_000, "kilometer", "kilometer"),
        "gram" => ('m', 1, "gram", "gram"),
        "kilo" => ('m', 1000, "kilo", "kilo"),
        "kg" | "kilogram" => ('m', 1000, "kilogram", "kilogram"),
        "ml" | "milliliter" => ('v', 1, "milliliter", "milliliter"),
        "liter" => ('v', 1000, "liter", "liter"),
        _ => return None,
    })
}

fn answer(n: i128, d: i128, negative_zero: bool, numeric: bool, units: Option<(&str, &str)>) -> Option<String> {
    if d == 0 { return None; }
    let scaled = n.abs() * 100_000;
    let (mut value, rem) = (scaled / d.abs(), scaled % d.abs());
    // Match decimal round-half-even at five places, including exact ties.
    if rem * 2 > d.abs() || (rem * 2 == d.abs() && value % 2 == 1) { value += 1; }
    if value == 0 && n != 0 { return None; }
    let sign = if negative_zero || (n != 0 && (n < 0) != (d < 0)) { "-" } else { "" };
    let digits = format!("{sign}{},{:05}", value / 100_000, value % 100_000);
    let digits = digits.trim_end_matches('0').trim_end_matches(',');
    if numeric && rem == 0 { return Some(digits.to_owned()); }
    let qualifier = if rem == 0 { "" } else { "ongeveer " };
    let suffix = units.map(|(one, many)| if value == 100_000 { one } else { many });
    Some(format!("Dat is {qualifier}{digits}{}.", suffix.map_or(String::new(), |u| format!(" {u}"))))
}

fn calculate(words: &str) -> Option<String> {
    let text = ["hoeveel is ", "hoe veel is ", "wat is "].iter()
        .find_map(|p| words.strip_prefix(*p)).unwrap_or(words);
    if let Some((amount, target)) = text.split_once(" naar ").or_else(|| text.split_once(" in ")) {
        if let Some((value, source)) = amount.split_once(' ') {
            if number(value).is_some() { return convert(value, source, target); }
        }
    }
    let question = words.strip_prefix("hoeveel ").or_else(|| words.strip_prefix("hoe veel ")).unwrap_or(words);
    for link in [" is ", " zijn ", " zit er in ", " zitten er in "] {
        if let Some((target, amount)) = question.split_once(link) {
            if unit(target).is_some() {
                let (value, source) = amount.split_once(' ')?;
                return convert(value, source, target);
            }
        }
    }
    let text = words.strip_prefix("bereken ").unwrap_or(text);
    let mut expr = text;
    if let Some((head, tail)) = text.rsplit_once(" alleen ") {
        if matches!(tail, "het getal" | "getal" | "het antwoord" | "antwoord") {
            let head = [" antwoord met", " antwoord", " geef"].iter()
                .find_map(|p| head.strip_suffix(*p)).unwrap_or(head);
            expr = head.strip_suffix(['?', '.', ',', '!']).unwrap_or(head);
        }
    }
    let numeric = expr != text;
    let rest = expr.strip_prefix('-').unwrap_or(expr)
        .trim_start_matches(|c: char| c.is_ascii_digit() || c == ',');
    let a = number(&expr[..expr.len() - rest.len()])?;
    let rest = rest.trim_start();
    for op in ["plus", "+", "min", "-", "maal", "keer", "×", "*", "/", "gedeeld door", "procent van", "% van"] {
        if let Some(right) = rest.strip_prefix(op) {
            if matches!(op, "-" | "/") && text == words { return None; } // dates and scores
            let b = number(right.trim_start())?;
            let (n, d) = match op {
                "plus" | "+" => (a + b, SCALE),
                "min" | "-" => (a - b, SCALE),
                "/" | "gedeeld door" => (a, b),
                "% van" | "procent van" => (a * b, SCALE * SCALE * 100),
                _ => (a * b, SCALE * SCALE),
            };
            let (left_neg, right_neg) = (expr.starts_with('-'), right.trim_start().starts_with('-'));
            let negative_zero = n == 0 && match op {
                "plus" | "+" => left_neg && right_neg,
                "min" | "-" => a == 0 && left_neg && !right_neg,
                _ => left_neg != right_neg,
            };
            return answer(n, d, negative_zero, numeric, None);
        }
    }
    None
}

fn convert(value: &str, source: &str, target: &str) -> Option<String> {
    let (kind, from, _, _) = unit(source)?;
    let (dest, to, one, many) = unit(target)?;
    if kind != dest { return None; }
    let n = number(value)?;
    answer(n * from, SCALE * to, n == 0 && value.starts_with('-'), false, Some((one, many)))
}

// Use the runtime's Unicode tables for decimal digits and case folding on non-ASCII input.
fn normalize(py: Python<'_>, text: &str) -> PyResult<String> {
    if text.is_ascii() { return Ok(text.to_ascii_lowercase()); }
    let folded: String = PyString::new(py, text).call_method0("casefold")?.extract()?;
    let mut result = String::new();
    for c in folded.chars() {
        if !c.is_ascii() && c.is_numeric() {
            let digit: Option<u32> = py.import("unicodedata")?.call_method1("decimal", (c, py.None()))?.extract()?;
            result.push(digit.and_then(|n| char::from_digit(n, 10)).unwrap_or(c));
        } else {
            result.push(c);
        }
    }
    Ok(result)
}

fn parse(text: &str) -> Option<String> {
    let words = text.trim_end_matches(['?', '!', ' ', '.'])
        .split(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
        .filter(|s| !s.is_empty()).collect::<Vec<_>>().join(" ");
    calculate(&words)
}

#[pyfunction]
pub(super) fn spoken_numbers(py: Python<'_>, text: &str) -> PyResult<Option<String>> {
    Ok(parse(&normalize(py, text)?))
}

#[pyfunction]
pub(super) fn dashboard_number(py: Python<'_>, text: &str) -> PyResult<Option<String>> {
    if text.chars().count() > 280 || !text.chars().any(|c| c.is_numeric()) { return Ok(None); }
    let lower = normalize(py, text)?;
    let plain = lower.strip_suffix(['.', '!']).unwrap_or(&lower);
    for suffix in [" gebruik geen hulpmiddelen", " gebruik geen tools", " sla niets op",
                   " gebruik geen hulpmiddelen en sla niets op", " gebruik geen tools en sla niets op"] {
        if let Some(question) = plain.strip_suffix(suffix).and_then(|s| s.strip_suffix(['.', '?', '!', ','])) {
            return Ok(parse(question));
        }
    }
    Ok(parse(&lower))
}
