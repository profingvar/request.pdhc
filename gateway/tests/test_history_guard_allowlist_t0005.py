"""T-0005 (ruff S608): history_guard builds DDL from table IDENTIFIERS, which
cannot be bound parameters. The f-strings are safe only because every table
name is checked against GUARDED_TABLES first; these tests pin that check."""
import pytest

from app.services.history_guard import GUARDED_TABLES, ddl_for, drop_ddl_for


@pytest.mark.parametrize("dialect", ["postgresql", "sqlite"])
def test_every_guarded_table_still_gets_its_ddl(dialect):
    for table in GUARDED_TABLES:
        assert ddl_for(table, dialect)
        assert drop_ddl_for(table, dialect)


@pytest.mark.parametrize("fn", [ddl_for, drop_ddl_for])
@pytest.mark.parametrize("dialect", ["postgresql", "sqlite"])
def test_a_table_outside_the_allow_list_is_refused(fn, dialect):
    with pytest.raises(ValueError):
        fn("patients; DROP TABLE service_requests --", dialect)
