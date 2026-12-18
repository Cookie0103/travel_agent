import pytest
from sqlalchemy import URL, create_engine, text

from backend.persistence.temporary import temporary_database

pytestmark = pytest.mark.integration


def test_paired_experiment_has_an_independent_copy(postgres_url: URL) -> None:
    with pytest.raises(ValueError):
        with temporary_database(postgres_url, "eval", clone_from=postgres_url):
            pytest.fail("不接受普通数据库")
    with temporary_database(postgres_url, "eval") as original:
        engine = create_engine(original)
        with engine.begin() as db:
            db.execute(
                text(
                    "INSERT INTO external_api_usage(day,api,calls) "
                    "VALUES (CURRENT_DATE,'rakuten',2)"
                )
            )
        engine.dispose()
        with temporary_database(postgres_url, "eval", clone_from=original) as copied:
            assert copied.database != original.database
            other = create_engine(copied)
            with other.begin() as db:
                assert (
                    db.scalar(text("SELECT calls FROM external_api_usage WHERE api='rakuten'")) == 2
                )
                db.execute(text("UPDATE external_api_usage SET calls=4 WHERE api='rakuten'"))
            other.dispose()
        with engine.begin() as db:
            assert db.scalar(text("SELECT calls FROM external_api_usage WHERE api='rakuten'")) == 2
        engine.dispose()
