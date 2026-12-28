//! WSL worker. The only route to a model is the installed, fenced executor.
mod active;
mod dispatch;
mod health;
mod plan;
mod queue;
mod select;

use health::{Health, Phase};
use plan::Plan;
use signal_hook::consts::{SIGINT, SIGTERM};
use std::io::{ErrorKind, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc};
use std::thread;
use std::time::{Duration, Instant};

type Result<T> = std::result::Result<T, &'static str>;

fn runner(python: &Path) -> Command {
    let mut cmd = Command::new(python);
    cmd.args(["-m", "eva.bootstrap.delegated_work_service"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    cmd
}

fn load(python: &Path, stop: &AtomicBool) -> Result<Plan> {
    let mut child = runner(python)
        .arg("--native-plan")
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|_| "cannot load installed executor")?;
    let deadline = Instant::now() + Duration::from_secs(40);
    loop {
        if let Some(status) = child.try_wait().map_err(|_| "plan status unavailable")? {
            if !status.success() {
                return Err("executor configuration failed");
            }
            break;
        }
        if stop.load(Ordering::Acquire) || Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err("plan interrupted");
        }
        thread::sleep(Duration::from_millis(50));
    }
    let bytes = child
        .wait_with_output()
        .map_err(|_| "plan unavailable")?
        .stdout;
    Plan::parse(&bytes)
}

fn terminate(child: &mut Child) {
    // The parent has not reaped this child, so the PID cannot be reused.
    unsafe {
        libc::kill(child.id() as i32, SIGTERM);
    }
    // WSL uses KillMode=control-group, TimeoutStopSec=25s. Allow normal
    // cancellation and the durable terminal write almost the whole window.
    // On timeout only terminate this generation. The caller must exit,
    // never start a replacement beside a stuck provider.
    let deadline = Instant::now() + Duration::from_secs(23);
    while Instant::now() < deadline {
        if matches!(child.try_wait(), Ok(Some(_))) {
            return;
        }
        thread::sleep(Duration::from_millis(100));
    }
    let _ = child.kill();
    for _ in 0..10 {
        if matches!(child.try_wait(), Ok(Some(_))) {
            return;
        }
        thread::sleep(Duration::from_millis(100));
    }
}

fn execute(
    python: &Path,
    plan: &Plan,
    health: &Health,
    stop: &AtomicBool,
    db: &mut postgres::Client,
) -> Result<bool> {
    thread::scope(|scope| {
        let (send, turn) = mpsc::sync_channel(1);
        let (result, receive) = mpsc::sync_channel(1);
        thread::Builder::new()
            .name("active-queue".into())
            .spawn_scoped(scope, move || {
                while turn.recv().is_ok() {
                    let pending = queue::pending(db, plan).map(|p| p.0);
                    if result.send(pending).is_err() {
                        break;
                    }
                }
            })
            .map_err(|_| "cannot start active queue lane")?;
        let mut dispatch =
            active::Active::new(plan.lanes, plan.interval, plan.count(), send, receive);
        monitor(python, plan, health, stop, &mut dispatch)?;
        Ok(dispatch.hint_lost)
    })
}

