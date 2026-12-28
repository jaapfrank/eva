//! `eva-edge-rs` — Always-on ~2.5 MB RAM / 0% idle CPU Rust edge daemon for Eva2 (#14, #19).
//!
//! Subcommands:
//!   1. `owner-proxy`     — Loopback-authenticated reverse proxy (`:44711` -> `:44710` / `:44716`),
//!                          replacing the 67 MB Node.js `local-owner.mjs` process.
//!   2. `lease-publisher` — Refresh-token-free atomic credential lease publisher + Hindsight health
//!                          watchdog, replacing 3 always-on Python daemons (~48 MB RSS -> ~2.2 MB RSS).
//!   3. `wyoming-stt`     — Native Rust Wyoming Voice PE TCP audio edge (`:10310`) with 16 kHz DSP.
//!   4. `wake-worker`     — Native Rust/ONNX Silero VAD + 3.3M Zipformer KWS wake-word worker (#77).
//!   5. `cache-check`     — Bounded database file-cache reclaim (Linux cgroup v2).

#[cfg(target_os = "linux")]
mod cache;
mod wake_worker;

// Both the updater and release job fingerprint main.rs. Keep the included
// source and read-only database guard bound to that same release stamp.
// Refresh with: cat src/cache.rs src/idle.sql | tr -d '\r' | sha256sum
#[test]
fn cache_source_stamp() {
    let mut sha = Sha256::new();
    for file in [include_str!("cache.rs"), include_str!("idle.sql")] {
        sha.update(file.replace('\r', "").as_bytes());
    }
    assert_eq!(hex_digest(&sha.finalize()), "f383935f1635cf0a33acf47c1d9b63b5a3a936152756d870b0456c203299756d");
}

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use eva_native_rs::{
    decide_owner_edge, hex_digest, normalize_pcm_to_16k_mono_s16le, Decision, OwnerEdgeRequest,
    SecFetchSite,
};
use serde_json::{json, Value};
use hmac::{Hmac, KeyInit, Mac};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{IpAddr, SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const VOICE_PREFIX: &str = "/internal/v1/dashboard/holostage/voice";
const OWNER_WORK_PROOF_HEADER: &str = "x-eva-local-work-proof";
const WYOMING_VERSION: &str = "1.5.3";
static TEMP_COUNTER: AtomicU64 = AtomicU64::new(1);
static PROXY_REQUESTS_TOTAL: AtomicU64 = AtomicU64::new(0);
static PROXY_STARTED_EPOCH: AtomicU64 = AtomicU64::new(0);

fn main() {
    let args: Vec<String> = env::args().collect();
    let sub = args.get(1).map(|s| s.as_str()).unwrap_or("--help");
    let res = match sub {
        #[cfg(target_os = "linux")]
        "memory" if args.len() == 2 => cache::report().map_err(|e| e.to_string()),
        #[cfg(target_os = "linux")]
        "cache-check" => cache::run(&args[2..]).map_err(|e| e.to_string()),
        "owner-proxy" => cmd_owner_proxy(&args[2..]),
        "lease-publisher" => cmd_lease_publisher(&args[2..]),
        "wyoming-stt" => cmd_wyoming_stt(&args[2..]),
        "wake-worker" => wake_worker::cmd_wake_worker(&args[2..]),
        "--version" | "-V" => {
            println!("eva-edge-rs {}", env!("CARGO_PKG_VERSION"));
            Ok(())
        }
        _ => {
            eprintln!(
                "Usage: eva-edge-rs <owner-proxy | lease-publisher | wyoming-stt | wake-worker | cache-check | memory> [options]"
            );
            if sub == "--help" || sub == "-h" {
                Ok(())
            } else {
                Err(format!("unknown subcommand: {sub}"))
            }
        }
    };
    if let Err(err) = res {
        eprintln!("eva-edge-rs error: {err}");
        std::process::exit(1);
    }
}

// =========================================================================
// 1. `owner-proxy` (`:44711` -> `:44710` / `:44716`)
// =========================================================================

#[derive(Clone)]
pub struct OwnerProxyConfig {
    pub listen_addr: String,
    pub bound_port: u16,
    pub upstream_port: u16,
    pub voice_upstream_port: u16,
    pub token: String,
}

fn cmd_owner_proxy(args: &[String]) -> Result<(), String> {
    let mut listen_host = String::from("127.0.0.1");
    let mut port: u16 = 44711;
    let mut upstream_port: u16 = 44710;
    let mut voice_upstream_port: u16 = 44716;
    let mut token_file: Option<PathBuf> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--host" if i + 1 < args.len() => {
                listen_host = args[i + 1].clone();
                i += 2;
            }
            "--port" if i + 1 < args.len() => {
                port = args[i + 1].parse().map_err(|_| "invalid --port")?;
                i += 2;
            }
            "--upstream-port" if i + 1 < args.len() => {
                upstream_port = args[i + 1].parse().map_err(|_| "invalid --upstream-port")?;
                i += 2;
            }
            "--voice-upstream-port" if i + 1 < args.len() => {
                voice_upstream_port = args[i + 1]
                    .parse()
                    .map_err(|_| "invalid --voice-upstream-port")?;
                i += 2;
            }
            "--token-file" if i + 1 < args.len() => {
                token_file = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            other => return Err(format!("unknown owner-proxy flag: {other}")),
        }
    }

    let resolved_token_path = match token_file {
        Some(p) => p,
        None => {
            let cred_dir = env::var("CREDENTIALS_DIRECTORY")
                .map_err(|_| "CREDENTIALS_DIRECTORY or --token-file required")?;
            PathBuf::from(cred_dir).join("dashboard-token")
        }
    };
    let token = fs::read_to_string(&resolved_token_path)
        .map_err(|e| format!("failed to read dashboard token: {e}"))?
        .trim()
        .to_string();
    if token.len() < 32 {
        return Err("dashboard credential unavailable (<32 chars)".to_string());
    }

    let listener = TcpListener::bind((listen_host.as_str(), port))
        .map_err(|e| format!("bind {listen_host}:{port} failed: {e}"))?;
    let actual_port = listener
        .local_addr()
        .map_err(|e| format!("local_addr: {e}"))?
        .port();
    PROXY_STARTED_EPOCH.store(now_epoch_secs() as u64, Ordering::Relaxed);

    let cfg = Arc::new(OwnerProxyConfig {
        listen_addr: format!("{listen_host}:{actual_port}"),
        bound_port: actual_port,
        upstream_port,
        voice_upstream_port,
        token,
    });

    for incoming in listener.incoming() {
        if let Ok(stream) = incoming {
            let cfg_clone = Arc::clone(&cfg);
            thread::Builder::new()
                .name("eva-owner-conn".into())
                .stack_size(256 * 1024)
                .spawn(move || {
                    let _ = handle_owner_connection(stream, &cfg_clone);
                })
                .ok();
        }
    }
    Ok(())
}

