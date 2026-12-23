"""Background jobs: work that happens after a request was answered.

Layer rule: a job is an entry point, like an API route. The API layer never
imports arq; it hands work to ``JobQueue`` through a service. Job arguments
contain ids only, never payloads, code or credentials, because the queue
library logs them.
"""
