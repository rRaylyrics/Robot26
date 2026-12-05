"""VLA 鉴权密钥的机密侧存储：不进注册表、读面只回尾号、删条目连密钥一起清。"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT));

import data_sources.vla_secrets as vla_secrets  # noqa: E402

KEY = "sk-test-0123456789abcdefWXYZ"


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(vla_secrets, "VLA_SECRETS_PATH", str(tmp_path / "vla_secrets.json"))
    return tmp_path / "vla_secrets.json"


def test_set_then_read_returns_plaintext_for_execution(store):
    vla_secrets.set_api_key("backend-a", KEY)
    assert vla_secrets.api_key_for("backend-a") == KEY
    assert vla_secrets.api_key_for("backend-b") == ""


def test_public_view_only_exposes_tail(store):
    vla_secrets.set_api_key("backend-a", KEY)
    view = vla_secrets.public_view("backend-a")
    assert view == {"api_key_set": True, "api_key_tail": "***WXYZ"}
    assert KEY not in json.dumps(view)


def test_file_is_0600_and_contains_no_marker_in_registry_terms(store):
    vla_secrets.set_api_key("backend-a", KEY)
    mode = stat.S_IMODE(os.stat(store).st_mode)
    assert mode == 0o600, oct(mode)
    payload = json.loads(store.read_text())
    assert payload["api_keys"]["backend-a"] == KEY


def test_empty_value_clears_the_key(store):
    vla_secrets.set_api_key("backend-a", KEY)
    vla_secrets.set_api_key("backend-a", "")
    assert vla_secrets.api_key_for("backend-a") == ""
    assert vla_secrets.public_view("backend-a")["api_key_set"] is False


def test_short_key_has_no_tail(store):
    vla_secrets.set_api_key("backend-a", "short")
    assert vla_secrets.public_view("backend-a")["api_key_tail"] is None


def test_empty_backend_id_is_rejected(store):
    with pytest.raises(ValueError):
        vla_secrets.set_api_key("", KEY)