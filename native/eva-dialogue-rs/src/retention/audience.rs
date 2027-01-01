//! Closed audience contracts. A chat identifier is never evidence of consent.
use super::*;
const API: &str = "eva.application.memory_audience";
const BASE: [&str; 3] = ["audience_id", "kind", "principal_id"];

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_consent, m)?)?;
    m.add_function(wrap_pyfunction!(retention_audience, m)?)?;
    m.add_function(wrap_pyfunction!(retention_audience_wire, m)?)?;
    m.add_function(wrap_pyfunction!(retention_audience_parse, m)?)?;
    m.add_function(wrap_pyfunction!(retention_chat, m)?)?;
    m.add_function(wrap_pyfunction!(retention_admit, m)?)
}

fn id(value: &str, limit: usize, colon: bool) -> bool {
    (1..=limit).contains(&value.len())
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value.bytes().all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c) || (colon && c == b':'))
}
fn operation(value: &str, prefix: &str) -> bool {
    value.strip_prefix(prefix).is_some_and(|s| {
        (1..=200).contains(&s.len()) && s.bytes().all(|c| c.is_ascii_alphanumeric() || b"._:-".contains(&c))
    })
}
fn group(chat: &str) -> bool {
    chat.strip_prefix('-')
        .is_some_and(|s| (1..=31).contains(&s.len()) && s.bytes().all(|c| c.is_ascii_digit()))
}
fn private(chat: &str) -> bool {
    (1..=32).contains(&chat.len()) && !chat.starts_with('0') && chat.bytes().all(|c| c.is_ascii_digit())
}

#[pyfunction]
fn retention_consent(reference: &Obj<'_>, household: bool) -> PyResult<()> {
    let principal = reference.getattr("principal_id")?;
    let op = reference.getattr("operation_id")?;
    if household {
        return valid(
            principal.extract::<&str>().is_ok_and(|s| id(s, 160, true))
                && reference.getattr("household_id")?.extract::<&str>().is_ok_and(|s| id(s, 80, false))
                && op.extract::<&str>().is_ok_and(|s| operation(s, "household-consent:")),
            "household consent reference is invalid",
        );
    }
    valid(
        id(principal.extract::<&str>()?, 160, true),
        "Telegram group consent reference principal is invalid",
    )?;
    valid(
        group(reference.getattr("group_chat_id")?.extract::<&str>()?),
        "Telegram group consent reference group is invalid",
    )?;
    valid(
        operation(op.extract::<&str>()?, "telegram-group-consent:"),
        "Telegram group consent reference operation is invalid",
    )
}

#[pyfunction]
fn retention_audience(a: &Obj<'_>) -> PyResult<()> {
    let principal = a.getattr("principal_id")?;
    valid(id(principal.extract::<&str>()?, 160, true), "memory audience principal is invalid")?;
    let kind = a.getattr("kind")?;
    let audience = a.getattr("audience_id")?;
    let household = a.getattr("household_id")?;
    let mandate = a.getattr("household_consent_ref")?;
    let chat = a.getattr("group_chat_id")?;
    let consent = a.getattr("consent_ref")?;
    if kind.eq("household")? {
        return valid(
            mandate.is_instance(&a.py().import(API)?.getattr("HouseholdConsentReference")?)?
                && mandate.getattr("principal_id")?.eq(principal)?
                && mandate.getattr("household_id")?.eq(&household)?
                && audience.eq(format!("household:{household}"))?
                && chat.is_none()
                && consent.is_none(),
            "household memory audience is invalid",
        );
    }
    valid(household.is_none() && mandate.is_none(), "non-household memory has household authority")?;
    if kind.eq("private_person")? {
        return valid(
            audience.eq(format!("person:{principal}"))? && chat.is_none() && consent.is_none(),
            "private memory audience is invalid",
        );
    }
    valid(kind.eq("telegram_group")?, "memory audience kind is invalid")?;
    valid(
        !chat.is_none()
            && group(chat.extract::<&str>()?)
            && audience.eq(format!("telegram-group:{chat}"))?
            && !consent.is_none()
            && consent.getattr("principal_id")?.eq(principal)?
            && consent.getattr("group_chat_id")?.eq(chat)?,
        "Telegram group memory audience is invalid",
    )
}

