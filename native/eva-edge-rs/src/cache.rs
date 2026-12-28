//! Linux appliance only. Fail closed if a service changes or a reading is incomplete.
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, OpenOptions},
    io::{self, Error, Result, Write},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process::Command,
};

const ROOT: &str = "/sys/fs/cgroup/system.slice";
const MIB: u64 = 1 << 20;
const TRIGGER: u64 = 2550;
const UNITS: [&str; 3] = [
    "eva2-local-core.service",
    "eva2-local-worker.service",
    "eva2-appliance-wizard.service",
];
const INSPECT: &str = r#"{{.Id}} {{.Name}} {{.State.Health.Status}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.State.Pid}}"#;
const IDLE: &str = concat!(
    "BEGIN READ ONLY; SET LOCAL statement_timeout = '4s';",
    include_str!("idle.sql"),
    "ROLLBACK;"
);

fn require(ok: bool, message: &'static str) -> Result<()> {
    if ok {
        Ok(())
    } else {
        Err(Error::other(message))
    }
}

fn read(path: impl AsRef<Path>) -> Result<String> {
    Ok(fs::read_to_string(path)?.trim().to_owned())
}

fn number(value: &str) -> Result<u64> {
    value.parse().map_err(|_| Error::other("invalid counter"))
}

fn docker(args: &[&str]) -> Result<String> {
    let output = Command::new("/usr/bin/timeout")
        .args(["-k", "1", "10", "/usr/bin/docker"])
        .args(args)
        .output()?;
    require(output.status.success(), "docker request failed")?;
    Ok(String::from_utf8(output.stdout)
        .map_err(Error::other)?
        .trim()
        .to_owned())
}

fn identity(service: &str, row: &str) -> Result<(String, u32)> {
    let parts: Vec<_> = row.split(' ').collect();
    require(
        parts.len() == 6
            && parts[0].len() == 64
            && parts[0]
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
            && parts[1] == format!("/eva2-local-{service}")
            && parts[2..5] == ["healthy", "eva2-local", service],
        "wrong container or health",
    )?;
    let pid = parts[5].parse::<u32>().map_err(Error::other)?;
    require(
        pid > 0 && pid.to_string() == parts[5],
        "invalid container pid",
    )?;
    Ok((parts[0].to_owned(), pid))
}

fn check_group(proc: &Path, scope: &str) -> Result<()> {
    require(
        read(proc.join("cgroup"))? == format!("0::/system.slice/{scope}"),
        "unexpected process scope",
    )
}

fn container(service: &str) -> Result<(String, String)> {
    let row = docker(&[
        "inspect",
        "--type",
        "container",
        "--format",
        INSPECT,
        &format!("eva2-local-{service}"),
    ])?;
    let (cid, pid) = identity(service, &row)?;
    let scope = format!("docker-{cid}.scope");
    check_group(&PathBuf::from(format!("/proc/{pid}")), &scope)?;
    Ok((cid, scope))
}

fn members(path: &Path) -> Result<BTreeSet<u32>> {
    let mut ids = BTreeSet::new();
    for field in read(path)?.split_whitespace() {
        let pid = field.parse::<u32>().map_err(Error::other)?;
        require(pid != 0 && ids.insert(pid), "invalid or duplicate pid")?;
    }
    require(!ids.is_empty(), "unit not ready")?;
    Ok(ids)
}

fn field<'a>(status: &'a str, key: &str) -> Result<&'a str> {
    status
        .lines()
        .find_map(|s| s.strip_prefix(key))
        .map(str::trim)
        .ok_or_else(|| Error::other("missing process field"))
}

fn threads(proc: &Path) -> Result<BTreeSet<PathBuf>> {
    fs::read_dir(proc.join("task"))?
        .map(|e| e.map(|v| v.path()))
        .collect()
}

fn busy() -> Error {
    Error::from(io::ErrorKind::WouldBlock)
}

