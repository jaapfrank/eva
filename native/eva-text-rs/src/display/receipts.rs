//! Link a private delivery to the original camera frame. Lookups never mutate the ring.
use super::*;
fn numeric(id: &str, limit: usize) -> bool {
    !id.is_empty() && id.len() <= limit && !id.starts_with('0') && id.bytes().all(|c| c.is_ascii_digit())
}

#[pyfunction]
fn camera_resident(status: &Map, chat: &str) -> PyResult<Option<String>> {
    let mut result = None;
    for member in rows(status, "members")? {
        let user = get(&member, "telegram_user_id")?;
        if !user.is_exact_instance_of::<PyInt>()
            || user.str()?.to_str()? != chat
            || !get(&member, "status")?.eq("active")?
        {
            continue;
        }
        if result.is_some() || !matches!(text(&member, "role", "")?.as_str(), "gezinshoofd" | "gezin") {
            return Ok(None);
        }
        let Ok(id) = get(&member, "member_id")?.extract::<String>() else { return Ok(None) };
        if id.trim().is_empty() {
            return Ok(None);
        }
        result = Some(id)
    }
    Ok(result)
}
#[pyfunction]
fn camera_receipts<'p>(raw: &Obj<'p>, now: i64, ttl: i64, limit: usize) -> PyResult<Vec<Map<'p>>> {
    let invalid = || val("invalid receipt register");
    let list = raw.cast::<PyList>().map_err(|_| invalid())?;
    if list.len() > limit {
        return Err(invalid());
    }
    let mut out = vec![];
    for item in list.iter() {
        let Ok(d) = item.cast_into::<PyDict>() else { continue };
        let stamp = get(&d, "sent")?;
        if stamp.is_exact_instance_of::<PyInt>()
            && stamp.extract::<i64>().is_ok_and(|s| (0..=ttl).contains(&now.saturating_sub(s)))
        {
            out.push(d)
        }
    }
    Ok(out)
}

#[pyfunction]
fn camera_receipt_image(
    index: &Map,
    row: &Map,
    now: i64,
    limit: usize,
    ttl: i64,
) -> PyResult<Option<(String, String)>> {
    let hash = get(row, "sha256")?.extract::<String>()?;
    if !super::evidence::digest(&hash) || !get(index, "contract")?.eq("EvaCameraSnapshotBuffer/v1")? {
        return Ok(None);
    }
    let snap = format!("snap_{}", &hash[..24]);
    let sent = get(row, "sent")?.extract::<i64>()?;
    for raw in index.as_any().get_item("items")?.try_iter()?.take(limit) {
        let item = raw?.cast_into::<PyDict>()?;
        if !get(&item, "snapshot_id")?.eq(&snap)? || !get(&item, "image_sha256")?.eq(&hash)? {
            continue;
        }
        let at = index
            .py()
            .import("datetime")?
            .getattr("datetime")?
            .call_method1("fromisoformat", (get(&item, "captured_at")?,))?;
        if at.getattr("tzinfo")?.is_none() {
            return Ok(None);
        }
        let stamp = at.call_method0("timestamp")?.extract::<f64>()? as i64;
        if !(0..=ttl).contains(&now.saturating_sub(stamp))
            || !(-30..=300).contains(&sent.saturating_sub(stamp))
        {
            return Ok(None);
        }
        let filename = get(&item, "filename")?.extract::<String>()?;
        if !matches!(filename.strip_prefix(&snap), Some(".jpg" | ".png" | ".webp")) {
            return Ok(None);
        }
        return Ok(Some((snap, filename)));
    }
    Ok(None)
}
fn file<'p>(data: &Map<'p>) -> PyResult<Obj<'p>> {
    let invalid = || val("missing Telegram photo identity");
    let photos = get(data, "photo")?.cast_into::<PyList>().map_err(|_| invalid())?;
    let Some(last) = photos.len().checked_sub(1) else { return Err(invalid()) };
    let id = photos.get_item(last)?.get_item("file_unique_id")?;
    if !id.is_instance_of::<PyString>() || !(1..=256).contains(&id.len()?) {
        return Err(invalid());
    }
    Ok(id)
}
#[pyfunction]
fn camera_delivery<'p>(
    receipt: &Map<'p>,
    member: &str,
    chat: &str,
    bot: &str,
    now: i64,
    hash: &Obj<'p>,
) -> PyResult<Option<Map<'p>>> {
    let date = get(receipt, "date")?;
    let number = get(receipt, "message_id")?;
    let channel = get(receipt, "chat")?.cast_into::<PyDict>()?;
    let sender = get(receipt, "from")?.cast_into::<PyDict>()?;
    let user = get(&channel, "id")?;
    let author = get(&sender, "id")?;
    if !numeric(chat, 16)
        || !number.is_exact_instance_of::<PyInt>()
        || !numeric(number.str()?.to_str()?, 19)
        || !date.is_exact_instance_of::<PyInt>()
        || !(0..=300).contains(&now.saturating_sub(date.extract()?))
        || !get(&channel, "type")?.eq("private")?
        || !user.is_exact_instance_of::<PyInt>()
        || user.str()?.to_str()? != chat
        || !get(&sender, "is_bot")?.is(PyBool::new(receipt.py(), true))
        || !author.is_exact_instance_of::<PyInt>()
        || author.str()?.to_str()? != bot
    {
        return Ok(None);
    }
    let reference = format!("telegram:{chat}:{number}");
    Ok(Some(kw!(
        receipt.py(),
        r#ref = hash.call1((reference,))?,
        recipient = hash.call1((chat, member))?,
        sent = date,
        file = hash.call1((bot, file(receipt)?))?
    )))
}
#[pyfunction]
fn camera_reference(source: &Map, bot: &str, hash: &Obj) -> PyResult<String> {
    let reference = format!(
        "telegram:{}:{}",
        source.as_any().get_item("chat")?.get_item("id")?,
        source.as_any().get_item("message_id")?
    );
    let digest = hash.call1((bot, file(source)?))?;
    Ok(format!("Camerafoto van Eva (referentie {})", hash.call1((reference, digest))?))
}

#[pyfunction]
fn camera_link<'p>(
    list: &Bound<'p, PyList>,
    reference: &str,
    recipient: &str,
    adjacent: bool,
) -> PyResult<Option<Map<'p>>> {
    let mut matched = None;
    let (key, needle) = if adjacent { ("recipient", recipient) } else { ("ref", reference) };
    for item in list.iter() {
        if item.get_item(key)?.eq(needle)? {
            if matched.is_some() {
                return Ok(None);
            }
            matched = Some(item.cast_into::<PyDict>()?);
        }
    }
    if let Some(row) = &matched {
        if !get(row, "ref")?.eq(reference)? || !get(row, "recipient")?.eq(recipient)? {
            return Ok(None);
        }
    }
    Ok(matched)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(camera_resident, m)?)?;
    m.add_function(wrap_pyfunction!(camera_receipts, m)?)?;
    m.add_function(wrap_pyfunction!(camera_receipt_image, m)?)?;
    m.add_function(wrap_pyfunction!(camera_delivery, m)?)?;
    m.add_function(wrap_pyfunction!(camera_reference, m)?)?;
    m.add_function(wrap_pyfunction!(camera_link, m)?)
}
