# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Axxlabs Limited
"""Signing in to websites and showing screenshots (SPEC §3.4.91-92, tests 17 and 18).

A fake Playwright MCP stands in for sha-browser: each connection its own context with an address, sign-in
fields that echo what was typed (as real snapshots and "Ran Playwright code" results do), and cookies.
"""

from __future__ import annotations

import base64
import json
import re
from typing import ClassVar

import mcp.types as mt
import pytest

from sha_local.agent import Agent
from sha_local.policy import chats
from sha_local.tools import browser, browser_page, browser_signin, signins
from sha_local.tools.browser_pool import BrowserPool, BrowserSession

from .conftest import person, settle

PASSWORD = "correct-horse-battery"
CODE = "482915"
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01 fake").decode()  # 1×1
TOOLS = [
    mt.Tool(name=n, description=n, inputSchema={"type": "object", "properties": {}})
    for n in (
        "browser_navigate",
        "browser_tabs",
        "browser_snapshot",
        "browser_type",
        "browser_take_screenshot",
        "browser_wait_for",
        "browser_click",
        "browser_fill_form",
    )
]


def text_result(text: str, error: bool = False) -> mt.CallToolResult:
    return mt.CallToolResult(content=[mt.TextContent(type="text", text=text)], isError=error)


LITERAL = re.compile(r'JSON\.parse\(("(?:[^"\\]|\\.)*")\)')
SUBMITTED = "await page.keyboard.press('Enter'); return 'ok'; }"


