"""Fetch name-wide references for a set of same-named symbols, once each."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from src.client import Inxr2Client


@dataclass(frozen=True)
class NameReferences:
    """References to a name, deduplicated across same-named symbols."""

    items: list[dict[str, Any]]
    total: int  # the API's count across repositories, before its per-call limit


async def fetch_references_by_name(
    client: Inxr2Client,
    symbols: list[dict[str, Any]],
    params: dict[str, Any],
) -> NameReferences:
    """Return the references to the symbols' name, each listed once.

    ``/api/symbols/{id}/references?by_name=true`` returns every reference to
    the symbol's *name* within the symbol's repository, whichever same-named
    symbol (a type, its extensions, overloads) is asked about. So one call per
    repository covers them all; calling once per symbol repeats the same set
    (#641). ``params`` are the reference query parameters (limit, branch, commit).
    """
    representatives: dict[Any, dict[str, Any]] = {}
    for symbol in symbols:
        representatives.setdefault(symbol.get("repository_id"), symbol)

    async def fetch(symbol: dict[str, Any]) -> dict[str, Any]:
        data: dict[str, Any] = await client.get(
            f"/api/symbols/{symbol['id']}/references",
            params={**params, "by_name": "true"},
        )
        return data

    pages = await asyncio.gather(*[fetch(s) for s in representatives.values()])

    seen_ids: set[Any] = set()
    items: list[dict[str, Any]] = []
    total = 0
    for page in pages:
        page_items: list[dict[str, Any]] = page.get("items", [])
        total += page.get("total", len(page_items))
        for ref in page_items:
            ref_id = ref.get("id")
            if ref_id is not None:
                if ref_id in seen_ids:
                    continue
                seen_ids.add(ref_id)
            items.append(ref)
    return NameReferences(items=items, total=total)
