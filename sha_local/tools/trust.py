# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Security: where sha's cards go (a site, a person, Google search, Drive…), how often each asked, and
the trust the person chose for it from a list: a site "always ask", "read" (open it), "write" (also type on it,
privately: forms, searches) or "post" (also post publicly there); a person "always ask" or "message"
(chats and emails to them); anything else "always ask" or "allow".

An action may go to several places (an email to two people, an invite to guests): it skips its card only when
every one is trusted enough. Trust is set only by the person, from the app's Security pane (e2e/channel.py) or by
approving a message card with its switch on (guard.trust_people): no tool, argument or message from the model
reaches `set_level`. Kept encrypted in the account's own folder.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from ..accounts import Account
from ..policy import chats
from ..policy.chats import user_driven
from ..policy.gate import Action, chat_key, site_key

FILE = "security.json"
MAX_DESTS = 500
MAX_DEST = 400
ASK = "ask"

# The trust a destination can have, lowest first: each covers the ones before it.
LEVELS = {"site": (ASK, "read", "write", "post"), "chat": (ASK, "message"), "email": (ASK, "message")}
OTHER = (ASK, "allow")

# Actions that aren't to a site or a person, as the person reads them
NAMES = {
    "search": "Google search",
    "calendar": "Calendar: add and change events",
    "calendar_change": "Calendar: add and change events",
    "calendar_delete": "Calendar: delete events",
    "drive_create": "Drive: new files and folders",
    "drive_edit": "Drive: change what's in a file",
    "drive_change": "Drive: rename and move",
    "drive_trash": "Drive: move to the trash",
}
SAME = {"calendar_change": "calendar"}  # one destination for both
EACH_TIME = ("task", "drive_share")  # a card every time: no trust level, no "always"


def levels_of(dest: str) -> tuple[str, ...]:
    return LEVELS.get(dest.split(":", 1)[0], OTHER)


def dests(action: Action) -> list[tuple[str, str]]:
    """Where an action goes, each with the trust it needs: [("site:waitrose.com", "write")]. [] when it can't be
    trusted at all (typing on a chat site, a message whose chat the page didn't name)."""
    if action.kind == "send" and action.what == "post" and action.site:  # a public post: the site's highest level
        return [(f"site:{site_key(action)}", "post")]
    if action.kind == "send" and action.site:  # a message typed on a site
        who = action.chat
        if not who and chats.anyone(action.site):
            who = chats.ANYONE
        return [(f"chat:{chat_key(action)}:{who}", "message")] if who else []
    if user_driven(action.kind, action.site, action.what):
        return []
    if action.kind == "open" and action.site:  # an address nothing showed carries what sha wrote: a private write
        return [(f"site:{site_key(action)}", "write" if action.what == "address" else "read")]
    if action.kind in ("type", "other") and action.site:
        return [(f"site:{site_key(action)}", "write")]
    if action.kind == "search":
        return [("search", "allow")]
    if action.kind != "send" or action.what in EACH_TIME:
        return []
    people = [(f"email:{a.lower()}", "message") for a in action.to or ()]
    if action.what in ("email", "draft"):
        return people
    if action.what.startswith("email_"):  # archive, star, spam…: one each
        return [(action.what, "allow")]
    return [(SAME.get(action.what, action.what), "allow"), *people]  # an invite also writes to its guests


def _data(account: Account) -> dict:
    path = account.dir / FILE
    data = account.vault.read_json(path, None) if path.exists() else None
    return data if isinstance(data, dict) else {}


def _load(account: Account) -> dict:
    found = _data(account).get("dests")
    return {k: v for k, v in (found or {}).items() if isinstance(k, str) and isinstance(v, dict)}


# Told of every change (a card counted, a trust set, a link): the channel sends the list to the person's devices,
# so an open Security pane is always current.
WATCHERS: list[Callable[[Account], None]] = []

SWITCHES = ("open_any", "message_on_approval", "schedule_without_card")


def switches(account: Account) -> dict[str, bool]:
    data = _data(account)
    return {name: data.get(name) is True for name in SWITCHES}


def _save(account: Account, found: dict, **changed: bool) -> None:
    on = [name for name, value in (switches(account) | changed).items() if value]
    account.vault.write_json(account.dir / FILE, {"dests": found, **dict.fromkeys(on, True)})
    for watcher in WATCHERS:
        watcher(account)


def opens_any(account: Account) -> bool:
    """Security's "Open websites to read without asking" (2026-12-03): no "Open site?" card for a
    site's own home page sha typed (links it read never ask). A path, a query or host labels before the site sha
    wrote still ask: they can carry data."""
    return switches(account)["open_any"]


def set_switch(account: Account, name: str, on: bool) -> None:
    """The person's own choice in Security: never a tool's or the model's."""
    _save(account, _load(account), **{name: bool(on)})


def messaged(account: Account, action: Action) -> list[str]:
    message = action.what == "email" or (bool(action.site) and action.what != "post")
    if action.kind != "send" or not message or not switches(account)["message_on_approval"]:
        return []
    blind = {f"email:{address}" for address in action.blind_copies}
    return [dest for dest, _ in dests(action) if is_person(dest) and dest not in blind]


def is_person(dest: str) -> bool:
    return dest.startswith(("chat:", "email:")) and not dest.endswith(":" + chats.ANYONE)


def _root(found: dict, dest: str) -> str:
    """The person a chat or address was linked to by the person (one level deep: links always point at a root)."""
    to = found.get(dest, {}).get("as")
    return to if isinstance(to, str) and to in found else dest


