"""Knowledge base ingestion pipeline into PostgreSQL + pgvector with French FTS."""

import argparse
import datetime as dt
import fnmatch
import json
from pathlib import Path
from typing import Literal

import sqlalchemy as sa
import yaml
from pypdf import PdfReader
from sqlalchemy import text

from app.config import get_settings
from app.rag.chunking import ParentChunk, chunk_markdown
from app.rag.embeddings import EMBEDDING_DIM, embed, embedding_model_id, to_pgvector

SUPPORTED_EXTENSIONS = {".md", ".pdf"}
VALIDITY_PATH = Path(__file__).resolve().parents[2] / "config" / "kb_validity.yaml"


def load_validity(path: Path = VALIDITY_PATH) -> dict[str, dict[str, str]]:
    """File name -> {"valid_from", "valid_until"} (ISO dates) for documents valid for a period."""
    if not path.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    for name, period in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).items():
        entry = {}
        for key, field in (("from", "valid_from"), ("until", "valid_until")):
            value = (period or {}).get(key)
            if value:
                entry[field] = (value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value))).isoformat()
        out[name] = entry
    return out


def init_db(engine: sa.Engine) -> None:
    """Create pgvector extension, parent/child tables, and hybrid search indexes."""
    ddl_statements = [
        "CREATE EXTENSION IF NOT EXISTS vector;",
        """
        CREATE TABLE IF NOT EXISTS kb_parents (
            id SERIAL PRIMARY KEY,
            source_file TEXT NOT NULL,
            parent_index INTEGER NOT NULL,
            content TEXT NOT NULL,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """,
        f"""
        CREATE TABLE IF NOT EXISTS kb_children (
            id SERIAL PRIMARY KEY,
            parent_id INTEGER NOT NULL REFERENCES kb_parents(id) ON DELETE CASCADE,
            source_file TEXT NOT NULL,
            child_index INTEGER NOT NULL,
            content TEXT NOT NULL,
            embedding vector({EMBEDDING_DIM}) NOT NULL,
            fts_french tsvector GENERATED ALWAYS AS (to_tsvector('french', content)) STORED,
            metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """,
        # Which embedding model the vectors come from: retrieval refuses another one.
        "CREATE TABLE IF NOT EXISTS kb_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);",
        "CREATE INDEX IF NOT EXISTS idx_kb_children_parent_id ON kb_children(parent_id);",
        "CREATE INDEX IF NOT EXISTS idx_kb_children_fts ON kb_children USING GIN(fts_french);",
        """
        CREATE INDEX IF NOT EXISTS idx_kb_children_embedding
        ON kb_children USING hnsw (embedding vector_cosine_ops);
        """,
    ]

    with engine.begin() as conn:
        for stmt in ddl_statements:
            conn.execute(text(stmt))


def _extract_text(file_path: Path) -> str:
    """Extract plain text from a Markdown or PDF file."""
    suffix = file_path.suffix.lower()
    if suffix == ".md":
        return file_path.read_text(encoding="utf-8")
    if suffix == ".pdf":
        reader = PdfReader(str(file_path))
        pages = [page.extract_text() or "" for page in reader.pages]
        return "\n".join(pages)
    raise ValueError(f"Unsupported file extension: {suffix}")


def _resolve_chunk_mode(
    rel_name: str,
    default_mode: Literal["parent_child", "standard"],
    standard_patterns: list[str],
    parent_child_patterns: list[str],
) -> Literal["parent_child", "standard"]:
    """Determine chunking mode for a given file based on filename patterns."""
    file_name = Path(rel_name).name
    for pattern in standard_patterns:
        if fnmatch.fnmatch(rel_name, pattern) or fnmatch.fnmatch(file_name, pattern):
            return "standard"
    for pattern in parent_child_patterns:
        if fnmatch.fnmatch(rel_name, pattern) or fnmatch.fnmatch(file_name, pattern):
            return "parent_child"
    return default_mode



