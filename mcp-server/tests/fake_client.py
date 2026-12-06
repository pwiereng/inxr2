"""Fake INXR2 client for testing — no HTTP calls, returns canned data."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

from inxr2.domain.constants import KIND_ALIASES
from src.client import Inxr2Client
from src.errors import ApiNotFoundError


class FakeInxr2Client(Inxr2Client):
    """In-memory fake that simulates INXR2 API responses.

    Populate with data via the add_* methods, then pass to tool handlers.
    """

    def __init__(self) -> None:
        self._repositories: list[dict[str, Any]] = []
        self._symbols: list[dict[str, Any]] = []
        self._references: dict[int, list[dict[str, Any]]] = {}  # symbol_id -> refs
        self._next_reference_id = 1  # reference ids are globally unique, as in the DB
        self._search_results: list[dict[str, Any]] = []
        self._branches: dict[int, list[dict[str, Any]]] = {}  # repo_id -> branches
        self._stats: dict[int, dict[str, Any]] = {}  # repo_id -> stats
        self._stats_errors: set[int] = (
            set()
        )  # repo_ids that should raise on stats fetch
        self._commits: dict[str, list[dict[str, Any]]] = {}  # repo_name -> commits
        self._changed_files: dict[str, list[dict[str, Any]]] = (
            {}
        )  # commit_hash -> files
        # (repo_name, file_path) -> file structure response
        self._file_structures: dict[tuple[str, str], dict[str, Any]] = {}
        # (repo_name, file_path) -> error the file-structure fetch raises
        self._file_structure_errors: dict[tuple[str, str], Exception] = {}
        self._entry_points: set[int] = set()  # symbol_ids marked as entry points
        # Request log, for asserting call patterns
        self.requested_paths: list[str] = []
        self.last_params: dict[str, dict[str, Any]] = {}

    # --- Data population helpers ---

    def add_repository(
        self,
        repo_id: int,
        name: str,
        default_branch: str = "main",
        indexed_branches: list[dict[str, Any]] | None = None,
    ) -> None:
        self._repositories.append(
            {"id": repo_id, "name": name, "default_branch": default_branch}
        )
        if indexed_branches is not None:
            self._branches[repo_id] = indexed_branches

    def add_symbol(
        self,
        symbol_id: int,
        name: str,
        kind: str = "function",
        file_path: str = "src/main.py",
        start_line: int = 1,
        repository_id: int = 1,
        qualified_name: str | None = None,
        signature: str | None = None,
        docstring: str | None = None,
    ) -> None:
        self._symbols.append(
            {
                "id": symbol_id,
                "name": name,
                "kind": kind,
                "file_path": file_path,
                "start_line": start_line,
                "repository_id": repository_id,
                "qualified_name": qualified_name,
                "signature": signature,
                "docstring": docstring,
                "start_column": 0,
                "end_line": start_line + 5,
                "end_column": 0,
                "file_id": symbol_id,
            }
        )

    def add_reference(
        self,
        symbol_id: int,
        file_path: str,
        line: int,
        ref_type: str = "usage",
        text: str = "",
        column: int = 0,
    ) -> None:
        if symbol_id not in self._references:
            self._references[symbol_id] = []
        ref_id = self._next_reference_id
        self._next_reference_id += 1
        self._references[symbol_id].append(
            {
                "id": ref_id,
                "source_file_id": 1,
                "source_file_path": file_path,
                "source_line": line,
                "source_column": column,
                "target_symbol_id": symbol_id,
                "reference_text": text,
                "reference_type": ref_type,
            }
        )

    def mark_entry_point(self, symbol_id: int) -> None:
        """Mark a symbol as an entry point (excluded from dead code)."""
        self._entry_points.add(symbol_id)

    def set_stats(
        self,
        repo_id: int,
        is_stale: bool = False,
        last_indexed_commit: str | None = None,
        last_indexed_at: str | None = None,
    ) -> None:
        self._stats[repo_id] = {
            "is_stale": is_stale,
            "last_indexed_commit": last_indexed_commit,
            "last_indexed_at": last_indexed_at,
        }

    def set_stats_error(self, repo_id: int) -> None:
        """Make the stats endpoint raise an exception for this repo (to test graceful degradation)."""
        self._stats_errors.add(repo_id)

    def add_commit(
        self,
        repo_name: str,
        full_hash: str,
        message: str = "",
        author_name: str = "Test Author",
    ) -> None:
        if repo_name not in self._commits:
            self._commits[repo_name] = []
        self._commits[repo_name].append(
            {
                "hash": full_hash,
                "short_hash": full_hash[:7],
                "message": message,
                "author_name": author_name,
                "author_email": "test@example.com",
                "commit_date": "2026-03-01T12:00:00",
                "is_indexed": True,
                "tags": [],
                "is_branch_specific": False,
                "is_merge_base": False,
            }
        )

    def add_changed_file(
        self,
        commit_hash: str,
        file_path: str,
        file_id: int = 1,
        language: str | None = None,
    ) -> None:
        if commit_hash not in self._changed_files:
            self._changed_files[commit_hash] = []
        self._changed_files[commit_hash].append(
            {
                "name": file_path.rsplit("/", 1)[-1],
                "path": file_path,
                "type": "file",
                "file_id": file_id,
                "language": language,
                "children": None,
            }
        )

    def add_file_structure(
        self,
        repo_name: str,
        file_path: str,
        language: str | None = "python",
        line_count: int | None = 100,
        symbols: list[dict[str, Any]] | None = None,
    ) -> None:
        self._file_structures[(repo_name, file_path)] = {
            "file_path": file_path,
            "language": language,
            "line_count": line_count,
            "symbols": symbols or [],
        }

    def set_file_structure_error(
        self, repo_name: str, file_path: str, error: Exception
    ) -> None:
        """Make the file-structure fetch for this path raise ``error``."""
        self._file_structure_errors[(repo_name, file_path)] = error

    def add_raw_result(self, result: dict[str, Any]) -> None:
        """Append a raw search result dict directly (e.g. commit-message entries)."""
        self._search_results.append(result)

    def add_search_result(
        self,
        file_path: str,
        line: int,
        content: str,
        repository_name: str = "test-repo",
        headline: str | None = None,
    ) -> None:
        # Look up repository_id from name, default to 1
        repo_id = 1
        for repo in self._repositories:
            if repo["name"] == repository_name:
                repo_id = repo["id"]
                break
        self._search_results.append(
            {
                "id": len(self._search_results) + 1,
                "repository_id": repo_id,
                "repository_name": repository_name,
                "file_path": file_path,
                "source_line": line,
                "source_end_line": line,
                "source_type": "file_content",
                "content": content,
                "content_type": None,
                "language": None,
                "commit_hash": None,
                "branch": None,
                "rank": 1.0,
                "headline": headline,
            }
        )

    # --- Inxr2Client interface ---

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        params = params or {}
        self.requested_paths.append(path)
        self.last_params[path] = params

        # GET /api/symbols/unreferenced — referenced means "has any reference"
        if path == "/api/symbols/unreferenced":
            unref_repo_id = int(params["repository_id"])
            unref_kind = params.get("kind")
            in_scope = [s for s in self._symbols if s["repository_id"] == unref_repo_id]
            if unref_kind:
                kinds = set(KIND_ALIASES.get(unref_kind, [unref_kind]))
                in_scope = [s for s in in_scope if s["kind"] in kinds]
            unreferenced = [s for s in in_scope if not self._references.get(s["id"])]
            live = [s for s in unreferenced if s["id"] not in self._entry_points]
            first_by_name: dict[str, dict[str, Any]] = {}
            for sym in live:
                first_by_name.setdefault(sym["name"], sym)
            dead = list(first_by_name.values())
            unref_limit = int(params.get("limit", 50))
            unref_offset = int(params.get("offset", 0))
            return {
                "items": dead[unref_offset : unref_offset + unref_limit],
                "total": len(dead),
                "scanned": len(in_scope),
                "entry_points_excluded": len(unreferenced) - len(live),
                "limit": unref_limit,
                "offset": unref_offset,
            }

        # GET /api/commits
        if path == "/api/commits":
            repo_name = params.get("repo", "")
            commits = self._commits.get(repo_name, [])
            limit = int(params.get("limit", 50))
            return {"commits": commits[:limit], "total": len(commits)}

        # GET /api/repositories/by-name/{name}/tree
        # GET /api/repositories/{id}/tree
        if "/tree" in path and "/repositories/" in path:
            parts = path.split("/")
            if "by-name" in parts:
                # /api/repositories/by-name/{name}/tree
                repo_name = parts[4]
                repo_id = 1
                for repo in self._repositories:
                    if repo["name"] == repo_name:
                        repo_id = repo["id"]
                        break
            else:
                # /api/repositories/{id}/tree
                repo_id = int(parts[3])
                repo_name = ""
                for repo in self._repositories:
                    if repo["id"] == repo_id:
                        repo_name = repo["name"]
                        break
            commit_hash = params.get("commit", "")
            changed_only = params.get("changed_only") in ("true", True)
            if changed_only and commit_hash:
                files = self._changed_files.get(commit_hash, [])
            else:
                files = []
            return {
                "repository_id": repo_id,
                "repository_name": repo_name,
                "root": files,
                "total_files": len(files),
                "total_directories": 0,
            }

        # GET /api/repositories
        if path == "/api/repositories":
            return self._repositories

        # GET /api/repositories/by-name/{name}/branches
        if path.endswith("/branches") and "/repositories/" in path:
            parts = path.split("/")
            if "by-name" in parts:
                repo_name = unquote(parts[parts.index("by-name") + 1])
                repo_id = next(
                    (r["id"] for r in self._repositories if r["name"] == repo_name),
                    None,
                )
            else:
                repo_id = int(parts[3])
            return {
                "branches": (
                    self._branches.get(repo_id, []) if repo_id is not None else []
                )
            }

        # GET /api/repositories/{id}/stats
        if path.endswith("/stats") and "/repositories/" in path:
            parts = path.split("/")
            repo_id = int(parts[3])  # /api/repositories/{id}/stats
            if repo_id in self._stats_errors:
                raise Exception(f"Simulated stats error for repo {repo_id}")
            return self._stats.get(
                repo_id,
                {
                    "is_stale": False,
                    "last_indexed_commit": None,
                    "last_indexed_at": None,
                },
            )

        # GET /api/repositories/{id}
        if path.startswith("/api/repositories/") and path.count("/") == 3:
            try:
                repo_id = int(path.split("/")[-1])
                for repo in self._repositories:
                    if repo["id"] == repo_id:
                        return repo
                return {}  # Not found — caller checks for "name" key
            except ValueError:
                pass  # Not an integer ID — fall through to by-name handler

        # GET /api/repositories/by-name/{name}
        if path.startswith("/api/repositories/by-name/"):
            name = path.split("/")[-1]
            for repo in self._repositories:
                if repo["name"] == name:
                    return repo
            # Same 404 detail as the API, which doesn't name the repository
            raise ApiNotFoundError("Repository not found")

        # GET /api/symbols/by-name/{name}
        if path.startswith("/api/symbols/by-name/"):
            name = path.split("/")[-1]
            byname_repo_id: Any = params.get("repository_id")
            matches = [s for s in self._symbols if s["name"] == name]
            if byname_repo_id is not None:
                matches = [
                    s for s in matches if s["repository_id"] == int(byname_repo_id)
                ]
            return {"items": matches, "total": len(matches), "limit": 50, "offset": 0}

        # GET /api/symbols/{id}/references
        if "/references" in path and "/symbols/" in path:
            parts = path.split("/")
            symbol_id = int(parts[3])  # /api/symbols/{id}/references
            symbol = next((s for s in self._symbols if s["id"] == symbol_id), None)
            if params.get("by_name", "true") in ("true", True) and symbol is not None:
                # Like the API: every reference to the symbol's *name* within
                # the symbol's repository, whichever same-named symbol it targets.
                same_name_ids = [
                    s["id"]
                    for s in self._symbols
                    if s["name"] == symbol["name"]
                    and s["repository_id"] == symbol["repository_id"]
                ]
                refs = [
                    r for sid in same_name_ids for r in self._references.get(sid, [])
                ]
            else:
                refs = self._references.get(symbol_id, [])
            ref_limit = int(params.get("limit", 100))
            return {
                "items": refs[:ref_limit],
                "total": len(refs),
                "symbol_name": symbol["name"] if symbol else "",
            }

        # GET /api/symbols
        if path == "/api/symbols":
            import re

            query = params.get("q", "")
            mode = params.get("mode")
            kind = params.get("kind")
            sym_repo_id: Any = params.get("repository_id")
            limit = int(params.get("limit", 50))

            if mode == "regex":
                pattern = re.compile(query)
                matches = [s for s in self._symbols if pattern.search(s["name"])]
            else:
                matches = [
                    s for s in self._symbols if query.lower() in s["name"].lower()
                ]
            if kind:
                effective_kinds = set(KIND_ALIASES.get(kind, [kind]))
                matches = [s for s in matches if s["kind"] in effective_kinds]
            if sym_repo_id is not None:
                matches = [s for s in matches if s["repository_id"] == int(sym_repo_id)]
            total = len(matches)
            offset = int(params.get("offset", 0))
            matches = matches[offset : offset + limit]
            return {
                "items": matches,
                "total": total,
                "limit": limit,
                "offset": offset,
            }

        # GET /api/search/text
        if path == "/api/search/text":
            query = params.get("q", "")
            mode = params.get("mode", "keyword")
            limit = int(params.get("limit", 20))
            search_repo_id: Any = params.get("repository_id")
            matches = list(self._search_results)
            if search_repo_id is not None:
                matches = [
                    r for r in matches if r.get("repository_id") == int(search_repo_id)
                ]
            total = len(matches)
            results = matches[:limit]
            return {
                "results": results,
                "total": total,
                "query": query,
                "mode": mode,
                "limit": limit,
                "offset": 0,
            }

        # GET /api/symbols/file-structure
        if path == "/api/symbols/file-structure":
            repo_name = params.get("repo", "")
            file_path = params.get("path", "")
            key = (repo_name, file_path)
            if key in self._file_structure_errors:
                raise self._file_structure_errors[key]
            if key not in self._file_structures:
                # Same 404 detail messages as the API's FileNotFound
                if params.get("commit"):
                    detail = (
                        f"File '{file_path}' not found at commit {params['commit']}"
                    )
                elif params.get("branch"):
                    detail = (
                        f"File '{file_path}' not found on branch "
                        f"'{params['branch']}'. "
                        "This branch may not have indexed data for this file."
                    )
                else:
                    detail = f"File not found: {file_path}"
                raise ApiNotFoundError(detail)
            return self._file_structures[key]

        raise Exception(f"Unhandled path in FakeInxr2Client: {path}")

    async def post(self, path: str, json: dict[str, Any]) -> Any:
        # Fire-and-forget ingest calls are silently dropped in tests
        return None
