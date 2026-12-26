"""
TEST_SQLITE_NO_RETURNING=1 makes both engines behave as on SQLite before
3.35, such as RHEL/Rocky 9's 3.34, which has no RETURNING (#139). CI runs the
suite once with it. Check that the option really takes effect, so that run
can't pass without testing anything.
"""

import os

import pytest

from app.db.session import engine as app_engine
from tests.conftest import SQLITE_NO_RETURNING, TEST_DB_IS_POSTGRES, _TEST_ENGINE


@pytest.mark.skipif(
    os.environ.get("TEST_SQLITE_NO_RETURNING") != "1" or TEST_DB_IS_POSTGRES,
    reason="only with TEST_SQLITE_NO_RETURNING=1 on SQLite",
)
def test_both_engines_insert_without_returning():
    assert SQLITE_NO_RETURNING
    for engine in (_TEST_ENGINE, app_engine):
        dialect = engine.sync_engine.dialect
        assert not dialect.insert_returning
        assert not dialect.update_returning
        assert not dialect.insert_executemany_returning
