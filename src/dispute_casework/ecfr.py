"""Paragraphs of one part of the eCFR, each with its ID.

Regulation text is read from the eCFR's rendered HTML, where every paragraph is
a <div id="p-1005.11(c)(2)(i)"> nested inside its parent paragraph. The ID is
that id without "p-".

Supplement I is read from the XML, which is flat: every comment is a <P> whose
number, "1." or "i.", is plain text at its start, and the outline is rebuilt
from the order of those numbers. Comments get IDs such as 1005.11(c)-3 and
1005.11(c)(4)-5.i. A comment that opens two levels at once, "1. Heading. i.
Heading.", takes the deeper one. Every number must follow the one before it at
its level; the three places where the source breaks that order are named below.
"""

import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

from bs4 import BeautifulSoup, Tag

PARSER_VERSION = "1"
LEGAL_STATUS = {"regulation": "binding", "commentary": "official_interpretation"}

# Italic runs are wrapped in ⟨ ⟩ so that the pattern can pick up the italic
# heading that follows a comment number. A few comments carry their number
# inside the italic: "<I>1. Amount received.</I>".
COMMENT = re.compile(
    r"⟨?(?P<designator>\d+|[ivx]+|[A-Z])\.\s+(?:⟨?(?P<heading>[^⟨⟩]+)⟩)?\s*"
)
SECTION_HEADING = re.compile(r"Section (\d+\.\d+)")
ANCHOR_HEADING = re.compile(r"(?:Paragraph )?(\d+(?:\(\w+\))+)")
APPENDIX_HEADING = re.compile(r"Appendix ([A-Z])")
# A heading whose tag was lost in the source sits at the end of the preceding
# paragraph as "…transactions.2>17(b)(3) Same Account Terms, …".
LOST_HEADING_TAG = re.compile(r"\d>(?=\d+\()")
# Two comments printed as one paragraph: "…or confirmation.2. ⟨No disclosures…".
# A citation before an italic, "§ 1005.6. ⟨See also⟩", has a digit before the period.
FUSED_COMMENT = re.compile(r"(?<=[^\d\s]\.)(?=\d+\. ⟨)")
# The only places where the source breaks the outline. Under 32(b)(1) comments 2
# to 7 are printed a second time; the first printing is the text of 85 FR 34870
# (June 5, 2020), which revised that block.
LOST_HEADING_AT = "1005.17(b)(2)"
FUSED_COMMENT_AT = "1005.20(c)(4)"
PRINTED_TWICE_AT = "1005.32(b)(1)"
SUPPLEMENT_TAGS = {"HEAD", "HD1", "HD2", "HD3", "P", "CITA"}
FIRST_DESIGNATOR = {1: "1", 2: "i", 3: "A"}


@dataclass(frozen=True)
class Paragraph:
    paragraph_id: str
    part: str
    section: str
    source: str
    heading_path: tuple[str, ...]
    text: str

    @property
    def legal_status(self) -> str:
        return LEGAL_STATUS[self.source]


def parse_part(xml: bytes, html: bytes) -> list[Paragraph]:
    root = ET.fromstring(xml)
    part = root.attrib["N"]
    paragraphs = list(regulation_paragraphs(part, html))
    for appendix in root.iter("DIV9"):
        if appendix.attrib["N"].startswith("Supplement I"):
            paragraphs.extend(supplement_paragraphs(part, appendix))
    repeated = [
        paragraph_id
        for paragraph_id, count in Counter(p.paragraph_id for p in paragraphs).items()
        if count > 1
    ]
    if repeated:
        raise ValueError(f"paragraph IDs assigned more than once: {repeated}")
    return paragraphs


def regulation_paragraphs(part: str, html: bytes) -> Iterator[Paragraph]:
    for section in BeautifulSoup(html, "html.parser").select("div.section"):
        number = str(section["id"])
        heading = html_text(section.select_one(":scope > h4"))
        # A paragraph directly inside the section has no id of its own.
        for paragraph in section.select(":scope > p:not(.citation)"):
            yield Paragraph(
                paragraph_id=number,
                part=part,
                section=number,
                source="regulation",
                heading_path=(heading,),
                text=html_text(paragraph),
            )
        yield from nested_paragraphs(part, number, section, (heading,))


def nested_paragraphs(
    part: str, section: str, parent: Tag, heading_path: tuple[str, ...]
) -> Iterator[Paragraph]:
    for node in parent.select(":scope > div[id]"):
        paragraph_id = str(node["id"]).removeprefix("p-")
        paragraphs = node.select(":scope > p")
        if len(paragraphs) > 1:
            raise ValueError(
                f"{paragraph_id} holds {len(paragraphs)} paragraphs of its own"
            )
        text = html_text(paragraphs[0] if paragraphs else None)
        if not text:
            raise ValueError(f"{paragraph_id} has no paragraph text")
        designator = html_text(node.select_one(":scope > p > .paragraph-hierarchy"))
        heading = html_text(node.select_one(":scope > p > .paragraph-heading"))
        label = f"{designator} {heading}".strip()
        # "(a) Definition of error —" only introduces the paragraphs below it.
        if text.removeprefix(label).strip(" —"):
            yield Paragraph(
                paragraph_id=paragraph_id,
                part=part,
                section=section,
                source="regulation",
                heading_path=heading_path,
                text=text,
            )
        yield from nested_paragraphs(
            part, section, node, (*heading_path, label) if heading else heading_path
        )


