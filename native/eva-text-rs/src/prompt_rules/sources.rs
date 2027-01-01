//! Match public source labels and explicit URLs, preserving the host URL
//! parser's handling of Unicode, quoting, ports and credentials.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(prompt_source, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_script, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_recent, m)?)?;
    m.add_function(wrap_pyfunction!(prompt_line, m)?)
}

fn normalized(value: &Obj<'_>) -> PyResult<String> {
    // Use the host Unicode tables for exact case folding and number classes.
    let mut name = String::new();
    for letter in value.call_method0("casefold")?.try_iter()? {
        let ch = letter?;
        if ch.call_method0("isalnum")?.is_truthy()? {
            name += &text(&ch)?;
        }
    }
    Ok(name)
}
fn endpoint(parsed: &Obj<'_>) -> PyResult<Option<(String, String, u16)>> {
    let host = parsed.getattr("hostname")?;
    if !host.is_truthy()?
        || parsed.getattr("username")?.is_truthy()?
        || parsed.getattr("password")?.is_truthy()?
    {
        return Ok(None);
    }
    let scheme = field(parsed, "scheme")?;
    let port = match parsed.getattr("port") {
        Ok(p) => p.extract::<Option<u16>>()?.filter(|&v| v != 0).unwrap_or(if scheme == "https" {
            443
        } else {
            80
        }),
        Err(e) if e.is_instance_of::<PyValueError>(parsed.py()) => return Ok(None),
        Err(e) => return Err(e),
    };
    Ok(Some((scheme, text(&host)?, port)))
}
fn repository(host: &str) -> bool {
    matches!(host, "github.com" | "www.github.com")
}
#[pyfunction]
fn prompt_source(py: Python<'_>, url: &str, option: &Obj<'_>) -> PyResult<bool> {
    let parser = py.import("urllib.parse")?;
    let re = py.import("re")?;
    let urls = re
        .call_method1("findall", (r"https?://[^\s<>()]+", option, re.getattr("IGNORECASE")?))?
        .extract::<Vec<String>>()?;
    if urls.len() > 1 {
        return Ok(false);
    }
    let actual = parser.call_method1("urlparse", (url,))?;
    if let Some(explicit) = urls.first() {
        let expected = parser.call_method1("urlparse", (explicit.trim_end_matches(['.', ',', ';']),))?;
        let Some(target) = endpoint(&expected)? else {
            return Ok(false);
        };
        if endpoint(&actual)?.as_ref() != Some(&target) {
            return Ok(false);
        }
        let path = |p: &Obj<'_>| -> PyResult<String> {
            Ok(parser
                .call_method1("unquote", (p.getattr("path")?,))?
                .extract::<String>()?
                .trim_end_matches('/')
                .to_owned())
        };
        let wanted = path(&expected)?;
        let found = path(&actual)?;
        if wanted.split('/').chain(found.split('/')).any(|v| matches!(v, "." | "..")) {
            return Ok(false);
        }
        if repository(&target.1) {
            let lhs: Vec<_> = wanted.split('/').skip(1).take(2).collect();
            let rhs: Vec<_> = found.split('/').skip(1).take(2).collect();
            return Ok(lhs.len() == 2 && lhs.iter().all(|s| !s.is_empty()) && lhs == rhs);
        }
        return Ok(found == wanted || found.starts_with(&format!("{wanted}/")));
    }
    let wanted = normalized(option)?;
    if wanted.is_empty() {
        return Ok(false);
    }
    let hostname = actual.getattr("hostname")?;
    if !hostname.is_truthy()? {
        return Ok(false);
    }
    let host = hostname.call_method0("casefold")?;
    if repository(&text(&host)?) {
        let path = field(&actual, "path")?;
        let mut parts = path.split('/').filter(|v| !v.is_empty());
        let (Some(a), Some(b)) = (parts.next(), parts.next()) else {
            return Ok(false);
        };
        let owner = normalized(&PyString::new(py, a))?;
        let name = normalized(&PyString::new(py, b))?;
        return Ok(wanted == name || wanted == format!("{owner}{name}"));
    }
    Ok(normalized(&host)?.contains(&wanted))
}

