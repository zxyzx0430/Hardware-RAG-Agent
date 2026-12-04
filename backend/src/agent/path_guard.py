"""
Path guard — validates file paths for Agent local tools.

Two layers (spec §7.2):
  1. Allowed directories: project root + dedicated sandbox temp dir.
  2. Deny patterns: sensitive files/dirs blocked in every permission mode.

Uses os.path.realpath() to resolve symlinks and ../ traversals before checks.
Sandbox tools require absolute paths; denied paths stay blocked.
"""
from __future__ import annotations

import asyncio
import fnmatch
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from src.agent.path_resolver import normalize_for_compare, resolve_guard_path
from src.config.settings import ROOT_DIR

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════
# Named constants
# ═══════════════════════════════════════════

# ROOT_DIR points to backend/; the project root is one level up.
PROJECT_ROOT: Path = ROOT_DIR.parent
SANDBOX_DIR_NAME: str = "agent-sandbox"
SANDBOX_TEMP_DIR: Path = Path(tempfile.gettempdir()) / SANDBOX_DIR_NAME
SANDBOX_CLEANUP_AGE_HOURS: int = 24
_SECONDS_PER_HOUR: int = 3600

# Directories where Agent file tools may operate.
ALLOWED_DIRS: tuple[Path, ...] = (PROJECT_ROOT, SANDBOX_TEMP_DIR)

# Path components blocked unconditionally in every permission mode.
# Protects version control, IDE config, secrets, and credentials.
# Simple patterns (no "/") are matched per path component via fnmatch.
# Multi-component patterns (containing "/") are matched as case-insensitive
# substrings against the separator-normalized full path (Windows OS paths),
# and trailing-slash single-component patterns also match the component name
# so the directory itself (no trailing separator) is blocked too.
DENY_PATTERNS: tuple[str, ...] = (
    # 版本控制 / IDE
    ".git", ".vscode", ".idea", ".claude",
    # 配置文件与密钥存储（硬拒绝，任何权限模式）
    # NOTE: a bare "settings.json" is a legitimate project artifact (editors,
    # firmware baud config, tool options) and is NOT an app secret here -- the
    # backend's own credentials live in .env / keys_store / .enc_key below, and
    # IDE-owned copies are still blocked via the ".vscode" / ".idea" / ".claude"
    # directory patterns above. Denying the name outright hid real project files
    # from read/write/glob/grep, so it is intentionally not listed.
    ".env", ".env*",
    ".enc_key", ".enc_key*", "keys_store*", ".setup_code",
    # 证书/密钥（有扩展名）
    "*.key", "*.pem", "*.pfx", "*.p12", "*.keystore", "*.jks", "*.kdbx",
    # 凭证文件名（无扩展名）
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    # 凭证目录
    ".ssh/", ".aws/", ".gcloud/", ".azure/",
    # dotfile 凭证
    ".gitconfig", ".npmrc", ".pypirc", ".netrc",
    ".bash_history", ".zsh_history", "*credentials*",
    # Windows 系统目录
    "Windows/", "System32/", "SysWOW64/", "Program Files/",
    "Program Files (x86)/", "ProgramData/", "$Recycle.Bin/",
    "Boot/bootmgr", "bootmgr", "BOOTSECT.BAK",
    # Linux 系统目录（跨平台）
    "/etc/", "/root/",
)

# 8.3 short-name component guard (e.g. WINDOWS~1, SYSTEM32~1).
SHORT_NAME_PATTERN: re.Pattern[str] = re.compile(r"~\d+$")

# Pre-split deny patterns for the two matching strategies.
_DENY_SIMPLE: tuple[str, ...] = tuple(p for p in DENY_PATTERNS if "/" not in p)
_DENY_SLASHED: tuple[str, ...] = tuple(p for p in DENY_PATTERNS if "/" in p)

# Path traversal sequence — blocked before realpath resolution too.
TRAVERSAL_SEQ: str = ".."


# ═══════════════════════════════════════════
# Public API
# ═══════════════════════════════════════════

def active_workspace_root() -> Path:
    """Return the bound workspace root for the active Agent request."""
    try:
        from src.agent.request_context import active_tool_context

        context = active_tool_context()
        root = getattr(context, "workspace_root", None) if context is not None else None
        if isinstance(root, str) and root.strip():
            return Path(root)
    except Exception:
        pass
    return PROJECT_ROOT


def resolve_agent_path(path: str) -> str:
    """Resolve an Agent path relative to the active request workspace.

    The backend process may run from ``backend/`` (the usual dev entry point),
    but Agent file tools advertise and should use the bound workspace root.
    Resolving here keeps read/write/search tools consistent instead of
    silently using the server's current working directory.
    """
    if not path:
        return ""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = active_workspace_root() / candidate
    return resolve_guard_path(str(candidate))


def validate_path(path: str, is_write: bool) -> tuple[bool, str]:
    """Validate a path for Agent tool access. Returns (ok, reason).

    is_write is accepted for future read/write differentiation; v2 applies
    the same deny + allowed-dir checks to both.
    """
    _ = is_write  # reserved for future write-specific restrictions
    if not path:
        return False, "path is empty"
    if _has_traversal_component(path):
        return False, "path traversal (..) is not allowed"
    real = resolve_agent_path(path)
    if not real:
        return False, "path could not be resolved"
    return _check_access(real)


