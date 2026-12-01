use crate::image::{u16le, u32le};
use anyhow::{bail, ensure, Context, Result};
use std::ffi::OsString;
use std::fs::{self, File, Metadata};
use std::io::{self, Read, Write};
use std::os::unix::ffi::OsStringExt;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use tempfile::NamedTempFile;

const MANIFEST_LIMIT: u64 = 16 * 1024 * 1024;
const NO_STRING: u32 = u32::MAX;
const ANDROID_NS: &str = "http://schemas.android.com/apk/res/android";

#[derive(Clone, Copy, clap::ValueEnum)]
pub enum Field {
    Package,
    VersionCode,
    VersionName,
    Identity,
}

#[derive(Default)]
struct Manifest {
    package: Option<String>,
    version_code: Option<u32>,
    version_name: Option<String>,
}

fn length8(bytes: &[u8]) -> Result<(usize, usize)> {
    let first = *bytes.first().context("truncated UTF-8 string length")?;
    if first & 0x80 == 0 {
        Ok((usize::from(first), 1))
    } else {
        let second = *bytes.get(1).context("truncated UTF-8 string length")?;
        Ok(((usize::from(first & 0x7f) << 8) | usize::from(second), 2))
    }
}

struct Pool<'a> {
    bytes: &'a [u8],
    offsets: &'a [u8],
    utf8: bool,
}

impl<'a> Pool<'a> {
    fn new(chunk: &'a [u8], header: usize) -> Result<Self> {
        ensure!(header >= 28, "invalid Android string pool header");
        let count = u32le(chunk, 8) as usize;
        let styles = u32le(chunk, 12) as usize;
        let start = u32le(chunk, 20) as usize;
        let style_start = u32le(chunk, 24) as usize;
        let end = if style_start == 0 {
            chunk.len()
        } else {
            style_start
        };
        let offsets_end = count
            .checked_mul(4)
            .and_then(|len| header.checked_add(len))
            .context("Android string pool length overflow")?;
        ensure!(
            styles
                .checked_mul(4)
                .and_then(|len| offsets_end.checked_add(len))
                .is_some_and(|length| length <= start),
            "invalid Android string offsets"
        );
        Ok(Self {
            bytes: chunk
                .get(start..end)
                .context("invalid Android string data range")?,
            offsets: chunk
                .get(header..offsets_end)
                .context("invalid Android string table")?,
            utf8: u32le(chunk, 16) & 0x100 != 0,
        })
    }

    fn get(&self, index: u32) -> Result<String> {
        let index = usize::try_from(index)?;
        ensure!(
            index < self.offsets.len() / 4,
            "Android string index out of bounds"
        );
        let offset = u32le(self.offsets, index * 4) as usize;
        let bytes = self
            .bytes
            .get(offset..)
            .context("Android string offset out of bounds")?;
        if self.utf8 {
            let (utf16_len, first) = length8(bytes)?;
            let (len, second) = length8(&bytes[first..])?;
            let start = first + second;
            let end = start + len;
            ensure!(
                bytes.get(end) == Some(&0),
                "unterminated Android UTF-8 string"
            );
            let text = std::str::from_utf8(&bytes[start..end])?;
            ensure!(
                text.encode_utf16().count() == utf16_len,
                "invalid Android UTF-8 length"
            );
            Ok(text.to_owned())
        } else {
            ensure!(bytes.len() >= 2, "invalid Android UTF-16 string length");
            let high = u16le(bytes, 0);
            let (len, start) = if high & 0x8000 == 0 {
                (usize::from(high), 2)
            } else {
                ensure!(bytes.len() >= 4, "truncated Android UTF-16 string length");
                (
                    (usize::from(high & 0x7fff) << 16) | usize::from(u16le(bytes, 2)),
                    4,
                )
            };
            let end = len
                .checked_mul(2)
                .and_then(|size| size.checked_add(start))
                .context("Android UTF-16 length overflow")?;
            ensure!(
                bytes
                    .get(end..)
                    .is_some_and(|tail| tail.starts_with(&[0, 0])),
                "unterminated Android UTF-16 string"
            );
            let units: Vec<_> = bytes[start..end]
                .as_chunks::<2>()
                .0
                .iter()
                .map(|pair| u16::from_le_bytes(*pair))
                .collect();
            Ok(String::from_utf16(&units)?)
        }
    }
}

