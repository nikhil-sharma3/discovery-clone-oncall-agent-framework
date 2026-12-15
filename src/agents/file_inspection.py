"""Content-based file inspection shared by Playground and Slack.

Supported formats (verified from actual bytes, never blindly sent as octet-stream):
- Text & code: .txt, .log, .md, .toml, .yaml/.yml, .proto/.textproto, .py, .go, .js/.ts, .java, .kt, .swift, .rs, .sh, .sql, etc.
- Structured text: JSON (.json, .jsonl, .har, .chlsj), XML (.xml, .chlsx, .plist, .svg), CSV, HTML
- Documents: PDF (.pdf)
- Binary captures: Protocol Buffers (.pb/.protobuf/.binpb) and Charles Proxy sessions (.chls) -> local inspection only
- Images: PNG, JPEG, GIF, WebP, BMP, TIFF, HEIF/AVIF (verified via Pillow)
- Videos: MP4, MOV, WebM, MKV, AVI, etc. -> local JPEG keyframe extraction via ffmpeg (never raw video to LLM)
- Audio: MP3, WAV, M4A, OGG, FLAC, AAC, etc. -> ignored completely
"""

from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import shutil
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_AUDIO_EXTENSIONS = frozenset(
    {
        ".mp3",
        ".wav",
        ".m4a",
        ".m4b",
        ".ogg",
        ".oga",
        ".opus",
        ".flac",
        ".aac",
        ".wma",
        ".aiff",
        ".aif",
        ".amr",
        ".mid",
        ".midi",
        ".caf",
    }
)
_AUDIO_FILETYPES = frozenset(ext.lstrip(".") for ext in _AUDIO_EXTENSIONS)

_VIDEO_EXTENSIONS = frozenset(
    {
        ".mp4",
        ".mov",
        ".m4v",
        ".avi",
        ".mkv",
        ".webm",
        ".flv",
        ".wmv",
        ".mpg",
        ".mpeg",
        ".3gp",
        ".3g2",
        ".ogv",
        ".ts",
        ".mts",
    }
)
_VIDEO_FILETYPES = frozenset(ext.lstrip(".") for ext in _VIDEO_EXTENSIONS)

_PROTOBUF_BINARY_EXTENSIONS = frozenset({".pb", ".protobuf", ".binpb", ".protobin"})
_CHARLES_BINARY_EXTENSIONS = frozenset({".chls"})
_LOCAL_CAPTURE_EXTENSIONS = frozenset(
    {".har", ".chls", ".pb", ".protobuf", ".binpb", ".protobin"}
)

_ISO_AUDIO_BRANDS = frozenset({b"M4A ", b"M4B ", b"M4P ", b"mp4a", b"f4a ", b"f4b "})
_ISO_VIDEO_BRANDS = frozenset(
    {
        b"mp41",
        b"mp42",
        b"isom",
        b"iso2",
        b"avc1",
        b"mp4v",
        b"qt  ",
        b"M4V ",
        b"3gp4",
        b"3gp5",
        b"3gp6",
        b"3g2a",
        b"f4v ",
        b"dash",
    }
)
_ISO_IMAGE_BRANDS = frozenset({b"heic", b"heix", b"mif1", b"msf1", b"avif"})

_PIL_FORMAT_TO_MIME = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "BMP": "image/bmp",
    "TIFF": "image/tiff",
    "ICO": "image/x-icon",
}

_BINARY_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"PK\x03\x04", "zip archive"),
    (b"PK\x05\x06", "zip archive"),
    (b"\x1f\x8b", "gzip archive"),
    (b"BZh", "bzip2 archive"),
    (b"\xfd7zXZ\x00", "xz archive"),
    (b"7z\xbc\xaf\x27\x1c", "7z archive"),
    (b"Rar!\x1a\x07", "rar archive"),
    (b"\x7fELF", "ELF binary"),
    (b"\xfe\xed\xfa\xce", "Mach-O binary"),
    (b"\xce\xfa\xed\xfe", "Mach-O binary"),
    (b"\xfe\xed\xfa\xcf", "Mach-O binary"),
    (b"\xcf\xfa\xed\xfe", "Mach-O binary"),
    (b"\xca\xfe\xba\xbe", "Mach-O/Java binary"),
    (b"SQLite format 3\x00", "SQLite database"),
)


