use anyhow::{bail, ensure, Context, Result};
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::os::unix::fs::FileExt;
use std::path::PathBuf;

const MAGIC: u32 = 0xed26_ff3a;
pub const BUFFER_SIZE: usize = 1024 * 1024;

pub fn u16le(bytes: &[u8], offset: usize) -> u16 {
    u16::from_le_bytes([bytes[offset], bytes[offset + 1]])
}

pub fn u32le(bytes: &[u8], offset: usize) -> u32 {
    u32::from(u16le(bytes, offset)) | (u32::from(u16le(bytes, offset + 2)) << 16)
}

pub fn u64le(bytes: &[u8], offset: usize) -> u64 {
    u64::from(u32le(bytes, offset)) | (u64::from(u32le(bytes, offset + 4)) << 32)
}

#[derive(Clone, Copy)]
enum Data {
    Raw { file: usize, offset: u64 },
    Fill([u8; 4]),
}

impl Data {
    fn advance(self, n: u64) -> Self {
        match self {
            Self::Raw { file, offset } => Self::Raw {
                file,
                offset: offset + n,
            },
            Self::Fill(pattern) => Self::Fill(pattern),
        }
    }

    fn read(self, files: &[File], offset: u64, buf: &mut [u8]) -> Result<()> {
        match self {
            Self::Raw {
                file,
                offset: start,
            } => {
                files[file].read_exact_at(buf, start + offset)?;
            }
            Self::Fill(pattern) => fill(buf, pattern, offset),
        }
        Ok(())
    }
}

fn fill(buf: &mut [u8], mut pattern: [u8; 4], offset: u64) {
    pattern.rotate_left((offset % 4) as usize);
    let (words, remainder) = buf.as_chunks_mut::<4>();
    words.fill(pattern);
    remainder.copy_from_slice(&pattern[..remainder.len()]);
}

// Android sparse CRC is calculated per source segment. Holes are zeros even
// where another segment supplies data at the same logical offset.
enum CrcChunk {
    Data(u64, Option<Data>),
    Checksum(u32),
}

fn verify_sparse_crc(files: &[File], chunks: &[CrcChunk], checksum: u32) -> Result<()> {
    if checksum == 0
        && !chunks
            .iter()
            .any(|chunk| matches!(chunk, CrcChunk::Checksum(_)))
    {
        return Ok(());
    }
    let mut crc = crc32fast::Hasher::new();
    let mut buf = vec![0; BUFFER_SIZE];
    for chunk in chunks {
        match *chunk {
            CrcChunk::Checksum(expected) => {
                ensure!(
                    crc.clone().finalize() == expected,
                    "sparse CRC chunk mismatch"
                );
            }
            CrcChunk::Data(size, data) => {
                let mut done = 0;
                while done < size {
                    let count = (size - done).min(buf.len() as u64) as usize;
                    let slice = &mut buf[..count];
                    match data {
                        Some(data) => data.read(files, done, slice)?,
                        None => slice.fill(0),
                    }
                    crc.update(slice);
                    done += count as u64;
                }
            }
        }
    }
    if checksum != 0 {
        ensure!(crc.finalize() == checksum, "sparse header CRC mismatch");
    }
    Ok(())
}

#[derive(Clone, Copy)]
struct Span {
    end: u64,
    data: Data,
}

pub struct Image {
    pub len: u64,
    pub sparse: bool,
    files: Vec<File>,
    spans: BTreeMap<u64, Span>,
}

impl Image {
    pub fn open(paths: &[PathBuf], verify_crc: bool) -> Result<Self> {
        ensure!(!paths.is_empty(), "no source images supplied");
        let mut image = Self {
            len: 0,
            sparse: false,
            files: Vec::new(),
            spans: BTreeMap::new(),
        };
        for path in paths {
            let file = File::open(path).with_context(|| format!("open {}", path.display()))?;
            let metadata = file.metadata()?;
            ensure!(
                metadata.is_file(),
                "not a regular image: {}",
                path.display()
            );
            let len = metadata.len();
            let mut magic = [0; 4];
            file.read_exact_at(&mut magic, 0)
                .with_context(|| format!("read image magic: {}", path.display()))?;
            let index = image.files.len();
            image.files.push(file);
            if u32le(&magic, 0) == MAGIC {
                image.sparse = true;
                image
                    .add_sparse(index, len, verify_crc)
                    .with_context(|| format!("parse {}", path.display()))?;
            } else {
                ensure!(paths.len() == 1, "a raw image must be supplied on its own");
                image.len = len;
                image.overlay(
                    0,
                    len,
                    Data::Raw {
                        file: index,
                        offset: 0,
                    },
                );
            }
        }
        Ok(image)
    }

    // simg2img applies sparse segments in order. DONT_CARE leaves earlier data
    // intact, whereas RAW and FILL (even zero FILL) overwrite it.
    fn overlay(&mut self, start: u64, end: u64, data: Data) {
        if let Some((&old_start, &old)) = self.spans.range(..start).next_back() {
            if old.end > start {
                self.spans.insert(old_start, Span { end: start, ..old });
                if old.end > end {
                    self.spans.insert(
                        end,
                        Span {
                            data: old.data.advance(end - old_start),
                            ..old
                        },
                    );
                }
            }
        }
        while let Some((&old_start, &old)) = self.spans.range(start..end).next() {
            self.spans.remove(&old_start);
            if old.end > end {
                self.spans.insert(
                    end,
                    Span {
                        data: old.data.advance(end - old_start),
                        ..old
                    },
                );
            }
        }
        self.spans.insert(start, Span { end, data });
    }