class FakeContext:
    open_chat = "Sam"  # the chat open on WhatsApp Web (policy/chats.py)
    linkedin_chat = ""  # the conversation around LinkedIn's message box ("": none read)
    # A chat's message box (tools/chat_send.py): whether it takes a paste, an inserted text, and has a Send button.
    # Enter there sends: every Enter typed is one message.
    editor: ClassVar[dict] = {"paste": True, "insert": True, "button": True}
    title = ""  # the page's title, in its tab line and its result text: the page writes it

    def __init__(self) -> None:
        self.url = "about:blank"
        self.fields: dict[str, str] = {}
        self.cookies: list[dict] = []
        self.origins: list[dict] = []
        self.calls: list[str] = []
        self.codes: list[str] = []  # harness code run in this context
        self.moves: list[str] = []  # elements the mouse moved to
        self.taps: list[list[tuple[int, int]]] = []
        self.order: list[str] = []  # fields typed or filled, in order
        self.banner = False  # a cookie banner over the page
        self.closed = False
        self.chat_sent: list[str] = []  # messages a chat's message box sent, one per send

    def run_code(self, code: str) -> mt.CallToolResult:
        """What Playwright MCP's browser_run_code_unsafe does with the harness's fixed code."""
        self.codes.append(code)
        echo = f"\n### Ran Playwright code\n```js\n{code}\n```"  # the real one echoes the code: typed text too
        if code == chats.WHATSAPP:
            # A list: the chat open at each read, in turn (the last one stays)
            name = (
                (self.open_chat.pop(0) if len(self.open_chat) > 1 else self.open_chat[0])
                if isinstance(self.open_chat, list)
                else self.open_chat
            )
            return text_result("### Result\n" + json.dumps(json.dumps({"chat": name})) + echo)
        if "ClipboardEvent('paste'" in code:  # a chat message: pasted, then Send clicked
            return text_result("### Result\n" + json.dumps(json.dumps(self.chat_send(code))) + echo)
        if "msg-overlay-bubble-header__title" in code:  # LinkedIn's conversation around its message box
            return text_result("### Result\n" + json.dumps(json.dumps({"chat": self.linkedin_chat})) + echo)
        if code == signins.COOKIE_DOMAINS:
            domains = sorted({c["domain"] for c in self.cookies})
            return text_result("### Result\n" + json.dumps(json.dumps(domains)) + echo)
        if "clearDataForOrigin" in code:  # forget a site: its cookies and its origins' storage
            site = json.loads(json.loads(LITERAL.search(code).group(1)))
            self.cookies = [c for c in self.cookies if not signins.matches(c["domain"], site)]
            self.origins = [o for o in self.origins if not signins.matches(o["origin"].split("//")[1], site)]
            return text_result('### Result\n"1"' + echo)
        if "keyboard.type" in code:  # typing one key at a time
            ref = re.search(r"aria-ref=(\w+)", code).group(1)
            self.fields[ref] = json.loads(json.loads(LITERAL.search(code).group(1)))
            self.order.append(f"typed {ref}")
            if code.endswith(SUBMITTED):
                self.submitted(ref)
        elif code == browser_page.FACTS:
            return text_result("### Result\n" + json.dumps(self.url) + echo)
        elif "innerWidth" in code:
            return text_result("### Result\n" + json.dumps(json.dumps([1280, 813])) + echo)
        elif "page.mouse.down" in code:
            points = re.findall(
                r"page\.mouse\.move\((\d+), (\d+), \{ steps: \d+ \}\); await page\.waitForTimeout", code
            )
            self.taps.append([(int(x), int(y)) for x, y in points])
        elif "aria-ref=" in code:
            self.moves.append(re.search(r"aria-ref=(\w+)", code).group(1))
        else:
            return text_result("### Error\nunknown harness code", error=True)
        return text_result('### Result\n"ok"' + echo)

    def chat_send(self, code: str) -> dict:
        ref = re.search(r"aria-ref=(\w+)", code).group(1)
        text = json.loads(json.loads(LITERAL.search(code).group(1)))
        if re.search(r"press\('(?:Shift\+)?Enter'\)|insertLineBreak", code):  # Enter sends here
            self.chat_sent.extend(text.split("\n"))
            return {"error": "a key pressed"}
        if not (self.editor["paste"] or (self.editor["insert"] and "execCommand('insertText'" in code)):
            return {"error": "not typed"}
        if not self.editor["button"]:
            return {"error": "no send button"}
        self.fields[ref] = text
        self.chat_sent.append(text)
        return {"sent": text, "how": "paste" if self.editor["paste"] else "insertText"}

    def submitted(self, ref: str) -> None:
        """A sign-in form sent: the next step, or the site's home page signed in."""
        if not ("login" in self.url or "signin" in self.url):
            return
        if "email-first" in self.url:
            self.url = "https://www.waitrose.com/login/password"
            return
        if "2fa" in self.url and ref != "e3":
            self.url = "https://www.waitrose.com/login/2fa/code"
            return
        if self.fields.get("e2") == "wrong":
            return
        self.cookies.append({"name": "sid", "value": "s3ss10n", "domain": ".waitrose.com", "path": "/", "expires": -1})
        self.url = "https://www.waitrose.com/home"

    def snapshot(self) -> str:
        page = self.page()
        if not self.banner:
            return page
        filler = '  - link "Offer" [ref=e9000]\n' * 1500 if "long" in self.url else ""  # past the 30,000 cut
        return (
            page[: -len("```")]
            + filler
            + (
                '- dialog "Our Cookies" [ref=e67]:\n  - heading "Our Cookies" [level=2] [ref=e71]\n'
                "  - text: Our website uses cookies to analyse traffic.\n"
                '  - link "cookies policy" [ref=e76]\n  - button "Allow all" [active] [ref=e78]\n'
                '  - button "Reject all" [ref=e80]\n  - button "Manage cookies" [ref=e82]\n```'
            )
        )

    def page(self) -> str:
        text = self.page_text()
        return text.replace("### Page\n", f"### Page\n- Page Title: {self.title}\n", 1) if self.title else text

    def page_text(self) -> str:
        if self.url == "about:blank":  # a new window
            return "### Page\n- Page URL: about:blank\n### Snapshot\n```yaml\n\n```"
        head = f"### Page\n- Page URL: {self.url}\n### Snapshot\n```yaml\n"
        if self.url.endswith("/code"):  # a one-time code, on its own page
            return (
                head
                + f'- textbox "Verification code" [ref=e3]: {self.fields.get("e3", "")}\n'
                + '- button "Verify" [ref=e4]\n```'
            )
        if "email-first" in self.url:
            return (
                head + '- heading "Sign in" [ref=e9]\n- textbox "Email address" [ref=e1]\n- button "Next" [ref=e4]\n```'
            )
        if self.url.endswith("/login/password"):
            return head + '- textbox "Password" [ref=e2]\n- button "Sign in" [ref=e4]\n```'
        if "login" in self.url or "signin" in self.url:
            return (
                f"### Page\n- Page URL: {self.url}\n### Snapshot\n```yaml\n"
                f'- textbox "Email address" [ref=e1]: {self.fields.get("e1", "")}\n'
                f'- textbox "Password" [ref=e2]: {self.fields.get("e2", "")}\n'
                f'- textbox "Verification code" [ref=e3]: {self.fields.get("e3", "")}\n'
                '- button "Sign in" [ref=e4]\n```'
            )
        if "whatsapp" in self.url:  # WhatsApp Web: a search box, and a chat's message box
            return head + (
                f'- textbox "Search input textbox" [ref=e1]: {self.fields.get("e1", "")}\n'
                '- heading "Sam" [ref=e5]\n'
                f'- textbox "Type a message" [ref=e2]: {self.fields.get("e2", "")}\n```'
            )
        if "linkedin" in self.url:  # a site with messages, on no list: its message box says so itself
            return head + (
                f'- textbox "Search" [ref=e1]: {self.fields.get("e1", "")}\n'
                f'- textbox "Write a message…" [ref=e2]: {self.fields.get("e2", "")}\n```'
            )
        if "account" in self.url:  # a page with a password field, not a sign-in page
            return (
                f"### Page\n- Page URL: {self.url}\n### Snapshot\n```yaml\n"
                '- textbox "Your email" [ref=e1]\n- textbox "Account password" [ref=e7]\n```'
            )
        if "queue" in self.url:  # an "are you human?" check
            return (
                f"### Page\n- Page URL: {self.url}\n- HTTP status: 403\n### Snapshot\n```yaml\n"
                '- iframe [ref=e1]:\n  - checkbox "I\'m not a robot" [ref=f1e2]\n```'
            )
        return (
            f"### Page\n- Page URL: {self.url}\n### Snapshot\n```yaml\n"
            f'- textbox "Your email" [ref=e1]: {self.fields.get("e1", "")}\n'
            f'- textbox "Postcode" [ref=e3]: {self.fields.get("e3", "")}\n'
            '- combobox "Country" [ref=e9]\n'
            '- iframe [ref=f8e1]:\n  - searchbox "Search:" [ref=f8e31]\n'
            '- button "Continue" [ref=e4]\n```'
        )

    async def call_tool(self, name: str, args: dict, **_) -> mt.CallToolResult:
        self.calls.append(name)
        if name == "browser_navigate":
            self.url = args["url"]
            self.banner = "cookies-ask" in self.url
            if "visit-1" in self.url:  # a site that remembers the visitor
                self.cookies.append({"name": "visitor", "value": "v1", "domain": ".shop.example", "path": "/"})
                self.origins.append(
                    {"origin": "https://www.shop.example", "localStorage": [{"name": "k", "value": "v"}]}
                )
            return text_result(self.snapshot())
        if name == "browser_tabs":
            return text_result(f"### Result\n- 0: (current) [{self.title or 'Sign in'}] ({self.url})")
        if name == "browser_snapshot":
            return text_result(self.snapshot())
        if name == "browser_type":
            self.fields[args["target"]] = args["text"]
            if args["target"] == "e2" and ("whatsapp" in self.url or "linkedin" in self.url):  # Enter sends
                self.chat_sent.extend(args["text"].split("\n"))
            if args.get("submit"):
                self.submitted(args["target"])
            return text_result(f"### Ran Playwright code\n```js\nawait page.fill('{args['text']}');\n```")
        if name == "browser_take_screenshot":
            return mt.CallToolResult(content=[mt.ImageContent(type="image", data=PNG, mimeType="image/jpeg")])
        if name == "browser_fill_form":
            for f in args["fields"]:
                self.fields[f["target"]] = f["value"]
                self.order.append(f"filled {f['target']}")
            return text_result(self.snapshot())
        if name == "browser_click" and args.get("target") == "e80":
            self.banner = False
        if name in ("browser_wait_for", "browser_click"):
            return text_result(self.snapshot() if name == "browser_click" else "waited")
        if name == "browser_run_code_unsafe":
            return self.run_code(args["code"])
        return text_result(f"unknown tool {name}", error=True)


