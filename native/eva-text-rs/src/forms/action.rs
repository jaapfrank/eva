//! Bind website edits to owner-supplied clauses and distinguish preview from grant reuse.
//! Use CPython regex for exact Unicode boundaries and lookarounds in existing grants.
use super::{fold, Obj};
use pyo3::{prelude::*, types::{PyString, PyList, PyDict}, exceptions::PyValueError};
use std::collections::{HashSet,HashMap};
use unicode_normalization::{char::canonical_combining_class, UnicodeNormalization};

const RESTRICTED: &[&str] = &[
    "2fa", "abonnement", "access", "account", "accounts", "admin", "annuleren", "archive",
    "archiveren", "bank", "beheerder", "berichten", "bestellen", "bestelling", "betaal", "betalen",
    "betaling", "betalingen", "beveiliging", "bic", "billing", "blokkeren", "broadcast", "buy",
    "cancel", "card", "charge", "checkout", "close", "credential", "credentials", "creditcard",
    "cvc", "cvv", "deactiveer", "deel", "delen", "delete", "deliver", "destroy",
    "disable", "donate", "doneren", "eigendom", "email", "empty", "erase", "factuur",
    "gebruikersnaam", "geheim", "iban", "indienen", "invite", "invoice", "key", "koop",
    "kopen", "leegmaken", "login", "logout", "machtiging", "machtigingen", "mail", "message",
    "mfa", "opzeggen", "order", "otp", "overdracht", "owner", "passcode", "passwd",
    "password", "passwords", "pay", "payment", "payments", "payout", "paypal", "permission",
    "permissions", "pin", "pincode", "price", "prijs", "public", "publicatie", "publiceer",
    "publiceerbaar", "publiceren", "publish", "published", "purchase", "rechten", "refund", "remove",
    "reset", "revoke", "rol", "role", "roles", "rollen", "secret", "security",
    "send", "sessie", "share", "signout", "sleutel", "sluiten", "stopzetten", "subscription",
    "toegang", "toestemming", "token", "tokens", "totp", "transfer", "trash", "uitnodigen",
    "uitschakelen", "uitschrijven", "username", "veiligheid", "versturen", "verstuur", "verwijder", "verwijderen",
    "verzend", "verzenden", "wachtwoord", "wis", "wissen",
];
const COMPOUNDS: &[&str] = &[
    "abonnement", "accesstoken", "annuleer", "apikey", "authenticat", "bankrekening", "bestelling", "betaal",
    "betaling", "checkout", "creditcard", "debitcard", "delete", "emailadres", "factuur", "gebruikersnaam",
    "herstelcode", "inlog", "opzeg", "password", "payment", "publicatie", "publiceer", "publish",
    "rekeningnummer", "removeall", "secretkey", "securitycode", "sendmail", "toegangscode", "tweestaps", "uitschrijv",
    "vernietig", "verstuur", "verwijder", "verzend", "wachtwoord",
];
const READ_ONLY: &str = r#"\b(?:alleen\s+(?:lezen|controleren|bekijken)|(?:niet|niets|niks|zonder)\s+(?:te\s+)?(?:wijzigen|opslaan|veranderen|aanpassen|bewaren|aanvinken|uitvinken)|(?:verander|wijzig|bewaar|pas)\s+(?:niets|niks|geen|niet)|sla\s+(?:het\s+)?(?:nog\s+)?niet\s+op|read[ -]only|(?:do not|don't)\s+(?:change|edit|save|update))\b"#;
const QUESTION: &str = r#"\b(?:hoe|wanneer|waarom|niet|geen|voorbeeld|als|how|why|not|example)\b"#;
const PERMISSION: &str = r#"\b(?:toestemming|machtiging|automatisch|permission|consent)\b"#;
const REVOKE: &str = r#"\b(?:trek\b.*\bin|intrekken|herroep|verwijder|stop|schakel\b.*\buit|vraag\b.*\bweer|revoke|withdraw|disable)\b"#;
const YES: &str = r#"true|ja|aan|aanzetten|aanvinken|aangevinkt|inschakelen|ingeschakeld|on|enable"#;
const NO: &str = r#"false|nee|uit|uitzetten|uitvinken|uitgevinkt|uitschakelen|uitgeschakeld|off|disable"#;
const BEFORE_VALUE: &str = r#"\s*(?:(?:nu\s+)?(?:op|in|naar|tot|voor|is|wordt|to|=|:)\s*)?['"‘“]?(?:"#;
const AFTER_VALUE: &str = r#")['"’”]?\s*(?:(?:,|;|en|and|&|\+)\s*)?(?:(?:en|and)\s+)?(?:(?:zet|wijzig|kies|vink|verander|maak|stel)\s+)?(?:(?:de|het|bij)\s*)?(?:(?:sla(?:\s+(?:dit|het|alles|ze))?\s+op|bewaar|opslaan|save))?\s*[.!?]?\s*"#;
const CONDITIONAL: &str = r#"\b(?:niet|geen|nooit|zonder|voorbeeld|als|indien|alleen|toestemming|bevestig\w*|akkoord|goedkeur\w*|toestaan|zodra|wanneer|eerst|overleg|wacht\w*|mits|voordat|controleer|lees|zou ik|moet ik|no|not|never|example|whether|if|read|only|ask|confirm|once|after|when|approv\w*|permission|consent)\b"#;
const ALTERNATIVE: &str = r#"\b(?:niet|geen|nooit|zonder|mits|voordat|alleen|als|indien|of|or|if|not)\b"#;
const GROUP_PREFIX: &str = r#"\s*(?:(?:hey?|h[ée])\s+)?(?:eva[ ,]+)?(?:graag\s+|please\s+)?(?:(?:kun|kan|wil|zou)\s+(?:je|jij)\s+)?(?:wijzig|verander|zet|kies|pas|vul|maak|stel in|selecteer|vink|sla|update|change|set|save|select|edit)(?:\s+(?:op|bij|in|via|nu|de|het|voor|on|at|the))*\s*[:,]?\s*"#;
const GREETING: &str = r#"^\s*(?:hey?\s+|h[ée]\s+)?(?:eva[ ,]+)?(?:graag\s+|please\s+)?"#;
const POLITE: &str = r#"(?:kun|kan|wil|zou)\s+(?:je|jij)\b"#;
const INFINITIVE: &str = r#"\b(?:wijzigen|veranderen|zetten|kiezen|aanpassen|invullen|opslaan|instellen|selecteren|aanvinken|uitvinken)\b"#;
const COMMAND: &str = r#"(?:wijzig|verander|zet|kies|pas|vul|maak|stel in|selecteer|vink|sla|update|change|set|save|select|edit)\b"#;

