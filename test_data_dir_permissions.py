"""The claim-batch data dir is created on startup with mode 700 (works on a mounted persistent disk)."""

from __future__ import annotations

import os
import stat

import claim_status_store as store


def test_data_dir_created_mode_700(monkeypatch, tmp_path):
    target = tmp_path / "mount" / "claim_status_data"
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(target))
    path = store.data_dir()
    assert path == target and path.is_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_data_dir_survives_chmod_permission_error(monkeypatch, tmp_path):
    target = tmp_path / "disk"
    target.mkdir()
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(target))

    def deny(*_a, **_k):
        raise PermissionError("not owner")

    monkeypatch.setattr(os, "chmod", deny)
    assert store.data_dir() == target


def test_saved_batch_file_mode_600_in_configured_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAIM_STATUS_DATA_DIR", str(tmp_path / "disk"))
    bid = store.new_batch_id()
    store.save({"id": bid, "name": "synthetic", "rows": [], "results": []})
    f = tmp_path / "disk" / f"{bid}.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert store.load(bid)["name"] == "synthetic"