fn chunk(bytes: &[u8]) -> Result<(u16, usize, &[u8])> {
    ensure!(bytes.len() >= 8, "truncated Android XML chunk");
    let header = usize::from(u16le(bytes, 2));
    let size = u32le(bytes, 4) as usize;
    ensure!(
        (8..=size).contains(&header) && size <= bytes.len(),
        "invalid Android XML chunk length"
    );
    Ok((u16le(bytes, 0), header, &bytes[..size]))
}

fn valid_package(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 255
        && name.split('.').all(|part| {
            part.as_bytes()
                .first()
                .is_some_and(|byte| byte.is_ascii_alphabetic() || *byte == b'_')
                && part
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
        })
}

fn manifest_element(node: &[u8], pool: &Pool<'_>) -> Result<Manifest> {
    ensure!(
        node.len() >= 20 && u32le(node, 0) == NO_STRING && pool.get(u32le(node, 4))? == "manifest",
        "expected unnamespaced Android manifest root"
    );
    let start = usize::from(u16le(node, 8));
    let width = usize::from(u16le(node, 10));
    let count = usize::from(u16le(node, 12));
    ensure!(
        start >= 20 && width >= 20,
        "invalid Android XML attribute layout"
    );
    let end = width
        .checked_mul(count)
        .and_then(|len| start.checked_add(len))
        .context("Android attribute length overflow")?;
    let attributes = node
        .get(start..end)
        .context("truncated Android attributes")?;
    let mut result = Manifest::default();
    let mut seen_version_name = false;
    for attr in attributes.chunks_exact(width) {
        ensure!(
            u16le(attr, 12) == 8 && attr[14] == 0,
            "invalid Android attribute value"
        );
        let ns = u32le(attr, 0);
        let name = pool.get(u32le(attr, 4))?;
        let kind = attr[15];
        let data = u32le(attr, 16);
        if name == "package" && ns == NO_STRING {
            ensure!(
                kind == 3 && result.package.is_none(),
                "invalid Android package attribute"
            );
            let package = pool.get(data)?;
            ensure!(valid_package(&package), "unsupported Android package name");
            result.package = Some(package);
        } else if matches!(name.as_str(), "versionCode" | "versionName")
            && ns != NO_STRING
            && pool.get(ns)? == ANDROID_NS
        {
            if name == "versionCode" {
                ensure!(
                    matches!(kind, 0x10 | 0x11) && result.version_code.is_none(),
                    "unsupported Android versionCode"
                );
                result.version_code = Some(data);
            } else {
                ensure!(!seen_version_name, "duplicate Android versionName");
                seen_version_name = true;
                if kind == 3 {
                    result.version_name = Some(pool.get(data)?);
                }
            }
        }
    }
    ensure!(result.package.is_some(), "Android manifest has no package");
    Ok(result)
}

fn parse(bytes: &[u8]) -> Result<Manifest> {
    let (kind, header, root) = chunk(bytes)?;
    ensure!(
        kind == 3 && root.len() == bytes.len(),
        "unsupported Android manifest format"
    );
    let mut rest = &root[header..];
    let mut pool = None;
    while !rest.is_empty() {
        let (kind, header, node) = chunk(rest)?;
        match kind {
            1 => {
                ensure!(pool.is_none(), "duplicate Android XML string pool");
                pool = Some(Pool::new(node, header)?);
            }
            0x0102 => {
                ensure!(header >= 16, "truncated Android XML start element");
                return manifest_element(
                    &node[header..],
                    &pool.context("missing Android XML string pool")?,
                );
            }
            _ => {}
        }
        rest = &rest[node.len()..];
    }
    bail!("Android manifest has no root element")
}

fn read_manifest(file: File) -> Result<Manifest> {
    let mut archive = zip::ZipArchive::new(file)?;
    let options = zip::read::ZipReadOptions::default().enforce_header_consistency(true);
    let member = archive.by_name_with_options("AndroidManifest.xml", options)?;
    let size = member.size();
    ensure!(size <= MANIFEST_LIMIT, "Android manifest exceeds 16 MiB");
    let mut bytes = Vec::with_capacity(size as usize);
    member.take(MANIFEST_LIMIT + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 == size, "truncated Android manifest");
    parse(&bytes)
}

fn cache_key(meta: &Metadata) -> String {
    format!(
        "{}-{}-{}-{}-{}-{}-{}",
        meta.dev(),
        meta.ino(),
        meta.len(),
        meta.mtime(),
        meta.mtime_nsec(),
        meta.ctime(),
        meta.ctime_nsec()
    )
}

