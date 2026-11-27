from collections import Counter

import pytest

from dispute_casework.corpus import SNAPSHOT_DIR
from dispute_casework.ecfr import Paragraph, parse_part

SUPPLEMENT_HEADING = "Supplement I to Part 1005—Official Interpretations"


def mark(designator: str) -> str:
    return (
        '<span class="paragraph-hierarchy"><span class="paren">(</span>'
        f'{designator}<span class="paren">)</span></span>'
    )


def heading(text: str) -> str:
    return f'<em class="paragraph-heading">{text}</em>'


def node(node_id: str, paragraph: str, *children: str) -> str:
    return f'<div id="{node_id}"><p>{paragraph}</p>{"".join(children)}</div>'


def section(number: str, *content: str) -> str:
    return (
        f'<div class="section" id="{number}"><h4>§ {number} Title.</h4>'
        f"{''.join(content)}</div>"
    )


def parse(
    sections: str = "", supplement: str = "", appendices: str = ""
) -> list[Paragraph]:
    return parse_part(
        '<DIV5 N="1005"><DIV9 N="Supplement I to Part 1005">'
        f"<HEAD>{SUPPLEMENT_HEADING}</HEAD>{supplement}</DIV9></DIV5>".encode(),
        f'<div class="part" id="part-1005">{sections or section("1005.1")}'
        f"{appendices}</div>".encode(),
    )


APPENDIX_A = "Appendix-A-to-Part-1005"


def appendix(letter: str, *children: str) -> str:
    return (
        f'<div class="appendix" id="Appendix-{letter}-to-Part-1005">'
        f"<h4>Appendix {letter} to Part 1005—Title</h4>{''.join(children)}</div>"
    )


def form(title: str, *body: str) -> str:
    paragraphs = "".join(f"<p>{text}</p>" for text in body)
    return (
        f'<div id="p-{APPENDIX_A}"><p class="hd1-paragraph">{title}</p>'
        f"{paragraphs}</div>"
    )


def clause(designator: str, *paragraphs: str) -> str:
    return (
        f'<div id="p-{APPENDIX_A}{designator}">'
        f"{''.join(f'<p>{text}</p>' for text in paragraphs)}</div>"
    )


def image(name: str) -> str:
    return f'<a href="https://img.example/{name}.png"><img src="{name}"></a>'


def contents(*lines: str) -> str:
    return "".join(f'<p class="flush-paragraph-2">{line}</p>' for line in lines)


def ids(paragraphs: list[Paragraph]) -> list[str]:
    return [paragraph.paragraph_id for paragraph in paragraphs]


def test_regulation_id_is_the_node_id_without_its_prefix() -> None:
    paragraphs = parse(
        section(
            "1005.11",
            node(
                "p-1005.11(a)",
                f"{mark('a')} First.",
                node("p-1005.11(a)(1)", f"{mark('1')} Second."),
            ),
            node("p-as-the-file-has-it", f"{mark('b')} Third."),
        )
    )
    assert ids(paragraphs) == ["1005.11(a)", "1005.11(a)(1)", "as-the-file-has-it"]
    assert {paragraph.section for paragraph in paragraphs} == {"1005.11"}


def test_text_of_a_node_leaves_out_the_paragraphs_below_it() -> None:
    paragraphs = parse(
        section(
            "1005.6",
            node(
                "p-1005.6(a)",
                f"{mark('a')}  The consumer is liable\n if:",
                node("p-1005.6(a)(1)", f"{mark('1')} A device was used."),
            ),
        )
    )
    assert [paragraph.text for paragraph in paragraphs] == [
        "(a) The consumer is liable if:",
        "(1) A device was used.",
    ]


