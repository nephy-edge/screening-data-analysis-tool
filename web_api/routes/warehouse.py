"""Snowflake data-source routes (named /api/redshift/* for the React client)."""

from __future__ import annotations

import re
from typing import Any

import pandas as pd
import requests
import warehouse
from ai_client import (
    _suggest_redshift_filter,
)
from fastapi import APIRouter, HTTPException
from integrations import (
    _redshift_job_status,
    _redshift_list_all_tables,
    _redshift_list_columns,
    _redshift_list_schemas,
    _redshift_list_tables,
    _redshift_start_table_job,
)
from pydantic import BaseModel, Field

from web_api.core import (
    _ai_error,
    _json_safe,
    _register_ingest,
)

router = APIRouter()


# Snowflake-backed tables, queried directly via the SQL Statement API (see
# scripts/warehouse.py). These routes used to proxy to a local redshift-api
# service; the routes keep the "redshift" name so the React client's URLs
# did not have to change when that hop was removed.
@router.get("/api/redshift/config")
def redshift_config() -> dict[str, bool]:
    return {"available": warehouse.is_configured()}


def _require_warehouse() -> None:
    if not warehouse.is_configured():
        raise HTTPException(
            status_code=503,
            detail=(
                "Snowflake isn't configured on this server "
                "(set SNOWFLAKE_ACCOUNT and SNOWFLAKE_PAT)."
            ),
        )


_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_]+")


@router.get("/api/redshift/schemas")
def redshift_schemas(database: str = "MAESTRO_SRC") -> list[str]:
    """Every schema under `database`, for the "Other table" mode's schema
    dropdown - unlike /borrowers (schemas that happen to own a LOANS table),
    this covers e.g. SALMON, which has no LOANS table."""
    _require_warehouse()
    if not _IDENTIFIER_RE.fullmatch(database):
        raise HTTPException(status_code=422, detail="Database must be a plain identifier.")
    try:
        return _redshift_list_schemas(database)
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't list schemas from the warehouse: {exc}"
        ) from exc


@router.get("/api/redshift/tables")
def redshift_tables(schema: str, database: str = "MAESTRO_SRC") -> list[str]:
    """Every table in `database.schema`, for the "Other table" mode's table
    dropdown, once a schema is picked."""
    _require_warehouse()
    if not (_IDENTIFIER_RE.fullmatch(database) and _IDENTIFIER_RE.fullmatch(schema)):
        raise HTTPException(status_code=422, detail="Database/schema must be plain identifiers.")
    try:
        return _redshift_list_tables(schema, database)
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't list tables from the warehouse: {exc}"
        ) from exc


@router.get("/api/redshift/all-tables")
def redshift_all_tables(database: str = "MAESTRO_SRC") -> list[list[str]]:
    """Every [schema, table] in `database`, for the web app's single table
    picker (no database/schema dropdowns)."""
    _require_warehouse()
    if not _IDENTIFIER_RE.fullmatch(database):
        raise HTTPException(status_code=422, detail="Database must be a plain identifier.")
    try:
        return _redshift_list_all_tables(database)
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't list tables from the warehouse: {exc}"
        ) from exc


@router.get("/api/redshift/columns")
def redshift_columns(schema: str, table: str, database: str = "MAESTRO_SRC") -> list[str]:
    """Every column in `database.schema.table`, for the period filter's
    date-column dropdown."""
    _require_warehouse()
    if not all(_IDENTIFIER_RE.fullmatch(x) for x in (database, schema, table)):
        raise HTTPException(
            status_code=422, detail="Database/schema/table must be plain identifiers."
        )
    try:
        return _redshift_list_columns(schema, table, database)
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't list columns from the warehouse: {exc}"
        ) from exc


class RedshiftFilterBody(BaseModel):
    schemaName: str = Field(..., description="Schema (e.g. 'SALMON').")
    table: str
    database: str = "MAESTRO_SRC"
    request: str = Field(
        ...,
        description="Natural-language filter description, e.g. 'active loans from 2024 onwards'.",
    )


