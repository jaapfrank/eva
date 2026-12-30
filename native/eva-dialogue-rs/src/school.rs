//! Private school projection and Telegram reports. Keep portal order for full
//! reports. Unknown dates remain available but never outrank a verified date.
mod recurrence;
use super::Obj;
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::BTreeMap;

const API: &str = "eva.bootstrap.school_day";
const RESULTS: &str = "RESULTATEN PER VAK";
const WORK: &str = "TOETSEN EN HUISWERK";
const PRACTISE: &str = "Selecteer één opdracht en tik op Beantwoorden om samen te oefenen.";
const NO_GRADES: &str = "Ik kon de cijfers niet controleren.";
const EMPTY_GRADES: &str = "Geen resultaten zichtbaar bij de laatste controle.";
const RELATIVE: &str = r"(?i)\b(vandaag|morgen|overmorgen)\b";
const TEST: &str = r"(?i)\b(toets|proefwerk|overhoring|so|pw|tentamen|examen)\b";
const CLOCK: &str = r"\s([01]?[0-9]|2[0-3])[:.]([0-5][0-9])(?:\s*[-–]\s*(?:[01]?[0-9]|2[0-3])[:.][0-5][0-9])?$";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    recurrence::register(m)?;
    m.add_function(wrap_pyfunction!(school_active_student, m)?)?;
    m.add_function(wrap_pyfunction!(school_grades, m)?)?;
    m.add_function(wrap_pyfunction!(school_facts, m)?)?;
    m.add_function(wrap_pyfunction!(school_command, m)?)?;
    m.add_function(wrap_pyfunction!(school_overview, m)?)
}

fn get<'p>(d: &Obj<'p>, k: &str) -> PyResult<Obj<'p>> { d.call_method1("get", (k,)) }
fn text(d: &Obj<'_>, k: &str) -> PyResult<String> { d.get_item(k)?.extract() }
fn fold(s: &Obj<'_>) -> PyResult<String> { s.call_method0("casefold")?.extract() }
fn rows<'p>(doc: &Obj<'p>, k: &str) -> PyResult<Vec<Obj<'p>>> {
    doc.call_method1("get", (k, PyList::empty(doc.py())))?.try_iter()?.collect()
}
fn units(s: &str) -> usize { s.encode_utf16().count() }
fn clipped(s: &str, n: usize) -> &str { &s[..s.char_indices().nth(n).map_or(s.len(), |x| x.0)] }
fn preview(s: &str) -> Option<String> {
    (s.chars().nth(220).is_some()).then(|| format!("{}…", clipped(s, 219).trim_end()))
}

#[pyfunction]
fn school_active_student(members: &Obj<'_>, cfg: &Obj<'_>) -> PyResult<bool> {
    let mut count = 0;
    for member in members.try_iter()? {
        let m = member?;
        if get(&m, "status")?.eq("active")? && get(&m, "role")?.eq("gezin")?
            && get(&m, "principal_id")?.eq(cfg.get_item("principal")?)?
            && get(&m, "principal_binding_id")?.str()?.as_any().eq(cfg.get_item("binding")?)?
            && fold(&m.call_method1("get", ("display_name", ""))?.call_method0("strip")?)? == fold(&cfg.get_item("student")?)?
        { count += 1; }
    }
    Ok(count == 1)
}

#[pyfunction]
fn school_grades<'p>(doc: &Obj<'p>, fresh: &Obj<'p>) -> PyResult<Vec<Obj<'p>>> {
    let mut grades = rows(doc, "grades")?;
    for (i, row) in grades.iter_mut().enumerate() {
        if fresh.contains(i)? {
            *row = row.call_method0("copy")?;
            row.set_item("new", true)?;
        }
    }
    Ok(grades)
}

// Use the host's zone database and Gregorian calendar. Ordinals avoid UTC
// rounding when a portal snapshot crosses a local midnight or DST boundary.
struct Calendar<'p> {
    checked: Obj<'p>, day: Obj<'p>, ordinal: i32, today: i32, minute: i32,
    re: Obj<'p>, date: Obj<'p>,
}

