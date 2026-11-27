"""Parse Cloudflare tunnel API responses for cloudflared-drift-check.sh.

  pages <file>            print how many pages a `GET /accounts/<id>/cfd_tunnel` listing has (result_info.total_pages
                          when present, else ceil(total_count / per_page), else 1)
  tunnels <file> ...      print one tab-separated row per tunnel: name, status, id
  conns <file>            judge one `GET .../cfd_tunnel/<id>/connections` response and print one row:
                          connectors, version, active

`connectors` counts the clients (connectors) in the response; `version` is the `version` (else the first
`client_version`) of the newest client, ordered by `run_at` (else by the newest connection `opened_at`), "-" when
there is none; `active` counts that client's `conns` that are not pending a reconnect. Exit 1 on any failed or
malformed response, an unparsable timestamp that decides the ordering, or an incomplete listing, so the caller fails closed.
"""

from __future__ import annotations

import json
import math
import re
import sys
from datetime import datetime, timezone

VERSION = re.compile(r"^[0-9]+(\.[0-9]+)*$")
FRACTION = re.compile(r"\.(\d+)")


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as handle:
        page = json.load(handle)
    if not isinstance(page, dict) or page.get("success") is not True or not isinstance(page.get("result"), list):
        raise ValueError(f"{path}: not a successful listing")
    return page


def stamp(raw: object) -> datetime:
    """Parse an ISO timestamp, normalising the fraction to 6 digits (older Pythons accept only 3 or 6)."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("missing timestamp")
    text = FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text.replace("Z", "+00:00"), count=1)
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def clean(text: object) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()


def count_pages(page: dict) -> int:
    info = page.get("result_info") or {}
    total = info.get("total_pages")
    if isinstance(total, int) and total > 0:
        return total
    count, per_page = info.get("total_count"), info.get("per_page")
    if isinstance(count, int) and isinstance(per_page, int) and per_page > 0:
        return max(1, math.ceil(count / per_page))
    return 1


def newest_client(clients: list[dict]) -> dict:
    def key(client: dict) -> datetime:
        if client.get("run_at"):
            return stamp(client["run_at"])
        opened = [stamp(c.get("opened_at")) for c in client.get("conns") or [] if isinstance(c, dict)]
        if not opened:
            raise ValueError("a connector has neither run_at nor connection opened_at")
        return max(opened)

    return max(clients, key=key) if len(clients) > 1 else clients[0]


def judge(page: dict) -> str:
    info = page.get("result_info") or {}
    total = info.get("total_count")
    if isinstance(total, int) and total > len(page["result"]):
        raise ValueError("incomplete connections listing")
    clients = [c for c in page["result"] if isinstance(c, dict)]
    if not clients:
        return "\t".join(["0", "-", "0"])
    newest = newest_client(clients)
    conns = [c for c in newest.get("conns") or [] if isinstance(c, dict)]
    raw = str(newest.get("version") or (conns[0].get("client_version") if conns else "") or "")
    version = raw if VERSION.match(raw) else "bad"
    active = sum(1 for c in conns if c.get("is_pending_reconnect") is not True)
    return "\t".join([str(len(clients)), version, str(active)])


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in ("pages", "tunnels", "conns"):
        print("usage: cloudflared_drift_tunnels.py pages <file> | tunnels <file>... | conns <file>", file=sys.stderr)
        return 2
    try:
        if argv[1] == "pages":
            print(count_pages(load(argv[2])))
        elif argv[1] == "conns":
            print(judge(load(argv[2])))
        else:
            for path in argv[2:]:
                for tunnel in load(path)["result"]:
                    print("\t".join([clean(tunnel.get("name", "")), clean(tunnel.get("status", "unknown")), clean(tunnel.get("id", ""))]))
    except (OSError, ValueError, TypeError, KeyError) as err:
        print(f"cloudflared_drift_tunnels: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