@router.post("/api/redshift/filter")
def redshift_filter(body: RedshiftFilterBody) -> dict[str, Any]:
    """AI-assisted filter translation (ai_client._suggest_redshift_filter):
    turn a natural-language description into a SQL WHERE condition, grounded
    in the target table's real column names (via /api/redshift/columns's
    underlying helper). Shown to the user to review/edit before it's ever
    run against the warehouse - see redshift_table's `where` param. Returns
    {"where": None} (not an error) when no DEEPINFRA_API_KEY is configured
    or the model declined as too vague, mirroring /api/ai/derive-column."""
    _require_warehouse()
    if not (
        _IDENTIFIER_RE.fullmatch(body.database)
        and _IDENTIFIER_RE.fullmatch(body.schemaName)
        and _IDENTIFIER_RE.fullmatch(body.table)
    ):
        raise HTTPException(
            status_code=422, detail="Database/schema/table must be plain identifiers."
        )
    try:
        columns = _redshift_list_columns(body.schemaName, body.table, body.database)
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't list columns from the warehouse: {exc}"
        ) from exc
    try:
        result = _suggest_redshift_filter(
            f"{body.database}.{body.schemaName}.{body.table}", columns, body.request
        )
    except requests.RequestException as exc:
        raise _ai_error(exc) from exc
    return {"where": result.get("where") if result else None}


class RedshiftTableStartBody(BaseModel):
    schemaName: str = Field(..., description="Schema (e.g. 'SALMON').")
    table: str
    database: str = "MAESTRO_SRC"
    limit: int = 100_000
    where: str | None = None


def _validate_redshift_identifiers(database: str, schema: str, table: str) -> None:
    if not (
        _IDENTIFIER_RE.fullmatch(database)
        and _IDENTIFIER_RE.fullmatch(schema)
        and _IDENTIFIER_RE.fullmatch(table)
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "Database/schema/table must be plain identifiers "
                "(letters, digits, underscores only)."
            ),
        )


@router.post("/api/redshift/table/start")
def redshift_table_start(body: RedshiftTableStartBody) -> dict[str, str]:
    """Start a table fetch as a background job on the warehouse API and
    return its job id, so the client can poll /api/redshift/table/status for
    real progress (partitions fetched so far) instead of one request that
    blocks silently for however long a big table takes - see
    integrations._redshift_start_table_job."""
    _require_warehouse()
    _validate_redshift_identifiers(body.database, body.schemaName, body.table)
    try:
        job_id = _redshift_start_table_job(
            body.database, body.schemaName, body.table, body.limit, body.where
        )
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(status_code=502, detail=f"Couldn't start the fetch: {exc}") from exc
    return {"jobId": job_id}


@router.get("/api/redshift/table/status")
def redshift_table_status(jobId: str, schema: str, table: str) -> dict[str, Any]:
    """Poll one job started by /api/redshift/table/start. While running,
    returns partition progress only; once done, also registers the result as
    a normal ingest (same as the synchronous /api/redshift/table) and
    returns that payload alongside the final progress counts."""
    _require_warehouse()
    try:
        status_payload = _redshift_job_status(jobId)
    except (requests.RequestException, warehouse.WarehouseError) as exc:
        raise HTTPException(
            status_code=502, detail=f"Couldn't check fetch progress: {exc}"
        ) from exc

    result: dict[str, Any] = {
        "status": status_payload["status"],
        "partitionsDone": status_payload.get("partitionsDone", 0),
        "partitionsTotal": status_payload.get("partitionsTotal", 1),
    }
    if status_payload["status"] == "error":
        result["error"] = status_payload.get("error") or "The fetch failed."
    elif status_payload["status"] == "done":
        df = pd.DataFrame(status_payload["rows"], columns=status_payload["columns"])
        if df.empty:
            result["error"] = f"{schema}.{table} came back empty."
            result["status"] = "error"
        else:
            result.update(_json_safe(_register_ingest(None, f"{schema}_{table}.csv", df=df)))
    return result