def test_node_with_only_designator_and_heading_gives_its_heading_to_its_children() -> (
    None
):
    paragraphs = parse(
        section(
            "1005.11",
            node(
                "p-1005.11(a)",
                f"{mark('a')} {heading('Definition of error')} —",
                node(
                    "p-1005.11(a)(1)",
                    f"{mark('1')} {heading('Covered.')}  The term means:",
                    node("p-1005.11(a)(1)(i)", f"{mark('i')} A first kind;"),
                ),
            ),
            node("p-1005.11(b)", f"{mark('b')} {heading('Notice.')} Text."),
        )
    )
    assert ids(paragraphs) == ["1005.11(a)(1)", "1005.11(a)(1)(i)", "1005.11(b)"]
    assert [paragraph.heading_path for paragraph in paragraphs] == [
        ("§ 1005.11 Title.", "(a) Definition of error"),
        ("§ 1005.11 Title.", "(a) Definition of error", "(1) Covered."),
        ("§ 1005.11 Title.",),
    ]
    assert paragraphs[0].text == "(1) Covered. The term means:"


def test_node_with_only_a_designator_adds_nothing_to_the_heading_path() -> None:
    paragraphs = parse(
        section(
            "1005.2",
            node(
                "p-1005.2(a)",
                mark("a"),
                node("p-1005.2(a)(1)", f"{mark('1')} “Access device” means a card."),
            ),
        )
    )
    assert ids(paragraphs) == ["1005.2(a)(1)"]
    assert paragraphs[0].heading_path == ("§ 1005.2 Title.",)
    assert paragraphs[0].text == "(1) “Access device” means a card."


def test_paragraph_directly_inside_a_section_takes_the_section_id() -> None:
    paragraphs = parse(
        section(
            "1005.2",
            "<p>For this part:</p>",
            node("p-1005.2(a)", f"{mark('a')} Text."),
            '<p class="citation">[76 FR 81023, Dec. 27, 2011]</p>',
        )
    )
    assert ids(paragraphs) == ["1005.2", "1005.2(a)"]
    assert paragraphs[0].text == "For this part:"


def test_node_without_paragraph_text_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"1005.2\(a\) has no paragraph text"):
        parse(section("1005.2", '<div id="p-1005.2(a)"></div>'))


def test_node_with_two_paragraphs_of_its_own_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"1005.2\(a\) holds 2 paragraphs of its own"):
        parse(
            section(
                "1005.2",
                '<div id="p-1005.2(a)"><p>(a) First.</p><p>Second.</p></div>',
            )
        )


def test_id_seen_twice_is_rejected() -> None:
    with pytest.raises(ValueError, match="more than once"):
        parse(
            section(
                "1005.2",
                node("p-1005.2(a)", f"{mark('a')} Text."),
                node("p-1005.2(a)", f"{mark('a')} Other text."),
            )
        )


def test_regulation_text_is_binding() -> None:
    (paragraph,) = parse(section("1005.13", node("p-1005.13(a)", "(a) Text.")))
    assert (paragraph.source, paragraph.legal_status) == ("regulation", "binding")


def test_supplement_anchors_and_comment_levels() -> None:
    paragraphs = parse(
        supplement=(
            "<HD1>Section 1005.11 Procedures</HD1>"
            "<HD2>11(c) Time Limits</HD2>"
            "<P>1. <I>Notice.</I> Text.</P>"
            "<P>2. <I>Examples.</I> Text:</P>"
            "<P>i. First.</P>"
            "<P>A. Detail.</P>"
            "<P>ii. Second.</P>"
            "<HD2>Paragraph 11(c)(2)(i)</HD2>"
            "<P>1. <I>Compliance.</I> Text.</P>"
        )
    )
    assert ids(paragraphs) == [
        "1005.11(c)-1",
        "1005.11(c)-2",
        "1005.11(c)-2.i",
        "1005.11(c)-2.i.A",
        "1005.11(c)-2.ii",
        "1005.11(c)(2)(i)-1",
    ]
    assert paragraphs[3].heading_path == (
        SUPPLEMENT_HEADING,
        "Section 1005.11 Procedures",
        "11(c) Time Limits",
        "2. Examples.",
    )
    assert {paragraph.section for paragraph in paragraphs} == {"1005.11"}
    assert {paragraph.source for paragraph in paragraphs} == {"commentary"}
    assert {paragraph.legal_status for paragraph in paragraphs} == {
        "official_interpretation"
    }


