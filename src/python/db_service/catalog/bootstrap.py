"""Startup loading and one-time initialization of the reserved dictionary table."""

from __future__ import annotations

import json
import logging

from db_service.catalog.dictionary import (
    DICTIONARY_COLUMN_TYPES,
    DICTIONARY_ROOT_KEY,
    DICTIONARY_TABLE_ID,
    catalog_from_dict,
    serialize_catalog,
    write_catalog_row,
)
from db_service.catalog.models import Catalog
from db_service.common.errors import ConsistencyError, FatalStorageError, SqlError
from db_service.storage.engine_gateway import EngineGateway

_logger = logging.getLogger("db_service.catalog")


class CatalogBootstrap:
    def __init__(self, gateway: EngineGateway) -> None:
        self.gateway = gateway
        self._needs_migration = False

    def load(self) -> Catalog:
        status = self.gateway.probe_table(DICTIONARY_TABLE_ID, DICTIONARY_COLUMN_TYPES)
        if status == "ok":
            catalog = self._load_existing()
            self._verify_physical(catalog)
            if self._needs_migration:
                self._persist_migration(catalog)
            return catalog
        if status == "mismatch":
            raise ConsistencyError(
                "reserved dictionary table has an unexpected physical schema"
            )

        table_ids = self.gateway.list_table_ids()
        index_ids = self.gateway.list_index_ids()
        if table_ids or index_ids:
            raise ConsistencyError(
                "reserved dictionary table is missing while physical objects exist "
                f"(tables={table_ids!r}, indexes={index_ids!r})"
            )
        return self._initialize_new_database()

    def _load_existing(self) -> Catalog:
        self.gateway.open_table(DICTIONARY_TABLE_ID, DICTIONARY_COLUMN_TYPES)
        rows = self.gateway.table_scan(
            DICTIONARY_TABLE_ID, DICTIONARY_COLUMN_TYPES
        )
        if len(rows) != 1:
            raise ConsistencyError(
                f"dictionary table must contain exactly one root row, found {len(rows)}"
            )
        rid, row = rows[0]
        if (
            len(row) != 2
            or row[0] != DICTIONARY_ROOT_KEY
            or not isinstance(row[1], str)
        ):
            raise ConsistencyError("dictionary root row is missing or malformed")
        try:
            payload = json.loads(row[1])
        except (ValueError, TypeError) as exc:
            raise ConsistencyError("dictionary root payload is not valid JSON") from exc
        self._needs_migration = payload.get("version") == 1
        catalog = catalog_from_dict(payload)
        catalog.dict_rid = rid
        return catalog

    def _persist_migration(self, catalog: Catalog) -> None:
        """Persist an in-place v1→v2 dictionary upgrade in one Engine transaction."""

        self.gateway.begin()
        try:
            write_catalog_row(self.gateway, catalog)
            self.gateway.commit()
        except BaseException:
            try:
                if self.gateway.in_transaction:
                    self.gateway.rollback()
            except Exception:
                _logger.exception("failed to roll back catalog migration")
            finally:
                try:
                    self.gateway.invalidate_handles()
                except Exception:
                    pass
            raise
        self._needs_migration = False
        _logger.info("migrated data dictionary to catalog version %s", catalog.version)

    def _verify_physical(self, catalog: Catalog) -> None:
        expected_tables = {DICTIONARY_TABLE_ID} | {
            table.table_id for table in catalog.tables.values()
        }
        physical_tables = set(self.gateway.list_table_ids())
        if physical_tables != expected_tables:
            raise ConsistencyError(
                "physical table IDs do not match the data dictionary: "
                f"physical={sorted(physical_tables)!r}, expected={sorted(expected_tables)!r}"
            )
        expected_indexes = {
            index.index_id for index in catalog.indexes.values()
        }
        physical_indexes = set(self.gateway.list_index_ids())
        if physical_indexes != expected_indexes:
            raise ConsistencyError(
                "physical index IDs do not match the data dictionary: "
                f"physical={sorted(physical_indexes)!r}, "
                f"expected={sorted(expected_indexes)!r}"
            )

        for table in catalog.tables.values():
            status = self.gateway.probe_table(table.table_id, table.column_types)
            if status != "ok":
                raise ConsistencyError(
                    f"physical table {table.name!r} (id={table.table_id}) is "
                    f"{status} while the dictionary expects it"
                )
        for index in catalog.indexes.values():
            table = catalog.table_by_id(index.table_id)
            if table is None:
                raise ConsistencyError(
                    f"dictionary index {index.name!r} references missing table"
                )
            key_types = table.key_types(index.columns)
            status = self.gateway.probe_index(
                index.index_id, key_types, index.unique
            )
            if status != "ok":
                raise ConsistencyError(
                    f"physical index {index.name!r} (id={index.index_id}) is "
                    f"{status} while the dictionary expects it"
                )

    def _initialize_new_database(self) -> Catalog:
        catalog = Catalog()
        payload = serialize_catalog(catalog)
        self.gateway.begin()
        try:
            self.gateway.create_table(
                DICTIONARY_TABLE_ID, DICTIONARY_COLUMN_TYPES
            )
            rid = self.gateway.table_insert(
                DICTIONARY_TABLE_ID,
                DICTIONARY_COLUMN_TYPES,
                (DICTIONARY_ROOT_KEY, payload),
            )
            self.gateway.commit()
        except BaseException:
            try:
                if self.gateway.in_transaction:
                    self.gateway.rollback()
            except Exception:
                _logger.exception("failed to roll back dictionary initialization")
            finally:
                try:
                    self.gateway.invalidate_handles()
                except Exception:
                    pass
            raise
        catalog.dict_rid = rid
        _logger.info("initialized new data dictionary (root rid=%s)", rid)
        return catalog


def persist_catalog(gateway: EngineGateway, catalog: Catalog) -> None:
    """Persist metadata in the current transaction (used by DDL execution)."""

    write_catalog_row(gateway, catalog)