def is_local_capture_extension(filename: str | None) -> bool:
    if not filename:
        return False
    return Path(str(filename)).suffix.lower() in _LOCAL_CAPTURE_EXTENSIONS


def is_audio_metadata(
    *,
    filename: str | None = None,
    mime_type: str | None = None,
    filetype: str | None = None,
) -> bool:
    """Quick metadata check to skip downloading audio files before fetching bytes."""
    mt = str(mime_type or "").split(";", 1)[0].strip().lower()
    if mt.startswith("audio/"):
        return True
    ft = str(filetype or "").strip().lower().lstrip(".")
    if ft in _AUDIO_FILETYPES:
        return True
    if filename:
        ext = Path(str(filename)).suffix.lower()
        if ext in _AUDIO_EXTENSIONS:
            return True
        guessed, _ = mimetypes.guess_type(str(filename))
        if guessed and guessed.lower().startswith("audio/"):
            return True
    return False


def is_video_metadata(
    *,
    filename: str | None = None,
    mime_type: str | None = None,
    filetype: str | None = None,
) -> bool:
    """Quick metadata check for video attachments."""
    mt = str(mime_type or "").split(";", 1)[0].strip().lower()
    if mt.startswith("video/"):
        return True
    ft = str(filetype or "").strip().lower().lstrip(".")
    if ft in _VIDEO_FILETYPES:
        return True
    if filename:
        ext = Path(str(filename)).suffix.lower()
        if ext in _VIDEO_EXTENSIONS:
            return True
        guessed, _ = mimetypes.guess_type(str(filename))
        if guessed and guessed.lower().startswith("video/"):
            return True
    return False


def _verify_image_bytes(data: bytes) -> str | None:
    """Verify actual image bytes via Pillow and return the canonical image MIME type."""
    try:
        from PIL import Image
    except ImportError:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        return None

    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            img.verify()
        return _PIL_FORMAT_TO_MIME.get(fmt) or (f"image/{fmt.lower()}" if fmt else None)
    except Exception:
        return None


def _looks_like_mp3_frame(data: bytes) -> bool:
    if len(data) < 4:
        return False
    if data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        layer = (data[1] >> 1) & 0x03
        version = (data[1] >> 3) & 0x03
        bitrate_idx = (data[2] >> 4) & 0x0F
        sample_idx = (data[2] >> 2) & 0x03
        return (
            version != 0x01
            and layer != 0x00
            and bitrate_idx not in (0x00, 0x0F)
            and sample_idx != 0x03
        )
    return False


def _looks_like_charles_session(data: bytes, filename: str | None = None) -> bool:
    """Detect Charles Proxy binary .chls sessions (Java serialized stream, gzipped Java stream, or ZIP)."""
    ext = Path(str(filename)).suffix.lower() if filename else ""
    head = data[:16]
    # Raw Java serialized object stream (Charles .chls native format)
    if head.startswith(b"\xac\xed\x00\x05"):
        return True
    if ext not in _CHARLES_BINARY_EXTENSIONS:
        return False
    if head.startswith(b"PK\x03\x04"):
        return True
    if head.startswith(b"\x1f\x8b"):
        try:
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            prefix = decomp.decompress(data[:4096], 64)
            if prefix.startswith((b"\xac\xed\x00\x05", b"<?xml", b"{", b"[")):
                return True
        except Exception:
            return False
    return False


