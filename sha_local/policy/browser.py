# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Browser tool calls as actions for the gate (SPEC §5.2), and the cards that show them (§5.3).

Decided from the real arguments of each call, never from the model's descriptions. Clicks and reading can't
carry new information out of the computer; typing and addresses can.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from .. import messages
from ..approvals import Field
from ..tools import chat_send
from .gate import Action
from .urls import check_url, host_of

BLOCK = {
    "browser_evaluate",  # arbitrary JavaScript
    "browser_run_code_unsafe",  # arbitrary Playwright code
    "browser_file_upload",  # local files
}
HIDE = {  # not offered: rarely useful, and every definition costs prompt tokens on every request
    "browser_console_messages",
    "browser_network_requests",
    "browser_network_request",
    "browser_emulate_media",
    "browser_resize",
    "browser_drag",
    "browser_drop",
    "browser_mouse_move_xy",
    "browser_mouse_drag_xy",
    "browser_mouse_down",
    "browser_mouse_up",
    # Closing the browser drops the context with everything it remembers: the next call opens a blank one, and
    # saving that after the task would sign the person out everywhere. The harness closes it when idle.
    "browser_close",
}
AUTO = {
    "browser_click",
    "browser_hover",
    "browser_navigate_back",
    "browser_mouse_click_xy",
    "browser_mouse_wheel",
    "browser_snapshot",
    "browser_take_screenshot",
    "browser_find",
    "browser_wait_for",
}
SAFE_KEYS = {
    "Enter",
    "Tab",
    "Escape",
    "Backspace",
    "Delete",
    "Home",
    "End",
    "PageUp",
    "PageDown",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "Shift+Tab",
}


# A message box (SPEC §5.2.17-23), on any site: typing into it sends a message to someone, so it's a `send`, a
# card every time, trusted or not. Told by the page's own label of the field, never by a list of sites (seen
# 2026-11-26: LinkedIn wasn't on the list, and its messages went unsigned, as ordinary typing).
MESSAGE_BOX = re.compile(
    r"\bmessag|\bmsg\b|\breply\b|\brespon[sd]|\bcomment|\bcompose|\bwrite\b|\bchat\b|\binmail\b|"
    r"mensag|mensaje|escrev|escrib|respost|respond|comentár|comentar|nachricht|antwort|réponse|répond|commentaire|"
    r"^\s*aa\s*$",  # Messenger's message box is labelled "Aa"
    re.I,
)
# A post box: what's typed goes to everyone who sees the person's profile, a destination of its own, "public posts
# on <site>" (2026-12-03: "posting publicly needs a different card"): "What's happening?", "Start a post"
POST_BOX = re.compile(
    r"what['’]?s\s+(happening|on\s+your\s+mind|new)|\bstart\s+a\s+post|\bcreate\s+a\s+post|\bwrite\s+a\s+post|"
    r"\bshare\s+(an?\s+|your\s+)?(update|thought|post|something|story)|\bsay\s+something|\btweet|\bcaption|"
    r"\bpost\s+(something|an?\s+update|your)|\bwrite\s+a\s+review|\bleave\s+a\s+review|"
    r"o\s+que\s+(está|esta)\s+acontecendo|no\s+que\s+você\s+está\s+pensando|publica[çc]|publicar|"
    r"was\s+gibt['’]?s\s+neues|beitrag\s+(erstellen|teilen)|quoi\s+de\s+neuf|qué\s+está\s+pasando",
    re.I,
)
# A button that commits something in the person's name when clicked (2026-12-03): paying, ordering, booking,
# confirming, sending, posting, deleting, cancelling, granting access. Told by the page's own label, at its start.
# A click on it is an action on the site, like typing there: a card unless the site is trusted to write.
COMMIT_BUTTON = re.compile(
    r"^\W*(pay\b|place\s+(my\s+|your\s+)?order|buy\b|purchase|complete\s+(purchase|order|booking|payment)|confirm\b|"
    r"book(?=\W*$|\s+(now|it|this|that|these|a|an|the|my|your|our|table|room|seats?|appointment|tickets?|comment|reply|update|message)\b)|reserve(?=\W*$|\s+(now|it|this|that|these|a|an|the|my|your|our|table|room|seats?|appointment|tickets?|comment|reply|update|message)\b)|submit\b|send\b|post(?=\W*$|\s+(now|it|this|that|these|a|an|the|my|your|our|table|room|seats?|appointment|tickets?|comment|reply|update|message)\b)|publish|"
    r"delete\b|cancel\s+(my\s+)?(booking|order|reservation|"
    r"subscription|account|plan)|close\s+(my\s+)?account|unsubscribe|allow\b|authori[sz]e|grant\b|approve\b|"
    r"accept\s+(the\s+)?(invitation|invite|offer|terms)|transfer\b|donate|subscribe\b|"
    r"pagar|comprar|confirmar|enviar|publicar|excluir|apagar|reservar|bezahlen|kaufen|bestellen|senden|löschen|"
    r"payer|acheter|commander|envoyer|supprimer|réserver)",
    re.I,
)


