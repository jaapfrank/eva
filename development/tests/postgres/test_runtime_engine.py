"""The runtime pool policy is shared without reusing pools between roles."""
from unittest.mock import Mock

import pytest
import sqlalchemy as sa

from eva.adapters.postgres.connection import create_runtime_engine


def test_runtime_pools_keep_the_explicit_core_timezone_and_driver(monkeypatch):
    create = Mock(side_effect=[object(), object()])
    monkeypatch.setattr(sa, "create_engine", create)
    worker = create_runtime_engine("postgresql://unused/db")
    core = create_runtime_engine("postgresql+psycopg://unused/db", utc=True)
    assert core is not worker
    for call, suffix in zip(create.call_args_list, ("", " -c timezone=UTC"), strict=True):
        assert call.args == ("postgresql+psycopg://unused/db",)
        assert call.kwargs == {"pool_pre_ping": True, "connect_args": {
            "prepare_threshold": None, "options": "-c plan_cache_mode=force_custom_plan" + suffix}}
    with pytest.raises(ValueError):
        create_runtime_engine("sqlite:///unused")
    assert create.call_count == 2


def test_component_work_producer_can_still_import_the_driver_selector():
    from eva.bootstrap.runtime import sqlalchemy_postgres_dsn

    assert sqlalchemy_postgres_dsn("postgresql://unused/db") == "postgresql+psycopg://unused/db"
