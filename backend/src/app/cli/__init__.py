"""Command-line entry points that need more than one layer.

Layer rule: like an API route or a job, a command only starts things. It
reads the settings, builds the services and prints the result; rules and
queries stay in the services and the data-access layer.
"""
