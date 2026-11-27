"""Shared knowledge-file discovery and loading helper for memory backends."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Union

from .memory_types import MemoryEntry, MemoryType

logger = logging.getLogger(__name__)

SUPPORTED_KNOWLEDGE_EXTENSIONS = frozenset(
    {".txt", ".md", ".rst", ".py", ".js", ".json", ".yaml", ".yml", ".pdf"}
)


def load_knowledge_entries(
    knowledge_path: Union[str, Path],
    agent_id: str,
    *,
    pdf_extractor: Optional[Callable[[Path], str]] = None,
) -> List[MemoryEntry]:
    """Read supported files under ``knowledge_path`` into ``MemoryEntry`` objects."""
    root = Path(knowledge_path)
    if not root.exists():
        raise ValueError(f"Knowledge base path does not exist: {root}")

    entries: List[MemoryEntry] = []
    for file_path in sorted(root.rglob("*")):
        if (
            not file_path.is_file()
            or file_path.suffix.lower() not in SUPPORTED_KNOWLEDGE_EXTENSIONS
        ):
            continue
        try:
            if file_path.suffix.lower() == ".pdf":
                if pdf_extractor is None:
                    logger.warning(f"Skipping PDF file without extractor: {file_path}")
                    continue
                content = pdf_extractor(file_path)
                if not content or len(content.strip()) < 50:
                    logger.warning(f"PDF file appears empty or unreadable: {file_path}")
                    continue
            else:
                content = file_path.read_text(encoding="utf-8", errors="ignore")

            entries.append(
                MemoryEntry(
                    id=None,
                    agent_id=agent_id,
                    memory_type=MemoryType.SEMANTIC,
                    content=content,
                    metadata={
                        "source_file": str(file_path),
                        "file_type": file_path.suffix,
                        "file_size": len(content),
                        "indexed_at": datetime.now().isoformat(),
                    },
                    importance=0.8,
                )
            )
        except Exception as exc:
            logger.warning(f"Failed to read knowledge file {file_path}: {exc}")
            continue
    return entries
