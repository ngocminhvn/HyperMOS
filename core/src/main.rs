mod apk;
mod debloat;
mod dex;
mod image;
mod legacy;
mod partition;
mod selinux;
mod smali;
mod super_image;
mod validate;

use anyhow::{ensure, Context, Result};
use clap::{Parser, Subcommand};
use image::Image;
use std::path::PathBuf;

#[derive(Parser)]
#[command(version, about = "Host-side Android ROM build tools")]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Read or extract liblp metadata and logical partitions
    Super {
        #[command(subcommand)]
        command: SuperCommand,
    },
    /// Generate the partition fs_config and file_contexts files
    Selinux {
        dir: PathBuf,
        fs_config: PathBuf,
        file_contexts: PathBuf,
    },
    /// Convert a full Android block OTA transfer list and new.dat
    Sdat {
        transfer_list: PathBuf,
        new_dat: PathBuf,
        output: PathBuf,
        /// Decode a Brotli-compressed new.dat without writing an intermediate file
        #[arg(long)]
        brotli: bool,
    },
    /// Remove directories matching the supplied legacy debloat names
    DebloatDirectories {
        #[arg(long, required = true)]
        root: Vec<PathBuf>,
        #[arg(last = true)]
        names: Vec<String>,
    },
    /// Read metadata from an APK's binary AndroidManifest.xml
    ApkManifest {
        path: PathBuf,
        #[arg(long, default_value = "package")]
        field: apk::Field,
    },
    /// Read NUL-delimited APK paths from stdin and emit package names in the same order
    IndexApkPackages {
        #[arg(long)]
        workers: Option<usize>,
    },
    /// Inspect DEX identifier tables and report index capacity
    DexInspect { path: PathBuf },
    /// Find the single DEX declaring a class with this Smali basename
    DexFindClass {
        #[arg(long)]
        basename: String,
        #[arg(required = true)]
        paths: Vec<PathBuf>,
    },
    /// Find the unique DEX for each exact class descriptor, in argument order
    DexFindClasses {
        #[arg(long = "descriptor", required = true)]
        descriptors: Vec<String>,
        #[arg(long)]
        allow_missing: bool,
        #[arg(long)]
        map: bool,
        #[arg(required = true)]
        paths: Vec<PathBuf>,
    },
    /// Extract independent raw EROFS images with the existing native extractor
    ExtractErofs {
        #[arg(long)]
        root: PathBuf,
        #[arg(long)]
        extractor: PathBuf,
        #[arg(long, default_value_t = 2)]
        jobs: usize,
        #[arg(long)]
        probe: bool,
        #[arg(required = true)]
        partitions: Vec<String>,
    },
    /// Apply and verify a counted literal Smali edit
    SmaliReplace {
        path: PathBuf,
        #[arg(long)]
        from: String,
        #[arg(long)]
        to: String,
        #[arg(long)]
        expected: Option<usize>,
    },
    /// Run static ROM integrity checks
    Validate {
        #[command(subcommand)]
        command: ValidateCommand,
    },
}

#[derive(Subcommand)]
enum SuperCommand {
    /// List logical partition names in the selected metadata slot
    List {
        #[arg(long, default_value_t = 0)]
        slot: u32,
        #[arg(required = true)]
        images: Vec<PathBuf>,
    },
    /// Extract all or selected logical partitions in a single pass
    Extract {
        #[arg(long, default_value_t = 0)]
        slot: u32,
        #[arg(short, long)]
        partition: Vec<String>,
        #[arg(long)]
        out: PathBuf,
        #[arg(required = true)]
        images: Vec<PathBuf>,
    },
}

