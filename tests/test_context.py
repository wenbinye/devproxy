"""ephemeral_environment(): the env-var dimension and the temporary-storage dimension."""

from __future__ import annotations

from pathlib import Path

from devproxy.cli._context import ephemeral_environment
from devproxy.core.config import Config


def _clear_env(monkeypatch):
    for var in ("DEVPROXY_CONFIG_DIR", "DEVPROXY_STATE_DIR", "DEVPROXY_DATA_DIR"):
        monkeypatch.delenv(var, raising=False)


def test_not_ephemeral_without_env_or_config(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    # 默认 storage（HOME 已被 fixture 指到隔离目录）不触发
    assert ephemeral_environment() is False
    assert ephemeral_environment(Config()) is False


def test_a_temporary_custom_storage_counts_as_ephemeral(tmp_path, monkeypatch):
    """生效 storage 与默认不同且落在系统临时目录下 -> 按沙箱处理（一次性 CA）。"""
    _clear_env(monkeypatch)
    temp_storage = Config(storage=str(tmp_path / "custom-storage"))
    assert ephemeral_environment(temp_storage) is True


def test_a_persistent_custom_storage_is_not_ephemeral(tmp_path, monkeypatch):
    """持久自定义位置（临时目录之外）属于永久机器，不按沙箱处理。"""
    _clear_env(monkeypatch)
    persistent = Config(storage="/opt/custom-caddy-storage")
    assert ephemeral_environment(persistent) is False


def test_storage_equal_to_the_default_is_not_ephemeral(tmp_path, monkeypatch):
    _clear_env(monkeypatch)
    from devproxy.core.paths import default_paths

    cfg = Config(storage=str(default_paths(ignore_env=True).data_dir))
    assert ephemeral_environment(cfg) is False


def test_relative_storage_resolves_before_the_temporary_check(tmp_path, monkeypatch):
    """相对 storage 先按 cwd 解析再判定：不在临时目录下就不算沙箱（purge 另有相对路径护栏）。"""
    _clear_env(monkeypatch)
    from devproxy.core.paths import default_paths

    relative = Config(storage="relative/caddy-storage")
    resolved = relative.storage_path.expanduser().resolve()
    default = default_paths(ignore_env=True).data_dir.resolve()
    assert resolved != default
    # cwd（仓库根）不在系统临时目录下 -> 不按沙箱处理
    import tempfile

    assert not resolved.is_relative_to(Path(tempfile.gettempdir()).resolve())
    assert ephemeral_environment(relative) is False
