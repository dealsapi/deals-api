"""The location-linked knowledge graph (docs/GRAPH-ARCHITECTURE.md; plan phase 3).

- schema.py: the tables, declared against objects.py
- build.py:  `jobs graph-build`: store snapshot -> graph.db (DuckDB) + evidence.db (SQLite), checks, atomic swap
- conn.py:   paths, the locked read-only query connection, the reopen rule for a swap under a running server
- read.py:   code-owned reads (location set, candidate pool for a circle)
- parity.py: the graph's pool against search._read_graph over every occupied cell
"""
