use anyhow::{Context, Result};
use regex::{Regex, RegexSet};
use std::collections::{BTreeMap, HashMap};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, BufWriter, Write};
use std::path::Path;
use tempfile::NamedTempFile;
use walkdir::WalkDir;

const SYSTEM: &str = "u:object_r:system_file:s0";
const VENDOR: &str = "u:object_r:vendor_file:s0";
const LIB: &str = "u:object_r:system_lib_file:s0";
const RULES: &[(&str, &str)] = &[
    (r"^(/.*)?/lost\+found", "u:object_r:rootfs:s0"),
    (r"^(/system)?/system/lib(64)?(/.*)?", LIB),
    (r"^/system/lib(64)?(/.*)?", LIB),
    (r"^/system_ext/lib(64)?(/.*)?", LIB),
    (r"^/product/lib(64)?(/.*)?", LIB),
    (r"^/odm(/.*)?", VENDOR),
    (r"^/vendor(/.*)?", VENDOR),
    (r"^/product(/.*)?", SYSTEM),
    (r"^/system_ext(/.*)?", SYSTEM),
    (r"^/mi_ext(/.*)?", SYSTEM),
    (r"^/system(/.*)?", SYSTEM),
    (r"^/oem(/.*)?", "u:object_r:oemfs:s0"),
    (r"^/system_dlkm(/.*)?", "u:object_r:system_dlkm_file:s0"),
    (r"^/vendor_dlkm(/.*)?", "u:object_r:vendor_dlkm_file:s0"),
    (r"^/odm_dlkm(/.*)?", "u:object_r:odm_dlkm_file:s0"),
];

fn optional_lines(path: &Path) -> Result<Vec<String>> {
    match File::open(path) {
        Ok(file) => Ok(BufReader::new(file)
            .lines()
            .collect::<std::io::Result<_>>()?),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => Ok(Vec::new()),
        Err(err) => Err(err.into()),
    }
}

fn context_key(path: &str) -> String {
    // Match Python re.escape plus the legacy exception for hyphens.
    let mut result = String::with_capacity(path.len());
    for c in path.chars() {
        if "()[]{}?*+|^$\\.&~# \t\n\r\x0b\x0c".contains(c) {
            result.push('\\');
        }
        result.push(c);
    }
    result
}

fn stage(path: &Path, entries: &BTreeMap<String, String>) -> Result<NamedTempFile> {
    let dir = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut temp = NamedTempFile::new_in(dir)?;
    {
        let mut writer = BufWriter::new(temp.as_file_mut());
        for (path, value) in entries {
            writeln!(writer, "{path} {value}")?;
        }
        writer.flush()?;
    }
    // Preserve permissions for existing config files as in the legacy writer.
    if let Ok(metadata) = fs::metadata(path) {
        temp.as_file().set_permissions(metadata.permissions())?;
    }
    Ok(temp)
}

