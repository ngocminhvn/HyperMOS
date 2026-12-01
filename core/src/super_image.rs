use crate::image::{u16le, u32le, u64le, Image, BUFFER_SIZE};
use anyhow::{bail, ensure, Context, Result};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs;
use std::io::{Seek, SeekFrom};
use std::path::Path;
use tempfile::NamedTempFile;

const GEOMETRY_START: u64 = 4096;
const METADATA_START: u64 = 12288;
const SECTOR: u64 = 512;

struct Geometry {
    max: u64,
    slots: u64,
}

fn verify_checksum(bytes: &mut [u8], at: usize) -> Result<()> {
    let mut expected = [0; 32];
    expected.copy_from_slice(&bytes[at..at + 32]);
    bytes[at..at + 32].fill(0);
    ensure!(
        Sha256::digest(bytes)[..] == expected,
        "metadata SHA256 mismatch"
    );
    Ok(())
}

fn read_geometry(image: &Image, pos: u64) -> Result<Geometry> {
    let mut bytes = [0; 52];
    image.read_at(pos, &mut bytes)?;
    ensure!(
        u32le(&bytes, 0) == 0x616c_4467 && u32le(&bytes, 4) == 52,
        "invalid liblp geometry"
    );
    verify_checksum(&mut bytes, 8)?;
    let max = u64::from(u32le(&bytes, 40));
    let slots = u64::from(u32le(&bytes, 44));
    let block = u64::from(u32le(&bytes, 48));
    ensure!(
        max >= SECTOR && max % SECTOR == 0 && slots > 0,
        "invalid liblp metadata capacity"
    );
    ensure!(
        block >= SECTOR && block.is_power_of_two(),
        "invalid liblp logical block size"
    );
    ensure!(
        METADATA_START
            + 2 * max
                .checked_mul(slots)
                .filter(|&n| n <= (i64::MAX as u64 - METADATA_START) / 2)
                .context("liblp metadata layout overflow")?
            <= image.len,
        "truncated liblp metadata"
    );
    Ok(Geometry { max, slots })
}

#[derive(Clone, Copy)]
struct Extent {
    offset: Option<u64>,
    size: u64,
}

pub struct Partition {
    pub name: String,
    pub size: u64,
    extents: Vec<Extent>,
}

fn bytes_in_sectors(sectors: u64) -> Result<u64> {
    sectors
        .checked_mul(SECTOR)
        .filter(|&size| size <= i64::MAX as u64)
        .context("liblp sector range overflow")
}

fn table<'a>(header: &[u8], data: &'a [u8], desc: usize, size: usize) -> Result<(usize, &'a [u8])> {
    let start = u32le(header, desc) as usize;
    let count = u32le(header, desc + 4) as usize;
    ensure!(
        u32le(header, desc + 8) as usize == size,
        "unexpected liblp entry size"
    );
    let end = count
        .checked_mul(size)
        .and_then(|bytes| start.checked_add(bytes))
        .context("liblp table range overflow")?;
    let slice = data.get(start..end).context("liblp table exceeds bounds")?;
    Ok((start, slice))
}

