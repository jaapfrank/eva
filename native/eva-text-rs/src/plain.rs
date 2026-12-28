//! Read ordinary JSON maps even when serde_json's raw_value feature is in
//! use for SSE. SDK arguments and schemas can contain arbitrary property names.
//! Never let a user-controlled key select a special serde representation.
use serde::de::{DeserializeSeed, Deserializer, Error, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value};
use std::fmt;

#[derive(Clone, Copy)]
struct Plain {
    depth: usize,
    entries: usize,
}

impl Plain {
    fn child<E: Error>(self) -> Result<Self, E> {
        Ok(Self {
            depth: self
                .depth
                .checked_sub(1)
                .ok_or_else(|| E::custom("depth"))?,
            ..self
        })
    }
}

impl<'de> DeserializeSeed<'de> for Plain {
    type Value = Value;
    fn deserialize<D: Deserializer<'de>>(self, deserializer: D) -> Result<Value, D::Error> {
        deserializer.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Plain {
    type Value = Value;
    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("plain SDK input")
    }
    fn visit_str<E: Error>(self, s: &str) -> Result<Value, E> {
        Ok(Value::String(s.to_owned()))
    }
    fn visit_unit<E: Error>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_bool<E: Error>(self, v: bool) -> Result<Value, E> {
        Ok(Value::Bool(v))
    }
    fn visit_i64<E: Error>(self, v: i64) -> Result<Value, E> {
        Ok(Value::from(v))
    }
    fn visit_u64<E: Error>(self, v: u64) -> Result<Value, E> {
        Ok(Value::from(v))
    }
    fn visit_map<A: MapAccess<'de>>(self, mut source: A) -> Result<Value, A::Error> {
        let mut object = Map::new();
        while let Some(key) = source.next_key::<String>()? {
            if object.len() >= self.entries || object.contains_key(&key) {
                return Err(A::Error::custom("object"));
            }
            object.insert(key, source.next_value_seed(self.child()?)?);
        }
        Ok(Value::Object(object))
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut source: A) -> Result<Value, A::Error> {
        let mut array = Vec::new();
        while let Some(item) = source.next_element_seed(self.child()?)? {
            if array.len() >= self.entries {
                return Err(A::Error::custom("array"));
            }
            array.push(item);
        }
        Ok(Value::Array(array))
    }
}

pub fn parse(raw: &[u8], depth: usize, entries: usize) -> Option<Value> {
    let mut decoder = serde_json::Deserializer::from_slice(raw);
    let value = Plain { depth, entries }.deserialize(&mut decoder).ok()?;
    decoder.end().ok()?;
    Some(value)
}
