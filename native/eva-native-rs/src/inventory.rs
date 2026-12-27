//! Read only the fields used by Eva's wall and household inventory.
//! Raw JSON fragments retain exact numeric values. Errors fall back to the
//! original decoders, including their handling of malformed device data.
use serde::Deserialize;
use serde_json::value::RawValue;

// Serde structs also accept positional arrays. HA requires JSON objects:
// never turn an invalid row into an actionable control.
struct Object<T>(T);
impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct Map<T>(std::marker::PhantomData<T>);
        impl<'de, T: Deserialize<'de>> serde::de::Visitor<'de> for Map<T> {
            type Value = Object<T>;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON object")
            }
            fn visit_map<A: serde::de::MapAccess<'de>>(
                self,
                map: A,
            ) -> Result<Self::Value, A::Error> {
                T::deserialize(serde::de::value::MapAccessDeserializer::new(map)).map(Object)
            }
        }
        d.deserialize_map(Map(std::marker::PhantomData))
    }
}

#[derive(Deserialize)]
struct Message<'a> {
    #[serde(borrow)]
    result: &'a RawValue,
    #[serde(borrow)]
    id: &'a RawValue,
    #[serde(rename = "type")]
    kind: String,
    success: bool,
}

// Preserve an explicit null so the core can reject null attributes.
fn raw_field<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<&'de RawValue>, D::Error> {
    <&RawValue>::deserialize(d).map(Some)
}

#[derive(Deserialize)]
struct State<'a> {
    #[serde(borrow)]
    entity_id: &'a RawValue,
    #[serde(borrow, default, deserialize_with = "read_attrs")]
    attributes: Option<Attributes<'a>>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    state: Option<&'a RawValue>,
}

// Read each object once. Unknown fields never materialize as values.
#[derive(Deserialize, Default)]
struct Attributes<'a> {
    #[serde(borrow, default, deserialize_with = "raw_field")]
    friendly_name: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    entity_id: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    temperature: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    is_hue_group: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    temperature_unit: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    humidity: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    remaining: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    finishes_at: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    media_title: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    media_artist: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    media_album_name: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    entity_picture: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    device_class: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    id: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    current_temperature: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    target_temp_high: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    target_temp_low: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    current_humidity: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    hvac_action: Option<&'a RawValue>,
    #[serde(borrow, default, deserialize_with = "raw_field")]
    unit_of_measurement: Option<&'a RawValue>,
}

fn read_attrs<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<Attributes<'de>>, D::Error> {
    Object::<Attributes>::deserialize(d).map(|Object(a)| Some(a))
}
impl Attributes<'_> {
    fn write(&self, out: &mut Vec<u8>, wall: bool) {
        out.push(b'{');
        macro_rules! fields {
      ($($k:ident),*)=>{$(
        if let Some(value)=self.$k {
            if out.last()!=Some(&b'{') {out.push(b',');}
            out.extend_from_slice(concat!("\"",stringify!($k),"\":").as_bytes());
            out.extend_from_slice(value.get().as_bytes());
        }
      )*}
   }
        fields!(entity_id, friendly_name, temperature);
        if wall {
            fields!(
                is_hue_group,
                temperature_unit,
                humidity,
                remaining,
                finishes_at,
                media_title,
                media_artist,
                media_album_name,
                entity_picture
            );
        } else {
            fields!(
                device_class,
                id,
                current_temperature,
                target_temp_high,
                target_temp_low,
                current_humidity,
                hvac_action,
                unit_of_measurement
            );
        }
        out.push(b'}');
    }
}