class FakeBrowser:
    """The browser container: a supervisor that starts one browser per person, each with a profile that lasts
    (SPEC §3.4.64-69): connecting again finds the same cookies and storage."""

    def __init__(self) -> None:
        self.contexts: list[FakeContext] = []  # every connection's view, in order (the latest last)
        self.profiles: dict[str, FakeContext] = {}  # account id → their profile
        self.ports: dict[int, str] = {}
        self.calls: list[tuple[str, str]] = []  # (path, id) the supervisor was asked
        server = self

        async def supervise(path: str, account_id: str) -> dict:
            server.calls.append((path, account_id))
            if path == "/forget":
                server.profiles.pop(account_id, None)
            if path == "/start":
                port = 8931 + len(server.ports)
                server.ports[port] = account_id
                return {"port": port}
            return {}

        class Session(BrowserSession):
            async def _run(self) -> None:
                url = self.url if isinstance(self.url, str) else await self.url()
                who = server.ports[int(url.split(":")[2].split("/")[0])]
                if who == "probe":
                    ctx = FakeContext()
                else:
                    ctx = server.profiles.setdefault(who, FakeContext())
                    ctx.closed = False
                    ctx.url = "about:blank"  # a new window
                server.contexts.append(ctx)
                self.tools = TOOLS
                self.ready.set()
                try:
                    while (item := await self.queue.get()) is not None:
                        fn, fut = item
                        fut.set_result(await fn(ctx))
                finally:
                    ctx.closed = True

        self.Session = Session
        self.supervise = supervise

    def open(self) -> list[FakeContext]:
        return [c for c in self.contexts if not c.closed]


