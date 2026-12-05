"""Action model storage, credentials and prediction/execution boundaries."""
from unittest.mock import patch

import pytest
from data_sources import vla_registry as registry, vla_secrets
from data_sources.vla_negotiation import evaluate
from domains import action_ops


def model(**overrides):
    return dict(id="wallx-api",label="WALLX API",uri="wss://example.test/v1/vla/wallx",
                transport="wallx-public-v2",**overrides)


def test_public_registry_normalizes_documented_timing_and_rejects_legacy_flags():
    entry=registry.sanitize_vla_backend_entry(model(),existing=None)
    assert entry["action_horizon"]==32 and entry["skip_first_step"] is False
    assert entry["model_control_hz"]==pytest.approx(1/.0337)
    assert entry["rtc"] is True
    assert entry["image_passing_mode"] == "jpeg_bytes"
    desktop = registry.sanitize_vla_backend_entry(model(embodiment="teletwin_desktop/gripper-g"), existing=None)
    assert desktop["embodiment"] == "teletwin_desktop/gripper-g"
    for bad in (dict(skip_first_step=True),dict(embodiment="teletwin_desktop/gripper-G"),
                dict(profile={"state":{"pose":"quat_xyzw"}})):
        with pytest.raises(ValueError):registry.sanitize_vla_backend_entry(model(**bad),existing=None)


def test_public_option_validation_and_routing():
    entry = registry.sanitize_vla_backend_entry(
        model(normalization="catalog", use_history=False, control_context="masked",
              return_body={"head_pose": False}), existing=None)
    options = action_ops._unified_options(entry)
    assert options["normalization"] == "provided"
    assert options["use_history"] is False
    assert options["return_body"] == {"head_pose": False}
    assert set(options["control_context"]) == {"left", "right"}
    assert all(len(slots) == 7 and all(value is None for value in slots.values())
               for slots in options["control_context"].values())
    with pytest.raises(ValueError, match="use_history"):
        registry.sanitize_vla_backend_entry(model(use_history="false"), existing=None)
    with pytest.raises(ValueError, match="return_body"):
        registry.sanitize_vla_backend_entry(model(return_body={"lift": True}), existing=None)


def test_explicit_desktop_variant_can_be_scoped_to_the_calibrated_executor():
    from domains.system0 import _public_desktop_outside_scope

    variant = model(embodiment="teletwin_desktop/gripper-g", system0_ids=["registered-target"])
    assert not _public_desktop_outside_scope(variant, "registered-target")
    assert _public_desktop_outside_scope(variant, "other-target")
    assert not _public_desktop_outside_scope({**variant, "embodiment": "auto"}, "other-target")


def test_saved_secret_is_bound_to_registered_destination():
    request=dict(uri=model()["uri"],transport=model()["transport"],backend_id="wallx-api")
    with patch.object(registry,"vla_backends",return_value={"by_id":{"wallx-api":model()}}),patch.object(vla_secrets,"api_key_for",return_value="private"):
        assert registry.probe_api_key(request)=="private"
        for changed in (dict(uri="wss://attacker.test"),dict(transport="harrix-msgpack"),dict(backend_id="unknown")):
            with pytest.raises(ValueError,match="原模型端点"):
                registry.probe_api_key({**request,**changed})
        assert registry.probe_api_key({**request,"api_key":"replacement"})=="replacement"


def test_public_master_targets_do_not_silently_become_follower_trajectories():
    report=evaluate({},model())
    assert not report["compatible"]
    assert "model_observation_binding_missing" in {r["code"] for r in report["reasons"]}
    assert report["model"]["output"]["pose_reference"]=="embodiment_body"


def test_explicit_prediction_model_is_preserved_and_execution_cannot_fallback():
    from types import SimpleNamespace
    host=SimpleNamespace(_vla_backends=lambda:{"by_id":{"wallx-api":model()}},
        _system0_vla_backend=lambda *args:"another-model")
    with patch.object(action_ops,"_srv",return_value=host):
        ident,entry=action_ops._action_backend_payload("wallx-api",prediction_only=True)
        assert ident=="wallx-api" and entry["transport"]=="wallx-public-v2"
        with pytest.raises(action_ops.ActionError,match="不兼容"):
            action_ops._action_backend_payload("wallx-api")


def test_prediction_action_id_cannot_be_executed_using_a_different_default_backend():
    from domains import action_ops
    with patch.object(action_ops.action_chunks,"valid_action_id",return_value=True), \
         patch.object(action_ops.action_chunks,"load",return_value={"backend":model()}):
        with pytest.raises(action_ops.ActionError,match="RAP 观测绑定"):
            action_ops._action_execute_direct({"action_id":"saved-prediction","confirm":True})


def test_new_connection_reuses_only_exact_endpoint_authentication():
    saved=model()
    with patch.object(registry,'vla_backends',return_value={'options':[saved]}),patch.object(vla_secrets,'api_key_for',return_value='private'):
        request={'uri':saved['uri'],'transport':'auto'}
        assert registry.probe_api_key(request)=='private'
        assert registry.probe_api_key({**request,'uri':'wss://different.test/model'})==''
        assert registry.probe_api_key({**request,'model_family':'WAM'})==''


def test_auto_probe_reports_authentication_failure_without_trying_other_codecs():
    with patch.object(registry,'_probe_observation',return_value=({'state':{},'views':{}},None)),patch.object(registry,'vla_backends',return_value={'options':[]}),patch('cerebellum_robot.vla.infer_action_chunk',side_effect=RuntimeError('server rejected WebSocket connection: HTTP 401')) as infer:
        reply=registry._probe_auto_action({},model()['uri'],'','quanta_x1_pro/gripper-g')
    assert not reply['ok'] and reply['error_code']=='authentication_failed'
    assert reply['http_status']==401 and infer.call_count==1
    assert '鉴权' in reply['error'] and '未识别' not in reply['error']


def test_new_saved_connection_inherits_auth_and_changed_address_cannot_reuse_it(tmp_path,monkeypatch):
    monkeypatch.setattr(vla_secrets,'VLA_SECRETS_PATH',str(tmp_path/'keys.json'))
    saved=model();document={'version':2,'default':saved['id'],'backends':[saved]}
    monkeypatch.setattr(registry,'load_vla_registry_document',lambda:document)
    monkeypatch.setattr(registry,'write_vla_registry_document',lambda value:document.update(value))
    monkeypatch.setattr(registry,'_provider_owned_backend_ids',lambda value:set())
    vla_secrets.set_api_key(saved['id'],'private-original',uri=saved['uri'])
    added=registry.upsert_vla_backend({**model(),'id':'another','label':'Another connection'})
    assert added['api_key_set'] and vla_secrets.api_key_for('another',uri=saved['uri'])=='private-original'
    assert vla_secrets.api_key_for('another',uri='wss://different.test')==''
    changed=registry.upsert_vla_backend({**model(),'id':'another','label':'Another connection','uri':'wss://different.test/model'})
    assert not changed['api_key_set'] and vla_secrets.api_key_for('another')==''
    assert vla_secrets.api_key_for(saved['id'],uri=saved['uri'])=='private-original'
    assert 'private-original' not in str(document)
