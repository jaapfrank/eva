//! Bound outbound delivery to the configured mailbox and authorized destination.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        owner_mail_config,
        owner_mail_requested,
        owner_mail_compose,
        owner_mail_ready,
        owner_mail_claim,
        fanout_endpoints,
        fanout_evidence,
        fanout_reserve,
        agentmail_probe_origin,
        agentmail_probe_reply
    );
    Ok(())
}

#[pyfunction]
fn owner_mail_config<'p>(
    api: &Obj<'p>,
    service: &Obj<'p>,
    settings: &Obj<'p>,
    data: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !dictionary(data) {
        return Ok(None);
    }
    let enabled = get(data, "enabled")?;
    if !enabled.is_instance_of::<PyBool>() || !enabled.is_truthy()? {
        return Ok(None);
    }
    let mandate = api.get_item("UUID")?.call1((get(data, "mandate_id")?.str()?,))?.str()?;
    let recipient = get(data, "recipient")?;
    let sender = settings.getattr("inbox_id")?;
    if !string(&recipient) || recipient.call_method0("casefold")?.eq(sender.call_method0("casefold")?)? {
        return Ok(None);
    }
    let scope = service.getattr("store")?.getattr("scope")?;
    let expected = record!(data.py(),"contract"=>"OwnerResultMail/v1","enabled"=>true,"mandate_id"=>&mandate,
        "principal_id"=>settings.getattr("principal_id")?,"principal_binding_id"=>service.getattr("principal_binding_id")?.str()?,
        "sender"=>&sender,"recipient"=>&recipient);
    for key in ["tenant_id", "installation_id"] {
        let id = settings.getattr(key)?;
        if !id.eq(scope.getattr(key)?.str()?)? {
            return Ok(None);
        }
        expected.set_item(key, id)?;
    }
    if !data.eq(expected)? {
        return Ok(None);
    }
    api.get_item("OutboundEmail")?.call1((&recipient, "Eva", "Resultaat"))?;
    let config = api.get_item("AgentMailConfig")?.call1((sender, settings.getattr("credential")?))?;
    Ok(Some(api.get_item("OwnerMailbox")?.call1((config, recipient, mandate))?))
}

#[pyfunction]
fn owner_mail_requested(api: &Obj<'_>, turn: &Obj<'_>, task: &Obj<'_>) -> PyResult<bool> {
    let audience = turn.getattr("audience")?;
    let conversation = turn.getattr("conversation_id")?;
    let channel = conversation.extract::<&str>()?;
    if !audience.getattr("kind")?.eq("private_person")?
        || !audience.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?
        || !(channel.starts_with("dashboard:")
            || channel.starts_with("voice:")
            || api.get_item("_TELEGRAM")?.call_method1("fullmatch", (conversation,))?.is_truthy()?)
    {
        return Ok(false);
    }
    if !api.get_item("_MAIL_TASK")?.call_method1("search", (task.call_method0("casefold")?,))?.is_truthy()? {
        return Ok(false);
    }
    let words = api
        .get_item("current_utterance")?
        .call1((turn.getattr("text")?,))?
        .call_method0("casefold")?
        .call_method0("split")?;
    let normalized = PyString::new(api.py(), " ").call_method1("join", (words,))?;
    let text = api.get_item("_APOSTROPHE")?.call_method1("sub", ("", normalized))?;
    Ok(!api.get_item("_UNSAFE")?.call_method1("search", (&text,))?.is_truthy()?
        && api.get_item("_REQUEST")?.call_method1("search", (text,))?.is_truthy()?)
}

#[pyfunction]
fn owner_mail_compose<'p>(
    api: &Obj<'p>,
    mailbox: &Obj<'p>,
    output: &Obj<'p>,
    attachment: bool,
) -> PyResult<Obj<'p>> {
    if !nonempty(output)? {
        return Err(bad("Missing task result"));
    }
    let to = mailbox.getattr("recipient")?;
    let subject = "Eva – het resultaat van je opdracht";
    let class = api.get_item("OutboundEmail")?;
    if !attachment && output.extract::<&str>()?.len() <= 16_000 {
        return class.call1((to, subject, output));
    }
    let file = api.get_item("OutboundAttachment")?.call1((
        "resultaat.txt",
        "text/plain",
        output.call_method0("encode")?,
    ))?;
    class.call1((to, subject, "Je volledige resultaat staat in de bijlage.", api.py().None(), (file,)))
}

#[pyfunction]
fn owner_mail_ready(api: &Obj<'_>, service: &Obj<'_>, row: &Obj<'_>, work: &Obj<'_>) -> PyResult<bool> {
    let spec = work.getattr("spec")?;
    Ok(spec.get_type().is(&api.get_item("DelegatedDigitalWorkSpec")?)
        && spec.getattr("audience")?.eq("private")?
        && spec.getattr("owner_principal_id")?.eq(service.getattr("owner_principal_id")?.str()?)?
        && spec.getattr("principal_binding_id")?.eq(service.getattr("principal_binding_id")?.str()?)?
        && matches!(work.getattr("state")?.extract::<&str>(), Ok("succeeded" | "verified"))
        && !work.getattr("result")?.is_none()
        && work.getattr("stop_requested_at")?.is_none()
        && work.getattr("retention_until")?.gt(service.call_method0("now")?)?
        && row.getattr("thread_id")?.eq(api.get_item("_thread")?.call1((spec,))?)?)
}

