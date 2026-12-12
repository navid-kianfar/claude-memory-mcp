"""`memory-mcp kalagh ...` - Kalagh messaging integrations and their API keys.

  memory-mcp kalagh add <name> --url <base> [--label TEXT] [--stdin]
  memory-mcp kalagh list
  memory-mcp kalagh remove <name>
  memory-mcp kalagh test <name>
  memory-mcp kalagh aliases [query]
  memory-mcp kalagh forget <alias> [--platform whatsapp|telegram]

The API key is read from a no-echo prompt, or from stdin with --stdin. There is
deliberately no option that takes it: argv lands in shell history and is
visible to every other process in `ps`.

These commands write the SQLite registry directly, like `asoode set-pat`. The
daemon-first rule for CLI writes exists for the per-project DuckDB files, whose
single-writer lock the daemon holds; SQLite serialises writers across
processes, and routing through the daemon would put the key in an HTTP body.
"""

import argparse
import getpass
import sys

from memory_mcp.providers import kalagh, kalagh_messaging

USAGE = "Usage: memory-mcp kalagh [add|list|remove|test|aliases|forget]"


def _read_key(name: str, from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.read().strip()
    return getpass.getpass(f"Kalagh API_KEY for {name} (input hidden): ").strip()


def _parser(command: str) -> argparse.ArgumentParser:
    # allow_abbrev=False: no prefix of a future option may be mistaken for one.
    parser = argparse.ArgumentParser(prog=f"memory-mcp kalagh {command}", allow_abbrev=False)
    parser.add_argument("name", help="the integration's name, e.g. whatsapp-prod")
    return parser


def _add(rest: list[str]) -> None:
    parser = _parser("add")
    parser.add_argument("--url", required=True, help="the deployment's base URL, e.g. https://kalagh.example.com")
    parser.add_argument("--label", default="", help="a description shown in listings")
    parser.add_argument("--stdin", action="store_true", help="read the API key from stdin instead of prompting")
    options = parser.parse_args(rest)
    # Validate the name and URL before asking for the key, so a typo does not
    # cost the user a paste.
    kalagh.validate_name(options.name)
    kalagh.normalize_base_url(options.url)
    key = _read_key(options.name, options.stdin)
    view = kalagh.add_integration(options.name, options.url, key, options.label)
    print(f"Stored Kalagh integration {view['name']} -> {view['base_url']} (key {view['key']}).")


def _list() -> None:
    integrations = kalagh.list_integrations()
    if not integrations:
        print("No Kalagh integrations. Add one with `memory-mcp kalagh add <name> --url <base>`.")
        return
    print(f"{len(integrations)} Kalagh integration(s):")
    for integration in integrations:
        label = f"  {integration.label}" if integration.label else ""
        shown = kalagh.stored_key_label(integration.name) or "no key"
        print(f"  {integration.name:<20} {integration.base_url}  [{shown}]{label}")


def _remove(rest: list[str]) -> None:
    options = _parser("remove").parse_args(rest)
    existed = kalagh.remove_integration(options.name)
    if existed:
        print(f"Removed {options.name} and its API key.")
    else:
        print(f"No integration named {options.name}; any stored key for it was cleared.")


def _outcome(result: dict) -> str:
    if "error" in result:
        return f"FAILED ({result.get('code')}): {result['error']}"
    return f"ok {result.get('data', '')}".rstrip()


def _test(rest: list[str]) -> None:
    options = _parser("test").parse_args(rest)
    report = kalagh.check(options.name)
    auth = report["auth"]
    auth_line = (
        f"ok, {auth.get('channels_total')} channel(s)" if auth.get("ok")
        else f"FAILED ({auth.get('code')}): {auth.get('error')}"
    )
    print(f"{report['name']}  {report['base_url']}  key {report['key'] or 'none'}")
    print(f"  health  {_outcome(report['health'])}")
    print(f"  info    {_outcome(report['info'])}")
    print(f"  auth    {auth_line}")
    if not auth.get("ok"):
        sys.exit(1)


def _aliases(rest: list[str]) -> None:
    query = " ".join(rest).strip() or None
    listing = kalagh_messaging.aliases(query)
    if not listing["aliases"]:
        print("No remembered Kalagh names.")
        return
    print(f"{listing['count']} remembered name(s):")
    for row in listing["aliases"]:
        target = f"chat {row['chat_id']}" if row["chat_id"] else f"contact {row['contact_id']}"
        print(
            f"  {row['alias']:<24} {row['platform']:<9} -> {row['name']} ({row['kind']}, "
            f"{target}, {row['integration']}) [{row['source']}]"
        )


def _forget(rest: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="memory-mcp kalagh forget", allow_abbrev=False)
    parser.add_argument("alias", nargs="+", help="the remembered name, e.g. Sircon")
    parser.add_argument("--platform", default=None, help="whatsapp or telegram; all when omitted")
    options = parser.parse_args(rest)
    alias = " ".join(options.alias)
    removed = kalagh_messaging.forget_alias(alias, options.platform)
    print(f"Forgot {removed} remembered name(s) for {alias!r}.")


def main(argv: list[str]) -> None:
    command = argv[0] if argv else "list"
    rest = argv[1:]
    try:
        match command:
            case "add":
                _add(rest)
            case "list":
                _list()
            case "remove":
                _remove(rest)
            case "test":
                _test(rest)
            case "aliases":
                _aliases(rest)
            case "forget":
                _forget(rest)
            case "-h" | "--help" | "help":
                print(USAGE)
            case _:
                print(f"Unknown kalagh command: {command}\n{USAGE}", file=sys.stderr)
                sys.exit(2)
    except kalagh.KalaghError as exc:
        print(f"Error ({exc.code}): {exc.message}", file=sys.stderr)
        sys.exit(1)
