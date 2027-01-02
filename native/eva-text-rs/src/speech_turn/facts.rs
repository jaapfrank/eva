//! Dutch one-question grammar. No device or model calls, no retained text.
//! Date offsets are relative to the caller's local day.
use pyo3::prelude::*;
use pyo3::types::PyString;
use regex::Regex;
use std::sync::LazyLock;

pub(super) mod calendar;

type Request = (String, Option<i32>, String);
type Indoor = (String, Option<String>);
type Read = (Option<Request>, Option<Indoor>, Option<String>);
const DAYS: [&str; 7] = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"];

fn full(pattern: &str) -> Regex {
    Regex::new(&format!(r"\A(?:{pattern})\z")).unwrap()
}

// Deliver the same pattern to the wall for muting a speculative provider
// reply. Only the complete server transcript can select a task.
const TOPIC: &str = r"(?:de |het |mijn |onze )?(\p{L}{4,80}(?:-\p{L}{2,40})?)";
const COMPLETION: &str = r"(?:nu |nou )?(?:al )?(?:gelukt|klaar|af|gereed|uitgevoerd)";

#[pyfunction]
fn task_status_pattern() -> String {
    // A previous reference has no topic capture. The browser only defers to
    // Core; it never supplies a subject or decides who may read a result.
    format!(
        r"(?:(?:hé |hey )?eva,? )?(?:is {TOPIC} {COMPLETION}|(?:is (?:het|dat|dit) {COMPLETION} met|hoe (?:staat het|ver ben je) met|wat is de status van) {TOPIC}|(?:en )?(?:is (?:het|dat|dit) {COMPLETION}|ben je (?:al )?(?:klaar|eruit)|hoe ver ben je|hoe staat het ermee))"
    )
}

fn status_words(text: &str) -> String {
    text.split(crate::space).filter(|s| !s.is_empty()).collect::<Vec<_>>().join(" ")
}

#[pyfunction]
pub(crate) fn task_status_request(text: &str) -> Option<(bool, Option<String>)> {
    static STATUS: LazyLock<Regex> = LazyLock::new(|| full(&format!("(?i){}", task_status_pattern())));
    if text.contains(['\n', '\r']) || text.chars().count() > 400 {
        return None;
    }
    let words = status_words(text);
    let captures = STATUS.captures(words.trim_end_matches(['?', '.', '!']))?;
    let topic = captures.get(1).or_else(|| captures.get(2)).map(|m| m.as_str().to_owned());
    Some((topic.is_none(), topic))
}

#[pyfunction]
pub(crate) fn named_task_topic(text: &str) -> Option<String> {
    task_status_request(text)?.1
}

#[pyfunction]
fn previous_task_status(text: &str) -> bool {
    matches!(task_status_request(text), Some((true, _)))
}