def test_supplement_section_headings_at_any_heading_level() -> None:
    paragraphs = parse(
        supplement=(
            "<HD1>Section 1005.30—Definitions</HD1>"
            "<P>1. Directly under the section.</P>"
            "<HD3>Section 1005.18—Prepaid Accounts</HD3>"
            "<HD3>18(a) Coverage</HD3>"
            "<P>1. Text.</P>"
            "<HD2>Section 1005.19 Posting</HD2>"
            "<HD2>19(b)(1) Submission</HD2>"
            "<P>1. Text.</P>"
            "<HD1>Appendix A—Model Forms</HD1>"
            "<P>1. Text.</P>"
        )
    )
    assert ids(paragraphs) == [
        "1005.30-1",
        "1005.18(a)-1",
        "1005.19(b)(1)-1",
        "1005.A-1",
    ]
    assert paragraphs[-1].section == "Appendix-A-to-Part-1005"


def test_comment_opening_two_levels_and_number_inside_the_italic() -> None:
    paragraphs = parse(
        supplement=(
            "<HD1>Section 1005.17 Overdrafts</HD1>"
            "<HD2>17(b) Opt-In</HD2>"
            "<P>1. <I>Scope.</I> i. <I>Institutions.</I> Text.</P>"
            "<P>ii. <I>Coding.</I> Text.</P>"
            "<P><I>2. Amount received.</I> Text.</P>"
        )
    )
    assert ids(paragraphs) == [
        "1005.17(b)-1.i",
        "1005.17(b)-1.ii",
        "1005.17(b)-2",
    ]
    assert paragraphs[1].heading_path[-1] == "1. Scope."
    assert paragraphs[2].text == "2. Amount received. Text."


def test_heading_that_lost_its_tag_is_recovered() -> None:
    paragraphs = parse(
        supplement=(
            "<HD1>Section 1005.17 Overdrafts</HD1>"
            "<HD2>17(b)(2) Conditioning</HD2>"
            "<P>1. Text.2&gt;17(b)(3) Same Terms</P>"
            "<P>1. Other text.</P>"
        )
    )
    assert ids(paragraphs) == ["1005.17(b)(2)-1", "1005.17(b)(3)-1"]
    assert paragraphs[0].text == "1. Text."
    assert paragraphs[1].heading_path[-1] == "17(b)(3) Same Terms"


PRINTED_TWICE = (
    "<HD1>Section 1005.32 Estimates</HD1>"
    "<HD2>32(b)(1) Exceptions</HD2>"
    "<P>1. First printing.</P>"
    "<P>2. First printing.</P>"
    "<P>i. First printing.</P>"
    "<P>3. First printing.</P>"
    "<P>2. Second printing.</P>"
    "<P>i. Second printing.</P>"
    "<P>3. Second printing.</P>"
)


def test_comments_printed_twice_keep_the_first_printing() -> None:
    paragraphs = parse(supplement=PRINTED_TWICE)
    assert ids(paragraphs) == [
        "1005.32(b)(1)-1",
        "1005.32(b)(1)-2",
        "1005.32(b)(1)-2.i",
        "1005.32(b)(1)-3",
    ]
    assert {paragraph.text.split(". ", 1)[1] for paragraph in paragraphs} == {
        "First printing."
    }


def test_a_comment_in_the_second_printing_only_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"1005.32\(b\)\(1\)-4 is in the second"):
        parse(supplement=PRINTED_TWICE + "<P>4. Second printing.</P>")


def test_a_number_going_back_elsewhere_is_rejected() -> None:
    with pytest.raises(ValueError, match=r"1 does not follow \['3'\]"):
        parse(
            supplement=(
                "<HD1>Section 1005.11 Procedures</HD1>"
                "<HD2>11(c) Time Limits</HD2>"
                "<P>1. Text.</P><P>2. Text.</P><P>3. Text.</P><P>1. Text.</P>"
            )
        )


