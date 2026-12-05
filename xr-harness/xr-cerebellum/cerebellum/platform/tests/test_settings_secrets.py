"""判定/监视模型密钥存平台默认（2026-10-26）。

现场缺口：平台默认里没有 VLM 密钥 → MCP 自主发车（link 判定）连续 401 →
`watcher_unhealthy` → 第 18 拍安全停。修法是把密钥做成可保存的平台默认，但
必须同时守住机密边界：

1. 只落**机密侧文件** `<data_root>/cerebellum_settings_secrets.json`（0600），
   不进明文 `cerebellum_settings.json`；
2. 对外回执/读面只给 `*_set` + 尾号，永不回明文；
3. `/run` 合并链能看到它（三态合并 → 发给 watcher）；
4. `clear_secrets=true` 可一键清空。
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import sys

import pytest

HERE = pathlib.Path(__file__).resolve()
PLATFORM = HERE.parents[1]
sys.path.insert(0, str(PLATFORM))

import control_plane  # noqa: E402,F401  (must precede server)
import server  # noqa: E402
import data_sources.settings_store as settings_store  # noqa: E402

KEY = "sk-unit-test-0123456789abcdef"


@pytest.fixture
def store(tmp_path, monkeypatch):
    plain = tmp_path / "settings.json"
    secrets = tmp_path / "secrets.json"
    monkeypatch.setattr(settings_store, "SETTINGS_PATH", str(plain))
    monkeypatch.setattr(settings_store, "SETTINGS_SECRETS_PATH", str(secrets))
    monkeypatch.setattr(settings_store, "_settings", {})
    monkeypatch.setattr(settings_store, "_settings_secrets", {})
    monkeypatch.setattr(settings_store, "_settings_revision", 0)
    return plain, secrets


def test_saved_wallbrain_settings_migrate_to_p12a(store):
    plain, _ = store
    legacy = {
        "watcher_scheme": "wallbrain_choice",
        "link_prompt_profile": "evidence_review",
        "vlm_base_url": "https://vision.example/v1",
        "vlm_model": "vision",
    }
    plain.write_text(json.dumps(legacy), encoding="utf-8")
    expected = {**legacy, "watcher_scheme": "link", "link_prompt_profile": "p12a_choice"}
    assert settings_store._load_settings() == expected
    result = settings_store._post_settings(legacy)[0]
    assert result["ok"] is True
    assert json.loads(plain.read_text(encoding="utf-8")) == expected


def test_secret_is_persisted_only_in_secret_file(store):
    plain, secrets = store
    reply = settings_store._post_settings({
        "vlm_base_url": "https://maas.example/v1",
        "vlm_model": "deepseek-v4.1-flash-1017",
        "vlm_api_key": KEY,
    })[0]
    assert reply["ok"] is True
    # 明文设置文件里没有密钥
    assert KEY not in plain.read_text(encoding="utf-8")
    # 机密侧文件有，且权限 0600
    stored = json.loads(secrets.read_text(encoding="utf-8"))
    assert stored["vlm_api_key"] == KEY
    mode = stat.S_IMODE(os.stat(secrets).st_mode)
    assert mode == 0o600, oct(mode)


def test_reply_never_echoes_secret(store):
    plain, secrets = store
    reply, code = settings_store._post_settings({"vlm_api_key": KEY})
    assert code == 200
    saved = reply["settings"]
    assert "vlm_api_key" not in saved
    assert saved["vlm_api_key_set"] is True
    assert saved["vlm_api_key_tail"].endswith(KEY[-4:])
    assert KEY not in json.dumps(reply)

    # 对外快照同样只有标记
    public = settings_store._settings_public_snapshot()
    assert "vlm_api_key" not in public and public["vlm_api_key_set"] is True


def test_run_snapshot_sees_secret_and_chain_warns_when_missing(store, monkeypatch):
    plain, secrets = store
    settings_store._post_settings({"vlm_base_url": "https://maas.example/v1",
                                   "vlm_model": "m"})
    monkeypatch.delenv("VLM_WATCHER_API_KEY", raising=False)
    monkeypatch.delenv("CEREBELLUM_VLM_API_KEY", raising=False)
    # 有端点/模型但没有密钥 → 受理回执应带告警（不阻断）
    snapshot = settings_store._settings_snapshot()
    warnings: list = []
    req = {"_run_warnings": warnings, "vlm_base_url": "https://maas.example/v1",
           "vlm_model": "m", "watcher_scheme": "link", "watcher_type": "vlm",
           "watcher_backend": "kimi", "execution_scheme": "model",
           "instruction": "把杯子拿起来", "monitor": "none",
           "execution_scheme": "manual"}
    import run_request
    parsed = run_request.parse_run_request(req, snapshot)
    assert not isinstance(parsed, run_request.RequestError), getattr(parsed, "body", "")
    assert any("判定模型密钥未配置" in item for item in warnings), warnings


def test_clear_secrets_removes_stored_key(store):
    plain, secrets = store
    settings_store._post_settings({"vlm_api_key": KEY})
    assert settings_store._settings_snapshot().get("vlm_api_key") == KEY
    reply, code = settings_store._post_settings({"clear_secrets": True})
    assert code == 200 and reply["ok"]
    assert settings_store._settings_snapshot().get("vlm_api_key") in (None, "")
    stored = json.loads(secrets.read_text(encoding="utf-8")) if secrets.exists() else {}
    assert "vlm_api_key" not in stored


# ─── 平台基座模型密钥（2026-10-27 增列） ─────────────────────────────────────
# 用户定调「平台基座模型也要填 api key」。它原来是 settings=False、只随
# /cards/suggest-title 请求传输；现在可存平台默认，纪律与另两个密钥逐条一致。

def test_llm_api_key_is_a_registered_secret(store):
    import param_registry

    assert "llm_api_key" in settings_store.SETTINGS_SECRET_KEYS
    spec = param_registry.PARAM_REGISTRY["llm_api_key"]
    assert spec.secret and spec.settings
    # 密钥永不导出（卡片/导出文件里不能出现明文密钥）
    assert not spec.export


def test_llm_api_key_persists_to_secret_file_only(store):
    plain, secrets = store
    reply, code = settings_store._post_settings({
        "llm_base_url": "https://maas.example/v1",
        "llm_model": "deepseek-v4.1-flash-1017",
        "llm_api_key": KEY,
    })
    assert code == 200 and reply["ok"] is True
    assert KEY not in plain.read_text(encoding="utf-8")
    stored = json.loads(secrets.read_text(encoding="utf-8"))
    assert stored["llm_api_key"] == KEY
    saved = reply["settings"]
    assert "llm_api_key" not in saved
    assert saved["llm_api_key_set"] is True
    assert saved["llm_api_key_tail"].endswith(KEY[-4:])
    assert KEY not in json.dumps(reply)


def test_resolve_llm_uses_platform_default_key(store, monkeypatch):
    """链上的位置：请求级 > 平台默认 > env。"""
    import data_sources.task_cards as task_cards

    settings_store._post_settings({"llm_api_key": KEY})
    monkeypatch.delenv("VLM_WATCHER_API_KEY", raising=False)
    monkeypatch.setenv("VLM_WATCHER_API_KEY", "env-fallback-key-0000")
    snapshot = settings_store._settings_snapshot()

    # 平台默认赢 env
    _, _, key, _ = task_cards.resolve_llm({}, snapshot)
    assert key == KEY
    # 请求级赢平台默认
    _, _, key, _ = task_cards.resolve_llm({"llm_api_key": "req-level-key-9999"}, snapshot)
    assert key == "req-level-key-9999"


def test_llm_api_key_rejects_malformed_value(store):
    import pytest as _pytest

    with _pytest.raises(ValueError):
        settings_store._sanitize_settings({"llm_api_key": "has space inside"})
    with _pytest.raises(ValueError):
        settings_store._sanitize_settings({"llm_api_key": "short"})


# ─── GET /settings 读面纪律（2026-10-27 修既有泄露） ────────────────────────
# 现场发现：GET /settings 曾直接吐 _settings_snapshot()，而那是给 /run 发车链
# 用的**进程内合并视图、含密钥明文**——于是三把钥匙（vlm/monitor_vlm/llm）全被
# 推到浏览器，与平台自己"只回 set+尾号"的声明直接矛盾。路由改走
# _settings_public_snapshot 后本测试钉死：读面永不出明文密钥。

def test_settings_public_snapshot_strips_every_secret(store):
    plain, secrets = store
    keys = {"vlm_api_key": "sk-vlm-0000000000000001",
            "monitor_vlm_api_key": "sk-mon-0000000000000002",
            "llm_api_key": "sk-llm-0000000000000003"}
    settings_store._post_settings(dict(keys))

    public = settings_store._settings_public_snapshot()
    blob = json.dumps(public)
    for name, value in keys.items():
        assert name not in public, name
        assert value not in blob, f"{name} 明文泄露到读面"
        assert public[f"{name}_set"] is True
        assert public[f"{name}_tail"].endswith(value[-4:])

    # 内部合并视图仍然带明文（/run 链路要吃），故意区分这两个快照
    internal = settings_store._settings_snapshot()
    assert internal["llm_api_key"] == keys["llm_api_key"]


def test_settings_route_uses_public_snapshot():
    """路由层静态钉住：GET /settings 必须走 public 快照。"""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1]
              / "routes" / "get_dispatch_mixin.py").read_text(encoding="utf-8")
    marker = 'elif path == "/settings":'
    block = source[source.index(marker):source.index(marker) + 1600]
    assert "_settings_public_snapshot()" in block
    assert "_settings_snapshot(), **display_settings()" not in block


# ─── 重启后密钥必须仍然生效（2026-10-27 修既有 bug） ─────────────────────────
# 现场发现：密钥落盘成功，但**平台重启后合并视图空了**——以前只有 _post_settings
# 保存那一刻才把机密侧并进 _settings，启动时 _load_secrets() 的结果只存在
# _settings_secrets 里。后果：
#   1. /run 发车链路拿不到平台默认密钥 → 静默回到 401 → watcher_unhealthy；
#   2. 对外读面（含平台设置页）误报「未设置」，用户以为保存失败了。
# 修法：启动即合并 + 对外快照直接问机密侧视图。本测试用「重放模块级初始化」的
# 方式模拟一次重启。

def test_secrets_survive_restart(store, monkeypatch):
    plain, secrets = store
    settings_store._post_settings({"llm_api_key": KEY,
                                   "llm_base_url": "https://maas.example/v1",
                                   "llm_model": "deepseek-v4.1-flash-1017"})
    assert settings_store._settings_snapshot().get("llm_api_key") == KEY

    # ── 模拟重启：只保留磁盘文件，清空进程内状态，再走一遍模块级初始化 ──
    monkeypatch.setattr(settings_store, "_settings", {})
    monkeypatch.setattr(settings_store, "_settings_secrets", {})
    reloaded_settings = settings_store._load_settings()
    reloaded_secrets = settings_store._load_secrets()
    monkeypatch.setattr(settings_store, "_settings", {**reloaded_settings, **reloaded_secrets})
    monkeypatch.setattr(settings_store, "_settings_secrets", reloaded_secrets)

    # 1) /run 发车链路的合并视图必须带密钥
    assert settings_store._settings_snapshot().get("llm_api_key") == KEY
    # 2) 对外读面只回标记，且标记为「已设置」
    public = settings_store._settings_public_snapshot()
    assert public["llm_api_key_set"] is True
    assert public["llm_api_key_tail"].endswith(KEY[-4:])
    assert KEY not in json.dumps(public)


def test_public_snapshot_reads_secret_view_not_merged_cache(store, monkeypatch):
    """对外快照的密钥存在性以机密侧视图为准：合并视图为空也不许误报未设置。"""
    plain, secrets = store
    monkeypatch.setattr(settings_store, "_settings_secrets", {"llm_api_key": KEY})
    monkeypatch.setattr(settings_store, "_settings", {})   # 缓存故意为空
    public = settings_store._settings_public_snapshot()
    assert public["llm_api_key_set"] is True
    assert public["llm_api_key_tail"].endswith(KEY[-4:])