def _looks_like_protobuf_wire_format(data: bytes, *, max_bytes: int = 65_536) -> bool:
    """Validate that bytes conform cleanly to Protocol Buffers binary wire format."""
    if not data:
        return False
    buf = data[:max_bytes]
    n = len(buf)
    i = 0
    fields = 0

    def read_varint(pos: int) -> tuple[int, int] | None:
        result = 0
        shift = 0
        while pos < n and shift <= 63:
            b = buf[pos]
            pos += 1
            result |= (b & 0x7F) << shift
            if not (b & 0x80):
                return result, pos
            shift += 7
        return None

    while i < n:
        tag_res = read_varint(i)
        if tag_res is None:
            return False
        tag, i = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num == 0 or field_num > 536_870_911:
            return False
        if wire_type == 0:  # varint
            val_res = read_varint(i)
            if val_res is None:
                return False
            _, i = val_res
        elif wire_type == 1:  # 64-bit
            if i + 8 > n:
                return False
            i += 8
        elif wire_type == 2:  # length-delimited
            len_res = read_varint(i)
            if len_res is None:
                return False
            length, i = len_res
            if length < 0 or i + length > len(data):
                return False
            if i + length > n:
                return fields >= 0 and len(data) > max_bytes
            i += length
        elif wire_type == 5:  # 32-bit
            if i + 4 > n:
                return False
            i += 4
        else:
            return False
        fields += 1

    return fields >= 1 and i == n


def _sniff_text_mime(data: bytes, filename: str | None = None) -> str | None:
    """Return a verified text/JSON/XML/CSV/HTML MIME type only if bytes are genuinely readable text."""
    sample = data[:65_536]
    if not sample:
        return None

    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = sample.decode("utf-16")
        except UnicodeDecodeError:
            return None
    else:
        if b"\x00" in sample:
            return None
        try:
            text = sample.decode("utf-8")
        except UnicodeDecodeError:
            return None

    if not text:
        return None

    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t\x0c")
    if (printable / len(text)) < 0.90:
        return None

    ext = Path(str(filename)).suffix.lower() if filename else ""
    stripped = text.lstrip()
    if ext in {".json", ".har", ".chlsj"} or stripped.startswith(("{", "[")):
        try:
            if len(data) <= 2 * 1024 * 1024:
                json.loads(data.decode("utf-8"))
                return "application/json"
            if ext in {".json", ".har", ".chlsj"}:
                return "application/json"
        except (UnicodeDecodeError, ValueError):
            pass
    if ext in {".jsonl", ".ndjson"}:
        return "application/json"
    if ext == ".csv":
        return "text/csv"
    if ext in {".xml", ".chlsx", ".svg", ".plist", ".xhtml"} or stripped.startswith(
        "<?xml"
    ):
        return "text/xml"
    if ext in {".html", ".htm"}:
        return "text/html"
    # TOML, .proto, .textproto, code files (.py, .go, .java, .ts, .js, .yaml, .sh, .sql, .md, etc.)
    return "text/plain"