fn monitor(
    python: &Path,
    plan: &Plan,
    health: &Health,
    stop: &AtomicBool,
    dispatch: &mut active::Active,
) -> Result<()> {
    health.update(Phase::Attention, Duration::ZERO);
    let (mut heartbeats, channel) = UnixStream::pair().map_err(|_| "heartbeat unavailable")?;
    heartbeats
        .set_read_timeout(Some(Duration::from_millis(50)))
        .and_then(|_| heartbeats.set_write_timeout(Some(Duration::from_millis(100))))
        .map_err(|_| "heartbeat unavailable")?;
    let mut child = runner(python)
        .arg("--native-drain")
        .env("EVA_NATIVE_WORK_SCHEDULER", "1")
        .env("EVA_NATIVE_WORK_SELECTOR", "2")
        .env(
            "EVA_NATIVE_WORK_PLAN",
            serde_json::to_string(plan).map_err(|_| "invalid plan")?,
        )
        .stdin(Stdio::from(OwnedFd::from(channel)))
        .spawn()
        .map_err(|_| "cannot launch executor")?;
    let mut status = [0; 32];
    let mut short_wait = false;
    loop {
        match child.try_wait() {
            Ok(Some(exit)) if exit.success() || stop.load(Ordering::Acquire) => return Ok(()),
            Ok(Some(exit)) if exit.code() == Some(75) => return Ok(()), // Plan changed before a claim.
            Ok(Some(_)) => return Err("executor failed"),
            Err(_) => {
                terminate(&mut child);
                return Err("executor status unavailable");
            }
            Ok(None) => {}
        }
        if stop.load(Ordering::Acquire) {
            health.update(Phase::Attention, Duration::ZERO);
            terminate(&mut child);
            return Ok(());
        }
        // Keep normal heartbeats cheap, but do not add a full 50 ms
        // scheduling tick to each PostgreSQL round trip during a burst.
        if short_wait != dispatch.waiting() {
            short_wait = dispatch.waiting();
            if heartbeats
                .set_read_timeout(Some(Duration::from_millis(if short_wait { 2 } else { 50 })))
                .is_err()
            {
                terminate(&mut child);
                return Err("executor timeout unavailable");
            }
        }
        let count = match heartbeats.read(&mut status) {
            Ok(0) => {
                health.update(Phase::Attention, Duration::ZERO);
                thread::sleep(Duration::from_millis(50));
                continue;
            }
            Ok(n) => n,
            Err(e)
                if matches!(
                    e.kind(),
                    ErrorKind::WouldBlock | ErrorKind::Interrupted | ErrorKind::TimedOut
                ) =>
            {
                0
            }
            Err(_) => {
                terminate(&mut child);
                return Err("executor channel lost");
            }
        };
        let now = Instant::now();
        for &byte in &status[..count] {
            match dispatch.event(byte, now) {
                Ok(true) if !dispatch.hint_lost => {
                    health.update(Phase::Executing, Duration::from_secs(2))
                }
                Ok(true) => {}
                Ok(false) => {}
                Err(message) => {
                    terminate(&mut child);
                    return Err(message);
                }
            }
        }
        if !stop.load(Ordering::Acquire) {
            let command = match dispatch.command(now) {
                Ok(value) => value,
                Err(message) => {
                    terminate(&mut child);
                    return Err(message);
                }
            };
            if dispatch.hint_lost {
                health.update(Phase::Attention, Duration::ZERO);
            }
            if let Some(command) = command {
                if heartbeats.write_all(&[command]).is_err() {
                    terminate(&mut child);
                    return Err("executor command failed");
                }
            }
        }
    }
}

