"""Изолированная обёртка для безопасного запуска FFmpeg без блокировки и утечек."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_FFMPEG_TIMEOUT_S = 22.0
MIN_FFMPEG_TIMEOUT_S = 1.0
MAX_FFMPEG_TIMEOUT_S = 30.0

DEFAULT_THUMB_MAX_WIDTH = 960
MIN_THUMB_WIDTH = 160
MAX_THUMB_WIDTH = 1920

DEFAULT_THUMB_QUALITY = 3
MIN_THUMB_QUALITY = 2
MAX_THUMB_QUALITY = 12

DEFAULT_MIN_THUMB_BYTES = 1024
DEFAULT_MAX_THUMB_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_CONCURRENT_FFMPEG = 2
MAX_STDERR_DIAG_CHARS = 512
MAX_STDERR_CAPTURE_BYTES = 8192

LOCAL_PROTOCOLS = "file,crypto,data"
REMOTE_PROTOCOLS = "http,https,tcp,tls,crypto"

_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_URL_RE = re.compile(r"https?://[^\s'\"]+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\"]+")
_POSIX_PATH_RE = re.compile(r"/(?:[^\s'\"]+/)+[^\s'\"]+")
_SECRET_KV_RE = re.compile(
    r"((?:uuid|token|key|password|secret|authorization|cookie)\s*[:=]\s*)[^\s,;'\"]+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class FFmpegFrameResult:
    """Результат извлечения кадра видео через FFmpeg."""

    ok: bool
    returncode: int | None = None
    timed_out: bool = False
    missing_binary: bool = False
    error: str = ""
    stderr_excerpt: str = ""
    output_bytes: int = 0


def find_ffmpeg_binary(
    root_dir: Path | None = None,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Ищет исполняемый файл FFmpeg рядом с проектом или в системном PATH."""
    if root_dir is not None:
        for candidate in (
            root_dir / "ffmpeg.exe",
            root_dir / "ffmpeg",
            root_dir / "recorder" / "ffmpeg.exe",
        ):
            try:
                if candidate.is_file() and not candidate.is_symlink():
                    return str(candidate.resolve())
            except OSError:
                continue
    return which_fn("ffmpeg")


def sanitize_ffmpeg_log(raw: bytes | str | None, max_chars: int = MAX_STDERR_DIAG_CHARS) -> str:
    """Ограничивает размер stderr FFmpeg и удаляет локальные пути, URL и секреты."""
    if not raw:
        return ""
    if isinstance(raw, bytes):
        text_val = raw[-MAX_STDERR_CAPTURE_BYTES:].decode("utf-8", errors="replace")
    else:
        text_val = raw[-MAX_STDERR_CAPTURE_BYTES:]
    cleaned = _URL_RE.sub("<url>", text_val)
    cleaned = _WIN_PATH_RE.sub("<path>", cleaned)
    cleaned = _POSIX_PATH_RE.sub("<path>", cleaned)
    cleaned = _SECRET_KV_RE.sub(r"\1[REDACTED]", cleaned)
    collapsed = " ".join(cleaned.split())
    limit = max(32, int(max_chars))
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3] + "..."


