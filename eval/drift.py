"""Compare static recall with file-level drift on the bundled upload fixture."""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from loreloop.delegate.context_pack import ContextPack, select
from loreloop.knowledge.code_reverse import drifted_code_entry_ids
from loreloop.knowledge.model import Channel, Curation, Entry, Kind, Source, Trust
from loreloop.knowledge.repos import format_code_locator

DATASETS = Path(__file__).parent / "datasets"
TASK = "Review the upload policy"
SCOPE = "Synthetic approved entries; context grouping only, not model or coding-task success."


def _git_environment(home: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
    env.update(HOME=home, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1")
    for role in ("AUTHOR", "COMMITTER"):
        env[f"GIT_{role}_NAME"] = "LoreLoop"
        env[f"GIT_{role}_EMAIL"] = "eval@loreloop.local"
        env[f"GIT_{role}_DATE"] = "2000-01-01T00:00:00Z"
    return env


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _prepare(repo: Path) -> str:
    """Create a detached snapshot in the scratch repository, without a branch or hooks."""
    for name in ("config.py", "auth.py"):
        shutil.copyfile(DATASETS / "reverse_project" / name, repo / name)
    _git(repo, "init", "-q", "--template=")
    _git(repo, "add", "--", "config.py", "auth.py")
    anchor = _git(repo, "commit-tree", _git(repo, "write-tree"), "-m", "Upload fixture")
    _git(repo, "update-ref", "--no-deref", "HEAD", anchor)
    return anchor


def _observe(repo: Path) -> dict[str, str]:
    """Measure the three rules independently of both Git and the context packs."""
    config = runpy.run_path(str(repo / "config.py"))
    auth = runpy.run_path(str(repo / "auth.py"))
    try:
        auth["require_uploader"](SimpleNamespace(authenticated=True, roles=[]))
    except auth["Forbidden"]:
        access = "denied"
    else:
        access = "allowed"
    return {
        "size-limit": f"Upload limit: {config['MAX_UPLOAD_BYTES'] / 1024**2:g} MiB",
        "file-types": "Upload types: " + ", ".join(sorted(config["ALLOWED_EXTENSIONS"])),
        "uploader-role": f"Upload without uploader role: {access}",
    }


def _capture(anchor: str, observed: dict[str, str]) -> list[Entry]:
    truths = json.loads((DATASETS / "reverse_truth.json").read_text(encoding="utf-8"))
    spans = {item["id"]: item for item in truths["truths"]}
    return [
        Entry(
            id=key,
            title=f"Upload policy: {key}",
            content=claim,
            kind=Kind.CONSTRAINT,
            trust=Trust(curation=Curation.APPROVED),
            source=Source(
                channel=Channel.CODE,
                locator=format_code_locator(".", spans[key]["source"], anchor),
                snapshot_ref=anchor,
                line_start=spans[key]["line_start"],
                line_end=spans[key]["line_end"],
            ),
        )
        for key, claim in observed.items()
    ]


def _compare(repo: Path, entries: list[Entry], observed: dict[str, str]) -> dict[str, Any]:
    stale = {entry.id for entry in entries if entry.content != observed[entry.id]}

    def score(pack: ContextPack) -> dict[str, Any]:
        if sorted(pack.entry_ids) != sorted(observed):
            raise ValueError("drift benchmark requires each rule to be retrieved exactly once")
        facts = {entry.id for entry in pack.strong}
        references = {entry.id for entry in pack.reference}
        return {
            "groups": {key: "fact" if key in facts else "reference" for key in observed},
            "stale_as_fact": len(stale & facts),
            "valid_demoted": len(references - stale),
        }

    governed = select(TASK, entries, drifted_ids=drifted_code_entry_ids(repo, entries))
    return {
        "observed": observed,
        "stale": sorted(stale),
        "source_changed_since_capture": sorted(governed.drifted_ids),
        "static_memory": score(select(TASK, entries)),
        "loreloop": score(governed),
    }


def run_drift() -> dict[str, Any]:
    """Isolate Git configuration and inherited GIT_* paths for all calls, including LoreLoop's."""
    with (
        tempfile.TemporaryDirectory(prefix="loreloop-drift-") as temp,
        patch.dict(os.environ, _git_environment(temp), clear=True),
    ):
        repo = Path(temp)
        anchor = _prepare(repo)
        captured = _observe(repo)
        entries = _capture(anchor, captured)
        before = _compare(repo, entries, captured)
        config = repo / "config.py"
        original = config.read_bytes()
        updated = original.replace(b"MAX_UPLOAD_BYTES = 50 *", b"MAX_UPLOAD_BYTES = 100 *", 1)
        if updated == original:
            raise ValueError("expected the upload fixture to start at 50 MiB")
        config.write_bytes(updated)
        return {
            "benchmark": "drift",
            "query": TASK,
            "scope": SCOPE,
            "sources": {entry.id: entry.source.locator for entry in entries},
            "git_diff": _git(repo, "diff", "--no-ext-diff", "--unified=0"),
            "before": before,
            "after": _compare(repo, entries, _observe(repo)),
        }


def print_drift(result: dict[str, Any]) -> None:
    before, after = result["before"], result["after"]
    variants = {"static_memory": "Static memory", "loreloop": "LoreLoop"}
    print(result["git_diff"])
    print(f"\nQuery: {result['query']}. Static memory skips the Git drift check.")
    for key, locator in result["sources"].items():
        changed = key in after["source_changed_since_capture"]
        status = "stale" if key in after["stale"] else "still valid"
        print(f"\n{locator.rsplit('@', 1)[0]}: {before['observed'][key]}")
        print(f"  {status}; source {'changed' if changed else 'unchanged'}")
        if key in after["stale"]:
            print(f"  Now: {after['observed'][key]}")
        for variant, label in variants.items():
            print(f"  {label}: {before[variant]['groups'][key]} -> {after[variant]['groups'][key]}")
    stale = len(after["stale"])
    valid = len(after["observed"]) - stale
    print("\nAfter edit       Stale still facts   Valid demoted")
    for variant, label in variants.items():
        scores = after[variant]
        stale_facts = f"{scores['stale_as_fact']}/{stale}"
        print(f"{label:16} {stale_facts:19} {scores['valid_demoted']}/{valid}")
    print("\nReferences stay visible for review; a changed file need not invalidate every rule.")
    print(result["scope"])
