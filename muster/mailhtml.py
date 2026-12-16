"""The HTML of a message, made safe to display.

The indexed text of an email is not the email. It is deliberately mangled for
retrieval — links reduced to bare domains, quoted replies removed, navigation
flattened into prose — which is right for a ranker and wrong for a reader, who
gets a wall of "spotify.com spotify.com spotify.com" where a message used to be.

The original is still in the blob store, so the message can be shown as it was
sent. What it cannot be is trusted: an email body is arbitrary HTML from a
stranger. Everything executable comes out here, before it reaches a webview.

Remote images are dropped rather than blocked at load time. A tracking pixel
that fails to load has still been asked for, and asking is the whole point of
one; a reader should not have to rely on a network policy to avoid telling a
marketer they opened their mail six months later.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Elements that execute, navigate, or load. None of them belong in a message
# being read inside an application.
DANGEROUS_TAGS = (
    "script", "style", "iframe", "frame", "frameset", "object", "embed",
    "applet", "form", "input", "button", "select", "textarea", "link",
    "meta", "base", "noscript", "svg", "math", "video", "audio", "template",
)

# Anything that runs on an event, plus the attributes that fetch.
EVENT_ATTR = re.compile(r"^on", re.I)
LINK_ATTRS = ("href",)
SAFE_SCHEMES = ("http:", "https:", "mailto:", "tel:", "cid:", "#")
# Fetched without anybody clicking, so only what the message itself carries.
LOADING_ATTRS = ("src", "background", "poster", "lowsrc", "dynsrc")
CARRIED = ("cid:", "data:image/")
# No safe form worth parsing for: a list of URLs, a beacon sent on click, and
# two that submit a form there no longer is.
DROPPED_ATTRS = ("srcset", "ping", "action", "formaction", "imagesrcset")
# Everything in CSS that can fetch. A backslash can spell any of them.
STYLE_FETCHES = re.compile(r"url\s*\(|image-set|image\s*\(|src\s*\(|@import|\\", re.I)


@dataclass
class Rendered:
    html: str
    images_removed: int = 0
    # False when the message had no HTML part and the caller should fall back.
    is_html: bool = True


def _lxml():
    from lxml import html as lxml_html

    return lxml_html


def extract_html_part(raw: bytes) -> str | None:
    """The best HTML body in a message, or None if it is plain text only."""
    import email
    import email.policy

    try:
        message = email.message_from_bytes(raw, policy=email.policy.default)
    except Exception as exc:  # noqa: BLE001 — an unparseable message is not fatal
        log.warning("cannot parse message for display: %s", exc)
        return None

    try:
        part = message.get_body(preferencelist=("html",))
    except Exception:  # noqa: BLE001 — malformed multiparts raise here
        part = None
    if part is None:
        return None
    try:
        return part.get_content()
    except Exception as exc:  # noqa: BLE001 — bad charset, truncated base64
        log.warning("cannot decode html part: %s", exc)
        return None


def sanitise(source: str) -> Rendered:
    """Strip everything that executes, navigates on its own, or phones home."""
    lxml_html = _lxml()
    if not source or not source.strip():
        return Rendered(html="", is_html=False)

    try:
        # Bytes with the encoding pinned: a str that opens with an <?xml
        # encoding="…"?> line is refused. A whole document, so there is always a
        # root to remove things from.
        parser = lxml_html.HTMLParser(encoding="utf-8", recover=True, remove_comments=True)
        tree = lxml_html.document_fromstring(
            source.encode("utf-8", errors="replace"), parser=parser
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("cannot parse message html: %s", exc)
        return Rendered(html="", is_html=False)

    # A list: dropping an element while walking the tree ends the walk inside
    # the piece that was dropped, and everything after it went unexamined.
    for element in list(tree.iter()):
        tag = element.tag if isinstance(element.tag, str) else ""
        if tag.lower() in DANGEROUS_TAGS and element.getparent() is not None:
            # drop_tree, not drop_tag: the contents of a <script> are the
            # dangerous part, and keeping them would paste code into the body.
            element.drop_tree()

    images_removed = 0
    for element in list(tree.iter()):
        if not isinstance(element.tag, str):
            continue
        beacon = False
        for name, value in list(element.attrib.items()):
            attr = name.lower()
            cleaned = re.sub(r"[\x00-\x20]+", "", value or "").lower()
            if EVENT_ATTR.match(attr) or attr in DROPPED_ATTRS:
                del element.attrib[name]
            elif attr in LINK_ATTRS and not cleaned.startswith(SAFE_SCHEMES):
                del element.attrib[name]
            elif attr in LOADING_ATTRS and not cleaned.startswith(CARRIED):
                del element.attrib[name]
                beacon = beacon or bool(cleaned)
            elif attr == "style" and STYLE_FETCHES.search(value or ""):
                # The declaration that fetches, not the rest of the styling.
                kept = [
                    part for part in value.split(";")
                    if part.strip() and not STYLE_FETCHES.search(part)
                ]
                element.set(name, ";".join(kept))
                beacon = True
        if beacon:
            images_removed += 1
            # An <img> with nothing to show is only an empty box.
            if element.tag.lower() == "img":
                element.drop_tree()

    # Links open outside; a message must never be able to replace the view it is
    # being read in.
    for anchor in tree.iter("a"):
        anchor.set("target", "_blank")
        anchor.set("rel", "noopener noreferrer nofollow")

    body = tree.find("body")
    html = lxml_html.tostring(
        body if body is not None else tree, encoding="unicode", method="html"
    )
    return Rendered(html=html, images_removed=images_removed, is_html=True)


def render(raw: bytes) -> Rendered:
    """A message's HTML body, safe to hand to a webview."""
    source = extract_html_part(raw)
    if source is None:
        return Rendered(html="", is_html=False)
    return sanitise(source)
