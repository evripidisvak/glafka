import pytest

from glafka.core.models import Book
from glafka.ui.details_pane import _comparable, _saved


def edits(**changes):
    values = {"title": "My Book", "author": "Ann", **changes}
    return _saved(Book(id="b", **values))


@pytest.mark.parametrize(
    "stored",
    [
        {"title": "My Book "},  # from a file name; quitting asked about it for ever
        {"author": " Ann"},
        {"series_index": 3},  # without a series
        {"series": " ", "description": ""},
    ],
)
def test_stored_values_the_fields_show_differently_are_not_edits(stored):
    assert _comparable(edits(**stored)) == _comparable(edits())


@pytest.mark.parametrize(
    "typed",
    [{"title": "My Books"}, {"author": "Bob"}, {"series": "S"}, {"description": "x"}],
)
def test_real_edits_are(typed):
    assert _comparable(edits(**typed)) != _comparable(edits())
