import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.db.session import engine
from app.seed.seeder import seed_plant_data


def test_runtime_role_boundaries(worker_sessions):
    with worker_sessions() as db:
        seed_plant_data(db)
        worker_engine = db.get_bind()
    for login, pool in (("smartplant_api", engine), ("smartplant_worker", worker_engine)):
        with pool.connect() as conn:
            assert conn.execute(text(
                "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )).one() == (login, False, False)
            assert conn.exec_driver_sql("SELECT count(*) FROM plants").scalar_one() == 0
            conn.exec_driver_sql("SELECT set_config('smartplant.plant_id','PL-01',true)")
            assert conn.exec_driver_sql("SELECT id FROM plants").scalars().all() == ["PL-01"]
            assert conn.exec_driver_sql(
                "UPDATE plants SET name=name WHERE id='PL-02'"
            ).rowcount == 0
            with pytest.raises(ProgrammingError) as denied:
                with conn.begin_nested():
                    conn.exec_driver_sql("UPDATE plants SET id='OTHER' WHERE id='PL-01'")
            assert denied.value.orig.sqlstate == "42501"
            assert conn.exec_driver_sql("SELECT count(*) FROM employee_skills").scalar_one() > 0
            assert conn.exec_driver_sql(
                "SELECT count(*) FROM employee_skills WHERE employee_id='P2-E003'"
            ).scalar_one() == 0
            conn.exec_driver_sql("SELECT set_config('smartplant.system_access','on',true)")
            assert bool(conn.exec_driver_sql(
                "SELECT count(*) FROM plants WHERE id='PL-02'"
            ).scalar_one()) == (login == "smartplant_worker")
            conn.commit()
            assert conn.exec_driver_sql("SELECT count(*) FROM plants").scalar_one() == 0


def test_tenant_tables_have_forced_rls_and_write_guards():
    with engine.connect() as conn:
        missing = conn.exec_driver_sql("""
            WITH RECURSIVE owned(id) AS (
                SELECT c.oid FROM pg_class c
                WHERE c.relnamespace='public'::regnamespace AND c.relkind IN ('r','p')
                  AND (c.relname='plants' OR EXISTS (
                      SELECT FROM pg_attribute a WHERE a.attrelid=c.oid AND a.attname='plant_id'
                      AND NOT a.attisdropped))
                UNION
                SELECT fk.conrelid FROM pg_constraint fk JOIN owned ON owned.id=fk.confrelid
                WHERE fk.contype='f'
            )
            SELECT relname FROM owned JOIN pg_class c ON c.oid=owned.id
            WHERE NOT (c.relrowsecurity AND c.relforcerowsecurity)
               OR pg_get_userbyid(c.relowner) <> 'smartplant_migrator'
               OR NOT EXISTS (SELECT FROM pg_policy p WHERE p.polrelid=c.oid
                              AND NOT p.polpermissive AND p.polcmd='*'
                              AND p.polqual IS NOT NULL AND p.polwithcheck IS NOT NULL)
        """).scalars().all()
        assert missing == []
