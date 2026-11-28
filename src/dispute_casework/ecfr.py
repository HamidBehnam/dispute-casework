"""Paragraphs of one part of the eCFR, each with its ID.

Regulation text is read from the eCFR's rendered HTML, where every paragraph is
a <div id="p-1005.11(c)(2)(i)"> nested inside its parent paragraph. The ID is
that id without "p-".

The appendices are read from the same file. Appendix A repeats its paragraph ids
under every model form, so its IDs join the appendix id, the form number and the
designator: Appendix-A-to-Part-1005:A-2(a). Appendix C's paragraphs are numbered
by their headings: Appendix-C-to-Part-1005:1.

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
from dataclasses import dataclass, replace

from bs4 import BeautifulSoup, Tag

PARSER_VERSION = "2"
LEGAL_STATUS = {
    "regulation": "binding",
    "commentary": "official_interpretation",
    "procedure": "no_legal_force",
}
# Who may read a record, by source. Part 1005's text is public; a procedure's
# label is reviewed with its file, so procedures have no entry here.
ACCESS_LABEL = {"regulation": "public", "commentary": "public", "appendix": "public"}
# Use of the model clauses protects an institution from liability (Supplement I,
# Appendix A comment 2); Appendix C is codified text like the sections.
APPENDIX_LEGAL_STATUS = {
    "Appendix-A-to-Part-1005": "model_form",
    "Appendix-C-to-Part-1005": "binding",
}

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
FORM_NUMBER = re.compile(r"(A-\d+(?:\([a-z]\))?)\s*—")
# The forms listed only in Appendix A's table of contents, A-9 and A-10(a) to (f),
# have their images printed untitled, in table-of-contents order, inside A-8.
UNTITLED_IMAGES_IN = "A-8"


@dataclass(frozen=True)
class Paragraph:
    paragraph_id: str
    part: str
    section: str
    source: str
    heading_path: tuple[str, ...]
    text: str
    images: tuple[str, ...] = ()

    @property
    def legal_status(self) -> str:
        if self.source == "appendix":
            return APPENDIX_LEGAL_STATUS[self.section]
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
    document = BeautifulSoup(html, "html.parser")
    sections = document.select("div.section")
    if not sections:
        raise ValueError("the rendered file has no div.section")
    for section in sections:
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
    for appendix in document.select("div.appendix"):
        if not str(appendix["id"]).startswith("Supplement"):
            yield from appendix_paragraphs(part, appendix)


def appendix_paragraphs(part: str, appendix: Tag) -> list[Paragraph]:
    """The records of one appendix, read from its children in document order.

    A heading printed after the form bodies (A-30 onward) opens a record that the
    following text and images join; so does an Appendix C heading.
    """
    appendix_id = str(appendix["id"])
    title = form = form_title = ""
    contents: dict[str, str] = {}
    printed_forms: set[str] = set()
    records: list[Paragraph] = []
    open_record = False
    untitled_images: list[str] = []
    headings = 0

    def add(paragraph_id: str, heading_path: tuple[str, ...], text: str) -> None:
        records.append(
            Paragraph(
                paragraph_id=f"{appendix_id}:{paragraph_id}",
                part=part,
                section=appendix_id,
                source="appendix",
                heading_path=tuple(heading for heading in heading_path if heading),
                text=text,
            )
        )

    for child in appendix.find_all(recursive=False):
        classes: list[str] = child.get_attribute_list("class")
        text = html_text(child)
        form_heading = child.select_one(":scope > p.hd1-paragraph")
        if child.name == "h4":
            title = text
        elif "flush-paragraph-2" in classes:
            if found := FORM_NUMBER.match(text):
                contents[found[1]] = text
        elif child.name == "div" and form_heading:
            open_record = False
            form_title = html_text(form_heading)
            form = found[1] if (found := FORM_NUMBER.match(form_title)) else ""
            printed_forms.add(form)
            body = child.select(":scope > p:not(.hd1-paragraph)")
            if form and body:
                add(form, (title, form_title), joined(body))
            if images := image_links(child):
                if form != UNTITLED_IMAGES_IN:
                    raise ValueError(f"untitled image under {form_title}")
                untitled_images = images
        elif child.name == "div":
            open_record = False
            for designator, path, clause in appendix_clauses(
                appendix_id, child, (title, form_title)
            ):
                add(f"{form}{designator}", path, clause)
        elif "flush-paragraph-1" in classes and (found := FORM_NUMBER.match(text)):
            form, form_title, open_record = found[1], text, True
            printed_forms.add(form)
            add(form, (title,), text)
        elif "hd2-paragraph" in classes:
            headings += 1
            form_title, open_record = text, True
            add(str(headings), (title, text), "")
        elif open_record and child.name == "a" and child.find("img"):
            linked = (*records[-1].images, str(child["href"]))
            records[-1] = replace(records[-1], images=linked)
        elif open_record and child.name == "p" and "citation" not in classes:
            records[-1] = replace(
                records[-1], text=f"{records[-1].text} {text}".strip()
            )
        elif "citation" not in classes:
            raise ValueError(f"unexpected <{child.name}> in {appendix_id}: {text[:40]}")
    toc_only = [number for number in contents if number not in printed_forms]
    if len(toc_only) != len(untitled_images):
        raise ValueError(
            f"{len(toc_only)} forms only in the contents of {appendix_id} and "
            f"{len(untitled_images)} untitled images under {UNTITLED_IMAGES_IN}"
        )
    for number, image in zip(toc_only, untitled_images, strict=True):
        add(number, (title,), contents[number])
        records[-1] = replace(records[-1], images=(image,))
    return records


def appendix_clauses(
    appendix_id: str, node: Tag, heading_path: tuple[str, ...]
) -> Iterator[tuple[str, tuple[str, ...], str]]:
    """Designator, heading path and text of a model-form clause and its sub-clauses.

    A clause's own paragraphs, such as a bracketed instruction after the clause,
    are one text.
    """
    designator = str(node["id"]).removeprefix(f"p-{appendix_id}")
    paragraphs = node.select(":scope > p")
    text = joined(paragraphs)
    if not text:
        raise ValueError(f"{appendix_id} {designator} has no paragraph text")
    if image_links(node):
        raise ValueError(f"untitled image under {appendix_id} {designator}")
    designator_text = html_text(node.select_one(":scope > p > .paragraph-hierarchy"))
    heading = html_text(node.select_one(":scope > p > .paragraph-heading"))
    label = f"{designator_text} {heading}".strip()
    if text.removeprefix(label).strip(" —"):
        yield designator, heading_path, text
    below = (*heading_path, label) if heading else heading_path
    for child in node.select(":scope > div[id]"):
        yield from appendix_clauses(appendix_id, child, below)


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


def joined(paragraphs: list[Tag]) -> str:
    return " ".join(html_text(paragraph) for paragraph in paragraphs).strip()


def image_links(node: Tag) -> list[str]:
    return [str(link["href"]) for link in node.find_all("a") if link.find("img")]


def plain_text(element: ET.Element | None) -> str:
    if element is None:
        raise ValueError("heading element missing")
    return " ".join("".join(element.itertext()).split())


def html_text(tag: Tag | None) -> str:
    return " ".join(tag.get_text().split()) if tag else ""