fn project(input: &[u8], wall: bool) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(input.len().min(64 * 1024));
    let payload = if wall {
        input
    } else {
        let Object(msg): Object<Message> = serde_json::from_slice(input).ok()?;
        if msg.kind != "result" || !msg.success {
            return None;
        }
        out.extend_from_slice(br#"{"type":"result","success":true,"id":"#);
        out.extend_from_slice(msg.id.get().as_bytes());
        out.extend_from_slice(br#","result":"#);
        msg.result.get().as_bytes()
    };
    let mut decoder = serde_json::Deserializer::from_slice(payload);
    serde::Deserializer::deserialize_seq(
        &mut decoder,
        Rows {
            out: &mut out,
            wall,
        },
    )
    .ok()?;
    decoder.end().ok()?;
    out.push(b']');
    if !wall {
        out.push(b'}');
    }
    Some(out)
}

struct Rows<'a> {
    out: &'a mut Vec<u8>,
    wall: bool,
}
impl<'de> serde::de::Visitor<'de> for Rows<'_> {
    type Value = ();
    fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        f.write_str("a list of states")
    }
    fn visit_seq<A: serde::de::SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        let Self { out, wall } = self;
        out.push(b'[');
        while let Some(Object(row)) = seq.next_element::<Object<State>>()? {
            if wall {
                let eid: String =
                    serde_json::from_str(row.entity_id.get()).map_err(serde::de::Error::custom)?;
                if !matches!(
                    eid.split_once('.').map(|x| x.0),
                    Some(
                        "weather"
                            | "calendar"
                            | "person"
                            | "timer"
                            | "media_player"
                            | "light"
                            | "switch"
                            | "scene"
                    )
                ) {
                    continue;
                }
            }
            if out.last() != Some(&b'[') {
                out.push(b',');
            }
            out.extend_from_slice(br#"{"entity_id":"#);
            out.extend_from_slice(row.entity_id.get().as_bytes());
            if let Some(value) = row.state {
                out.extend_from_slice(br#","state":"#);
                out.extend_from_slice(value.get().as_bytes());
            }
            if let Some(value) = row.attributes {
                out.extend_from_slice(br#","attributes":"#);
                value.write(out, wall);
            }
            out.push(b'}');
        }

        Ok(())
    }
}

/// On success transfer a bounded, Rust-owned result to the caller.
///
/// # Safety
/// Caller provides readable input and an aligned, writable pointer slot.
/// Release each non-empty result exactly once with eva_inventory_free_v1.
#[no_mangle]
pub unsafe extern "C" fn eva_inventory_v1(
    input: *const u8,
    len: usize,
    wall: u8,
    output: *mut *mut u8,
) -> usize {
    if input.is_null() || output.is_null() || !(1..=8_388_608).contains(&len) || wall > 1 {
        return 0;
    }
    std::panic::catch_unwind(|| {
        let raw = unsafe { std::slice::from_raw_parts(input, len) };
        let Some(data) = project(raw, wall == 1) else {
            return 0;
        };
        let size = data.len();
        if size > len {
            return 0;
        }
        unsafe { output.write(Box::into_raw(data.into_boxed_slice()) as *mut u8) };
        size
    })
    .unwrap_or(0)
}

/// # Safety
/// Pointer and length must be the previously unreleased output from eva_inventory_v1.
#[no_mangle]
pub unsafe extern "C" fn eva_inventory_free_v1(ptr: *mut u8, len: usize) {
    if !ptr.is_null() {
        unsafe { drop(Box::from_raw(std::ptr::slice_from_raw_parts_mut(ptr, len))) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_positional_arrays_instead_of_inventing_controls() {
        let padding = "x".repeat(256);
        let invalid = serde_json::json!([["light.x",{"ignored":padding},"on"]]);
        let frame = serde_json::json!({"success":true,"id":4,"type":"result","result":invalid});
        assert!(project(invalid.to_string().as_bytes(), true).is_none());
        assert!(project(frame.to_string().as_bytes(), false).is_none());
        assert!(project(br#"[{"entity_id":"light.x","attributes":[]}]"#, true).is_none());
        assert!(project(br#"[[],4,"result",true]"#, false).is_none());
    }
    #[test]
    fn only_display_fields() {
        let data=br#"[{"entity_id":"sensor.test"},{"entity_id":"light.one","attributes":{"token":"secret","friendly_name":"test","entity_id":[]}}]"#;
        let clean = project(data, true).unwrap();
        assert_eq!(
            String::from_utf8(clean).unwrap(),
            r#"[{"entity_id":"light.one","attributes":{"entity_id":[],"friendly_name":"test"}}]"#
        );
        assert!(project(b"[]garbage", true).is_none());
        assert!(project(data, false).is_none());
    }
}
