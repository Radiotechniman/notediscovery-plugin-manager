"""GitHub API client with monorepo plugin discovery and path-specific update checks."""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple

from .plugin_inspector import inspect_plugin_source


GITHUB_API_BASE = "https://api.github.com"
GITHUB_RAW_BASE = "https://raw.githubusercontent.com"

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_IGNORED_FILENAMES = {
    "__init__.py",
    "setup.py",
    "conftest.py",
    "noxfile.py",
    "fabfile.py",
}
_IGNORED_DIR_PARTS = {
    "tests",
    "test",
    "__pycache__",
    ".git",
    ".github",
    "docs",
    "documentation",
    "examples",
    "scripts",
    "venv",
    ".venv",
    "node_modules",
}


class GitHubError(RuntimeError):
    """Raised when a GitHub API or raw fetch fails."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def sanitize_rel_path(path: str) -> str:
    """Normalize a relative POSIX path inside a GitHub repo, rejecting traversal."""
    cleaned = (path or "").strip().replace("\\", "/").strip("/")
    if not cleaned:
        return ""
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError(f"Invalid path traversal in '{path}'")
    return "/".join(parts)


def parse_repo_input(raw: str) -> Dict[str, str]:
    """
    Parse flexible user input into {repo, ref, subpath, filePath}.

    Accepts:
    - owner/repo
    - https://github.com/owner/repo
    - https://github.com/owner/repo/tree/<ref>/<subpath>
    - https://github.com/owner/repo/blob/<ref>/<filePath>
    """
    text = (raw or "").strip()
    if not text:
        raise ValueError("Repository input cannot be empty.")

    # Strip trailing .git
    if text.endswith(".git"):
        text = text[:-4]

    if _REPO_SLUG_RE.match(text):
        return {"repo": text, "ref": "", "subpath": "", "filePath": ""}

    # Handle github.com URLs (with or without scheme)
    if text.startswith("github.com/"):
        text = "https://" + text

    parsed = urllib.parse.urlparse(text)
    host = (parsed.hostname or "").lower()
    if host not in ("github.com", "www.github.com", "raw.githubusercontent.com"):
        raise ValueError(
            "Invalid GitHub repository. Use 'owner/repo' or a GitHub URL."
        )

    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError("Invalid GitHub repository URL: missing owner/repo.")

    owner, repo_name = parts[0], parts[1]
    if repo_name.endswith(".git"):
        repo_name = repo_name[:-4]
    repo = f"{owner}/{repo_name}"
    if not _REPO_SLUG_RE.match(repo):
        raise ValueError(f"Invalid repository slug '{repo}'.")

    ref = ""
    subpath = ""
    file_path = ""

    if host == "raw.githubusercontent.com" and len(parts) >= 4:
        ref = parts[2]
        rest = sanitize_rel_path("/".join(parts[3:]))
        if rest.endswith(".py"):
            file_path = rest
            parent = str(PurePosixPath(rest).parent)
            subpath = "" if parent == "." else parent
        else:
            subpath = rest
    elif len(parts) >= 4 and parts[2] in ("tree", "blob"):
        kind = parts[2]
        ref = parts[3]
        rest = sanitize_rel_path("/".join(parts[4:]))
        if kind == "blob" and rest.endswith(".py"):
            file_path = rest
            parent = str(PurePosixPath(rest).parent)
            subpath = "" if parent == "." else parent
        else:
            subpath = rest

    return {
        "repo": repo,
        "ref": ref,
        "subpath": subpath,
        "filePath": file_path,
    }


def _is_candidate_plugin_path(rel_path: str, subpath_filter: str = "") -> bool:
    """Filter GitHub tree entries to plausible NoteDiscovery plugin Python files."""
    if not rel_path.endswith(".py"):
        return False

    if subpath_filter:
        prefix = subpath_filter.rstrip("/") + "/"
        if not rel_path.startswith(prefix) and rel_path != subpath_filter:
            return False
        effective = rel_path[len(prefix):] if rel_path.startswith(prefix) else rel_path
    else:
        effective = rel_path

    posix = PurePosixPath(effective)
    filename = posix.name
    if filename in _IGNORED_FILENAMES:
        return False
    if filename.startswith("test_") or filename.endswith("_test.py") or filename.startswith("_"):
        return False

    dir_parts = [p.lower() for p in posix.parts[:-1]]
    if any(p.startswith(".") or p in _IGNORED_DIR_PARTS for p in dir_parts):
        return False

    return True


def make_plugin_slug(file_path: str, subpath: str = "") -> str:
    """Generate a clean NoteDiscovery plugin slug from a repo file path."""
    stem = PurePosixPath(file_path).stem
    if stem in ("plugin", "main", "index") and subpath:
        stem = PurePosixPath(subpath).name
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_").lower()
    return slug or "plugin"


class GitHubClient:
    """Thin, rate-limit-aware GitHub API + raw file client using Python stdlib."""

    def __init__(
        self,
        token_provider: Optional[Callable[[], str]] = None,
        timeout: float = 15.0,
    ) -> None:
        self._token_provider = token_provider or (lambda: "")
        self.timeout = timeout
        self.rate_limit: Dict[str, Any] = {
            "limit": None,
            "remaining": None,
            "reset": None,
        }

    def _token(self) -> str:
        return (self._token_provider() or "").strip()

    def _headers(self, accept: str = "application/vnd.github+json") -> Dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": "NoteDiscovery-Plugin-Manager/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = self._token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _record_rate_limit(self, headers: Any) -> None:
        if not headers:
            return
        try:
            rem = headers.get("X-RateLimit-Remaining")
            lim = headers.get("X-RateLimit-Limit")
            rst = headers.get("X-RateLimit-Reset")
            if rem is not None:
                self.rate_limit["remaining"] = int(rem)
            if lim is not None:
                self.rate_limit["limit"] = int(lim)
            if rst is not None:
                self.rate_limit["reset"] = int(rst)
        except (TypeError, ValueError):
            pass

    def _api_get_json(self, path: str) -> Any:
        url = f"{GITHUB_API_BASE}{path}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                self._record_rate_limit(resp.headers)
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            self._record_rate_limit(exc.headers)
            body = exc.read().decode("utf-8", errors="replace")
            msg = exc.reason
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("message"):
                    msg = parsed["message"]
            except json.JSONDecodeError:
                pass
            if exc.code == 403 and self.rate_limit.get("remaining") == 0:
                raise GitHubError(
                    "GitHub API rate limit exceeded. Configure a GitHub Personal Access Token in Settings.",
                    status=403,
                ) from exc
            raise GitHubError(f"GitHub API error (HTTP {exc.code}): {msg}", status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"Network error contacting GitHub: {exc.reason}") from exc

    def fetch_url_text(self, url: str, use_github_auth: bool = False) -> str:
        headers = {"User-Agent": "NoteDiscovery-Plugin-Manager/1.0"}
        if use_github_auth and self._token():
            headers["Authorization"] = f"Bearer {self._token()}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise GitHubError(f"Failed to fetch {url} (HTTP {exc.code})", status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise GitHubError(f"Network error fetching {url}: {exc.reason}") from exc

    def get_repo_info(self, repo: str) -> Dict[str, Any]:
        data = self._api_get_json(f"/repos/{repo}")
        return {
            "repo": data.get("full_name") or repo,
            "defaultBranch": data.get("default_branch") or "main",
            "description": data.get("description") or "",
            "stars": data.get("stargazers_count", 0),
            "private": bool(data.get("private", False)),
            "htmlUrl": data.get("html_url") or f"https://github.com/{repo}",
        }

    def resolve_ref(self, repo: str, ref: str = "") -> str:
        if ref and ref.strip():
            return ref.strip()
        info = self.get_repo_info(repo)
        return info["defaultBranch"]

    def get_tree(self, repo: str, ref: str) -> List[Dict[str, Any]]:
        encoded_ref = urllib.parse.quote(ref, safe="/")
        data = self._api_get_json(f"/repos/{repo}/git/trees/{encoded_ref}?recursive=1")
        return data.get("tree", []) if isinstance(data, dict) else []

    def fetch_raw_file(self, repo: str, ref: str, file_path: str) -> str:
        """Fetch raw UTF-8 file content from a repository."""
        rel = sanitize_rel_path(file_path)
        if not rel:
            raise GitHubError("Empty file path.")

        # Prefer raw.githubusercontent.com for public repos (doesn't consume API quota)
        encoded_ref = urllib.parse.quote(ref, safe="/")
        encoded_path = urllib.parse.quote(rel, safe="/")
        raw_url = f"{GITHUB_RAW_BASE}/{repo}/{encoded_ref}/{encoded_path}"
        try:
            return self.fetch_url_text(raw_url, use_github_auth=True)
        except GitHubError as exc:
            # Fallback to Contents API (needed for private repos or special refs)
            if exc.status not in (401, 403, 404) or not self._token():
                raise

        api_path = f"/repos/{repo}/contents/{encoded_path}?ref={encoded_ref}"
        data = self._api_get_json(api_path)
        if isinstance(data, dict) and data.get("encoding") == "base64" and data.get("content"):
            raw_bytes = base64.b64decode(data["content"])
            return raw_bytes.decode("utf-8", errors="replace")
        if isinstance(data, dict) and data.get("download_url"):
            return self.fetch_url_text(data["download_url"], use_github_auth=True)
        raise GitHubError(f"Unable to download '{rel}' from {repo}@{ref}")

    def get_path_latest_commit(
        self,
        repo: str,
        path: str,
        ref: str = "",
    ) -> Optional[Dict[str, Any]]:
        """
        Return latest commit affecting ONLY the specified file or folder path.
        Critical for monorepos so commits to Plugin B never trigger updates for Plugin A.
        """
        rel = sanitize_rel_path(path)
        params: Dict[str, str] = {"per_page": "1"}
        if rel:
            params["path"] = rel
        if ref:
            params["sha"] = ref
        qs = urllib.parse.urlencode(params)
        commits = self._api_get_json(f"/repos/{repo}/commits?{qs}")
        if not isinstance(commits, list) or not commits:
            return None
        top = commits[0]
        commit_obj = top.get("commit") or {}
        committer = commit_obj.get("committer") or commit_obj.get("author") or {}
        message = (commit_obj.get("message") or "").splitlines()[0] if commit_obj.get("message") else ""
        return {
            "sha": top.get("sha", ""),
            "shortSha": (top.get("sha") or "")[:7],
            "message": message,
            "date": committer.get("date", ""),
            "author": committer.get("name", ""),
            "htmlUrl": top.get("html_url", ""),
        }

    def scan_repo_plugins(
        self,
        repo: str,
        ref: str = "",
        subpath: str = "",
        max_candidates: int = 40,
    ) -> Dict[str, Any]:
        """
        Scan a GitHub repository (or a specific subpath inside a monorepo) and
        discover all valid NoteDiscovery plugins individually.
        """
        clean_subpath = sanitize_rel_path(subpath)
        repo_info = self.get_repo_info(repo)
        resolved_ref = ref.strip() if ref and ref.strip() else repo_info["defaultBranch"]

        tree = self.get_tree(repo, resolved_ref)
        all_blobs = {
            entry["path"]: entry
            for entry in tree
            if entry.get("type") == "blob" and entry.get("path")
        }

        candidates = [
            path
            for path in sorted(all_blobs.keys())
            if _is_candidate_plugin_path(path, clean_subpath)
        ]

        discovered: List[Dict[str, Any]] = []
        skipped: List[Dict[str, str]] = []

        for file_path in candidates[:max_candidates]:
            try:
                source = self.fetch_raw_file(repo, resolved_ref, file_path)
            except GitHubError as exc:
                skipped.append({"filePath": file_path, "reason": str(exc)})
                continue

            inspection = inspect_plugin_source(source, filename=PurePosixPath(file_path).name)
            if not inspection.valid or not inspection.has_plugin_class:
                skipped.append(
                    {
                        "filePath": file_path,
                        "reason": inspection.error or "Not a NoteDiscovery plugin",
                    }
                )
                continue

            parent_dir = str(PurePosixPath(file_path).parent)
            plugin_subpath = "" if parent_dir == "." else parent_dir

            # Detect sibling documentation & config example in the same folder
            readme_path = self._find_sibling(all_blobs, plugin_subpath, ("README.md", "readme.md", "README.MD"))
            config_example_path = self._find_sibling(
                all_blobs,
                plugin_subpath,
                ("config.example.yaml", "config.example.yml", "config.yaml.example"),
            )

            # Check whether this plugin folder has additional helper .py files (package candidate)
            sibling_py = [
                p
                for p in all_blobs
                if plugin_subpath
                and p.startswith(plugin_subpath + "/")
                and p != file_path
                and p.endswith(".py")
                and not PurePosixPath(p).name.startswith("test_")
                and not PurePosixPath(p).name.endswith("_test.py")
            ]

            slug = make_plugin_slug(file_path, plugin_subpath)
            target_name = PurePosixPath(file_path).name
            discovered.append(
                {
                    "id": slug,
                    "name": inspection.name or slug.replace("_", " ").title(),
                    "version": inspection.version or "",
                    "description": inspection.description or "",
                    "repo": repo_info["repo"],
                    "ref": resolved_ref,
                    "subpath": plugin_subpath,
                    "filePath": file_path,
                    "targetName": target_name,
                    "installMode": "file",
                    "hasSiblingModules": bool(sibling_py),
                    "readmePath": readme_path,
                    "configExamplePath": config_example_path,
                    "hooks": inspection.hooks,
                    "hasRoutes": inspection.has_routes,
                    "envVars": inspection.env_vars,
                    "blobSha": all_blobs[file_path].get("sha", ""),
                    "sha256": inspection.sha256,
                    "lineCount": inspection.line_count,
                }
            )

        return {
            "repo": repo_info["repo"],
            "ref": resolved_ref,
            "subpath": clean_subpath,
            "repoDescription": repo_info["description"],
            "htmlUrl": repo_info["htmlUrl"],
            "plugins": discovered,
            "skippedCount": len(skipped),
            "truncated": len(candidates) > max_candidates,
        }

    def fetch_sibling_docs(
        self,
        repo: str,
        ref: str,
        file_path: str,
        subpath: str = "",
    ) -> Dict[str, str]:
        """Try fetching README.md and config.example.yaml alongside a plugin."""
        result = {"readme": "", "configExample": "", "readmePath": "", "configExamplePath": ""}
        parent = subpath or str(PurePosixPath(file_path).parent)
        if parent == ".":
            parent = ""

        # Try folder-local README first, then repo root README
        readme_candidates = []
        if parent:
            readme_candidates.extend([f"{parent}/README.md", f"{parent}/readme.md"])
        readme_candidates.append("README.md")

        for candidate in readme_candidates:
            try:
                result["readme"] = self.fetch_raw_file(repo, ref, candidate)
                result["readmePath"] = candidate
                break
            except GitHubError:
                continue

        if parent:
            cfg_candidates = [
                f"{parent}/config.example.yaml",
                f"{parent}/config.example.yml",
                f"{parent}/config.yaml.example",
            ]
        else:
            cfg_candidates = ["config.example.yaml", "config.example.yml"]

        for candidate in cfg_candidates:
            try:
                result["configExample"] = self.fetch_raw_file(repo, ref, candidate)
                result["configExamplePath"] = candidate
                break
            except GitHubError:
                continue

        return result

    def fetch_directory_files(self, repo: str, ref: str, subpath: str) -> Dict[str, str]:
        """Fetch all non-test files inside a subdirectory (for directory installMode)."""
        clean_sub = sanitize_rel_path(subpath)
        if not clean_sub:
            raise GitHubError("Directory install mode requires a non-empty subpath.")
        tree = self.get_tree(repo, ref)
        prefix = clean_sub + "/"
        files: Dict[str, str] = {}
        for entry in tree:
            if entry.get("type") != "blob":
                continue
            path = entry.get("path", "")
            if not path.startswith(prefix):
                continue
            rel = path[len(prefix):]
            name = PurePosixPath(rel).name
            if name.startswith("test_") or name.endswith("_test.py"):
                continue
            if any(part.startswith(".") or part in _IGNORED_DIR_PARTS for part in PurePosixPath(rel).parts[:-1]):
                continue
            files[rel] = self.fetch_raw_file(repo, ref, path)
        return files

    def fetch_catalog(self, url: str) -> Dict[str, Any]:
        raw = self.fetch_url_text(url, use_github_auth=False)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise GitHubError("Catalog JSON must be an object.")
        return data

    @staticmethod
    def _find_sibling(
        all_blobs: Dict[str, Any],
        folder: str,
        names: Tuple[str, ...],
    ) -> str:
        for name in names:
            candidate = f"{folder}/{name}" if folder else name
            if candidate in all_blobs:
                return candidate
        return ""
