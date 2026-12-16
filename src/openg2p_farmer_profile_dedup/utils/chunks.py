from collections.abc import Iterable, Iterator
from typing import TypeVar

T = TypeVar("T")


def chunked(items: Iterable[T], size: int) -> Iterator[list[T]]:
    if size <= 0:
        raise ValueError("Chunk size must be greater than zero")

    chunk: list[T] = []
    for item in items:
        chunk.append(item)
        if len(chunk) >= size:
            yield chunk
            chunk = []

    if chunk:
        yield chunk



def chunked_by_partner(pending_ids: list, size: int) -> list[list]:
    """Split pending IDs into chunks of at most `size`, keeping each farmer's IDs together.

    Chunks can run at the same time, so two chunks must never update the same
    farmer. A farmer with more IDs than `size` gets a chunk of their own.
    """
    if size <= 0:
        raise ValueError("Chunk size must be greater than zero")

    groups: dict[int, list] = {}
    for pending_id in pending_ids:
        groups.setdefault(pending_id.partner_id, []).append(pending_id)

    chunks: list[list] = []
    chunk: list = []
    for group in groups.values():
        if chunk and len(chunk) + len(group) > size:
            chunks.append(chunk)
            chunk = []
        chunk.extend(group)
    if chunk:
        chunks.append(chunk)
    return chunks
