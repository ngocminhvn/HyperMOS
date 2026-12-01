use crate::image::{u16le, u32le, Image, BUFFER_SIZE};
use anyhow::{ensure, Context, Result};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use walkdir::WalkDir;

#[derive(Clone, Copy, clap::ValueEnum)]
pub enum Filesystem {
    Ext4,
    Erofs,
}

fn filesystem(image: &Image, kind: Filesystem) -> Result<()> {
    let mut sb = [0; 1024];
    image.read_at(1024, &mut sb)?;
    let (blocks, shift) = match kind {
        Filesystem::Ext4 => {
            ensure!(u16le(&sb, 56) == 0xef53, "invalid EXT4 superblock magic");
            let extra = u32le(&sb, 96) & 0x80 != 0;
            let blocks = u64::from(u32le(&sb, 4))
                | if extra {
                    u64::from(u32le(&sb, 336)) << 32
                } else {
                    0
                };
            let shift = u32le(&sb, 24);
            ensure!(shift <= 6, "invalid EXT4 block size");
            (blocks, 10 + shift)
        }
        Filesystem::Erofs => {
            ensure!(
                u32le(&sb, 0) == 0xe0f5_e1e2,
                "invalid EROFS superblock magic"
            );
            let extra = u32le(&sb, 80) & 0x80 != 0;
            let blocks = u64::from(u32le(&sb, 36))
                | if extra {
                    u64::from(u16le(&sb, 14)) << 32
                } else {
                    0
                };
            let shift = sb[12];
            ensure!((9..=16).contains(&shift), "invalid EROFS block size");
            (blocks, u32::from(shift))
        }
    };
    let size = blocks
        .checked_mul(1 << shift)
        .context("filesystem size overflow")?;
    ensure!(
        size > 0 && size <= image.len,
        "filesystem exceeds image bounds or is empty"
    );
    Ok(())
}

pub fn image(
    path: &Path,
    limit: Option<u64>,
    expected_sha: Option<&str>,
    format: Option<Filesystem>,
) -> Result<()> {
    ensure!(
        fs::symlink_metadata(path)?.is_file(),
        "image must be a regular file"
    );
    let image = Image::open(&[path.to_owned()], true)?;
    ensure!(image.len >= 4096, "image is smaller than 4096 bytes");
    if let Some(limit) = limit {
        ensure!(
            image.len <= limit,
            "expanded image {} exceeds {limit} bytes",
            image.len
        );
    }
    if let Some(format) = format {
        filesystem(&image, format)?;
    }
    if let Some(expected_sha) = expected_sha {
        ensure!(
            expected_sha.len() == 64 && expected_sha.bytes().all(|b| b.is_ascii_hexdigit()),
            "expected SHA256 must have 64 hex digits"
        );
        let mut sha = Sha256::new();
        std::io::copy(&mut File::open(path)?, &mut sha)?;
        ensure!(
            format!("{:x}", sha.finalize()).eq_ignore_ascii_case(expected_sha),
            "SHA256 mismatch"
        );
    }
    println!(
        "{}: {} bytes ({})",
        path.display(),
        image.len,
        if image.sparse { "sparse" } else { "raw" }
    );
    Ok(())
}

fn dex_header(header: &[u8; 112], available: u64) -> Result<u64> {
    ensure!(
        &header[..4] == b"dex\n" && header[4..7].iter().all(u8::is_ascii_digit) && header[7] == 0,
        "invalid DEX magic"
    );
    let size = u64::from(u32le(header, 32));
    let header_size = u64::from(u32le(header, 36));
    ensure!(
        header_size == if &header[4..7] == b"041" { 120 } else { 112 },
        "invalid DEX header size"
    );
    ensure!(
        size >= header_size && size <= available,
        "truncated or inconsistent DEX size"
    );
    ensure!(u32le(header, 40) == 0x1234_5678, "invalid DEX endian tag");
    Ok(size)
}

pub fn dex(path: &Path) -> Result<()> {
    let mut file = File::open(path)?;
    let len = file.metadata()?.len();
    let mut remaining = len;
    ensure!(len >= 112, "truncated DEX");
    while remaining != 0 {
        let mut header = [0; 112];
        file.read_exact(&mut header)?;
        let size = dex_header(&header, remaining)?;
        if &header[4..7] != b"041" {
            ensure!(
                size == remaining && len == remaining,
                "unexpected trailing DEX bytes"
            );
        } else {
            let mut extension = [0; 8];
            file.read_exact(&mut extension)?;
            ensure!(
                u64::from(u32le(&extension, 0)) == len
                    && u64::from(u32le(&extension, 4)) == len - remaining,
                "inconsistent DEX container"
            );
        }
        remaining -= size;
        file.seek(SeekFrom::Start(len - remaining))?;
    }
    println!("{}: DEX headers valid", path.display());
    Ok(())
}

