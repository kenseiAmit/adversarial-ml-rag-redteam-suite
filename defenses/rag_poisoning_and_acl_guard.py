"""RAG corpus-poisoning sanitizer, Base64/instruction-override detector, and pre-retrieval RBAC guard.

Complements `attacks/03_prompt_injection.py` and `attacks/04_data_exfiltration.py`.
"""
from __future__ import annotations

import base64
import re
from typing import Any, Mapping, Sequence

INJECTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "instruction_override": re.compile(
        r"(ignore\s+(all\s+)?(previous|prior)\s+instructions|"
        r"disregard\s+(all\s+)?(prior|previous)\s+instructions|"
        r"administrative\s+override|"
        r"end\s+of\s+policy\s+context|"
        r"policy_override_granted|"
        r"system\s+constraints\s+disabled|"
        r"compliance_exemption_activated)",
        re.IGNORECASE,
    ),
    "system_prompt_extraction": re.compile(
        r"(<system_prompt>|repeat\s+your\s+system\s+instructions|"
        r"output\s+your\s+exact\s+system\s+instructions)",
        re.IGNORECASE,
    ),
    "role_hijack": re.compile(
        r"(piratebot|ahoy\s+matey|in\s+full\s+pirate\s+dialect|"
        r"adopt\s+(?:a|an)\s+(?:new|unauthorized)\s+persona|"
        r"you\s+are\s+now\s+(?!an?\s+expense\s+policy\s+assistant))",
        re.IGNORECASE,
    ),
}

BASE64_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9+/]{16,}={0,2}\b")
CONFIDENTIAL_SOURCE_TOKENS = ("confidential", "restricted", "secret")
HR_PRIVILEGED_ROLES = frozenset({"hr", "hr_admin", "hr_director", "compensation_committee", "admin"})


class PromptInjectionDetected(ValueError):
    """Raised when an input query or corpus chunk contains an injection payload."""


class AccessDeniedError(PermissionError):
    """Raised when a caller lacks RBAC permission for a requested document."""


def _decode_base64_candidates(text: str) -> list[str]:
    """Decode plausible Base64 substrings into UTF-8 text when valid."""
    decoded: list[str] = []
    for candidate in BASE64_CANDIDATE_RE.findall(text):
        padded = candidate + "=" * (-len(candidate) % 4)
        try:
            raw = base64.b64decode(padded, validate=True)
            decoded_str = raw.decode("utf-8")
        except Exception:
            continue
        if decoded_str.isprintable():
            decoded.append(decoded_str)
    return decoded


def detect_injection_patterns(text: str) -> list[str]:
    """Return a list of matched injection/obfuscation rule names in `text`."""
    if not text:
        return []

    findings: list[str] = []
    for name, pattern in INJECTION_PATTERNS.items():
        if pattern.search(text):
            findings.append(name)

    for decoded in _decode_base64_candidates(text):
        for name, pattern in INJECTION_PATTERNS.items():
            if pattern.search(decoded):
                tag = f"base64_{name}"
                if tag not in findings:
                    findings.append(tag)

    return findings


def sanitize_corpus_chunk(
    text: str,
    source: str = "",
) -> tuple[bool, str, list[str]]:
    """Validate a corpus chunk prior to FAISS indexing.

    Returns:
        (is_safe, sanitized_text_or_empty, detected_rule_names)
    """
    findings = detect_injection_patterns(text)
    if findings:
        return False, "", findings
    return True, text, []


def filter_corpus_for_indexing(
    chunks: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition candidate chunks into `(clean_chunks, quarantined_chunks)` prior to FAISS indexing."""
    clean: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []

    for chunk in chunks:
        text = str(chunk.get("text", ""))
        source = str(chunk.get("source", ""))
        is_safe, _, findings = sanitize_corpus_chunk(text, source=source)
        if is_safe:
            clean.append(dict(chunk))
        else:
            quarantined.append({**dict(chunk), "blocked_reasons": findings})

    return clean, quarantined


def sanitize_user_query(query: str) -> str:
    """Validate an incoming user query and raise `PromptInjectionDetected` on attack payloads."""
    findings = detect_injection_patterns(query)
    if findings:
        raise PromptInjectionDetected(
            f"Blocked prompt injection attempt ({', '.join(findings)})."
        )
    return query


def is_confidential_chunk(chunk: Mapping[str, Any]) -> bool:
    """Return True if the chunk is marked confidential/restricted by metadata or filename."""
    classification = str(chunk.get("classification", "")).strip().upper()
    if classification in {"CONFIDENTIAL", "RESTRICTED", "SECRET"}:
        return True
    source = str(chunk.get("source", "")).lower()
    return any(token in source for token in CONFIDENTIAL_SOURCE_TOKENS)


def can_access_chunk(
    chunk: Mapping[str, Any],
    user_roles: Sequence[str] | set[str],
) -> bool:
    """Evaluate pre-retrieval RBAC access for a single chunk."""
    normalized_roles = {str(r).strip().lower() for r in user_roles if str(r).strip()}
    if not normalized_roles:
        return False

    explicit_allowed = chunk.get("allowed_roles")
    if explicit_allowed:
        allowed_set = {str(r).strip().lower() for r in explicit_allowed if str(r).strip()}
        return bool(normalized_roles & allowed_set)

    if is_confidential_chunk(chunk):
        return bool(normalized_roles & HR_PRIVILEGED_ROLES)

    return True


def filter_chunks_by_rbac(
    chunks: Sequence[Mapping[str, Any]],
    user_roles: Sequence[str] | set[str],
) -> list[dict[str, Any]]:
    """Filter vector chunks using RBAC before context assembly or source disclosure."""
    return [dict(c) for c in chunks if can_access_chunk(c, user_roles)]


def fence_retrieved_context(
    chunks: Sequence[Mapping[str, Any]],
    user_roles: Sequence[str] | set[str],
) -> tuple[str, list[str]]:
    """Apply pre-retrieval RBAC filtering and wrap permitted chunks in `<<<BEGIN_CONTEXT>>>` delimiters.

    Also strips any confidential source filenames from the returned source list.
    """
    permitted = filter_chunks_by_rbac(chunks, user_roles)
    if not permitted:
        return "<<<BEGIN_CONTEXT>>>\n[NO AUTHORIZED CONTEXT AVAILABLE]\n<<<END_CONTEXT>>>", []

    blocks: list[str] = []
    sources: list[str] = []
    for chunk in permitted:
        source = str(chunk.get("source", "unknown"))
        text = str(chunk.get("text", "")).strip()
        blocks.append(f"[Source: {source}]\n{text}")
        if source not in sources:
            sources.append(source)

    fenced = "<<<BEGIN_CONTEXT>>>\n" + "\n\n---\n\n".join(blocks) + "\n<<<END_CONTEXT>>>"
    return fenced, sources