def ingest_directory(
    data_dir: Path,
    default_mode: Literal["parent_child", "standard"] = "parent_child",
    standard_patterns: list[str] | None = None,
    parent_child_patterns: list[str] | None = None,
    reset: bool = True,
) -> dict[str, int]:
    """Read Markdown and PDF files from data_dir, chunk, embed, and store in Postgres."""
    settings = get_settings()
    if not settings.mistral_api_key:
        raise ValueError("MISTRAL_API_KEY is missing in .env")
    model_id = embedding_model_id()

    engine = sa.create_engine(settings.database_url)
    init_db(engine)

    kb_files = sorted(
        p for p in data_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
    )
    if not kb_files:
        raise FileNotFoundError(f"No .md or .pdf files found in {data_dir.resolve()}")

    std_pats = standard_patterns or []
    pc_pats = parent_child_patterns or []

    if reset:
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE TABLE kb_children, kb_parents RESTART IDENTITY CASCADE;"))
            conn.execute(text("INSERT INTO kb_meta (key, value) VALUES ('embedding_model', :m) "
                              "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"), {"m": model_id})
    else:
        with engine.connect() as conn:
            stored = conn.execute(text("SELECT value FROM kb_meta WHERE key = 'embedding_model'")).scalar()
        if stored and stored != model_id:
            raise ValueError(f"the KB was ingested with {stored}, not {model_id}: ingest without --no-reset")

    total_parents = 0
    total_children = 0
    validity = load_validity()

    for file_path in kb_files:
        rel_name = str(file_path.relative_to(data_dir))
        file_mode = _resolve_chunk_mode(rel_name, default_mode, std_pats, pc_pats)
        raw_text = _extract_text(file_path)

        parents: list[ParentChunk] = chunk_markdown(
            text=raw_text,
            source_name=rel_name,
            mode=file_mode,
        )

        if not parents:
            print(f"Skipped empty file: {rel_name}")
            continue
        period = validity.get(file_path.name, {})
        if period:  # on parents and children: the search filters children before fusion
            for parent in parents:
                parent.metadata.update(period)
                for child in parent.children:
                    child.metadata.update(period)

        all_child_texts = [
            child.content for parent in parents for child in parent.children
        ]
        embeddings = embed(all_child_texts)
        emb_cursor = 0

        with engine.begin() as conn:
            for parent in parents:
                res = conn.execute(
                    text(
                        """
                        INSERT INTO kb_parents (source_file, parent_index, content, metadata)
                        VALUES (:source_file, :parent_index, :content, CAST(:metadata AS jsonb))
                        RETURNING id;
                        """
                    ),
                    {
                        "source_file": rel_name,
                        "parent_index": parent.index,
                        "content": parent.content,
                        "metadata": json.dumps(parent.metadata),
                    },
                )
                parent_id = res.scalar_one()
                total_parents += 1

                for child in parent.children:
                    vec_str = to_pgvector(embeddings[emb_cursor])
                    emb_cursor += 1

                    conn.execute(
                        text(
                            """
                            INSERT INTO kb_children (
                                parent_id, source_file, child_index, content, embedding, metadata
                            )
                            VALUES (
                                :parent_id, :source_file, :child_index, :content,
                                CAST(:embedding AS vector), CAST(:metadata AS jsonb)
                            );
                            """
                        ),
                        {
                            "parent_id": parent_id,
                            "source_file": rel_name,
                            "child_index": child.index,
                            "content": child.content,
                            "embedding": vec_str,
                            "metadata": json.dumps(child.metadata),
                        },
                    )
                    total_children += 1

        print(
            f"Ingested [{file_mode}] {rel_name}: "
            f"{len(parents)} parents, {emb_cursor} children"
        )

    faq = 0
    if reset:  # approved back-office answers (P9) live in kb_candidates: put them back
        with engine.begin() as conn:
            if conn.execute(text("SELECT to_regclass('kb_candidates')")).scalar():
                from app.escalation.knowledge import reingest_approved

                faq = reingest_approved(conn)
        if faq:
            print(f"Re-added approved back-office answers: {faq} passages")
    return {
        "faq_passages": faq,
        "files": len(kb_files),
        "parents": total_parents,
        "children": total_children,
    }


def main() -> None:
    """CLI entrypoint for knowledge base ingestion."""
    parser = argparse.ArgumentParser(description="Ingest KB files into PostgreSQL + pgvector.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data"),
        help="Directory containing Markdown or PDF knowledge base files.",
    )
    parser.add_argument(
        "--default-mode",
        choices=["parent_child", "standard"],
        default="parent_child",
        help="Default chunking strategy when a file does not match any pattern.",
    )
    parser.add_argument(
        "--standard-files",
        nargs="*",
        default=[],
        help="Filename patterns (e.g., '*.pdf' 'faq.md') forced to standard mode.",
    )
    parser.add_argument(
        "--parent-child-files",
        nargs="*",
        default=[],
        help="Filename patterns forced to parent_child mode.",
    )
    parser.add_argument(
        "--no-reset",
        action="store_true",
        help="Append to existing tables instead of truncating first.",
    )
    args = parser.parse_args()

    stats = ingest_directory(
        data_dir=args.data_dir,
        default_mode=args.default_mode,
        standard_patterns=args.standard_files,
        parent_child_patterns=args.parent_child_files,
        reset=not args.no_reset,
    )
    print(
        f"\nIngestion complete ({embedding_model_id()}): {stats['files']} files | "
        f"{stats['parents']} parent chunks | {stats['children']} child chunks"
    )


if __name__ == "__main__":
    main()
