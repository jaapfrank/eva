//! Read-only wake-up hint. Claims and all call fences stay in the scoped store.
use crate::{Plan, Result};
use postgres::{config::Host, Client, Config, NoTls};
use std::fs::{self, File, Metadata};
use std::io::Read;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::time::Duration;

const MAX_SECRET: u64 = 65536;

fn fingerprint(m: &Metadata) -> (u64, u64, u32, u32, u64, i64, i64) {
    (
        m.dev(),
        m.ino(),
        m.uid(),
        m.mode(),
        m.size(),
        m.ctime(),
        m.ctime_nsec(),
    )
}

fn secret(path: &Path) -> Result<String> {
    let named = fs::symlink_metadata(path).map_err(|_| "DSN unavailable")?;
    if !path.is_absolute()
        || !named.is_file()
        || named.uid() != unsafe { libc::geteuid() }
        || named.mode() & 0o477 != 0o400
        || named.len() > MAX_SECRET
    {
        return Err("DSN metadata rejected");
    }
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .map_err(|_| "DSN unavailable")?;
    let check = || {
        if fingerprint(&file.metadata().map_err(|_| "DSN unavailable")?) != fingerprint(&named) {
            return Err("DSN changed");
        }
        Ok(())
    };
    check()?;
    let mut value = String::new();
    (&file)
        .take(MAX_SECRET + 1)
        .read_to_string(&mut value)
        .map_err(|_| "DSN unavailable")?;
    check()?;
    if value.len() as u64 > MAX_SECRET {
        return Err("DSN too large");
    }
    Ok(value)
}

fn config(raw: &str) -> Result<Config> {
    let uri = raw
        .trim()
        .replacen("postgresql+psycopg://", "postgresql://", 1);
    // This binary replaces the local WSL service only. Never downgrade a
    // remote TLS requirement, redirect through DNS, or override hostaddr.
    if !uri.starts_with("postgresql://") || uri.contains(['?', '#']) {
        return Err("unsupported DSN");
    }
    let mut cfg = uri.parse::<Config>().map_err(|_| "invalid DSN")?;
    if !matches!(cfg.get_hosts(), [Host::Tcp(host)] if host == "127.0.0.1" || host == "::1")
        || !cfg.get_hostaddrs().is_empty()
    {
        return Err("loopback PostgreSQL required");
    }
    cfg.connect_timeout(Duration::from_secs(3))
        .tcp_user_timeout(Duration::from_secs(5))
        .application_name("eva-worker-rs")
        .options("-c default_transaction_read_only=on -c statement_timeout=3000");
    Ok(cfg)
}

fn classify(
    code: Option<&postgres::error::SqlState>,
    io: Option<std::io::ErrorKind>,
) -> &'static str {
    use postgres::error::SqlState;
    use std::io::ErrorKind::*;
    match (code, io) {
        (Some(&SqlState::CANNOT_CONNECT_NOW), _)
        | (
            None,
            Some(
                ConnectionRefused | ConnectionReset | ConnectionAborted | TimedOut | UnexpectedEof,
            ),
        ) => "local database unavailable",
        _ => "local database connection rejected",
    }
}

fn connect() -> Result<Client> {
    let path = std::env::var_os("EVA_DATABASE_DSN_FILE").ok_or("DSN missing")?;
    config(&secret(Path::new(&path))?)?
        .connect(NoTls)
        .map_err(|err| {
            use std::error::Error;
            let io = err
                .source()
                .and_then(|e| e.downcast_ref::<std::io::Error>());
            classify(err.code(), io.map(std::io::Error::kind))
        })
}

// A cold WSL start can race the database container. Do not initialize the
// executor or publish a health lease until PostgreSQL has accepted a session.
// Re-open the protected file on every attempt. A metadata or DSN failure is final.
pub fn startup(stop: &std::sync::atomic::AtomicBool, check: bool) -> Result<Client> {
    use std::sync::atomic::Ordering;
    let limit = if check { 1 } else { 6 };
    retry_connect(limit, connect, |duration| {
        let until = std::time::Instant::now() + duration;
        while !stop.load(Ordering::Acquire) {
            let remaining = until.saturating_duration_since(std::time::Instant::now());
            if remaining.is_zero() {
                return true;
            }
            std::thread::sleep(remaining.min(Duration::from_millis(50)));
        }
        false
    })
}