fn run(stop: &AtomicBool) -> Result<()> {
    let mut args = std::env::args_os().skip(1);
    let usage = "expected --python /absolute/path/to/python [--check]";
    let first = args.next();
    if first.as_deref() == Some("--version".as_ref()) && args.next().is_none() {
        println!("eva-worker-rs dispatch/2");
        return Ok(());
    }
    if first.as_deref() != Some("--python".as_ref()) {
        return Err(usage);
    }
    let python = PathBuf::from(args.next().ok_or(usage)?);
    let check = match args.next() {
        Some(value) if value == "--check" => true,
        Some(_) => return Err(usage),
        None => false,
    };
    if !python.is_absolute() || args.next().is_some() {
        return Err(usage);
    }
    if std::env::var("EVA_DELEGATED_WORK_HEALTH_HOST").as_deref() != Ok("127.0.0.1") {
        return Err("explicit loopback health host required");
    }
    let mut db = queue::startup(stop, check)?;
    let mut plan = Arc::new(load(&python, stop)?);
    if check {
        queue::pending(&mut db, &plan)?;
        println!(
            "Local queue verified, {} lanes, {} profiles",
            plan.lanes,
            plan.count()
        );
        return Ok(());
    }
    let health = Health::serve(plan.port, plan.lanes)?;
    let interval = Duration::from_secs_f64(plan.interval);
    // Standby has the same number of live queue lanes as execution. Pass
    // one database session between them, never one connection per lane.
    thread::scope(|scope| {
        let mut lanes = Vec::new();
        let mut observed = None;
        let mut retry = Duration::from_secs(5);
        let mut initial = true;
        let mut next_retry = Instant::now() + retry;
        for i in 0..plan.lanes {
            let (send, turn) = mpsc::sync_channel::<(postgres::Client, Arc<Plan>)>(0);
            let (result, receive) = mpsc::sync_channel(0);
            let lane = thread::Builder::new()
                .name(format!("queue-{i}"))
                .spawn_scoped(scope, move || {
                    while let Ok((mut db, plan)) = turn.recv() {
                        let pending = queue::pending(&mut db, &plan);
                        if result.send((db, pending)).is_err() {
                            break;
                        }
                    }
                })
                .map_err(|_| "cannot start queue lane")?;
            lanes.push((send, receive, lane));
        }
        for (send, receive, _) in lanes.iter().cycle() {
            if stop.load(Ordering::Acquire) {
                break;
            }
            send.send((db, plan.clone()))
                .map_err(|_| "queue lane unavailable")?;
            let pending;
            (db, pending) = receive.recv().map_err(|_| "queue lane failed")?;
            if stop.load(Ordering::Acquire) {
                break;
            }
            if lanes.iter().any(|(_, _, thread)| thread.is_finished()) {
                return Err("queue lane stopped");
            }
            let (mask, generation) = pending?;
            let eligible = mask != 0;
            // A new task can precede its release. Retry unchanged, unmatched
            // candidates with backoff; the empty queue never launches Python.
            let changed = generation != observed;
            if changed || eligible {
                retry = Duration::from_secs(5);
            }
            // The very first poll already has a freshly composed catalog.
            // A pre-existing unmatched row must not launch Python twice at
            // startup. New rows and subsequent catalog refreshes keep the
            // normal immediate check and bounded retry schedule.
            let recheck =
                generation.is_some() && ((!initial && changed) || Instant::now() >= next_retry);
            initial = false;
            observed = generation;
            if eligible || recheck {
                let reconnect = eligible && execute(&python, &plan, &health, stop, &mut db)?;
                if stop.load(Ordering::Acquire) {
                    break;
                }
                health.update(Phase::Attention, Duration::ZERO);
                if reconnect {
                    // The old executor has exited. Reopen the protected DSN,
                    // then check restore, scope and eligibility from scratch.
                    db = queue::startup(stop, false)?;
                }
                // Avoid composing a second Python generation just to refresh
                // an empty queue. Future tasks still undergo full release
                // validation in the executor before any lane may claim.
                if eligible && queue::pending(&mut db, &plan)?.1.is_none() {
                    observed = None;
                    continue;
                }
                let fresh = load(&python, stop)?;
                if !plan.same_worker(&fresh) {
                    return Err("worker authority or capacity changed");
                }
                plan = Arc::new(fresh);
                next_retry = Instant::now() + retry;
                retry = (retry * 2).min(Duration::from_secs(120));
                continue;
            }
            health.update(Phase::Standby, interval + Duration::from_secs(2));
            let next = Instant::now() + interval;
            while !stop.load(Ordering::Acquire) && next > Instant::now() {
                thread::sleep(
                    next.saturating_duration_since(Instant::now())
                        .min(Duration::from_millis(100)),
                );
            }
        }
        Ok(())
    })
}

fn main() {
    let stop = Arc::new(AtomicBool::new(false));
    for signal in [SIGINT, SIGTERM] {
        signal_hook::flag::register(signal, stop.clone()).expect("signal registration failed");
    }
    if let Err(message) = run(&stop) {
        if !stop.load(Ordering::Acquire) {
            eprintln!("eva-worker-rs: {message}");
            std::process::exit(1);
        }
    }
}
