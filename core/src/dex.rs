use crate::image::{u16le, u32le};
use crate::validate::dex_header;
use anyhow::{ensure, Context, Result};
use std::fs::File;
use std::os::unix::fs::FileExt;
use std::path::{Path, PathBuf};

#[derive(Clone, Copy)]
struct Table {
    name: &'static str,
    count: u32,
    offset: u64,
    width: u64,
}

impl Table {
    fn read(header: &[u8], at: usize, name: &'static str, width: u64, len: u64) -> Result<Self> {
        let count = u32le(header, at);
        let offset = u64::from(u32le(header, at + 4));
        let size = u64::from(count) * width;
        ensure!(
            (count == 0 && offset == 0)
                || (count != 0
                    && offset >= 112
                    && offset.is_multiple_of(4)
                    && offset + size <= len),
            "{name} lies outside DEX bounds"
        );
        Ok(Self {
            name,
            count,
            offset,
            width,
        })
    }

    fn bytes(&self, file: &File) -> Result<Vec<u8>> {
        let size = u64::from(self.count) * self.width;
        ensure!(
            size <= 32 * 1024 * 1024,
            "{} exceeds 32 MiB scan limit",
            self.name
        );
        let mut data = vec![0; size as usize];
        file.read_exact_at(&mut data, self.offset)?;
        Ok(data)
    }
}

struct Header {
    strings: Table,
    types: Table,
    protos: Table,
    fields: Table,
    methods: Table,
    classes: Table,
}

impl Header {
    fn read(bytes: &[u8], len: u64) -> Result<Self> {
        let result = Self {
            strings: Table::read(bytes, 56, "string_ids", 4, len)?,
            types: Table::read(bytes, 64, "type_ids", 4, len)?,
            protos: Table::read(bytes, 72, "proto_ids", 12, len)?,
            fields: Table::read(bytes, 80, "field_ids", 8, len)?,
            methods: Table::read(bytes, 88, "method_ids", 8, len)?,
            classes: Table::read(bytes, 96, "class_defs", 32, len)?,
        };
        for table in [result.types, result.protos, result.fields, result.methods] {
            ensure!(
                table.count <= 65_536,
                "{} exceeds 16-bit reference capacity",
                table.name
            );
        }
        ensure!(
            result.classes.count <= result.types.count,
            "more classes than type identifiers"
        );
        Ok(result)
    }

    fn summary(&self, path: &Path, offset: u64, file: &File) -> Result<()> {
        self.check_references(file)?;
        print!("{} at {offset:#x}", path.display());
        for table in [
            self.strings,
            self.types,
            self.protos,
            self.fields,
            self.methods,
            self.classes,
        ] {
            print!(" {}={}", table.name, table.count);
        }
        println!();
        for table in [self.types, self.protos, self.fields, self.methods] {
            if table.count >= 64_000 {
                eprintln!(
                    "WARNING: {} at {offset:#x}: {} approaching index capacity ({})",
                    path.display(),
                    table.name,
                    table.count
                );
            }
        }
        Ok(())
    }

    fn check_references(&self, file: &File) -> Result<()> {
        for row in self.types.bytes(file)?.as_chunks::<4>().0 {
            ensure!(
                u32le(row, 0) < self.strings.count,
                "invalid type descriptor index"
            );
        }
        for row in self.protos.bytes(file)?.as_chunks::<12>().0 {
            ensure!(
                u32le(row, 0) < self.strings.count && u32le(row, 4) < self.types.count,
                "invalid DEX prototype index"
            );
        }
        for row in self.fields.bytes(file)?.as_chunks::<8>().0 {
            ensure!(
                u32::from(u16le(row, 0)) < self.types.count
                    && u32::from(u16le(row, 2)) < self.types.count
                    && u32le(row, 4) < self.strings.count,
                "invalid DEX field index"
            );
        }
        for row in self.methods.bytes(file)?.as_chunks::<8>().0 {
            ensure!(
                u32::from(u16le(row, 0)) < self.types.count
                    && u32::from(u16le(row, 2)) < self.protos.count
                    && u32le(row, 4) < self.strings.count,
                "invalid DEX method index"
            );
        }
        Ok(())
    }

    fn visit_classes(
        &self,
        file: &File,
        len: u64,
        mut handle: impl FnMut(&[u8], &[u8]) -> Result<()>,
    ) -> Result<()> {
        let strings = self.strings.bytes(file)?;
        let types = self.types.bytes(file)?;
        let classes = self.classes.bytes(file)?;
        let mut buffer = Vec::new();
        for row in classes.as_chunks::<32>().0 {
            let type_index = u32le(row, 0);
            ensure!(type_index < self.types.count, "invalid class type index");
            let string_index = u32le(&types, type_index as usize * 4);
            ensure!(
                string_index < self.strings.count,
                "invalid descriptor string index"
            );
            let offset = u64::from(u32le(&strings, string_index as usize * 4));
            let descriptor = read_string(file, len, offset, &mut buffer)?;
            let stripped = descriptor
                .strip_prefix(b"L")
                .and_then(|name| name.strip_suffix(b";"))
                .context("invalid class descriptor")?;
            let basename = stripped
                .rsplit(|&byte| byte == b'/')
                .next()
                .filter(|name| !name.is_empty())
                .context("missing DEX class basename")?;
            handle(descriptor, basename)?;
        }
        Ok(())
    }
}

