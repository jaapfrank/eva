//! Decision rules for periodic and event-driven initiatives. Never cache a
//! principal, calendar, authorization or conversation across wakeups.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PySet, PyString, PyTuple};

type Dict<'p> = Bound<'p, PyDict>;
macro_rules! args {
    ($py:expr, $($name:expr => $value:expr),* $(,)?) => {{
        let fields = PyDict::new($py);
        $(fields.set_item($name, $value)?;)*
        fields
    }};
}

pub(crate) mod periodic;
mod private;
mod projects;
pub(crate) mod reviews;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    periodic::register(m)?;
    private::register(m)?;
    projects::register(m)?;
    reviews::register(m)
}

fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key,))
}

fn yes(v: &Obj<'_>) -> bool {
    v.is(PyBool::new(v.py(), true))
}

fn delta_seconds(now: &Obj<'_>, last: &Obj<'_>) -> PyResult<f64> {
    now.sub(last)?.call_method0("total_seconds")?.extract()
}