fn is_loopback_peer(addr: SocketAddr) -> bool {
    match addr.ip() {
        IpAddr::V4(v4) => v4.is_loopback(),
        IpAddr::V6(v6) => {
            v6.is_loopback() || v6.to_ipv4_mapped().map(|v4| v4.is_loopback()).unwrap_or(false)
        }
    }
}

fn allowed_host(raw_host: &str, bound_port: u16) -> Option<String> {
    let norm = raw_host.trim().to_ascii_lowercase();
    if norm.is_empty() {
        return None;
    }
    if norm == format!("127.0.0.1:{bound_port}")
        || norm == format!("localhost:{bound_port}")
        || norm == format!("[::1]:{bound_port}")
    {
        Some(norm)
    } else {
        None
    }
}

fn percent_decode_path(raw: &str) -> Option<String> {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            if i + 2 >= bytes.len() {
                return None;
            }
            let hi = (bytes[i + 1] as char).to_digit(16)?;
            let lo = (bytes[i + 2] as char).to_digit(16)?;
            out.push(((hi << 4) | lo) as u8);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).ok()
}

fn parse_safe_target(raw_target: &str) -> Option<(String, String)> {
    if !raw_target.starts_with('/')
        || raw_target.starts_with("//")
        || raw_target.contains("..")
        || raw_target.contains('\\')
        || raw_target.contains('\0')
    {
        return None;
    }
    let (raw_path, query) = match raw_target.split_once('?') {
        Some((p, q)) => (p, format!("?{q}")),
        None => (raw_target, String::new()),
    };
    let decoded = percent_decode_path(raw_path)?;
    if decoded.contains("..") || decoded.contains('\\') || decoded.contains('\0') {
        return None;
    }
    Some((raw_path.to_string(), query))
}

enum VoiceRoute {
    NotVoice,
    Valid(String),
    Invalid,
}

fn resolve_voice_path(method: &str, pathname: &str, search: &str) -> VoiceRoute {
    let prefix_slash = format!("{VOICE_PREFIX}/");
    if !pathname.starts_with(&prefix_slash) {
        return VoiceRoute::NotVoice;
    }
    if !search.is_empty() {
        return VoiceRoute::Invalid;
    }
    let sub = &pathname[VOICE_PREFIX.len()..];
    if method == "GET" && (sub == "/livekit-client.js" || sub == "/session/ready") {
        return VoiceRoute::Valid(sub.to_string());
    }
    if method == "POST" {
        if sub == "/session" || sub == "/session/leased" || sub == "/session/end" {
            return VoiceRoute::Valid(sub.to_string());
        }
        for pfx in ["/session/end/", "/session/renew/"] {
            if let Some(id) = sub.strip_prefix(pfx) {
                if !id.is_empty()
                    && id.len() <= 96
                    && id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
                {
                    return VoiceRoute::Valid(sub.to_string());
                }
            }
        }
    }
    VoiceRoute::Invalid
}

fn is_package_callback_path(method: &str, pathname: &str) -> bool {
    if method != "GET" {
        return false;
    }
    if let Some(rest) = pathname.strip_prefix("/internal/v1/dashboard/owned-packages/") {
        if let Some(hex_id) = rest.strip_suffix("/callback") {
            return hex_id.len() == 64 && hex_id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
        }
    }
    false
}

fn is_shell_nav_path(path: &str) -> bool {
    matches!(
        path,
        "/" | "/internal/v1/dashboard"
            | "/internal/v1/dashboard/"
            | "/internal/v1/dashboard/holostage"
            | "/internal/v1/dashboard/holostage/"
    )
}

fn is_embedded_dest(dest: &str) -> bool {
    matches!(
        dest,
        "iframe" | "frame" | "embed" | "object" | "fencedframe"
    )
}

fn read_http_head(stream: &mut TcpStream) -> Result<(String, Vec<(String, String)>, Vec<u8>), String> {
    let mut buf = Vec::with_capacity(4096);
    let mut chunk = [0u8; 2048];
    let header_end;
    loop {
        let n = stream
            .read(&mut chunk)
            .map_err(|e| format!("read request head: {e}"))?;
        if n == 0 {
            return Err("eof before headers".into());
        }
        buf.extend_from_slice(&chunk[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            header_end = pos;
            break;
        }
        if buf.len() > 65_536 {
            return Err("request headers exceed 64 KiB".into());
        }
    }
    let head_str = String::from_utf8_lossy(&buf[..header_end]).into_owned();
    let remainder = buf[header_end + 4..].to_vec();
    let mut lines = head_str.split("\r\n");
    let req_line = lines.next().ok_or("empty request")?.to_string();
    let mut headers = Vec::new();
    for ln in lines {
        if let Some((k, v)) = ln.split_once(':') {
            headers.push((k.trim().to_string(), v.trim().to_string()));
        }
    }
    Ok((req_line, headers, remainder))
}

fn single_header<'a>(headers: &'a [(String, String)], key_lower: &str) -> Result<Option<&'a str>, ()> {
    let mut found: Option<&'a str> = None;
    for (k, v) in headers {
        if k.eq_ignore_ascii_case(key_lower) {
            if found.is_some() {
                return Err(());
            }
            found = Some(v.as_str());
        }
    }
    Ok(found)
}

