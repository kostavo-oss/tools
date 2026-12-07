"""Postgres targets — Lakebase and any other Postgres — behind the same specs.

A target with `engine: postgres` is read and changed here, and planned with the
same differ and the same plan as a Unity Catalog target: what differs is how
live state is read (`introspect.py`), what SQL a change becomes (`planner.py`),
how a type is spelled (`types.py`) and how statements reach the database
(`connect.py`). Nothing here imports the Databricks SDK.

A spec names a table `database.schema.table`: the Postgres database first, the
same three-part shape a table has in Unity Catalog. Name a Lakebase database
catalog after its database and one name reads the same on both sides.
"""