fn invalid() -> PyErr { PyValueError::new_err("Controleer het webadres, de veldnaam en de nieuwe waarde in de opdracht.") }
fn check(ok: bool) -> PyResult<()> { if ok { Ok(()) } else { Err(invalid()) } }

#[pyfunction]
fn site_risky_target(value: &Obj<'_>) -> PyResult<bool> {
    if !value.is_instance_of::<PyString>() || value.len()? > 2048 { return Ok(true); }
    let py = value.py();
    let raw = value.extract::<&str>()?;
    let decoded = if raw.contains('%') {
        let decode = py.import("urllib.parse")?.getattr("unquote")?;
        decode.call1((decode.call1((raw,))?,))?.extract::<String>()?
    } else { raw.to_owned() };
    let mut clean = String::new();
    let mut lower = false;
    for c in decoded.nfkd().filter(|c| canonical_combining_class(*c) == 0) {
        if if c.is_ascii() { c.is_ascii_control() } else { !PyString::new(py,&c.to_string()).call_method0("isprintable")?.is_truthy()? } { continue; }
        if lower && c.is_ascii_uppercase() { clean.push(' '); }
        clean.push(c);
        lower = c.is_ascii_lowercase();
    }
    let folded = fold(&PyString::new(py,&clean))?;
    let words: Vec<String> = py.import("re")?.call_method1("findall",(r"[^\W_]+",folded))?.extract()?;
    if words.iter().any(|w| RESTRICTED.binary_search(&w.as_str()).is_ok()) { return Ok(true); }
    let compact = words.concat();
    Ok(COMPOUNDS.iter().any(|part| compact.contains(part)))
}