static INTRO: LazyLock<fancy_regex::Regex> = LazyLock::new(|| {
    fancy_regex::Regex::new(r"^(?:(?:hé|he|hey|hoi|hallo|oké|oke) (?:eva )?|eva |en |nou |zeg |(?:bedankt|dank je(?: wel)?|dankjewel|gelukkig|prima|mooi|top|ok|uhm?|ehm?) |inderdaad |dus |ja dat (?:kan|klopt) |(?:geef|vertel) (?:me|mij|ons) (?:nu |even )?(?=(?:het weer|de weers))|ik ben (?:(?:eigenlijk|nu|even) )?(?:jou|je|eva) aan het (?:verbeteren|testen) |(?:mijn|de) vraag is (?:eigenlijk )?|ik (?:wil|wilde) (?:alleen maar |even )?weten |(?:kun|kan|wil|zou) (?:je|jij) (?:me |mij )?(?:even |eens )?(?:vertellen |zeggen )?|(?:vertel|zeg) (?:me|mij) (?:even )?|weet (?:je|jij) (?:misschien )?(?=hoe|wat|welk|de hoeveelste))").unwrap()
});
static TAIL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r" (?:ben je er nog|alsjeblieft|alstublieft|precies|eigenlijk|eva|hier|nou)$").unwrap()
});
static CLOCK: LazyLock<Regex> = LazyLock::new(|| {
    full(
        r"(?:hoe ?laat (?:is het|het is|is 't|hebben we)|welke tijd is het|(?:wat is (?:nu )?|geef (?:me )?)de (?:huidige |lokale |actuele )?tijd)(?: (?:nu|dan|al|hier|op dit moment|nou|precies|eigenlijk)){0,4}",
    )
});
const MEASUREMENT: &str = r"(?:(?:hoe warm|hoe koud|hoe ?veel graden) (?:is het|het is)|(?:(?:wat|hoe hoog) is (?:nu )?)?(?:de )?(?:temperatuur|luchtvochtigheid))";
const NOW: &str = r"(?: (?:nu|op dit moment|hier))?";
const LOCATION: &str = r" (?:in|op) (?:de |het )?";
const HOME: &str = r"(?:huis|thuis|binnen)";
const END: &str = r"(?: nu| op dit moment)?";
static INDOOR: LazyLock<Regex> = LazyLock::new(|| {
    full(&format!(
        r"({MEASUREMENT}){NOW}(?:{LOCATION}([\p{{L}}\p{{N}}]+(?:[ -][\p{{L}}\p{{N}}]+){{0,3}}?)| ({HOME}))?{END}"
    ))
});
const WHEN_PATTERN: &str = r"\b(?:(?:voor|op) )?(maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag|gisteren|vandaag|morgen|overmorgen|nu|op dit moment|dan)\b";
static WHEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(WHEN_PATTERN).unwrap());
static DATES: LazyLock<Vec<(&str, Regex)>> = LazyLock::new(|| {
    vec![
        (
            "summary",
            full(
                r"(?:wat is (?:de )?(?:huidige )?datum|(?:de )?datum|welke datum (?:is het|het is|hebben we)|(?:de )?hoeveelste (?:is het|zijn we)|wat is het voor (?:een )?datum)",
            ),
        ),
        (
            "weekday",
            full(
                r"(?:(?:welke|wat voor(?: een)?) (?:week)?dag (?:van de week )?(?:is het|het is|hebben we)|wat is het voor (?:een )?dag)",
            ),
        ),
        (
            "week",
            full(
                r"(?:(?:in )?welke week (?:is het|zitten we|leven we)|welk weeknummer (?:is het|hebben we)|(?:wat is )?(?:het )?(?:huidige )?weeknummer|de hoeveelste week is het)",
            ),
        ),
    ]
});
static WEATHER: LazyLock<Vec<(&str, Regex)>> = LazyLock::new(|| {
    vec![
        (
            "summary",
            full(
                r"(?:(?:wat|hoe) (?:is|wordt) het weer|wat (?:is|wordt) het voor (?:een )?weer|(?:wat voor(?: een)?|welk) weer (?:is het|wordt het|het wordt|het is|krijgen we|hebben we|gaat het worden)|(?:wat|hoe) het weer (?:wordt|is)|wordt het (?:mooi|goed|slecht) weer|(?:wat|hoe) gaat het weer worden|wat gaat het weer doen|hoe ziet het weer er uit|hoe ziet het weer eruit|(?:wat is )?de weers(?:verwachting|voorspelling)|(?:wat is )?het weerbericht|het weer|(?:check|controleer) het weer|kijk het weer (?:even )?na|zoek het weer (?:even )?op|het weer (?:even )?(?:nakijken|opzoeken|checken|vertellen))",
            ),
        ),
        (
            "temperature",
            full(
                r"(?:(?:hoe warm|hoe koud|hoe ?veel graden) (?:is|wordt) het|(?:wat|hoe hoog) (?:is|wordt) de (?:buiten)?temperatuur|de buitentemperatuur)",
            ),
        ),
        (
            "rain",
            full(
                r"(?:regent het|gaat het (?:nog )?regenen|blijft het droog|wordt het droog|(?:krijgen we|komt er|valt er) (?:nog )?regen)",
            ),
        ),
        ("amount", full(r"hoe ?veel (?:millimeter )?(?:regen|neerslag) (?:valt er|krijgen we)")),
        ("chance", full(r"(?:hoe groot|wat) is de (?:kans op (?:regen|neerslag)|regenkans)")),
        (
            "wind",
            full(
                r"(?:(?:hoe hard |hoe sterk )?waait het|(?:hoe hard )?gaat het (?:hard )?waaien|hoe ?veel wind (?:staat er|krijgen we)|staat er (?:veel )?wind|wat is de windkracht)",
            ),
        ),
    ]
});

fn words(text: &str) -> String {
    text.split(|c| super::super::space(c) || ".,?!:…".contains(c))
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
        .replace('’', "'")
}

fn question(mut text: &str) -> &str {
    for _ in 0..5 {
        let prefix = INTRO.find(text).ok().flatten().map_or(0, |m| m.end());
        let next = &text[prefix..];
        let next = &next[..TAIL.find(next).map_or(next.len(), |m| m.start())];
        if next == text {
            break;
        }
        text = next;
    }
    text
}