fn helpers(proc: &Path, scope: &str, parents: &BTreeMap<u32, u32>) -> Result<()> {
    let root = *parents
        .iter()
        .find(|(_, p)| **p == 1)
        .ok_or_else(|| Error::other("missing root"))?
        .0;
    require(
        root != 1
            && parents
                .iter()
                .all(|(&pid, &ppid)| pid == root || ppid == root),
        "unexpected process tree",
    )?;
    let parent = proc.join(root.to_string());
    if scope == UNITS[1] && read(parent.join("comm"))? == "eva-worker-rs" {
        return Err(busy());
    }
    require(scope == UNITS[2], "unexpected helper")?;
    let mut python = false;
    for &pid in parents.keys().filter(|&&id| id != root) {
        let child = proc.join(pid.to_string());
        let name = read(child.join("comm"))?;
        if name == "codex" {
            continue;
        }
        require(
            matches!(name.as_str(), "python" | "python3")
                || name
                    .strip_prefix("python3.")
                    .is_some_and(|v| !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit())),
            "unexpected wizard helper",
        )?;
        let a = fs::metadata(parent.join("exe"))?;
        let b = fs::metadata(child.join("exe"))?;
        require(
            (a.dev(), a.ino()) == (b.dev(), b.ino()),
            "unknown interpreter",
        )?;
        python = true;
    }
    if python || parents.len() != 2 {
        return Err(busy());
    }
    let child = proc.join(
        parents
            .keys()
            .find(|&&id| id != root)
            .ok_or_else(busy)?
            .to_string(),
    );
    let tasks = threads(&child)?;
    for task in &tasks {
        if field(&read(task.join("status"))?, "State:")?
            .split_whitespace()
            .next()
            != Some("S")
        {
            return Err(busy());
        }
    }
    if tasks.is_empty() || tasks != threads(&child)? {
        return Err(busy());
    }
    Ok(())
}

fn rss(root: &Path, proc: &Path, scope: &str, api: bool) -> Result<u64> {
    let file = root.join(scope).join("cgroup.procs");
    let ids = members(&file)?;
    let mut parents = BTreeMap::new();
    let mut total = 0u64;
    let mut count = 0;
    for &pid in &ids {
        let p = proc.join(pid.to_string());
        if api && read(p.join("comm"))? != "hindsight-api" {
            continue;
        }
        check_group(&p, scope)?;
        let status = read(p.join("status"))?;
        let kb = number(
            field(&status, "VmRSS:")?
                .strip_suffix(" kB")
                .ok_or_else(|| Error::other("invalid RSS"))?,
        )?;
        total = total
            .checked_add(kb)
            .ok_or_else(|| Error::other("RSS overflow"))?;
        count += 1;
        if !api && ids.len() > 1 {
            parents.insert(
                pid,
                field(&status, "PPid:")?
                    .parse::<u32>()
                    .map_err(Error::other)?,
            );
        }
    }
    require(!api || count == 1, "expected one Hindsight API process")?;
    if !parents.is_empty() {
        helpers(proc, scope, &parents)?
    }
    require(members(&file)? == ids, "service membership changed")?;
    total
        .checked_mul(1024)
        .ok_or_else(|| Error::other("invalid RSS"))
}

struct Sample {
    current: u64,
    inactive: u64,
    swap: u64,
    request: u64,
}
fn sample(dir: &Path, active: bool) -> Result<Sample> {
    let mut stats = BTreeMap::new();
    let text = read(dir.join("memory.stat"))?;
    for line in text.lines() {
        let (key, value) = line
            .split_once(' ')
            .ok_or_else(|| Error::other("invalid stat"))?;
        require(
            stats.insert(key, number(value)?).is_none(),
            "duplicate stat",
        )?;
    }
    let get = |key: &str| {
        stats
            .get(key)
            .copied()
            .ok_or_else(|| Error::other("missing stat"))
    };
    let inactive = get("inactive_file")?;
    let mut room = get("file")?;
    for k in ["shmem", "file_mapped", "file_dirty", "file_writeback"] {
        room = room.saturating_sub(get(k)?)
    }
    if active {
        room = room.saturating_sub(inactive)
    }
    let amount = (room / MIB).saturating_sub(128).min(320);
    let swap = number(&read(dir.join("memory.swap.current"))?)?;
    Ok(Sample {
        current: number(&read(dir.join("memory.current"))?)?,
        inactive,
        swap,
        request: if amount >= 64 && swap == 0 { amount } else { 0 },
    })
}

fn pressure(dir: &Path) -> Result<bool> {
    let (_, h) = container("hindsight")?;
    let db = sample(dir, true)?;
    require(db.current > db.inactive, "missing database accounting")?;
    let mut total = db.current - db.inactive;
    for unit in UNITS.into_iter().chain([h.as_str()]) {
        match rss(Path::new(ROOT), Path::new("/proc"), unit, unit == h) {
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                println!("Eva helper busy, skipped");
                return Ok(false);
            }
            result => {
                total = total
                    .checked_add(result?)
                    .ok_or_else(|| Error::other("total overflow"))?
            }
        }
    }
    println!(
        "Eva working set estimate {} MiB, trigger {TRIGGER} MiB",
        total / MIB
    );
    Ok(total / MIB >= TRIGGER)
}