#[pyfunction]
fn prompt_script(py: Python<'_>, value: &str) -> PyResult<bool> {
    const SCRIPTS: [&str; 13] = [
        "ARABIC",
        "ARMENIAN",
        "BENGALI",
        "CJK",
        "CYRILLIC",
        "DEVANAGARI",
        "GEORGIAN",
        "GREEK",
        "HANGUL",
        "HEBREW",
        "HIRAGANA",
        "KATAKANA",
        "THAI",
    ];
    let name = py.import("unicodedata")?.getattr("name")?;
    let mut seen = HashSet::new();
    for c in value.chars().filter(|c| !c.is_ascii()) {
        if seen.insert(c) {
            let category = name.call1((c.to_string(), ""))?.extract::<String>()?;
            if SCRIPTS.iter().any(|k| category.contains(*k)) {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

#[pyfunction]
pub(super) fn prompt_line(message: &Obj<'_>, source_label: Option<usize>) -> PyResult<String> {
    history_line(message, source_label, false)
}

fn history_line(message: &Obj<'_>, source_label: Option<usize>, compact: bool) -> PyResult<String> {
    let label = source_label.map_or(String::new(), |n| format!(" [beurt {n}]"));
    let role = field(message, "role")?;
    let stamp = field(message, "occurred_at")?;
    let mut prefix = if compact {
        format!("{role}{label} [{stamp}]")
    } else {
        format!("{role}{label} [berichttijd UTC: {stamp}]")
    };
    let status = message.getattr("playback_status")?;
    let mut content = message.getattr("text")?;
    if !status.is_none() {
        let description=match text(&status)?.as_str(){
            "completed" if compact => "afspelen voltooid",
            "interrupted" if compact => "afspelen onderbroken",
            "unconfirmed" if compact => "afspelen niet bevestigd",
            "completed"=>"afspelen voltooid; dit bewijst niet dat iemand het hoorde",
            "interrupted"=>"afspelen onderbroken; neem niet aan dat de volledige tekst is gehoord; het gehoorde tekstdeel is onbekend",
            "unconfirmed"=>"afspelen niet bevestigd; neem niet aan dat deze tekst is gehoord",
            _=>return Err(pyo3::exceptions::PyKeyError::new_err(text(&status)?)),
        };
        if compact {
            prefix += &format!(" [{description}]");
        } else {
            prefix += &format!(" [gegenereerd antwoord; {description}]");
        }
    } else if matches!(role.as_str(), "Gebruiker" | "Onbekende spreker" | "user") {
        content = message
            .py()
            .import("eva.adapters.model.private_contact")?
            .call_method1("spoken_message", (content,))?;
    }
    Ok(format!("{prefix}: {}", text(&content)?))
}

pub(super) fn timeline<'p>(recent: &Obj<'p>) -> PyResult<Vec<(Obj<'p>, Option<usize>)>> {
    let mut labels = std::collections::HashMap::new();
    let mut rows = Vec::new();
    for index in recent.len()?.saturating_sub(12)..recent.len()? {
        let row = recent.get_item(index)?;
        let key = row.getattr("source_turn_sha256")?.extract::<Option<String>>()?;
        let next = labels.len() + 1;
        let label = key.map(|s| *labels.entry(s).or_insert(next));
        rows.push((row, label));
    }
    Ok(rows)
}

#[pyfunction(signature = (recent, compact=false))]
fn prompt_recent(recent: &Obj<'_>, compact: bool) -> PyResult<String> {
    let rows = timeline(recent)?;
    let mut lines = Vec::with_capacity(rows.len() + 1);
    if compact && !rows.is_empty() {
        let audio = rows.iter().any(|(row, _)| row.getattr("playback_status").is_ok_and(|status| !status.is_none()));
        lines.push(if audio {
            "Berichttijd UTC. Afspeelstatus betreft gegenereerde antwoorden. Ook bij voltooid afspelen is onbekend wat iemand hoorde.".into()
        } else {
            "Berichttijd UTC.".into()
        });
    }
    for (row, label) in rows {
        lines.push(history_line(&row, label, compact)?);
    }
    Ok(if lines.is_empty() {
        "Geen eerdere berichten in deze actieve context.".into()
    } else {
        lines.join("\n")
    })
}