#[pyfunction]
pub(crate) fn voice_room(text: &str) -> Option<Indoor> {
    room_request(text)?.indoor()
}

pub(crate) enum RoomRequest {
    // Neither a house-wide question nor a missing location can bind "daar".
    Home(String, bool),
    // An exact multi-word registry lookup does not license a later substitution.
    Direct(String, bool),
    Complete(String, bool),
    Area(String),
    Quantity(bool),
}

pub(super) type RoomSubject = (String, bool);

impl RoomRequest {
    fn indoor(self) -> Option<Indoor> {
        match self {
            Self::Home(room, humidity) | Self::Direct(room, humidity) | Self::Complete(room, humidity) => {
                Some((room, humidity.then(|| "luchtvochtigheid".to_owned())))
            }
            Self::Area(_) | Self::Quantity(_) => None,
        }
    }

    pub(crate) fn standalone(&self) -> bool {
        matches!(self, Self::Home(..) | Self::Direct(..))
    }

    pub(crate) fn resolve(self, previous: Option<RoomSubject>) -> Option<RoomSubject> {
        match self {
            Self::Home(..) | Self::Direct(..) => None,
            Self::Complete(room, humidity) => Some((room, humidity)),
            Self::Area(room) => Some((room, previous?.1)),
            Self::Quantity(humidity) => Some((previous?.0, humidity)),
        }
    }
}

const AREA: &str = r"[\p{L}\p{N}]+(?:-[\p{L}\p{N}]+)*(?: [0-9]+)?";
const UNSPECIFIED: &str = concat!(
    "hier|daar|elders|thuis|huis|binnen|buiten|kamer|deze|die|dit|dat|andere|dezelfde|vorige|",
    "nu|dan|ons|mij|jou|hem|haar|hen|jullie|de|het|en|of|niet|maar|morgen|gisteren|",
    "temperatuur|luchtvochtigheid"
);
const QUANTITY: &str = concat!(
    r"en (?:de )?(?:temperatuur|luchtvochtigheid)|",
    r"(?:en )?(?:(?:hoe warm|hoe koud|hoe ?veel graden) is het daar(?: nu)?|",
    r"(?:(?:wat|hoe hoog) is )?(?:daar (?:nu )?(?:de )?(?:temperatuur|luchtvochtigheid)|",
    r"(?:nu )?(?:de )?(?:temperatuur|luchtvochtigheid) (?:daar|in (?:die|dezelfde) kamer)(?: nu)?))"
);

const ADDRESS: &str = r"(?:(?:hé |hey )?eva,? )?";
const CHANGE: &str = r"(?:en (?:in|op)|(?:nee,? )?ik bedoel(?:de)?(?: (?:in|op))?) (?:de |het )?";

// The wall may defer speculative speech. Only the server can bind a room
// and quantity to a previous read. JS uses a lookahead for excluded subjects.
#[pyfunction]
fn room_read_pattern() -> String {
    let area = format!(r"(?!(?:{UNSPECIFIED})\b){AREA}");
    format!(r"{ADDRESS}(?:{QUANTITY}|{CHANGE}{area}|{MEASUREMENT}{NOW}(?:{LOCATION}(?:{area}|{HOME})| {HOME})?{END})")
}

#[pyfunction]
fn room_read_request(text: &str) -> bool {
    room_request(text).is_some_and(|request| !request.standalone())
}

// A local decoder may finish before the conversational transcript. Accept
// only a named task or an explicit question with its own unambiguous scope.
// The ordinary parser still decides the subject, never a partial transcript.
#[pyfunction]
fn local_voice_read(text: &str) -> Option<&'static str> {
    if named_task_topic(text).is_some() {
        return Some("task");
    }
    match room_request(text)? {
        RoomRequest::Home(place, _) if !place.is_empty() => {}
        RoomRequest::Complete(..) => {}
        _ => return None,
    }
    // Do not discard conversational prefixes, extra clauses or short noun
    // fragments as we can for a final provider transcript.
    static DIRECT: LazyLock<Regex> = LazyLock::new(|| {
        full(&format!(r"{ADDRESS}({MEASUREMENT}){NOW}(?:{LOCATION}{AREA}| {HOME}){END}"))
    });
    let normalized = status_words(text).to_lowercase();
    let matched = DIRECT.captures(normalized.trim_end_matches(['?', '.', '!']))?;
    let opening = &matched[1];
    ((opening.starts_with("hoe") || opening.starts_with("wat ")) && !opening.ends_with("het is"))
        .then_some("room")
}