pub fn run(args: &[String]) -> Result<()> {
    let mut apply = false;
    let mut auto = false;
    for a in args {
        match a.as_str() {
            "--apply" => apply = true,
            "--if-needed" => auto = true,
            _ => return Err(Error::other("usage: cache-check [--if-needed] [--apply]")),
        }
    }
    let (cid, scope) = container("postgres")?;
    let dir = Path::new(ROOT).join(&scope);
    let before = sample(&dir, auto)?;
    println!(
        "PostgreSQL cgroup {} MiB, swap {} bytes, candidate {} MiB",
        before.current / MIB,
        before.swap,
        before.request
    );
    if (auto && !pressure(&dir)?) || !apply || before.request == 0 {
        return Ok(());
    }
    match docker(&[
        "exec",
        &cid,
        "psql",
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "eva2",
        "-c",
        IDLE,
    ])?
    .as_str()
    {
        "t" => (),
        "f" if auto => {
            println!("Eva busy, skipped");
            return Ok(());
        }
        _ => return Err(Error::other("database or Eva still busy")),
    }
    if auto && !pressure(&dir)? {
        return Ok(());
    }
    require(container("postgres")? == (cid, scope), "database changed")?;
    let amount = before.request.min(sample(&dir, auto)?.request);
    if amount == 0 {
        return Ok(());
    }
    let mut f = OpenOptions::new()
        .write(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(dir.join("memory.reclaim"))?;
    let request = format!("{amount}M swappiness=0\n");
    match f.write(request.as_bytes()) {
        Err(e) if e.kind() == io::ErrorKind::WouldBlock => println!("Partial reclaim, no retry"),
        res => require(res? == request.len(), "short reclaim write, no retry")?,
    }
    let after = sample(&dir, false)?;
    println!(
        "After request of {amount} MiB, cgroup {} MiB, swap {} bytes",
        after.current / MIB,
        after.swap
    );
    Ok(())
}

// PSS divides shared pages between processes. Never add cgroup counters
// to it: those also account for mapped files, kernel memory and page cache.
fn pss(root: &Path, proc: &Path, scope: &str) -> Result<(u64, usize)> {
    let path = root.join(scope).join("cgroup.procs");
    let ids = members(&path)?;
    let mut total = 0u64;
    for pid in &ids {
        let p = proc.join(pid.to_string());
        check_group(&p, scope)?;
        let text = read(p.join("smaps_rollup"))?;
        let kib = number(
            field(&text, "Pss:")?
                .strip_suffix(" kB")
                .ok_or_else(|| Error::other("invalid PSS"))?,
        )?;
        total = total
            .checked_add(kib)
            .ok_or_else(|| Error::other("PSS overflow"))?;
        check_group(&p, scope)?;
    }
    require(
        members(&path)? == ids,
        "processes changed, repeat measurement",
    )?;
    Ok((total, ids.len()))
}

pub fn report() -> Result<()> {
    let root = Path::new(ROOT);
    let mut groups = BTreeMap::new();
    for entry in fs::read_dir(root)? {
        let name = entry?.file_name().to_string_lossy().into_owned();
        if (name.starts_with("eva2-") || name == "eva-programming.service")
            && name.ends_with(".service")
        {
            groups.insert(name.trim_end_matches(".service").to_owned(), name);
        }
    }
    for unit in UNITS {
        require(
            groups.contains_key(unit.trim_end_matches(".service")),
            "required unit missing",
        )?;
    }
    for service in ["postgres", "hindsight"] {
        let (_, scope) = container(service)?;
        require(
            groups
                .insert(format!("eva2-local-{service}"), scope)
                .is_none(),
            "duplicate service",
        )?;
    }
    let mut report = BTreeMap::new();
    let mut total = 0u64;
    for (name, scope) in groups {
        let (kib, n) = pss(root, Path::new("/proc"), &scope)?;
        let stats = sample(&root.join(scope), false)?;
        total = total
            .checked_add(kib)
            .ok_or_else(|| Error::other("PSS overflow"))?;
        report.insert(
            name,
            serde_json::json!({"processes":n,"pss_kib":kib,"cgroup_kib":stats.current/1024,
            "inactive_file_kib":stats.inactive/1024,"swap_kib":stats.swap/1024}),
        );
    }
    println!(
        "{}",
        serde_json::json!({"services":report,"total_pss_kib":total})
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let path = std::env::temp_dir().join(format!(
                "eva-cache-{}-{:?}",
                std::process::id(),
                std::thread::current().id()
            ));
            fs::create_dir(&path).unwrap();
            Self(path)
        }
        fn put(&self, file: &str, v: impl AsRef<[u8]>) {
            let path = self.0.join(file);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, v).unwrap();
        }
        fn group(&self, unit: &str, ids: &str) {
            self.put(&format!("{unit}/cgroup.procs"), ids);
            for (i, pid) in ids.split_whitespace().enumerate() {
                self.put(&format!("{pid}/cgroup"), format!("0::/system.slice/{unit}"));
                self.put(
                    &format!("{pid}/status"),
                    format!(
                        "VmRSS:\t20 kB\nPPid:\t{}\n",
                        if i == 0 { "1" } else { "10" }
                    ),
                );
            }
        }
        fn usage(&self, index: usize) -> Result<u64> {
            rss(&self.0, &self.0, UNITS[index], false)
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }
    #[test]
    fn proportional_memory_includes_helpers_and_ignores_rss() {
        let f = Fixture::new();
        f.group(UNITS[2], "10 20");
        f.put(
            "10/smaps_rollup",
            "Rss: 150 kB\nPss: 100 kB\nPss_Anon: 90 kB",
        );
        assert!(pss(&f.0, &f.0, UNITS[2]).is_err());
        f.put("20/smaps_rollup", "Rss: 105 kB\nPss: 55 kB");
        assert_eq!(pss(&f.0, &f.0, UNITS[2]).unwrap(), (155, 2));
    }

    #[test]
    fn only_exact_healthy_service() {
        let row = format!(
            "{} /eva2-local-postgres healthy eva2-local postgres 235",
            "c".repeat(64)
        );
        assert_eq!(identity("postgres", &row).unwrap().1, 235);
        for bad in ["unhealthy", "starting", "healthy healthy"] {
            assert!(identity("postgres", &row.replace("healthy", bad)).is_err());
        }
        assert!(identity("hindsight", &row).is_err());
        assert!(identity("postgres", &row.replace("235", "0")).is_err());
        assert!(run(&["--appl".into()]).is_err());
    }
    #[test]
    fn reserve_cap_inactive_swap_and_missing_data() {
        let f = Fixture::new();
        f.put("memory.current", "1024000000");
        f.put("memory.swap.current", "0");
        f.put("memory.stat", "file 555");
        assert!(sample(&f.0, true).is_err());
        for (size, expected) in [(0, 0), (231, 0), (232, 64), (300, 132), (999, 320)] {
            f.put("memory.stat",format!("file {}\nshmem {}\nfile_mapped {}\nfile_dirty {}\nfile_writeback {}\ninactive_file {}\n",size*MIB,10*MIB,10*MIB,10*MIB,10*MIB,100*MIB));
            assert_eq!(sample(&f.0, false).unwrap().request, expected);
            if size == 300 {
                assert_eq!(sample(&f.0, true).unwrap().request, 0);
            }
        }
        f.put("memory.swap.current", "1");
        assert_eq!(sample(&f.0, false).unwrap().request, 0);
    }
    #[test]
    fn refuse_foreign_process_duplicate_and_executor() {
        let f = Fixture::new();
        f.group(UNITS[1], "10 20");
        f.put("10/comm", "eva-worker-rs");
        assert_eq!(f.usage(1).unwrap_err().kind(), io::ErrorKind::WouldBlock);
        f.group(UNITS[0], "10 10");
        assert!(f.usage(0).is_err());
        assert!(f.usage(1).is_err());
        f.group(UNITS[0], "10");
        assert_eq!(f.usage(0).unwrap(), 20480);
    }
    #[test]
    fn wizard_only_one_sleeping_helper() {
        let f = Fixture::new();
        f.group(UNITS[2], "10 20");
        f.put("20/comm", "codex");
        f.put("20/task/20/status", "State:\tS (sleeping)");
        assert_eq!(f.usage(2).unwrap(), 40960);
        f.put("20/task/21/status", "State:\tR (running)");
        assert!(f.usage(2).is_err());
        f.put("20/comm", "python3.12");
        f.put("10/exe", "");
        fs::hard_link(f.0.join("10/exe"), f.0.join("20/exe")).unwrap();
        assert_eq!(f.usage(2).unwrap_err().kind(), io::ErrorKind::WouldBlock);
        f.group(UNITS[2], "10 20 30");
        f.put("30/comm", "other");
        assert_eq!(f.usage(2).unwrap_err().kind(), io::ErrorKind::Other);
    }
}
