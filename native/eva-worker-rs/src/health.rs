//! Same loopback contract as worker_liveness.py. Never answer from a stale poll
//! or on behalf of an unresponsive Python executor.
use crate::Result;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

#[derive(Clone, Copy)]
pub enum Phase {
    Standby,
    Executing,
    Attention,
}

#[derive(Clone)]
pub struct Health(Arc<Mutex<(Instant, Phase)>>, u8);

impl Health {
    pub fn serve(port: u16, lanes: u8) -> Result<Self> {
        let socket =
            TcpListener::bind(("127.0.0.1", port)).map_err(|_| "health port unavailable")?;
        let status = Self(
            Arc::new(Mutex::new((Instant::now(), Phase::Attention))),
            lanes,
        );
        let shared = status.clone();
        let connections = Arc::new(AtomicUsize::new(0));
        thread::Builder::new()
            .name("liveness".into())
            .spawn(move || {
                for client in socket.incoming().flatten() {
                    if connections.load(Ordering::Relaxed) >= 16 {
                        continue;
                    }
                    let count = connections.clone();
                    let health = shared.clone();
                    count.fetch_add(1, Ordering::Relaxed);
                    if thread::Builder::new()
                        .stack_size(128 * 1024)
                        .spawn(move || {
                            let _ = health.answer(client);
                            count.fetch_sub(1, Ordering::Relaxed);
                        })
                        .is_err()
                    {
                        connections.fetch_sub(1, Ordering::Relaxed);
                    }
                }
            })
            .map_err(|_| "health listener unavailable")?;
        Ok(status)
    }

    pub fn update(&self, phase: Phase, ttl: Duration) {
        *self.0.lock().unwrap() = (Instant::now() + ttl, phase);
    }

    fn answer(&self, mut socket: TcpStream) -> std::io::Result<()> {
        let mut buf = [0u8; 2048];
        let mut n = 0;
        let deadline = Instant::now() + Duration::from_secs(2);
        while n < buf.len() && !buf[..n].windows(4).any(|s| s == b"\r\n\r\n") {
            let Some(left) = deadline.checked_duration_since(Instant::now()) else {
                break;
            };
            if left.is_zero() {
                break;
            }
            socket.set_read_timeout(Some(left))?;
            match socket.read(&mut buf[n..]) {
                Ok(0) | Err(_) => break,
                Ok(len) => n += len,
            }
        }
        let (until, phase) = *self.0.lock().unwrap();
        let label = match phase {
            Phase::Standby if until > Instant::now() => "standby",
            Phase::Executing if until > Instant::now() => "executing",
            _ => "attention",
        };
        let request = &buf[..n];
        let (code, body) = if !request.windows(4).any(|s| s == b"\r\n\r\n") {
            ("400 Bad Request", String::new())
        } else if !request.starts_with(b"GET /health HTTP/1.1\r\n")
            && !request.starts_with(b"GET /health HTTP/1.0\r\n")
        {
            ("404 Not Found", String::new())
        } else {
            let (code, state, active) = if label == "attention" {
                ("503 Service Unavailable", "attention", 0)
            } else {
                ("200 OK", "ready", self.1)
            };
            (code, format!("{{\"contract\":\"EvaWorkerLiveness/v1\",\"state\":\"{state}\",\"active_lanes\":{active}}}"))
        };
        socket.set_write_timeout(Some(Duration::from_secs(1)))?;
        write!(socket, "HTTP/1.1 {code}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\nCache-Control: no-store\r\nX-Eva-Worker-Phase: {label}\r\n\r\n{body}",body.len())
    }
}
