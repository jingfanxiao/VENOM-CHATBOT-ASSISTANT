"""Document chunking utilities aligned with Dify Parent-Child and Standard rules."""

import re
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


SENTENCE_END = re.compile(r"(?<=[.!?;:])\s+")


def _units(line: str, max_chars: int) -> list[str]:
    """A line, or its sentences, or its words: pieces that never cut a word."""
    if len(line) <= max_chars:
        return [line]
    pieces: list[str] = []
    for sentence in SENTENCE_END.split(line):
        if len(sentence) <= max_chars:
            pieces.append(sentence)
            continue
        current = ""
        words = [w[i:i + max_chars] for w in sentence.split(" ") for i in range(0, max(len(w), 1), max_chars)]
        for word in words:  # a "word" longer than max_chars (no spaces at all) is cut as a last resort
            if current and len(current) + 1 + len(word) > max_chars:
                pieces.append(current)
                current = word
            else:
                current = f"{current} {word}" if current else word
        if current:
            pieces.append(current)
    return pieces


def _pack(part: str, max_chars: int) -> list[str]:
    """Split an oversized block at line, then sentence, then word boundaries.

    Lines (list items, table rows) are kept whole and packed up to ``max_chars``. A chunk
    that continues a section starts with its context: the section heading (the block's
    first line when it is a Markdown heading) and the last lead-in line ending with ":"
    ("Colonne « Statut SBB » (contrôle ENGIE) :"), so an item cut from its title keeps
    its meaning ("En attente" exists in both status columns).
    """
    lines = part.split("\n")
    heading = lines[0].strip() if lines[0].lstrip().startswith("#") else ""
    chunks: list[str] = []
    current: list[str] = []
    lead = ""

    def prefix() -> list[str]:
        return [x for x in (heading, lead) if x]

    def budget() -> int:
        return max(max_chars - sum(len(x) + 1 for x in prefix()), max_chars // 2)

    for line in lines:
        stripped = line.strip()
        for unit in _units(line, budget()):
            size = sum(len(x) + 1 for x in current)
            if current and size + len(unit) > max_chars:
                chunks.append("\n".join(current).strip())
                current = [x for x in prefix() if x != stripped]
            current.append(unit)
        if stripped.endswith(":") and not stripped.startswith(("-", "*", "#")):
            lead = stripped
    if current:
        chunks.append("\n".join(current).strip())
    return [c for c in chunks if c]


def _split_with_separator(
    text: str,
    separator: str,
    max_chars: int,
    chunk_overlap: int = 0,
) -> list[str]:
    """Split text by separator first, then pack oversized blocks without cutting words.

    ``chunk_overlap`` is kept for compatibility; blocks are no longer cut with a sliding
    window (it cut sentences and words, e.g. "le pr|oblème", and quotes failed across it).
    """
    chunks: list[str] = []
    for part in (p.strip() for p in text.split(separator)):
        if not part:
            continue
        chunks.extend([part] if len(part) <= max_chars else _pack(part, max_chars))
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
