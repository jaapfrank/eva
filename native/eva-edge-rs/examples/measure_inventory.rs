//! Offline fixture only. Report elapsed time and retained PSS for a bulk projection.
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs;
use std::io::{self, Read};
use std::time::Instant;

fn main() {
    let mut raw = Vec::new();
    io::stdin().read_to_end(&mut raw).unwrap();
    let start = Instant::now();
    let mut digest = Sha256::new();
    for _ in 0..100 {
        let states: Vec<Value> = serde_json::from_slice(&raw).unwrap();
        for row in states {
            for field in [
                &row["entity_id"],
                &row["state"],
                &row["attributes"]["friendly_name"],
            ] {
                digest.update(field.as_str().unwrap().as_bytes());
                digest.update([0]);
            }
        }
    }
    let elapsed = start.elapsed();
    let memory = fs::read_to_string("/proc/self/smaps_rollup").unwrap();
    let pss = memory.lines().find(|line| line.starts_with("Pss:")).unwrap();
    println!("{} Rust {elapsed:?} {pss}", eva_native_rs::hex_digest(&digest.finalize()));
}
