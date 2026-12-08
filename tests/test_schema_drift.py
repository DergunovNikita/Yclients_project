"""The models describe the schema production has (foreign keys, unique constraints, index names, column types)."""
import os

import pytest
from sqlalchemy import create_engine

from scripts.check_schema_drift import URL_ENV, schema_drift, unexpected_differences


def test_a_difference_is_reported_unless_its_text_is_on_the_allow_list():
    diffs = [('add_index', 'ix_one'), [('modify_type', None, 'orders', 'amount', 'INTEGER')]]

    assert len(unexpected_differences(diffs, allowed=())) == 2
    assert unexpected_differences(diffs, allowed=('ix_one', 'amount')) == []
    assert unexpected_differences(diffs, allowed=('ix_one',)) == [str(diffs[1][0])]


@pytest.mark.skipif(not os.getenv(URL_ENV), reason=f'{URL_ENV} is not set (a local production copy after migrate.py)')
def test_models_match_the_migrated_database():
    engine = create_engine(os.environ[URL_ENV])
    try:
        assert schema_drift(engine) == []
    finally:
        engine.dispose()


def test_the_comparison_sees_every_model_table_missing_from_an_empty_database():
    """Guards the guard: against an empty database every model table is a difference."""
    engine = create_engine('sqlite://')

    assert schema_drift(engine)