    fn add_sparse(&mut self, index: usize, file_len: u64, verify_crc: bool) -> Result<()> {
        let mut header = [0; 28];
        self.files[index].read_exact_at(&mut header, 0)?;
        ensure!(u16le(&header, 4) == 1, "unsupported Android sparse version");
        let header_len = u64::from(u16le(&header, 8));
        let chunk_len = u64::from(u16le(&header, 10));
        let block = u64::from(u32le(&header, 12));
        let chunks = u64::from(u32le(&header, 20));
        ensure!(block > 0 && block % 4 == 0, "invalid sparse block size");
        ensure!(
            header_len >= 28 && chunk_len >= 12,
            "invalid sparse header sizes"
        );
        ensure!(
            header_len + chunks * chunk_len <= file_len,
            "truncated sparse headers"
        );
        let length = block * u64::from(u32le(&header, 16));
        ensure!(
            length > 0 && length <= i64::MAX as u64,
            "invalid expanded sparse size"
        );
        ensure!(
            index == 0 || length == self.len,
            "inconsistent sparse segment sizes"
        );
        self.len = length;

        let mut input = header_len;
        let mut output = 0u64;
        let mut chunk = [0; 12];
        let mut word = [0; 4];
        let mut crc_chunks = Vec::new();
        for _ in 0..chunks {
            self.files[index].read_exact_at(&mut chunk, input)?;
            let size = block * u64::from(u32le(&chunk, 4));
            let end = output
                .checked_add(size)
                .context("sparse block range overflow")?;
            ensure!(end <= length, "sparse chunk exceeds expanded length");
            let total = u64::from(u32le(&chunk, 8));
            ensure!(
                total >= chunk_len && total <= file_len - input,
                "invalid sparse chunk length"
            );
            let payload = input + chunk_len;
            let payload_len = total - chunk_len;
            let data = match u16le(&chunk, 0) {
                0xcac1 if payload_len == size && size > 0 => Some(Data::Raw {
                    file: index,
                    offset: payload,
                }),
                0xcac2 if payload_len == 4 && size > 0 => {
                    self.files[index].read_exact_at(&mut word, payload)?;
                    Some(Data::Fill(word))
                }
                0xcac3 if payload_len == 0 => None,
                0xcac4 if payload_len == 4 && size == 0 => {
                    if verify_crc {
                        self.files[index].read_exact_at(&mut word, payload)?;
                        crc_chunks.push(CrcChunk::Checksum(u32le(&word, 0)));
                    }
                    None
                }
                _ => bail!("invalid sparse chunk 0x{:04x}", u16le(&chunk, 0)),
            };
            if verify_crc && size > 0 {
                crc_chunks.push(CrcChunk::Data(size, data));
            }
            if let Some(data) = data {
                self.overlay(output, end, data);
            }
            input += total;
            output = end;
        }
        ensure!(
            output == length && input == file_len,
            "sparse length or chunk count mismatch"
        );
        if verify_crc {
            verify_sparse_crc(&self.files, &crc_chunks, u32le(&header, 24))?;
        }
        Ok(())
    }

    fn span(&self, pos: u64, end: u64) -> (u64, Option<(Data, u64)>) {
        if let Some((&start, span)) = self.spans.range(..=pos).next_back() {
            if pos < span.end {
                return (end.min(span.end), Some((span.data, pos - start)));
            }
        }
        let next = self
            .spans
            .range(pos..)
            .next()
            .map_or(end, |(&start, _)| start);
        (end.min(next), None)
    }

    fn end(&self, start: u64, count: u64) -> Result<u64> {
        start
            .checked_add(count)
            .filter(|&end| end <= self.len)
            .context("range exceeds image size")
    }

    pub fn read_at(&self, start: u64, buf: &mut [u8]) -> Result<()> {
        let end = self.end(start, buf.len() as u64)?;
        let mut pos = start;
        while pos < end {
            let (next, data) = self.span(pos, end);
            let slice = &mut buf[(pos - start) as usize..(next - start) as usize];
            match data {
                Some((data, offset)) => data.read(&self.files, offset, slice)?,
                None => slice.fill(0),
            }
            pos = next;
        }
        Ok(())
    }

    pub fn copy(&mut self, start: u64, count: u64, dest: &mut File, buf: &mut [u8]) -> Result<()> {
        let end = self.end(start, count)?;
        let mut pos = start;
        while pos < end {
            let (next, data) = self.span(pos, end);
            match data {
                None | Some((Data::Fill([0, 0, 0, 0]), _)) => {
                    dest.seek(SeekFrom::Current((next - pos).try_into()?))?;
                    pos = next;
                }
                Some((
                    Data::Raw {
                        file,
                        offset: start,
                    },
                    offset,
                )) => {
                    // std copies between regular Linux files using kernel transfer
                    // where supported, with a buffered fallback on other filesystems.
                    let mut source = &self.files[file];
                    source.seek(SeekFrom::Start(start + offset))?;
                    let count = next - pos;
                    ensure!(
                        io::copy(&mut source.take(count), dest)? == count,
                        "truncated image extent"
                    );
                    pos = next;
                }
                Some((data, mut offset)) => {
                    while pos < next {
                        let count = (next - pos).min(buf.len() as u64) as usize;
                        let slice = &mut buf[..count];
                        data.read(&self.files, offset, slice)?;
                        dest.write_all(slice)?;
                        pos += count as u64;
                        offset += count as u64;
                    }
                }
            }
        }
        Ok(())
    }
}
