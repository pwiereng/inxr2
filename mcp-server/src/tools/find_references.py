"""find_references tool: Find all usages of a symbol across indexed repos."""

from __future__ import annotations

from typing import Any

from src.client import Inxr2Client
from src.errors import McpToolError
from src.references import fetch_references_by_name
from src.staleness import check_staleness, prepend_warning
from src.urls import build_browse_url

TOOL_NAME = "find_references"

TOOL_DESCRIPTION = (
    "Find all usages of a symbol across all indexed repositories. "
    "Returns cross-repo references including imports, calls, type annotations, "
    "and other usages — results come from the semantic index, not text search. "
    "Use ref_type to narrow results (e.g. 'call' for callers only, 'type_annotation' "
    "for type-checking impact). If you need both the definition and references, "
    "use explain_symbol instead — it returns both in one call. "
    "Only places that name the symbol are found: uses through an inferred type "
    "(e.g. a Swift `.caseName` where the enum is expected) are not, so also use "
    "search_code or grep when you need complete coverage."
)

# Per-repository page size for the references endpoint (the API allows 500)
_REFERENCE_LIMIT = 100

TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": "Symbol name to find references for (e.g. 'DatabaseConnection')",
        },
        "repository": {
            "type": "string",
            "description": "Filter to a specific repository name (optional)",
        },
        "ref_type": {
            "type": "string",
            "description": "Filter by reference type (optional)",
            "enum": ["import", "call", "usage", "type_annotation"],
        },
        "branch": {
            "type": "string",
            "description": "Branch name to search in (optional, defaults to latest indexed)",
        },
        "commit": {
            "type": "string",
            "description": "Specific commit hash to search at (optional, overrides branch)",
        },
    },
    "required": ["name"],
}


async def handle(
    client: Inxr2Client,
    arguments: dict[str, Any],
    frontend_url: str | None = None,
) -> str:
    name = arguments["name"]
    repository = arguments.get("repository")
    ref_type = arguments.get("ref_type")
    branch = arguments.get("branch")
    commit = arguments.get("commit")

    # commit requires repository (API returns 400 otherwise)
    if commit and not repository:
        raise McpToolError("'commit' requires 'repository' to be specified.")

    # Resolve repository and check staleness
    staleness_warning = None
    repository_id = None
    if repository:
        staleness = await check_staleness(client, repository)
        staleness_warning = staleness.warning
        repository_id = staleness.repo_data["id"]

    # Step 2: Find matching symbols by exact name
    symbol_params: dict[str, Any] = {}
    if repository_id is not None:
        symbol_params["repository_id"] = repository_id
    if branch:
        symbol_params["branch"] = branch
    if commit:
        symbol_params["commit"] = commit
    symbols_data = await client.get(
        f"/api/symbols/by-name/{name}", params=symbol_params
    )

    if not symbols_data["items"]:
        return prepend_warning(
            f"No symbols found matching '{name}'.", staleness_warning
        )

    # Step 3: Get references. by_name=true returns the name's references for the
    # whole repository, so a type and its same-named extensions share one set:
    # fetch it once per repository, not once per symbol (#641).
    ref_params: dict[str, Any] = {"limit": _REFERENCE_LIMIT}
    if branch:
        ref_params["branch"] = branch
    if commit:
        ref_params["commit"] = commit
    fetched = await fetch_references_by_name(client, symbols_data["items"], ref_params)
    all_references: list[dict[str, Any]] = [
        {
            "file": ref.get("source_file_path", "unknown"),
            "line": ref.get("source_line"),
            "column": ref.get("source_column"),
            "type": ref.get("reference_type", "unknown"),
            "context": ref.get("reference_text", ""),
        }
        for ref in fetched.items
    ]
    truncated = fetched.total > len(fetched.items)

    # Step 4: Filter by ref_type if specified
    if ref_type:
        all_references = [r for r in all_references if r["type"] == ref_type]

    # Step 5: Format output
    lines = [f"References for '{name}': {len(all_references)} found"]
    if truncated:
        filtered = ", before the ref_type filter" if ref_type else ""
        lines.append(
            f"  Note: showing the first {len(fetched.items)} of {fetched.total} "
            f"references{filtered} — results are truncated."
        )
    if not all_references:
        lines.append("No references found.")
    else:
        for ref in all_references:
            location = _format_location(ref)
            lines.append(f"  [{ref['type']}] {location}")
            if ref["context"]:
                lines.append(f"    {ref['context']}")

            # Add browse URL when repository is known
            if frontend_url and repository and ref["file"] and ref["file"] != "unknown":
                url = build_browse_url(
                    frontend_url,
                    repository,
                    ref["file"],
                    line=ref["line"],
                    branch=branch,
                    commit=commit,
                )
                lines.append(f"    {url}")

    return prepend_warning("\n".join(lines), staleness_warning)


def _format_location(ref: dict[str, Any]) -> str:
    """``file:line:col`` (1-based column), so same-line references stay distinct."""
    if not ref["line"]:
        return str(ref["file"])
    location = f"{ref['file']}:{ref['line']}"
    if ref["column"] is not None:
        location += f":{ref['column'] + 1}"
    return location
