"""Database migrations (Alembic): every schema change as a numbered script.

``versions/`` holds one file per change, applied in order by
``uv run poe db-upgrade``. The tables are never created from the models
directly; a test checks that models and migrations describe the same schema.
"""
