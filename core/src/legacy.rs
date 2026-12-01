use anyhow::{bail, ensure, Context, Result};
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use tempfile::NamedTempFile;

use crate::image::BUFFER_SIZE;

pub fn convert(list: &Path, data: &Path, out: &Path, brotli: bool) -> Result<()> {
    let parent = out
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut temp = NamedTempFile::new_in(parent)?;
    let file = temp.as_file_mut();
    if brotli {
        let mut decoder = Command::new("brotli")
            .args(["-d", "-c", "--"])
            .arg(data)
            .stdout(Stdio::piped())
            .spawn()
            .context("start brotli")?;
        let mut stream = decoder
            .stdout
            .take()
            .context("missing brotli output stream")?;
        let result = write_image(list, &mut stream, file);
        drop(stream);
        if result.is_err() {
            let _ = decoder.kill();
        }
        let status = decoder.wait();
        result?;
        ensure!(status?.success(), "brotli decompression failed");
    } else {
        write_image(list, &mut File::open(data)?, file)?;
    }
    temp.persist(out)?;
    Ok(())
}

fn write_image(list: &Path, data: &mut impl Read, file: &mut File) -> Result<()> {
    let mut lines = BufReader::new(File::open(list)?).lines();
    let version: u32 = lines
        .next()
        .context("missing transfer list version")??
        .trim()
        .parse()?;
    ensure!(
        (1..=4).contains(&version),
        "unsupported transfer list version {version}"
    );
    let _: u64 = lines
        .next()
        .context("missing block count")??
        .trim()
        .parse()?;
    if version >= 2 {
        for _ in 0..2 {
            let _: u64 = lines
                .next()
                .context("missing stash header")??
                .trim()
                .parse()?;
        }
    }
    let mut maximum = 0;
    let mut buf = vec![0; BUFFER_SIZE];
    for line in lines {
        let line = line?;
        let mut fields = line.split_whitespace();
        let Some(command) = fields.next() else {
            continue;
        };
        match command {
            "erase" | "zero" | "new" => {}
            command if command.starts_with(|c: char| c.is_ascii_digit()) => continue,
            _ => bail!("unsupported transfer command {command}"),
        }
        let mut range = fields.next().context("missing transfer range")?.split(',');
        let count: usize = range.next().context("missing range count")?.parse()?;
        ensure!(
            count.is_multiple_of(2) && range.clone().count() == count,
            "invalid transfer range count"
        );
        for _ in 0..count / 2 {
            let begin: u64 = range.next().context("missing start block")?.parse()?;
            let end: u64 = range.next().context("missing end block")?.parse()?;
            ensure!(
                begin <= end && end <= (i64::MAX as u64 / 4096),
                "invalid transfer block range"
            );
            maximum = maximum.max(end * 4096);
            if command == "new" {
                let mut bytes = (end - begin) * 4096;
                file.seek(SeekFrom::Start(begin * 4096))?;
                while bytes > 0 {
                    let count = bytes.min(buf.len() as u64) as usize;
                    data.read_exact(&mut buf[..count])
                        .context("truncated new.dat")?;
                    file.write_all(&buf[..count])?;
                    bytes -= count as u64;
                }
            }
        }
    }
    ensure!(data.read(&mut [0])? == 0, "new.dat has trailing data");
    file.set_len(maximum)?;
    Ok(())
}