fn session_subject(request: RoomRequest, previous: Option<RoomSubject>) -> Option<RoomSubject> {
    static NAME: LazyLock<Regex> = LazyLock::new(|| full(AREA));
    request.resolve(previous.filter(|(room, _)| {
        room.chars().count() <= 240 && NAME.is_match(room) && named_area(room)
    }))
}

#[pyfunction]
fn room_read_subject(text: &str, previous: Option<RoomSubject>) -> Option<RoomSubject> {
    session_subject(room_request(text)?, previous)
}

#[pyfunction]
fn room_read_explicit(text: &str, previous: Option<RoomSubject>) -> Option<String> {
    let update = room_request(text)?;
    spoken_room(update, previous)?.1
}

// Resolve a spoken update once, keeping the projected question and the
// subject that may later be confirmed by actual playback together.
pub(super) fn spoken_room(
    update: RoomRequest, previous: Option<RoomSubject>,
) -> Option<(RoomSubject, Option<String>)> {
    let complete = matches!(update, RoomRequest::Complete(..));
    let subject = session_subject(update, previous)?;
    if complete {
        return Some((subject, None));
    }
    let quantity = if subject.1 { "luchtvochtigheid" } else { "temperatuur" };
    let question = format!("Wat is de {quantity} in de {}?", subject.0);
    // The full question will travel through the ordinary indoor read plan.
    let parsed = voice_room(&question.to_lowercase())?;
    (question.chars().count() <= 240 && parsed.0 == subject.0 && parsed.1.is_some() == subject.1)
        .then_some((subject, Some(question)))
}

pub(crate) fn room_request(text: &str) -> Option<RoomRequest> {
    static UPDATE: LazyLock<Regex> = LazyLock::new(|| full(&format!(r"{ADDRESS}(?:{QUANTITY}|{CHANGE}({AREA}))")));
    static BAD: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\b(?:in|op)\s+[^.,?!:…]+[.,?!:…]+\s*[\p{L}\p{N}_]").unwrap());
    static EXCLUDED: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\b(?:en|niet|of|maar|morgen|gisteren|vandaag|overmorgen)\b").unwrap());
    static HOUSE: LazyLock<Regex> = LazyLock::new(|| full(HOME));
    static NAME: LazyLock<Regex> = LazyLock::new(|| full(AREA));
    if text.chars().count() > 240 || text.chars().any(char::is_control) {
        return None;
    }
    let normalized = status_words(text).trim_end_matches(['?', '.', '!']).trim_end().to_lowercase();
    // Resolve ellipses before removing conversational prefixes such as "en".
    if let Some(captures) = UPDATE.captures(&normalized) {
        return match captures.get(1) {
            Some(area) => named_area(area.as_str()).then(|| RoomRequest::Area(area.as_str().to_owned())),
            None => Some(RoomRequest::Quantity(normalized.contains("luchtvochtigheid"))),
        };
    }
    let folded = words(&normalized);
    let captures = INDOOR.captures(question(&folded))?;
    let humidity = captures[1].ends_with("luchtvochtigheid");
    let room = captures.get(2).or_else(|| captures.get(3)).map_or("", |m| m.as_str());
    if BAD.is_match(&TAIL.replace(&normalized, "")) || EXCLUDED.is_match(room)
        || matches!(room, "die kamer" | "dezelfde kamer" | "andere kamer" | "buiten")
    {
        return None;
    }
    if room.is_empty() || HOUSE.is_match(room) {
        return Some(RoomRequest::Home(room.to_owned(), humidity));
    }
    if NAME.is_match(room) && named_area(room) {
        return Some(RoomRequest::Complete(room.to_owned(), humidity));
    }
    room.contains(' ').then(|| RoomRequest::Direct(room.to_owned(), humidity))
}

fn named_area(room: &str) -> bool {
    static EXCLUDED: LazyLock<Regex> = LazyLock::new(|| full(UNSPECIFIED));
    let name = match room.split_once(' ') {
        Some((name, number)) if number.bytes().all(|b| b.is_ascii_digit()) => name,
        Some(_) => return false,
        None => room,
    };
    name.chars().any(char::is_alphabetic) && !name.split('-').any(|part| EXCLUDED.is_match(part))
}