fn retry_connect<T>(
    limit: usize,
    mut open: impl FnMut() -> Result<T>,
    mut wait: impl FnMut(Duration) -> bool,
) -> Result<T> {
    for attempt in 1..limit {
        match open() {
            Err("local database unavailable") => {
                if !wait(Duration::from_millis(200 << (attempt - 1))) {
                    return Err("startup interrupted");
                }
            }
            result => return result,
        }
    }
    open()
}

const ACTIVATED: &str = "
    SELECT NOT EXISTS (
        SELECT 1 FROM eva_core.restore_activation
        WHERE held IS DISTINCT FROM false
           OR COALESCE(release_authority_sha256, '') = ''
           OR target_database_oid IS DISTINCT FROM
                (SELECT oid FROM pg_database WHERE datname=current_database())
    )";

const SCOPE: &str = "
    WITH existing AS (
        SELECT NULLIF(current_setting('eva.tenant_id', true), '') AS tenant,
               NULLIF(current_setting('eva.installation_id', true), '') AS installation
    )
    SELECT set_config('eva.tenant_id', $1, true),
           set_config('eva.installation_id', $2, true) FROM existing
    WHERE (tenant IS NULL AND installation IS NULL) OR (tenant = $1 AND installation = $2)";

// Claim eligibility mirrors PostgresDelegatedWorkStore.claim_next. In
// particular, expired deadlines still need the store's terminal decision.
// This SELECT does not expose a task ID, a prompt, or any result to Rust.
const READY: &str = "
    SELECT coalesce(bit_or(1 << (p.slot::int - 1)), 0),
           string_agg(DISTINCT w.xmin::text, ',' ORDER BY w.xmin::text)
        FROM eva_core.delegated_work_runs AS w
        LEFT JOIN jsonb_array_elements($3::text::jsonb) WITH ORDINALITY AS p(profile, slot)
          ON w.spec_payload->>'worker_profile_release_sha256' = p.profile->>'worker_profile_release_sha256'
         AND w.spec_payload->>'model_profile_release_sha256' = p.profile->>'model_profile_release_sha256'
         AND w.spec_payload->>'worker_program_sha256' = p.profile->>'worker_program_sha256'
         AND w.spec_payload->>'engine_release_sha256' = p.profile->>'engine_release_sha256'
         AND w.spec_payload->>'output_schema_sha256' = p.profile->>'output_schema_sha256'
        WHERE w.tenant_id = $1::text::uuid AND w.installation_id = $2::text::uuid
          AND w.state = 'admitted'
          AND (w.lease_owner IS NULL OR w.lease_expires_at < date_trunc('second', now()))";

pub const HINT_LOST: &str = "read-only queue connection unavailable";