def classify_file_bytes(
    data: bytes,
    *,
    filename: str | None = None,
    declared_mime: str | None = None,
) -> dict[str, str]:
    """Inspect actual file bytes (magic headers + Pillow + UTF-8 + protobuf/chls checks) before any LLM use.

    Returns a dict with:
      - kind: "image" | "video" | "audio" | "pdf" | "text" | "protobuf" | "charles" | "binary"
      - mime_type: verified MIME type (never blindly trusts application/octet-stream)
      - reason: short human-readable classification reason
    """
    if not data:
        return {
            "kind": "binary",
            "mime_type": "application/octet-stream",
            "reason": "empty file",
        }

    head = data[:64]
    ext = Path(str(filename)).suffix.lower() if filename else ""
    declared_lower = str(declared_mime or "").split(";", 1)[0].strip().lower()

    # 1. Audio magic headers (ignored everywhere)
    if head.startswith(b"ID3"):
        return {
            "kind": "audio",
            "mime_type": "audio/mpeg",
            "reason": "ID3 audio header",
        }
    if head[:2] in (b"\xff\xf1", b"\xff\xf9"):
        return {
            "kind": "audio",
            "mime_type": "audio/aac",
            "reason": "ADTS AAC audio header",
        }
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return {
            "kind": "audio",
            "mime_type": "audio/wav",
            "reason": "RIFF WAVE audio header",
        }
    if head.startswith(b"fLaC"):
        return {
            "kind": "audio",
            "mime_type": "audio/flac",
            "reason": "FLAC audio header",
        }
    if head.startswith(b"OggS"):
        if b"\x80theora" in data[:256]:
            return {
                "kind": "video",
                "mime_type": "video/ogg",
                "reason": "Ogg Theora video header",
            }
        return {"kind": "audio", "mime_type": "audio/ogg", "reason": "Ogg audio header"}
    if len(head) >= 12 and head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return {
            "kind": "audio",
            "mime_type": "audio/aiff",
            "reason": "AIFF audio header",
        }
    if head.startswith((b"#!AMR", b"#!SILK")):
        return {
            "kind": "audio",
            "mime_type": "audio/amr",
            "reason": "AMR/SILK audio header",
        }
    if head.startswith(b"MThd"):
        return {
            "kind": "audio",
            "mime_type": "audio/midi",
            "reason": "MIDI audio header",
        }
    if head.startswith(b"caff"):
        return {
            "kind": "audio",
            "mime_type": "audio/x-caf",
            "reason": "CAF audio header",
        }

    # 2. ISO BMFF container (MP4 / MOV / M4A / HEIC)
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _ISO_AUDIO_BRANDS:
            return {
                "kind": "audio",
                "mime_type": "audio/mp4",
                "reason": f"ISO BMFF audio ({brand.decode('ascii', 'ignore').strip()})",
            }
        if brand in _ISO_IMAGE_BRANDS:
            verified_img = _verify_image_bytes(data)
            if verified_img:
                return {
                    "kind": "image",
                    "mime_type": verified_img,
                    "reason": "verified HEIF/AVIF image",
                }
        if brand in _ISO_VIDEO_BRANDS:
            if (
                is_audio_metadata(filename=filename, mime_type=declared_mime)
                and b"vide" not in data[:65_536]
            ):
                return {
                    "kind": "audio",
                    "mime_type": "audio/mp4",
                    "reason": "audio-only MP4 container",
                }
            vid_mime = "video/quicktime" if brand == b"qt  " else "video/mp4"
            return {
                "kind": "video",
                "mime_type": vid_mime,
                "reason": f"ISO BMFF video ({brand.decode('ascii', 'ignore').strip()})",
            }

    # 3. Other video container magic headers
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        vid_mime = "video/webm" if b"webm" in head.lower() else "video/x-matroska"
        return {
            "kind": "video",
            "mime_type": vid_mime,
            "reason": "EBML WebM/MKV video header",
        }
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return {
            "kind": "video",
            "mime_type": "video/x-msvideo",
            "reason": "RIFF AVI video header",
        }
    if head.startswith(b"FLV\x01"):
        return {
            "kind": "video",
            "mime_type": "video/x-flv",
            "reason": "FLV video header",
        }
    if head.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"):
        return {
            "kind": "video",
            "mime_type": "video/x-ms-wmv",
            "reason": "ASF/WMV video header",
        }
    if head[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return {
            "kind": "video",
            "mime_type": "video/mpeg",
            "reason": "MPEG video header",
        }
    if len(data) >= 377 and data[0] == 0x47 and data[188] == 0x47 and data[376] == 0x47:
        return {
            "kind": "video",
            "mime_type": "video/mp2t",
            "reason": "MPEG-TS video stream",
        }

    # 4. Verified images (magic + Pillow validation)
    if head.startswith(
        (
            b"\x89PNG\r\n\x1a\n",
            b"\xff\xd8\xff",
            b"GIF87a",
            b"GIF89a",
            b"BM",
            b"II*\x00",
            b"MM\x00*",
        )
    ) or (len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        verified_mime = _verify_image_bytes(data)
        if verified_mime:
            return {
                "kind": "image",
                "mime_type": verified_mime,
                "reason": "verified image bytes",
            }
        return {
            "kind": "binary",
            "mime_type": "application/octet-stream",
            "reason": "corrupt or unreadable image",
        }

    # Check raw MP3 frame sync after JPEG (0xFF 0xD8) has been ruled out
    if _looks_like_mp3_frame(head):
        return {
            "kind": "audio",
            "mime_type": "audio/mpeg",
            "reason": "MP3 frame sync header",
        }

    # 5. PDF documents
    if data.lstrip()[:5] == b"%PDF-":
        return {
            "kind": "pdf",
            "mime_type": "application/pdf",
            "reason": "PDF document header",
        }

    # 6. Charles Proxy binary session (.chls) — checked before generic zip/gzip binary signatures
    if _looks_like_charles_session(data, filename=filename):
        return {
            "kind": "charles",
            "mime_type": "application/vnd.charles-session",
            "reason": "Charles Proxy session (.chls)",
        }

    # 7. Known opaque binaries / archives / executables
    for sig, label in _BINARY_SIGNATURES:
        if head.startswith(sig):
            return {
                "kind": "binary",
                "mime_type": "application/octet-stream",
                "reason": label,
            }

    # 8. Verified UTF-8 / UTF-16 text, code, TOML, XML, JSON, HAR, .proto, .chlsj, .chlsx
    text_mime = _sniff_text_mime(data, filename=filename)
    if text_mime:
        return {
            "kind": "text",
            "mime_type": text_mime,
            "reason": f"verified {text_mime}",
        }

    # 9. Binary Protocol Buffers wire format (.pb / .protobuf / .binpb or protobuf MIME)
    if (
        ext in _PROTOBUF_BINARY_EXTENSIONS
        or "protobuf" in declared_lower
        or "x-proto" in declared_lower
    ) and _looks_like_protobuf_wire_format(data):
        return {
            "kind": "protobuf",
            "mime_type": "application/x-protobuf",
            "reason": "verified protobuf binary wire format",
        }

    # 10. Unverified / opaque binary (never send blindly as octet-stream)
    if is_audio_metadata(filename=filename, mime_type=declared_mime):
        return {
            "kind": "audio",
            "mime_type": "audio/octet-stream",
            "reason": "audio metadata",
        }
    if is_video_metadata(filename=filename, mime_type=declared_mime):
        return {
            "kind": "video",
            "mime_type": "video/octet-stream",
            "reason": "video metadata",
        }
    return {
        "kind": "binary",
        "mime_type": "application/octet-stream",
        "reason": "unrecognized binary payload",
    }


def extract_video_keyframes(
    video_path: str,
    *,
    source_name: str = "video",
    max_frames: int = 4,
    max_duration_s: int = 120,
    timeout_s: int = 15,
) -> list[dict[str, Any]]:
    """Cheaply extract up to `max_frames` scaled JPEG keyframes using local ffmpeg if installed."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not video_path or not os.path.isfile(video_path):
        return []

    stem = Path(source_name).stem[:80] or "video"
    frames: list[dict[str, Any]] = []

    try:
        with tempfile.TemporaryDirectory(prefix="video-frames-") as out_dir:
            out_pattern = os.path.join(out_dir, "frame_%02d.jpg")
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-t",
                str(max(1, int(max_duration_s))),
                "-i",
                video_path,
                "-vf",
                "fps=1/5,scale='min(1280,iw)':-2",
                "-frames:v",
                str(max(1, int(max_frames))),
                "-q:v",
                "4",
                out_pattern,
            ]
            subprocess.run(cmd, check=False, capture_output=True, timeout=timeout_s)

            extracted = sorted(Path(out_dir).glob("frame_*.jpg"))
            if not extracted:
                fallback_cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    video_path,
                    "-vf",
                    "scale='min(1280,iw)':-2",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "4",
                    os.path.join(out_dir, "frame_01.jpg"),
                ]
                subprocess.run(
                    fallback_cmd, check=False, capture_output=True, timeout=timeout_s
                )
                extracted = sorted(Path(out_dir).glob("frame_*.jpg"))

            for idx, frame_path in enumerate(extracted[:max_frames], 1):
                raw = frame_path.read_bytes()
                info = classify_file_bytes(raw, filename=frame_path.name)
                if info["kind"] == "image":
                    frames.append(
                        {
                            "filename": f"{stem}_frame_{idx}.jpg",
                            "mime_type": info["mime_type"],
                            "data": raw,
                        }
                    )
    except Exception as exc:
        logger.warning(
            "[file_inspection] video keyframe extraction skipped for %s: %s",
            source_name,
            exc,
        )
        return []

    return frames
