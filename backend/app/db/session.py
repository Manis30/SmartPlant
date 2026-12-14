from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker, with_loader_criteria

from app.core.config import get_settings

settings = get_settings()

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    future=True,
)

SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
    info={"system_database_session": True},
)


def set_plant_scope(db: Session, plant_id: str) -> None:
    """Bind a request session to one plant for ORM reads and writes."""
    existing = db.info.get("plant_scope")
    if existing is not None and existing != plant_id:
        raise RuntimeError("A database session cannot be rebound to another plant.")
    db.info["plant_scope"] = plant_id
    db.info["system_database_session"] = False
    if db.in_transaction():
        db.connection().exec_driver_sql(
            "SELECT set_config('smartplant.system_access', 'off', true)"
        )
        db.connection().exec_driver_sql(
            "SELECT set_config('smartplant.plant_id', %s, true)",
            (plant_id,),
        )


def set_oidc_identity_scope(db: Session, issuer: str, subject: str) -> None:
    """Expose only the verified OIDC principal's entitlement rows to this transaction."""
    identity = (issuer.strip(), subject.strip())
    if not all(identity):
        raise ValueError("A non-empty verified OIDC issuer and subject are required for database scope.")
    existing = db.info.get("oidc_identity_scope")
    if existing is not None and existing != identity:
        raise RuntimeError("A database session cannot be rebound to another OIDC identity.")
    db.info["oidc_identity_scope"] = identity
    db.info["system_database_session"] = False
    if db.in_transaction():
        db.connection().exec_driver_sql("SELECT set_config('smartplant.system_access', 'off', true)")
        db.connection().exec_driver_sql(
            "SELECT set_config('smartplant.oidc_issuer', %s, true)", (identity[0],)
        )
        db.connection().exec_driver_sql(
            "SELECT set_config('smartplant.oidc_subject', %s, true)", (identity[1],)
        )


def set_service_account_scope(db: Session, token_prefix: str, token_hash: str) -> None:
    """Expose one presented service credential row for pre-tenant authentication."""
    credential = (token_prefix.strip(), token_hash.strip())
    if not all(credential):
        raise ValueError("A service token prefix and digest are required for database scope.")
    existing = db.info.get("service_account_scope")
    if existing is not None and existing != credential:
        raise RuntimeError("A database session cannot be rebound to another service credential.")
    db.info["service_account_scope"] = credential
    db.info["system_database_session"] = False
    if db.in_transaction():
        db.connection().exec_driver_sql("SELECT set_config('smartplant.system_access', 'off', true)")
        db.connection().exec_driver_sql(
            "SELECT set_config('smartplant.service_prefix', %s, true)", (credential[0],)
        )
        db.connection().exec_driver_sql(
            "SELECT set_config('smartplant.service_hash', %s, true)", (credential[1],)
        )


@event.listens_for(Session, "after_begin")
def _set_database_plant_scope(db: Session, _transaction, connection) -> None:
    system_access = "on" if db.info.get("system_database_session", False) else "off"
    connection.exec_driver_sql(
        "SELECT set_config('smartplant.system_access', %s, true)",
        (system_access,),
    )
    plant_id = db.info.get("plant_scope")
    if plant_id:
        connection.exec_driver_sql(
            "SELECT set_config('smartplant.plant_id', %s, true)",
            (plant_id,),
        )
    identity = db.info.get("oidc_identity_scope")
    if identity:
        connection.exec_driver_sql("SELECT set_config('smartplant.oidc_issuer', %s, true)", (identity[0],))
        connection.exec_driver_sql("SELECT set_config('smartplant.oidc_subject', %s, true)", (identity[1],))
    credential = db.info.get("service_account_scope")
    if credential:
        connection.exec_driver_sql("SELECT set_config('smartplant.service_prefix', %s, true)", (credential[0],))
        connection.exec_driver_sql("SELECT set_config('smartplant.service_hash', %s, true)", (credential[1],))


@event.listens_for(Session, "do_orm_execute")
def _scope_plant_reads(execute_state) -> None:
    plant_id = execute_state.session.info.get("plant_scope")
    if (
        not plant_id
        or not execute_state.is_select
        or execute_state.execution_options.get("allow_global_code_scan")
    ):
        return

    # Import after model registration to avoid import cycles during app startup.
    from app.models import Plant
    from app.db.base import Base

    statement = execute_state.statement.options(
        with_loader_criteria(Plant, lambda model: model.id == plant_id, include_aliases=True)
    )
    for mapper in Base.registry.mappers:
        model = mapper.class_
        if model is Plant or not hasattr(model, "plant_id"):
            continue
        statement = statement.options(
            with_loader_criteria(model, lambda row: row.plant_id == plant_id, include_aliases=True)
        )
    execute_state.statement = statement


@event.listens_for(Session, "before_flush")
def _scope_plant_writes(db: Session, _flush_context, _instances) -> None:
    plant_id = db.info.get("plant_scope")
    if not plant_id:
        return
    from app.models import Plant

    for row in (*db.new, *db.dirty, *db.deleted):
        row_plant_id = getattr(row, "plant_id", None)
        if row_plant_id is None and isinstance(row, Plant):
            row_plant_id = row.id
        if row_plant_id is not None and row_plant_id != plant_id:
            raise PermissionError("A plant-scoped database session cannot write another plant's records.")


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    # HTTP requests begin untrusted; resolve_actor binds a tenant before querying
    # plant-owned rows. Direct SessionLocal users are trusted internal workers.
    db.info["system_database_session"] = False
    try:
        yield db
    finally:
        db.close()
