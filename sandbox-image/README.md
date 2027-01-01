# sandbox-image

The image `codesage_sandbox`, in which the dependencies of a repository are downloaded
and generated pytest tests run. Python 3.11, pip and pytest, a user without rights.
amd64 and arm64.

- `Dockerfile`: the base image is fixed by its digest, every package by its hash.
- `run_tests.py`: installs the downloaded wheels, runs one test file, prints the report.
- How the containers are started (no network, read-only, limits) is not in the image:
  see `backend/src/app/sandbox/specs.py`. What the sandbox does not protect against is
  written in `backend/src/app/sandbox/__init__.py`.

Build it for this machine (PowerShell, in the root of the repository):

```powershell
docker build --tag codesage_sandbox:local sandbox-image
```