fn write_forbidden(stream: &mut TcpStream) {
    let body = b"Lokale dashboardtoegang vereist.";
    let resp = format!(
        "HTTP/1.1 403 Forbidden\r\nCache-Control: no-store\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    let _ = stream.write_all(resp.as_bytes());
    let _ = stream.write_all(body);
    let _ = stream.flush();
}

fn write_redirect(stream: &mut TcpStream, location: &str) {
    let resp = format!(
        "HTTP/1.1 302 Found\r\nLocation: {location}\r\nCache-Control: no-store\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    );
    let _ = stream.write_all(resp.as_bytes());
    let _ = stream.flush();
}

pub fn handle_owner_connection(mut client: TcpStream, cfg: &OwnerProxyConfig) -> Result<(), String> {
    let _ = client.set_read_timeout(Some(Duration::from_secs(30)));
    let peer = client.peer_addr().map_err(|e| format!("peer_addr: {e}"))?;
    let (req_line, headers, initial_body) = read_http_head(&mut client)?;

    let parts: Vec<&str> = req_line.split_whitespace().collect();
    if parts.len() < 2 {
        write_forbidden(&mut client);
        return Ok(());
    }
    let method = parts[0].to_ascii_uppercase();
    let raw_target = parts[1];

    let is_loopback = is_loopback_peer(peer);
    let host_opt = single_header(&headers, "host")
        .ok()
        .flatten()
        .and_then(|h| allowed_host(h, cfg.bound_port));
    let target_opt = parse_safe_target(raw_target);

    let (host, (pathname, search)) = match (host_opt, target_opt) {
        (Some(h), Some(t)) if is_loopback => (h, t),
        _ => {
            write_forbidden(&mut client);
            return Ok(());
        }
    };

    let expected_origin = format!("http://{host}");
    let raw_origin_res = single_header(&headers, "origin");
    if raw_origin_res.is_err() {
        write_forbidden(&mut client);
        return Ok(());
    }
    let raw_origin = raw_origin_res.unwrap_or(None);
    let normalized_origin = raw_origin.map(|o| o.trim().to_ascii_lowercase()).unwrap_or_default();
    if raw_origin.is_some() && normalized_origin.is_empty() {
        write_forbidden(&mut client);
        return Ok(());
    }

    let sec_site_res = single_header(&headers, "sec-fetch-site");
    let sec_mode_res = single_header(&headers, "sec-fetch-mode");
    let sec_dest_res = single_header(&headers, "sec-fetch-dest");
    if sec_site_res.is_err() || sec_mode_res.is_err() || sec_dest_res.is_err() {
        write_forbidden(&mut client);
        return Ok(());
    }
    let sec_site_str = sec_site_res.unwrap_or(None).unwrap_or("").trim().to_ascii_lowercase();
    let sec_mode_str = sec_mode_res.unwrap_or(None).unwrap_or("").trim().to_ascii_lowercase();
    let sec_dest_str = sec_dest_res.unwrap_or(None).unwrap_or("").trim().to_ascii_lowercase();

    let req_seq = PROXY_REQUESTS_TOTAL.fetch_add(1, Ordering::Relaxed) + 1;
    let has_upgrade = headers.iter().any(|(k, _)| k.eq_ignore_ascii_case("upgrade"));

    // Loopback-only zero-secret health & metrics probe for `check_live_eva_reality.py` (#68, #71)
    if (method == "GET" || method == "HEAD")
        && (pathname == "/metrics" || pathname == "/healthz")
        && !has_upgrade
        && (raw_origin.is_none() || normalized_origin == expected_origin)
        && matches!(sec_site_str.as_str(), "" | "none" | "same-origin")
    {
        let started = PROXY_STARTED_EPOCH.load(Ordering::Relaxed);
        let now_s = now_epoch_secs() as u64;
        let uptime_s = if started > 0 && now_s >= started {
            now_s - started
        } else {
            0
        };
        let payload = serde_json::to_vec(&json!({
            "contract": "EvaEdgeMetrics/v1",
            "rust_edge_active": true,
            "version": env!("CARGO_PKG_VERSION"),
            "requests_total": req_seq,
            "uptime_seconds": uptime_s,
            "upstream_port": cfg.upstream_port,
        }))
        .unwrap_or_default();
        let head = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=utf-8\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            payload.len()
        );
        let _ = client.write_all(head.as_bytes());
        if method != "HEAD" {
            let _ = client.write_all(&payload);
        }
        let _ = client.flush();
        return Ok(());
    }
    let voice_route = resolve_voice_path(&method, &pathname, &search);
    let is_voice_invalid = matches!(voice_route, VoiceRoute::Invalid);
    let is_voice_post = matches!(voice_route, VoiceRoute::Valid(_)) && method == "POST";
    let is_dashboard_path = ((method == "GET" || method == "HEAD") && pathname == "/")
        || pathname == "/internal/v1/dashboard"
        || pathname.starts_with("/internal/v1/dashboard/");
    let is_top_level_get_doc = method == "GET"
        && raw_origin.is_none()
        && !has_upgrade
        && sec_mode_str == "navigate"
        && sec_dest_str == "document";

    let edge_decision = decide_owner_edge(OwnerEdgeRequest {
        is_loopback,
        valid_host_and_path: true,
        has_origin: raw_origin.is_some(),
        origin_matches_expected: normalized_origin == expected_origin,
        is_voice_route_invalid: is_voice_invalid,
        is_voice_post,
        is_package_callback: is_package_callback_path(&method, &pathname),
        is_embedded_dest: is_embedded_dest(&sec_dest_str),
        is_dashboard_path,
        is_shell_nav_path: is_shell_nav_path(&pathname),
        is_top_level_get_doc,
        sec_fetch_site: SecFetchSite::parse(&sec_site_str),
    });

    if edge_decision != Decision::Allow {
        if has_upgrade {
            let _ = client.write_all(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
        } else {
            write_forbidden(&mut client);
        }
        return Ok(());
    }

    if has_upgrade {
        if pathname.starts_with(&format!("{VOICE_PREFIX}/")) || raw_origin.is_none() {
            let _ = client.write_all(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
            return Ok(());
        }
        return proxy_websocket_upgrade(
            client,
            &method,
            &pathname,
            &search,
            &headers,
            &initial_body,
            cfg,
        );
    }

    if pathname == "/" {
        write_redirect(&mut client, "/internal/v1/dashboard");
        return Ok(());
    }
    if (method == "GET" || method == "HEAD")
        && (pathname == "/internal/v1/dashboard/" || pathname == "/internal/v1/dashboard/holostage/")
    {
        let trimmed = &pathname[..pathname.len() - 1];
        write_redirect(&mut client, &format!("{trimmed}{search}"));
        return Ok(());
    }

    let (target_port, target_path, force_origin) = match voice_route {
        VoiceRoute::Valid(sub) => (cfg.voice_upstream_port, sub, method == "POST"),
        _ => (cfg.upstream_port, format!("{pathname}{search}"), false),
    };

    let _ = client.set_read_timeout(Some(Duration::from_secs(300)));
    let mut upstream = match TcpStream::connect(("127.0.0.1", target_port)) {
        Ok(s) => s,
        Err(_) => {
            let msg = b"Eva is tijdelijk niet bereikbaar.";
            let head = format!(
                "HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                msg.len()
            );
            let _ = client.write_all(head.as_bytes());
            let _ = client.write_all(msg);
            return Ok(());
        }
    };
    let _ = upstream.set_read_timeout(Some(Duration::from_secs(300)));

    let mut out_head = format!("{method} {target_path} HTTP/1.1\r\n");
    out_head.push_str(&format!("Host: localhost:{target_port}\r\n"));
    out_head.push_str(&format!("Authorization: Bearer {}\r\n", cfg.token));
    if search.is_empty() {
        let returned = pathname.strip_prefix("/internal/v1/dashboard/work/return/");
        let action = pathname
            .strip_prefix("/internal/v1/dashboard/work/")
            .is_some_and(|s| !s.is_empty() && s.bytes().all(|c| c.is_ascii_lowercase() || c == b'_'));
        let read = method == "GET"
            && matches!(
                pathname.as_str(),
                "/internal/v1/dashboard/work" | "/internal/v1/dashboard/conversation/work"
            );
        let proof_input = match (method.as_str(), returned) {
            ("POST", Some(op @ ("poll" | "ack" | "history"))) => {
                Some(format!("eva-local-work-return-v1\n{op}"))
            }
            _ if read || (method == "POST" && action) => {
                Some(format!("eva-local-work-route-v1\n{method}\n{pathname}"))
            }
            _ => None,
        };
        if let Some(input) = proof_input {
            let mut mac = Hmac::<Sha256>::new_from_slice(cfg.token.as_bytes())
                .map_err(|_| "invalid local work credential".to_string())?;
            mac.update(input.as_bytes());
            out_head.push_str(&format!(
                "{OWNER_WORK_PROOF_HEADER}: {}\r\n",
                hex_digest(&mac.finalize().into_bytes())
            ));
        }
    }
    let mut had_origin = false;
    let mut content_length: usize = 0;
    let mut is_chunked_req = false;

    for (k, v) in &headers {
        let kl = k.to_ascii_lowercase();
        if kl == "host"
            || kl == "authorization"
            || kl == "cookie"
            || kl == "proxy-authorization"
            || kl == "forwarded"
            || kl == OWNER_WORK_PROOF_HEADER
            || kl == "connection"
            || kl.starts_with("x-forwarded-")
        {
            continue;
        }
        if kl == "origin" {
            had_origin = true;
            continue;
        }
        if kl == "content-length" {
            content_length = v.trim().parse().unwrap_or(0);
        }
        if kl == "transfer-encoding" && v.to_ascii_lowercase().contains("chunked") {
            is_chunked_req = true;
        }
        out_head.push_str(&format!("{k}: {v}\r\n"));
    }
    if had_origin || force_origin {
        out_head.push_str(&format!("Origin: http://localhost:{target_port}\r\n"));
    }
    out_head.push_str("Connection: close\r\n\r\n");

    upstream
        .write_all(out_head.as_bytes())
        .map_err(|e| format!("write upstream head: {e}"))?;

    if !initial_body.is_empty() {
        let to_write = if content_length > 0 {
            initial_body.len().min(content_length)
        } else {
            initial_body.len()
        };
        upstream
            .write_all(&initial_body[..to_write])
            .map_err(|e| format!("write initial body: {e}"))?;
    }
    if content_length > initial_body.len() {
        let mut remaining = content_length - initial_body.len();
        let mut buf = [0u8; 8192];
        while remaining > 0 {
            let step = remaining.min(buf.len());
            let n = client
                .read(&mut buf[..step])
                .map_err(|e| format!("read req body: {e}"))?;
            if n == 0 {
                break;
            }
            upstream
                .write_all(&buf[..n])
                .map_err(|e| format!("forward req body: {e}"))?;
            remaining -= n;
        }
    } else if is_chunked_req {
        let mut buf = [0u8; 8192];
        while !initial_body.windows(5).any(|w| w == b"0\r\n\r\n") {
            let n = client.read(&mut buf).unwrap_or(0);
            if n == 0 {
                break;
            }
            upstream.write_all(&buf[..n]).ok();
            if buf[..n].windows(5).any(|w| w == b"0\r\n\r\n") {
                break;
            }
        }
    }
    let _ = upstream.flush();

    let (status_line, resp_headers, resp_rem) = read_http_head(&mut upstream)?;
    let mut resp_out = format!("{status_line}\r\n");
    for (k, v) in &resp_headers {
        let kl = k.to_ascii_lowercase();
        if kl == "www-authenticate"
            || kl == "set-cookie"
            || kl == "cache-control"
            || kl == OWNER_WORK_PROOF_HEADER
            || kl == "connection"
        {
            continue;
        }
        if kl == "location" {
            let mut rewritten = v.clone();
            for pfx in [
                format!("http://localhost:{target_port}/"),
                format!("http://127.0.0.1:{target_port}/"),
            ] {
                if let Some(rest) = v.strip_prefix(&pfx) {
                    rewritten = format!("/{}", rest.trim_start_matches('/'));
                    break;
                }
            }
            resp_out.push_str(&format!("{k}: {rewritten}\r\n"));
            continue;
        }
        resp_out.push_str(&format!("{k}: {v}\r\n"));
    }
    resp_out.push_str("Cache-Control: no-store\r\nConnection: close\r\n\r\n");

    client
        .write_all(resp_out.as_bytes())
        .map_err(|e| format!("write client head: {e}"))?;
    if method != "HEAD" {
        if !resp_rem.is_empty() {
            client.write_all(&resp_rem).ok();
            client.flush().ok();
        }
        let mut stream_buf = [0u8; 8192];
        loop {
            match upstream.read(&mut stream_buf) {
                Ok(0) => break,
                Ok(n) => {
                    if client.write_all(&stream_buf[..n]).is_err() {
                        break;
                    }
                    let _ = client.flush();
                }
                Err(_) => break,
            }
        }
    }
    Ok(())
}

fn proxy_websocket_upgrade(
    mut client: TcpStream,
    method: &str,
    pathname: &str,
    search: &str,
    headers: &[(String, String)],
    initial_head: &[u8],
    cfg: &OwnerProxyConfig,
) -> Result<(), String> {
    let target_port = cfg.upstream_port;
    let mut upstream = TcpStream::connect(("127.0.0.1", target_port))
        .map_err(|e| format!("ws upstream connect: {e}"))?;
    let _ = client.set_read_timeout(None);
    let _ = upstream.set_read_timeout(None);

    let mut req = format!("{method} {pathname}{search} HTTP/1.1\r\n");
    req.push_str(&format!("Host: localhost:{target_port}\r\n"));
    req.push_str(&format!("Authorization: Bearer {}\r\n", cfg.token));
    req.push_str(&format!("Origin: http://localhost:{target_port}\r\n"));
    for (k, v) in headers {
        let kl = k.to_ascii_lowercase();
        if kl == "host"
            || kl == "authorization"
            || kl == "origin"
            || kl == "cookie"
            || kl == "proxy-authorization"
            || kl == "forwarded"
            || kl == OWNER_WORK_PROOF_HEADER
            || kl.starts_with("x-forwarded-")
        {
            continue;
        }
        req.push_str(&format!("{k}: {v}\r\n"));
    }
    req.push_str("\r\n");
    upstream
        .write_all(req.as_bytes())
        .map_err(|e| format!("ws write req: {e}"))?;
    if !initial_head.is_empty() {
        upstream.write_all(initial_head).ok();
    }
    upstream.flush().ok();

    let (status_line, resp_headers, peer_initial) = read_http_head(&mut upstream)?;
    if !status_line.contains(" 101 ") {
        let code = status_line.split_whitespace().nth(1).unwrap_or("403");
        let reject = format!("HTTP/1.1 {code} Upstream Rejected\r\nConnection: close\r\n\r\n");
        let _ = client.write_all(reject.as_bytes());
        return Ok(());
    }
    let mut out = String::from("HTTP/1.1 101 Switching Protocols\r\n");
    for (k, v) in &resp_headers {
        out.push_str(&format!("{k}: {v}\r\n"));
    }
    out.push_str("\r\n");
    client
        .write_all(out.as_bytes())
        .map_err(|e| format!("ws write 101: {e}"))?;
    if !peer_initial.is_empty() {
        client.write_all(&peer_initial).ok();
    }
    client.flush().ok();

    let mut client_reader = client.try_clone().map_err(|e| e.to_string())?;
    let mut upstream_writer = upstream.try_clone().map_err(|e| e.to_string())?;
    let t = thread::Builder::new()
        .stack_size(128 * 1024)
        .spawn(move || {
            let _ = std::io::copy(&mut client_reader, &mut upstream_writer);
            let _ = upstream_writer.shutdown(std::net::Shutdown::Both);
        });
    let _ = std::io::copy(&mut upstream, &mut client);
    let _ = client.shutdown(std::net::Shutdown::Both);
    if let Ok(handle) = t {
        let _ = handle.join();
    }
    Ok(())
}

// =========================================================================
// 2. `lease-publisher` (Model & Hindsight Leases + Hindsight Watchdog)
// =========================================================================

fn cmd_lease_publisher(args: &[String]) -> Result<(), String> {
    let mut source: Option<PathBuf> = None;
    let mut model_target: Option<PathBuf> = None;
    let mut hindsight_target: Option<PathBuf> = None;
    let mut single_target: Option<PathBuf> = None;
    let mut format = String::from("eva-lease");
    let mut hindsight_port: u16 = 0;
    let mut hindsight_container = String::new();
    let mut once = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--source" if i + 1 < args.len() => {
                source = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--target" if i + 1 < args.len() => {
                single_target = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--format" if i + 1 < args.len() => {
                format = args[i + 1].clone();
                i += 2;
            }
            "--model-target" if i + 1 < args.len() => {
                model_target = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--hindsight-target" if i + 1 < args.len() => {
                hindsight_target = Some(PathBuf::from(&args[i + 1]));
                i += 2;
            }
            "--hindsight-port" if i + 1 < args.len() => {
                hindsight_port = args[i + 1].parse().map_err(|_| "invalid --hindsight-port")?;
                i += 2;
            }
            "--hindsight-container" if i + 1 < args.len() => {
                hindsight_container = args[i + 1].clone();
                i += 2;
            }
            "--once" => {
                once = true;
                i += 1;
            }
            other => return Err(format!("unknown lease-publisher flag: {other}")),
        }
    }

    let src_path = source.ok_or("--source is required")?;
    if let Some(tgt) = single_target {
        if format == "codex-consumer" {
            hindsight_target = Some(tgt);
        } else {
            model_target = Some(tgt);
        }
    }
    if model_target.is_none() && hindsight_target.is_none() {
        return Err("at least one target (--target or --model-target/--hindsight-target) required".into());
    }

    let mut last_refresh_attempt: Option<Instant> = None;
    let mut last_hindsight_probe: Option<Instant> = None;

    loop {
        let now_inst = Instant::now();
        if last_refresh_attempt
            .map(|t| now_inst.duration_since(t) >= Duration::from_secs(300))
            .unwrap_or(true)
        {
            // OpenAI invalidates Codex OAuth access tokens server-side around day ~8
            // before their 10-day JWT `exp`; refresh proactively within 4 days (345,600s).
            let _ = maybe_refresh_codex_authority(&src_path, 345_600.0);
            last_refresh_attempt = Some(now_inst);
        }

        let mut lease_valid = false;
        match extract_verified_tokens(&src_path) {
            Ok((access_token, account_id, source_sha256)) => {
                lease_valid = true;
                if let Some(ref mt) = model_target {
                    let bytes = build_eva_lease_bytes(&access_token, &account_id, &source_sha256);
                    let _ = atomic_publish_lease(mt, &bytes, 0o640, Some(65532), false);
                }
                if let Some(ref ht) = hindsight_target {
                    let bytes = build_codex_consumer_bytes(&access_token, &account_id);
                    let _ = atomic_publish_lease(ht, &bytes, 0o600, None, true);
                }
            }
            Err(err) => {
                if once {
                    return Err(err);
                }
            }
        }

        if lease_valid
            && hindsight_port > 0
            && !hindsight_container.is_empty()
            && last_hindsight_probe
                .map(|t| now_inst.duration_since(t) >= Duration::from_secs(20))
                .unwrap_or(true)
        {
            last_hindsight_probe = Some(now_inst);
            ensure_hindsight_running(hindsight_port, &hindsight_container);
        }

        if once {
            return Ok(());
        }
        thread::sleep(Duration::from_secs(5));
    }
}