// Only complete, explicit subjects can establish a room.
pub(crate) fn closed_room(text: &str) -> Option<bool> {
    static PREFIX: LazyLock<Regex> = LazyLock::new(|| Regex::new(&format!(r"^{MEASUREMENT}{NOW}{LOCATION}")).unwrap());
    let normalized = words(text);
    if !(normalized.contains(" in ") || normalized.contains(" op "))
        || !PREFIX.is_match(question(&normalized))
    {
        return None;
    }
    if text.chars().count() > 240
        || text.chars().any(char::is_control)
        || normalized.split_whitespace().any(|word| matches!(word, "en" | "and"))
    {
        return Some(false);
    }
    Some(matches!(room_request(text), Some(RoomRequest::Complete(..))))
}

fn request(kind: &str, day: Option<i32>, focus: &str) -> Option<Request> {
    Some((kind.to_owned(), day, focus.to_owned()))
}

fn parse(words: &str, weekday: i32, previous: Option<&Request>) -> Option<Request> {
    static RECHECK: LazyLock<Regex> = LazyLock::new(|| {
        full(
            r"(?:het duurt (?:veel )?te lang )?je hoeft alleen (?:maar )?het weer (?:na te kijken|te checken|op te zoeken)",
        )
    });
    static OF_DAY: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\b(weer|weersverwachting|weerbericht) van (vandaag|(?:over)?morgen)\b").unwrap()
    });
    static AT_HOME: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r" (?:voor|in|bij) (?:onze woonplaats|ons thuis|ons in de buurt|hier thuis|thuis)$").unwrap()
    });
    static FUTURE: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\b(?:gaat|blijft|wordt|krijgen|komt|valt|weersverwachting|weersvoorspelling)\b").unwrap()
    });
    let weather = previous.filter(|p| p.0 == "weather");
    if weather.is_some() && RECHECK.is_match(words) {
        return weather.cloned();
    }
    let followup = words.starts_with("en ");
    let words = question(words);
    if CLOCK.is_match(words) {
        return request("clock", None, "summary");
    }
    // An explicit indoor location supersedes a forecast, even when the
    // weather grammar would normally strip a trailing "thuis".
    if weather.is_some() && matches!(room_request(words), Some(RoomRequest::Home(place, _)) if !place.is_empty()) {
        return None;
    }
    let words = OF_DAY.replace_all(words, "$1 $2");
    let mut times = WHEN.captures_iter(&words);
    let when = times.next().and_then(|c| c.get(1)).map_or("", |m| m.as_str());
    if times.next().is_some() {
        return None;
    }
    let mut day = match when {
        "dan" => previous.filter(|p| matches!(p.0.as_str(), "weather" | "date"))?.1,
        "gisteren" => Some(-1),
        "vandaag" => Some(0),
        "morgen" => Some(1),
        "overmorgen" => Some(2),
        _ => DAYS.iter().position(|&s| s == when).map(|pos| (pos as i32 - weekday).rem_euclid(7)),
    };
    let mut body = WHEN.replace(&words, " ").split_whitespace().collect::<Vec<_>>().join(" ");
    if body.is_empty() && (day.is_some() || (followup && when == "nu")) && when != "dan" {
        if let Some((kind, _, focus)) = previous {
            if kind == "date" {
                return request("date", day.or(Some(0)), focus);
            }
            if kind == "weather" && when != "gisteren" {
                return request("weather", day, focus);
            }
        }
    }
    if day.is_some() && matches!(body.as_str(), "welke datum is" | "welke dag is" | "wat voor dag is") {
        body.push_str(" het");
    }
    for (focus, rule) in DATES.iter() {
        if rule.is_match(&body) {
            return request("date", day.or(Some(0)), focus);
        }
    }
    if when == "gisteren" || (when == "dan" && weather.is_none()) {
        return None;
    }
    let body = AT_HOME.replace(&body, "");
    let outdoor = body.contains("buiten");
    let mut words = body.as_ref();
    for suffix in [" thuis", " hier", " buiten"] {
        words = words.strip_suffix(suffix).unwrap_or(words);
    }
    for &(focus, ref rule) in WEATHER.iter() {
        if !rule.is_match(words) {
            continue;
        }
        if focus == "temperature" && !outdoor && day.is_none() && weather.is_none() {
            return None;
        }
        if when.is_empty() && (followup || focus == "temperature" && !outdoor) {
            if let Some(prior) = weather {
                day = prior.1;
            }
        }
        if day.is_none() && when.is_empty() && (matches!(focus, "amount" | "chance") || FUTURE.is_match(words)) {
            day = Some(0);
        }
        return request("weather", day, focus);
    }
    if weather.is_none() && day.is_none() {
        return None;
    }
    let focus = match words.strip_prefix("de ").unwrap_or(words) {
        "wind" | "windkracht" => "wind",
        "regen" | "neerslag" => "rain",
        "temperatuur" | "hoeveel graden" => "temperature",
        _ if matches!(words, "weer" | "weersverwachting") => return request("weather", day, "summary"),
        _ => return None,
    };
    if when.is_empty() {
        if let Some(prior) = weather {
            day = prior.1;
        }
    }
    request("weather", day, focus)
}

