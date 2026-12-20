"""
Turns the text of an editable site page into safe HTML for the page itself.

Pages may be written in HTML or as plain text. HTML is rebuilt from an
allow-list, so scripts, event handlers and unsafe link targets never reach the
page, and every opened element is closed again.
"""

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

ALLOWED = {"h1", "h2", "h3", "h4", "p", "br", "hr", "ul", "ol", "li", "strong", "b", "em", "i", "a", "div", "span",
           "section", "table", "thead", "tbody", "tr", "th", "td"}
VOID = {"br", "hr"}
DROPPED = {"script", "style", "template", "iframe", "object", "noscript", "svg", "math"}  # with everything inside
IS_HTML = re.compile(r"</?(h[1-4]|p|ul|ol|li|div|br|a|strong|section|table)\b[^>]*>", re.I)
FIRST_HEADING = re.compile(r"\A\s*<h1\b[^>]*>.*?</h1>", re.S)


def _safe_href(value: str) -> bool:
    # browsers ignore control characters and blanks inside "java script:"
    cleaned = re.sub(r"[\x00-\x20]", "", value)
    try:
        return urlsplit(cleaned).scheme.lower() in ("", "http", "https", "mailto", "tel")
    except ValueError:
        return False


class _Cleaner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.open: list[str] = []
        self.dropping: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self.dropping or tag in DROPPED:
            if tag in DROPPED:
                self.dropping.append(tag)
            return
        if tag not in ALLOWED:
            return
        given = {name: value or "" for name, value in attrs}
        kept = {"class": given["class"]} if "class" in given else {}
        if tag == "a" and "href" in given and _safe_href(given["href"]):
            kept["href"] = given["href"]
            kept["class"] = (kept.get("class", "") + " underline").strip()
        self.out.append("<" + tag + "".join(f' {name}="{html.escape(value)}"' for name, value in kept.items()) + ">")
        if tag not in VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag not in DROPPED:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.dropping:
            if tag in self.dropping:
                while self.dropping.pop() != tag:
                    pass
            return
        if tag in self.open:
            while True:
                last = self.open.pop()
                self.out.append(f"</{last}>")
                if last == tag:
                    break

    def handle_data(self, data):
        if not self.dropping:
            self.out.append(html.escape(data, quote=False))


def to_html(text: str) -> str:
    if not IS_HTML.search(text):
        paragraphs = (p.strip() for p in re.split(r"\n\s*\n", text.replace("\r\n", "\n")))
        return "\n".join("<p>" + html.escape(p, quote=False).replace("\n", "<br>") + "</p>" for p in paragraphs if p)
    cleaner = _Cleaner()
    cleaner.feed(text)
    cleaner.close()
    result = "".join(cleaner.out) + "".join(f"</{tag}>" for tag in reversed(cleaner.open))
    return FIRST_HEADING.sub("", result, count=1)  # the page already shows its title above the content