fn now_epoch_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn jwt_expiry_epoch(access_token: &str) -> Result<Option<f64>, String> {
    let parts: Vec<&str> = access_token.split('.').collect();
    if parts.len() != 3 {
        return Ok(None);
    }
    let decoded = URL_SAFE_NO_PAD
        .decode(parts[1].trim_end_matches('='))
        .map_err(|_| "invalid JWT base64")?;
    let claims: Value = serde_json::from_slice(&decoded).map_err(|_| "invalid JWT JSON")?;
    let obj = claims.as_object().ok_or("JWT payload must be object")?;
    match obj.get("exp") {
        None => Ok(None),
        Some(v) => {
            let f = v.as_f64().ok_or("JWT exp must be finite number")?;
            if !f.is_finite() {
                return Err("JWT exp non-finite".into());
            }
            Ok(Some(f))
        }
    }
}

fn extract_verified_tokens(source: &Path) -> Result<(String, String, String), String> {
    let meta = fs::symlink_metadata(source).map_err(|e| format!("source unavailable: {e}"))?;
    if !meta.file_type().is_file() {
        return Err("source must be regular non-symlink file".into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if (meta.mode() & 0o077) != 0 {
            return Err("source auth.json must be owner-private (0600)".into());
        }
    }
    let raw = fs::read(source).map_err(|e| format!("read source: {e}"))?;
    let val: Value = serde_json::from_slice(&raw).map_err(|e| format!("source JSON: {e}"))?;
    let root = val.as_object().ok_or("source must be JSON object")?;
    let tok_obj = root
        .get("tokens")
        .and_then(|t| t.as_object())
        .unwrap_or(root);
    let access_token = tok_obj
        .get("access_token")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .ok_or("model access token is missing")?
        .to_string();
    let account_id = tok_obj
        .get("account_id")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .ok_or("model account ID is missing")?
        .to_string();

    if let Some(exp) = jwt_expiry_epoch(&access_token)? {
        if exp <= now_epoch_secs() {
            return Err("model access token has expired".into());
        }
    }
    let mut hasher = Sha256::new();
    hasher.update(&raw);
    let sha_hex = hex_digest(&hasher.finalize());
    Ok((access_token, account_id, sha_hex))
}

pub fn build_eva_lease_bytes(access_token: &str, account_id: &str, source_sha256: &str) -> Vec<u8> {
    let mut map = BTreeMap::new();
    map.insert("access_token", Value::String(access_token.to_string()));
    map.insert("account_id", Value::String(account_id.to_string()));
    map.insert(
        "contract",
        Value::String("EvaModelAccessLease/v1".to_string()),
    );
    map.insert("source_sha256", Value::String(source_sha256.to_string()));
    serde_json::to_vec(&map).unwrap_or_default()
}

pub fn build_codex_consumer_bytes(access_token: &str, account_id: &str) -> Vec<u8> {
    let mut tokens = BTreeMap::new();
    tokens.insert("access_token", Value::String(access_token.to_string()));
    tokens.insert("account_id", Value::String(account_id.to_string()));

    let mut root = BTreeMap::new();
    root.insert("auth_mode", Value::String("chatgpt".to_string()));
    root.insert("tokens", serde_json::to_value(tokens).unwrap_or(Value::Null));
    serde_json::to_vec(&root).unwrap_or_default()
}

fn maybe_refresh_codex_authority(source: &Path, renew_within_secs: f64) -> bool {
    if cfg!(windows) {
        return false;
    }
    let raw = match fs::read(source) {
        Ok(b) => b,
        Err(_) => return false,
    };
    let val: Value = match serde_json::from_slice(&raw) {
        Ok(v) => v,
        Err(_) => return false,
    };
    let tokens = match val.get("tokens").and_then(|t| t.as_object()) {
        Some(t) => t,
        None => return false,
    };
    if tokens.get("refresh_token").and_then(|v| v.as_str()).unwrap_or("").is_empty() {
        return false;
    }
    let access = match tokens.get("access_token").and_then(|v| v.as_str()) {
        Some(s) if !s.is_empty() => s,
        _ => return false,
    };
    let exp = jwt_expiry_epoch(access).ok().flatten().unwrap_or(0.0);
    if exp > now_epoch_secs() + renew_within_secs {
        return false;
    }

    let codex_bin = ["/usr/local/bin/codex", "/usr/bin/codex"]
        .into_iter()
        .find(|p| Path::new(p).is_file());
    let Some(bin) = codex_bin else {
        return false;
    };
    let codex_home = source.parent().unwrap_or_else(|| Path::new("/tmp"));
    let owner_home = if codex_home.file_name().and_then(|n| n.to_str()) == Some(".codex") {
        codex_home.parent().unwrap_or(codex_home)
    } else {
        codex_home
    };

    let mut child = match Command::new(bin)
        .args(["app-server", "--listen", "stdio://"])
        .env_clear()
        .env("PATH", "/usr/local/bin:/usr/bin:/bin")
        .env("HOME", owner_home)
        .env("CODEX_HOME", codex_home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
    {
        Ok(c) => c,
        Err(_) => return false,
    };

    let mut ok = false;
    if let (Some(mut child_in), Some(child_out)) = (child.stdin.take(), child.stdout.take()) {
        let init_msg = "{\"id\":1,\"method\":\"initialize\",\"params\":{\"clientInfo\":{\"name\":\"eva_edge_rs\",\"version\":\"0.1.0\"},\"capabilities\":{\"experimentalApi\":true}}}\n";
        if child_in.write_all(init_msg.as_bytes()).is_ok() {
            let _ = child_in.flush();
            let mut reader = BufReader::new(child_out);
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut sent_read = false;
            let mut line = String::new();
            while Instant::now() < deadline {
                line.clear();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    break;
                }
                if let Ok(msg) = serde_json::from_str::<Value>(&line) {
                    if msg.get("id").and_then(|v| v.as_i64()) == Some(1) && !sent_read {
                        sent_read = true;
                        let _ = child_in.write_all(b"{\"method\":\"initialized\"}\n");
                        let _ = child_in.write_all(
                            b"{\"id\":2,\"method\":\"account/read\",\"params\":{\"refreshToken\":true}}\n",
                        );
                        let _ = child_in.flush();
                    } else if msg.get("id").and_then(|v| v.as_i64()) == Some(2) {
                        ok = msg.get("error").is_none();
                        break;
                    }
                }
            }
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    ok
}

fn atomic_publish_lease(
    target: &Path,
    lease_bytes: &[u8],
    file_mode: u32,
    reader_gid: Option<u32>,
    with_consumer_lock: bool,
) -> Result<bool, String> {
    let dir = target.parent().ok_or("target has no parent dir")?;
    let dir_meta = fs::symlink_metadata(dir).map_err(|e| format!("lease dir unavailable: {e}"))?;
    if !dir_meta.file_type().is_dir() {
        return Err("lease parent must be non-symlink directory".into());
    }

    if with_consumer_lock {
        let lock_path = target.with_extension("lock");
        if !lock_path.exists() {
            let mut lf_opts = OpenOptions::new();
            lf_opts.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                lf_opts.mode(0o600).custom_flags(libc::O_NOFOLLOW);
            }
            if let Ok(lf) = lf_opts.open(&lock_path) {
                let _ = lf.sync_all();
            }
        }
    }

    if let Ok(existing) = fs::read(target) {
        if existing == lease_bytes {
            return Ok(false);
        }
    }

    let seq = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
    let tmp_path = dir.join(format!(".model-lease-rs-{}-{seq}.tmp", std::process::id()));
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(file_mode).custom_flags(libc::O_NOFOLLOW);
    }

    let mut f = opts
        .open(&tmp_path)
        .map_err(|e| format!("create temp lease failed: {e}"))?;

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        use std::os::unix::io::AsRawFd;
        let _ = f.set_permissions(fs::Permissions::from_mode(file_mode));
        if let Some(gid) = reader_gid {
            unsafe {
                let _ = libc::fchown(f.as_raw_fd(), u32::MAX, gid);
            }
        }
    }

    if let Err(e) = f.write_all(lease_bytes).and_then(|_| f.sync_all()) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("write temp lease: {e}"));
    }
    drop(f);

    if let Err(e) = fs::rename(&tmp_path, target) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("rename temp lease: {e}"));
    }
    if let Ok(df) = File::open(dir) {
        let _ = df.sync_all();
    }
    Ok(true)
}

