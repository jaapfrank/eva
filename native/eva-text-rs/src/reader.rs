//! Parse directly into Python containers. Key order and duplicates matter, so
//! serde_json::Value (which first builds a map) is deliberately avoided.
//! Unsupported syntax or a limit violation goes back to the original parser
//! for its exact exception type, message and validation order.
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use serde::de::{DeserializeSeed, Deserializer, Error, MapAccess, SeqAccess, Visitor};
use std::{cell::RefCell, collections::HashMap, fmt};

#[derive(Clone, Copy)]
struct Reader<'a, 'py> {
    py: Python<'py>,
    normalize: &'a Bound<'py, PyAny>,
    // Match the standard decoder's reuse of repeated field names, without
    // retaining keys across calls or caching arbitrary payloads.
    keys: &'a RefCell<HashMap<String, Bound<'py, PyString>>>,
    key: bool,
    remaining: u32,
    collection: usize,
    max_int: i64,
}

impl<'a, 'py> Reader<'a, 'py> {
    fn child<E: Error>(self) -> Result<Self, E> {
        Ok(Self {
            remaining: self
                .remaining
                .checked_sub(1)
                .ok_or_else(|| E::custom("depth"))?,
            ..self
        })
    }

    fn text<E: Error>(self, s: &str) -> Result<Bound<'py, PyString>, E> {
        let reusable = self.key && s.len() <= 128;
        if reusable {
            if let Some(key) = self.keys.borrow().get(s) {
                return Ok(key.clone());
            }
        }
        let value = PyString::new(self.py, s);
        if s.is_ascii() {
            if s.as_bytes().contains(&0) {
                return Err(E::custom("NUL"));
            }
        } else if !super::canonical::allowed(s)
            || !self
                .normalize
                .call1(("NFC", &value))
                .and_then(|b| b.is_truthy())
                .map_err(E::custom)?
        {
            return Err(E::custom("Unicode"));
        }
        if reusable && self.keys.borrow().len() < 128 {
            self.keys.borrow_mut().insert(s.to_owned(), value.clone());
        }
        Ok(value)
    }
}

impl<'de, 'py> DeserializeSeed<'de> for Reader<'_, 'py> {
    type Value = Bound<'py, PyAny>;
    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<Self::Value, D::Error> {
        d.deserialize_any(self)
    }
}

impl<'de, 'py> Visitor<'de> for Reader<'_, 'py> {
    type Value = Bound<'py, PyAny>;
    fn expecting(&self, out: &mut fmt::Formatter<'_>) -> fmt::Result {
        out.write_str("a contract value")
    }

    fn visit_unit<E: Error>(self) -> Result<Self::Value, E> {
        Ok(self.py.None().into_bound(self.py))
    }
    fn visit_bool<E: Error>(self, b: bool) -> Result<Self::Value, E> {
        Ok(pyo3::types::PyBool::new(self.py, b).to_owned().into_any())
    }
    fn visit_i64<E: Error>(self, n: i64) -> Result<Self::Value, E> {
        if n < -self.max_int || n > self.max_int {
            return Err(E::custom("integer range"));
        }
        Ok(n.into_pyobject(self.py).map_err(E::custom)?.into_any())
    }
    fn visit_u64<E: Error>(self, n: u64) -> Result<Self::Value, E> {
        self.visit_i64(n.try_into().map_err(E::custom)?)
    }
    fn visit_str<E: Error>(self, s: &str) -> Result<Self::Value, E> {
        Ok(self.text(s)?.into_any())
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
        let result = PyList::empty(self.py);
        // Empty containers at the depth limit are valid. Only an actual
        // element consumes a level.
        while let Some(value) = seq.next_element_seed(Element(self))? {
            if result.len() >= self.collection {
                return Err(A::Error::custom("array length"));
            }
            result.append(value).map_err(A::Error::custom)?;
        }
        Ok(result.into_any())
    }
    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let result = PyDict::new(self.py);
        while let Some(key) = map.next_key_seed(Self { key: true, ..self })? {
            if key.cast_exact::<PyString>().is_err()
                || result.len() >= self.collection
                || result.contains(&key).map_err(A::Error::custom)?
            {
                return Err(A::Error::custom("invalid key or object size"));
            }
            let value = map.next_value_seed(self.child()?)?;
            result.set_item(key, value).map_err(A::Error::custom)?;
        }
        Ok(result.into_any())
    }
}

struct Element<'a, 'py>(Reader<'a, 'py>);
impl<'de, 'py> DeserializeSeed<'de> for Element<'_, 'py> {
    type Value = Bound<'py, PyAny>;
    fn deserialize<D: Deserializer<'de>>(self, d: D) -> Result<Self::Value, D::Error> {
        self.0.child::<D::Error>()?.deserialize(d)
    }
}

#[pyfunction]
pub fn decode_contract<'py>(
    data: &Bound<'py, PyBytes>,
    normalize: &Bound<'py, PyAny>,
    depth: u32,
    collection: usize,
    max_int: i64,
) -> Option<Bound<'py, PyDict>> {
    decode_slice(data.as_bytes(), normalize, depth, collection, max_int)
}

pub(super) fn decode_slice<'py>(
    data: &[u8],
    normalize: &Bound<'py, PyAny>,
    depth: u32,
    collection: usize,
    max_int: i64,
) -> Option<Bound<'py, PyDict>> {
    if max_int < 0 {
        return None;
    }
    let seed = Reader {
        py: normalize.py(),
        normalize,
        keys: &RefCell::new(HashMap::new()),
        key: false,
        remaining: depth.min(64),
        collection,
        max_int,
    };
    let mut deserializer = serde_json::Deserializer::from_slice(data);
    let result = seed.deserialize(&mut deserializer).ok()?;
    deserializer.end().ok()?;
    result.cast_into_exact().ok()
}