#[pyfunction]
fn voice_fact(text: &str, weekday: i32, previous: Option<Request>) -> Option<Request> {
    parse(&words(text), weekday, previous.as_ref())
}

#[pyfunction]
fn voice_followup(
    text: &str,
    weekday: i32,
    allow_followup: bool,
    previous: Option<Request>,
) -> (Option<Request>, Option<String>) {
    followup(&words(text), weekday, allow_followup, previous)
}

fn followup(
    words: &str,
    weekday: i32,
    allow_followup: bool,
    previous: Option<Request>,
) -> (Option<Request>, Option<String>) {
    static RETRY: LazyLock<Regex> = LazyLock::new(|| {
        full(
            r"(?:(?:maar|dan|nou|nee|ja|dus|even|kun je|wil je|kan je) )*(?:zoek|kijk|controleer|check) (?:dat|dit|het)(?: (?:dan|nou|even|eens|zelf|toch|nog|een keer|op|na|uit|in home assistant|via home assistant|bij home assistant|alsjeblieft))*",
        )
    });
    let direct = parse(words, weekday, None);
    if direct.is_some() || !allow_followup || !previous.as_ref().is_some_and(|p| p.0 == "weather") {
        return (direct, None);
    }
    let follow = parse(words, weekday, previous.as_ref()).or_else(|| previous.filter(|_| RETRY.is_match(words)));
    let Some((kind, day, focus)) = &follow else { return (None, None) };
    if kind != "weather" {
        return (None, None);
    }
    let mut topic = match focus.as_str() {
        "summary" => "het weer",
        "temperature" => "hoe warm is het buiten",
        "wind" => "hoe hard waait het",
        "rain" => "regent het",
        "chance" => "wat is de regenkans",
        "amount" => "hoeveel regen valt er",
        _ => return (None, None),
    }
    .to_owned();
    if let Some(offset) = day {
        topic.push(' ');
        topic.push_str(match *offset {
            0 => "vandaag",
            1 => "morgen",
            2 => "overmorgen",
            3..=6 => DAYS[(weekday + offset).rem_euclid(7) as usize],
            _ => return (None, None),
        });
    }
    if parse(&topic, weekday, None) != follow {
        return (None, None);
    }
    (follow, Some(topic))
}

/// Classify one utterance. This supplies neither a grant nor a device result.
#[pyfunction(signature = (text, weekday, previous=None))]
fn voice_read(text: &Bound<'_, PyString>, weekday: i32, previous: Option<Request>) -> PyResult<Read> {
    const EMPTY: Read = (None, None, None);
    const MARKER: &str = " [Opnieuw lezen uit Home Assistant: ";
    let raw = text.to_str()?;
    let len = raw.chars().count();
    if len == 0 || len > 400 || raw.contains(['\r', '\n']) || !(0..7).contains(&weekday) {
        return Ok(EMPTY);
    }
    let folded = text.call_method0("casefold")?.extract::<String>()?;
    if let Some((question, suffix)) = raw.split_once(MARKER) {
        // A topic supplied in the transcript only counts if the normal
        // follow-up grammar reproduces the exact, canonical suffix.
        let Some(topic) = suffix.strip_suffix(']').filter(|_| len <= 240) else { return Ok(EMPTY) };
        let prior = parse(&words(topic), weekday, None).filter(|r| r.0 == "weather");
        let question = PyString::new(text.py(), question).call_method0("casefold")?.extract::<String>()?;
        let (fact, canonical) = followup(&words(&question), weekday, true, prior);
        return Ok(if canonical.as_deref() == Some(topic) { (fact, None, None) } else { EMPTY });
    }
    let normalized = words(&folded);
    let fact = parse(&normalized, weekday, previous.as_ref());
    let measurement = if fact.is_none() { room_request(&folded) } else { None };
    let action = if previous.is_some() {
        None
    } else if matches!(&measurement, Some(RoomRequest::Home(..))) {
        Some("lees_klimaat")
    } else if fact.as_ref().is_some_and(|(kind, day, focus)| {
        kind == "weather" && day.is_none() && focus == "summary"
    }) {
        Some("lees_weer")
    } else {
        static LIGHTS: LazyLock<Regex> = LazyLock::new(|| {
            full(r"welke lampen staan (?:er )?aan(?: (?:in huis|thuis|binnen))?")
        });
        // Keep the original strict punctuation boundary for lamp lists.
        let low = folded.split(super::super::space).filter(|s| !s.is_empty()).collect::<Vec<_>>().join(" ");
        let low = low.trim_end_matches(['?', '.', '!']);
        let low = low.strip_prefix("eva, ").or_else(|| low.strip_prefix("eva ")).unwrap_or(low);
        LIGHTS.is_match(low).then_some("lees_status")
    };
    Ok((fact, measurement.and_then(RoomRequest::indoor), action.map(str::to_owned)))
}