fn ensure_hindsight_running(port: u16, container_name: &str) {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    if TcpStream::connect_timeout(&addr, Duration::from_millis(900)).is_ok() {
        return;
    }
    if let Ok(out) = Command::new("docker")
        .args(["inspect", "-f", "{{.State.Running}}", container_name])
        .output()
    {
        if out.status.success() && String::from_utf8_lossy(&out.stdout).trim() != "true" {
            let _ = Command::new("docker")
                .args(["start", container_name])
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
        }
    }
}

// =========================================================================
// 3. `wyoming-stt` (Fast Native Rust Wyoming Voice PE Edge `:10310`)
// =========================================================================

fn cmd_wyoming_stt(args: &[String]) -> Result<(), String> {
    let mut listen = String::from("0.0.0.0:10310");
    let mut stt_endpoint = String::from("127.0.0.1:8765");
    let mut stt_path = String::from("/internal/v1/appliance/living/stt");

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--listen" if i + 1 < args.len() => {
                listen = args[i + 1].clone();
                i += 2;
            }
            "--stt-endpoint" if i + 1 < args.len() => {
                stt_endpoint = args[i + 1].clone();
                i += 2;
            }
            "--stt-path" if i + 1 < args.len() => {
                stt_path = args[i + 1].clone();
                i += 2;
            }
            other => return Err(format!("unknown wyoming-stt flag: {other}")),
        }
    }

    let listener = TcpListener::bind(&listen).map_err(|e| format!("bind {listen}: {e}"))?;
    let stop = Arc::new(AtomicBool::new(false));
    for incoming in listener.incoming() {
        if stop.load(Ordering::Relaxed) {
            break;
        }
        if let Ok(stream) = incoming {
            let ep = stt_endpoint.clone();
            let path = stt_path.clone();
            thread::Builder::new()
                .stack_size(256 * 1024)
                .spawn(move || {
                    let _ = handle_wyoming_client(stream, &ep, &path);
                })
                .ok();
        }
    }
    Ok(())
}