@pytest.mark.parametrize(
    ("comments", "refused"),
    [
        ("<P>1. a.</P><P>3. b.</P>", "3 does not follow"),
        ("<P>1. a.</P><P>i. b.</P><P>iii. c.</P>", "iii does not follow"),
        ("<P>1. a.</P><P>ii. b.</P>", "ii does not follow"),
        ("<P>1. a.</P><P>i. b.</P><P>B. c.</P>", "B does not follow"),
        ("<P>2. a.</P>", "2 does not follow"),
        ("<P>1. a.</P><P>A. b.</P>", "A skips a level"),
    ],
)
def test_a_designator_that_does_not_follow_its_predecessor_is_rejected(
    comments: str, refused: str
) -> None:
    with pytest.raises(ValueError, match=refused):
        parse(supplement="<HD1>Section 1005.11 X</HD1><HD2>11(c) Y</HD2>" + comments)


def test_roman_designators_follow_past_ten() -> None:
    romans = "i ii iii iv v vi vii viii ix x xi".split()
    paragraphs = parse(
        supplement="<HD1>Section 1005.11 X</HD1><HD2>11(c) Y</HD2><P>1. a.</P>"
        + "".join(f"<P>{numeral}. t.</P>" for numeral in romans)
    )
    assert ids(paragraphs)[-1] == "1005.11(c)-1.xi"


def test_a_heading_recovered_elsewhere_is_rejected() -> None:
    with pytest.raises(ValueError, match="heading recovered from a paragraph"):
        parse(
            supplement=(
                "<HD1>Section 1005.17 Overdrafts</HD1>"
                "<HD2>17(c) Other</HD2>"
                "<P>1. Text.2&gt;17(d) Same Terms</P>"
            )
        )


def test_two_comments_in_one_paragraph_elsewhere_are_rejected() -> None:
    with pytest.raises(ValueError, match="two comments in one paragraph"):
        parse(
            supplement=(
                "<HD1>Section 1005.20 Gift Cards</HD1>"
                "<HD2>20(c)(3) Other</HD2>"
                "<P>1. <I>One.</I> On the code.2. <I>Two.</I> Not needed.</P>"
            )
        )


def test_an_unknown_element_in_the_supplement_is_rejected() -> None:
    with pytest.raises(ValueError, match="unexpected <GPOTABLE>"):
        parse(supplement="<HD1>Section 1005.11 X</HD1><GPOTABLE>t</GPOTABLE>")


def test_supplement_heading_of_an_unknown_form_is_rejected() -> None:
    with pytest.raises(ValueError, match="unrecognised"):
        parse(supplement="<HD1>General Notes</HD1><P>1. Text.</P>")


def test_two_comments_printed_as_one_paragraph_are_split() -> None:
    paragraphs = parse(
        supplement=(
            "<HD1>Section 1005.20 Gift Cards</HD1>"
            "<HD2>20(c)(4) Disclosures</HD2>"
            "<P>1. <I>Non-physical cards.</I> On the code or confirmation.2. "
            "<I>No disclosures.</I> Not needed. <I>See also</I> comment 20(c)(2)-2.</P>"
        )
    )
    assert ids(paragraphs) == ["1005.20(c)(4)-1", "1005.20(c)(4)-2"]
    assert [paragraph.text for paragraph in paragraphs] == [
        "1. Non-physical cards. On the code or confirmation.",
        "2. No disclosures. Not needed. See also comment 20(c)(2)-2.",
    ]


def test_citation_followed_by_see_also_is_not_split() -> None:
    (paragraph,) = parse(
        supplement=(
            "<HD1>Section 1005.7 Initial Disclosures</HD1>"
            "<HD2>7(b)(1) Liability</HD2>"
            "<P>1. <I>Change of address.</I> Liability under § 1005.6. "
            "<I>See also</I> § 1005.6(a).</P>"
        )
    )
    assert paragraph.paragraph_id == "1005.7(b)(1)-1"
    assert paragraph.text.endswith("under § 1005.6. See also § 1005.6(a).")


