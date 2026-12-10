"""Document chunking utilities aligned with Dify Parent-Child and Standard rules."""

from dataclasses import dataclass, field
from typing import Literal


@dataclass
class ChildChunk:
    """Represents a child chunk used for vector and full-text indexing."""

    index: int
    content: str
    metadata: dict = field(default_factory=dict)


@dataclass
class ParentChunk:
    """Represents a parent chunk returned to the LLM as context."""

    index: int
    content: str
    children: list[ChildChunk] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


def _split_with_separator(
    text: str,
    separator: str,
    max_chars: int,
    chunk_overlap: int = 0,
) -> list[str]:
    """Split text by separator first, then enforce max_chars length limits."""
    raw_parts = [part.strip() for part in text.split(separator) if part.strip()]
    chunks: list[str] = []

    for part in raw_parts:
        if len(part) <= max_chars:
            chunks.append(part)
            continue

        # Fallback sliding window when a single block exceeds max_chars
        step = max(1, max_chars - chunk_overlap)
        for start in range(0, len(part), step):
            sub_part = part[start : start + max_chars].strip()
            if sub_part:
                chunks.append(sub_part)

    return chunks


def chunk_markdown(
    text: str,
    source_name: str,
    mode: Literal["parent_child", "standard"] = "parent_child",
    parent_separator: str = "***",
    parent_max_chars: int = 2500,
    child_separator: str = "\n",
    child_max_chars: int = 400,
    standard_max_chars: int = 1000,
) -> list[ParentChunk]:
    """Split a Markdown document into ParentChunk objects with nested ChildChunks.

    Args:
        text: Raw Markdown document content.
        source_name: File name or relative path for metadata tracking.
        mode: "parent_child" (*** 2500 / \\n 400) or "standard" (*** 1000).
        parent_separator: Delimiter for parent blocks.
        parent_max_chars: Maximum character count per parent chunk.
        child_separator: Delimiter for child chunks inside each parent.
        child_max_chars: Maximum character count per child chunk.
        standard_max_chars: Maximum character count when mode is "standard".

    Returns:
        List of ParentChunk instances containing their child chunks.
    """
    if not text or not text.strip():
        return []

    if mode == "standard":
        blocks = _split_with_separator(text, parent_separator, standard_max_chars)
        parents: list[ParentChunk] = []
        for p_idx, block in enumerate(blocks):
            meta = {"source": source_name, "mode": mode, "parent_index": p_idx}
            child = ChildChunk(
                index=0,
                content=block,
                metadata={**meta, "child_index": 0},
            )
            parents.append(
                ParentChunk(index=p_idx, content=block, children=[child], metadata=meta)
            )
        return parents

    parent_blocks = _split_with_separator(text, parent_separator, parent_max_chars)
    parents = []

    for p_idx, p_text in enumerate(parent_blocks):
        p_meta = {"source": source_name, "mode": mode, "parent_index": p_idx}
        child_texts = _split_with_separator(p_text, child_separator, child_max_chars)

        # Ensure every parent has at least one child chunk
        if not child_texts:
            child_texts = [p_text[:child_max_chars]]

        children = [
            ChildChunk(
                index=c_idx,
                content=c_text,
                metadata={**p_meta, "child_index": c_idx},
            )
            for c_idx, c_text in enumerate(child_texts)
        ]
        parents.append(
            ParentChunk(
                index=p_idx,
                content=p_text,
                children=children,
                metadata=p_meta,
            )
        )

    return parents
