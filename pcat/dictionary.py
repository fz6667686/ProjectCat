from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Iterable

DEFAULT_DICTIONARY_PATH = Path(__file__).with_name("dictionary.pcatlib")
DICTIONARY_FORMAT = "pcatlib-word-map-v1"
MAX_DICTIONARY_WORDS = 65535
_ESCAPE = 0
_WORD_START = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_WORD_CONTINUE = _WORD_START | frozenset(b"0123456789")
_WORD_PATTERN = re.compile(rb"[A-Za-z_][A-Za-z_0-9]{2,}")


def load_dictionary(path: str | Path | None = None) -> tuple[list[bytes], str]:
    dictionary_path = (
        Path(path).expanduser().resolve()
        if path is not None
        else DEFAULT_DICTIONARY_PATH
    )
    try:
        raw = dictionary_path.read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read .pcatlib dictionary {dictionary_path}: {exc}") from exc

    if not isinstance(document, dict) or document.get("format") != DICTIONARY_FORMAT:
        raise ValueError(f"Unsupported .pcatlib format: {dictionary_path}")
    raw_words = document.get("words")
    if (
        not isinstance(raw_words, list)
        or not raw_words
        or len(raw_words) > MAX_DICTIONARY_WORDS
        or not all(isinstance(word, str) for word in raw_words)
    ):
        raise ValueError(
            f".pcatlib must contain between 1 and {MAX_DICTIONARY_WORDS} words"
        )

    try:
        words = validate_words(raw_words)
    except UnicodeEncodeError as exc:
        raise ValueError(f".pcatlib words must contain ASCII identifiers: {dictionary_path}") from exc
    return words, dictionary_id(words)


def validate_words(raw_words: list[object]) -> list[bytes]:
    if (
        not raw_words
        or len(raw_words) > MAX_DICTIONARY_WORDS
        or not all(isinstance(word, str) for word in raw_words)
    ):
        raise ValueError(
            f".pcatlib must contain between 1 and {MAX_DICTIONARY_WORDS} words"
        )
    words = [word.encode("ascii") for word in raw_words]
    if len(set(words)) != len(words) or any(
        not word
        or any(byte not in _WORD_CONTINUE for byte in word)
        or word[0] not in _WORD_START
        for word in words
    ):
        raise ValueError(".pcatlib contains duplicate or invalid words")
    return words