fn read_slot(image: &Image, geometry: &Geometry, pos: u64) -> Result<Vec<Partition>> {
    let mut header = [0; 256];
    image.read_at(pos, &mut header[..128])?;
    let minor = u16le(&header, 6);
    ensure!(
        u32le(&header, 0) == 0x414c_5030 && u16le(&header, 4) == 10 && minor <= 2,
        "invalid or unsupported liblp header"
    );
    let header_size = u32le(&header, 8) as usize;
    ensure!(
        header_size == if minor == 2 { 256 } else { 128 },
        "invalid liblp header size"
    );
    let table_size = u32le(&header, 44) as usize;
    ensure!(
        (table_size as u64) + header_size as u64 <= geometry.max,
        "liblp tables exceed slot"
    );
    // Avoid allocating unbounded memory from a corrupt or unsupported image.
    ensure!(
        table_size <= 64 * 1024 * 1024,
        "liblp metadata tables exceed 64 MiB"
    );
    if header_size > 128 {
        image.read_at(pos + 128, &mut header[128..])?;
    }
    verify_checksum(&mut header[..header_size], 12)?;
    let mut data = vec![0; table_size];
    image.read_at(pos + header_size as u64, &mut data)?;
    ensure!(
        Sha256::digest(&data)[..] == header[48..80],
        "liblp table SHA256 mismatch"
    );

    let (parts_at, parts) = table(&header, &data, 80, 52)?;
    let (extents_at, extents) = table(&header, &data, 92, 24)?;
    let (groups_at, groups) = table(&header, &data, 104, 48)?;
    let (devices_at, devices) = table(&header, &data, 116, 64)?;
    let mut ranges = [
        (parts_at, parts.len()),
        (extents_at, extents.len()),
        (groups_at, groups.len()),
        (devices_at, devices.len()),
    ];
    ranges.sort_unstable();
    let mut end = 0;
    for (start, len) in ranges {
        if len != 0 {
            ensure!(start >= end, "overlapping liblp metadata tables");
            end = start + len;
        }
    }
    ensure!(
        devices.len() == 64,
        "expected one physical super device; split sparse files are supported"
    );
    let start = bytes_in_sectors(u64le(devices, 0))?;
    let capacity = u64le(devices, 16);
    ensure!(
        start >= METADATA_START + 2 * geometry.max * geometry.slots && start <= capacity,
        "invalid liblp logical data offset"
    );

    let mut logical_extents = Vec::with_capacity(extents.len() / 24);
    let mut physical_ranges = Vec::new();
    for row in extents.as_chunks::<24>().0 {
        let size = bytes_in_sectors(u64le(row, 0))?;
        let target = u64le(row, 12);
        let source = u32le(row, 20);
        let offset = match u32le(row, 8) {
            0 => {
                ensure!(source == 0, "invalid liblp extent source");
                let offset = bytes_in_sectors(target)?;
                let end = offset.checked_add(size).context("liblp extent overflow")?;
                ensure!(
                    offset >= start && end <= capacity && end <= image.len,
                    "liblp extent outside super image"
                );
                if size != 0 {
                    physical_ranges.push((offset, end));
                }
                Some(offset)
            }
            1 if target == 0 && source == 0 => None,
            target => bail!("invalid liblp extent target {target}"),
        };
        logical_extents.push(Extent { offset, size });
    }
    physical_ranges.sort_unstable();
    ensure!(
        physical_ranges
            .windows(2)
            .all(|pair| pair[0].1 <= pair[1].0),
        "overlapping liblp physical extents"
    );
    let mut used = vec![false; logical_extents.len()];
    let mut group_sizes = vec![0u64; groups.len() / 48];
    let mut names = HashSet::new();
    let mut partitions = Vec::with_capacity(parts.len() / 52);
    for row in parts.as_chunks::<52>().0 {
        let name = row[..36]
            .split(|&b| b == 0)
            .next()
            .context("missing liblp partition name")?;
        ensure!(
            !name.is_empty() && name.iter().all(|b| b.is_ascii_alphanumeric() || *b == b'_'),
            "invalid liblp partition name"
        );
        let name = std::str::from_utf8(name)?;
        ensure!(names.insert(name), "duplicate liblp partition {name}");
        let attributes = u32le(row, 36);
        ensure!(
            attributes & !(if minor == 0 { 3 } else { 15 }) == 0,
            "unknown attributes for {name}"
        );
        let first = u32le(row, 40) as usize;
        let count = u32le(row, 44) as usize;
        let end = first
            .checked_add(count)
            .context("liblp extent index overflow")?;
        let extents = logical_extents
            .get(first..end)
            .with_context(|| format!("invalid extent index for {name}"))?;
        for flag in &mut used[first..end] {
            ensure!(!*flag, "liblp extent referenced more than once");
            *flag = true;
        }
        let size = extents.iter().try_fold(0u64, |sum, extent| {
            sum.checked_add(extent.size)
                .filter(|&n| n <= i64::MAX as u64)
                .context("logical partition size overflow")
        })?;
        let group = u32le(row, 48) as usize;
        let total = group_sizes
            .get_mut(group)
            .with_context(|| format!("invalid group for {name}"))?;
        *total = total
            .checked_add(size)
            .context("liblp group size overflow")?;
        partitions.push(Partition {
            name: name.into(),
            size,
            extents: extents.to_vec(),
        });
    }
    for (group, size) in groups.as_chunks::<48>().0.iter().zip(group_sizes) {
        let limit = u64le(group, 40);
        ensure!(
            limit == 0 || size <= limit,
            "liblp partition group exceeds its limit"
        );
    }
    Ok(partitions)
}

pub fn partitions(image: &Image, slot: u32) -> Result<Vec<Partition>> {
    let geometry = read_geometry(image, GEOMETRY_START).or_else(|primary| {
        let backup = read_geometry(image, GEOMETRY_START + 4096)
            .with_context(|| format!("primary liblp geometry failed: {primary:#}"))?;
        eprintln!("WARNING: using backup liblp geometry ({primary:#})");
        Ok::<_, anyhow::Error>(backup)
    })?;
    let slot = u64::from(slot);
    ensure!(
        slot < geometry.slots,
        "metadata slot {slot} is out of range"
    );
    let offset = METADATA_START + geometry.max * slot;
    read_slot(image, &geometry, offset).or_else(|primary| {
        let backup = read_slot(image, &geometry, offset + geometry.max * geometry.slots)
            .with_context(|| format!("primary metadata slot {slot} failed: {primary:#}"))?;
        eprintln!("WARNING: using backup metadata slot {slot} ({primary:#})");
        Ok(backup)
    })
}

pub fn extract(
    image: &mut Image,
    partitions: &[Partition],
    names: &[String],
    out: &Path,
) -> Result<()> {
    let wanted: HashSet<_> = names.iter().map(String::as_str).collect();
    ensure!(wanted.len() == names.len(), "duplicate partition selection");
    for name in &wanted {
        ensure!(
            partitions.iter().any(|part| part.name == *name),
            "unknown partition {name}"
        );
    }
    fs::create_dir_all(out)?;
    let mut buf = vec![0; BUFFER_SIZE];
    for part in partitions
        .iter()
        .filter(|part| wanted.is_empty() || wanted.contains(part.name.as_str()))
    {
        let target = out.join(format!("{}.img", part.name));
        let mut temp = NamedTempFile::new_in(out)?;
        for extent in &part.extents {
            let file = temp.as_file_mut();
            match extent.offset {
                Some(offset) => image.copy(offset, extent.size, file, &mut buf)?,
                None => {
                    file.seek(SeekFrom::Current(extent.size.try_into()?))?;
                }
            }
        }
        temp.as_file().set_len(part.size)?;
        temp.persist_noclobber(&target)
            .with_context(|| format!("write {}", target.display()))?;
    }
    Ok(())
}
