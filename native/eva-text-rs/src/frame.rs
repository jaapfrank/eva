//! Keep camera pixels and rendering chunks, discard metadata and secondary images.
use pyo3::{exceptions::PyValueError, prelude::*, types::PyBytes};

type Frame = Result<Vec<u8>, &'static str>;

#[pyfunction]
pub fn camera_frame<'p>(py: Python<'p>, data: &[u8], png: bool) -> PyResult<Bound<'p, PyBytes>> {
    if data.len() > 1_250_000 {
        return Err(PyValueError::new_err(
            "Camerabeeld overschrijdt de limiet van 1,25 MB",
        ));
    }
    let bytes = py
        .detach(|| {
            if png {
                strip_png(data)
            } else {
                strip_jpeg(data)
            }
        })
        .map_err(PyValueError::new_err)?;
    Ok(PyBytes::new(py, &bytes))
}

fn strip_png(data: &[u8]) -> Frame {
    if data.len() < 33 || !data.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Err("Ongeldig PNG-camerabeeld");
    }
    let mut out = Vec::with_capacity(data.len());
    out.extend_from_slice(&data[..8]);
    let (mut pos, mut header, mut pixels) = (8, false, false);
    while pos + 12 <= data.len() {
        let size = u32::from_be_bytes(data[pos..pos + 4].try_into().unwrap()) as usize;
        if size > data.len() - pos - 12 {
            return Err("Beschadigde PNG-chunklengte");
        }
        let end = pos + 12 + size;
        let kind = &data[pos + 4..pos + 8];
        match kind {
            b"IHDR" => header = true,
            b"IDAT" => pixels = true,
            b"IEND" if !header || !pixels => break,
            b"IEND" | b"PLTE" | b"tRNS" | b"gAMA" | b"cHRM" | b"sRGB" => (),
            _ => {
                pos = end;
                continue;
            }
        }
        out.extend_from_slice(&data[pos..end]);
        if kind == b"IEND" {
            return Ok(out);
        }
        pos = end;
    }
    Err("PNG mist verplichte afbeeldingsdata")
}

fn strip_jpeg(data: &[u8]) -> Frame {
    if data.len() < 4 || !data.starts_with(&[255, 216, 255]) {
        return Err("Ongeldig JPEG-camerabeeld");
    }
    let mut out = Vec::with_capacity(data.len());
    out.extend_from_slice(&data[..2]);
    let (mut pos, mut scan) = (2, false);
    while pos < data.len() {
        if data[pos] != 255 {
            return Err("Beschadigde JPEG-segmentstructuur");
        }
        while data.get(pos) == Some(&255) {
            pos += 1;
        }
        let Some(&marker) = data.get(pos) else { break };
        pos += 1;
        if marker == 0xd9 {
            if !scan {
                break;
            }
            out.extend_from_slice(&[255, marker]);
            return Ok(out);
        }
        if matches!(marker, 0 | 1 | 0xd0..=0xd8) {
            out.extend_from_slice(&[255, marker]);
            continue;
        }
        let [a, b, ..] = data[pos..] else {
            return Err("Onvolledige JPEG-segmentkop");
        };
        let len = u16::from_be_bytes([a, b]) as usize;
        if len < 2 || len > data.len() - pos {
            return Err("Ongeldige JPEG-segmentlengte");
        }
        if !matches!(marker, 0xe1..=0xef | 0xfe) {
            out.extend_from_slice(&[255, marker]);
            out.extend_from_slice(&data[pos..pos + len]);
        }
        pos += len;
        if marker != 0xda {
            continue;
        }
        scan = true;
        // Byte stuffing and restart markers belong to the compressed scan.
        let start = pos;
        loop {
            let Some(delta) = memchr::memchr(255, &data[pos..]) else {
                return Err("JPEG mist geldige eindmarkering");
            };
            let next = pos + delta;
            pos = next + 1;
            while data.get(pos) == Some(&255) {
                pos += 1;
            }
            match data.get(pos) {
                None => return Err("JPEG mist geldige eindmarkering"),
                Some(0 | 0xd0..=0xd7) => pos += 1,
                _ => {
                    out.extend_from_slice(&data[start..next]);
                    pos = next;
                    break;
                }
            }
        }
    }
    Err("JPEG bevat geen geldige afbeeldingsscan")
}
