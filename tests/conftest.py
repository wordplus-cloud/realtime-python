"""What every test shares."""

import tempfile

import pytest


@pytest.fixture(autouse=True)
def own_temporary_folder(tmp_path, monkeypatch):
    """Each test its own temporary folder, so the deliveries a webhook took, which a Realtime keeps in files there by
    default (FileDeliveries), never carry from one test or one run to the next."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
