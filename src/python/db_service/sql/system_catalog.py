"""Read-only information_schema-style catalog views for protocol v2."""

from __future__ import annotations

from db_service.catalog.models import Catalog
from db_service.sql.type_system import int_type, text_type


def system_view_columns(name: str):
    """Return [(column_name, SqlType)] for a supported system view, or None."""
    key = name.lower()
    text = text_type
    rows = {
        "information_schema.schemata": [
            ("schema_name", text()), ("schema_owner", text()),
        ],
        "information_schema.tables": [
            ("table_catalog", text()), ("table_schema", text()),
            ("table_name", text()), ("table_type", text()), ("table_owner", text()),
        ],
        "information_schema.columns": [
            ("table_schema", text()), ("table_name", text()),
            ("column_name", text()), ("ordinal_position", int_type(32)),
            ("data_type", text()), ("is_nullable", text()), ("column_default", text()),
        ],
        "information_schema.views": [
            ("table_schema", text()), ("table_name", text()),
            ("view_definition", text()), ("view_owner", text()),
        ],
        "information_schema.sequences": [
            ("sequence_schema", text()), ("sequence_name", text()),
            ("data_type", text()), ("start_value", text()), ("minimum_value", text()),
            ("maximum_value", text()), ("increment", text()), ("cycle_option", text()),
        ],
        "information_schema.routines": [
            ("routine_schema", text()), ("routine_name", text()),
            ("routine_type", text()), ("data_type", text()), ("external_language", text()),
        ],
        "information_schema.triggers": [
            ("trigger_schema", text()), ("trigger_name", text()),
            ("event_manipulation", text()), ("event_object_schema", text()),
            ("event_object_table", text()), ("action_timing", text()),
            ("action_orientation", text()), ("function_name", text()),
        ],
        "information_schema.table_constraints": [
            ("constraint_schema", text()), ("constraint_name", text()),
            ("table_schema", text()), ("table_name", text()), ("constraint_type", text()),
        ],
        "information_schema.key_column_usage": [
            ("constraint_catalog", text()), ("constraint_schema", text()),
            ("constraint_name", text()), ("table_catalog", text()),
            ("table_schema", text()), ("table_name", text()),
            ("column_name", text()), ("ordinal_position", int_type(32)),
        ],
        "information_schema.referential_constraints": [
            ("constraint_catalog", text()), ("constraint_schema", text()),
            ("constraint_name", text()), ("unique_constraint_catalog", text()),
            ("unique_constraint_schema", text()), ("unique_constraint_name", text()),
            ("match_option", text()), ("update_rule", text()), ("delete_rule", text()),
        ],
        "information_schema.constraint_column_usage": [
            ("table_catalog", text()), ("table_schema", text()),
            ("table_name", text()), ("column_name", text()),
            ("constraint_catalog", text()), ("constraint_schema", text()),
            ("constraint_name", text()),
        ],
    }
    return rows.get(key)


