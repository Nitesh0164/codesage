"""The only code that talks to OpenAI.

One client: checks the kill switch and consent, reserves budget, calls the
Responses API, settles the reservation and writes the usage ledger.
"""
