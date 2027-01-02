import opus

from dataclasses import dataclass, field
from typing import Callable, Iterator, Any
from pathlib import Path


@dataclass(frozen=True, kw_only=True)
class MediaFile:
    id: str
    file_path: Path
    title: str
    thumbnail: str | None
    duration: int
    source: str
    link: str
    download: Callable[[], Any] = field(repr=False)

    def duration_str(self) -> str:
        return f"{self.duration // 60}:{self.duration % 60:02d}"

    def opus_packets(self) -> Iterator[bytes]:
        return opus.encode(str(self.file_path))