def is_valid_jpeg_file(
    path: Path,
    *,
    min_bytes: int = DEFAULT_MIN_THUMB_BYTES,
    max_bytes: int = DEFAULT_MAX_THUMB_BYTES,
) -> bool:
    """Проверяет, что файл существует, не является symlink и содержит валидный JPEG."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        size = path.stat().st_size
        if size < min_bytes or size > max_bytes:
            return False
        with path.open("rb") as fh:
            head = fh.read(3)
            if head != b"\xff\xd8\xff":
                return False
            fh.seek(-2, os.SEEK_END)
            tail = fh.read(2)
            return tail == b"\xff\xd9"
    except OSError:
        return False


def _validate_input_target(input_target: str) -> tuple[bool, bool, str]:
    """Проверяет входной источник кадра: либо безопасный https URL, либо обычный локальный файл."""
    target = (input_target or "").strip()
    if not target or len(target) > 2048 or target.startswith("-"):
        return False, False, ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return False, False, ""

    low = target.lower()
    if low.startswith("https://"):
        if any(ch.isspace() for ch in target) or "#" in target:
            return False, False, ""
        return True, True, target

    if "://" in target or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
        # Не-HTTPS схемы (`http://`, `concat:`, `subfile:`, `pipe:`, `file://`) запрещены.
        if not (len(target) >= 3 and target[1] == ":" and target[2] in ("\\", "/")):
            return False, False, ""

    try:
        cand = Path(target)
        if cand.is_symlink() or not cand.is_file():
            return False, False, ""
        return True, False, str(cand.resolve())
    except OSError:
        return False, False, ""


def _terminate_child_process(proc: Any) -> bytes:
    """Гарантированно завершает дочерний процесс и считывает ограниченный stderr."""
    try:
        proc.kill()
    except Exception:
        pass
    try:
        _, stderr_data = proc.communicate(timeout=2.0)
        return stderr_data if isinstance(stderr_data, (bytes, bytearray)) else b""
    except Exception:
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        return b""


class FFmpegClient:
    """Управляет безопасным, ограниченным и наблюдаемым запуском FFmpeg."""

    def __init__(
        self,
        *,
        root_dir: Path | None = None,
        popen_factory: Callable[..., Any] = subprocess.Popen,
        which_fn: Callable[[str], str | None] = shutil.which,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT_FFMPEG,
        default_timeout_s: float = DEFAULT_FFMPEG_TIMEOUT_S,
        max_output_bytes: int = DEFAULT_MAX_THUMB_BYTES,
    ) -> None:
        self._root_dir = root_dir
        self._popen_factory = popen_factory
        self._which_fn = which_fn
        self._sem = threading.BoundedSemaphore(max(1, int(max_concurrent)))
        self._default_timeout_s = min(MAX_FFMPEG_TIMEOUT_S, max(MIN_FFMPEG_TIMEOUT_S, float(default_timeout_s)))
        self._max_output_bytes = max(DEFAULT_MIN_THUMB_BYTES, int(max_output_bytes))

    def find_binary(self) -> str | None:
        return find_ffmpeg_binary(self._root_dir, which_fn=self._which_fn)

    def is_available(self) -> bool:
        return self.find_binary() is not None

    def extract_frame(
        self,
        input_target: str,
        dest: Path,
        seek_seconds: Sequence[int] = (180, 30, 3),
        *,
        timeout_s: float | None = None,
        max_width: int = DEFAULT_THUMB_MAX_WIDTH,
        quality: int = DEFAULT_THUMB_QUALITY,
        min_bytes: int = DEFAULT_MIN_THUMB_BYTES,
    ) -> FFmpegFrameResult:
        """Извлекает один JPEG-кадр во временный файл и атомарно заменяет `dest` при успехе."""
        ffmpeg_exe = self.find_binary()
        if not ffmpeg_exe:
            return FFmpegFrameResult(ok=False, missing_binary=True, error="ffmpeg_not_found")

        valid_target, is_remote, safe_target = _validate_input_target(input_target)
        if not valid_target:
            return FFmpegFrameResult(ok=False, error="invalid_input_target")

        try:
            if dest.is_symlink():
                return FFmpegFrameResult(ok=False, error="unsafe_dest_symlink")
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return FFmpegFrameResult(ok=False, error="dest_prepare_failed")

        proto_whitelist = REMOTE_PROTOCOLS if is_remote else LOCAL_PROTOCOLS
        eff_timeout = self._default_timeout_s if timeout_s is None else min(
            MAX_FFMPEG_TIMEOUT_S, max(MIN_FFMPEG_TIMEOUT_S, float(timeout_s))
        )
        clamped_width = min(MAX_THUMB_WIDTH, max(MIN_THUMB_WIDTH, int(max_width)))
        clamped_quality = min(MAX_THUMB_QUALITY, max(MIN_THUMB_QUALITY, int(quality)))
        bounded_seeks = [min(86_400, max(0, int(s))) for s in list(seek_seconds)[:5]] or [1]

        last_result = FFmpegFrameResult(ok=False, error="frame_extraction_failed")
        tmp = dest.with_name(f".{dest.stem}.{secrets.token_hex(4)}.jpg")

        with self._sem:
            for ss in bounded_seeks:
                cmd = [
                    ffmpeg_exe,
                    "-nostdin",
                    "-y",
                    "-protocol_whitelist",
                    proto_whitelist,
                    "-ss",
                    str(ss),
                    "-i",
                    safe_target,
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={clamped_width}:-2",
                    "-q:v",
                    str(clamped_quality),
                    str(tmp),
                ]
                proc: Any = None
                try:
                    proc = self._popen_factory(
                        cmd,
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        creationflags=_WIN_NO_WINDOW,
                    )
                    _, stderr_raw = proc.communicate(timeout=eff_timeout)
                    rc = int(getattr(proc, "returncode", 1) if getattr(proc, "returncode", None) is not None else 1)
                    stderr_excerpt = sanitize_ffmpeg_log(stderr_raw)
                    if rc != 0:
                        last_result = FFmpegFrameResult(
                            ok=False,
                            returncode=rc,
                            error="ffmpeg_nonzero_exit",
                            stderr_excerpt=stderr_excerpt,
                        )
                        continue
                    if not is_valid_jpeg_file(tmp, min_bytes=min_bytes, max_bytes=self._max_output_bytes):
                        last_result = FFmpegFrameResult(
                            ok=False,
                            returncode=0,
                            error="corrupt_output",
                            stderr_excerpt=stderr_excerpt,
                        )
                        continue

                    out_size = tmp.stat().st_size
                    tmp.replace(dest)
                    if is_valid_jpeg_file(dest, min_bytes=min_bytes, max_bytes=self._max_output_bytes):
                        return FFmpegFrameResult(
                            ok=True,
                            returncode=0,
                            stderr_excerpt=stderr_excerpt,
                            output_bytes=out_size,
                        )
                    last_result = FFmpegFrameResult(ok=False, returncode=0, error="replace_failed")
                except subprocess.TimeoutExpired:
                    stderr_tail = _terminate_child_process(proc) if proc is not None else b""
                    last_result = FFmpegFrameResult(
                        ok=False,
                        timed_out=True,
                        error="ffmpeg_timeout",
                        stderr_excerpt=sanitize_ffmpeg_log(stderr_tail),
                    )
                except FileNotFoundError:
                    return FFmpegFrameResult(ok=False, missing_binary=True, error="ffmpeg_not_found")
                except OSError:
                    if proc is not None and getattr(proc, "poll", lambda: 0)() is None:
                        _terminate_child_process(proc)
                    last_result = FFmpegFrameResult(ok=False, error="ffmpeg_os_error")
                finally:
                    if proc is not None and getattr(proc, "poll", lambda: 0)() is None:
                        _terminate_child_process(proc)
                    try:
                        if tmp.exists() or tmp.is_symlink():
                            tmp.unlink(missing_ok=True)
                    except OSError:
                        pass

        return last_result