pub fn encode_wyoming_event(event_type: &str, data: Option<&Value>, payload: &[u8]) -> Vec<u8> {
    let data_bytes = data
        .map(|d| serde_json::to_vec(d).unwrap_or_default())
        .unwrap_or_default();
    let mut hdr = serde_json::Map::new();
    hdr.insert("type".into(), Value::String(event_type.into()));
    hdr.insert("version".into(), Value::String(WYOMING_VERSION.into()));
    if !data_bytes.is_empty() {
        hdr.insert("data_length".into(), json!(data_bytes.len()));
    }
    if !payload.is_empty() {
        hdr.insert("payload_length".into(), json!(payload.len()));
    }
    let mut out = serde_json::to_vec(&Value::Object(hdr)).unwrap_or_default();
    out.push(b'\n');
    out.extend_from_slice(&data_bytes);
    out.extend_from_slice(payload);
    out
}

fn is_private_or_loopback(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => v4.is_loopback() || v4.is_private() || v4.is_link_local(),
        IpAddr::V6(v6) => {
            v6.is_loopback()
                || (v6.segments()[0] & 0xfe00) == 0xfc00
                || v6.to_ipv4_mapped().map(is_private_or_loopback_v4).unwrap_or(false)
        }
    }
}

fn is_private_or_loopback_v4(v4: std::net::Ipv4Addr) -> bool {
    v4.is_loopback() || v4.is_private() || v4.is_link_local()
}

