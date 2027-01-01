"""Where generated tests run: code of a stranger, on a machine of ours.

    source.py         the selected files, in a folder of their own
    requirements.py   which packages may be downloaded
    specs.py          how the two containers are started, every flag of it
    engine.py         what is asked of Docker, and docker_engine.py, which asks it
    runner.py         create, start, wait, read, and always remove
    junit.py          the report of pytest
    execute.py        all of it in order, one repair, and the verdict

Two containers, because no container may have both: the code of the repository and a way
to the network. The first one has a list of packages and a proxy. It runs pip, and with
``--only-binary=:all:`` no package can run anything there. The second one has the code,
the tests and the packages, and no network at all.

**What this does NOT protect against**

- *A hole in the kernel, under runc.* On a developer machine the runtime is runc: the
  code talks to the same kernel as everything else in Docker (on Windows the one of the
  virtual machine of Docker Desktop, where other services run too). Seccomp, no
  capabilities and a user without rights make it hard, not impossible. In production it
  is gVisor (``runsc``), which answers most calls itself. So locally only repositories
  whose code we know. There is no setting that allows runc in production.
- *A hole in gVisor, in Docker, or in the processor* (side channels). Nothing in here
  would notice.
- *A lie about the result.* The code under test runs in the same process as pytest. It
  can write a report in which everything passes, or fails. ``kept`` and
  ``regression_candidate`` are claims of that code, good enough for a suggestion to a
  person and for nothing that happens by itself.
- *A test that learned the mistake.* The one repair may make a test fit to what the code
  does, and not to what it should do. Then it is ``kept``.
- *The worker itself.* Whoever may talk to Docker is root on the machine. That is this
  process, so it never runs code of a repository, and it parses what comes back as if it
  came from an enemy.
- *Secrets in the code of the repository.* Files that are called like one are left out.
  A password in the middle of a normal file goes into the container. It cannot leave it
  but for the report, and what is taken from that goes through ``redact``.
- *A bad package on PyPI.* It runs in the second container, with the same limits as the
  code. It can spoil the result.
- *DNS as a way out of the first container*, with a Docker older than 25.0.5 or 26.0:
  its name server also answered internal networks. No code of a stranger runs in there.
- *Leftovers after a crash.* If the worker is killed, the folder with the files of the
  repository stays on this machine, and so do the container and its log, until the
  worker has started again and its sweep finds them old enough. If it never starts
  again, somebody has to remove them by hand (``codesage_sandbox_...``).
- *Use of the machine up to the limits.* One processor for a minute for each test, and
  again for its repair. How many runs there are is decided by the quota.
"""
