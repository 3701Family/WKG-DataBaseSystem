from __future__ import annotations

import os

import pytest

from db_service.catalog.bootstrap import CatalogBootstrap, persist_catalog
from db_service.catalog.dictionary import (
    DICTIONARY_COLUMN_TYPES,
    DICTIONARY_TABLE_ID,
    catalog_from_dict,
    serialize_catalog,
)
from db_service.catalog.models import (
    Catalog,
    ColumnDef,
    IndexDef,
    TableDef,
    UniqueDef,
    ViewDef,
)
from db_service.common.errors import ConsistencyError
from db_service.storage.engine_gateway import EngineGateway


def _sample_catalog(base: Catalog) -> Catalog:
    catalog = base.clone()
    table_id = catalog.allocate_table_id()
    pk_index_id = catalog.allocate_index_id()
    uq_index_id = catalog.allocate_index_id()
    catalog.tables["items"] = TableDef(
        table_id=table_id,
        name="items",
        columns=[
            ColumnDef("id", "INT", "integer", False, int_bits=32),
            ColumnDef("name", "TEXT", "character varying(20)", True, length=20),
        ],
        primary_key=["id"],
        uniques=[UniqueDef("uq_items_name", ["name"])],
    )
    catalog.indexes["__pk_items"] = IndexDef(
        index_id=pk_index_id,
        name="__pk_items",
        table_id=2,
        columns=["id"],
        unique=True,
        constraint="primary_key",
        constraint_name="__pk_items",
    )
    catalog.indexes["__uq_items_name"] = IndexDef(
        index_id=uq_index_id,
        name="__uq_items_name",
        table_id=2,
        columns=["name"],
        unique=True,
        constraint="unique",
        constraint_name="uq_items_name",
    )
    catalog.views["item_names"] = ViewDef("item_names", "SELECT name FROM items")
    return catalog


def test_dictionary_roundtrip_and_validation():
    catalog = _sample_catalog(Catalog())
    payload = serialize_catalog(catalog)
    parsed = catalog_from_dict(__import__("json").loads(payload))
    assert parsed.to_dict() == catalog.to_dict()
    with pytest.raises(ConsistencyError):
        catalog_from_dict({"version": 99, "tables": [], "indexes": [], "views": []})


def test_new_database_bootstrap_and_reopen(db_dir):
    path = os.path.join(db_dir, "data")
    gateway = EngineGateway.open(path)
    try:
        catalog = CatalogBootstrap(gateway).load()
        assert catalog.tables == {}
        assert catalog.dict_rid is not None
        assert gateway.list_table_ids() == (DICTIONARY_TABLE_ID,)
        assert gateway.list_index_ids() == ()
        assert CatalogBootstrap(gateway).load().to_dict() == catalog.to_dict()
    finally:
        gateway.close()

    reopened = EngineGateway.open(path)
    try:
        loaded = CatalogBootstrap(reopened).load()
        assert loaded.tables == {}
        assert loaded.dict_rid is not None
    finally:
        reopened.close()


def test_catalog_and_physical_ddl_roll_back_together(db_dir):
    gateway = EngineGateway.open(os.path.join(db_dir, "data"))
    try:
        base = CatalogBootstrap(gateway).load()
        new_catalog = _sample_catalog(base)
        table_id = new_catalog.tables["items"].table_id
        pk_id = new_catalog.indexes["__pk_items"].index_id
        uq_id = new_catalog.indexes["__uq_items_name"].index_id
        gateway.begin()
        persist_catalog(gateway, new_catalog)
        gateway.create_table(table_id, new_catalog.tables["items"].column_types)
        gateway.create_index(pk_id, ("INT",), True)
        gateway.create_index(uq_id, ("TEXT",), True)
        gateway.rollback()
        gateway.invalidate_handles()

        loaded = CatalogBootstrap(gateway).load()
        assert loaded.tables == {}
        assert gateway.list_table_ids() == (DICTIONARY_TABLE_ID,)
        assert gateway.list_index_ids() == ()
    finally:
        gateway.close()


def test_committed_catalog_survives_reopen(db_dir):
    path = os.path.join(db_dir, "data")
    gateway = EngineGateway.open(path)
    try:
        base = CatalogBootstrap(gateway).load()
        new_catalog = _sample_catalog(base)
        table_id = new_catalog.tables["items"].table_id
        pk_id = new_catalog.indexes["__pk_items"].index_id
        uq_id = new_catalog.indexes["__uq_items_name"].index_id
        gateway.begin()
        persist_catalog(gateway, new_catalog)
        gateway.create_table(table_id, new_catalog.tables["items"].column_types)
        gateway.create_index(pk_id, ("INT",), True)
        gateway.create_index(uq_id, ("TEXT",), True)
        gateway.commit()
        base.replace(new_catalog)
    finally:
        gateway.close()

    reopened = EngineGateway.open(path)
    try:
        loaded = CatalogBootstrap(reopened).load()
        assert loaded.to_dict() == new_catalog.to_dict()
        assert loaded.views["item_names"].definition_sql == "SELECT name FROM items"
    finally:
        reopened.close()


def test_corrupt_dictionary_or_orphan_physical_object_is_rejected(db_dir):
    path = os.path.join(db_dir, "data")
    gateway = EngineGateway.open(path)
    try:
        catalog = CatalogBootstrap(gateway).load()
        gateway.begin()
        gateway.table_update(
            DICTIONARY_TABLE_ID,
            DICTIONARY_COLUMN_TYPES,
            catalog.dict_rid,
            ("root", "{not-json"),
        )
        gateway.commit()
    finally:
        gateway.close()
    reopened = EngineGateway.open(path)
    try:
        with pytest.raises(ConsistencyError):
            CatalogBootstrap(reopened).load()
    finally:
        reopened.close()

    orphan_dir = os.path.join(db_dir, "orphan")
    orphan = EngineGateway.open(orphan_dir)
    try:
        orphan.begin()
        orphan.create_table(7, ("INT",))
        orphan.commit()
    finally:
        orphan.close()
    orphan = EngineGateway.open(orphan_dir)
    try:
        with pytest.raises(ConsistencyError):
            CatalogBootstrap(orphan).load()
    finally:
        orphan.close()


def test_signature_mismatch_is_detected(db_dir):
    path = os.path.join(db_dir, "data")
    gateway = EngineGateway.open(path)
    try:
        base = CatalogBootstrap(gateway).load()
        new_catalog = _sample_catalog(base)
        table_id = new_catalog.tables["items"].table_id
        pk_id = new_catalog.indexes["__pk_items"].index_id
        uq_id = new_catalog.indexes["__uq_items_name"].index_id
        gateway.begin()
        persist_catalog(gateway, new_catalog)
        gateway.create_table(table_id, ("TEXT", "TEXT"))  # wrong physical signature
        gateway.create_index(pk_id, ("INT",), True)
        gateway.create_index(uq_id, ("TEXT",), True)
        gateway.commit()
    finally:
        gateway.close()
    reopened = EngineGateway.open(path)
    try:
        with pytest.raises(ConsistencyError):
            CatalogBootstrap(reopened).load()
    finally:
        reopened.close()