#[derive(Subcommand)]
enum ValidateCommand {
    /// Validate image size, sparse layout/CRC and optionally its file SHA256
    Image {
        path: PathBuf,
        #[arg(long)]
        max_bytes: Option<u64>,
        #[arg(long)]
        sha256: Option<String>,
        #[arg(long)]
        filesystem: Option<validate::Filesystem>,
    },
    /// Validate super metadata, extents, size and expected partitions
    Super {
        #[arg(long, default_value_t = 0)]
        slot: u32,
        #[arg(long)]
        max_bytes: Option<u64>,
        #[arg(long)]
        crc: bool,
        #[arg(short, long)]
        partition: Vec<String>,
        #[arg(required = true)]
        images: Vec<PathBuf>,
    },
    /// Validate all entries and embedded DEX headers in an APK/JAR
    Archive { path: PathBuf },
    /// Validate DEX headers and container layout
    Dex { path: PathBuf },
    /// Validate metadata fields and report uncertain symlinks
    Tree {
        dir: PathBuf,
        fs_config: PathBuf,
        file_contexts: PathBuf,
    },
}

fn run() -> Result<()> {
    match Cli::parse().command {
        Command::Super { command } => match command {
            SuperCommand::List { slot, images } => {
                let image = Image::open(&images, false)?;
                for part in super_image::partitions(&image, slot)? {
                    println!("{}", part.name);
                }
                Ok(())
            }
            SuperCommand::Extract {
                slot,
                partition,
                out,
                images,
            } => {
                let mut image = Image::open(&images, false)?;
                let parts = super_image::partitions(&image, slot)?;
                super_image::extract(&mut image, &parts, &partition, &out)
            }
        },
        Command::Selinux {
            dir,
            fs_config,
            file_contexts,
        } => selinux::generate(&dir, &fs_config, &file_contexts),
        Command::Sdat {
            transfer_list,
            new_dat,
            output,
            brotli,
        } => legacy::convert(&transfer_list, &new_dat, &output, brotli),
        Command::DebloatDirectories { root, names } => debloat::directories(&root, &names),
        Command::ApkManifest { path, field } => apk::manifest(&path, field),
        Command::IndexApkPackages { workers } => apk::index_packages(workers),
        Command::DexInspect { path } => dex::inspect(&path),
        Command::DexFindClass { basename, paths } => dex::find_class(&paths, &basename),
        Command::DexFindClasses {
            descriptors,
            allow_missing,
            map,
            paths,
        } => dex::find_descriptors(&paths, &descriptors, allow_missing, map),
        Command::ExtractErofs {
            root,
            extractor,
            jobs,
            probe,
            partitions,
        } => partition::extract(&root, &extractor, &partitions, jobs, probe),
        Command::SmaliReplace {
            path,
            from,
            to,
            expected,
        } => smali::replace(&path, &from, &to, expected),
        Command::Validate { command } => match command {
            ValidateCommand::Image {
                path,
                max_bytes,
                sha256,
                filesystem,
            } => validate::image(&path, max_bytes, sha256.as_deref(), filesystem),
            ValidateCommand::Super {
                slot,
                max_bytes,
                crc,
                partition,
                images,
            } => {
                let image = Image::open(&images, crc)?;
                if let Some(limit) = max_bytes {
                    ensure!(image.len <= limit, "expanded super exceeds {limit} bytes");
                }
                let parts = super_image::partitions(&image, slot)?;
                for name in partition {
                    let part = parts
                        .iter()
                        .find(|part| part.name == name)
                        .with_context(|| format!("missing logical partition {name}"))?;
                    ensure!(part.size > 0, "logical partition {name} is empty");
                }
                println!(
                    "{} logical partitions, {} expanded bytes",
                    parts.len(),
                    image.len
                );
                Ok(())
            }
            ValidateCommand::Archive { path } => validate::archive(&path),
            ValidateCommand::Dex { path } => validate::dex(&path),
            ValidateCommand::Tree {
                dir,
                fs_config,
                file_contexts,
            } => validate::tree(&dir, &fs_config, &file_contexts),
        },
    }
}

fn main() -> std::process::ExitCode {
    match run() {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("ERROR: {error:#}");
            std::process::ExitCode::FAILURE
        }
    }
}