fn stamp(time: &Obj<'_>) -> PyResult<String> {
    Ok((time.call_method0("timestamp")?.extract::<f64>()? as i64).to_string())
}

impl<'p> Calendar<'p> {
    fn new(doc: &Obj<'p>, now: &Obj<'p>) -> PyResult<Self> {
        let py = doc.py();
        let dt = py.import("datetime")?;
        let zone = py.import(API)?.getattr("_ZONE")?;
        let checked = dt.getattr("datetime")?.call_method1("fromisoformat", (doc.get_item("checked_at")?,))?
            .call_method1("astimezone", (&zone,))?;
        let local = if now.is_none() { checked.clone() } else { now.call_method1("astimezone", (zone,))? };
        let day = checked.call_method0("date")?;
        Ok(Self {
            ordinal: day.call_method0("toordinal")?.extract()?, day, checked,
            today: local.call_method0("toordinal")?.extract()?,
            minute: local.getattr("hour")?.extract::<i32>()? * 60 + local.getattr("minute")?.extract::<i32>()?,
            re: py.import("re")?.into_any(), date: dt.getattr("date")?,
        })
    }

    fn parse(&self, raw: &Obj<'_>) -> PyResult<Option<(i32, i32)>> {
        let folded = fold(raw)?;
        let normalized = folded.split_whitespace().collect::<Vec<_>>().join(" ");
        let mut label = normalized.as_str();
        let clock = self.re.call_method1("search", (CLOCK, label))?;
        let start = if clock.is_none() { 1440 } else {
            label = clipped(label, clock.call_method0("start")?.extract()?);
            let number = |i: usize| -> PyResult<i32> { Ok(clock.get_item(i)?.extract::<String>()?.parse().unwrap_or(0)) };
            number(1)? * 60 + number(2)?
        };
        let (weekday, rest) = label.split_once(' ').unwrap_or((label, ""));
        let weekday = weekday.trim_end_matches(['.', ',']);
        let expected = "maandag dinsdag woensdag donderdag vrijdag zaterdag zondag".split(' ')
            .position(|name| weekday == name || weekday == &name[..2]);
        if expected.is_some() { label = rest; }
        let date = if let Some(i) = ["vandaag", "morgen", "overmorgen"].iter().position(|&s| label == s) {
            self.date.call_method1("fromordinal", (self.ordinal + i as i32,))
        } else if self.re.call_method1("fullmatch", (r"[0-9]{4}-[0-9]{2}-[0-9]{2}", label))?.is_truthy()? {
            self.date.call_method1("fromisoformat", (label,))
        } else {
            let parts = self.re.call_method1("fullmatch", (r"([0-9]{1,2})[-/ ]([a-z]+\.?|[0-9]{1,2})(?:[-/ ]([0-9]{4}))?", label))?;
            if parts.is_none() { return Ok(None); }
            let (d, m, y): (String, String, Option<String>) = parts.call_method0("groups")?.extract()?;
            let month = m.parse::<i32>().unwrap_or_else(|_| {
                let name = m.trim_end_matches('.');
                "januari februari maart april mei juni juli augustus september oktober november december"
                    .split(' ').position(|s| name == s || name == &s[..3]).map_or(0, |i| i as i32 + 1)
            });
            let year = if let Some(s) = &y { s.parse::<i32>().unwrap_or(0) } else {
                let shift = match (self.day.getattr("month")?.extract::<i32>()?, month) {
                    (12, 1) => 1, (1, 12) => -1, _ => 0,
                };
                self.day.getattr("year")?.extract::<i32>()? + shift
            };
            let date = self.date.call1((year, month, d.parse::<i32>().unwrap_or(0)));
            if let (None, Ok(day)) = (&y, &date) {
                if (day.call_method0("toordinal")?.extract::<i32>()? - self.ordinal).abs() > 31 { return Ok(None); }
            }
            date
        };
        match date {
            Ok(day) => {
                if let Some(i) = expected {
                    if !day.call_method0("weekday")?.eq(i)? { return Ok(None); }
                }
                Ok(Some((day.call_method0("toordinal")?.extract()?, start)))
            }
            Err(e) if e.is_instance_of::<PyValueError>(raw.py()) || e.is_instance_of::<PyOverflowError>(raw.py()) => Ok(None),
            Err(e) => Err(e),
        }
    }

