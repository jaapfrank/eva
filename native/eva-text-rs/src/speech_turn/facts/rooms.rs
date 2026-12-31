//! One ambient quantity per question. Room labels come only from the speaker.
use super::*;

static INDOOR: LazyLock<Regex> = LazyLock::new(|| {
    full(
        r"(?P<ask>(?:hoe warm|hoe koud|hoe ?veel graden) (?:is het|het is)|(?:(?:wat|hoe hoog) is (?:nu )?)?(?:de )?(?:temperatuur|luchtvochtigheid)|waar is (?:het|de temperatuur|de luchtvochtigheid) (?:het )?\p{L}+) (?:(?:nu|op dit moment|hier) )?(?:in|op) (?P<rooms>.+?)(?: nu| op dit moment)?",
    )
});
static LABEL: LazyLock<Regex> = LazyLock::new(|| full(r"[\p{L}\p{N}]+(?:[ -][\p{L}\p{N}]+){0,3}"));
static EXCLUDED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b(?:en|niet|of|maar|morgen|overmorgen|vanavond|straks|gisteren|vandaag|zet|doe|maak|geef|laat|bel|stuur|open|sluit|stop|speel|schakel|vertel|wie|wat|welke|hoe|waar|wanneer|waarom|kan|wil|is|zijn|ook|dan|temperatuur|luchtvochtigheid)\b").unwrap()
});

fn comparison(ask: &str) -> Option<(bool, &'static str)> {
    match ask {
        "waar is het warmer"
        | "waar is het het warmst"
        | "waar is de temperatuur hoger"
        | "waar is de temperatuur het hoogst" => Some((false, "max")),
        "waar is het kouder"
        | "waar is het het koudst"
        | "waar is de temperatuur lager"
        | "waar is de temperatuur het laagst" => Some((false, "min")),
        "waar is het vochtiger"
        | "waar is het het vochtigst"
        | "waar is de luchtvochtigheid hoger"
        | "waar is de luchtvochtigheid het hoogst" => Some((true, "max")),
        "waar is het droger"
        | "waar is het het droogst"
        | "waar is de luchtvochtigheid lager"
        | "waar is de luchtvochtigheid het laagst" => Some((true, "min")),
        _ => None,
    }
}

fn parse_rooms(text: &str) -> Option<(Vec<&str>, bool, &str)> {
    let captures = INDOOR.captures(question(text))?;
    let ask = captures.name("ask")?.as_str();
    let mut list = captures.name("rooms")?.as_str();
    let direct = ask.starts_with("waar ");
    let (humidity, compare) = if direct {
        comparison(ask)?
    } else if let Some((before, after)) = list.rsplit_once(" en waar ") {
        let (humidity, compare) = comparison(&format!("waar {after}"))?;
        if humidity != ask.ends_with("luchtvochtigheid") {
            return None;
        }
        list = before.trim_end_matches(" ,");
        (humidity, compare)
    } else {
        (ask.ends_with("luchtvochtigheid"), "")
    };
    let join = if direct && list.contains(" of ") {
        " of "
    } else {
        " en "
    };
    let mut rooms = Vec::new();
    if list.contains(" , ") && !list.contains(join) {
        return None;
    }
    static MULTI_LABEL: LazyLock<Regex> = LazyLock::new(|| {
        full(
            r"(?:(?:grote|kleine|oude|nieuwe|eerste|tweede|derde|linker|rechter) )?\p{L}+(?:-[\p{L}\p{N}]+)*(?: (?:\d+|boven|beneden|voor|achter|links|rechts|van \p{L}+))?",
        )
    });
    let multi = list.contains(join);
    for part in list.split(join).flat_map(|s| s.split(" , ")) {
        let part = part
            .strip_prefix("in ")
            .or_else(|| part.strip_prefix("op "))
            .unwrap_or(part);
        let room = part
            .strip_prefix("de ")
            .or_else(|| part.strip_prefix("het "))
            .unwrap_or(part);
        if rooms.len() >= 4
            || !LABEL.is_match(room)
            || EXCLUDED.is_match(room)
            || rooms.contains(&room)
            || (multi && !MULTI_LABEL.is_match(room))
        {
            return None;
        }
        rooms.push(room);
    }
    if rooms.len() < 2 && !compare.is_empty() {
        return None;
    }
    Some((rooms, humidity, compare))
}