struct Text<'p>(Obj<'p>);
impl<'p> Text<'p> {
    fn new(py: Python<'p>) -> PyResult<Self> { Ok(Self(py.import("re")?.into_any())) }
    fn escape(&self,s:&str)->PyResult<String>{ self.0.call_method1("escape",(s,))?.extract() }
    fn search(&self,rx:&str,s:&str)->PyResult<bool>{ self.0.call_method1("search",(rx,s,2))?.is_truthy() }
    fn full(&self,rx:&str,s:&str)->PyResult<bool>{ self.0.call_method1("fullmatch",(rx,s,2))?.is_truthy() }
    fn once(&self,s:&str)->PyResult<bool>{ Ok(self.0.call_method1("findall",("https?://",s,2))?.len()?==1) }
    fn mentions(&self,s:&str,url:&str)->PyResult<bool>{
        let target = format!(r#"(?:^|[\s<(\["'‘“]){}(?=$|[\s>)\]"'’”]|[.,;:!?](?:\s|$))"#,self.escape(url)?);
        self.0.call_method1("search",(target,s))?.is_truthy()
    }
    fn remove(&self,body:&str,rx:&str,flags:i32,required:bool)->PyResult<String>{
        let (text,n):(String,usize)=self.0.call_method1("subn",(rx," ",body,1,flags))?.extract()?;
        check(!required || n == 1)?;
        Ok(text)
    }
    fn assignment(&self,body:&str,name:&str,value:&str)->PyResult<()> {
        let mut rest = self.remove(body,&format!(r"(?<!\w){}(?!\w)",self.escape(name)?),2,true)?;
        if matches!(value,"true"|"false") {
            let yes=self.search(&format!(r"\b({YES})\b"),&rest)?;
            let no=self.search(&format!(r"\b({NO})\b"),&rest)?;
            check(yes!=no && yes==(value=="true"))?;
        } else {
            rest=self.remove(&rest,&format!(r"(?<!\w)(?<!\d[.,]){}(?!\w|[.,]\d)",self.escape(value)?),0,true)?;
        }
        check(!self.search(READ_ONLY,&rest)?)
    }
    fn waypoints(&self,text:&str,url:&str,via:&Obj<'_>)->PyResult<String>{
        check(self.mentions(text,url)? && self.once(text)? && !self.search(READ_ONLY,text)?)?;
        let masked=text.replace(url,&" ".repeat(url.chars().count()));
        let mut chars:Vec<char>=text.chars().collect();
        let mut offset=0;
        for label in via.try_iter()? {
            let pattern=format!(r"(?<!\w){}(?!\w)",self.escape(label?.extract::<&str>()?)?);
            let m=self.0.call_method1("compile",(pattern,2))?.call_method1("search",(&masked,offset))?;
            check(!m.is_none())?;
            let (start,end):(usize,usize)=m.call_method0("span")?.extract()?;
            chars[start..end].fill(' ');
            offset=end;
        }
        Ok(chars.into_iter().collect())
    }

    // Longest label first. Every field and literal must occupy its own clause.
    fn group(&self,body:&str,steps:&Obj<'_>,direct:bool)->PyResult<bool>{
        let mut names=HashMap::new();
        let mut labels=Vec::new();
        for row in steps.try_iter()? {
            let row=row?;
            let label=row.get_item("field")?;
            labels.push(label.extract::<String>()?);
            names.insert(fold(&label)?,row.get_item("value")?.extract::<String>()?);
        }
        labels.sort_by_key(|s|std::cmp::Reverse(s.chars().count()));
        let parts=labels.iter().map(|s|self.escape(s)).collect::<PyResult<Vec<_>>>()?;
        let rx=format!(r"(?<!\w)(?:{})(?!\w)",parts.join("|"));
        let hits=self.0.call_method1("finditer",(rx,body,2))?.try_iter()?.collect::<PyResult<Vec<_>>>()?;
        check(hits.len()==labels.len())?;
        let chars:Vec<char>=body.chars().collect();
        let mut prefix=String::new();
        for (i,m) in hits.iter().enumerate(){
            let (start,end):(usize,usize)=m.call_method0("span")?.extract()?;
            if i==0 {prefix=chars[..start].iter().collect();}
            let stop=if let Some(next)=hits.get(i+1){next.call_method0("start")?.extract()?}else{chars.len()};
            let label=m.get_item(0)?;
            let value=names.remove(&fold(&label)?).ok_or_else(invalid)?;
            if direct {
                let literal=match value.as_str(){"true"=>YES.into(),"false"=>NO.into(),_=>self.escape(&value)?};
                if !self.full(&format!("{BEFORE_VALUE}{literal}{AFTER_VALUE}"),&chars[end..stop].iter().collect::<String>())? { return Ok(false); }
            } else {
                self.assignment(&chars[start..stop].iter().collect::<String>(),label.extract()?,&value)?;
            }
        }
        if direct {
            if self.search(ALTERNATIVE,body)? || !self.full(GROUP_PREFIX,&prefix)? { return Ok(false); }
            self.command(&prefix)
        } else {
            check(!self.search(READ_ONLY,body)?)?;
            Ok(true)
        }
    }

    fn command(&self,body:&str)->PyResult<bool>{
        let trimmed=PyString::new(self.0.py(),body).call_method0("strip")?;
        let rest=self.0.call_method1("sub",(GREETING,"",trimmed,0,2))?;
        let s=rest.extract::<&str>()?;
        if self.search(&format!("^{POLITE}"),s)? { self.search(INFINITIVE,s) }
        else {self.search(&format!("^{COMMAND}"),s)}
    }
}

#[pyfunction]
fn site_mentions_url(text:&Obj<'_>,url:&str)->PyResult<bool>{
    Ok(text.is_instance_of::<PyString>() && Text::new(text.py())?.mentions(text.extract()?,url)?)
}

#[pyfunction]
fn site_revocation(text:&Obj<'_>,url:&str)->PyResult<bool>{
    if !site_mentions_url(text,url)? {return Ok(false);}
    let re=Text::new(text.py())?;
    if !re.once(text.extract()?)? {return Ok(false);}
    let body=fold(&text.call_method1("replace",(url," "))?)?;
    for (rx,expected) in [(QUESTION,false),(PERMISSION,true),(REVOKE,true)]{
        if re.0.call_method1("search",(rx,&body))?.is_truthy()? != expected { return Ok(false); }
    }
    Ok(true)
}

fn field(step:&Obj<'_>)->PyResult<()> {
    check(step.is_instance_of::<PyDict>() && step.len()?==2 && step.contains("field")? && step.contains("value")?)?;
    for (key,limit) in [("field",100),("value",400)] {
        let v=step.get_item(key)?;
        check(v.is_instance_of::<PyString>() && (1..=limit).contains(&v.len()?)
            && v.call_method0("strip")?.eq(&v)? && v.call_method0("isprintable")?.is_truthy()?)?;
    }
    check(!site_risky_target(&step.get_item("field")?)?)
}

fn receipt_size(action:&Obj<'_>)->PyResult<()> {
    let py=action.py();
    let kwargs=PyDict::new(py);
    kwargs.set_item("ensure_ascii",false)?;
    check(py.import("json")?.getattr("dumps")?.call((action,),Some(&kwargs))?.call_method0("encode")?.len()? <= 5800)
}

#[pyfunction]
fn site_action(url:&Obj<'_>,action:&Obj<'_>,text:&Obj<'_>,direct:bool)->PyResult<bool> {
    let py=url.py();
    let re=Text::new(py)?;
    check(url.is_instance_of::<PyString>() && url.len()?<=260 && url.call_method1("startswith",("https://",))?.is_truthy()?)?;
    let url=url.extract::<&str>()?;
    check(!re.search(r"[?#\\@\s]",url)?)?;
    let parsed=py.import("urllib.parse")?.call_method1("urlsplit",(url,))?;
    check(parsed.getattr("hostname")?.is_truthy()? && !site_risky_target(&parsed.getattr("path")?)?)?;
    check(action.is_instance_of::<PyDict>())?;
    let mut edit=action.clone();
    let mut message=None;
    if action.contains("via")? {
        let via=action.get_item("via")?;
        check(via.is_instance_of::<PyList>() && (1..=5).contains(&via.len()?))?;
        for entry in via.try_iter()? {
            let label=entry?;
            check(label.is_instance_of::<PyString>() && (1..=80).contains(&label.len()?)
                && label.call_method0("isprintable")?.is_truthy()?
                && PyString::new(py," ").call_method1("join",(label.call_method0("split")?,))?.eq(&label)?
                && !site_risky_target(&label)?)?;
        }
        receipt_size(action)?;
        if !text.is_none(){check(text.is_instance_of::<PyString>())?;message=Some(re.waypoints(text.extract()?,url,&via)?);}
        edit=action.call_method0("copy")?;
        edit.del_item("via")?;
    }
    let group=edit.contains("steps")?;
    if group {
        let steps=edit.get_item("steps")?;
        check(edit.len()?==1 && steps.is_instance_of::<PyList>() && (2..=8).contains(&steps.len()?))?;
        let mut labels=HashSet::new();
        let normalize=py.import("unicodedata")?.getattr("normalize")?;
        for step in steps.try_iter()?{
            let step=step?;
            field(&step)?;
            let label=normalize.call1(("NFKC",step.get_item("field")?))?.call_method0("casefold")?;
            check(labels.insert(label.call_method0("split")?.extract::<Vec<String>>()?))?;
        }
        receipt_size(action)?;
    } else { field(&edit)?; }
    if text.is_none(){check(!direct)?; return Ok(true);}
    check(text.is_instance_of::<PyString>())?;
    let original=text.extract::<&str>()?;
    let s=message.as_deref().unwrap_or(original);
    check(re.mentions(s,url)?)?;
    let body=s.replace(url," ");
    if group {
        check(re.once(s)?)?;
        re.group(&body,&edit.get_item("steps")?,false)?;
    } else {
        let stripped=re.0.call_method1("sub",(r"(?i)https?://\S+"," ",s))?;
        re.assignment(stripped.extract()?,edit.get_item("field")?.extract()?,edit.get_item("value")?.extract()?)?;
    }
    if !direct {return Ok(true);}
    if text.len()?>1200 || original.contains('\n') || !re.once(original)? || re.search(CONDITIONAL,&original.replace(url," "))? {
        return Ok(false);
    }
    if group { return re.group(&body,&edit.get_item("steps")?,true); }
    let mut rest=body;
    for (key,flags) in [("field",2),("value",0)] {
        let word=re.escape(edit.get_item(key)?.extract()?)?;
        rest=re.remove(&rest,&format!(r"(?<!\w){word}(?!\w)"),flags,false)?;
    }
    re.command(&rest)
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(site_risky_target,m)?)?;
    m.add_function(wrap_pyfunction!(site_mentions_url,m)?)?;
    m.add_function(wrap_pyfunction!(site_revocation,m)?)?;
    m.add_function(wrap_pyfunction!(site_action,m)?)
}
