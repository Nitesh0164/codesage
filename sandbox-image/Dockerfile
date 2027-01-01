# The image in which dependencies are downloaded and generated tests run. Two
# containers, one image; how they are started is in backend/src/app/sandbox/specs.py.
#
# The digest is the one of the list for all processors (amd64 and arm64 among them),
# read from Docker Hub on 2027-01-01 for python:3.11-slim.
FROM python:3.11-slim@sha256:460ebf263e489b10d56154d7e3f4380623a3dbbb28c1c71d49a0a9766864801d

ENV PYTHONDONTWRITEBYTECODE=1 PIP_ROOT_USER_ACTION=ignore

COPY requirements.txt pytest.ini run_tests.py /sandbox/

# --require-hashes: exactly these files or none.
# No setuid program is left. Nobody in here has to become somebody else.
# The folders are places to mount something; the container itself is read-only.
RUN pip install --require-hashes --only-binary=:all: --no-deps --no-cache-dir \
        --disable-pip-version-check --requirement /sandbox/requirements.txt \
    && groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin sandbox \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && mkdir /in /src /tests /wheels /work

USER 10001:10001
WORKDIR /work

# Never used: both steps bring their own command.
CMD ["python", "--version"]