def commits(label: str) -> bool:
    """The page's own label of a button says clicking it commits something ("Pay now", "Confirm booking")."""
    return bool(label) and bool(COMMIT_BUTTON.search(label))


SEARCH_BOX = re.compile(r"\bsearch\b|\bpesquis|\bbusca|\bbuscar\b|\bsuche\b|\brecherch", re.I)


def is_post_box(label: str) -> bool:
    """The page's own label of a field says it's for a public post ("What's happening?", "Start a post")."""
    return bool(label) and bool(POST_BOX.search(label)) and not SEARCH_BOX.search(label)


def is_message_box(label: str) -> bool:
    """The page's own label of a field says it's for a message to someone ("Write a message…", "Reply",
    "Your response") or a public post, and not a search box ("Search messages")."""
    return bool(label) and bool(MESSAGE_BOX.search(label) or POST_BOX.search(label)) and not SEARCH_BOX.search(label)


def posts_publicly(labels: list[str]) -> bool:
    """Every field it types into that sends is a post box: a public post, not a message to someone."""
    sending = [label for label in labels if is_message_box(label)]
    return bool(sending) and all(is_post_box(label) for label in sending)


def sends_message(name: str, labels: list[str]) -> bool:
    """Typing into a message box, on any site: from the page's own labels of the fields it types into."""
    return name != "browser_press_key" and any(is_message_box(label) for label in labels)


def search_box(name: str, labels: list[str]) -> bool:
    """Typing only into search boxes, by the page's own labels ("Search contacts"): on a chat site, the one typing
    that can be ticked and trusted (2026-12-01: the card knew it was the search box, and still had no tick)."""
    return name != "browser_press_key" and bool(labels) and all(label and SEARCH_BOX.search(label) for label in labels)


def offered(name: str) -> bool:
    return name not in BLOCK and name not in HIDE


# Each browser tool that can carry words out, in one place (SPEC §5.2, §5.3): when a call of it types, the card
# that shows it, how the approved values go back into its arguments, which page elements it targets, and what was
# entered, said back to the model as plain fact. Adding or changing such a tool is one entry here.


def _fill_fields(args: dict) -> list[dict]:
    return [f for f in args.get("fields") or [] if isinstance(f, dict)]


def _fill_form(args: dict, where: str) -> Form:
    fields = []
    for i, f in enumerate(_fill_fields(args), 1):
        label = f.get("name") or f.get("element") or f"Field {i}"
        value = str(f.get("value", ""))
        fields.append(Field(label, value, "longtext" if "\n" in value else "text"))
    return Form(f"Fill in {len(fields)} field{'s' if len(fields) != 1 else ''}{where}?", fields)


def _type_form(args: dict, where: str) -> Form:
    el = args.get("element")
    title = f"Type into {el}{where}?" if el else f"Type this{where}?"
    # Several lines, kept as they are, so an edit doesn't lose them (seen: a WhatsApp message's line breaks
    # lost when it was edited on a one-line field).
    return Form(title, [Field("Text", str(args.get("text", "")), "longtext")])


def _filled(args: dict, labels: list[str]) -> str:
    parts = [
        f"{label or f.get('name') or 'a field'}: “{f.get('value', '')}”"
        for f, label in zip(_fill_fields(args), labels, strict=False)
    ]
    return ("Filled in: " + "; ".join(parts) + ".") if parts else ""


@dataclass(frozen=True)
class Typing:
    types: Callable[[dict], bool]  # whether this call carries words out (else it's a read)
    form: Callable[[dict, str], Form]  # the card: (args, " on <site>")
    apply: Callable[[dict, list[str]], dict]  # the approved values back into the arguments
    entered: Callable[[dict, list[str]], str]  # what went, said as fact: (args, the targets' page labels)
    targets: Callable[[dict], list[str]] = lambda a: [str(a.get("target", ""))]  # elements typed into: checked
    checks_targets: bool = True  # the targets must be in the latest snapshot and not a sign-in field


