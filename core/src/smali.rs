use anyhow::{ensure, Result};
use std::fs;
use std::io::Write;
use std::path::Path;
use tempfile::NamedTempFile;

pub fn replace(
    path: &Path,
    search: &str,
    replacement: &str,
    expected: Option<usize>,
) -> Result<()> {
    ensure!(
        !search.is_empty()
            && !replacement.is_empty()
            && search != replacement
            && !search.contains('\n')
            && !replacement.contains('\n')
            && !replacement.contains(search),
        "invalid literal Smali edit"
    );
    let metadata = fs::symlink_metadata(path)?;
    ensure!(metadata.is_file(), "Smali input must be a regular file");
    let text = fs::read_to_string(path)?;
    let line_count = text.lines().filter(|line| line.contains(search)).count();
    let matches = text.matches(search).count();
    ensure!(
        matches != 0,
        "no matching Smali instruction (patch may already be applied)"
    );
    ensure!(
        matches == line_count,
        "more than one matching Smali instruction on a line"
    );
    if let Some(expected) = expected {
        ensure!(
            matches == expected,
            "expected {expected} Smali matches, found {matches}"
        );
    }
    let before = text
        .lines()
        .filter(|line| line.contains(replacement))
        .count();
    let result = text.replace(search, replacement);
    let after = result
        .lines()
        .filter(|line| line.contains(replacement))
        .count();
    ensure!(
        after.checked_sub(before) == Some(matches),
        "edited Smali match count is inconsistent"
    );
    let dir = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut temp = NamedTempFile::new_in(dir)?;
    temp.write_all(result.as_bytes())?;
    temp.as_file().set_permissions(metadata.permissions())?;
    temp.persist(path)?;
    println!("{matches} Smali instructions updated");
    Ok(())
}