// A model may name a supported quantity. It cannot change the room, day or action.
#[derive(Default)]
struct Topics {
    clock: bool,
    date: bool,
    temperature: bool,
    wind: bool,
    rain: bool,
    sky: bool,
    daily: bool,
    outdoors: bool,
    on: bool,
}
impl Topics {
    fn weather(&self) -> bool {
        self.temperature || self.wind || self.rain || self.sky
    }
    fn read(text: &str, strict: bool) -> Option<Self> {
        let mut topics = Self::default();
        for word in text.split_whitespace() {
            match word {
                "hoelaat" | "klok" | "laat" | "tijd" | "tijdstip" | "uur" => topics.clock = true,
                "dag" | "datum" | "hoeveelste" | "kalender" | "kalenderdag" | "week" | "weekdag" | "weeknummer" => {
                    topics.date = true
                }
                "buitentemperatuur" | "fris" | "graden" | "heet" | "koud" | "kwik" | "temperatuur" | "thermometer"
                | "warm" => topics.temperature = true,
                "blaast" | "waaien" | "waait" | "wind" | "winderig" | "windkracht" | "windrichting"
                | "windsnelheid" => topics.wind = true,
                "bui" | "buien" | "droog" | "millimeter" | "nat" | "neerslag" | "neerslagkans" | "regen"
                | "regenachtig" | "regenen" | "regenkans" | "regent" => topics.rain = true,
                "bewolking"
                | "bewolkt"
                | "buitenlucht"
                | "lucht"
                | "weer"
                | "weerbeeld"
                | "weerbericht"
                | "weergoden"
                | "weersbericht"
                | "weersomstandigheden"
                | "weersverwachting"
                | "weersvoorspelling"
                | "wolken"
                | "zon"
                | "zonnetje"
                | "zonnig" => topics.sky = true,
                "blijft" | "gaan" | "gaat" | "komt" | "krijgen" | "valt" | "verwacht" | "verwachten"
                | "verwachting" | "voorspeld" | "voorspellen" | "voorspelling" | "voorspellingen" | "voorspelt"
                | "worden" | "wordt" | "zal" | "zullen" => topics.daily = true,
                "actueel" | "actuele" | "buiten" | "celsius" | "de" | "doet" | "een" | "eigenlijk" | "er"
                | "eruit" | "geeft" | "goed" | "groot" | "hard" | "hebben" | "het" | "hier" | "hoe" | "hoeveel"
                | "hoog" | "huidige" | "is" | "kans" | "krachtig" | "laag" | "leest" | "lokaal" | "lokale"
                | "melden" | "meldt" | "met" | "momenteel" | "mooi" | "nog" | "ongeveer" | "ons" | "op"
                | "precies" | "schijnt" | "slecht" | "snel" | "staat" | "sterk" | "thuis" | "toont" | "uit"
                | "van" | "veel" | "volgens" | "voor" | "wat" | "we" | "weinig" | "welk" | "welke" | "wij"
                | "wijst" | "zeggen" | "zegt" | "ziet" | "zijn" | "zit" | "zitten" => {}

                "aan" => topics.on = true,
                _ if strict => return None,
                _ => (),
            }
            topics.outdoors |= matches!(word, "buiten" | "buitentemperatuur");
        }
        Some(topics)
    }
}

