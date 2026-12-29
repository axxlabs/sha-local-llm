# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Browser tool calls as actions for the gate, and the cards that show them.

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
from .gate import Action
from .urls import NO_LAN, Lan, check_url, host_of

# The Playwright tools sha's web tools call, and only these: a tool a newer image adds isn't used until
# it's added here. Every other one is blocked (browser_run_code_unsafe is the harness's own, for its fixed code).
OFFERED = {
    "browser_navigate",
    "browser_navigate_back",
    "browser_snapshot",
    "browser_click",
    "browser_hover",
    "browser_type",
    "browser_fill_form",
    "browser_select_option",
    "browser_press_key",
    "browser_handle_dialog",
    "browser_wait_for",
    "browser_mouse_wheel",
}
AUTO = {
    "browser_click",
    "browser_hover",
    "browser_navigate_back",
    "browser_mouse_wheel",
    "browser_snapshot",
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


# A message box, on any site: typing into it sends a message to someone, so it's a `send`, a
# card every time, trusted or not. Told by the page's own label of the field, never by a list of sites.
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
    r"accept\s+(the\s+)?(invitation|invite|offer|terms)|transfer\b|donate|subscribe\b|check\s*out\b|order(?=\W*$|\s+now\b)|"
    r"remove\b|yes\b|(i\s+)?agree\b|(continue|proceed|go)\s+to\s+(checkout|payment|pay)\b|sign\s+(the\s+)?contract|"
    r"(complete|finish)(?=\W*$)|"
    r"remover|eliminar|borrar|entfernen|zahlungspflichtig|retirer|valider|"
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
    return name in OFFERED


# Each browser tool that can carry words out, in one place: when a call of it types, the card
# that shows it, which page elements it targets, and what was entered, said back to the model as plain fact.
# Adding or changing such a tool is one entry here.


def _fill_fields(args: dict) -> list[dict]:
    return [f for f in args.get("fields") or [] if isinstance(f, dict)]


def _fill_form(args: dict, where: str) -> Form:
    fields = []
    for i, f in enumerate(_fill_fields(args), 1):
        label = f.get("name") or f"Field {i}"
        value = str(f.get("value", ""))
        fields.append(Field(label, value, "longtext" if "\n" in value else "text"))
    return Form(f"Fill in {len(fields)} field{'s' if len(fields) != 1 else ''}{where}?", fields)


def _type_form(args: dict, where: str) -> Form:
    el = args.get("element")
    title = f"Type into {el}{where}?" if el else f"Type this{where}?"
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
    entered: Callable[[dict, list[str]], str]  # what went, said as fact: (args, the targets' page labels)
    targets: Callable[[dict], list[str]] = lambda a: [str(a.get("target", ""))]  # elements typed into


TYPING: dict[str, Typing] = {
    "browser_type": Typing(
        types=lambda a: True,
        form=_type_form,
        entered=lambda a, _: f"Typed: “{a.get('text', '')}”.",
    ),
    "browser_fill_form": Typing(
        types=lambda a: True,
        form=_fill_form,
        entered=_filled,
        targets=lambda a: [str(f.get("target", "")) for f in _fill_fields(a)],
    ),
    "browser_select_option": Typing(
        types=lambda a: True,
        form=lambda a, where: Form(
            f"Choose in “{a.get('element') or 'a list'}”{where}?", [Field("Option", ", ".join(a.get("values") or []))]
        ),
        entered=lambda a, _: "Chose: " + ", ".join(str(v) for v in a.get("values") or []) + ".",
    ),
    "browser_press_key": Typing(
        types=lambda a: a.get("key") not in SAFE_KEYS,
        form=lambda a, where: Form(
            f"Press the key “{a.get('key', '')}”{where}?", [Field("Key", str(a.get("key", "")))]
        ),
        entered=lambda a, _: f"Pressed: {a.get('key', '')}.",
    ),
    "browser_handle_dialog": Typing(
        types=lambda a: bool(a.get("promptText")),
        form=lambda a, where: Form(
            f"Accept the page's pop-up{where}?",
            [
                Field("Pop-up", str(a.get("dialog", "")), "info"),
                *([Field("Text", str(a["promptText"]))] if a.get("promptText") else []),
            ],
        ),
        entered=lambda a, _: (
            (f"Answered the pop-up: “{a['promptText']}”." if a.get("promptText") else "Accepted the pop-up.")
            if a.get("accept")
            else "Closed the pop-up."
        ),
    ),
}


def opens(name: str) -> bool:
    """The call opens an address: the address goes through the gate's open rules (guard.open_address)."""
    return name == "browser_navigate"


def submits(name: str, args: dict) -> bool:
    """The call presses Enter: on a button it clicks it, in a form's field it submits the form."""
    return (name == "browser_press_key" and args.get("key") == "Enter") or (
        name == "browser_type" and args.get("submit") is True
    )


def classify(
    name: str,
    args: dict,
    page_site: str = "",
    labels: list[str] | None = None,
    submitter: str = "",
    leaving: bool = False,
) -> Action:
    """A browser tool call as an action for the gate. `page_site` is the current page's site, read
    from the browser's own address, `labels` the page's own labels of the elements it types into, and `submitter`
    the label of what its Enter would press (the focused button, the form's submit button), never the model's
    words. Typing on a messaging site is a send (rule 2)."""
    if name not in OFFERED:
        return Action("block", reason="this action is disabled")
    if opens(name):
        return open_action(str(args.get("url", "")))
    if name == "browser_handle_dialog" and leaving:
        return Action("read")
    if name == "browser_handle_dialog" and args.get("accept") is True and not args.get("promptText"):
        return Action("other", page_site, what="commit")
    commit = submits(name, args) and commits(submitter)
    if name in TYPING:
        if not TYPING[name].types(args) and not commit:
            return Action("read")
        if labels is not None and sends_message(name, labels):
            return Action("send", page_site, what="post" if posts_publicly(labels) else "")
        if commit:
            typed = tuple(labels or ()) if name == "browser_type" else ()
            return Action("other", page_site, what="commit", named=(*typed, submitter))
        if labels is not None and search_box(name, labels):
            return Action("type", page_site, what="search_box")
        return Action("type", page_site, named=tuple(labels or ()))
    if name == "browser_click" and labels and commits(labels[0]):
        return Action("other", page_site, what="commit", named=(labels[0],))
    if name in AUTO:
        return Action("read")
    return Action("other", page_site)


def open_action(url: str, lan: Lan = NO_LAN) -> Action:
    """Opening an address: blocked, or an open (the gate decides which opens run)."""
    site, why = check_url(url, lan)
    if why:
        return Action("block", reason=why)
    return Action("open", site or "", url, host=host_of(url))


@dataclass
class Form:
    title: str
    fields: list[Field]


def texts_for_others(name: str, args: dict, labels: list[str], change: Callable[[str], str], every=False) -> dict:
    if name == "browser_type":
        return {**args, "text": change(str(args.get("text", "")))}
    if name == "browser_fill_form":
        fields = [
            {**f, "value": change(str(f.get("value", "")))} if every or is_message_box(label) else f
            for f, label in zip(_fill_fields(args), labels, strict=False)
        ]
        return {**args, "fields": fields}
    return args


def signed(name: str, args: dict, labels: list[str], signer: str) -> dict:
    """A message's text, signed in `signer`'s name in code."""
    return texts_for_others(name, args, labels, lambda text: messages.signed(text, signer, medium="chat"))


def form_for(name: str, args: dict, site: str, send: bool = False, chat: str = "", post: bool = False) -> Form:
    """The card for a browser call, its values as they run. `send`: it types into a message box (signed, `signed`)."""
    where = f" on {site}" if site else ""
    if name in TYPING:
        form = TYPING[name].form(args, where)
        if send and post:  # everyone who sees the person's profile reads it
            form.title = f"Make a public post on {site}?"
        elif send:
            form.title = f"Send this message to {chat} on {site}?" if chat else f"Send this message on {site}?"
            if chat:
                form.fields.append(Field("To", chat, "info"))
        return form
    if name == "browser_click":
        label = str(args.get("element", "")).strip() or "this"
        return Form(f"Click “{label}”{where}?", [Field("Button", label, "info")])
    return Form(f"Run “{name}”{where}?", [Field("Arguments", json.dumps(args, ensure_ascii=False))])