TYPING: dict[str, Typing] = {
    "browser_type": Typing(
        types=lambda a: True,
        form=_type_form,
        apply=lambda a, v: {**a, "text": v[0]},
        entered=lambda a, _: f"Typed: “{a.get('text', '')}”.",
    ),
    "browser_fill_form": Typing(
        types=lambda a: True,
        form=_fill_form,
        apply=lambda a, v: {**a, "fields": [{**f, "value": x} for f, x in zip(a.get("fields") or [], v, strict=False)]},
        entered=_filled,
        targets=lambda a: [str(f.get("target", "")) for f in _fill_fields(a)],
    ),
    "browser_select_option": Typing(
        types=lambda a: True,
        form=lambda a, where: Form(
            f"Choose in “{a.get('element') or 'a list'}”{where}?", [Field("Option", ", ".join(a.get("values") or []))]
        ),
        apply=lambda a, v: {**a, "values": [x.strip() for x in v[0].split(",") if x.strip()]},
        entered=lambda a, _: "Chose: " + ", ".join(str(v) for v in a.get("values") or []) + ".",
    ),
    "browser_press_key": Typing(
        types=lambda a: a.get("key") not in SAFE_KEYS,
        form=lambda a, where: Form(
            f"Press the key “{a.get('key', '')}”{where}?", [Field("Key", str(a.get("key", "")))]
        ),
        apply=lambda a, v: {**a, "key": v[0]},
        entered=lambda a, _: f"Pressed: {a.get('key', '')}.",
        checks_targets=False,
    ),
    "browser_handle_dialog": Typing(
        types=lambda a: bool(a.get("promptText")),
        form=lambda a, where: Form(f"Answer the page's pop-up{where}?", [Field("Text", str(a.get("promptText", "")))]),
        apply=lambda a, v: {**a, "promptText": v[0]},
        entered=lambda a, _: f"Answered the pop-up: “{a.get('promptText', '')}”.",
        checks_targets=False,
    ),
}


def opens(name: str, args: dict) -> bool:
    """The call opens an address: the address goes through the gate's open rules (guard.open)."""
    return name == "browser_navigate" or (
        name == "browser_tabs" and args.get("action") == "new" and bool(args.get("url"))
    )


def classify(name: str, args: dict, page_site: str = "", labels: list[str] | None = None) -> Action:
    """A browser tool call as an action for the gate (SPEC §5.2). `page_site` is the current page's site, read
    from the browser's own address, and `labels` the page's own labels of the elements it types into, never
    the model's words. Typing on a messaging site is a send (rule 2)."""
    if name in BLOCK or name in HIDE:
        return Action("block", reason="this action is disabled")
    if opens(name, args):
        return open_action(str(args.get("url", "")))
    if name in TYPING:
        if not TYPING[name].types(args):
            return Action("read")
        if labels is not None and sends_message(name, labels):
            return Action("send", page_site, what="post" if posts_publicly(labels) else "")
        if labels is not None and search_box(name, labels):
            return Action("type", page_site, what="search_box")
        return Action("type", page_site)
    if name == "browser_click" and labels and commits(labels[0]):
        return Action("other", page_site, what="commit")
    if name in AUTO or name == "browser_tabs":
        return Action("read")
    return Action("other", page_site)


def open_action(url: str) -> Action:
    """Opening an address: blocked, or an open (the gate decides which opens run, SPEC §5.2.24-32)."""
    site, why = check_url(url)
    if why:
        return Action("block", reason=why)
    return Action("open", site or "", url, host=host_of(url))


@dataclass
class Form:
    title: str
    fields: list[Field]

    def apply(self, name: str, args: dict, values: list[str]) -> dict:
        """The approved values, placed back into the tool's arguments."""
        if name in TYPING:
            return TYPING[name].apply(args, values)
        if name == "browser_click":  # nothing on its card to change
            return args
        return json.loads(values[0])


def form_for(name: str, args: dict, site: str, signer: str = "", chat: str = "", post: bool = False) -> Form:
    """The card for a browser call. `signer`: it types into a message box, signed in that name in code
    (SPEC §3.4), on the card, so the person sees the signature and can change it."""
    where = f" on {site}" if site else ""
    if name in TYPING:
        form = TYPING[name].form(args, where)
        if signer and post:  # everyone who sees the person's profile reads it
            form.title = f"Make a public post on {site}?"
        elif signer:
            form.title = f"Send this message to {chat} on {site}?" if chat else f"Send this message on {site}?"
            pasted = bool(chat) and chat_send.handles(site)  # tools/browser.py's chat_message
            for f in form.fields:
                if f.label == "Text" or MESSAGE_BOX.search(f.label):
                    f.value = messages.signed(f.value, signer, medium="chat" if pasted else "typed")
            if chat and not post:  # last, so the edited values still map to the call's fields in order
                form.fields.append(Field("To", chat, "info"))
        return form
    if name == "browser_click":
        label = str(args.get("element", "")).strip() or "this"
        return Form(f"Click “{label}”{where}?", [Field("Button", label, "info")])
    return Form(f"Run “{name}”{where}?", [Field("Arguments", json.dumps(args, ensure_ascii=False))])
