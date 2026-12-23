"""Data access: every database query lives here.

Each function requires a user or an explicit SystemContext, so a query can
never run without saying on whose behalf it runs (tenant isolation).
"""
