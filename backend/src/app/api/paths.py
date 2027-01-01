"""Where the API lives. One place, so nothing has to guess."""

# Everything below this path is the JSON API (and its description).
API_PATH_PREFIX = "/api/"
# The routers of version 1 are included under this prefix.
API_V1_PREFIX = "/api/v1"
# What is for administrators. For everybody else nothing is there.
ADMIN_PATH_PREFIX = f"{API_V1_PREFIX}/admin/"