// Only transport loss or a cancelled read may quiesce the current generation.
// Missing scope rows, invalid restore state and permission errors are fatal.
fn read_error(error: postgres::Error, context: &'static str) -> &'static str {
    use postgres::error::SqlState;
    use std::error::Error;
    if error.is_closed()
        || matches!(
            error.code(),
            Some(
                &SqlState::ADMIN_SHUTDOWN
                    | &SqlState::CRASH_SHUTDOWN
                    | &SqlState::CONNECTION_FAILURE
                    | &SqlState::CONNECTION_EXCEPTION
                    | &SqlState::QUERY_CANCELED
            )
        )
        || (error.code().is_none() && error.source().is_some_and(|e| e.is::<std::io::Error>()))
    {
        HINT_LOST
    } else {
        context
    }
}

pub fn pending(client: &mut Client, plan: &Plan) -> Result<(u8, Option<String>)> {
    let mut tx = client
        .build_transaction()
        .read_only(true)
        .start()
        .map_err(|e| read_error(e, "read transaction failed"))?;
    let active = tx
        .query_one(ACTIVATED, &[])
        .map_err(|e| read_error(e, "restore verification failed"))?;
    if !active
        .try_get::<_, bool>(0)
        .map_err(|_| "restore status invalid")?
    {
        return Err("restore activation required");
    }
    tx.batch_execute("SET LOCAL ROLE eva_runtime")
        .map_err(|e| read_error(e, "scoped role unavailable"))?;
    let ids = tx
        .query_one(SCOPE, &[&plan.tenant, &plan.installation])
        .map_err(|e| read_error(e, "scope rejected"))?;
    if ids.try_get::<_, &str>(0).ok() != Some(plan.tenant.as_str())
        || ids.try_get::<_, &str>(1).ok() != Some(plan.installation.as_str())
    {
        return Err("scope mismatch");
    }
    let row = tx
        .query_one(READY, &[&plan.tenant, &plan.installation, &plan.selectors])
        .map_err(|e| read_error(e, "queue unavailable"))?;
    tx.commit()
        .map_err(|e| read_error(e, "read transaction lost"))?;
    Ok((
        u8::try_from(
            row.try_get::<_, i32>(0)
                .map_err(|_| "queue status invalid")?,
        )
        .map_err(|_| "queue mask invalid")?,
        row.try_get(1).map_err(|_| "queue generation invalid")?,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};
    #[test]
    fn cold_start_retries_only_transport_and_respects_cancellation() {
        use postgres::error::SqlState;
        use std::io::ErrorKind::ConnectionRefused;
        assert_eq!(
            classify(None, Some(ConnectionRefused)),
            "local database unavailable"
        );
        assert_eq!(
            classify(Some(&SqlState::CANNOT_CONNECT_NOW), None),
            "local database unavailable"
        );
        for code in [
            None,
            Some(&SqlState::INVALID_PASSWORD),
            Some(&SqlState::INVALID_CATALOG_NAME),
        ] {
            assert_eq!(classify(code, None), "local database connection rejected");
        }
        let mut waits = vec![];
        let mut attempts = 0;
        let result = retry_connect(
            6,
            || {
                attempts += 1;
                if attempts < 3 {
                    Err("local database unavailable")
                } else {
                    Ok(42)
                }
            },
            |d| {
                waits.push(d.as_millis());
                true
            },
        );
        assert_eq!(result, Ok(42));
        assert_eq!(waits, [200, 400]);
        assert_eq!(
            retry_connect::<()>(6, || Err("DSN metadata rejected"), |_| panic!()),
            Err("DSN metadata rejected")
        );
        let offline = || Err::<(), _>("local database unavailable");
        assert_eq!(retry_connect(1, offline, |_| panic!()), offline());
        assert_eq!(
            retry_connect(6, offline, |_| false),
            Err("startup interrupted")
        );
        assert_eq!(retry_connect(3, offline, |_| true), offline());
    }
    #[test]
    fn only_direct_local_hosts() {
        for uri in [
            "postgresql://127.0.0.1/eva",
            "postgresql+psycopg://u:p@127.0.0.1:5432/eva",
        ] {
            assert!(config(uri).is_ok());
        }
        for uri in [
            "postgresql://other/eva",
            "postgresql://127.0.0.1/eva?hostaddr=10.0.0.4",
            "postgresql://127.0.0.1,other/eva",
            "postgresql://127.0.0.1/eva?sslmode=require",
        ] {
            assert!(config(uri).is_err());
        }
    }

    #[test]
    fn bounded_private_file_only() {
        let path = std::env::temp_dir().join(format!("eva-dsn-{}", std::process::id()));
        let link = path.with_extension("link");
        File::options()
            .create_new(true)
            .write(true)
            .mode(0o600)
            .open(&path)
            .unwrap();
        fs::write(&path, "test").unwrap();
        assert_eq!(secret(&path).unwrap(), "test");
        symlink(&path, &link).unwrap();
        assert!(secret(&link).is_err());
        fs::write(&path, vec![0; MAX_SECRET as usize + 1]).unwrap();
        assert!(secret(&path).is_err());
        fs::write(&path, "test").unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o640)).unwrap();
        assert!(secret(&path).is_err());
        fs::remove_file(link).unwrap();
        fs::remove_file(path).unwrap();
    }
}