@pytest.fixture
async def setup(config, accounts, llm, registry, chat, tmp_path):
    fake = FakeBrowser()
    pool = BrowserPool("http://sha-browser:8930", session=fake.Session, supervise=fake.supervise)
    assert await browser.register(registry, pool, wait=2) == len(TOOLS)
    agent = Agent(config, accounts, llm, registry, chat, pool)
    yield agent, pool, fake
    await pool.stop()


def everything_recorded(agent, llm, chat, account) -> str:
    """All the places a typed password must never reach."""
    return "\n".join(
        [
            json.dumps(llm.requests, default=str),
            json.dumps(account.read_transcript()),
            b"\n".join(account.vault.records(account.dir / "audit.jsonl")).decode(),
            json.dumps([(m.text, m.card) for m in chat.sent], default=str),
            json.dumps(account.load_context()),
        ]
    )


async def start_sign_in(agent, llm, chat, account, url="https://www.waitrose.com/login"):
    llm.call("browser_navigate", url=url)
    llm.call("browser_login")
    llm.call("browser_navigate", url=url)  # a later page that shows the typed values again
    llm.answer("You're signed in.")
    await agent.inbound(account, "sign in to my Waitrose account")
    return await chat.next()


async def test_the_person_types_the_password_and_the_model_never_sees_it(setup, llm, chat, accounts):
    agent, pool, fake = setup
    fe = person(accounts)
    card = await start_sign_in(agent, llm, chat, fe)
    c = card.card
    assert c["kind"] == "signin" and c["title"] == "Sign in to waitrose.com?"  # from the address bar
    assert [(f["label"], f["value"], f["kind"]) for f in c["fields"]] == [
        ("Site", "waitrose.com", "info"),
        ("Email or username", "", "text"),
        ("Password", "", "secret"),
    ]
    assert c["buttons"] == ["Sign in", "Don't"] and c.get("image")
    await agent.approval_reply(fe, c["id"], "approve", ["waitrose.com", "fe@example.com", PASSWORD])
    await settle(agent)
    page = fake.contexts[-1]
    assert page.fields == {"e1": "fe@example.com", "e2": PASSWORD}
    assert "browser_type" not in page.calls and len([c for c in page.codes if "keyboard.type" in c]) == 2  # human pace
    recorded = everything_recorded(agent, llm, chat, fe)
    assert PASSWORD not in recorded  # the typing code echoed it back; that result is never passed on
    # The page echoed it back; the model saw it masked.
    assert "••••" in json.dumps(llm.requests[-1]["messages"], ensure_ascii=False)
    assert "Signed in on waitrose.com." in recorded
    assert not (fe.dir / "logins.json").exists()  # nothing they typed is kept: cookies keep them signed in
    assert await signins.sites(fe, pool.for_account(fe.id)) == ["waitrose.com"]
    raw = (fe.dir / signins.FILE).read_bytes()
    assert b"s3ss10n" not in raw and b"waitrose" not in raw and PASSWORD.encode() not in raw  # encrypted at rest