#[pyfunction]
fn owner_mail_claim(claim: &Obj<'_>, row: &Obj<'_>, now: &Obj<'_>) -> PyResult<&'static str> {
    if !claim.getattr("phase")?.eq("owner_mail_submitting")? {
        return Ok("lost");
    }
    if !claim.getattr("operation_id")?.eq(row.getattr("operation_id")?)?
        || !claim.getattr("revision")?.eq(row.getattr("revision")?.add(1)?)?
        || claim.getattr("deadline")?.le(now)?
    {
        return Ok("uncertain");
    }
    Ok("current")
}

#[pyfunction]
fn fanout_endpoints<'p>(
    entries: &Bound<'p, PyDict>,
    allow_http: bool,
    split: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    if !(1..=8).contains(&entries.len()) {
        return Err(bad("fan-out endpoint count is outside 1..8"));
    }
    let out = PyDict::new(entries.py());
    for (recipient, url) in entries.iter() {
        let parsed = split.call1((&url,))?;
        let scheme = parsed.getattr("scheme")?;
        if !nonempty(&recipient)?
            || recipient.len()? > 160
            || !parsed.getattr("netloc")?.is_truthy()?
            || parsed.getattr("query")?.is_truthy()?
            || parsed.getattr("fragment")?.is_truthy()?
            || !(scheme.eq("https")? || (allow_http && scheme.eq("http")?))
        {
            return Err(bad("fan-out endpoint configuration is invalid"));
        }
        out.set_item(recipient, url.call_method1("rstrip", ("/",))?)?;
    }
    Ok(out)
}

#[pyfunction]
fn fanout_evidence<'p>(
    api: &Obj<'p>,
    raw: &Obj<'p>,
    recipient: &str,
    key: &str,
    hash: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let receipt = api.get_item("FanoutRecipientReceipt")?.call_method1("from_payload", (raw,))?;
    if !receipt.getattr("recipient")?.eq(recipient)?
        || !receipt.getattr("idempotency_key")?.eq(key)?
        || (!hash.is_none() && !receipt.getattr("message_sha256")?.eq(hash)?)
    {
        let detail = if hash.is_none() {
            "fan-out sink readback scope differs"
        } else {
            "fan-out sink response differs"
        };
        return Err(PyErr::from_value(api.get_item("FanoutDeliveryError")?.call1((detail,))?));
    }
    Ok(receipt)
}

#[pyfunction]
fn fanout_reserve<'p>(store: &Obj<'p>, request: &Obj<'p>, recipient: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    // One fresh history suffices for PostgreSQL, including a racing receipt.
    // Other stores may still need a separate lookup before preparation.
    if !store
        .getattr("__class__")?
        .getattr("__dict__")?
        .call_method1("get", ("prepare_checks_receipt",))?
        .is_truthy()?
        && !store.call_method1("result_for", (request, recipient))?.is_none()
    {
        return Ok(None);
    }
    if store.call_method1("prepare", (request, recipient))?.eq("already_recorded")? {
        return Ok(None);
    }
    Ok(Some(request.call_method1("idempotency_key", (recipient,))?))
}

#[pyfunction]
fn agentmail_probe_origin(inbox: &str, parsed: &Obj<'_>, test: bool, ip: &Obj<'_>) -> PyResult<()> {
    if !inbox::identifier(inbox) {
        return Err(bad("AgentMail verification inbox ID is invalid"));
    }
    let host = parsed.getattr("hostname")?;
    if host.is_none()
        || !parsed.getattr("username")?.is_none()
        || !parsed.getattr("password")?.is_none()
        || parsed.getattr("query")?.is_truthy()?
        || parsed.getattr("fragment")?.is_truthy()?
        || !matches!(parsed.getattr("path")?.extract::<&str>(), Ok("/v0" | "/v0/"))
    {
        return Err(bad("AgentMail verification origin is invalid"));
    }
    let scheme = parsed.getattr("scheme")?;
    if scheme.eq("https")? {
        let port = parsed.getattr("port")?;
        if !host.call_method0("casefold")?.eq("api.agentmail.to")? || !(port.is_none() || port.eq(443)?) {
            return Err(bad("AgentMail verification origin is not official"));
        }
    } else if scheme.eq("http")? && test {
        let invalid = || bad("AgentMail test verification origin must be loopback");
        if !ip.call1((host,)).map_err(|_| invalid())?.getattr("is_loopback")?.is_truthy()? {
            return Err(invalid());
        }
    } else {
        return Err(bad("AgentMail verification origin must use HTTPS"));
    }
    Ok(())
}
#[pyfunction]
fn agentmail_probe_reply(data: &Obj<'_>, inbox: &str) -> PyResult<bool> {
    if !dictionary(data) || !get(data, "inbox_id")?.eq(inbox)? {
        return Ok(false);
    }
    let email = get(data, "email")?;
    let pod = get(data, "pod_id")?;
    Ok(string(&email)
        && (3..=320).contains(&email.len()?)
        && email.contains("@")?
        && string(&pod)
        && (1..=240).contains(&pod.len()?))
}
