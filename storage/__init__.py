"""Storage layer of myapi: CRUD modules over the SQLite schema.

Modules take an open connection as their first argument and commit
their own writes; no module here reads provider secrets — providers
store only the NAME of their env variable.
"""
