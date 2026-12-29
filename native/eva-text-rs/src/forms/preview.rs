//! All visible labels, including route titles chosen by a remote page, must
//! remain text in the local confirmation tab.
use super::{form_targets,require,Obj};
use pyo3::prelude::*;

fn escape(s:&str)->String{
    let mut html=String::with_capacity(s.len());
    for c in s.chars(){
        match c{
            '&'=>html.push_str("&amp;"), '<'=>html.push_str("&lt;"), '>'=>html.push_str("&gt;"),
            '"'=>html.push_str("&quot;"), '\''=>html.push_str("&#x27;"), _=>html.push(c)
        }
    }
    html
}

fn cell(title:&str,value:&str)->String{
    format!("<div><dt>{}</dt><dd><bdi>{}</bdi></dd></div>",escape(title),escape(value))
}

#[pyfunction]
fn form_preview(url:&str,plan:&Obj<'_>,steps:&Obj<'_>,group:bool)->PyResult<(String,String,String)>{
    let targets=form_targets(plan)?;
    let shape=plan.get_item("shape")?;
    let previous=plan.get_item("old")?;
    let count=steps.len()?;
    require(count==targets.len() && count==if group {previous.len()?}else{1})?;
    let mut details=cell("Pagina",url);
    details+=&cell("Opslaan bij",shape.get_item("action")?.extract()?);
    let route=shape.call_method1("get",("route",))?;
    if route.is_truthy()?{
        for (i,pair) in route.try_iter()?.enumerate(){
            let pair=pair?;
            let title=if i==0 {"Startpagina voor deze toestemming".to_owned()}
                else {format!("Via {}",pair.get_item(0)?.extract::<&str>()?)};
            details+=&cell(&title,pair.get_item(1)?.extract()?);
        }
    }
    let stages=shape.call_method1("get",("submissions",))?;
    let mut rows=String::new();
    if stages.is_truthy()?{
        require((2..=count).contains(&stages.len()?))?;
        for stage in stages.try_iter()?{
            let stage=stage?;
            let labels=stage.get_item("labels")?.extract::<Vec<String>>()?.join(", ");
            rows+=&format!("<li><bdi>{}</bdi><br><bdi>{}</bdi></li>",escape(&labels),escape(stage.get_item("action")?.extract()?));
        }
    }
    let mut changes=String::new();
    for (i,step) in steps.try_iter()?.enumerate(){
        let step=step?;
        let old=if group {previous.get_item(i)?} else {previous.clone()};
        let field=targets.as_any().get_item(super::fold(&step.get_item("field")?)?)?;
        changes+="<dl class=\"field\">";
        changes+=&cell("Veld",field.get_item("label")?.extract()?);
        changes+=&cell("Huidige waarde",if old.is_truthy()?{old.extract()?}else{"(leeg)"});
        changes+=&cell("Nieuwe waarde",step.get_item("value")?.extract()?);
        changes+="</dl>";
    }
    Ok((details,changes,rows))
}

#[pyfunction]
fn site_receipt(proof:&str,changed:bool,delivered:&Obj<'_>)->PyResult<String>{
    let message=if !changed {"Stond al goed bij controle."}
        else if delivered.is_exact_instance_of::<pyo3::types::PyBool>() && !delivered.is_truthy()? {"Waarde teruggelezen na verbindingsverlies."}
        else {"Opgeslagen en opnieuw gecontroleerd."};
    Ok(format!("{message} {proof}"))
}

#[pyfunction]
fn site_delivery(status:i64,scripted:bool)->Option<bool>{
    match status {200..=299=>Some(true),302|303 if !scripted=>Some(true),500..=599=>Some(false),_=>None}
}

pub(super) fn register(m:&Bound<'_,PyModule>)->PyResult<()>{
    m.add_function(wrap_pyfunction!(form_preview,m)?)?;
    m.add_function(wrap_pyfunction!(site_receipt,m)?)?;
    m.add_function(wrap_pyfunction!(site_delivery,m)?)
}