#[pyfunction]
pub(crate) fn retention_audience_wire<'p>(a: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let data = PyDict::new(a.py());
    for key in BASE {
        data.set_item(key, a.getattr(key)?)?;
    }
    let kind = a.getattr("kind")?;
    let (field, reference) = if kind.eq("telegram_group")? {
        ("group_chat_id", "consent_ref")
    } else if kind.eq("household")? {
        ("household_id", "household_consent_ref")
    } else {
        return Ok(data);
    };
    let consent = a.getattr(reference)?;
    data.set_item(field, a.getattr(field)?)?;
    for key in [field, "principal_id", "operation_id"] {
        data.set_item(format!("consent_{key}"), consent.getattr(key)?)?;
    }
    Ok(data)
}

#[pyfunction]
pub(super) fn retention_audience_parse<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = value.py();
    valid(
        value.cast::<PyDict>().is_ok_and(|d| {
            d.iter().all(|(k, v)| k.is_instance_of::<PyString>() && v.is_instance_of::<PyString>())
        }),
        "memory audience payload is invalid",
    )?;
    let err = "memory audience payload is incomplete";
    let args = PyDict::new(py);
    for key in BASE {
        valid(value.contains(key)?, err)?;
        args.set_item(key, value.get_item(key)?)?;
    }
    let api = py.import(API)?;
    if value.len()? != BASE.len() {
        let (field, reference, model) = if value.contains("household_id")? {
            ("household_id", "household_consent_ref", "HouseholdConsentReference")
        } else {
            ("group_chat_id", "consent_ref", "TelegramGroupConsentReference")
        };
        let consent_field = format!("consent_{field}");
        valid(
            value.len()? == 7
                && value.contains(field)?
                && value.contains(&consent_field)?
                && value.contains("consent_principal_id")?
                && value.contains("consent_operation_id")?,
            err,
        )?;
        args.set_item(field, value.get_item(field)?)?;
        args.set_item(
            reference,
            api.call_method1(
                model,
                (
                    value.get_item("consent_principal_id")?,
                    value.get_item(consent_field)?,
                    value.get_item("consent_operation_id")?,
                ),
            )?,
        )?;
    }
    api.getattr("MemoryAudience")?.call((), Some(&args))
}

#[pyfunction]
fn retention_chat(audience: &Obj<'_>, chat: &Obj<'_>) -> PyResult<()> {
    let kind = audience.getattr("kind")?;
    if kind.eq("private_person")? {
        return valid(private(chat.extract::<&str>()?), "private Telegram memory admission is invalid");
    }
    valid(
        kind.eq("telegram_group")? && chat.eq(audience.getattr("group_chat_id")?)?,
        "Telegram group memory audience differs from chat",
    )
}

#[pyfunction]
fn retention_admit<'p>(
    py: Python<'p>,
    principal: &Obj<'p>,
    chat: &Obj<'p>,
    permitted: &Obj<'p>,
    consent: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    valid(permitted.is_instance_of::<PyBool>(), "Telegram group memory consent flag is invalid")?;
    let api = py.import(API)?;
    let args = PyDict::new(py);
    args.set_item("principal_id", principal)?;
    let name = chat.extract::<&str>()?;
    let method = if private(name) {
        valid(
            !permitted.is_truthy()? && consent.is_none(),
            "private Telegram memory must not carry group consent",
        )?;
        "private_person"
    } else {
        valid(group(name), "Telegram memory chat is invalid")?;
        valid(permitted.is_truthy()? && !consent.is_none(), "Telegram group memory requires active consent")?;
        args.set_item("group_chat_id", chat)?;
        args.set_item("consent_ref", consent)?;
        "telegram_group"
    };
    let audience = api.getattr("MemoryAudience")?.call_method(method, (), Some(&args))?;
    api.call_method1("TelegramMemoryAdmission", (audience, chat))
}
