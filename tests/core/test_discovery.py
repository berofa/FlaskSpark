"""The installed entry points are read once per process (importlib.metadata reads every distribution's metadata):
again after importlib.invalidate_caches() (something was installed) or when sys.path changes."""
from __future__ import annotations

import importlib
import sys

import pytest

from flaskspark.core import discovery


@pytest.fixture()
def reads(monkeypatch):
    """How often discovery asked importlib.metadata for entry points."""
    calls = []
    real = discovery.entry_points

    def counting(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(discovery, "entry_points", counting)
    importlib.invalidate_caches()
    return calls


def test_entry_points_are_read_once(reads):
    first = discovery.modules()
    assert discovery.modules() == first
    discovery.app()
    discovery.themes()
    assert len(reads) == 1


def test_invalidate_caches_reads_them_again(reads):
    discovery.modules()
    importlib.invalidate_caches()
    discovery.modules()
    assert len(reads) == 2


def test_a_changed_sys_path_reads_them_again(reads, tmp_path, monkeypatch):
    discovery.modules()
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    discovery.modules()
    assert len(reads) == 2


def test_the_cache_hands_out_copies(reads):
    discovery.modules().clear()
    assert discovery.modules() == discovery.entries(discovery.MODULES)
    assert len(reads) == 1
