"""Regenerate the Kalagh method catalogue shipped in the package.

    uv run python scripts/gen_kalagh_methods.py \
        ~/projects/achasoft.kalagh/contracts/openapi/provider-api.json

The catalogue is the allowlist `kalagh_call` enforces, so it is generated from
Kalagh's committed OpenAPI document rather than read from that repo at run time.
tests/test_kalagh.py compares the shipped copy with a fresh build when the
document is present on the machine.
"""

import json
import sys
from pathlib import Path

from memory_mcp.providers.kalagh import CATALOGUE_RESOURCE, build_catalogue

OUTPUT = Path(__file__).resolve().parent.parent / "src" / "memory_mcp" / "providers" / CATALOGUE_RESOURCE


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    spec_path = Path(argv[0]).expanduser()
    spec = json.loads(spec_path.read_text())
    catalogue = build_catalogue(spec)
    document = {
        "source": "contracts/openapi/provider-api.json",
        "api_version": spec.get("info", {}).get("version", ""),
        **catalogue,
    }
    text = json.dumps(document, indent=1, ensure_ascii=False)
    OUTPUT.write_text(text + "\n")
    print(f"wrote {len(catalogue['methods'])} methods to {OUTPUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
