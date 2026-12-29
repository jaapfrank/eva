//! A delivery address alone never proves ownership or transfers a chat grant.
use super::*;

pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    expose!(m, directory_owner, directory_bindings, directory_invite, directory_secret);
    Ok(())
}

#[pyfunction]
fn directory_invite(py:Python<'_>, text:Option<&str>) -> PyResult<Option<String>> {
    let Some(s)=text else {return Ok(None);};
    let m=py.import("re")?.call_method1("fullmatch",(r"(?:/start(?:@[A-Za-z0-9_]+)?\s+)?(inv_[A-Za-z0-9_-]{42,46})",s.trim()))?;
    if m.is_none() { Ok(None) } else { m.get_item(1)?.extract() }
}

#[pyfunction]
fn directory_secret(py:Python<'_>, text:Option<&str>) -> PyResult<bool> {
    let Some(s)=text else {return Ok(false);};
    py.import("re")?.call_method1("match",(r"(?i)^/(?:kluis|wachtwoord)(?:@[A-Za-z0-9_]+)?(?:\s+|$)",s.trim()))?.is_truthy()
}

fn telegram_id(value:&Obj<'_>) -> Option<i64> {
    if !value.is_exact_instance_of::<PyInt>() {return None;}
    value.extract::<i64>().ok().filter(|n| *n>0)
}

#[pyfunction]
fn directory_owner(rows:&Obj<'_>, owner:&str, grant:&str) -> PyResult<Option<i64>> {
    let mut matched=None;
    for row in rows.try_iter()? {
        let row=row?;
        let Some(id)=telegram_id(&row.getattr("telegram_user_id")?) else {continue;};
        let binding=row.getattr("principal_binding_id")?;
        if row.getattr("principal_id")?.eq(owner)? && row.getattr("allowed_chat_ids")?.contains(id.to_string())?
            && (grant.is_empty() || binding.is_none() || binding.eq(grant)?) {
            if matched.is_some() {return Ok(None);}
            matched=Some(id);
        }
    }
    Ok(matched)
}

#[pyfunction]
fn directory_bindings<'p>(members:&Obj<'p>, existing:&Obj<'p>, owner:&str, grant:&str) -> PyResult<Vec<Obj<'p>>> {
    let mut previous=BTreeMap::new();
    for row in existing.try_iter()? {
        let row=row?;
        if row.is_instance_of::<PyDict>() {
            if let Some(id)=telegram_id(&get(&row,"telegram_user_id")?) { previous.insert(id,row); }
        }
    }
    let mut rows=Vec::new();
    let mut seen=BTreeSet::new();
    for member in members.try_iter()? {
        let m=member?;
        let Some(id)=telegram_id(&get(&m,"telegram_user_id")?) else {continue;};
        if !get(&m,"status")?.eq("active")? || !seen.insert(id) {continue;}
        let head=get(&m,"role")?.eq("gezinshoofd")?;
        let mut pid=get(&m,"principal_id")?.str()?.to_string();
        let mut bid=get(&m,"principal_binding_id")?.str()?.to_string();
        if head && !owner.is_empty() {pid=owner.to_string();}
        if head && !grant.is_empty() {bid=grant.to_string();}
        let mut chats=BTreeSet::from([id.to_string()]);
        if let Some(old)=previous.get(&id) {
            let principal=get(old,"principal_id")?;
            let binding=get(old,"principal_binding_id")?;
            if head && owner.is_empty() && principal.is_truthy()? {pid=principal.str()?.to_string();}
            if principal.eq(&pid)? {
                if head && grant.is_empty() && binding.is_truthy()? {bid=binding.str()?.to_string();}
                if binding.is_none() || binding.eq(&bid)? {
                    let allowed=get(old,"allowed_chat_ids")?;
                    if allowed.is_truthy()? {
                        for chat in allowed.try_iter()? {chats.insert(chat?.str()?.to_string());}
                    }
                }
            }
        }
        let row=dict(members.py());
        row.set_item("telegram_user_id",id)?;
        row.set_item("principal_id",pid)?;
        row.set_item("principal_binding_id",bid)?;
        row.set_item("allowed_chat_ids",chats.into_iter().collect::<Vec<_>>())?;
        rows.push(row.into_any());
    }
    Ok(rows)
}