def system_view_rows(catalog: Catalog, name: str) -> list[tuple]:
    key = name.lower()
    columns = system_view_columns(key)
    if columns is None:
        return []
    if key == "information_schema.schemata":
        return [
            (schema.name, schema.owner)
            for schema in sorted(catalog.schemas.values(), key=lambda s: s.name)
        ]
    if key == "information_schema.tables":
        result = []
        for rel_name in sorted(catalog.tables):
            obj = catalog.tables[rel_name]
            result.append(("wkg", catalog.schema_of(rel_name), catalog.local_name(rel_name),
                           "BASE TABLE", obj.owner))
        for rel_name in sorted(catalog.views):
            obj = catalog.views[rel_name]
            result.append(("wkg", catalog.schema_of(rel_name), catalog.local_name(rel_name),
                           "VIEW", obj.owner))
        return result
    if key == "information_schema.columns":
        result = []
        for rel_name in sorted(catalog.tables):
            table = catalog.tables[rel_name]
            for ordinal, col in enumerate(table.columns, 1):
                result.append((
                    catalog.schema_of(rel_name), catalog.local_name(rel_name),
                    col.name, ordinal, col.type_name,
                    "YES" if col.nullable else "NO", col.default_sql,
                ))
        return result
    if key == "information_schema.views":
        return [
            (catalog.schema_of(name_), catalog.local_name(name_), view.definition_sql, view.owner)
            for name_, view in sorted(catalog.views.items())
        ]
    if key == "information_schema.sequences":
        return [
            (catalog.schema_of(name_), catalog.local_name(name_), "bigint",
             str(seq.start_value), str(seq.min_value), str(seq.max_value),
             str(seq.increment), "YES" if seq.cycle else "NO")
            for name_, seq in sorted(catalog.sequences.items())
        ]
    if key == "information_schema.routines":
        all_functions = list(catalog.functions.values()) + list(catalog.function_overloads)
        return [
            (catalog.schema_of(fn.name), catalog.local_name(fn.name), "FUNCTION",
             fn.return_type, fn.language)
            for fn in sorted(all_functions, key=lambda item: item.name)
        ]
    if key == "information_schema.triggers":
        result = []
        for name_, trig in sorted(catalog.triggers.items()):
            for event in trig.events:
                result.append((
                    catalog.schema_of(name_), catalog.local_name(name_), event,
                    catalog.schema_of(trig.table_name), catalog.local_name(trig.table_name),
                    trig.timing, trig.orientation, trig.function_name,
                ))
        return result
    if key == "information_schema.table_constraints":
        result = []
        for rel_name, table in sorted(catalog.tables.items()):
            schema = catalog.schema_of(rel_name)
            local = catalog.local_name(rel_name)
            if table.primary_key:
                result.append((schema, f"{local}_pkey", schema, local, "PRIMARY KEY"))
            for unique in table.uniques:
                result.append((schema, unique.name, schema, local, "UNIQUE"))
            for fk in table.foreign_keys:
                result.append((schema, fk.name, schema, local, "FOREIGN KEY"))
            for check in table.checks:
                result.append((schema, check.name, schema, local, "CHECK"))
        return result
    if key == "information_schema.key_column_usage":
        result = []
        for rel_name, table in sorted(catalog.tables.items()):
            schema = catalog.schema_of(rel_name)
            local = catalog.local_name(rel_name)
            def add(constraint_name: str, columns: list[str]) -> None:
                for ordinal, col_name in enumerate(columns, 1):
                    result.append(("wkg", schema, constraint_name, "wkg", schema, local, col_name, ordinal))
            if table.primary_key:
                add(f"{local}_pkey", table.primary_key)
            for unique in table.uniques:
                add(unique.name, unique.columns)
            for fk in table.foreign_keys:
                add(fk.name, fk.columns)
        return result
    if key == "information_schema.referential_constraints":
        result = []
        for rel_name, table in sorted(catalog.tables.items()):
            schema = catalog.schema_of(rel_name)
            for fk in table.foreign_keys:
                parent = catalog.tables.get(fk.ref_table)
                parent_schema = catalog.schema_of(fk.ref_table)
                unique_name = ""
                if parent is not None:
                    if parent.primary_key == fk.ref_columns:
                        unique_name = f"{catalog.local_name(fk.ref_table)}_pkey"
                    else:
                        for unique in parent.uniques:
                            if unique.columns == fk.ref_columns:
                                unique_name = unique.name
                                break
                result.append((
                    "wkg", schema, fk.name, "wkg", parent_schema, unique_name,
                    "SIMPLE", "NO ACTION", "NO ACTION",
                ))
        return result
    if key == "information_schema.constraint_column_usage":
        result = []
        for table in sorted(catalog.tables.values(), key=lambda item: item.name):
            for fk in table.foreign_keys:
                parent_schema = catalog.schema_of(fk.ref_table)
                parent_name = catalog.local_name(fk.ref_table)
                for col in fk.ref_columns:
                    result.append((
                        "wkg", parent_schema, parent_name, col,
                        "wkg", catalog.schema_of(table.name), fk.name,
                    ))
        return result
    return []
