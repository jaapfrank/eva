//! Resolve a point against supplied local GeoJSON only. Invalid or ambiguous
//! evidence, including contact with a boundary, cannot establish a town.
use pyo3::prelude::*;
use serde::Deserialize;
use std::sync::LazyLock;

type Point = [f64; 2]; // GeoJSON longitude, latitude
type Polygon = Vec<Vec<Point>>;

#[derive(Deserialize)]
#[serde(tag = "type", content = "coordinates")]
enum Geometry {
    Polygon(Polygon),
    MultiPolygon(Vec<Polygon>),
}

pub(crate) fn valid([x, y]: Point) -> bool {
    (-180.0..=180.0).contains(&x) && (-90.0..=90.0).contains(&y)
}

const EPS: f64 = 1e-10;

fn side([x, y]: Point, [u, v]: Point, [a, b]: Point) -> f64 {
    (u - x) * (b - y) - (v - y) * (a - x)
}

// Half-open crossings count a vertex once. Treat floating-point uncertainty
// near any segment as a boundary, including horizontal edges and hole rims.
fn inside(ring: &[Point], point: Point) -> Option<bool> {
    let [x, y] = point;
    let mut odd = false;
    for pair in ring.windows(2) {
        let (a, b) = (pair[0], pair[1]);
        let cross = side(a, b, point);
        if cross.abs() <= EPS * ((b[0] - a[0]).abs() + (b[1] - a[1]).abs())
            && x >= a[0].min(b[0]) - EPS
            && x <= a[0].max(b[0]) + EPS
            && y >= a[1].min(b[1]) - EPS
            && y <= a[1].max(b[1]) + EPS
        {
            return None;
        }
        if (a[1] > y) != (b[1] > y) && (cross > 0.0) == (b[1] > a[1]) {
            odd = !odd;
        }
    }
    Some(odd)
}

fn contains(polygon: &Polygon, point: Point) -> Option<bool> {
    let (outer, holes) = polygon.split_first()?;
    let mut edges = Vec::new();
    for (index, ring) in polygon.iter().enumerate() {
        if ring.len() < 4 || ring.first() != ring.last() || !ring.iter().copied().all(valid) {
            return None;
        }
        let mut area = 0.0;
        for (i, pair) in ring.windows(2).enumerate() {
            let (a, b) = (pair[0], pair[1]);
            if a == b || (a[0] - b[0]).abs() > 180.0 {
                return None;
            }
            area += side(ring[0], a, b);
            edges.push((a[0].min(b[0]), index, i, a, b));
        }
        if area.abs() <= EPS * EPS {
            return None;
        }
    }
    // Sweep by minimum longitude to avoid comparing all pairs of coastline
    // segments. Only neighboring edges of one ring may share a vertex.
    edges.sort_unstable_by(|a, b| a.0.total_cmp(&b.0));
    for (pos, &(_, r, i, a, b)) in edges.iter().enumerate() {
        for &(left, s, j, c, d) in &edges[pos + 1..] {
            if left > a[0].max(b[0]) {
                break;
            }
            if a[1].max(b[1]) < c[1].min(d[1]) || c[1].max(d[1]) < a[1].min(b[1]) {
                continue;
            }
            if r == s && (i.abs_diff(j) == 1 || i.abs_diff(j) == polygon[r].len() - 2) {
                continue;
            }
            if side(a, b, c) * side(a, b, d) <= 0.0 && side(c, d, a) * side(c, d, b) <= 0.0 {
                return None;
            }
        }
    }
    let mut hit = inside(outer, point)?;
    for (i, hole) in holes.iter().enumerate() {
        if !inside(outer, hole[0])? {
            return None;
        }
        for other in &holes[..i] {
            if inside(other, hole[0])? || inside(hole, other[0])? {
                return None;
            }
        }
        hit &= !inside(hole, point)?;
    }
    Some(hit)
}

#[pyfunction]
pub fn home_zone_town(
    latitude: f64,
    longitude: f64,
    candidates: Vec<(String, String)>,
) -> Option<String> {
    static NAME: LazyLock<regex::Regex> = LazyLock::new(|| {
        regex::Regex::new(r"^(?:[12]e )?['’]?\p{Latin}+(?:(?:\.?[- '’]|- | ['’])\p{Latin}+)*(?: \(\p{Latin}{1,12}\))?$").unwrap()
    });
    let point = [longitude, latitude];
    if !valid(point) {
        return None;
    }
    let mut town = None;
    for (name, json) in candidates {
        if name.chars().count() > 64 || !NAME.is_match(&name) {
            return None;
        }
        let polygons = match serde_json::from_str(&json).ok()? {
            Geometry::Polygon(polygon) => vec![polygon],
            Geometry::MultiPolygon(polygons) => polygons,
        };
        if polygons.is_empty() {
            return None;
        }
        let mut hit = false;
        for polygon in polygons {
            if contains(&polygon, point)? {
                if hit {
                    return None;
                }
                hit = true;
            }
        }
        if hit {
            if town.as_ref().is_some_and(|prior| prior != &name) {
                return None;
            }
            town = Some(name);
        }
    }
    town
}
