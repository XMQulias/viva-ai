"""Image attachments that ride along with a prompt."""
from __future__ import annotations

import base64
import struct
from dataclasses import dataclass

MAX_IMAGE_BYTES = 20 * 1024 * 1024  # Hard cap per image.

_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def sniff_mime(data: bytes) -> str | None:
    """Identify an image from its magic bytes (never trust clipboard type names)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    return None


def human_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


@dataclass(frozen=True)
class ImageAttachment:
    data: bytes
    mime: str = "image/png"

    @property
    def size(self) -> int:
        return len(self.data)

    def dimensions(self) -> tuple[int, int] | None:
        """(width, height) for PNG/JPEG/GIF, else None. Best effort, never raises."""
        d = self.data
        try:
            if self.mime == "image/png" and d[12:16] == b"IHDR":
                return struct.unpack(">II", d[16:24])
            if self.mime == "image/gif":
                return struct.unpack("<HH", d[6:10])
            if self.mime == "image/jpeg":
                i = 2
                while i + 9 < len(d):
                    if d[i] != 0xFF:
                        i += 1
                        continue
                    marker = d[i + 1]
                    if marker in _JPEG_SOF:
                        h, w = struct.unpack(">HH", d[i + 5:i + 9])
                        return w, h
                    if marker == 0xFF or marker == 0x01 or 0xD0 <= marker <= 0xD9:
                        i += 2 if marker != 0xFF else 1
                        continue
                    i += 2 + struct.unpack(">H", d[i + 2:i + 4])[0]
        except (struct.error, IndexError):
            pass
        return None

    def describe(self) -> str:
        dims = self.dimensions()
        parts = [f"{dims[0]}x{dims[1]}"] if dims else []
        parts.append(human_size(self.size))
        return " · ".join(parts)

    def data_url(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode('ascii')}"
