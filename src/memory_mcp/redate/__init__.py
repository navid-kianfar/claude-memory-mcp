"""redate - rewrite only the timestamps of local commits.

Vendored from the standalone ``redate`` project at upstream commit ``52dae01``
(``~/projects/redate``). The modules are copied unchanged apart from this
docstring, so a later sync is a plain diff against that commit:

* ``schedule`` - pure scheduling on the business time line
* ``git`` - subprocess plumbing
* ``selection`` - which unpushed commits a request names
* ``engine`` - plan, apply, verify and undo; every entry point takes the repo
  path explicitly
* ``journal`` - the crash-safe undo stack under ``.git/redate/``
* ``forget`` - drop the backups and journals after the push
* ``cli`` - upstream's argparse front end, kept so ``python -m
  memory_mcp.redate`` behaves exactly like the ``redate`` command and the
  upstream CLI tests still prove that. It uses ``os.getcwd()`` as the repo, so
  nothing inside the daemon may call ``cli.main``. The MCP tool goes through
  ``memory_mcp.services.redate_service``, which calls the engine with the
  project's folder and reuses ``cli._request_from_args`` and ``cli._payload``
  so its parsing and its JSON stay identical to the command's.

No console script is registered for it.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