fn read_string<'a>(file: &File, len: u64, offset: u64, buf: &'a mut Vec<u8>) -> Result<&'a [u8]> {
    ensure!(
        offset >= 112 && offset < len,
        "string data offset outside DEX"
    );
    let mut prefix = [0u8; 5];
    let prefix_len = (len - offset).min(prefix.len() as u64) as usize;
    file.read_exact_at(&mut prefix[..prefix_len], offset)?;
    let mut units = 0usize;
    for (i, &byte) in prefix[..prefix_len].iter().enumerate() {
        units |= usize::from(byte & 0x7f) << (i * 7);
        if byte & 0x80 == 0 {
            ensure!(
                (1..=65_535).contains(&units),
                "invalid DEX class descriptor length"
            );
            let start = offset + i as u64 + 1;
            let capacity = ((len - start) as usize).min(units * 3 + 1);
            buf.resize(capacity, 0);
            file.read_exact_at(buf, start)?;
            let end = buf
                .iter()
                .position(|&b| b == 0)
                .context("unterminated class descriptor")?;
            return Ok(&buf[..end]);
        }
    }
    anyhow::bail!("invalid DEX string length")
}

fn visit(
    path: &Path,
    mut handle: impl FnMut(&Header, &File, u64, u64) -> Result<()>,
) -> Result<()> {
    let file = File::open(path)?;
    let len = file.metadata()?.len();
    ensure!(len >= 112, "truncated DEX");
    let mut offset = 0;
    while offset < len {
        let mut bytes = [0; 112];
        file.read_exact_at(&mut bytes, offset)?;
        let size = dex_header(&bytes, len - offset)?;
        match &bytes[4..7] {
            b"041" => {
                let mut extension = [0; 8];
                file.read_exact_at(&mut extension, offset + 112)?;
                ensure!(
                    u64::from(u32le(&extension, 0)) == len
                        && u64::from(u32le(&extension, 4)) == offset,
                    "inconsistent DEX container"
                );
            }
            b"035" | b"037" | b"038" | b"039" | b"040" => {
                ensure!(offset == 0 && size == len, "unexpected trailing DEX data");
            }
            _ => anyhow::bail!("unsupported DEX version"),
        }
        handle(&Header::read(&bytes, len)?, &file, len, offset)?;
        offset += size;
    }
    Ok(())
}

pub fn inspect(path: &Path) -> Result<()> {
    visit(path, |header, file, _, offset| {
        header.summary(path, offset, file)
    })
}

#[derive(Clone, Copy)]
enum ClassQuery<'a> {
    Basename(&'a str),
    Descriptor(&'a str),
}

fn find_classes(
    paths: &[PathBuf],
    queries: &[ClassQuery<'_>],
    allow_missing: bool,
    map_output: bool,
) -> Result<()> {
    let mut owners = vec![None; queries.len()];
    for path in paths {
        visit(path, |header, file, len, _| {
            header.visit_classes(file, len, |descriptor, basename| {
                for (query, owner) in queries.iter().zip(&mut owners) {
                    let (expected, actual) = match query {
                        ClassQuery::Basename(name) => (name, basename),
                        ClassQuery::Descriptor(name) => (name, descriptor),
                    };
                    if expected.as_bytes() == actual {
                        ensure!(owner.is_none(), "ambiguous DEX class {expected}");
                        *owner = Some(path);
                    }
                }
                Ok(())
            })
        })
        .with_context(|| format!("index {}", path.display()))?;
    }
    ensure!(
        allow_missing || owners.iter().all(Option::is_some),
        "class missing from DEX inputs"
    );
    for (query, owner) in queries.iter().zip(owners) {
        let Some(owner) = owner else {
            continue;
        };
        if map_output {
            let label = match query {
                ClassQuery::Basename(name) | ClassQuery::Descriptor(name) => name,
            };
            println!("{label}\t{}", owner.display());
        } else {
            println!("{}", owner.display());
        }
    }
    Ok(())
}

pub fn find_class(paths: &[PathBuf], basename: &str) -> Result<()> {
    let basename = basename.strip_suffix(".smali").unwrap_or(basename);
    ensure!(
        !basename.is_empty() && !basename.contains('/'),
        "expected a Smali basename"
    );
    find_classes(paths, &[ClassQuery::Basename(basename)], false, false)
}

pub fn find_descriptors(
    paths: &[PathBuf],
    descriptors: &[String],
    allow_missing: bool,
    map_output: bool,
) -> Result<()> {
    for name in descriptors {
        ensure!(
            name.len() > 2
                && name.starts_with('L')
                && name.ends_with(';')
                && name.bytes().all(|byte| byte.is_ascii_graphic()),
            "expected an ASCII DEX class descriptor"
        );
    }
    let queries = descriptors
        .iter()
        .map(|name| ClassQuery::Descriptor(name))
        .collect::<Vec<_>>();
    find_classes(paths, &queries, allow_missing, map_output)
}