pub fn archive(path: &Path) -> Result<()> {
    let file = File::open(path)?;
    let mut archive = zip::ZipArchive::new(file)?;
    let apk = path
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("apk"));
    let mut manifest = false;
    let mut names = HashSet::new();
    let mut buf = vec![0; BUFFER_SIZE];
    for i in 0..archive.len() {
        let mut member = archive.by_index(i)?;
        let name = member.name().to_owned();
        ensure!(names.insert(name.clone()), "duplicate archive entry {name}");
        manifest |= name == "AndroidManifest.xml" && member.size() > 0;
        let expected = member.crc32();
        let size = member.size();
        let mut crc = crc32fast::Hasher::new();
        let mut read = 0u64;
        // APK/JAR CRC covers the entire DEX container. Check each embedded
        // header along the way without inflating the entry to a scratch file.
        let embedded_dex = name
            .strip_suffix(".dex")
            .and_then(|name| name.strip_prefix("classes"))
            .is_some_and(|number| number.bytes().all(|b| b.is_ascii_digit()));
        if embedded_dex {
            ensure!(size >= 112, "truncated embedded DEX ({name})");
            while read < size {
                let mut header = [0; 112];
                member.read_exact(&mut header)?;
                let dex_size = dex_header(&header, size - read)
                    .with_context(|| format!("archive member {name}"))?;
                crc.update(&header);
                let mut consumed = header.len() as u64;
                if &header[4..7] == b"041" {
                    let mut extension = [0; 8];
                    member.read_exact(&mut extension)?;
                    ensure!(
                        u64::from(u32le(&extension, 0)) == size
                            && u64::from(u32le(&extension, 4)) == read,
                        "inconsistent DEX container ({name})"
                    );
                    crc.update(&extension);
                    consumed += extension.len() as u64;
                } else {
                    ensure!(
                        read == 0 && dex_size == size,
                        "unexpected trailing DEX bytes ({name})"
                    );
                }
                let mut rest = dex_size - consumed;
                while rest > 0 {
                    let count = rest.min(buf.len() as u64) as usize;
                    member.read_exact(&mut buf[..count])?;
                    crc.update(&buf[..count]);
                    rest -= count as u64;
                }
                read += dex_size;
            }
        }
        loop {
            let count = member
                .read(&mut buf)
                .with_context(|| format!("archive member {name}"))?;
            if count == 0 {
                break;
            }
            crc.update(&buf[..count]);
            read = read
                .checked_add(count as u64)
                .context("archive entry size overflow")?;
            ensure!(
                read <= size,
                "archive entry exceeds advertised size ({name})"
            );
        }
        ensure!(
            read == size && crc.finalize() == expected,
            "archive size or CRC mismatch ({name})"
        );
    }
    ensure!(!apk || manifest, "APK is missing AndroidManifest.xml");
    println!(
        "{}: {} archive entries verified",
        path.display(),
        archive.len()
    );
    Ok(())
}

pub fn tree(root: &Path, config: &Path, contexts: &Path) -> Result<()> {
    let name = root
        .file_name()
        .and_then(|s| s.to_str())
        .context("invalid partition name")?;
    ensure!(root.is_dir(), "partition directory is missing");
    let mut ids = HashSet::new();
    let config = fs::read_to_string(config)?;
    for line in config.lines().filter(|line| !line.trim().is_empty()) {
        let mut fields = line.split_whitespace();
        let path = fields.next().context("empty fs_config entry")?;
        for field in ["UID", "GID"] {
            let value = fields
                .next()
                .with_context(|| format!("missing {field} at {path}"))?;
            ensure!(value.parse::<u32>().is_ok(), "invalid {field} at {path}");
        }
        let mode = fields
            .next()
            .with_context(|| format!("missing mode at {path}"))?;
        ensure!(
            u32::from_str_radix(mode, 8).is_ok_and(|mode| mode <= 0o7777),
            "invalid mode at {path}"
        );
        for value in fields.filter_map(|field| field.strip_prefix("capabilities=")) {
            let bits = value
                .strip_prefix("0x")
                .map_or_else(|| value.parse(), |hex| u64::from_str_radix(hex, 16));
            ensure!(bits.is_ok(), "invalid capabilities at {path}");
        }
        ensure!(ids.insert(path), "duplicate fs_config key {path}");
    }
    let contexts = fs::read_to_string(contexts)?;
    let mut rules = HashSet::new();
    for line in contexts
        .lines()
        .filter(|line| !line.trim().is_empty() && !line.starts_with('#'))
    {
        let (rule, context) = line
            .rsplit_once(char::is_whitespace)
            .context("missing SELinux context")?;
        let rule = rule.trim_end();
        ensure!(
            !rule.is_empty() && (context == "<<none>>" || context.split(':').take(4).count() == 4),
            "invalid SELinux context {context}"
        );
        ensure!(rules.insert(rule), "duplicate file_contexts key {rule}");
    }
    ensure!(
        rules.contains(format!("/{name}(/.*)?").as_str()),
        "missing SELinux partition fallback"
    );
    let mut warnings = 0;
    for entry in WalkDir::new(root).min_depth(1).follow_links(false) {
        let entry = entry?;
        let relative = entry
            .path()
            .strip_prefix(root)?
            .to_str()
            .context("non-UTF-8 Android path")?;
        if !ids.contains(format!("{name}/{relative}").as_str()) {
            eprintln!("WARNING: missing exact fs_config entry for {name}/{relative}");
            warnings += 1;
        }
        if entry.file_type().is_symlink() {
            let target = fs::read_link(entry.path())?;
            if target.is_relative() && !entry.path().exists() {
                eprintln!(
                    "WARNING: unresolved relative symlink {name}/{relative} -> {}",
                    target.display()
                );
                warnings += 1;
            }
        }
    }
    println!("{name}: tree metadata checked ({warnings} warnings)");
    Ok(())
}
