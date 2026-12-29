//! Public HTTPS resources, redacted readback and the parent confirmation channel.
use super::Obj;
use pyo3::{prelude::*, types::{PyString,PyBytes,PyList,PyInt}, exceptions::{PyValueError,PyKeyError}};
use regex::Regex;
use std::sync::LazyLock;

fn invalid() -> PyErr { PyValueError::new_err("Toegang tot de gevraagde webpagina kon niet worden bevestigd.") }
fn check(ok:bool)->PyResult<()> { if ok { Ok(()) } else { Err(invalid()) } }

#[pyfunction]
fn site_host(host:&Obj<'_>)->PyResult<()> {
    let host=host.extract::<&str>().map_err(|_|invalid())?;
    check(host.len()<=253 && host.contains('.'))?;
    for label in host.split('.') {
        check((1..=63).contains(&label.len()) && !label.starts_with('-') && !label.ends_with('-')
            && label.bytes().all(|c|c.is_ascii_lowercase() || c.is_ascii_digit() || c==b'-'))?;
    }
    let suffix=host.rsplit('.').next().unwrap_or_default();
    check((suffix.len()>=2 && suffix.bytes().all(|c|c.is_ascii_lowercase()) || suffix.starts_with("xn--"))
         && !matches!(suffix,"localhost"|"local"|"internal"|"lan"|"home"|"arpa"|"onion"|"intranet"))
}

#[pyfunction]
fn site_https<'p>(url:&Obj<'p>,stable:bool)->PyResult<Obj<'p>> {
    let s=url.extract::<&str>().map_err(|_|invalid())?;
    check(s.starts_with("https://") && !s.bytes().any(|b|b<=32 || b==127 || b==b'\\'))?;
    let parsed=url.py().import("urllib.parse")?.call_method1("urlsplit",(url,))?;
    let host=parsed.getattr("hostname")?;
    site_host(&host)?;
    let host=host.extract::<&str>()?;
    let netloc=parsed.getattr("netloc")?;
    check(netloc.eq(host)? || netloc.eq(format!("{host}:443"))?)?;
    if stable {
        static AUTH: LazyLock<Regex> = LazyLock::new(|| Regex::new(
            r"(?i)/(sign[-_]?in|log[-_]?in|inloggen|aanmelden|sign[-_]?out|log[-_]?out|oauth2?|auth|authorize|callback|access[-_]?token|reset[-_]?password)([/._-]|$)|[a-zA-Z0-9_~-]{64,}").unwrap());
        let path=parsed.getattr("path")?;
        let path=path.extract::<&str>()?;
        check(s.len()<=260 && !s.contains(['?','#']) && !path.contains("//")
            && path.bytes().all(|b|b.is_ascii_alphanumeric() || b"/_.~-".contains(&b))
            && !path.split('/').any(|p|matches!(p,"."|"..")) && !AUTH.is_match(path))?;
    }
    Ok(parsed)
}

#[pyfunction]
fn site_clean(value:&Obj<'_>)->PyResult<String>{
    // Use the host's Unicode rules for printable characters and case-insensitive redaction.
    let sensitive=value.py().import("re")?.call_method1("compile",(
        r"(?i)password|wachtwoord|verificatiecode|passcode|secret|bearer|token|client.id|api.key|sessiecode|cookie|oauth|authorization|access.key|[a-z0-9_=-]{30,}|[a-z][a-z0-9.+-]*://|[?&#][a-z0-9_-]+=",))?;
    let mut text=String::new();
    for line in value.call_method0("splitlines")?.try_iter()? {
        let line=line?;
        if sensitive.call_method1("search",(&line,))?.is_truthy()? {continue;}
        let mut separate=false;
        let mut first=true;
        for c in line.extract::<&str>()?.chars(){
            if c==' ' || c.is_ascii_control() || (!c.is_ascii() && !PyString::new(value.py(),&c.to_string()).call_method0("isprintable")?.is_truthy()?) {
                separate=true;
                continue;
            }
            if !text.is_empty() && (first || separate) {text.push(if first {'\n'}else{' '});}
            text.push(c);
            first=false;
            separate=false;
            if text.len()>=6000 { break; }
        }
        if text.len()>=6000 {break;}
    }
    text.truncate(text.floor_char_boundary(6000));
    check(!text.trim_end().is_empty())?;
    Ok(text.trim_end().to_owned())
}

#[pyfunction]
fn site_oauth(request:&Obj<'_>)->PyResult<bool>{
    let mut cursor=request.clone();
    for _ in 0..12 {
        if !cursor.is_truthy()? {return Ok(false);}
        let prior=cursor.getattr("redirected_from")?;
        if !prior.is_truthy()? {return Ok(false);}
        let query=site_https(&cursor.getattr("url")?,false)?.getattr("query")?;
        let query=query.extract::<&str>()?;
        if ["client_id=","response_type=","redirect_uri="].iter().all(|key|query.split('&').any(|p|p.starts_with(key))){
            return Ok(true);
        }
        cursor=prior;
    }
    Ok(false)
}

#[pyfunction]
fn site_permit<'p>(mode:&str,digest:&Obj<'p>)->PyResult<Bound<'p,PyBytes>>{
    let mut message=Vec::new();
    if mode=="verified" {
        check(digest.is_instance_of::<PyList>() && (1..=8).contains(&digest.len()?))?;
        let mut mask=0u8;
        for idx in digest.try_iter()?{
            let idx=idx?;
            check(idx.is_exact_instance_of::<PyInt>())?;
            let n=idx.extract::<u8>().map_err(|_|invalid())?;
            check(n<8 && mask & (1<<n)==0)?;
            mask|=1<<n;
        }
        message.extend([b'V',mask]);
    } else {
        check(digest.is_instance_of::<PyString>())?;
        message.push(match mode{"once"=>b'?',"remember"=>b'S',"reuse"=>b'R',_=>return Err(PyKeyError::new_err(mode.to_owned()))});
        message.extend_from_slice(digest.call_method1("encode",("ascii",))?.cast::<PyBytes>()?.as_bytes());
    }
    Ok(PyBytes::new(digest.py(),&message))
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(site_host,m)?)?;
    m.add_function(wrap_pyfunction!(site_https,m)?)?;
    m.add_function(wrap_pyfunction!(site_clean,m)?)?;
    m.add_function(wrap_pyfunction!(site_oauth,m)?)?;
    m.add_function(wrap_pyfunction!(site_permit,m)?)
}
