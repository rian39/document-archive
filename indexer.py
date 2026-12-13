import argparse
import hashlib
import json
import sqlite3
import textwrap
from pathlib import Path
import pymupdf as fitz
import numpy as np
import ollama

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_DB = SCRIPT_DIR / "pdf_index.sqlite"

EMBED_MODEL = "bge-m3"
CHAT_MODEL = "qwen3.5:4b"

CHUNK_CHARS = 2400      # ~500-600 words; well inside bge-m3's 8K token window
OVERLAP_CHARS = 350
BATCH_SIZE = 16


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def chunk_page_text(
    text: str,
    chunk_chars: int = CHUNK_CHARS,
    overlap: int = OVERLAP_CHARS,
) -> list[str]:
    cleaned = " ".join(text.split())
    if not cleaned:
        return []
    if len(cleaned) <= chunk_chars:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    step = max(1, chunk_chars - overlap)
    while start < len(cleaned):
        end = min(len(cleaned), start + chunk_chars)
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end == len(cleaned):
            break
        start += step
    return chunks


def extract_pdf_chunks(pdf_path: Path) -> list[tuple[int, int, str]]:
    """Return list of (page_num_1based, chunk_idx_on_page, chunk_text)."""
    out: list[tuple[int, int, str]] = []
    with fitz.open(pdf_path) as doc:
        for page_idx, page in enumerate(doc):
            raw = page.get_text("text", sort=True)
            for c_idx, chunk in enumerate(chunk_page_text(raw)):
                out.append((page_idx + 1, c_idx, chunk))
    return out


def embed_batch(texts: list[str], model: str = EMBED_MODEL) -> np.ndarray:
    """Call Ollama /api/embed and return L2-normalized float32 vectors of shape (N, D)."""
    resp = ollama.embed(model=model, input=texts)
    vecs = np.asarray(resp["embeddings"], dtype=np.float32)
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    return vecs / norms


def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS files (
            file_path TEXT PRIMARY KEY,
            sha256 TEXT NOT NULL,
            num_chunks INTEGER NOT NULL,
            indexed_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT NOT NULL,
            page_num INTEGER NOT NULL,
            chunk_idx INTEGER NOT NULL,
            text TEXT NOT NULL,
            dim INTEGER NOT NULL,
            embedding BLOB NOT NULL,
            FOREIGN KEY (file_path) REFERENCES files(file_path) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_path);
        """
    )
    conn.commit()
    return conn


def index_directory(pdf_dir: Path, db_path: Path, model: str = EMBED_MODEL) -> None:
    conn = init_db(db_path)
    existing = {
        row[0]: row[1]
        for row in conn.execute("SELECT file_path, sha256 FROM files").fetchall()
    }

    pdf_files = sorted(pdf_dir.rglob("*.pdf"))
    seen_paths = {str(p.resolve()) for p in pdf_files}

    deleted = [p for p in existing if p not in seen_paths]
    for p in deleted:
        conn.execute("DELETE FROM chunks WHERE file_path = ?", (p,))
        conn.execute("DELETE FROM files WHERE file_path = ?", (p,))
    if deleted:
        conn.commit()

    for path in pdf_files:
        resolved = str(path.resolve())
        digest = sha256_file(path)

        if existing.get(resolved) == digest:
            continue

        print(f"Indexing: {path.name}")
        chunks = extract_pdf_chunks(path)
        conn.execute("DELETE FROM chunks WHERE file_path = ?", (resolved,))

        inserted = 0
        for i in range(0, len(chunks), BATCH_SIZE):
            batch = chunks[i : i + BATCH_SIZE]
            batch_texts = [item[2] for item in batch]
            vecs = embed_batch(batch_texts, model=model)

            rows = [
                (
                    resolved,
                    page_num,
                    chunk_idx,
                    text,
                    int(vecs.shape[1]),
                    vecs[j].tobytes(),
                )
                for j, (page_num, chunk_idx, text) in enumerate(batch)
            ]
            conn.executemany(
                """
                INSERT INTO chunks (file_path, page_num, chunk_idx, text, dim, embedding)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            inserted += len(rows)

        conn.execute(
            """
            INSERT INTO files (file_path, sha256, num_chunks)
            VALUES (?, ?, ?)
            ON CONFLICT(file_path) DO UPDATE SET
                sha256 = excluded.sha256,
                num_chunks = excluded.num_chunks,
                indexed_at = CURRENT_TIMESTAMP
            """,
            (resolved, digest, inserted),
        )
        conn.commit()

    conn.close()
    print("Done.")


def search_index(
    db_path: Path,
    query: str,
    top_k: int = 5,
    model: str = EMBED_MODEL,
) -> list[dict]:
    if not db_path.exists():
        raise FileNotFoundError(f"Index database not found: {db_path}")

    q_vec = embed_batch([query], model=model)[0]

    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT file_path, page_num, text, dim, embedding FROM chunks").fetchall()
    conn.close()

    if not rows:
        return []

    paths = [r[0] for r in rows]
    pages = [r[1] for r in rows]
    texts = [r[2] for r in rows]
    dim = rows[0][3]
    mat = np.vstack([np.frombuffer(r[4], dtype=np.float32).reshape(dim) for r in rows])

    # L2-normalized vectors mean dot product equals cosine similarity
    scores = mat @ q_vec
    top_idx = np.argsort(scores)[::-1][:top_k]

    return [
        {
            "score": float(scores[idx]),
            "file": Path(paths[idx]).name,
            "path": paths[idx],
            "page": pages[idx],
            "text": texts[idx],
        }
        for idx in top_idx
    ]


