"""配置加载测试。"""

from __future__ import annotations

import pytest

from app.config import Settings


def test_defaults_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "WORKER_PORT",
        "WORKER_HOST",
        "WORKER_ENVIRONMENT",
        "WORKER_LOG_LEVEL",
        "WORKER_LOG_FORMAT",
        "PORT",
        "HOST",
    ):
        monkeypatch.delenv(name, raising=False)

    settings = Settings(_env_file=None)

    assert settings.service_name == "repopilot-worker"
    assert settings.port == 8000
    assert settings.host == "0.0.0.0"
    assert settings.environment == "dev"
    assert settings.log_level == "INFO"
    assert settings.log_format == "json"


def test_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_PORT", "9100")
    monkeypatch.setenv("WORKER_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("WORKER_LOG_FORMAT", "console")

    settings = Settings(_env_file=None)

    assert settings.port == 9100
    assert settings.log_level == "DEBUG"
    assert settings.log_format == "console"


def test_infrastructure_secrets_are_not_exposed_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYSQL_PASSWORD", "super-secret")
    monkeypatch.setenv("RABBITMQ_PASSWORD", "super-secret")
    monkeypatch.setenv("MINIO_ROOT_PASSWORD", "super-secret")

    settings = Settings(_env_file=None)

    assert "super-secret" not in repr(settings)


def test_invalid_log_level_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_LOG_LEVEL", "VERBOSE")

    with pytest.raises(Exception):
        Settings(_env_file=None)


# --------------------------------------------------------- 代码修复样本的仓库配置


def test_repo_options_default_to_repo_var_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认落在 `<仓库>/var/repos`：题库构建完就能跑，不用先配一堆环境变量。"""
    for name in ("WORKER_REPO_CACHE_DIR", "WORKER_REPO_EXTRA_ROOTS",
                 "WORKER_REPO_ALLOW_REMOTE"):
        monkeypatch.delenv(name, raising=False)

    options = Settings(_env_file=None).repo_options()

    assert options.cache_dir.name == "repos"
    assert options.cache_dir.parent.name == "var"
    assert options.allow_remote is False, "默认不许联网 clone：断网环境否则会随机失败"
    assert options.extra_roots == ()


def test_repo_options_parse_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("WORKER_REPO_CACHE_DIR", str(tmp_path / "repos"))
    monkeypatch.setenv("WORKER_REPO_EXTRA_ROOTS", f"{tmp_path / 'a'}, {tmp_path / 'b'} ")
    monkeypatch.setenv("WORKER_REPO_ALLOW_REMOTE", "true")
    monkeypatch.setenv("WORKER_REPO_GIT_TIMEOUT", "30")

    options = Settings(_env_file=None).repo_options()

    assert options.cache_dir == tmp_path / "repos"
    # 逗号分隔、两侧空格被忽略；空项不产生"根目录"这种灾难性白名单
    assert options.extra_roots == (tmp_path / "a", tmp_path / "b")
    assert options.allow_remote is True
    assert options.git_timeout == 30.0


def test_blank_extra_roots_is_not_an_empty_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """空串不能被解析成 `Path('')`——那等于把当前目录加进白名单。"""
    monkeypatch.setenv("WORKER_REPO_EXTRA_ROOTS", " , ,")

    assert Settings(_env_file=None).repo_options().extra_roots == ()
