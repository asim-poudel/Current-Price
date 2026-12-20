"""Rebuild the assistant's static search index after its sources change.

Reproduces the chunking and embedding steps of notebook 07 without Kaggle:

    python scripts/build_rag_index.py          # needs GEMINI_API_KEY
    python scripts/refresh_manifest.py         # then re-hash the bundle

Sources: docs/rag_sources/static_model_evaluation.md and
models/cnn_lstm_config.json. Output goes to rag_assets/ and is copied to
backend/assets/rag/. Chunks whose text is unchanged reuse their old embedding,
so only edited sections are sent to the embedding API.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
STATIC_DOCUMENT = ROOT / "docs" / "rag_sources" / "static_model_evaluation.md"
MODEL_CONFIG = ROOT / "models" / "cnn_lstm_config.json"
OUTPUT = ROOT / "rag_assets"
BACKEND_RAG = ROOT / "backend" / "assets" / "rag"
MAX_CHUNK_CHARACTERS = 1600


def slugify(value: str) -> str:
    value = re.sub(r"[^a-z0-9]+", "_", value.lower().strip())
    return value.strip("_") or "section"


def split_long_text(text: str, max_characters: int = MAX_CHUNK_CHARACTERS) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    pieces: list[str] = []
    current: list[str] = []
    current_length = 0
    for paragraph in paragraphs:
        if current and current_length + len(paragraph) > max_characters:
            pieces.append("\n\n".join(current))
            current, current_length = [], 0
        if len(paragraph) > max_characters:
            words, temporary, temporary_length = paragraph.split(), [], 0
            for word in words:
                if temporary and temporary_length + len(word) + 1 > max_characters:
                    pieces.append(" ".join(temporary))
                    temporary, temporary_length = [], 0
                temporary.append(word)
                temporary_length += len(word) + 1
            if temporary:
                pieces.append(" ".join(temporary))
        else:
            current.append(paragraph)
            current_length += len(paragraph) + 2
    if current:
        pieces.append("\n\n".join(current))
    return pieces


def chunk_markdown(markdown: str, source_id: str) -> list[dict]:
    markdown = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", markdown, flags=re.DOTALL)
    matches = list(re.finditer(r"^(#{1,3})\s+(.+?)\s*$", markdown, flags=re.MULTILINE))
    chunks = []
    for position, match in enumerate(matches):
        heading = match.group(2).strip()
        end = matches[position + 1].start() if position + 1 < len(matches) else len(markdown)
        body = markdown[match.end():end].strip()
        if not body:
            continue
        for number, piece in enumerate(split_long_text(body), start=1):
            chunks.append(
                {
                    "chunk_id": f"{source_id}:{slugify(heading)}:{number}",
                    "source_id": source_id,
                    "title": heading,
                    "text": f"{heading}\n\n{piece}",
                }
            )
    return chunks


def flatten_json(value, prefix: str = "") -> list[str]:
    if isinstance(value, dict):
        rows = []
        for key in sorted(value):
            rows.extend(flatten_json(value[key], f"{prefix}.{key}" if prefix else key))
        return rows
    if isinstance(value, list):
        return [f"{prefix}: " + ", ".join(str(item) for item in value)]
    return [f"{prefix}: {value}"]


def build_chunks() -> tuple[list[dict], dict]:
    config = json.loads(MODEL_CONFIG.read_text(encoding="utf-8"))
    chunks = chunk_markdown(STATIC_DOCUMENT.read_text(encoding="utf-8"), "static_model_evaluation")
    config_text = "Frozen CNN-LSTM configuration\n\n" + "\n".join(flatten_json(config))
    for number, piece in enumerate(split_long_text(config_text), start=1):
        chunks.append(
            {
                "chunk_id": f"cnn_lstm_config:model_contract:{number}",
                "source_id": "cnn_lstm_config",
                "title": "Frozen model contract",
                "text": piece,
            }
        )
    unique, seen = [], set()
    for chunk in chunks:
        digest = hashlib.sha256(chunk["text"].encode("utf-8")).hexdigest()
        if digest not in seen:
            unique.append({**chunk, "text_sha256": digest})
            seen.add(digest)
    return unique, config


def fingerprint(chunks: list[dict]) -> str:
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk["chunk_id"].encode("utf-8"))
        digest.update(chunk["text_sha256"].encode("utf-8"))
    return digest.hexdigest()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value, *, ascii_only: bool = True) -> None:
    text = json.dumps(value, indent=2, ensure_ascii=ascii_only, allow_nan=False)
    path.write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    rag_config = json.loads((OUTPUT / "rag_config.json").read_text(encoding="utf-8"))
    model, dimension = rag_config["embedding_model"], rag_config["embedding_dimension"]
    chunks, config = build_chunks()

    old_chunks = json.loads((OUTPUT / "static_chunks.json").read_text(encoding="utf-8"))
    old_vectors = np.load(OUTPUT / "static_embeddings.npy", allow_pickle=False)
    reusable = {chunk["text_sha256"]: old_vectors[index] for index, chunk in enumerate(old_chunks)}

    client = None
    vectors = []
    for chunk in chunks:
        if chunk["text_sha256"] in reusable:
            vectors.append(np.asarray(reusable[chunk["text_sha256"]], dtype=np.float32))
            continue
        if client is None:
            from google import genai
            from google.genai import types

            key = os.getenv("GEMINI_API_KEY")
            if not key:
                sys.exit("GEMINI_API_KEY is required to embed changed sections.")
            client = genai.Client(api_key=key)
        instruction = (
            "Task: retrieve authoritative electricity-price forecasting documentation. "
            f"Input type: retrieval_document.\n\n{chunk['text']}"
        )
        for attempt in range(3):
            try:
                result = client.models.embed_content(
                    model=model,
                    contents=instruction,
                    config=types.EmbedContentConfig(output_dimensionality=dimension),
                )
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2**attempt)
        vector = np.asarray(result.embeddings[0].values, dtype=np.float32)
        vectors.append(vector / np.linalg.norm(vector))
        print("embedded", chunk["chunk_id"])

    embeddings = np.vstack(vectors).astype(np.float32)
    if embeddings.shape != (len(chunks), dimension):
        raise RuntimeError("Embedding matrix does not match the chunk list.")
    np.save(OUTPUT / "static_embeddings.npy", embeddings)
    write_json(OUTPUT / "static_chunks.json", chunks, ascii_only=False)
    write_json(
        OUTPUT / "static_index_metadata.json",
        {
            "schema_version": "1.0",
            "source_fingerprint": fingerprint(chunks),
            "embedding_model": model,
            "embedding_dimension": dimension,
            "chunk_count": len(chunks),
            "contains_dynamic_data": False,
        },
    )
    names = [
        "static_embeddings.npy",
        "static_chunks.json",
        "static_index_metadata.json",
        "rag_config.json",
        "rag_system_rules.txt",
    ]
    write_json(
        OUTPUT / "rag_manifest.json",
        {
            "schema_version": "1.0",
            "model_version": config.get("model_version", "cnn_lstm_frozen"),
            "contains_live_data": False,
            "assets": {
                name: {"sha256": sha256_file(OUTPUT / name), "size_bytes": (OUTPUT / name).stat().st_size}
                for name in names
            },
        },
    )
    for source in OUTPUT.iterdir():
        if source.is_file():
            shutil.copy2(source, BACKEND_RAG / source.name)
    print(f"Index rebuilt: {len(chunks)} chunks, copied to {BACKEND_RAG.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
