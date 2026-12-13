from __future__ import annotations

import json
import sys


def main() -> None:
    raw = sys.stdin.read().strip()
    payload = json.loads(raw) if raw else {"arguments": {}}
    arguments = payload.get("arguments", {})
    name = str(arguments.get("name", "unknown"))
    print(json.dumps({"ok": True, "content": f"hello {name}", "metadata": {"kind": "custom"}}))


if __name__ == "__main__":
    main()