fn handle_wyoming_client(stream: TcpStream, stt_endpoint: &str, stt_path: &str) -> Result<(), String> {
    let peer = stream.peer_addr().map_err(|e| e.to_string())?;
    if !is_private_or_loopback(peer.ip()) {
        return Ok(());
    }
    let _ = stream.set_read_timeout(Some(Duration::from_secs(30)));
    let mut writer = stream.try_clone().map_err(|e| e.to_string())?;
    let mut reader = BufReader::new(stream);

    let mut sample_rate = 16_000u32;
    let mut width = 2u32;
    let mut channels = 1u32;
    let mut language = String::from("nl");
    let mut audio_buf: Vec<u8> = Vec::new();

    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        let hdr: Value = serde_json::from_str(&line).map_err(|e| e.to_string())?;
        let ev_type = hdr
            .get("type")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let data_len = hdr.get("data_length").and_then(|v| v.as_u64()).unwrap_or(0) as usize;
        let payload_len = hdr
            .get("payload_length")
            .and_then(|v| v.as_u64())
            .unwrap_or(0) as usize;
        if data_len > 262_144 || payload_len > 4 * 1024 * 1024 {
            break;
        }
        let mut data = hdr.get("data").cloned().unwrap_or_else(|| json!({}));
        if data_len > 0 {
            let mut dbuf = vec![0u8; data_len];
            reader.read_exact(&mut dbuf).map_err(|e| e.to_string())?;
            if let Ok(Value::Object(extra)) = serde_json::from_slice(&dbuf) {
                if let Some(obj) = data.as_object_mut() {
                    for (k, v) in extra {
                        obj.insert(k, v);
                    }
                }
            }
        }
        let mut payload = vec![0u8; payload_len];
        if payload_len > 0 {
            reader.read_exact(&mut payload).map_err(|e| e.to_string())?;
        }

        match ev_type.as_str() {
            "describe" => {
                let info = json!({
                    "version": WYOMING_VERSION,
                    "asr": [{
                        "name": "eva_voice_pe_stt",
                        "description": "Eva2 Native Rust Wyoming Voice PE STT",
                        "attribution": {"name": "Eva2", "url": "http://127.0.0.1:8765"},
                        "installed": true,
                        "version": "0.1.0",
                        "models": [{
                            "name": "eva_nl_whisper_vosk",
                            "description": "Nederlandse spraakherkenning voor Home Assistant Voice PE",
                            "attribution": {"name": "Eva2", "url": "http://127.0.0.1:8765"},
                            "installed": true,
                            "languages": ["nl", "nl-NL", "en"],
                            "version": "0.1.0"
                        }]
                    }],
                    "tts": [], "handle": [], "intent": [], "wake": [], "mic": [], "snd": []
                });
                let ev = encode_wyoming_event("info", Some(&info), &[]);
                writer.write_all(&ev).map_err(|e| e.to_string())?;
                writer.flush().ok();
            }
            "transcribe" => {
                if let Some(lang) = data.get("language").and_then(|v| v.as_str()) {
                    language = lang.to_string();
                }
                audio_buf.clear();
            }
            "audio-start" => {
                sample_rate = data.get("rate").and_then(|v| v.as_u64()).unwrap_or(16000) as u32;
                width = data.get("width").and_then(|v| v.as_u64()).unwrap_or(2) as u32;
                channels = data.get("channels").and_then(|v| v.as_u64()).unwrap_or(1) as u32;
                audio_buf.clear();
            }
            "audio-chunk" => {
                if audio_buf.len() + payload.len() <= 3_200_000 {
                    audio_buf.extend_from_slice(&payload);
                }
            }
            "audio-stop" => {
                let pcm16 = normalize_pcm_to_16k_mono_s16le(&audio_buf, sample_rate, width, channels);
                let tx_text = forward_pcm_to_local_stt(stt_endpoint, stt_path, &pcm16, &language)
                    .unwrap_or_default();
                let tx_data = json!({ "text": tx_text });
                let ev = encode_wyoming_event("transcript", Some(&tx_data), &[]);
                writer.write_all(&ev).map_err(|e| e.to_string())?;
                writer.flush().ok();
                audio_buf.clear();
            }
            _ => {}
        }
    }
    Ok(())
}