def make_excerpt(text: str, max_chars: int = 700) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    cutoff = cleaned.rfind(" ", 0, max_chars)
    if cutoff == -1:
        cutoff = max_chars
    return cleaned[:cutoff].rstrip() + "..."


def format_hits(
    hits: list[dict],
    max_chars: int = 700,
    style: str = "pretty",
    width: int = 88,
) -> str:
    if not hits:
        return "No matching passages found."

    display_hits = [
        {
            "score": h["score"],
            "file": h["file"],
            "path": h["path"],
            "page": h["page"],
            "snippet": make_excerpt(h["text"], max_chars=max_chars),
        }
        for h in hits
    ]

    if style == "json":
        return json.dumps(display_hits, indent=2, ensure_ascii=False)

    blocks: list[str] = []
    for rank, h in enumerate(display_hits, start=1):
        wrapped = textwrap.fill(
            h["snippet"],
            width=width,
            initial_indent="    ",
            subsequent_indent="    ",
        )
        if style == "plain":
            blocks.append(
                f"[{rank}] score={h['score']:.3f} | {h['file']} (p. {h['page']})\n{wrapped}"
            )
        else:
            blocks.append(
                f"\033[1m[{rank}]\033[0m \033[36m{h['file']}\033[0m "
                f"\033[33mp. {h['page']}\033[0m "
                f"\033[2m(sim: {h['score']:.3f})\033[0m\n{wrapped}"
            )

    return "\n\n".join(blocks)


def synthesize_answer(query: str, hits: list[dict], chat_model: str = CHAT_MODEL) -> str:
    if not hits:
        return "No relevant passages were retrieved from the index, so nothing can be synthesized."

    context_blocks: list[str] = []
    for idx, h in enumerate(hits, start=1):
        context_blocks.append(
            f"[Source {idx} | File: {h['file']} | Page: {h['page']} | Similarity: {h['score']:.3f}]\n{h['text']}"
        )

    context_str = "\n\n---\n\n".join(context_blocks)

    system_prompt = (
        "You are a careful research assistant answering questions strictly from provided PDF excerpts.\n"
        "Rules:\n"
        "1. Rely only on the supplied excerpts. Do not invent facts, page numbers, or claims not supported by the text.\n"
        "2. Cite sources inline as [filename.pdf, p. N] whenever you state a claim or point.\n"
        "3. Note tensions, caveats, or gaps across excerpts rather than smoothing them over.\n"
        "4. If the excerpts do not answer part of the question, say clearly what is missing."
    )

    user_prompt = (
        f"Question / Topic:\n{query}\n\n"
        f"Retrieved Excerpts:\n{context_str}"
    )

    resp = ollama.chat(
        model=chat_model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        options={"temperature": 0.2},
    )
    return resp["message"]["content"].strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Index, search, and synthesize from PDFs with Ollama."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_idx = sub.add_parser("index", help="Build or update the PDF index")
    p_idx.add_argument("pdf_dir", type=Path)
    p_idx.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_idx.add_argument("--embed-model", type=str, default=EMBED_MODEL)

    p_qry = sub.add_parser("query", help="Search the PDF index")
    p_qry.add_argument("query", type=str)
    p_qry.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_qry.add_argument("-k", type=int, default=5)
    p_qry.add_argument("--chars", type=int, default=700, help="Excerpt length when displaying hits")
    p_qry.add_argument("--format", choices=["pretty", "plain", "json"], default="pretty")
    p_qry.add_argument(
        "--synthesize",
        action="store_true",
        help="Synthesize a cited answer using a local Ollama chat model",
    )
    p_qry.add_argument(
        "--chat-model",
        type=str,
        default=CHAT_MODEL,
        help="Local Ollama model for synthesis",
    )
    p_qry.add_argument("--embed-model", type=str, default=EMBED_MODEL)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.cmd == "index":
        index_directory(args.pdf_dir, args.db, model=args.embed_model)
    elif args.cmd == "query":
        hits = search_index(args.db, args.query, top_k=args.k, model=args.embed_model)
        if args.synthesize:
            synthesis = synthesize_answer(args.query, hits, chat_model=args.chat_model)
            if args.format == "json":
                print(
                    json.dumps(
                        {
                            "query": args.query,
                            "chat_model": args.chat_model,
                            "synthesis": synthesis,
                            "sources": [
                                {"file": h["file"], "page": h["page"], "score": h["score"]}
                                for h in hits
                            ],
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            else:
                print("=== SYNTHESIS ===\n")
                print(synthesis)
                print("\n=== RETRIEVED EXCERPTS ===\n")
                print(format_hits(hits, max_chars=args.chars, style=args.format))
        else:
            print(format_hits(hits, max_chars=args.chars, style=args.format))


if __name__ == "__main__":
    main()