def supplement_paragraphs(part: str, supplement: ET.Element) -> Iterator[Paragraph]:
    supplement_heading = plain_text(supplement.find("HEAD"))
    section = base = section_heading = anchor_heading = ""
    outline: list[str] = []
    outline_headings: list[str] = []
    second_printing: list[str] | None = None
    printed: set[str] = set()
    for kind, text in supplement_items(supplement):
        if kind in ("heading", "recovered heading"):
            if kind == "recovered heading" and base != LOST_HEADING_AT:
                raise ValueError(f"heading recovered from a paragraph under {base}")
            outline, outline_headings, second_printing = [], [], None
            if found := SECTION_HEADING.match(text):
                section = base = found[1]
                section_heading, anchor_heading = text, ""
            elif found := APPENDIX_HEADING.match(text):
                base = f"{part}.{found[1]}"
                section = f"Appendix-{found[1]}-to-Part-{part}"
                section_heading, anchor_heading = text, ""
            elif found := ANCHOR_HEADING.match(text):
                base = f"{part}.{found[1]}"
                anchor_heading = text
            else:
                raise ValueError(f"unrecognised Supplement I heading: {text}")
            continue
        if kind == "split comment" and base != FUSED_COMMENT_AT:
            raise ValueError(f"two comments in one paragraph under {base}")
        matches = leading_designators(text)
        if not matches:
            raise ValueError(f"comment without a designator under {base}")
        number = matches[0]["designator"]
        goes_back = (
            number.isdigit() and bool(outline) and int(number) <= int(outline[0])
        )
        if second_printing is None and goes_back and base == PRINTED_TWICE_AT:
            second_printing = [str(int(number) - 1)]
        if second_printing is not None:
            advance(second_printing, [], matches, base)
            reprinted = f"{base}-{'.'.join(second_printing)}"
            if reprinted not in printed:
                raise ValueError(f"{reprinted} is in the second printing only")
            continue
        inherited = outline_headings[: comment_depth(number) - 1]
        advance(outline, outline_headings, matches, base)
        paragraph_id = f"{base}-{'.'.join(outline)}"
        printed.add(paragraph_id)
        context = (supplement_heading, section_heading, anchor_heading, *inherited)
        yield Paragraph(
            paragraph_id=paragraph_id,
            part=part,
            section=section,
            source="commentary",
            heading_path=tuple(heading for heading in context if heading),
            text=text.replace("⟨", "").replace("⟩", ""),
        )


def supplement_items(supplement: ET.Element) -> Iterator[tuple[str, str]]:
    """Headings and comments in document order, each with how it was found."""
    for element in supplement:
        if element.tag not in SUPPLEMENT_TAGS:
            raise ValueError(f"unexpected <{element.tag}> in Supplement I")
        if element.tag in ("HD1", "HD2", "HD3"):
            yield "heading", plain_text(element)
        elif element.tag == "P":
            comments, *lost_heading = LOST_HEADING_TAG.split(marked_text(element), 1)
            first, *split = FUSED_COMMENT.split(comments)
            yield "comment", first
            for comment in split:
                yield "split comment", comment
            if lost_heading:
                yield "recovered heading", lost_heading[0]


def advance(
    outline: list[str], headings: list[str], matches: list[re.Match[str]], base: str
) -> None:
    """Moves the outline to the comment's designators, each the next at its level."""
    for match in matches:
        designator = match["designator"]
        depth = comment_depth(designator)
        if depth > len(outline) + 1:
            raise ValueError(f"{designator} skips a level after {outline} under {base}")
        expected = (
            next_designator(outline[depth - 1])
            if depth <= len(outline)
            else FIRST_DESIGNATOR[depth]
        )
        if designator != expected:
            raise ValueError(f"{designator} does not follow {outline} under {base}")
        outline[depth - 1 :] = [designator]
        headings[depth - 1 :] = [
            f"{designator}. {match['heading']}" if match["heading"] else ""
        ]


def next_designator(designator: str) -> str:
    if designator.isdigit():
        return str(int(designator) + 1)
    if designator.islower():
        return roman(1 + next(n for n in range(1, 40) if roman(n) == designator))
    return chr(ord(designator) + 1)


def roman(number: int) -> str:
    """Lowercase roman numeral below 40, as Supplement I numbers its sub-comments."""
    tens, units = divmod(number, 10)
    return (
        "x" * tens + ("", "i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix")[units]
    )


def comment_depth(designator: str) -> int:
    """Comment 1. is depth 1, then i., then A."""
    if designator.isdigit():
        return 1
    return 2 if designator.islower() else 3


def leading_designators(marked: str) -> list[re.Match[str]]:
    matches = []
    position = 0
    while match := COMMENT.match(marked, position):
        matches.append(match)
        position = match.end()
    return matches


def marked_text(element: ET.Element) -> str:
    parts = [element.text or ""]
    for child in element:
        parts += ["⟨", "".join(child.itertext()), "⟩", child.tail or ""]
    return " ".join("".join(parts).split())


def plain_text(element: ET.Element | None) -> str:
    if element is None:
        raise ValueError("heading element missing")
    return " ".join("".join(element.itertext()).split())


def html_text(tag: Tag | None) -> str:
    return " ".join(tag.get_text().split()) if tag else ""