#[pyfunction]
fn voice_room<'py>(py: Python<'py>, text: &str) -> PyResult<Option<Bound<'py, PyAny>>> {
    static LOCATION: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\b(?:in|op)\s+").unwrap());
    // Keep list separators only in the location part, never flatten a second sentence.
    let Some(location) = LOCATION.find(text) else {
        return Ok(None);
    };
    let (prefix, rest) = text.split_at(location.start());
    let rest = TAIL.replace(rest.trim_end_matches(|c| ".,?!:… ".contains(c)), "");
    if text.contains(['\n', '\r', ';']) || rest.contains(['.', '?', '!', ':', '…']) {
        return Ok(None);
    }
    let places = rest
        .trim_end_matches(',')
        .split(',')
        .map(words)
        .collect::<Vec<_>>()
        .join(" , ");
    let input = format!("{} {places}", words(prefix));
    let Some((rooms, humidity, compare)) = parse_rooms(&input) else {
        return Ok(None);
    };
    let kind = humidity.then_some("luchtvochtigheid");
    let result = if rooms.len() == 1 {
        (rooms[0], kind).into_pyobject(py)?.into_any()
    } else {
        (rooms[0], kind, rooms, compare)
            .into_pyobject(py)?
            .into_any()
    };
    Ok(Some(result))
}

fn place(room: &str) -> String {
    match room {
        "boven" | "beneden" | "buiten" | "binnen" => room.to_string(),
        "zolder" => "op zolder".into(),
        "balkon" => "op het balkon".into(),
        "atelier" | "kantoor" | "huis" | "tuinhuis" | "toilet" => format!("in het {room}"),
        _ => format!("in de {room}"),
    }
}

fn capitalized(s: &str) -> String {
    let mut chars = s.chars();
    match chars.next() {
        Some(head) => format!("{}{}", head.to_uppercase(), chars.as_str()),
        None => String::new(),
    }
}

#[pyfunction]
fn voice_room_answer(
    rooms: Vec<String>,
    humidity: bool,
    compare: &str,
    values: Vec<Option<f64>>,
) -> Option<String> {
    if !(2..=4).contains(&rooms.len())
        || values.len() != rooms.len()
        || !matches!(compare, "" | "min" | "max")
    {
        return None;
    }
    let mut pieces = Vec::new();
    let mut ranked = Vec::new();
    for (room, value) in rooms.iter().zip(values) {
        let label = capitalized(&place(room));
        let Some(value) = value.filter(|x| {
            if humidity {
                (0.0..=100.0).contains(x)
            } else {
                (-50.0..=60.0).contains(x)
            }
        }) else {
            pieces.push(format!("{label} heb ik geen actuele meting."));
            continue;
        };
        // Rank exactly what is spoken, including ties at one decimal place.
        let shown = format!("{value:.1}");
        let number = shown.parse::<f64>().ok()?;
        ranked.push((number, room));
        let amount = shown.trim_end_matches(".0").replace('.', ",");
        let unit = if humidity {
            "procent"
        } else if number.abs() == 1.0 {
            "graad"
        } else {
            "graden"
        };
        let subject = if humidity {
            "de luchtvochtigheid"
        } else {
            "het"
        };
        pieces.push(format!("{label} is {subject} nu {amount} {unit}."));
    }
    if !compare.is_empty() && ranked.len() == rooms.len() {
        ranked.sort_by(|a, b| a.0.total_cmp(&b.0));
        if compare == "max" {
            ranked.reverse();
        }
        let winners: Vec<_> = ranked
            .iter()
            .take_while(|r| r.0 == ranked[0].0)
            .map(|r| place(r.1))
            .collect();
        if winners.len() == rooms.len() {
            pieces.push(
                if humidity {
                    "De luchtvochtigheid is gelijk."
                } else {
                    "Het is er even warm."
                }
                .to_owned(),
            );
        } else {
            let degree = match (humidity, compare, rooms.len()) {
                (true, "max", 2) => "vochtiger",
                (true, "max", _) => "het vochtigst",
                (true, _, 2) => "droger",
                (true, _, _) => "het droogst",
                (false, "max", 2) => "warmer",
                (false, "max", _) => "het warmst",
                (false, _, 2) => "kouder",
                _ => "het koudst",
            };
            let places = capitalized(&winners.join(" en "));
            pieces.push(format!("{places} is het {degree}."));
        }
    }
    Some(pieces.join(" "))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_room, m)?)?;
    m.add_function(wrap_pyfunction!(voice_room_answer, m)?)
}