def level(account: Account, dest: str) -> str:
    found = _load(account)
    return str(found.get(_root(found, dest), {}).get("level", ASK))


def covers(have: str, need: str, dest: str) -> bool:
    order = levels_of(dest)
    return have != ASK and have in order and need in order and order.index(have) >= order.index(need)


def trusted(account: Account, places: list[tuple[str, str]]) -> bool:
    """Every place trusted enough for what the action needs there."""
    found = _load(account)
    have = lambda d: str(found.get(_root(found, d), {}).get("level", ASK))  # noqa: E731
    return bool(places) and all(covers(have(d), need, d) for d, need in places)


def seen(account: Account, places: list[tuple[str, str]]) -> None:
    """A card for these places came up (shown, or skipped because it's trusted): each counted once."""
    found, now = _load(account), int(time.time())
    for dest, _ in dict.fromkeys(places):
        if len(dest) > MAX_DEST:
            continue
        entry = found.get(dest, {})
        if not entry and len(found) >= MAX_DESTS:  # full: the least asked, untrusted, makes room
            linked = {v.get("as") for v in found.values()}
            spare = [k for k, v in found.items() if v.get("level", ASK) == ASK and "as" not in v and k not in linked]
            if not spare:
                continue
            del found[min(spare, key=lambda k: (found[k].get("n", 0), found[k].get("last", 0)))]
        found[dest] = {**entry, "n": int(entry.get("n", 0)) + 1, "last": now}
    _save(account, found)


def set_level(account: Account, dest: str, new: str) -> bool:
    """The person's choice, for the person it's linked to if it is. False for a place no card ever went to, or a
    level it doesn't have."""
    found = _load(account)
    if dest not in found or new not in levels_of(dest):
        return False
    root = _root(found, dest)
    found[root] = {**found[root], "level": new}
    _save(account, found)
    return True


def link(account: Account, dest: str, to: str) -> bool:
    """The person says this chat or address is the same person as another: one row, one
    trust. Both must be people a card went to. What was linked to `dest` follows it. The trust is the lower of the
    two, so linking never trusts more than either did."""
    found = _load(account)
    if dest not in found or to not in found or not is_person(dest) or not is_person(to):
        return False
    root = _root(found, to)
    if _root(found, dest) == root:
        return False
    order = LEVELS["chat"]
    low = min(order.index(level(account, dest)), order.index(level(account, root)))
    for k, v in list(found.items()):
        if k == dest or v.get("as") == dest:
            found[k] = {key: val for key, val in v.items() if key != "level"} | {"as": root}
    found[root] = {**found[root], "level": order[low]}
    _save(account, found)
    return True


def unlink(account: Account, dest: str) -> bool:
    """Undo a link: this chat or address is its own row again, asking, until the person chooses. A row others
    were linked to hands the group to the next one, which keeps the trust."""
    found = _load(account)
    if dest not in found or not is_person(dest):
        return False
    if "as" in found[dest]:
        found[dest] = {k: v for k, v in found[dest].items() if k != "as"} | {"level": ASK}
    else:
        members = [k for k, v in found.items() if v.get("as") == dest]
        if not members:
            return False
        heir = members[0]
        found[heir] = {k: v for k, v in found[heir].items() if k != "as"} | {"level": found[dest].get("level", ASK)}
        for k in members[1:]:
            found[k] = {**found[k], "as": heir}
        found[dest] = {**found[dest], "level": ASK}
    _save(account, found)
    return True


def label(dest: str) -> tuple[str, str]:
    """(name, how) for the person: ("waitrose.com", "site"), ("Natalia", "whatsapp.com"), ("sam@example.com",
    "email"), ("Google search", "")."""
    kind, _, rest = dest.partition(":")
    if kind == "site":
        return rest, "site"
    if kind == "chat":  # "whatsapp.com:Natalia"
        site, _, chat = rest.partition(":")
        return (f"Anyone on {site}" if chat == chats.ANYONE else chat), site
    if kind == "email":
        return rest, "email"
    if kind.startswith("email_"):
        return "Email: " + kind.removeprefix("email_").replace("_", " "), ""
    return NAMES.get(kind, kind.replace("_", " ")), ""


def listing(account: Account) -> list[dict]:
    """The Security pane: one row per place, a linked person's chats and addresses together (`members`), the most
    trusted first, then the most asked."""
    found = _load(account)
    groups: dict[str, list[str]] = {}
    for dest in found:
        groups.setdefault(_root(found, dest), []).append(dest)
    out = []
    for root, members in groups.items():
        members.sort(key=lambda d: (d != root, d))
        name, how = label(root)
        v = found[root]
        out.append(
            {
                "dest": root,
                "name": name,
                "how": ", ".join(dict.fromkeys(label(d)[1] for d in members)) if len(members) > 1 else how,
                "count": sum(int(found[d].get("n", 0)) for d in members),
                "last": max(int(found[d].get("last", 0)) for d in members),
                "level": str(v.get("level", ASK)),
                "levels": list(levels_of(root)),
                **(
                    {"members": [{"dest": d, "name": label(d)[0], "how": label(d)[1]} for d in members]}
                    if len(members) > 1
                    else {}
                ),
                **({"person": True} if is_person(root) else {}),
            }
        )
    # The most trusted first (2026-11-30, the person's call), then the most asked
    rank = {e["dest"]: e["levels"].index(e["level"]) if e["level"] in e["levels"] else 0 for e in out}
    return sorted(out, key=lambda e: (-rank[e["dest"]], -e["count"], -e["last"], e["dest"]))