async def test_on_shared_hosting_the_card_names_the_exact_host(setup, llm, chat, accounts):
    agent, _, _ = setup
    fe = person(accounts)
    card = await start_sign_in(agent, llm, chat, fe, url="https://waitrose-login.herokuapp.com/signin")
    assert card.card["title"] == "Sign in to waitrose-login.herokuapp.com?"
    assert card.card["fields"][0]["value"] == "waitrose-login.herokuapp.com"


async def test_a_declined_sign_in_types_nothing(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    card = await start_sign_in(agent, llm, chat, fe)
    await agent.approval_reply(fe, card.card["id"], "decline")
    await settle(agent)
    assert len(fake.contexts) == 2 and fake.contexts[-1].url.startswith("https://www.waitrose.com")
    assert fake.contexts[-1].fields == {} and "browser_type" not in fake.contexts[-1].calls
    assert "the user stopped it" in json.dumps(llm.requests[-1]["messages"])


async def test_typed_text_never_fills_a_sign_in_card(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    await start_sign_in(agent, llm, chat, fe)
    await agent.inbound(fe, "2: hunter2", topic=agent.session(fe).topic)  # a message in its topic cancels the card
    await settle(agent)
    assert fake.contexts[-1].fields == {}


async def test_only_secure_pages_and_fields_on_the_page(setup, llm, chat, accounts):
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="http://shop.example.com/login")
    llm.call("browser_login")
    llm.call("browser_navigate", url="https://shop.example.com/basket")
    llm.call("browser_login")
    llm.answer("Couldn't.")
    await agent.inbound(fe, "sign in")
    await settle(agent)
    results = [m["content"] for m in llm.requests[-1]["messages"] if m.get("role") == "tool"]
    assert "only works on secure (https) pages" in results[1]
    assert "no sign-in form on this page" in results[3]
    assert not any(m.card for m in chat.sent)


async def test_sign_ins_come_back_only_for_the_same_person_and_can_be_forgotten(setup, llm, chat, accounts):
    agent, pool, fake = setup
    fe, hb = person(accounts), accounts.create("Hb")
    card = await start_sign_in(agent, llm, chat, fe)
    await agent.approval_reply(fe, card.card["id"], "approve", ["waitrose.com", "fe@example.com", PASSWORD])
    await settle(agent)

    await pool.close(fe.id)  # the agent restarting: the connection goes…
    await pool.for_account(fe.id).call("browser_tabs", {"action": "list"})
    assert [c["value"] for c in fake.contexts[-1].cookies] == ["s3ss10n"]  # …the profile stays: still signed in
    await pool.for_account(hb.id).call("browser_tabs", {"action": "list"})
    assert fake.contexts[-1].cookies == []  # never into another person's browser

    assert await signins.sites(fe, pool.for_account(fe.id)) == ["waitrose.com"]
    assert await agent.browser_actions.forget_site(fe, "www.waitrose.com", via="settings")
    assert await signins.sites(fe, pool.for_account(fe.id)) == [] and not (fe.dir / signins.FILE).exists()
    assert fake.profiles[fe.id].cookies == []  # forgotten in the browser itself, its storage too
    assert not await agent.browser_actions.forget_site(fe, "waitrose.com", via="settings")


async def test_show_screenshot_sends_the_page_to_the_persons_chat(setup, llm, chat, accounts):
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("show_screenshot")  # nothing open yet
    llm.call("browser_navigate", url="https://www.fictional-bistro.example/")
    llm.call("show_screenshot", caption="Search results")
    llm.answer("There you go.")
    await agent.inbound(fe, "show me a screenshot of the search")
    await settle(agent)
    results = [m["content"] for m in llm.requests[-1]["messages"] if m.get("role") == "tool"]
    assert "No page is open" in results[0] and "Sent the screenshot" in results[2]
    shots = [m for m in chat.sent if m.image is not None and m.card is None]
    assert len(shots) == 1 and shots[0].text == "Search results" and shots[0].image.b64 == PNG
    assert any(e.get("image") for e in fe.read_transcript() if e["kind"] == "out")


async def test_an_answer_left_on_a_sign_in_page_goes_back_once(setup, llm, chat, accounts):
    agent, _, _ = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.waitrose.com/login")
    llm.answer("Please sign in on the Waitrose page first.")
    llm.call("browser_login")
    await agent.inbound(fe, "add toilet paper to my Waitrose basket")
    card = await chat.next()
    assert card.card and card.card["kind"] == "signin"
    assert "haven't called browser_login" in json.dumps(llm.requests[2]["messages"])
    await agent.approval_reply(fe, card.card["id"], "decline")
    await settle(agent)


WAITROSE_REFUSAL = (
    "I can navigate to the Waitrose website and help you find toilet paper options, but I can't log into your "
    "personal account or add items to your cart. That would require your login credentials, which I shouldn't ask for."
)


async def test_a_cookie_banner_is_closed_with_reject_before_the_sign_in_card(setup, llm, chat, accounts):
    """SPEC §3.4.72-73: left over the page, the card's typing landed on the banner."""
    agent, _, fake = setup
    fe = person(accounts)
    card = await start_sign_in(agent, llm, chat, fe, url="https://www.waitrose.com/login/cookies-ask")
    page = fake.contexts[-1]
    assert not page.banner and "e80" in page.moves  # "Reject all", the mouse there first; never "Allow all"
    seen = json.dumps(llm.requests[1]["messages"])
    assert "cookie banner was over this page" in seen and "Reject all" in seen and "Our Cookies" not in seen
    assert card.card["kind"] == "signin"


def test_what_counts_as_a_cookie_banner():
    banner = '- dialog "Cookies":\n  - text: We use cookies.\n  - button "Accept all" [ref=e1]\n'
    for name in ("Reject all", "Decline", "Necessary only", "Use necessary cookies only", "Only allow essential"):
        assert browser_page.cookie_banner(banner + f'  - button "{name}" [ref=e2] [cursor=pointer]') == ("e2", name)
    for name in ("Accept all", "Manage cookies"):
        assert browser_page.cookie_banner(banner + f'  - button "{name}" [ref=e2]') is None
    assert browser_page.cookie_banner('- button "Decline" [ref=e2]') is None  # no cookies around: not a banner


async def test_a_cookie_banner_past_where_a_long_page_is_cut_is_still_closed(setup, llm, chat, accounts):
    """Seen on evri.com: the banner was the last thing on a long page, cut off before the harness looked."""
    agent, _, fake = setup
    fe = person(accounts)
    await start_sign_in(agent, llm, chat, fe, url="https://www.waitrose.com/login/cookies-ask/long")
    page = fake.contexts[-1]
    assert not page.banner and "e80" in page.moves


async def login(agent, llm, chat, account, url="https://www.waitrose.com/login", answer="Done."):
    llm.call("browser_navigate", url=url)
    llm.call("browser_login")
    llm.answer(answer)
    await agent.inbound(account, "sign in to Waitrose")


async def test_a_one_time_code_is_its_own_card(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    await login(agent, llm, chat, fe, url="https://www.waitrose.com/login/2fa")
    first = await chat.next()
    await agent.approval_reply(fe, first.card["id"], "approve", ["waitrose.com", "fe@example.com", PASSWORD])
    code = await chat.next()
    assert code.card["title"] == "Enter the code for waitrose.com?"
    assert [(f["label"], f["kind"]) for f in code.card["fields"]] == [("Site", "info"), ("Code", "secret")]
    await agent.approval_reply(fe, code.card["id"], "approve", ["waitrose.com", CODE])
    await settle(agent)
    assert fake.contexts[-1].url.endswith("/home") and fake.contexts[-1].fields["e3"] == CODE
    recorded = everything_recorded(agent, llm, chat, fe)
    assert CODE not in recorded and PASSWORD not in recorded


async def test_a_two_step_login_types_the_password_on_the_next_page(setup, llm, chat, accounts):
    agent, _, fake = setup
    fe = person(accounts)
    await login(agent, llm, chat, fe, url="https://www.waitrose.com/login/email-first")
    card = await chat.next()
    await agent.approval_reply(fe, card.card["id"], "approve", ["waitrose.com", "fe@example.com", PASSWORD])
    await settle(agent)
    page = fake.contexts[-1]
    assert page.fields == {"e1": "fe@example.com", "e2": PASSWORD} and page.url.endswith("/home")


# ---- the page's address is the browser's, never its title (SPEC 5.2.50-52, 5.8.3)

LOOKALIKE = "https://accounts.google.com/ Sign in"


async def test_a_title_that_names_another_host_never_names_the_login_card(setup, llm, chat, accounts, monkeypatch):
    """A page titled with another site's address: the card names the host the browser is really on."""
    monkeypatch.setattr(FakeContext, "title", LOOKALIKE)
    agent, _, _ = setup
    fe = person(accounts)
    card = await start_sign_in(agent, llm, chat, fe, url="https://evil.example/login")
    assert card.card["kind"] == "signin"
    assert card.card["title"] == "Sign in to evil.example?"
    assert card.card["fields"][0]["value"] == "evil.example"
    assert "google" not in json.dumps(card.card)


async def test_with_no_page_facts_the_login_card_is_never_shown(setup, llm, chat, accounts, monkeypatch):
    """The browser doesn't run the harness's code: nothing is read from the tab list instead, and nothing asks."""
    real = FakeContext.run_code

    def no_facts(self, code):
        if code == browser_page.FACTS:
            return text_result("Error: the code didn't run", error=True)
        return real(self, code)

    monkeypatch.setattr(FakeContext, "run_code", no_facts)
    agent, _, fake = setup
    fe = person(accounts)
    llm.call("browser_navigate", url="https://www.waitrose.com/login")
    llm.call("browser_login")
    llm.answer("Couldn't.")
    await agent.inbound(fe, "sign in to my Waitrose account")
    await settle(agent)
    assert not any(m.card and m.card["kind"] == "signin" for m in chat.sent)
    results = json.dumps(llm.requests[-1]["messages"])
    assert "address couldn't be read" in results
    assert fake.contexts[-1].fields == {}


class CodeSession:
    """A browser session that runs harness code on a FakeContext."""

    def __init__(self, error: bool = False) -> None:
        self.context, self.error = FakeContext(), error

    async def call(self, name: str, args: dict, timeout: float = 90) -> mt.CallToolResult:
        if self.error:
            return text_result("Error: the code didn't run", error=True)
        return self.context.run_code(args["code"])


async def test_a_check_cards_taps_map_to_the_pages_size_read_in_the_browser():
    """The page's size comes from harness code; the screenshot's size is used only when that code fails."""
    assert await browser_signin.page_size(CodeSession()) == (1280, 813)
    assert await browser_signin.page_size(CodeSession(error=True)) is None
