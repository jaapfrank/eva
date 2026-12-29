//! Offline pairing codes. Byte mode preserves the exact UTF-8 invitation.
use pyo3::{exceptions::PyValueError, prelude::*};
use qrcodegen::{QrCode, QrCodeEcc, QrSegment, Version};
use std::fmt::Write;

fn code(text: &str) -> PyResult<QrCode> {
    let overflow =
        || PyValueError::new_err("QR payload exceeds Version 10-L capacity (max 271 bytes)");
    if text.len() > 271 {
        return Err(overflow());
    }
    QrCode::encode_segments_advanced(
        &[QrSegment::make_bytes(text.as_bytes())],
        QrCodeEcc::Low,
        Version::MIN,
        Version::new(10),
        None,
        false,
    )
    .map_err(|_| overflow())
}

#[pyfunction]
fn qr_matrix(text: &str) -> PyResult<Vec<Vec<bool>>> {
    let qr = code(text)?;
    Ok((0..qr.size())
        .map(|y| (0..qr.size()).map(|x| qr.get_module(x, y)).collect())
        .collect())
}

#[pyfunction]
fn qr_svg(text: &str, border: i32) -> PyResult<String> {
    let qr = code(text)?;
    let border = border.clamp(2, 8);
    let dim = qr.size() + 2 * border;
    let mut svg = format!(
        r##"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" shape-rendering="crispEdges" role="img" aria-label="QR-code"><rect width="{dim}" height="{dim}" fill="#ffffff" rx="1.5"/><path d=""##
    );
    for y in 0..qr.size() {
        let mut x = 0;
        while x < qr.size() {
            if !qr.get_module(x, y) {
                x += 1;
                continue;
            }
            let start = x;
            while x < qr.size() && qr.get_module(x, y) {
                x += 1;
            }
            let width = x - start;
            write!(
                svg,
                "M{},{}h{width}v1h-{width}z",
                start + border,
                y + border
            )
            .unwrap();
        }
    }
    svg.push_str(r##"" fill="#07111c"/></svg>"##);
    Ok(svg)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(qr_matrix, m)?)?;
    m.add_function(wrap_pyfunction!(qr_svg, m)?)
}