pub fn generate(root: &Path, config: &Path, contexts: &Path) -> Result<()> {
    let name = root
        .file_name()
        .and_then(|s| s.to_str())
        .context("invalid partition directory")?;
    anyhow::ensure!(root.is_dir(), "partition directory is missing");
    let prefix = format!("/{name}");
    let fallback = match name {
        "vendor" | "odm" => VENDOR,
        "oem" => "u:object_r:oemfs:s0",
        "system_dlkm" => "u:object_r:system_dlkm_file:s0",
        "vendor_dlkm" => "u:object_r:vendor_dlkm_file:s0",
        "odm_dlkm" => "u:object_r:odm_dlkm_file:s0",
        _ => SYSTEM,
    };
    let mut fs_db = HashMap::new();
    for line in optional_lines(config)? {
        let mut fields = line.split_whitespace();
        if let Some(key) = fields.next() {
            let values: Vec<_> = fields.collect();
            if values.len() >= 3 {
                fs_db.insert(key.to_owned(), values.join(" "));
            }
        }
    }
    let mut ctx_db = HashMap::new();
    for line in optional_lines(contexts)? {
        if !line.starts_with('#') {
            let mut fields = line.split_whitespace();
            if let (Some(key), Some(value)) = (fields.next(), fields.next()) {
                ctx_db.insert(key.replace(r"\@", "@"), value.to_owned());
            }
        }
    }

    let rules = RegexSet::new(RULES.iter().map(|(expression, _)| *expression))?;
    let hidl = Regex::new(r"\.hardware\.([^@]+)@")?;
    let aidl = Regex::new(r"\.hardware\.([^-]+)-service")?;
    let mut fs_out = BTreeMap::new();
    let mut ctx_out = BTreeMap::new();
    let mut record = |path: &str, is_dir: bool, source: Option<&Path>| -> Result<()> {
        let key = if path == "/" {
            path
        } else {
            path.trim_start_matches('/')
        };
        if !fs_out.contains_key(key) {
            let value = if let Some(entry) = fs_db.get(key) {
                entry.clone()
            } else {
                let bin = key.split('/').any(|part| part == "bin" || part == "xbin");
                let gid = if bin { 2000 } else { 0 };
                let mode = if is_dir && key.contains("lost+found") {
                    "0700"
                } else if is_dir || bin {
                    "0755"
                } else if key.ends_with(".sh") {
                    "0750"
                } else {
                    "0644"
                };
                let mut value = format!("0 {gid} {mode}");
                if let Some(source) = source {
                    let target = fs::read_link(source)?;
                    let target = target.to_str().context("non-UTF-8 symlink target")?;
                    value.push(' ');
                    value.push_str(target);
                }
                value
            };
            fs_out.insert(key.to_owned(), value);
        }
        let key = context_key(path);
        ctx_out.entry(key.clone()).or_insert_with(|| {
            if let Some(context) = ctx_db.get(&key) {
                return context.clone();
            }
            if let Some(index) = rules.matches(path).into_iter().next() {
                return RULES[index].1.to_owned();
            }
            if path.contains("/bin/hw/") {
                if let Some(caps) = hidl.captures(path).or_else(|| aidl.captures(path)) {
                    return format!(
                        "u:object_r:hal_{}_default_exec:s0",
                        caps[1].replace('.', "_")
                    );
                }
            }
            fallback.to_owned()
        });
        Ok(())
    };

    // The physical lost+found directory, if present, supersedes the virtual
    // record in Python. Both have identical default metadata when it is a directory.
    for path in [
        "/".to_owned(),
        "/lost+found".to_owned(),
        prefix.clone(),
        format!("{prefix}/"),
    ] {
        record(&path, true, None)?;
    }
    if root.join("lost+found").symlink_metadata().is_err() {
        record(&format!("{prefix}/lost+found"), true, None)?;
    }
    for entry in WalkDir::new(root).min_depth(1).follow_links(false) {
        let entry = entry?;
        let relative = entry
            .path()
            .strip_prefix(root)?
            .to_str()
            .context("non-UTF-8 Android path")?;
        anyhow::ensure!(
            !relative.contains('\\'),
            "backslash in Android path requires legacy tool"
        );
        let ty = entry.file_type();
        let link = ty.is_symlink();
        let is_dir = ty.is_dir() || (link && entry.path().is_dir());
        record(
            &format!("{prefix}/{relative}"),
            is_dir,
            (link && !is_dir).then_some(entry.path()),
        )?;
    }
    ctx_out
        .entry(format!("{prefix}(/.*)?"))
        .or_insert_with(|| fallback.to_owned());
    let config_temp = stage(config, &fs_out)?;
    let context_temp = stage(contexts, &ctx_out)?;
    config_temp.persist(config)?;
    context_temp.persist(contexts)?;
    println!(
        "{name}: {} fs_config entries, {} file_contexts entries",
        fs_out.len(),
        ctx_out.len()
    );
    Ok(())
}