def dictionary_id(words: list[bytes]) -> str:
    canonical = json.dumps(
        {
            "format": DICTIONARY_FORMAT,
            "words": [word.decode("ascii") for word in words],
        },
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


def words_from_metadata(metadata: object) -> tuple[list[bytes], str]:
    if not isinstance(metadata, dict) or metadata.get("format") != DICTIONARY_FORMAT:
        raise ValueError("Unsupported or missing .pcatlib metadata")
    raw_words = metadata.get("words")
    if not isinstance(raw_words, list):
        raise ValueError("Invalid .pcatlib word table")
    try:
        words = validate_words(raw_words)
    except UnicodeEncodeError as exc:
        raise ValueError("Embedded .pcatlib words must be ASCII identifiers") from exc
    actual_id = dictionary_id(words)
    if metadata.get("sha256") != actual_id:
        raise ValueError("Embedded .pcatlib checksum mismatch")
    return words, actual_id


def _write_varint(value: int, output: bytearray) -> None:
    while value >= 0x80:
        output.append((value & 0x7F) | 0x80)
        value >>= 7
    output.append(value)


def _read_varint(data: bytes, position: int) -> tuple[int, int]:
    value = 0
    shift = 0
    for _ in range(5):
        if position >= len(data):
            raise ValueError("Truncated .pcatlib token ID")
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, position
        shift += 7
    raise ValueError("Invalid .pcatlib token ID")


def train_dictionary(
    source_path: str | Path,
    output_path: str | Path,
    limit: int = 25000,
    force: bool = False,
) -> Path:
    if limit < 1 or limit > MAX_DICTIONARY_WORDS:
        raise ValueError(
            f"Dictionary limit must be between 1 and {MAX_DICTIONARY_WORDS} words"
        )

    source_input = Path(source_path).expanduser()
    source_is_symlink = source_input.is_symlink()
    source = source_input.resolve()
    if not source.exists():
        raise FileNotFoundError(f"Dictionary training source not found: {source}")
    target = Path(output_path).expanduser().resolve()
    if source.is_file():
        files = [] if source == target or source_is_symlink else [source]
    elif source.is_dir():
        from pcat.packer import _collect_files

        files = [
            path
            for _, path in _collect_files(source)
            if path.resolve() != target and not path.is_symlink()
        ]
    else:
        raise ValueError(f"Dictionary training source is not a file or directory: {source}")

    frequencies: dict[bytes, int] = {}
    for path in files:
        contents = path.read_bytes()
        if b"\x00" in contents[:4096]:
            continue
        for match in _WORD_PATTERN.finditer(contents):
            token = match.group(0)
            frequencies[token] = frequencies.get(token, 0) + 1

    ranked_words = sorted(
        (
            (-(count * (len(word) - 2)), word)
            for word, count in frequencies.items()
            if count > 1
        )
    )
    words = [word.decode("ascii") for _, word in ranked_words[:limit]]
    if not words:
        raise ValueError("No repeated code words were found in the training source")

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite dictionary library: {target}")
    document = {"format": DICTIONARY_FORMAT, "words": words}
    serialized = json.dumps(document, ensure_ascii=True, indent=2) + "\n"
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(serialized, encoding="utf-8", newline="\n")
        temporary.replace(target)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
    return target


def _build_lookup(words: Iterable[bytes]) -> dict[tuple[int, bytes], list[tuple[int, bytes]]]:
    lookup: dict[tuple[int, bytes], list[tuple[int, bytes]]] = {}
    for token_id, word in enumerate(words, start=1):
        lookup.setdefault((len(word), word[:2]), []).append((token_id, word))
    return lookup


def encode_words(
    data: bytes,
    words: list[bytes],
    id_map: dict[int, int] | None = None,
) -> tuple[bytes, set[int]]:
    lookup = _build_lookup(words)
    encoded = bytearray()
    used_ids: set[int] = set()
    position = 0

    while position < len(data):
        value = data[position]
        if value == _ESCAPE:
            encoded.append(_ESCAPE)
            _write_varint(0, encoded)
            position += 1
            continue
        if value not in _WORD_START:
            encoded.append(value)
            position += 1
            continue

        end = position + 1
        while end < len(data) and data[end] in _WORD_CONTINUE:
            end += 1
        token = data[position:end]
        candidates = lookup.get((len(token), token[:2]), ())
        match_id = next(
            (token_id for token_id, candidate in candidates if candidate == token),
            None,
        )
        if match_id is None:
            encoded.extend(token)
        else:
            used_ids.add(match_id)
            encoded.append(_ESCAPE)
            _write_varint(
                id_map[match_id] if id_map is not None else match_id,
                encoded,
            )
        position = end

    return bytes(encoded), used_ids


def decode_words(data: bytes, words: list[bytes]) -> bytes:
    decoded = bytearray()
    position = 0
    while position < len(data):
        value = data[position]
        position += 1
        if value != _ESCAPE:
            decoded.append(value)
            continue
        token_id, position = _read_varint(data, position)
        if token_id == 0:
            decoded.append(_ESCAPE)
        elif token_id <= len(words):
            decoded.extend(words[token_id - 1])
        else:
            raise ValueError(f"Unknown .pcatlib token ID: {token_id}")

    return bytes(decoded)


def decode_words_v1(data: bytes, words: list[bytes]) -> bytes:
    decoded = bytearray()
    position = 0
    while position < len(data):
        value = data[position]
        position += 1
        if value != _ESCAPE:
            decoded.append(value)
            continue
        if position >= len(data):
            raise ValueError("Truncated .pcatlib token stream")

        token_id = data[position]
        position += 1
        if token_id == _ESCAPE:
            decoded.append(_ESCAPE)
        elif token_id <= len(words):
            decoded.extend(words[token_id - 1])
        else:
            raise ValueError(f"Unknown .pcatlib token ID: {token_id}")
    return bytes(decoded)