def test_snapshot_yields_one_unique_id_per_paragraph() -> None:
    paragraphs = parse_part(
        (SNAPSHOT_DIR / "part-1005.xml").read_bytes(),
        (SNAPSHOT_DIR / "part-1005.html").read_bytes(),
    )
    assert Counter(paragraph.source for paragraph in paragraphs) == {
        "regulation": 741,
        "commentary": 1001,
        "appendix": 84,
    }
    assert len(set(ids(paragraphs))) == 1826
    assert len({paragraph.section for paragraph in paragraphs}) == 29
    by_id = {paragraph.paragraph_id: paragraph for paragraph in paragraphs}
    assert by_id["1005.11(c)(2)(i)(A)"].heading_path == (
        "§ 1005.11 Procedures for resolving errors.",
        "(c) Time limits and extent of investigation",
        "(2) Forty-five day period.",
    )
    assert by_id["1005.2(i)"].text.startswith("(i) “Financial institution”")
    assert by_id["1005.2(b)(3)(i)(D)(1)"].text.startswith("(1) That is issued")
    assert by_id["1005.11(c)(4)-5.i"].text.startswith("i. The ACH transaction")
    assert by_id["1005.20(c)(4)-2"].text.startswith("2. No disclosures on")
    assert {"1005.2", "1005.30", "1005.35", "1005.17(b)(3)-1"} <= by_id.keys()
    assert by_id[f"{APPENDIX_A}:A-3(a)(1)"].text == (
        "(1) Tell us your name and account number (if any)."
    )
    assert by_id[f"{APPENDIX_A}:A-9"].images == (
        "https://img.federalregister.gov/ER27DE11.000/ER27DE11.000_original_size.png",
    )
    assert by_id[f"{APPENDIX_A}:A-8"].images == ()
    assert by_id["Appendix-C-to-Part-1005:1"].legal_status == "binding"
    assert {
        paragraph.legal_status
        for paragraph in paragraphs
        if paragraph.section == APPENDIX_A and paragraph.source == "appendix"
    } == {"model_form"}


def test_every_regulation_id_is_an_id_of_the_ecfr_file_verbatim() -> None:
    html = (SNAPSHOT_DIR / "part-1005.html").read_text(encoding="utf-8")
    regulation = [
        paragraph
        for paragraph in parse_part(
            (SNAPSHOT_DIR / "part-1005.xml").read_bytes(), html.encode()
        )
        if paragraph.source == "regulation"
    ]
    assert len(regulation) == 741
    for paragraph in regulation:
        assert (
            f'<div id="p-{paragraph.paragraph_id}">' in html
            or f'<div class="section" id="{paragraph.paragraph_id}">' in html
        )


def test_appendix_a_ids_join_the_form_number_and_the_designator() -> None:
    paragraphs = parse(
        appendices=appendix(
            "A",
            form("A-1—Model Clauses (§ 1005.5)"),
            clause("(a)", "(a) Cards. Text."),
            form("A-2—Model Clauses (§ 1005.7)"),
            clause("(a)", "(a) Liability. Text.", "[Add instructions here.]"),
        )
    )
    assert ids(paragraphs) == [f"{APPENDIX_A}:A-1(a)", f"{APPENDIX_A}:A-2(a)"]
    assert paragraphs[1].text == "(a) Liability. Text. [Add instructions here.]"
    assert paragraphs[1].heading_path[-1] == "A-2—Model Clauses (§ 1005.7)"
    assert {paragraph.section for paragraph in paragraphs} == {APPENDIX_A}
    assert {paragraph.legal_status for paragraph in paragraphs} == {"model_form"}


def test_a_form_printed_in_its_heading_division_is_one_record() -> None:
    (paragraph,) = parse(
        appendices=appendix("A", form("A-4—Model Form (§ 1005.14)", "ALL QUESTIONS"))
    )
    assert (paragraph.paragraph_id, paragraph.text) == (
        f"{APPENDIX_A}:A-4",
        "ALL QUESTIONS",
    )