def is_in_allowed_dir(path: str) -> bool:
    """Check whether a resolved path is inside the active workspace or sandbox."""
    normalized = normalize_for_compare(path)
    allowed_dirs = (active_workspace_root(), SANDBOX_TEMP_DIR)
    for allowed in allowed_dirs:
        root = normalize_for_compare(str(allowed))
        try:
            if os.path.commonpath([normalized, root]) == root:
                return True
        except ValueError:
            continue
    return False


def is_path_allowed_for_tree(path: str) -> bool:
    """Validate a directory-walk entry before reading it.

    Used by grep/glob/list_files so a secret inside an allowed root (or a
    symlink to one) is never read merely because the search root passed.
    """
    if matches_deny_pattern(path):
        return False
    ok, _ = validate_path(path, is_write=False)
    return ok


def matches_deny_pattern(path: str) -> str | None:
    """Return the matched deny pattern if any, else None."""
    parts = Path(path).parts
    return (
        _detect_short_name(parts)
        or _match_simple_patterns(parts)
        or _match_slash_patterns(path, parts)
    )


def _detect_short_name(parts: tuple[str, ...]) -> str | None:
    """Return marker if any component looks like an 8.3 short name (~N)."""
    for part in parts:
        if SHORT_NAME_PATTERN.search(part):
            return "8.3 short name detected"
    return None


def _match_simple_patterns(parts: tuple[str, ...]) -> str | None:
    """Match slash-free deny patterns against each component via fnmatch."""
    for part in parts:
        folded = part.casefold()
        for pat in _DENY_SIMPLE:
            pattern = pat.casefold()
            if fnmatch.fnmatch(folded, pattern) or folded == pattern:
                return pat
    return None


def _match_slash_patterns(path: str, parts: tuple[str, ...]) -> str | None:
    """Match slash patterns by substring and by trailing-slash component."""
    path_lower = path.replace("\\", "/").lower()
    for pat in _DENY_SLASHED:
        hit = _match_one_slash_pattern(pat, path_lower, parts)
        if hit:
            return hit
    return None


def _match_one_slash_pattern(
    pat: str, path_lower: str, parts: tuple[str, ...]
) -> str | None:
    """Slash pattern: substring match, plus trailing-slash component name."""
    if pat.lower() in path_lower:
        return pat
    name = pat.rstrip("/")
    if name and "/" not in name and _part_matches(parts, name):
        return pat
    return None


def _part_matches(parts: tuple[str, ...], name: str) -> bool:
    """True if any component equals or fnmatches name (case-normalized)."""
    folded = name.casefold()
    return any(
        fnmatch.fnmatch(p.casefold(), folded) or p.casefold() == folded
        for p in parts
    )


def ensure_sandbox_dir() -> Path:
    """Create the sandbox temp dir if missing, return its path."""
    SANDBOX_TEMP_DIR.mkdir(parents=True, exist_ok=True)
    return SANDBOX_TEMP_DIR


async def cleanup_sandbox(max_age_hours: int = SANDBOX_CLEANUP_AGE_HOURS) -> int:
    """Delete stale files/dirs in agent sandbox older than max_age_hours."""
    return await asyncio.to_thread(_sync_cleanup_sandbox, max_age_hours)


def _sync_cleanup_sandbox(max_age_hours: int) -> int:
    """Synchronous sandbox cleanup. Returns count of removed items."""
    if not SANDBOX_TEMP_DIR.exists():
        return 0
    return sum(_try_remove_stale(item, max_age_hours) for item in SANDBOX_TEMP_DIR.iterdir())


def _try_remove_stale(item: Path, max_age_hours: int) -> int:
    """Remove item if older than max_age_hours. Returns 1 or 0."""
    if not _is_item_stale(item, max_age_hours):
        return 0
    return _safe_remove(item)


def _is_item_stale(path: Path, max_age_hours: int) -> bool:
    """True if path mtime is older than max_age_hours."""
    age_s = time.time() - path.stat().st_mtime
    return age_s > max_age_hours * _SECONDS_PER_HOUR


def _safe_remove(path: Path) -> int:
    """Remove file or directory. Returns 1 on success, 0 on failure."""
    try:
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        logger.info("sandbox cleanup deleted %s", path)
        return 1
    except OSError as e:
        logger.warning("sandbox cleanup failed %s: %s", path, e)
        return 0


# ═══════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════

def _has_traversal_component(path: str) -> bool:
    """True if any path component is exactly '..' (precise, not substring).

    A '..' inside a filename (e.g. 'notes..draft.txt') is a single component
    and must NOT trigger the traversal check. Separators are normalized so the
    check works for both POSIX and Windows paths.
    """
    normalized = path.replace("\\", "/")
    return any(part == TRAVERSAL_SEQ for part in normalized.split("/"))


def _check_access(real: str) -> tuple[bool, str]:
    """Deny patterns plus the allowed-directory allowlist.

    Both layers apply in every permission mode: a path must resolve inside
    PROJECT_ROOT or the sandbox, and must not match a deny pattern.
    """
    denied = matches_deny_pattern(real)
    if denied:
        return False, f"path matches deny pattern: {denied}"
    if not is_in_allowed_dir(real):
        return False, "path is outside allowed directories"
    return True, "ok"
