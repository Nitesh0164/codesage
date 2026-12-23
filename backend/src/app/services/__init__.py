"""Business logic: use cases that combine repositories and external clients.

Services are called by the api layer and by background jobs. They own
transactions and the rules (consent, budgets, permissions).
"""
