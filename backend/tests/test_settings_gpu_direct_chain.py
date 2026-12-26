"""GPU 直连链开关（gpu_direct_chain）的设置迁移。

旧键 gpu_zero_copy 当年默认 True 且没有界面开关，而 save() 整体回写把默认值固化进了
老用户的 settings.json——那不是用户的选择。只改默认值对他们无效，所以换键：旧键进
_REMOVED_KEYS 在 load() 被丢弃，新键回默认关，用户在设置页显式开启才生效。
"""
import json

import pytest

from sv.server import settings as sv_settings
from sv.server.settings import DEFAULTS


def test_default_off_and_old_key_retired():
    assert DEFAULTS["gpu_direct_chain"] is False
    assert "gpu_zero_copy" not in DEFAULTS


def test_legacy_true_is_dropped(monkeypatch, tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(dict(DEFAULTS) | {"gpu_zero_copy": True}), encoding="utf-8")
    monkeypatch.setattr(sv_settings, "SETTINGS_PATH", p)
    data = sv_settings.load()
    assert data["gpu_direct_chain"] is False
    assert "gpu_zero_copy" not in data
    # 下次保存任意设置，旧键随整体回写从文件消失
    sv_settings.save({"precision": "fp32"})
    assert "gpu_zero_copy" not in p.read_text(encoding="utf-8")


def test_opt_in_persists(monkeypatch, tmp_path):
    monkeypatch.setattr(sv_settings, "SETTINGS_PATH", tmp_path / "settings.json")
    assert sv_settings.save({"gpu_direct_chain": True})["gpu_direct_chain"] is True
    assert sv_settings.load()["gpu_direct_chain"] is True


def test_non_bool_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(sv_settings, "SETTINGS_PATH", tmp_path / "settings.json")
    with pytest.raises(ValueError, match="gpu_direct_chain"):
        sv_settings.save({"gpu_direct_chain": "yes"})
