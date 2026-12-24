"""`memory-mcp asoode ...` - point this machine at an asoode and store the PAT.

  memory-mcp asoode status [slug]          what is configured; with a slug, its sync state
  memory-mcp asoode set-pat [--stdin]      store the token (prompted, not echoed)
  memory-mcp asoode clear-pat              forget it
  memory-mcp asoode set-url --api URL ...  on-premise overrides
  memory-mcp asoode reset-url              back to the hosted defaults
  memory-mcp asoode check                  prove the PAT reaches the server
  memory-mcp asoode link <slug>            create/find the project + board
  memory-mcp asoode push <slug>            mirror local tasks onto that board
  memory-mcp asoode boards                 list boards you can attach to
  memory-mcp asoode attach <slug> --ref R  link an EXISTING board
  memory-mcp asoode import <slug>          pull board tasks into the local list
  memory-mcp asoode bulk-sync <slug>       one bulk import of a board (dry run; --apply)
  memory-mcp asoode open [slug]            open the board, already signed in
  memory-mcp asoode pause <slug>           stop board sync; local changes queue up
  memory-mcp asoode resume <slug>          restart it and send the queue in one go

The token is read from a no-echo prompt, or from stdin with --stdin. It is
deliberately NOT a command-line argument: argv lands in shell history and is
visible to every other process in `ps`.
"""

import argparse
import sys

from memory_mcp.asoode import (
    AsoodeConfigError,
    redacted,
    signin_url,
    clear_pat,
    get_endpoints,
    reset_endpoints,
    set_endpoints,
    set_pat,
    status,
)

from memory_mcp.asoode_client import AsoodeError
from memory_mcp.exceptions import MemoryMCPError

# All user-facing - misconfiguration, or a refused request such as a bad
# --match-path - not bugs: print the message, not a traceback.
_CLI_ERRORS = (AsoodeConfigError, AsoodeError, MemoryMCPError)

USAGE = (
    "Usage: memory-mcp asoode "
    "[status|set-pat|clear-pat|set-url|reset-url|check|link|attach|boards|push|import"
    "|bulk-sync|open|pause|resume]"
)


def _route(path: str, method: str, payload: dict | None, local, label: str):
    """Ask the daemon to do it; do it here only if no daemon is running.

    The daemon holds the DuckDB write lock for every project it has opened, so
    doing this in-process fails - and fails LATE, after the remote calls have
    already happened. Routing through the owner of the lock is both the fix and
    the faster path.
    """
    from memory_mcp import daemon_client

    try:
        result, via_daemon = daemon_client.run(path, method, payload, local)
    except daemon_client.DaemonError as e:
        # The daemon refused on the merits (a bad date, an unlinked project):
        # its message is the answer, a traceback is not.
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from e
    except Exception as e:  # noqa: BLE001 - translated below or re-raised
        hint = daemon_client.lock_message(e)
        if hint is None:
            raise
        print(f"Cannot {label}: {hint}", file=sys.stderr)
        raise SystemExit(1) from e
    if via_daemon:
        print("(done by the running daemon, which owns the database)",
              file=sys.stderr)
    return result


def _print_status() -> None:
    st = status()
    ep = st["endpoints"]
    kind = "hosted defaults" if ep["is_default"] else "on-premise / overridden"
    print(f"asoode endpoints ({kind}):")
    for field in ("app_url", "api_url", "socket_url"):
        source = ep["sources"][field]
        suffix = "" if source == "default" else f"   [{source}]"
        print(f"  {field:<11} {ep[field]}{suffix}")
    if st["pat_configured"]:
        fp = st["pat"]
        print(
            f"\nPAT: stored for {ep['api_url']} "
            f"({fp['prefix']}…{fp['last4']}, {fp['length']} chars)"
        )
        print("     Shared by every project on this machine.")
    else:
        print("\nPAT: not set")
    for warning in st["warnings"]:
        print(f"\n! {warning}")


