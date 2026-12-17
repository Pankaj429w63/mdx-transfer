"""Filesystem helpers.

Design note (see decisions.md Q1): every write that must survive a crash
is done as write-to-temp-file -> fsync -> os.replace. A rename within the
same directory is atomic on POSIX filesystems, so a reader can never see a
half-written file: it either sees the old path (not yet renamed) or the
fully-written new one.
"""
import asyncio
import hashlib
import os
from pathlib import Path

from app.config import settings

CHUNK_BUF = 1024 * 1024  # stream in 1 MiB pieces; never load a whole file


def transfer_dir(transfer_id: str) -> Path:
    return Path(settings.storage_root) / "transfers" / transfer_id


def chunks_dir(transfer_id: str) -> Path:
    return transfer_dir(transfer_id) / "chunks"


def chunk_path(transfer_id: str, index: int) -> Path:
    return chunks_dir(transfer_id) / f"{index:08d}.bin"


def files_dir() -> Path:
    return Path(settings.storage_root) / "files"


def file_path(file_id: str) -> Path:
    return files_dir() / file_id


def ensure_dirs(transfer_id: str) -> None:
    chunks_dir(transfer_id).mkdir(parents=True, exist_ok=True)
    files_dir().mkdir(parents=True, exist_ok=True)


def _write_chunk_sync(path: Path, data: bytes) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)  # atomic rename on the same filesystem


async def write_chunk_atomic(path: Path, data: bytes) -> None:
    await asyncio.to_thread(_write_chunk_sync, path, data)


def sha256_of_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_of_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(CHUNK_BUF)
            if not buf:
                break
            hasher.update(buf)
    return hasher.hexdigest()


async def sha256_of_file_async(path: Path) -> str:
    return await asyncio.to_thread(sha256_of_file, path)


def assemble_file(
    transfer_id: str,
    total_chunks: int,
    dest: Path,
    expected_sha256: str | None = None,
) -> str:
    """Stream all chunks into dest (via a temp file + atomic rename).

    If expected_sha256 is provided and does not match the assembled bytes,
    the temporary file is deleted without ever replacing dest.

    Returns the whole-file sha256. Never holds the whole file in memory —
    reads and hashes CHUNK_BUF bytes at a time per chunk file.
    """
    tmp = dest.with_suffix(".assembling")
    hasher = hashlib.sha256()
    with open(tmp, "wb") as out:
        for i in range(total_chunks):
            cpath = chunk_path(transfer_id, i)
            with open(cpath, "rb") as cf:
                while True:
                    buf = cf.read(CHUNK_BUF)
                    if not buf:
                        break
                    out.write(buf)
                    hasher.update(buf)
        out.flush()
        os.fsync(out.fileno())
    actual_sha = hasher.hexdigest()
    if expected_sha256 is not None and actual_sha != expected_sha256.lower():
        tmp.unlink(missing_ok=True)
        return actual_sha
    os.replace(tmp, dest)  # single atomic step: file becomes visible here
    return actual_sha


async def assemble_file_async(
    transfer_id: str,
    total_chunks: int,
    dest: Path,
    expected_sha256: str | None = None,
) -> str:
    return await asyncio.to_thread(
        assemble_file, transfer_id, total_chunks, dest, expected_sha256
    )


def cleanup_transfer_files(transfer_id: str) -> None:
    d = transfer_dir(transfer_id)
    if d.exists():
        for child in sorted(d.rglob("*"), reverse=True):
            try:
                if child.is_file():
                    child.unlink()
                else:
                    child.rmdir()
            except FileNotFoundError:
                pass
        try:
            d.rmdir()
        except (FileNotFoundError, OSError):
            pass


async def cleanup_transfer_files_async(transfer_id: str) -> None:
    await asyncio.to_thread(cleanup_transfer_files, transfer_id)
