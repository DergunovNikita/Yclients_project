"""The models describe the schema production has (foreign keys, unique constraints, index names, column types)."""
import os

import pytest
from sqlalchemy import Column, ForeignKey, Index, Integer, MetaData, Table, create_engine

from models import Base, PortalBranch, PortalUserBranch
from scripts.check_schema_drift import URL_ENV, describe, schema_drift, unexpected_differences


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


def test_a_foreign_key_or_index_difference_names_the_table_columns_and_cascade():
    """The text is what ALLOWED matches against, so it has to carry the names rather than a memory address."""
    metadata = MetaData()
    parent = Table('parent', metadata, Column('id', Integer, primary_key=True))
    child = Table(
        'child', metadata, Column('id', Integer, primary_key=True),
        Column('parent_id', Integer, ForeignKey('parent.id', ondelete='CASCADE')),
    )
    index = Index('ix_child_parent_id', child.c.parent_id)
    foreign_key = next(iter(child.foreign_key_constraints))

    assert describe(('add_fk', foreign_key)) == 'add_fk: child(parent_id) name=None -> parent ondelete=CASCADE'
    assert describe(('remove_index', index)) == 'remove_index: child(parent_id) name=ix_child_parent_id'
    assert parent is not None


def test_the_models_keep_the_constraint_names_production_has():
    """Names the database comparison guards but a run without PostgreSQL would not notice: constraints keep their
    explicit names (only indexes follow the naming convention) and the two unique constraints exist."""
    assert set(Base.metadata.naming_convention) == {'ix'}
    assert 'uq_portal_branch_account_company' in {c.name for c in PortalBranch.__table__.constraints}
    assert 'uq_portal_user_branch' in {c.name for c in PortalUserBranch.__table__.constraints}
