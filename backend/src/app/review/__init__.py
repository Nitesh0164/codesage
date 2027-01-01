"""What a review may look at, and what of it may leave this machine.

Pure functions: text and numbers in, frozen values out. Nothing here talks to
a database, to GitHub or to OpenAI, and nothing logs. Everything that comes in
was written by a stranger.

    filters      which files are looked at, and whether the change is small enough
    diff         the patch of one file, understood or rejected
    redaction    secrets out of a text (assigned_strings is a part of it)
    context      the few lines of a file that are worth sending
"""