def test_a_reserved_heading_is_not_a_record() -> None:
    assert parse(appendices=appendix("A", form("A-11 through A-29 [Reserved]"))) == []


def test_a_form_printed_after_the_bodies_keeps_its_text_or_its_images() -> None:
    paragraphs = parse(
        appendices=appendix(
            "A",
            '<p class="flush-paragraph-1">A-31—Model Form for Receipts</p>',
            image("first"),
            image("second"),
            '<p class="flush-paragraph-1">A-37—Model Form (Short)</p>',
            "<p>You have a right to dispute errors.</p>",
        )
    )
    assert [(p.paragraph_id, p.text, p.images) for p in paragraphs] == [
        (
            f"{APPENDIX_A}:A-31",
            "A-31—Model Form for Receipts",
            ("https://img.example/first.png", "https://img.example/second.png"),
        ),
        (
            f"{APPENDIX_A}:A-37",
            "A-37—Model Form (Short) You have a right to dispute errors.",
            (),
        ),
    ]


def test_forms_only_in_the_contents_take_the_untitled_images_under_a_8() -> None:
    paragraphs = parse(
        appendices=appendix(
            "A",
            contents(
                "A-8—Returned Item Fees", "A-9—Consent Form", "A-10(a)—Short Form"
            ),
            '<div id="p-Appendix-A-to-Part-1005"><p class="hd1-paragraph">'
            "A-8—Returned Item Fees</p><p>If your payment is returned.</p>"
            f"{image('nine')}{image('ten')}</div>",
        )
    )
    assert [(p.paragraph_id, p.text, p.images) for p in paragraphs] == [
        (f"{APPENDIX_A}:A-8", "If your payment is returned.", ()),
        (f"{APPENDIX_A}:A-9", "A-9—Consent Form", ("https://img.example/nine.png",)),
        (
            f"{APPENDIX_A}:A-10(a)",
            "A-10(a)—Short Form",
            ("https://img.example/ten.png",),
        ),
    ]


def test_untitled_images_that_do_not_match_the_contents_are_rejected() -> None:
    with pytest.raises(ValueError, match="2 forms only in the contents"):
        parse(
            appendices=appendix(
                "A",
                contents("A-9—Consent Form", "A-10(a)—Short Form"),
                f"{form('A-8—Returned Item Fees', 'Text.')[:-6]}{image('nine')}</div>",
            )
        )


def test_an_untitled_image_outside_a_8_is_rejected() -> None:
    with pytest.raises(ValueError, match="untitled image under A-7"):
        parse(
            appendices=appendix(
                "A", f"{form('A-7—Prepaid Clauses', 'Text.')[:-6]}{image('x')}</div>"
            )
        )


def test_appendix_c_paragraphs_are_numbered_by_their_headings() -> None:
    paragraphs = parse(
        appendices=appendix(
            "C",
            '<p class="hd2-paragraph">Official Interpretations</p>',
            "<p>Interpretations provide protection.</p>",
            '<p class="hd2-paragraph">Requests</p>',
            "<p>A request shall be in writing.</p>",
            '<p class="citation">[88 FR 16538, Mar. 20, 2023]</p>',
        )
    )
    assert [(p.paragraph_id, p.text, p.legal_status) for p in paragraphs] == [
        ("Appendix-C-to-Part-1005:1", "Interpretations provide protection.", "binding"),
        ("Appendix-C-to-Part-1005:2", "A request shall be in writing.", "binding"),
    ]


def test_a_reserved_appendix_has_no_records() -> None:
    assert parse(appendices=appendix("B")) == []


def test_an_unexpected_element_in_an_appendix_is_rejected() -> None:
    with pytest.raises(ValueError, match="unexpected <table>"):
        parse(appendices=appendix("A", "<table><tr><td>x</td></tr></table>"))


def test_a_rendered_file_without_sections_is_rejected() -> None:
    with pytest.raises(ValueError, match="no div.section"):
        parse_part(
            b'<DIV5 N="1005"></DIV5>', b'<div class="part" id="part-1005"></div>'
        )
