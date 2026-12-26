import pytest

from glafka.core.text import (
    decode_declared,
    decode_text,
    fold,
    html_to_text,
    matches,
    same_name,
    text_to_html,
)


def test_calibre_style_description_becomes_paragraphs():
    html = (
        '<div><p class="description">In BROKEN HARBOUR, a ghost estate &amp; more.</p>'
        "<p>Second   paragraph<br/>with a break.</p></div>"
    )

    assert html_to_text(html) == (
        "In BROKEN HARBOUR, a ghost estate & more.\n\nSecond paragraph\nwith a break."
    )


def test_plain_text_is_left_as_it_is():
    text = "Line one\nLine two with a < sign and 3 > 2"

    assert html_to_text(text) == text


def test_entities_and_curly_quotes():
    assert (
        html_to_text("<p>“one of the best” &#8212; The Post</p>") == "“one of the best” — The Post"
    )


def test_fold_ignores_case_and_accents():
    assert fold("Έμβια Όντα") == fold("ΕΜΒΙΑ ΟΝΤΑ") == "εμβια οντα"
    assert fold("ο Νίκος") == fold("Ο ΝΙΚΟΣ")  # final sigma
    assert fold("Émile") == "emile"


def test_matches_wants_every_word_in_any_field():
    fields = ("Dune", "Frank Herbert", None)

    assert matches("dune ", *fields)  # a space typed after the word is not part of it
    assert matches("herbert dune", *fields)
    assert matches("", *fields)
    assert not matches("dune messiah", *fields)
    assert matches("καπετανιος", "Ο Καπετάνιος")


@pytest.mark.parametrize(
    ("encoding", "text"),
    [
        ("utf-8", "Καλημέρα, café"),
        ("utf-8-sig", "Καλημέρα"),
        ("utf-16", "Καλημέρα"),
        ("cp1253", "Καλημέρα σας, αυτή είναι μια μικρή ιστορία για έναν άνθρωπο."),
        ("cp1252", "Le café était fermé, où aller à présent ?"),
        ("cp1251", "Он вышел из дома и пошёл по улице, не зная куда."),
    ],
)
def test_decode_text_recognises_common_encodings(encoding, text):
    assert decode_text(text.encode(encoding)) == text


@pytest.mark.parametrize("cut", [b"\xc3", b" \xff tail"])
@pytest.mark.parametrize("text", ["Le café était fermé, déjà", "Ποτέ δεν είναι αργά"])
def test_a_stray_byte_does_not_make_utf8_something_else(text, cut):
    """One was enough to read the whole book as Cyrillic."""
    assert decode_text(text.encode() + cut).startswith(text)


@pytest.mark.parametrize(
    ("text", "saved_as", "declared"),
    [
        ("He said “It’s here” – and left…", "cp1252", "iso-8859-1"),
        ("Le café", "utf-8", "iso-8859-1"),
        ("Άνοιξη και Άννα", "cp1253", "iso-8859-7"),
        ("Άνοιξη, να ’ναι και Άννα", "iso-8859-7", "iso-8859-7"),
        ("Привет, мир", "koi8-r", "koi8-r"),
        ("Привет, мир", "cp1251", "utf-8"),
        ("日本語", "iso-2022-jp", "iso-2022-jp"),
        ("Le café", "cp1252", "no-such-encoding"),
        ("plain", "ascii", "utf-16"),
    ],
)
def test_declared_encodings_are_read_as_browsers_do(text, saved_as, declared):
    assert decode_declared(text.encode(saved_as), declared) == text


def test_same_name():
    assert same_name("Dune ", "DUNE")
    assert same_name("Ο Καπετάν Μιχάλης", "Ο ΚΑΠΕΤΑΝ ΜΙΧΑΛΗΣ")
    assert same_name("Émile", "E\u0301mile")
    assert not same_name("Πότε", "Ποτέ")
    assert not same_name("ΠΌΤΕ", "ΠΟΤΈ")
    assert not same_name("かぎ", "かき")


@pytest.mark.parametrize(
    "typed", ["Uses <b> tags &amp; more", "if a<b and c>d then\n\nthe end", "plain & simple"]
)
def test_typed_text_is_stored_so_that_it_reads_the_same(typed):
    assert html_to_text(text_to_html(typed)) == typed