    fn upcoming(&self, rows: &[Obj<'p>], limit: usize, work: bool) -> PyResult<Vec<Obj<'p>>> {
        let (mut dated, mut unknown) = (Vec::new(), Vec::new());
        let mut dates = BTreeMap::new();
        for row in rows {
            let when = row.get_item("when")?;
            let label = when.extract::<String>()?;
            let parsed = match dates.get(&label) {
                Some(parsed) => *parsed,
                None => {
                    let parsed = self.parse(&when)?;
                    dates.insert(label, parsed);
                    parsed
                }
            };
            match parsed {
                Some(key) if key >= (self.today, self.minute) => dated.push((key, row.clone())),
                None if unknown.len() < limit => unknown.push(row),
                _ => {}
            }
        }
        dated.sort_by_key(|r| r.0);
        if work && dated.len() > limit {
            for i in 0..dated.len() {
                if self.re.call_method1("search", (TEST, dated[i].1.get_item("kind")?))?.is_truthy()? {
                    if i >= limit { dated.swap(i, limit - 1); }
                    break;
                }
            }
        }
        let mut shown: Vec<_> = dated.into_iter().take(limit).map(|r| r.1).collect();
        for row in unknown.into_iter().take(limit.saturating_sub(shown.len())) {
            let copy = row.call_method0("copy")?;
            copy.set_item("date_unverified", true)?;
            shown.push(copy);
        }
        Ok(shown)
    }

    fn line(&self, row: &Obj<'_>, work: bool, short: bool) -> PyResult<String> {
        let raw = row.get_item("when")?;
        let mut date = raw.extract::<String>()?;
        if get(row, "date_unverified")?.is_truthy()? {
            date.push_str(" (?)");
        } else if self.today != self.ordinal && self.re.call_method1("search", (RELATIVE, &raw))?.is_truthy()? {
            if let Some((ordinal, _)) = self.parse(&raw)? {
                let replacement = self.date.call_method1("fromordinal", (ordinal,))?.call_method1("strftime", ("%d-%m-%Y",))?;
                date = self.re.call_method1("sub", (RELATIVE, replacement, raw))?.extract()?;
            } else { date.push_str(" (?)"); }
        }
        let subject = text(row, "subject")?;
        if work {
            let mut detail = text(row, "detail")?;
            if short { detail = preview(&detail).unwrap_or(detail); }
            Ok(format!("{date}  ·  {subject}  ·  {}\n{detail}", text(row, "kind")?))
        } else {
            let room = get(row, "room")?.extract::<Option<String>>()?.unwrap_or_default();
            Ok([date, subject, room].into_iter().filter(|s| !s.is_empty()).collect::<Vec<_>>().join("  ·  "))
        }
    }
}

#[pyfunction]
fn school_facts<'p>(doc: &Obj<'p>, now: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let py = doc.py();
    let facts = PyDict::new(py);
    facts.set_item("source", "Somtoday")?;
    facts.set_item("current", doc.is_truthy()?)?;
    if !doc.is_truthy()? { return Ok(facts); }
    let cal = Calendar::new(doc, now)?;
    let sections = doc.get_item("sections")?;
    facts.set_item("at", cal.checked.call_method0("isoformat")?)?;
    facts.set_item("sections", &sections)?;
    facts.set_item("lessons", cal.upcoming(&rows(doc,"lessons")?, 6, false)?)?;
    let mut work = cal.upcoming(&rows(doc,"work")?, 8, true)?;
    for row in &mut work {
        if let Some(detail) = preview(&text(row,"detail")?) {
            *row = row.call_method0("copy")?;
            row.set_item("detail", detail)?;
        }
    }
    facts.set_item("work", work)?;
    facts.set_item("private_overview", "/school")?;
    facts.set_item("personal_results", "/cijfers")?;
    let api = py.import(API)?;
    let cfg = api.call_method0("school_config")?;
    if !cfg.is_truthy()? || !get(&cfg,"share_with_eva")?.is(true.into_pyobject(py)?.as_any())
        || !sections.contains("grades")? { return Ok(facts); }
    for k in ["principal","binding","student"] {
        if !get(doc,k)?.eq(cfg.get_item(k)?)? { return Ok(facts); }
    }
    let averages = PyDict::new(py);
    let mut grades = Vec::new();
    for row in api.call_method1("visible_grades", (&cfg,doc,now))?.try_iter()? {
        let r = row?;
        if r.contains("average")? { averages.set_item(r.get_item("subject")?, r.get_item("average")?)?; }
        if r.contains("result")? { grades.push((!get(&r,"new")?.is_truthy()?,r)); }
    }
    grades.sort_by_key(|r| r.0);
    let results = PyList::empty(py);
    for (_,r) in grades.into_iter().take(25) {
        let copy = r.call_method0("copy")?;
        if copy.contains("average")? { copy.del_item("average")?; }
        results.append(copy)?;
    }
    facts.set_item("averages", averages)?;
    facts.set_item("grades", results)?;
    let view = get(&cfg,"family_view")?;
    if view.is_instance_of::<PyString>() {
        let s = view.extract::<String>()?;
        if !s.trim().is_empty() { facts.set_item("family_view", clipped(s.trim(),200))?; }
    }
    Ok(facts)
}

type Request = (usize, String, String, usize);
fn grade_request(py: Python<'_>, command: &str) -> PyResult<Option<Request>> {
    let s = fold(PyString::new(py, command).as_any())?.split_whitespace().collect::<Vec<_>>().join(" ");
    let re = py.import("re")?;
    let more = re.call_method1("fullmatch",(r"/cijfers_([0-9]{1,2})_([0-9]{10})_([0-9]{1,3})", &s))?;
    if !more.is_none() {
        let (p,t,i): (String,String,String) = more.call_method0("groups")?.extract()?;
        return Ok(Some((p.parse().unwrap_or(0),String::new(),t,i.parse().unwrap_or(0))));
    }
    if s == "/cijfers" || s.starts_with("/cijfers ") {
        return Ok(Some((1,s[8..].trim().into(),String::new(),0)));
    }
    let pattern = concat!(r"(?:eva,? )?(?:(?:wat zijn mijn cijfers|laat (?:me )?mijn cijfers zien|mijn cijfers)",
        r"(?: voor (.+))?|(?:hoe sta ik|wat sta ik|welke cijfers heb ik) voor (.+))");
    let m = re.call_method1("fullmatch",(pattern,s.trim_end_matches(['?','!'])))?;
    if m.is_none() { return Ok(None); }
    let (a,b): (Option<String>,Option<String>) = m.call_method0("groups")?.extract()?;
    Ok(Some((1,a.or(b).unwrap_or_default(),String::new(),0)))
}

#[pyfunction]
fn school_command(py: Python<'_>, command: &str) -> PyResult<bool> {
    Ok(command == "/school" || grade_request(py,command)?.is_some() ||
       py.import("re")?.call_method1("fullmatch",(r"/(?:rooster|huiswerk)(?:_[0-9]{1,2}_[0-9]{10})?",command))?.is_truthy()?)
}

fn grade_line(r: &Obj<'_>, subject: bool, shared: bool) -> PyResult<String> {
    let mut parts = Vec::new();
    if subject { parts.push(text(r,"subject")?); }
    if r.contains("result")? { parts.push(text(r,"result")?); }
    for (k,label) in [("weight","weging "),("average","gemiddelde school "),("when","")] {
        if !(shared && k == "average") && get(r,k)?.is_truthy()? {
            parts.push(format!("{label}{}",r.get_item(k)?));
        }
    }
    let line = parts.join("  ·  ");
    Ok(if subject || parts.is_empty() {line} else {format!("\n    {line}")})
}

fn results(doc: &Obj<'_>, heading: &str, current: &str, req: Request) -> PyResult<String> {
    let (page,mut subject,old,mut index) = req;
    let head = format!("{heading}\n\n{RESULTS}\n");
    if !old.is_empty() && old != current { return Ok(head + "Somtoday is intussen bijgewerkt. Begin opnieuw bij /cijfers."); }
    if !doc.get_item("sections")?.contains("grades")? { return Ok(head + NO_GRADES); }
    let grades = rows(doc,"grades")?;
    if grades.is_empty() { return Ok(head + EMPTY_GRADES); }
    let mut groups = BTreeMap::new();
    for r in &grades { groups.entry(fold(&r.get_item("subject")?)?).or_insert_with(Vec::new).push(r); }
    let first = text(&grades[0],"subject")?;
    if index > 0 {
        let Some(key) = groups.keys().nth(index-1) else { return Ok(head + "Kies opnieuw een vak uit /cijfers."); };
        subject = key.clone();
    }
    if !subject.is_empty() {
        let Some(i) = groups.keys().position(|k| k == &subject) else {
            let mut choices = Vec::new();
            for r in groups.values().flatten() {
                let name = text(r,"subject")?;
                if !choices.contains(&name) { choices.push(name); }
            }
            return Ok(format!("{head}Dat vak zie ik hier niet. Kies een vak uit /cijfers.\nBijvoorbeeld /cijfers {first}\n{}",clipped(&choices.join(", "),680)));
        };
        index = i + 1;
        groups.retain(|k,_| k == &subject);
    }
    let mut count = 0;
    let mut pages = Vec::new();
    let mut body = String::new();
    let mut size = 0;
    for group in groups.values() {
        let mut title = text(group[0],"subject")?;
        let average = get(group[0],"average")?;
        let mut shared = average.is_truthy()?;
        for r in group { shared &= average.eq(get(r,"average")?)?; }
        if shared { title += &format!("  ·  gemiddelde school {average}"); }
        for (i,r) in group.iter().enumerate() {
            if r.contains("result")? { count += 1; }
            let entry = grade_line(r,false,shared)?;
            let chunk = if i == 0 { format!("\n\n{title}{entry}") } else { entry.clone() };
            size += units(&chunk);
            if size > 3000 {
                pages.push(body);
                body = format!("{title}{entry}");
                size = units(&body);
            } else { body += &chunk; }
        }
    }
    pages.push(body);
    if page == 0 || page > pages.len() { return Ok(head + "Die pagina bestaat niet. Begin bij /cijfers."); }
    let mut out = head + &match count {
        0 => "Alleen het vakgemiddelde is zichtbaar".to_string(),
        1 => "1 zichtbaar resultaat".to_string(),
        _ => format!("{count} zichtbare resultaten"),
    };
    if pages.len() > 1 { out += &format!("  ·  pagina {page} van {}",pages.len()); }
    out += &format!("\n\n{}",pages[page-1].trim());
    if page < pages.len() { out += &format!("\n\nVerder met /cijfers_{}_{current}_{index}",page+1); }
    if groups.len() > 1 { out += &format!("\n\nEén vak bekijken? Typ /cijfers {first}"); }
    Ok(out + "\n\n/school   /huiswerk   /rooster")
}

fn schedule(cal:&Calendar<'_>, doc:&Obj<'_>, command:&str, heading:&str) -> PyResult<Option<String>> {
    let m = cal.re.call_method1("fullmatch",(r"/(rooster|huiswerk)(?:_(\d{1,2})_(\d{10}))?",command))?;
    if m.is_none() { return Ok(None); }
    let (name,page,old): (String,Option<String>,Option<String>) = m.call_method0("groups")?.extract()?;
    let current = stamp(&cal.checked)?;
    if old.is_some_and(|s| s != current) {
        return Ok(Some(format!("{heading}\nSomtoday is intussen bijgewerkt. Begin opnieuw bij /{name}.")));
    }
    let work = name == "huiswerk";
    let items = rows(doc,if work {"work"} else {"lessons"})?;
    if items.is_empty() { return Ok(None); }
    let number = match page {
        None => 1,
        Some(p) => doc.py().import("builtins")?.getattr("int")?.call1((p,))?.extract::<usize>()?,
    };
    let mut page = 1;
    let mut size = 0;
    let title = if work {WORK} else {"ROOSTER"};
    let mut out = format!("{heading}\n\n{title}");
    for row in items {
        let line = cal.line(&row,work,false)?;
        let n = units(&line);
        if size + n > 3400 { page += 1; size = 0; }
        size += n + 1;
        if page == number { out.push('\n'); out += &line; }
        if page > number { break; }
    }
    if number == 0 || number > page {
        return Ok(Some(format!("{heading}\nDie pagina bestaat niet. Begin opnieuw bij /{name}.")));
    }
    if number < page { out += &format!("\n\nEen deel past op de volgende pagina. Verder met /{name}_{}_{current}",number+1); }
    out += "\n\n/school   /rooster   /huiswerk   /cijfers";
    if work { out.push('\n'); out += PRACTISE; }
    Ok(Some(out))
}

#[pyfunction]
fn school_overview<'p>(doc:&Obj<'p>, command:&str, now:&Obj<'p>, private:bool) -> PyResult<Option<String>> {
    let req = grade_request(doc.py(),command)?;
    if private && !command.contains("cijfers") {
        if let Some((_,subject,_,_)) = &req {
            let mut found = false;
            for row in rows(doc,"grades")? {
                if fold(&row.get_item("subject")?)? == *subject { found = true; break; }
            }
            if !found { return Ok(None); }
        }
    }
    if !doc.is_truthy()? {
        return Ok(Some("Ik heb nu geen actueel schooloverzicht. Controleer of de aparte Somtoday-sessie nog is ingelogd. Je kunt ook een uitsnede sturen met als bijschrift ‘schoolwerk’.".into()));
    }
    let cal = Calendar::new(doc,now)?;
    let heading = cal.checked.call_method1("strftime",("Somtoday  ·  %d-%m om %H.%M",))?.extract::<String>()?;
    if let Some(r) = req { return results(doc,&heading,&stamp(&cal.checked)?,r).map(Some); }
    if let Some(s) = schedule(&cal,doc,command,&heading)? { return Ok(Some(s)); }
    let command = command.split('_').next().unwrap_or_default();
    let mut lines = vec![heading];
    let mut partial = false;
    for (work,cmd,key,title,limit,missing,empty,past) in [
        (false,"/rooster","lessons","ROOSTER",6,"Het rooster is niet beschikbaar.",
         "Geen lessen zichtbaar in de opgehaalde periode.","Geen komende lessen gevonden. Bekijk /rooster voor de gelezen regels."),
        (true,"/huiswerk","work",WORK,5,"Ik kon het schoolwerk niet controleren.",
         "Geen opdrachten zichtbaar in de opgehaalde periode.","Ik zie alleen eerdere data. Kijk bij /huiswerk wat er nog openstaat.")
    ] {
        if command != "/school" && command != cmd { continue; }
        lines.extend([String::new(),title.into()]);
        let items = rows(doc,key)?;
        partial |= items.len() > limit;
        let shown = cal.upcoming(&items,limit,work)?;
        for row in &shown { lines.push(cal.line(row,work,true)?); }
        if !doc.get_item("sections")?.contains(key)? { lines.push(missing.into()); }
        else if items.is_empty() { lines.push(empty.into()); }
        else if shown.is_empty() { lines.push(past.into()); }
    }
    if command == "/school" {
        lines.extend([String::new(),RESULTS.into()]);
        let grades = rows(doc,"grades")?;
        partial |= grades.len() > 6;
        for r in grades.iter().take(6) { lines.push(grade_line(r,true,false)?); }
        if !doc.get_item("sections")?.contains("grades")? { lines.push(NO_GRADES.into()); }
        else if grades.is_empty() { lines.push(EMPTY_GRADES.into()); }
    }
    let mut size = lines.iter().map(|s| units(s)+1).sum::<usize>();
    while size > 3601 {
        if let Some(line) = lines.pop() { size -= units(&line)+1; }
        partial = true;
    }
    if partial { lines.push("\nEen deel past hier niet. Bekijk de overige regels in Somtoday.".into()); }
    lines.push("\n/rooster   /huiswerk   /cijfers".into());
    if matches!(command,"/school"|"/huiswerk") && get(doc,"work")?.is_truthy()? { lines.push(PRACTISE.into()); }
    Ok(Some(lines.join("\n")))
}