fn forward_pcm_to_local_stt(
    endpoint: &str,
    path: &str,
    pcm16: &[u8],
    language: &str,
) -> Option<String> {
    use base64::engine::general_purpose::STANDARD;
    if pcm16.is_empty() {
        return Some(String::new());
    }
    let body = serde_json::to_vec(&json!({
        "audio_pcm_b64": STANDARD.encode(pcm16),
        "sample_rate": 16000,
        "language": language,
    }))
    .ok()?;
    let mut s = TcpStream::connect(endpoint).ok()?;
    let _ = s.set_read_timeout(Some(Duration::from_secs(12)));
    let req = format!(
        "POST {path} HTTP/1.1\r\nHost: {endpoint}\r\nOrigin: http://{endpoint}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    s.write_all(req.as_bytes()).ok()?;
    s.write_all(&body).ok()?;
    let (_, _, rem) = read_http_head(&mut s).ok()?;
    let mut rest = rem;
    let _ = s.read_to_end(&mut rest);
    let parsed: Value = serde_json::from_slice(&rest).ok()?;
    Some(
        parsed
            .get("transcript")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_lease_formats_match_python_contract() {
        let eva_bytes = build_eva_lease_bytes("tok_abc", "acct_123", "deadbeef");
        let eva_str = String::from_utf8(eva_bytes).unwrap();
        assert_eq!(
            eva_str,
            "{\"access_token\":\"tok_abc\",\"account_id\":\"acct_123\",\"contract\":\"EvaModelAccessLease/v1\",\"source_sha256\":\"deadbeef\"}"
        );

        let codex_bytes = build_codex_consumer_bytes("tok_abc", "acct_123");
        let codex_str = String::from_utf8(codex_bytes).unwrap();
        assert_eq!(
            codex_str,
            "{\"auth_mode\":\"chatgpt\",\"tokens\":{\"access_token\":\"tok_abc\",\"account_id\":\"acct_123\"}}"
        );
    }

    #[test]
    fn owner_proxy_enforces_headers_redirects_and_csrf() {
        let up_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let up_port = up_listener.local_addr().unwrap().port();
        thread::spawn(move || {
            for inc in up_listener.incoming().flatten() {
                let mut s = inc;
                if let Ok((req_l, hdrs, _)) = read_http_head(&mut s) {
                    let auth = hdrs
                        .iter()
                        .find(|(k, _)| k.eq_ignore_ascii_case("authorization"))
                        .map(|(_, v)| v.clone())
                        .unwrap_or_default();
                    let cookie_present = hdrs.iter().any(|(k, _)| k.eq_ignore_ascii_case("cookie"));
                    let proof = single_header(&hdrs, OWNER_WORK_PROOF_HEADER).unwrap();
                    let proof_state = match proof {
                        None => "none",
                        Some("268f51bdf456d2f1580bb85c84aeaf4b6a1f5437e870ac2a5632ff284cee6d9b") => "return-valid",
                        Some("6a0ecba9cfff6e521350ca685003e1d0bfc422ef8b3ac1ae107f608de33eeda7") => "list-valid",
                        Some("ddc626af9337e1684acee2493fd8ea29b80c609e67cc5d67557711087f5bd326") => "result-valid",
                        Some(_) => "unexpected",
                    };
                    let body = format!("{req_l}|auth={auth}|cookie={cookie_present}|proof={proof_state}");
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nSet-Cookie: bad=1\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                        body.len(),
                        body
                    );
                    let _ = s.write_all(resp.as_bytes());
                }
            }
        });

        let proxy_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let proxy_port = proxy_listener.local_addr().unwrap().port();
        let token = "test_owner_secret_token_with_36_chars_ok".to_string();
        let cfg = Arc::new(OwnerProxyConfig {
            listen_addr: format!("127.0.0.1:{proxy_port}"),
            bound_port: proxy_port,
            upstream_port: up_port,
            voice_upstream_port: up_port,
            token: token.clone(),
        });
        thread::spawn(move || {
            for inc in proxy_listener.incoming().flatten() {
                let c = Arc::clone(&cfg);
                thread::spawn(move || {
                    let _ = handle_owner_connection(inc, &c);
                });
            }
        });

        // 1. Root redirects to /internal/v1/dashboard
        let mut c1 = TcpStream::connect(("127.0.0.1", proxy_port)).unwrap();
        write!(
            c1,
            "GET / HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\nConnection: close\r\n\r\n"
        )
        .unwrap();
        let mut r1 = String::new();
        c1.read_to_string(&mut r1).unwrap();
        assert!(r1.starts_with("HTTP/1.1 302"));
        assert!(r1.contains("Location: /internal/v1/dashboard"));

        // 2. Valid dashboard request injects Bearer token & strips Cookie + Set-Cookie
        let mut c2 = TcpStream::connect(("127.0.0.1", proxy_port)).unwrap();
        write!(
            c2,
            "GET /internal/v1/dashboard?view=home HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\nCookie: sneak=1\r\nConnection: close\r\n\r\n"
        )
        .unwrap();
        let mut r2 = String::new();
        c2.read_to_string(&mut r2).unwrap();
        assert!(r2.starts_with("HTTP/1.1 200"));
        assert!(!r2.to_ascii_lowercase().contains("set-cookie"));
        assert!(r2.contains(&format!("auth=Bearer {token}")));
        assert!(r2.contains("cookie=false"));
        assert!(r2.contains("proof=none"));

        let mut private = TcpStream::connect(("127.0.0.1", proxy_port)).unwrap();
        write!(
            private,
            "POST /internal/v1/dashboard/work/return/poll HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\nX-Eva-Local-Work-Proof: caller-value\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}"
        )
        .unwrap();
        let mut private_result = String::new();
        private.read_to_string(&mut private_result).unwrap();
        assert!(private_result.starts_with("HTTP/1.1 200"));
        assert!(private_result.contains("proof=return-valid"));

        for (request, proof) in [
            ("GET /internal/v1/dashboard/work", "proof=list-valid"),
            ("POST /internal/v1/dashboard/work/result", "proof=result-valid"),
        ] {
            let mut work = TcpStream::connect(("127.0.0.1", proxy_port)).unwrap();
            write!(
                work,
                "{request} HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\nX-Eva-Local-Work-Proof: caller-value\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}"
            )
            .unwrap();
            let mut result = String::new();
            work.read_to_string(&mut result).unwrap();
            assert!(result.starts_with("HTTP/1.1 200"));
            assert!(result.contains(proof));
        }


        // 3. Cross-origin request is rejected with 403
        let mut c3 = TcpStream::connect(("127.0.0.1", proxy_port)).unwrap();
        write!(
            c3,
            "POST /internal/v1/dashboard/turn HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\nOrigin: http://evil.example\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{{}}"
        )
        .unwrap();
        let mut r3 = String::new();
        c3.read_to_string(&mut r3).unwrap();
        assert!(r3.starts_with("HTTP/1.1 403"));

        // 4. Loopback GET /metrics returns 200 OK EvaEdgeMetrics/v1 without leaking token
        let mut c4 = TcpStream::connect(("127.0.0.1", proxy_port)).unwrap();
        write!(
            c4,
            "GET /metrics HTTP/1.1\r\nHost: 127.0.0.1:{proxy_port}\r\nConnection: close\r\n\r\n"
        )
        .unwrap();
        let mut r4 = String::new();
        c4.read_to_string(&mut r4).unwrap();
        assert!(r4.starts_with("HTTP/1.1 200 OK"));
        assert!(r4.contains("\"rust_edge_active\":true"));
        assert!(!r4.contains(&token));
    }
}