#[pyfunction]
fn voice_fact_key(text: &str) -> Option<String> {
    static ECHO: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^(?:(?:hé|hey|hoi) )?eva,? ").unwrap());
    static QUESTION: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"^(?:wat|hoe|hoeveel|welke?|hoelaat|de hoeveelste|is|wordt|blijft|regent|waait|gaat|komt|krijgen|valt|staat|schijnt|zal|hebben|verwachten|in welke week) ").unwrap()
    });
    static SECOND: LazyLock<Regex> = LazyLock::new(|| Regex::new(r" (?:wat|hoe|hoeveel|welke?) ").unwrap());
    let text = text.strip_suffix('?').unwrap_or(text);
    let text = ECHO.replace(text.strip_suffix('.').unwrap_or(text).trim_end(), "");
    let body = text.strip_prefix("in ").unwrap_or(&text);
    if !QUESTION.is_match(&text) || SECOND.is_match(body) {
        return None;
    }
    let mut times = WHEN.captures_iter(&text);
    let marker = times.next().and_then(|c| c.get(1));
    let when = marker.map_or("", |m| m.as_str());
    if times.next().is_some() || when == "dan" {
        return None;
    }
    let t = Topics::read(&WHEN.replace(body, " "), true)?;
    if u8::from(t.clock) + u8::from(t.date) + u8::from(t.weather()) != 1 || t.on && t.weather() && !t.temperature {
        return None;
    }
    let relative = !matches!(when, "" | "nu" | "op dit moment");
    if relative && (t.clock || when == "gisteren" && t.weather()) {
        return None;
    }
    if !relative && t.temperature && !(t.outdoors || t.wind || t.rain || t.sky) {
        return None;
    }
    // A key stores only the day type. Resolve the real date at read time.
    if let Some((kind, day, focus)) = parse(&words(&text), 0, None) {
        return Some(format!("{kind}:{focus}:{}", if day.is_some() { "day" } else { "current" }));
    }
    if relative {
        let m = marker?;
        return Some(format!("{}{{day}}{}", &text[..m.start()], &text[m.end()..]));
    }
    Some(text.into_owned())
}

#[pyfunction]
fn voice_fact_target(text: &str, target: &str, weekday: i32) -> Option<Request> {
    if let Some(known) = parse(&words(text), weekday, None) {
        let code = if known.2 == "summary" { &known.0 } else { &known.2 };
        return (code == target).then_some(known);
    }
    let tokens = Topics::read(text, false)?;
    let when = WHEN.captures(text).and_then(|c| c.get(1)).map(|m| m.as_str());
    let mut day = match when {
        None | Some("nu" | "op dit moment") => None,
        Some(marker) => parse(marker, weekday, request("date", Some(0), "summary").as_ref())?.1,
    };
    if tokens.clock {
        return if target == "clock" { request("clock", None, "summary") } else { None };
    }
    if tokens.date {
        return match target {
            "date" => request("date", day.or(Some(0)), "summary"),
            "weekday" | "week" => request("date", day.or(Some(0)), target),
            _ => None,
        };
    }
    if !matches!(target, "weather" | "temperature" | "wind" | "rain" | "amount" | "chance")
        || tokens.wind != (target == "wind")
        || tokens.temperature != (target == "temperature")
        || tokens.rain != matches!(target, "rain" | "amount" | "chance")
    {
        return None;
    }
    if when.is_none() && (matches!(target, "amount" | "chance") || tokens.daily) {
        day = Some(0);
    }
    request("weather", day, if target == "weather" { "summary" } else { target })
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(calendar::voice_calendar, m)?)?;
    m.add_function(wrap_pyfunction!(voice_fact_target, m)?)?;
    m.add_function(wrap_pyfunction!(voice_fact_key, m)?)?;
    m.add_function(wrap_pyfunction!(voice_fact, m)?)?;
    m.add_function(wrap_pyfunction!(voice_followup, m)?)?;
    m.add_function(wrap_pyfunction!(voice_room, m)?)?;
    m.add_function(wrap_pyfunction!(room_read_pattern, m)?)?;
    m.add_function(wrap_pyfunction!(room_read_request, m)?)?;
    m.add_function(wrap_pyfunction!(local_voice_read, m)?)?;
    m.add_function(wrap_pyfunction!(room_read_subject, m)?)?;
    m.add_function(wrap_pyfunction!(room_read_explicit, m)?)?;
    m.add_function(wrap_pyfunction!(voice_read, m)?)?;
    m.add_function(wrap_pyfunction!(task_status_pattern, m)?)?;
    m.add_function(wrap_pyfunction!(task_status_request, m)?)?;
    m.add_function(wrap_pyfunction!(named_task_topic, m)?)?;
    m.add_function(wrap_pyfunction!(previous_task_status, m)?)?;
    Ok(())
}