def _print_sync(state: dict) -> None:
    """One project's sync state, as `status <slug>`, `pause` and `resume` show it."""
    slug = state["slug"]
    if state["paused"]:
        since = (state.get("since") or "")[:10] or "an unknown date"
        until = state.get("until") or "no end date"
        print(f"{slug}: sync PAUSED since {since}, until {until}.")
        if state.get("reason"):
            print(f"  reason: {state['reason']}")
        if state.get("note"):
            print(f"  note: {state['note']}")
        if state.get("overdue"):
            print(f"  The planned end has arrived. Resume with "
                  f"`memory-mcp asoode resume {slug}` when you are ready.")
    else:
        print(f"{slug}: sync is running." if state["linked"]
              else f"{slug}: not linked to a board.")
    print(f"  {state['queued_ops']} change(s) queued for the board.")
    drain = state.get("drain")
    if not drain:
        return
    progress = "still sending" if drain["state"] == "running" else "finished"
    print(
        f"  last resume: {progress} - {drain['flushed']} sent, {drain['failed']} failed, "
        f"{drain['remaining']} remaining."
    )
    if drain.get("imported"):
        print(f"  {drain['imported']} task(s) came in from the board.")
    if drain.get("stopped_by_pause"):
        print("  It stopped because sync was paused again.")
    if drain.get("error"):
        print(f"  error: {drain['error']}", file=sys.stderr)


def _sync_local(action: str, slug: str, **kwargs):
    """The no-daemon path. Resume drains to the end here: this process exits
    when the command does, so a background thread would be cut off."""
    def _local():
        from memory_mcp.container import container

        service = container.sync_pause_service
        if action == "pause":
            return service.pause(slug, **kwargs)
        if action == "resume":
            return service.resume(slug, wait_seconds=None)
        return service.status(slug)
    return _local


#: An applied bulk sync waits for asoode's import job, which can take minutes.
BULK_SYNC_TIMEOUT_SECONDS = 900.0


def _bulk_sync_via_daemon(ns) -> dict:
    """Ask the daemon: the sync writes the project's database, which it holds.

    There is no in-process fallback. Run here it would open the project's
    database itself, and a daemon started meanwhile would be refused the lock.
    """
    from memory_mcp import daemon_client

    payload = {"link_id": ns.link_id, "task_ids": ns.task_ids, "apply": ns.apply}
    try:
        return daemon_client.call(
            f"/api/projects/{ns.slug}/asoode/bulk-sync", "POST", payload,
            timeout=BULK_SYNC_TIMEOUT_SECONDS,
        )
    except daemon_client.DaemonUnavailable as e:
        # Also what a timeout looks like, so an applied import may still be
        # running in the daemon: say so rather than inviting a blind retry.
        print(f"The memory-mcp daemon did not answer ({e}). If it is not running, "
              "start it and try again; if it is, an applied import may still be "
              "finishing - run the dry run to see where the board stands.",
              file=sys.stderr)
        raise SystemExit(1) from e
    except daemon_client.DaemonError as e:
        print(f"Error: {e}", file=sys.stderr)
        raise SystemExit(1) from e


