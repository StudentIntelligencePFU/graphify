"""A Power Automate flow's extraction depends on files besides its metadata.json.

`extract_powerautomate` reads the flow's `definition.json`/`connections.json`
and the environment's `_connections.json`/`_drive_items.json`, but the AST
cache was keyed by the content of `metadata.json` alone and the incremental
gate compared each file only against itself. Restoring a truncated connection
catalogue therefore changed nothing in the graph: the flows kept 56 of their
111 `uses` edges through `--force` and a deleted manifest. These tests pin
both halves: the cache key and the incremental re-queue.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import graphify.detect as det
import graphify.extract as ex
from graphify.cache import ast_cache_dependencies, ast_cache_key, file_hash
from graphify.extractors.powerautomate import cache_dependencies

ENV = "grupo-planeta"
CONN = {"shared_sql": {"connectionName": "sql-guid", "id": "/providers/Microsoft.PowerApps/apis/shared_sql"}}
CATALOGUE = {"sql-guid": {"apiId": "shared_sql", "displayName": "SI_SQLandia", "status": "Connected"}}


def _flow(root: Path, name: str = "Flujo A") -> Path:
    flow_dir = root / "power-automate" / ENV / name
    flow_dir.mkdir(parents=True)
    meta = flow_dir / "metadata.json"
    meta.write_text(json.dumps({"displayName": name, "flowId": "ab1afc01-0000", "solutions": []}), encoding="utf-8")
    (flow_dir / "connections.json").write_text(json.dumps(CONN), encoding="utf-8")
    return meta


def _catalogue(root: Path, content: dict) -> Path:
    p = root / "power-automate" / ENV / "_connections.json"
    p.write_text(json.dumps(content), encoding="utf-8")
    return p


def _uses(result: dict) -> list[dict]:
    return [e for e in result["edges"] if e.get("relation") == "uses"]


# --- dependency list -------------------------------------------------------

def test_metadata_depends_on_flow_and_environment_siblings(tmp_path):
    meta = _flow(tmp_path)
    deps = cache_dependencies(meta)
    flow_dir, env_dir = meta.parent, meta.parent.parent
    assert deps == [flow_dir / "definition.json", flow_dir / "connections.json",
                    env_dir / "_connections.json", env_dir / "_drive_items.json"]
    assert ast_cache_dependencies(meta) == deps


def test_other_files_have_no_dependencies(tmp_path):
    meta = _flow(tmp_path)
    assert cache_dependencies(meta.parent / "definition.json") == []
    assert cache_dependencies(_catalogue(tmp_path, {})) == []
    other = tmp_path / "elsewhere" / "metadata.json"   # not under power-automate/
    other.parent.mkdir()
    other.write_text("{}", encoding="utf-8")
    assert cache_dependencies(other) == []


# --- cache key -------------------------------------------------------------

def test_key_without_dependencies_is_the_plain_file_hash(tmp_path):
    """Every existing cache entry must stay valid: only files that read
    siblings get a different key."""
    f = tmp_path / "x.py"
    f.write_text("x = 1\n", encoding="utf-8")
    assert ast_cache_key(f, tmp_path) == file_hash(f, tmp_path)


def test_key_follows_the_sibling_catalogue(tmp_path):
    meta = _flow(tmp_path)
    absent = ast_cache_key(meta, tmp_path)
    cat = _catalogue(tmp_path, {})
    empty = ast_cache_key(meta, tmp_path)
    assert empty != absent, "a sibling appearing must change the key"
    assert ast_cache_key(meta, tmp_path) == empty, "the key must be stable"
    cat.write_text(json.dumps(CATALOGUE), encoding="utf-8")
    assert ast_cache_key(meta, tmp_path) != empty, "a sibling changing must change the key"


def test_restored_catalogue_is_not_served_from_cache(tmp_path):
    """The bug end to end: same metadata.json, catalogue restored, same cache."""
    meta = _flow(tmp_path)
    cat = _catalogue(tmp_path, {})               # truncated catalogue
    out = tmp_path / "out"
    first = ex.extract([meta], cache_root=out, root=tmp_path, parallel=False)
    assert _uses(first) == []

    cat.write_text(json.dumps(CATALOGUE), encoding="utf-8")   # restored
    second = ex.extract([meta], cache_root=out, root=tmp_path, parallel=False)
    assert len(_uses(second)) == 1

    # And an unchanged corpus is still a cache hit, not a re-extraction.
    calls = {"n": 0}
    real = ex._safe_extract_with_xaml_root

    def counting(extractor, path, root):
        calls["n"] += 1
        return real(extractor, path, root)

    ex._safe_extract_with_xaml_root = counting
    try:
        third = ex.extract([meta], cache_root=out, root=tmp_path, parallel=False)
    finally:
        ex._safe_extract_with_xaml_root = real
    assert calls["n"] == 0
    assert len(_uses(third)) == 1


# --- incremental re-queue --------------------------------------------------

def _queued(result: dict) -> list[str]:
    return [f for flist in result["new_files"].values() for f in flist]


def _settle(src: Path, manifest: str) -> None:
    old = time.time() - 3600
    for p in src.rglob("*.json"):
        os.utime(p, (old, old))
    det.save_manifest(det.detect(src)["files"], manifest, root=src, kind="both")


def test_changed_catalogue_requeues_every_flow_of_its_environment(tmp_path):
    src = tmp_path / "repo"
    meta_a = _flow(src, "Flujo A")
    meta_b = _flow(src, "Flujo B")
    cat = _catalogue(src, {})
    manifest = str(tmp_path / "manifest.json")
    _settle(src, manifest)
    assert _queued(det.detect_incremental(src, manifest, kind="ast")) == []

    cat.write_text(json.dumps(CATALOGUE), encoding="utf-8")
    queued = {Path(f).resolve() for f in _queued(det.detect_incremental(src, manifest, kind="ast"))}
    assert queued == {cat.resolve(), meta_a.resolve(), meta_b.resolve()}


def test_changed_flow_sibling_requeues_only_that_flow(tmp_path):
    src = tmp_path / "repo"
    meta_a = _flow(src, "Flujo A")
    _flow(src, "Flujo B")
    _catalogue(src, CATALOGUE)
    manifest = str(tmp_path / "manifest.json")
    _settle(src, manifest)

    conn_a = meta_a.parent / "connections.json"
    conn_a.write_text(json.dumps({}), encoding="utf-8")
    queued = {Path(f).resolve() for f in _queued(det.detect_incremental(src, manifest, kind="ast"))}
    assert queued == {conn_a.resolve(), meta_a.resolve()}


def test_deleted_sibling_requeues_its_flow(tmp_path):
    src = tmp_path / "repo"
    meta_a = _flow(src, "Flujo A")
    (meta_a.parent / "definition.json").write_text("{}", encoding="utf-8")
    _catalogue(src, CATALOGUE)
    manifest = str(tmp_path / "manifest.json")
    _settle(src, manifest)

    (meta_a.parent / "definition.json").unlink()
    queued = {Path(f).resolve() for f in _queued(det.detect_incremental(src, manifest, kind="ast"))}
    assert queued == {meta_a.resolve()}
