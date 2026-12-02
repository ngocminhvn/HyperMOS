use crate::image::u32le;
use anyhow::{ensure, Context, Result};
use std::collections::HashSet;
use std::fs::{self, File};
use std::io::Write;
use std::os::unix::fs::FileExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::thread;
use std::time::Instant;
use tempfile::{NamedTempFile, TempDir};

struct Partition {
    name: String,
    image: PathBuf,
    bytes: u64,
}

fn absent(path: &Path) -> Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(false),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(true),
        Err(err) => Err(err.into()),
    }
}

fn plan(root: &Path, names: &[String]) -> Result<Vec<Partition>> {
    let config = root.join("config");
    ensure!(
        absent(&config)? || config.symlink_metadata()?.is_dir(),
        "partition config path must be a directory"
    );
    let mut names_seen = HashSet::new();
    let mut parts = Vec::new();
    for name in names {
        ensure!(
            !name.is_empty() && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'),
            "invalid partition name {name}"
        );
        ensure!(names_seen.insert(name), "duplicate partition {name}");
        let image = root.join(format!("{name}.img"));
        let metadata = match fs::metadata(&image) {
            Ok(metadata) => metadata,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => continue,
            Err(err) => return Err(err.into()),
        };
        if !metadata.is_file() {
            continue;
        }
        let mut signature = [0; 4];
        File::open(&image)?.read_exact_at(&mut signature, 1024)?;
        ensure!(
            u32le(&signature, 0) == 0xe0f5_e1e2,
            "{name} is not raw EROFS"
        );
        ensure!(absent(&root.join(name))?, "{name} is already extracted");
        for suffix in ["fs_config", "file_contexts", "fs_options"] {
            ensure!(
                absent(&config.join(format!("{name}_{suffix}")))?,
                "{name} already has {suffix}"
            );
        }
        parts.push(Partition {
            name: name.clone(),
            image,
            bytes: metadata.len(),
        });
    }
    ensure!(!parts.is_empty(), "no raw EROFS partitions to extract");
    parts.sort_by_key(|part| std::cmp::Reverse(part.bytes));
    Ok(parts)
}

fn extract_one(root: &Path, extractor: &Path, part: &Partition, profile: bool) -> Result<()> {
    let started = Instant::now();
    let name = &part.name;
    let staging = TempDir::new_in(root)?;
    let status = Command::new(extractor)
        .args(["-x", "-i"])
        .arg(&part.image)
        .arg("-o")
        .arg(staging.path())
        .stdout(std::process::Stdio::null())
        .status()
        .with_context(|| format!("start EROFS extractor for {name}"))?;
    ensure!(
        status.success(),
        "EROFS extractor failed for {name} ({status})"
    );
    let partition = staging.path().join(name);
    ensure!(
        partition.symlink_metadata()?.is_dir(),
        "missing extracted {name} directory"
    );

    let config = staging.path().join("config");
    let mut entries = Vec::new();
    for entry in fs::read_dir(&config)? {
        let entry = entry?;
        let output_name = entry.file_name();
        let path = entry.path();
        ensure!(
            entry.file_type()?.is_file()
                && output_name.to_str().is_some_and(|entry| {
                    entry
                        .strip_prefix(name)
                        .is_some_and(|suffix| suffix.starts_with('_'))
                }),
            "unexpected staged EROFS metadata: {}",
            path.display()
        );
        let dest = root.join("config").join(&output_name);
        ensure!(absent(&dest)?, "refusing to overwrite {}", dest.display());
        if output_name
            .to_str()
            .is_some_and(|entry| entry.ends_with("_fs_options"))
        {
            let source_prefix = staging.path().to_str().context("non-UTF-8 staging path")?;
            let target_prefix = root.to_str().context("non-UTF-8 workspace path")?;
            let options = fs::read_to_string(&path)?.replace(source_prefix, target_prefix);
            fs::write(&path, options)?;
        }
        entries.push((path, dest));
    }
    for suffix in ["fs_config", "file_contexts"] {
        ensure!(
            config.join(format!("{name}_{suffix}")).is_file(),
            "missing {name}_{suffix}"
        );
    }
    for (source, dest) in entries {
        fs::rename(source, dest)?;
    }
    fs::rename(partition, root.join(name))?;
    fs::remove_file(&part.image)?;
    println!("[UNPACK] - File {name}.img extracted.");
    if profile {
        println!("[TIME] Unpack {name}: {} ms", started.elapsed().as_millis());
    }
    Ok(())
}

pub fn extract(
    root: &Path,
    extractor: &Path,
    names: &[String],
    requested: usize,
    probe: bool,
) -> Result<()> {
    let parts = plan(root, names)?;
    if probe {
        return Ok(());
    }
    fs::create_dir_all(root.join("config"))?;
    let available = thread::available_parallelism().map_or(1, usize::from);
    let jobs = requested.clamp(1, 4).min(available).min(parts.len());
    let profile = std::env::var("HYPERMOS_PROFILE_STAGES").is_ok_and(|value| value == "1");
    let next = AtomicUsize::new(0);
    let failed = AtomicBool::new(false);
    println!(
        "[UNPACK] - Extracting {} raw EROFS partitions with {jobs} workers",
        parts.len()
    );
    thread::scope(|scope| -> Result<()> {
        let workers: Vec<_> = (0..jobs)
            .map(|_| {
                scope.spawn(|| -> Result<()> {
                    while !failed.load(Ordering::Relaxed) {
                        let Some(part) = parts.get(next.fetch_add(1, Ordering::Relaxed)) else {
                            break;
                        };
                        if let Err(err) = extract_one(root, extractor, part, profile) {
                            failed.store(true, Ordering::Relaxed);
                            return Err(err);
                        }
                    }
                    Ok(())
                })
            })
            .collect();
        let mut result = Ok(());
        for worker in workers {
            let current = worker
                .join()
                .unwrap_or_else(|_| Err(anyhow::anyhow!("EROFS worker panicked")));
            if result.is_ok() {
                result = current;
            }
        }
        result
    })?;
    let mut order = NamedTempFile::new_in(root)?;
    for part in parts {
        writeln!(order, "{}", part.name)?;
    }
    order.persist(root.join(".pack-order"))?;
    Ok(())
}