def _print_bulk_sync(result: dict) -> None:
    applied = result.get("applied")
    print(f"{result.get('board')} ({result.get('work_package_id')}): "
          f"{'IMPORTED' if applied else 'dry run'}")
    counts = result.get("bundle_counts") or {}
    print("  bundle: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    print(f"  asoode: valid={result.get('valid')} adopted={result.get('adopted_refs')} "
          f"existing={result.get('existing_refs')}")
    changes = result.get("card_changes") or {}
    if changes:
        print("  card changes: " + ", ".join(f"{k} {v}" for k, v in sorted(changes.items())))
    skipped = {k: v for k, v in (result.get("skipped") or {}).items() if v}
    if skipped:
        print("  left out: " + ", ".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    for issue in result.get("errors") or ():
        print(f"  ERROR {issue.get('code')} {issue.get('path')}: {issue.get('message')}",
              file=sys.stderr)
    for issue in result.get("warnings") or ():
        print(f"  warning {issue.get('code')} {issue.get('path')}: {issue.get('message')}")
    if result.get("stamped"):
        print("  recorded: " + ", ".join(f"{k} {v}" for k, v in result["stamped"].items()))
    if result.get("reason"):
        print(f"  {result['reason']}", file=sys.stderr)
    if result.get("errors") or (result.get("reason") and not applied):
        raise SystemExit(1)


def _read_token(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.read().strip()
    import getpass

    return getpass.getpass("asoode PAT (input hidden): ").strip()


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "status"
    rest = argv[1:]

    if cmd in ("-h", "--help", "help"):
        print(USAGE)
        return

    try:
        if cmd == "status":
            p = argparse.ArgumentParser(prog="memory-mcp asoode status")
            p.add_argument("slug", nargs="?", default=None,
                           help="also show this project's sync state")
            ns = p.parse_args(rest)
            _print_status()
            if ns.slug:
                print()
                _print_sync(_route(
                    f"/api/projects/{ns.slug}/asoode/sync", "GET", None,
                    _sync_local("status", ns.slug), "read the sync state",
                ))

        elif cmd == "pause":
            p = argparse.ArgumentParser(prog="memory-mcp asoode pause")
            p.add_argument("slug")
            p.add_argument("--until", default=None, metavar="YYYY-MM-DD",
                           help="when you plan to resume; a reminder, never automatic")
            p.add_argument("--reason", default=None, help="a short note shown with the status")
            ns = p.parse_args(rest)
            _print_sync(_route(
                f"/api/projects/{ns.slug}/asoode/pause", "POST",
                {"until": ns.until, "reason": ns.reason},
                _sync_local("pause", ns.slug, until=ns.until, reason=ns.reason),
                "pause sync",
            ))

        elif cmd == "resume":
            p = argparse.ArgumentParser(prog="memory-mcp asoode resume")
            p.add_argument("slug")
            ns = p.parse_args(rest)
            result = _route(
                f"/api/projects/{ns.slug}/asoode/resume", "POST", {},
                _sync_local("resume", ns.slug), "resume sync",
            )
            if not result.get("was_paused"):
                print(f"{ns.slug} was not paused; sending whatever is queued.")
            _print_sync(result)
            drain = result.get("drain") or {}
            if drain.get("state") == "running":
                print(f"  The rest is being sent in the background. "
                      f"`memory-mcp asoode status {ns.slug}` shows how it is going.")

        elif cmd == "set-pat":
            p = argparse.ArgumentParser(prog="memory-mcp asoode set-pat")
            p.add_argument(
                "--stdin", action="store_true",
                help="read the token from stdin instead of prompting",
            )
            p.add_argument(
                "--api-url", default=None,
                help="store it for this API base instead of the configured one",
            )
            ns = p.parse_args(rest)
            token = _read_token(ns.stdin)
            if not token:
                print("No token given; nothing stored.", file=sys.stderr)
                sys.exit(1)
            result = set_pat(token, ns.api_url)
            fp = result["fingerprint"]
            print(
                f"Stored PAT {fp['prefix']}…{fp['last4']} for {result['api_url']}.\n"
                "Every project on this machine now uses it - no per-project setup."
            )

        elif cmd == "clear-pat":
            p = argparse.ArgumentParser(prog="memory-mcp asoode clear-pat")
            p.add_argument("--api-url", default=None)
            ns = p.parse_args(rest)
            result = clear_pat(ns.api_url)
            print(f"Cleared the stored PAT for {result['api_url']}.")

        elif cmd == "set-url":
            p = argparse.ArgumentParser(prog="memory-mcp asoode set-url")
            p.add_argument("--api", default=None, metavar="URL")
            p.add_argument("--app", default=None, metavar="URL")
            p.add_argument("--socket", default=None, metavar="URL")
            p.add_argument(
                "--no-derive", action="store_true",
                help="do not infer app/socket from an api.<host> URL",
            )
            ns = p.parse_args(rest)
            before = get_endpoints().api_url
            set_endpoints(
                api_url=ns.api, app_url=ns.app, socket_url=ns.socket,
                derive=not ns.no_derive,
            )
            _print_status()
            after = get_endpoints().api_url
            if after != before:
                print(
                    f"\nNote: the API base changed ({before} -> {after}). The PAT is "
                    "stored per server, so set one for the new base with "
                    "`memory-mcp asoode set-pat`."
                )

        elif cmd == "reset-url":
            reset_endpoints()
            _print_status()

        elif cmd == "check":
            from memory_mcp.asoode_client import AsoodeClient

            client = AsoodeClient.from_settings()
            projects = client.list_projects()
            print(
                f"Reached {client.base_url} and the PAT was accepted. "
                f"{len(projects)} project(s) visible:"
            )
            for project in projects:
                print(f"  {project.get('id')}  {project.get('title')}")

        elif cmd == "link":
            p = argparse.ArgumentParser(prog="memory-mcp asoode link")
            p.add_argument("slug")
            p.add_argument("--project-title", default=None)
            p.add_argument("--board-title", default=None)
            p.add_argument(
                "--asoode-project-id", default=None,
                help="put the board in this existing asoode project",
            )
            ns = p.parse_args(rest)

            def _local():
                from memory_mcp.container import container

                return container.task_bridge.bootstrap(
                    ns.slug, project_title=ns.project_title,
                    board_title=ns.board_title,
                    reuse_project_id=ns.asoode_project_id,
                )

            result = _route(
                f"/api/projects/{ns.slug}/asoode/link", "POST",
                {"project_title": ns.project_title, "board_title": ns.board_title,
                 "asoode_project_id": ns.asoode_project_id},
                _local, "create the board",
            )
            print(f"project      {result['project']['id']}  {result['project']['title']}")
            print(f"work package {result['work_package']['id']}  {result['work_package']['title']}")
            print("lists        " + ", ".join(item["title"] for item in result["lists"]))
            print(f"open it at   {result['url']}")

        elif cmd == "push":
            p = argparse.ArgumentParser(prog="memory-mcp asoode push")
            p.add_argument("slug")
            p.add_argument(
                "--skip-done", action="store_true",
                help="leave finished tasks out of the mirror",
            )
            ns = p.parse_args(rest)

            def _local():
                from memory_mcp.container import container

                return container.task_bridge.push(
                    ns.slug, include_done=not ns.skip_done,
                )

            result = _route(
                f"/api/projects/{ns.slug}/asoode/push", "POST",
                {"include_done": not ns.skip_done}, _local, "push",
            )
            counts = result["counts"]
            print(
                f"{counts['pushed']} task(s) mirrored, {counts['failed']} failed "
                f"(of {counts['considered']} considered)."
            )
            for failure in result["failed"]:
                print(f"  FAILED {failure['title']}: {failure['error']}", file=sys.stderr)

        elif cmd == "boards":
            p = argparse.ArgumentParser(prog="memory-mcp asoode boards")
            p.add_argument("--project-id", default=None)
            ns = p.parse_args(rest)
            from memory_mcp.container import container

            boards = container.task_bridge.boards(ns.project_id)
            print(f"{len(boards)} board(s):")
            for b in boards:
                ref = b["external_ref"] or "-"
                print(f"  {b['id']}  {ref:<32} {b['title'][:36]:<36} ({b['project_title']})")

        elif cmd == "attach":
            p = argparse.ArgumentParser(prog="memory-mcp asoode attach")
            p.add_argument("slug")
            group = p.add_mutually_exclusive_group(required=True)
            group.add_argument("--ref", help="the board's externalRef")
            group.add_argument("--wp-id", dest="wp_id", help="the work package id")
            p.add_argument("--label", default=None, help="name a task can route by")
            default_flag = p.add_mutually_exclusive_group()
            default_flag.add_argument(
                "--default", dest="is_default", action="store_const", const=True,
                help="make it the default target, demoting the current default",
            )
            default_flag.add_argument(
                "--not-default", dest="is_default", action="store_const", const=False,
                help="attach without making it the default target",
            )
            p.add_argument(
                "--match-path", dest="match_paths", action="append", default=None,
                metavar="PREFIX",
                help="a repo subtree this board owns, e.g. apps/api (repeatable); "
                     "tasks created with a path under it land on this board",
            )
            ns = p.parse_args(rest)
            # Neither flag: the board is the default only if the project has none
            # yet. Attaching a second board no longer takes the default silently.

            def _local():
                from memory_mcp.container import container

                return container.task_bridge.attach(
                    ns.slug, external_ref=ns.ref, work_package_id=ns.wp_id,
                    label=ns.label, is_default=ns.is_default,
                    match_paths=ns.match_paths,
                )

            result = _route(
                f"/api/projects/{ns.slug}/asoode/link", "POST",
                {"attach": True, "external_ref": ns.ref, "work_package_id": ns.wp_id,
                 "label": ns.label, "is_default": ns.is_default,
                 "match_paths": ns.match_paths},
                _local, "attach the board",
            )
            wp = result["work_package"]
            print(f"attached {ns.slug} -> {wp['title']!r} ({wp['id']})")
            print(f"  externalRef {wp['external_ref']}  default={result['link']['is_default']}")
            if result["link"].get("match_paths"):
                print(f"  match paths: {', '.join(result['link']['match_paths'])}")
            print(f"  lists: {', '.join(i['title'] for i in result['lists'])}")

        elif cmd == "import":
            p = argparse.ArgumentParser(prog="memory-mcp asoode import")
            p.add_argument("slug")
            ns = p.parse_args(rest)

            def _local():
                from memory_mcp.container import container

                return container.task_bridge.import_all(ns.slug)

            result = _route(
                f"/api/projects/{ns.slug}/asoode/import", "POST", {},
                _local, "import",
            )
            c = result["counts"]
            print(f"{c['created']} created, {c['updated']} updated across {c['boards']} board(s).")
            for b in result["boards"]:
                if b["counts"]["created"] or b["counts"]["updated"]:
                    print(f"  {b['board']}: +{b['counts']['created']} ~{b['counts']['updated']}")
            for f in result["failed"]:
                print(f"  FAILED {f['board']}: {f['error']}", file=sys.stderr)

        elif cmd == "bulk-sync":
            p = argparse.ArgumentParser(prog="memory-mcp asoode bulk-sync")
            p.add_argument("slug")
            p.add_argument("--link", dest="link_id", type=int, default=None,
                           help="the linked board's id (default: the default board)")
            p.add_argument("--task", dest="task_ids", action="append", default=None,
                           metavar="TASK_ID", help="only this task (repeatable)")
            p.add_argument("--apply", action="store_true",
                           help="import for real; without it asoode only validates")
            ns = p.parse_args(rest)
            _print_bulk_sync(_bulk_sync_via_daemon(ns))

        elif cmd == "open":
            p = argparse.ArgumentParser(prog="memory-mcp asoode open")
            p.add_argument(
                "slug", nargs="?", default=None,
                help="open this project's bound board (default: the app itself)",
            )
            p.add_argument(
                "--path", default=None,
                help="an app-relative path to land on, e.g. /projects/<id>",
            )
            p.add_argument(
                "--print", dest="print_only", action="store_true",
                help="print the link instead of opening it. It CONTAINS THE TOKEN - "
                     "pipe it to a browser, never into a log or a chat",
            )
            ns = p.parse_args(rest)

            return_path = ns.path
            if return_path is None and ns.slug:
                from memory_mcp.db.registry import get_default_project_link

                link = get_default_project_link(ns.slug)
                if link is None:
                    print(
                        f"'{ns.slug}' is not linked to an asoode board - run "
                        f"`memory-mcp asoode link {ns.slug}` first.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
                return_path = f"/projects/{link['remote_project_id']}"

            url = signin_url(return_path or "")
            if ns.print_only:
                print(url)
            else:
                import subprocess

                opener = {"darwin": "open", "win32": "start"}.get(sys.platform, "xdg-open")
                subprocess.run([opener, url], check=False)
                # Redacted on purpose: the real link carries the PAT.
                print(f"Opened {redacted(url)}")

        else:
            print(f"Unknown asoode command: {cmd}\n{USAGE}", file=sys.stderr)
            sys.exit(1)

    except _CLI_ERRORS as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
