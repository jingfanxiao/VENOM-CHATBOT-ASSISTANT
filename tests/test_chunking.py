"""Unit tests for Dify-aligned Parent-Child and Standard chunking logic."""

from app.rag.chunking import chunk_markdown


def test_parent_child_basic_splitting() -> None:
    """Verify *** splits parents and newline splits children within limits."""
    sample_md = (
        "Section 1 line A\nSection 1 line B\n"
        "***\n"
        "Section 2 line A\nSection 2 line B\nSection 2 line C"
    )
    parents = chunk_markdown(sample_md, source_name="test_doc.md", mode="parent_child")

    assert len(parents) == 2
    assert len(parents[0].children) == 2
    assert len(parents[1].children) == 3
    assert parents[0].children[0].content == "Section 1 line A"
    assert parents[1].children[2].content == "Section 2 line C"
    assert parents[0].metadata["source"] == "test_doc.md"


def test_parent_child_length_enforcement() -> None:
    """Ensure oversized parent (>2500) and child (>400) blocks are split safely."""
    long_line = "A" * 950
    sample_md = f"{long_line}\n{long_line}\n{long_line}"
    parents = chunk_markdown(
        sample_md,
        source_name="long_doc.md",
        mode="parent_child",
        parent_max_chars=2500,
        child_max_chars=400,
    )

    assert len(parents) >= 2
    for parent in parents:
        assert len(parent.content) <= 2500
        assert len(parent.children) >= 1
        for child in parent.children:
            assert len(child.content) <= 400


def test_standard_mode_splitting() -> None:
    """Verify standard mode splits by *** with 1000-char limit and 1:1 child mapping."""
    sample_md = "Block one content\n***\nBlock two content"
    parents = chunk_markdown(
        sample_md,
        source_name="std_doc.md",
        mode="standard",
        standard_max_chars=1000,
    )

    assert len(parents) == 2
    assert len(parents[0].children) == 1
    assert parents[0].content == parents[0].children[0].content == "Block one content"


def test_empty_document_returns_empty_list() -> None:
    """Verify empty or whitespace-only text yields no chunks."""
    assert chunk_markdown("   \n***\n  ", source_name="empty.md") == []