fn package(path: &Path, cache: Option<&Path>) -> Result<String> {
    let file = File::open(path)?;
    let metadata = file.metadata()?;
    ensure!(metadata.is_file(), "APK must be a regular file");
    let cache_entry = cache.map(|root| root.join(cache_key(&metadata)));
    if let Some(entry) = &cache_entry {
        if let Ok(name) = fs::read_to_string(entry) {
            if valid_package(&name) {
                return Ok(name);
            }
        }
    }
    let name = read_manifest(file)?.package.context("APK has no package")?;
    if let (Some(cache), Some(entry)) = (cache, cache_entry) {
        if let Ok(mut temp) = NamedTempFile::new_in(cache) {
            if temp.write_all(name.as_bytes()).is_ok() {
                let _ = temp.persist_noclobber(entry);
            }
        }
    }
    Ok(name)
}

fn cache_dir() -> Option<PathBuf> {
    let dir = PathBuf::from(std::env::var_os("HYPERMOS_APK_INDEX")?);
    fs::create_dir_all(&dir).ok()?;
    Some(dir)
}

pub fn manifest(path: &Path, field: Field) -> Result<()> {
    if matches!(field, Field::Package) {
        println!("{}", package(path, cache_dir().as_deref())?);
        return Ok(());
    }
    let metadata = read_manifest(File::open(path)?)?;
    match field {
        Field::Package => unreachable!(),
        Field::VersionCode => println!(
            "{}",
            metadata
                .version_code
                .context("missing literal versionCode")?
        ),
        Field::VersionName => println!(
            "{}",
            metadata
                .version_name
                .context("missing literal versionName")?
        ),
        Field::Identity => {
            let name = metadata.package.context("missing package")?;
            let code = metadata
                .version_code
                .context("missing literal versionCode")?;
            let version = metadata
                .version_name
                .context("missing literal versionName")?;
            ensure!(
                !version.is_empty() && !version.contains(['\t', '\r', '\n', '\'', '\0']),
                "unsupported versionName for tabular output"
            );
            println!("{name}\t{code}\t{version}");
        }
    }
    Ok(())
}

pub fn index_packages(workers: Option<usize>) -> Result<()> {
    const PATH_LIMIT: u64 = 32 * 1024 * 1024;
    let mut input = Vec::new();
    io::stdin()
        .lock()
        .take(PATH_LIMIT + 1)
        .read_to_end(&mut input)?;
    ensure!(
        input.len() as u64 <= PATH_LIMIT,
        "APK path list exceeds 32 MiB"
    );
    if input.is_empty() {
        return Ok(());
    }
    ensure!(
        input.last() == Some(&0),
        "APK path list must be NUL-terminated"
    );
    let paths: Vec<_> = input[..input.len() - 1]
        .split(|&byte| byte == 0)
        .map(|path| PathBuf::from(OsString::from_vec(path.to_vec())))
        .collect();
    ensure!(
        paths.iter().all(|path| !path.as_os_str().is_empty()),
        "empty APK path"
    );
    let cache = cache_dir();
    let cpu = std::thread::available_parallelism().map_or(1, usize::from);
    let workers = workers.unwrap_or(cpu).clamp(1, cpu.min(4)).min(paths.len());
    let cursor = AtomicUsize::new(0);
    let names = std::thread::scope(|scope| -> Result<Vec<_>> {
        let mut workers = (0..workers)
            .map(|_| {
                scope.spawn(|| {
                    let mut parsed = Vec::new();
                    loop {
                        let index = cursor.fetch_add(1, Ordering::Relaxed);
                        let Some(path) = paths.get(index) else { break };
                        parsed.push((index, package(path, cache.as_deref()).unwrap_or_default()));
                    }
                    parsed
                })
            })
            .collect::<Vec<_>>();
        let mut names = vec![String::new(); paths.len()];
        for worker in workers.drain(..) {
            for (index, name) in worker
                .join()
                .map_err(|_| anyhow::anyhow!("APK indexing worker failed"))?
            {
                names[index] = name;
            }
        }
        Ok(names)
    })?;
    let mut stdout = io::BufWriter::new(io::stdout().lock());
    for name in names {
        stdout.write_all(name.as_bytes())?;
        stdout.write_all(&[0])?;
    }
    stdout.flush()?;
    Ok(())
}
