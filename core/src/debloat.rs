use anyhow::{ensure, Context, Result};
use std::fs;
use std::path::{Path, PathBuf};
use walkdir::WalkDir;

pub fn directories(roots: &[PathBuf], patterns: &[String]) -> Result<()> {
    for pattern in patterns {
        ensure!(
            !pattern.is_empty() && !pattern.contains(['*', '?', '[', '\\']),
            "debloat glob or empty list entry requires legacy matcher"
        );
    }

    // Build the full plan before deleting anything. Preserve APPLIST priority
    // and pre-order traversal so deleting a parent also removes its descendants.
    let mut matches = vec![Vec::new(); patterns.len()];
    for root in roots {
        match root.symlink_metadata() {
            Ok(metadata) if metadata.is_dir() => {}
            Ok(_) => continue,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => continue,
            Err(err) => return Err(err.into()),
        }
        for entry in WalkDir::new(root).follow_root_links(false) {
            let entry = entry?;
            if entry.file_type().is_dir() {
                let name = entry
                    .file_name()
                    .to_str()
                    .context("non-UTF-8 debloat path")?;
                for (matches, pattern) in matches.iter_mut().zip(patterns) {
                    if name.contains(pattern) {
                        // A path with shell metacharacters needs legacy review before any deletion.
                        ensure!(
                            entry
                                .path()
                                .to_str()
                                .is_some_and(|s| !s.contains([' ', '\t', '\n', '*', '?', '['])),
                            "debloat match contains shell metacharacters"
                        );
                        matches.push(entry.path().to_owned());
                    }
                }
            }
        }
    }
    for path in matches.into_iter().flatten() {
        remove_dir(&path)?;
    }
    Ok(())
}

fn remove_dir(path: &Path) -> Result<()> {
    match fs::remove_dir_all(path) {
        Ok(()) => println!("Removing directory: {}", path.display()),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => return Err(err).with_context(|| format!("remove {}", path.display())),
    }
    Ok(())
}
