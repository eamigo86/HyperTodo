"""Failures a form cannot foresee, and how the Hyperview client is told about them.

A 5xx or an HTML page is a response the client cannot parse (HvDoc throws on both),
so each of these has to come back as a refusal in the shape the action can load.
"""

import logging
from collections.abc import Callable
from types import SimpleNamespace
from typing import Never
from xml.etree.ElementTree import Element

import pytest
from django.contrib.auth.models import AbstractUser
from django.db.models import Model
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django.urls import get_resolver
from django.utils import translation

from tests.test_forms_ui import NS, assert_hxml, csrf_client, token_from
from tests.test_fragment_contract import assert_bare_fragment, assert_document
from todo import views
from todo.forms import TaskForm
from todo.models import Category, Task
from todo.services import create_task
from todo.session_contract import (
    CLIENT_CONTRACT,
    CLIENT_CONTRACT_HEADER,
    EXPECTED_SESSION_HEADER,
    SESSION_BINDING_HEADER,
)

pytestmark = pytest.mark.django_db
FRAGMENT_ACCEPT = "application/xml, application/vnd.hyperview_fragment+xml"
NOT_FOUND = "The requested item was not found."
UNAVAILABLE = "We could not complete that request. Try again in a moment."


def field_error(root: Element) -> str | None:
    """Return the text of the first field error on a refused form panel.

    Args:
        root: Parsed Hyperview document or fragment.

    Returns:
        The text of the error, or None when it has none.
    """
    node = root.find(".//hv:text[@style='field-error']", NS)
    assert node is not None
    return node.text


FIELD_TAGS = {"text-field", "select-single", "picker-field", "date-field"}


def errors_by_field(root: Element) -> dict[str | None, str | None]:
    """Map every field of a refused form panel to the error copy shown under it.

    The panel puts a field's error straight after the field, so an error belongs to
    the nearest named field before it. One that comes before any field is a
    form-level error and is filed under None. Unlike field_error, this fails when
    the right copy sits under the wrong field.

    Args:
        root: Parsed Hyperview document or fragment.

    Returns:
        Field name to error text, with None for a form-level error.
    """
    found = {}
    current = None
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag in FIELD_TAGS:
            current = node.attrib["name"]
        elif tag == "text" and node.attrib.get("style") == "field-error":
            assert current not in found, f"two errors under {current}"
            found[current] = node.text
    return found


def invalid_fields(root: Element) -> set[str]:
    """Return the names of the fields a refused form panel marks in red.

    Args:
        root: Parsed Hyperview document or fragment.

    Returns:
        Names of the fields styled as invalid.
    """
    return {
        node.attrib["name"]
        for node in root.iter()
        if node.tag.rsplit("}", 1)[-1] in FIELD_TAGS
        and "field-invalid"
        in (node.attrib.get("style", "") + node.attrib.get("field-style", ""))
    }


# --- a parallel write gets in between a form's check and the write ---------------


def race(
    monkeypatch: pytest.MonkeyPatch, service: str, before: Callable[..., object]
) -> None:
    """Run a callback the instant a view calls a service, like a parallel request.

    Args:
        monkeypatch: Wraps the named service in the views module so a callback runs
            first.
        service: Name of the service function in the views module to wrap.
        before: Callback that runs with the service's keyword arguments first.
    """
    real = getattr(views, service)

    def wrapper(**kwargs: object) -> object:
        before(**kwargs)
        return real(**kwargs)

    monkeypatch.setattr(views, service, wrapper)


def without_validation(monkeypatch: pytest.MonkeyPatch, model: type[Model]) -> None:
    """Skip full_clean so the database constraint is the one that answers.

    Args:
        monkeypatch: Replaces full_clean on the model with a no-op.
        model: Model class whose full_clean is replaced by a no-op.
    """
    monkeypatch.setattr(model, "full_clean", lambda self, *args, **kwargs: None)


@pytest.mark.parametrize("failure", ["validation", "integrity"])
def test_a_duplicate_category_created_in_parallel_is_a_422_and_not_a_500(
    user: AbstractUser, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A duplicate category created in parallel is a 422 and not a 500.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the category service create a rival category first and skips
            validation.
        failure: Kind of failure the parallel request causes.
    """
    # clean_name looks the name up and the service writes it later, so a double tap
    # or two devices can both pass the lookup. The service then raises
    # ValidationError (full_clean sees the row) or IntegrityError (the constraint does).
    client = csrf_client()
    client.force_login(user)
    token = token_from(client.get("/hv/categories/new/"))
    race(
        monkeypatch,
        "create_category",
        lambda *, user, name, color: Category.objects.create(
            user=user, name=name, color=Category.Color.MINT
        ),
    )
    if failure == "integrity":
        without_validation(monkeypatch, Category)

    response = client.post(
        "/hv/categories/new/",
        {"name": "Work", "color": "pink", "csrfmiddlewaretoken": token},
    )

    root = assert_hxml(response, status=422)
    # On the name, which is what the person typed, and on nothing else.
    assert errors_by_field(root) == {
        "name": "A category with this name already exists."
    }
    assert invalid_fields(root) == {"name"}
    assert Category.objects.filter(user=user).count() == 1


@pytest.mark.parametrize("failure", ["validation", "integrity"])
def test_a_rename_that_collides_in_parallel_is_a_422_and_not_a_500(
    user: AbstractUser, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A rename that collides in parallel is a 422 and not a 500.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the rename service create a rival category first and skips
            validation.
        failure: Kind of failure the parallel request causes.
    """
    home = Category.objects.create(user=user, name="Home", color=Category.Color.MINT)
    client = csrf_client()
    client.force_login(user)
    token = token_from(client.get(f"/hv/categories/{home.pk}/edit/"))
    race(
        monkeypatch,
        "update_category",
        lambda *, user, category_id, name, color: Category.objects.create(
            user=user, name=name, color=Category.Color.PINK
        ),
    )
    if failure == "integrity":
        without_validation(monkeypatch, Category)

    response = client.post(
        f"/hv/categories/{home.pk}/edit/",
        {"name": "Work", "color": "mint", "csrfmiddlewaretoken": token},
    )

    root = assert_hxml(response, status=422)
    assert errors_by_field(root) == {
        "name": "A category with this name already exists."
    }
    assert invalid_fields(root) == {"name"}
    home.refresh_from_db()
    assert home.name == "Home"


@pytest.mark.parametrize("route", ["new", "edit"])
def test_a_category_deleted_in_parallel_is_a_422_on_the_task_form(
    user: AbstractUser, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """A category deleted in parallel is a 422 on the task form.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the task service delete the category right before it saves.
        route: Path of the form under test.
    """
    work = Category.objects.create(user=user, name="Work", color=Category.Color.MINT)
    task = Task.objects.create(user=user, title="Old")
    client = csrf_client()
    client.force_login(user)
    url = "/hv/tasks/new/" if route == "new" else f"/hv/tasks/{task.pk}/edit/"
    token = token_from(client.get(url))
    race(
        monkeypatch,
        "create_task" if route == "new" else "update_task",
        lambda **_: Category.objects.filter(pk=work.pk).delete(),
    )

    response = client.post(
        url,
        {"title": "Ship", "category": str(work.pk), "csrfmiddlewaretoken": token},
    )

    root = assert_hxml(response, status=422)
    # The category is what vanished, so the category is what is refused: not the title
    # that was fine, and not the form as a whole.
    assert list(errors_by_field(root)) == ["category"]
    assert errors_by_field(root)["category"].startswith("Select a valid choice.")
    assert invalid_fields(root) == {"category"}
    assert not Task.objects.filter(title="Ship").exists()


# --- a refused form echoes a bounded submission ---------------------------------

# Over dj-hyperview's 1 MB document cap and under Django's 2.5 MB request cap, so it
# reaches the form and then the template.
OVERSIZE = 1_500_000
DATE_AND_TIME = {"due_date": "2026-09-07", "due_time": "09:30"}

# (route, other posted fields, field that carries the oversized text, node to inspect,
# the field's limit). Fields that state a max_length are echoed up to one character past
# it, so an over-long value stays invalid, the rest up to a few dozen characters, which
# is more than a date, a time or an id ever needs.
OVERSIZED_ECHOES = [
    ("/hv/tasks/new/", {"title": ""}, "due_date", "date-field", 64),
    (
        "/hv/tasks/new/",
        {"title": "Plan", "due_date": "2026-09-07"},
        "due_time",
        "text-field",
        64,
    ),
    ("/hv/tasks/new/", {}, "title", "text-field", 160),
    ("/hv/tasks/new/", {"title": "Plan"}, "notes", "text-field", 10_000),
    ("/hv/tasks/new/", {"title": "Plan"}, "category", "picker-field", 64),
    ("/hv/categories/new/", {"color": "mint"}, "name", "text-field", 80),
    ("/hv/settings/", {}, "first_name", "text-field", 150),
    ("/hv/settings/", {}, "last_name", "text-field", 150),
    ("/hv/settings/", {}, "email", "text-field", 254),
    ("/hv/login/", {"password": "x"}, "username", "text-field", 150),
]


@pytest.mark.parametrize(
    ("route", "posted", "field", "tag", "limit"),
    OVERSIZED_ECHOES,
    ids=[
        f"{route.strip('/').split('/')[-1]}-{field}"
        for route, _, field, _, _ in OVERSIZED_ECHOES
    ],
)
def test_a_refused_form_never_echoes_more_than_the_field_can_hold(
    user: AbstractUser, route: str, posted: str, field: str, tag: str, limit: int
) -> None:
    """A refused form never echoes more than the field can hold.

    Args:
        user: Signed-in user who owns the data in this test.
        route: Path of the form under test.
        posted: Value the client posts.
        field: Name of the field under test.
        tag: Hyperview tag that renders the field.
        limit: Maximum number of characters the field accepts.
    """
    # The panel hands back what was posted so nobody retypes it, and a bound form
    # returns the RAW submission. A 1.5 MB one took the whole document over the cap
    # and the refusal became a 500 the client cannot read.
    client = Client()
    client.force_login(user)

    response = client.post(route, {**posted, field: "x" * OVERSIZE})

    root = assert_hxml(response, status=422)
    node = root.find(f".//hv:{tag}[@name='{field}']", NS)
    assert node is not None
    assert len(node.attrib["value"]) <= limit + 1


def test_a_refused_form_echoes_the_text_django_validated_not_the_raw_submission(
    user: AbstractUser,
) -> None:
    """A refused form echoes the text django validated not the raw submission.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    # Django validates the STRIPPED value, so a title of 80 spaces and 150 characters is
    # valid. Cutting the raw text at the limit echoed 80 spaces and 80 characters, and
    # posting that back stored the cut text without a word of warning.
    client = Client()
    client.force_login(user)

    response = client.post(
        "/hv/tasks/new/", {"title": " " * 80 + "t" * 150, "due_date": "nonsense"}
    )

    root = assert_hxml(response, status=422)
    echoed = root.find(".//hv:text-field[@name='title']", NS).attrib["value"]
    assert echoed == "t" * 150
    assert_hxml(client.post("/hv/tasks/new/", {"title": echoed}), status=201)
    assert Task.objects.get(user=user).title == "t" * 150


@pytest.mark.parametrize(
    ("field", "tag", "posted"),
    [
        ("due_time", "text-field", " " * 62 + "9:30"),
        ("due_date", "date-field", " " * 60 + "2026-09-07"),
    ],
)
def test_a_padded_date_or_time_is_echoed_without_losing_its_meaning(
    user: AbstractUser, field: str, tag: str, posted: str
) -> None:
    """A padded date or time is echoed without losing its meaning.

    Args:
        user: Signed-in user who owns the data in this test.
        field: Name of the field under test.
        tag: Hyperview tag that renders the field.
        posted: Value the client posts.
    """
    # Django reads a date or a time stripped, but neither field has a `strip` flag. Cut
    # raw at 65 characters the padded time came back as "9:3", which parses as 09:03.
    client = Client()
    client.force_login(user)
    other = {name: v for name, v in DATE_AND_TIME.items() if name != field}

    response = client.post("/hv/tasks/new/", {"title": "", **other, field: posted})

    root = assert_hxml(response, status=422)
    echoed = root.find(f".//hv:{tag}[@name='{field}']", NS).attrib["value"]
    assert echoed == posted.strip()
    created = client.post("/hv/tasks/new/", {"title": "Plan", **other, field: echoed})
    assert_hxml(created, status=201)


@pytest.mark.parametrize(
    ("field", "tag", "valid"),
    [("due_time", "text-field", "09:30"), ("due_date", "date-field", "2026-09-07")],
)
def test_an_over_long_date_or_time_stays_refused_when_its_echo_is_saved(
    user: AbstractUser, field: str, tag: str, valid: str
) -> None:
    """An over long date or time stays refused when its echo is saved.

    Args:
        user: Signed-in user who owns the data in this test.
        field: Name of the field under test.
        tag: Hyperview tag that renders the field.
        valid: Value the field accepts.
    """
    # Cut at 65 characters, a valid value followed by 60 spaces and a stray "x" came
    # back as the value and trailing spaces, which Django strips on the next Save: the
    # refused input turned into an accepted one.
    client = Client()
    client.force_login(user)
    other = {name: v for name, v in DATE_AND_TIME.items() if name != field}

    response = client.post(
        "/hv/tasks/new/", {"title": "", **other, field: valid + " " * 60 + "x"}
    )

    root = assert_hxml(response, status=422)
    echoed = root.find(f".//hv:{tag}[@name='{field}']", NS).attrib["value"]
    again = client.post("/hv/tasks/new/", {"title": "Plan", **other, field: echoed})
    assert_hxml(again, status=422)
    assert not Task.objects.exists()


def test_notes_that_only_fit_once_stripped_come_back_whole(user: AbstractUser) -> None:
    """Notes that only fit once stripped come back whole.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    client = Client()
    client.force_login(user)

    response = client.post(
        "/hv/tasks/new/", {"title": "", "notes": "\n" * 50 + "n" * 9_990}
    )

    root = assert_hxml(response, status=422)
    notes = root.find(".//hv:text-field[@name='notes']", NS)
    assert notes.attrib["value"] == "n" * 9_990


def test_an_over_long_title_is_echoed_one_character_past_the_limit(
    user: AbstractUser,
) -> None:
    """An over long title is echoed one character past the limit.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    # Cut at exactly 160 the echo looks valid, and a second Save stores the cut text.
    # One more character keeps it refused: the person has to trim it themselves.
    client = Client()
    client.force_login(user)

    response = client.post("/hv/tasks/new/", {"title": "t" * 200})

    root = assert_hxml(response, status=422)
    echoed = root.find(".//hv:text-field[@name='title']", NS).attrib["value"]
    assert echoed == "t" * 161
    assert "at most 160 characters" in field_error(root)
    assert_hxml(client.post("/hv/tasks/new/", {"title": echoed}), status=422)
    assert not Task.objects.filter(user=user).exists()


def test_a_notes_field_over_its_limit_is_echoed_one_character_past_it(
    user: AbstractUser,
) -> None:
    """A notes field over its limit is echoed one character past it.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    client = Client()
    client.force_login(user)

    response = client.post("/hv/tasks/new/", {"title": "Plan", "notes": "n" * 10_050})

    root = assert_hxml(response, status=422)
    notes = root.find(".//hv:text-field[@name='notes']", NS)
    assert notes.attrib["value"] == "n" * 10_001


def test_a_refused_choice_does_not_quote_an_oversized_value_back(
    user: AbstractUser,
) -> None:
    """A refused choice does not quote an oversized value back.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    # Django's own copy for a bad choice quotes the value, and the form scrubs and
    # echoes that copy, so the error text alone could outgrow the document.
    client = Client()
    client.force_login(user)

    response = client.post(
        "/hv/categories/new/", {"name": "Work", "color": "c" * OVERSIZE}
    )

    root = assert_hxml(response, status=422)
    assert len(field_error(root)) < 500
    assert field_error(root).startswith("Select a valid choice.")


def test_an_edit_that_is_refused_keeps_the_stored_text_whole(
    user: AbstractUser,
) -> None:
    """An edit that is refused keeps the stored text whole.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    # Only a submission is bounded. Text that is already stored, up to the field's own
    # limit, is what the edit form was opened with and goes back unchanged.
    task = Task.objects.create(user=user, title="T" * 160, notes="N" * 10_000)
    client = Client()
    client.force_login(user)

    response = client.post(
        f"/hv/tasks/{task.pk}/edit/",
        {"title": "T" * 160, "notes": "N" * 10_000, "due_date": "nonsense"},
    )

    root = assert_hxml(response, status=422)
    assert root.find(".//hv:text-field[@name='title']", NS).attrib["value"] == "T" * 160
    assert (
        root.find(".//hv:text-field[@name='notes']", NS).attrib["value"] == "N" * 10_000
    )


def test_stored_text_over_the_limit_is_shown_whole_when_the_edit_form_opens(
    user: AbstractUser,
) -> None:
    """Stored text over the limit is shown whole when the edit form opens.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    # A row written before the limit existed is not cut by the form: truncating what
    # is stored would lose text on the next save without a word.
    task = Task.objects.create(user=user, title="Old", notes="N" * 12_000)
    client = Client()
    client.force_login(user)

    root = assert_hxml(client.get(f"/hv/tasks/{task.pk}/edit/"))

    assert (
        root.find(".//hv:text-field[@name='notes']", NS).attrib["value"] == "N" * 12_000
    )


# --- dates the database cannot hold ---------------------------------------------


@pytest.mark.parametrize(
    "due_date", ["0001-01-01", "1999-12-31", "2101-01-01", "9999-12-31"]
)
def test_a_due_date_outside_the_supported_years_is_a_field_error(
    user: AbstractUser, due_date: str
) -> None:
    """A due date outside the supported years is a field error.

    Args:
        user: User who owns the records this test creates.
        due_date: Posted due date.
    """
    form = TaskForm(
        {"title": "Plan", "due_date": due_date, "due_time": "23:59"}, user=user
    )

    assert not form.is_valid()
    assert form.errors["due_date"] == ["Choose a due date between 2000 and 2100."]
    # The date WAS given, so it must not also be reported as missing under the time.
    assert "due_time" not in form.errors


def test_the_due_date_range_is_stated_in_the_users_language(user: AbstractUser) -> None:
    """The due date range is stated in the users language.

    Args:
        user: User who owns the records this test creates.
    """
    form = TaskForm({"title": "Plan", "due_date": "9999-12-31"}, user=user)

    with translation.override("es"):
        assert form.errors["due_date"] == ["Elige una fecha límite entre 2000 y 2100."]


@pytest.mark.parametrize("due_time", ["23:59", ""], ids=["timed", "all-day"])
@pytest.mark.parametrize("due_date", ["2000-01-01", "2100-12-31"])
def test_the_first_and_last_supported_days_can_be_stored(
    user: AbstractUser, due_date: str, due_time: str
) -> None:
    """The first and last supported days can be stored.

    Args:
        user: User who owns the records this test creates.
        due_date: Posted due date.
        due_time: Posted due time.
    """
    form = TaskForm(
        {"title": "Plan", "due_date": due_date, "due_time": due_time}, user=user
    )

    assert form.is_valid(), form.errors
    task = create_task(
        user=user,
        title="Plan",
        notes="",
        category=None,
        due_at=form.cleaned_data["due_at"],
        due_all_day=form.cleaned_data["due_all_day"],
    )
    task.refresh_from_db()
    assert task.due_at == form.cleaned_data["due_at"]


def test_the_overflowing_date_from_the_audit_answers_422_and_not_500(
    user: AbstractUser,
) -> None:
    """The overflowing date from the audit answers 422 and not 500.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    # 9999-12-31 23:59 overflows when it is converted to UTC for the database, which
    # no handler turned into anything but a plain HTML 500.
    client = csrf_client()
    client.force_login(user)
    token = token_from(client.get("/hv/tasks/new/"))

    response = client.post(
        "/hv/tasks/new/",
        {
            "title": "Plan",
            "due_date": "9999-12-31",
            "due_time": "23:59",
            "csrfmiddlewaretoken": token,
        },
    )

    root = assert_hxml(response, status=422)
    assert errors_by_field(root) == {
        "due_date": "Choose a due date between 2000 and 2100."
    }
    assert invalid_fields(root) == {"due_date"}
    assert not Task.objects.exists()


# --- errors outside any view -----------------------------------------------------


def test_the_error_handlers_are_the_hyperview_aware_ones() -> None:
    """The error handlers are the hyperview aware ones."""
    resolver = get_resolver()

    assert resolver.resolve_error_handler(404) is views.not_found
    assert resolver.resolve_error_handler(500) is views.server_error


def test_an_unknown_hyperview_route_gets_an_hxml_document() -> None:
    """An unknown hyperview route gets an hxml document."""
    response = Client().get("/hv/nothing-here/")

    assert response.status_code == 404
    assert_document(response, "unknown route, document load")
    root = assert_hxml(response, status=404)
    texts = {node.text for node in root.iter() if node.text}
    assert NOT_FOUND in texts
    # No session: the way out is the login screen, as for every anonymous refusal.
    way_out = root.find(".//hv:view[@action='reload']", NS)
    assert way_out.attrib["href"] == "/hv/login/"


def test_an_unknown_hyperview_route_gets_a_bare_fragment_for_a_fragment_load(
    user: AbstractUser,
) -> None:
    """An unknown hyperview route gets a bare fragment for a fragment load.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    client = Client()
    client.force_login(user)

    response = client.get("/hv/nothing-here/", headers={"accept": FRAGMENT_ACCEPT})

    assert response.status_code == 404
    assert_bare_fragment(response, "unknown route, fragment load")


def test_a_modern_client_gets_the_hxml_404_with_its_session_binding(
    user: AbstractUser,
) -> None:
    """A modern client gets the hxml 404 with its session binding.

    Args:
        user: Signed-in user who owns the data in this test.
    """
    # The mobile app always negotiates the realtime contract, which adds a realtime
    # boundary to the error screen and a binding to the response. The handler has to
    # build the same answer for it, or the unknown-route fix would only work for old
    # clients.
    client = Client()
    client.force_login(user)
    contract = {CLIENT_CONTRACT_HEADER: CLIENT_CONTRACT}
    binding = client.get("/hv/session-state/", headers=contract).json()["binding"]

    response = client.get(
        "/hv/nothing-here/", headers={**contract, EXPECTED_SESSION_HEADER: binding}
    )

    assert response.status_code == 404
    assert_document(response, "unknown route, modern client")
    assert response[SESSION_BINDING_HEADER] == binding
    assert b"app:realtime" in response.content


def test_an_unknown_post_is_a_404_in_hxml_and_not_a_csrf_failure() -> None:
    """An unknown post is a 404 in hxml and not a csrf failure."""
    response = Client(enforce_csrf_checks=True).post("/hv/nothing-here/", {"a": "b"})

    assert response.status_code == 404
    assert_document(response, "unknown route, POST")


@pytest.mark.parametrize("path", ["/nothing-here/", "/realtime/nothing-here/"])
def test_an_unknown_route_outside_the_hyperview_api_keeps_djangos_html_page(
    path: str,
) -> None:
    """An unknown route outside the hyperview api keeps djangos html page.

    Args:
        path: Request path that matches no route.
    """
    response = Client().get(path)

    assert response.status_code == 404
    assert response.headers["Content-Type"].startswith("text/html")
    assert b"hyperview.org" not in response.content


def test_an_unhandled_error_in_a_screen_is_an_hxml_500(
    user: AbstractUser,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unhandled error in a screen is an hxml 500.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the dashboard summary raise an unhandled error.
        caplog: Captures the django.request record with the traceback of the unhandled
            error.
    """

    def broken(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("database on fire")

    monkeypatch.setattr(views, "dashboard_summary", broken)
    client = Client(raise_request_exception=False)
    client.force_login(user)

    response = client.get("/hv/dashboard/")

    assert response.status_code == 500
    assert_document(response, "unhandled error, document load")
    root = assert_hxml(response, status=500)
    assert UNAVAILABLE in {node.text for node in root.iter() if node.text}
    assert b"database on fire" not in response.content
    # Answering the error is not handling it: Django still logs the traceback.
    logged = [r for r in caplog.records if r.name == "django.request" and r.exc_info]
    assert [record.exc_info[0] for record in logged] == [RuntimeError]


def test_the_hxml_500_speaks_the_language_the_request_asked_for(
    user: AbstractUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hxml 500 speaks the language the request asked for.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the dashboard summary raise an unhandled error.
    """

    def broken(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("database on fire")

    monkeypatch.setattr(views, "dashboard_summary", broken)
    client = Client(raise_request_exception=False)
    client.force_login(user)

    response = client.get("/hv/dashboard/", headers={"accept-language": "es"})

    root = assert_hxml(response, status=500)
    texts = {node.text for node in root.iter() if node.text}
    assert (
        "No pudimos completar esa solicitud. Inténtalo de nuevo en un momento." in texts
    )


def test_an_unhandled_error_in_a_fragment_endpoint_keeps_its_fragment_shape(
    user: AbstractUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unhandled error in a fragment endpoint keeps its fragment shape.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the set_preference service raise an unhandled error.
    """

    def broken(**kwargs: object) -> Never:
        raise RuntimeError("database on fire")

    monkeypatch.setattr(views, "set_preference", broken)
    client = Client(raise_request_exception=False)
    client.force_login(user)

    response = client.post("/hv/preferences/?theme=dark")

    assert response.status_code == 500
    assert_bare_fragment(response, "unhandled error, fragment endpoint")


def test_the_server_error_page_outside_the_hyperview_api_is_djangos_own() -> None:
    """The server error page outside the hyperview api is djangos own."""
    request = RequestFactory().get("/admin/")

    response = views.server_error(request)

    assert response.status_code == 500
    assert response.headers["Content-Type"].startswith("text/html")
    assert b"hyperview.org" not in response.content


@pytest.mark.parametrize("broken", ["construct", "render"])
def test_a_failing_hxml_error_falls_back_to_djangos_page(
    monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """A failing hxml error falls back to djangos page.

    Args:
        monkeypatch: Makes the HXML error response fail or return a response that fails
            to render.
        broken: Which part of the error screen is broken.
    """

    # The handler runs when something is already wrong, so it must never be the thing
    # that turns a 404 or a 500 into an unhandled exception.
    def boom(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("the error screen is broken too")

    if broken == "construct":
        monkeypatch.setattr(views, "_error_response", boom)
    else:
        monkeypatch.setattr(
            views,
            "_error_response",
            lambda *a, **k: SimpleNamespace(is_rendered=False, render=boom),
        )
    request = RequestFactory().get("/hv/anything/")

    not_found = views.not_found(request, Exception())
    failed = views.server_error(request)

    assert isinstance(not_found, HttpResponse) and not_found.status_code == 404
    assert isinstance(failed, HttpResponse) and failed.status_code == 500
    assert not_found.headers["Content-Type"].startswith("text/html")
    assert failed.headers["Content-Type"].startswith("text/html")


@pytest.mark.parametrize("broken", ["construct", "render"])
@pytest.mark.parametrize(
    ("handler", "status"), [("not_found", 404), ("server_error", 500)]
)
def test_a_failing_hxml_error_says_so_in_the_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: str,
    handler: str,
    status: int,
) -> None:
    """A failing hxml error says so in the log.

    Args:
        monkeypatch: Makes the HXML error response fail or return a response that fails
            to render.
        caplog: Captures the warning logged for the failing HXML error response.
        broken: Which part of the error screen is broken.
        handler: Name of the error handler under test.
        status: HTTP status the handler answers with.
    """

    # Falling back is right; doing it in silence is not. A broken error template would
    # otherwise show up only as HTML where the client expects HXML.
    def boom(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("the error screen is broken too")

    if broken == "construct":
        monkeypatch.setattr(views, "_error_response", boom)
    else:
        monkeypatch.setattr(
            views,
            "_error_response",
            lambda *a, **k: SimpleNamespace(is_rendered=False, render=boom),
        )
    request = RequestFactory().get("/hv/anything/")
    call = views.not_found if handler == "not_found" else views.server_error
    arguments = (request, Exception()) if handler == "not_found" else (request,)

    with caplog.at_level(logging.WARNING, logger="todo.views"):
        response = call(*arguments)

    assert response.status_code == status
    [record] = [r for r in caplog.records if r.name == "todo.views"]
    assert record.levelno == logging.WARNING
    assert record.exc_info[0] is RuntimeError
    assert str(status) in record.getMessage()


def test_an_hxml_error_that_works_leaves_no_warning(
    user: AbstractUser,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An hxml error that works leaves no warning.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the dashboard summary raise so the HXML error screen renders.
        caplog: Captures warnings to check that none comes from the views logger.
    """

    def broken(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("database on fire")

    monkeypatch.setattr(views, "dashboard_summary", broken)
    client = Client(raise_request_exception=False)
    client.force_login(user)

    with caplog.at_level(logging.WARNING):
        client.get("/hv/dashboard/")

    assert [r for r in caplog.records if r.name == "todo.views"] == []


def test_both_failures_are_logged_when_the_error_screen_breaks_on_a_real_500(
    user: AbstractUser,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both failures are logged when the error screen breaks on a real 500.

    Args:
        user: Signed-in user who owns the data in this test.
        monkeypatch: Makes the dashboard summary raise and the HXML error response fail
            too.
        caplog: Captures the django.request error and the todo.views fallback warning.
    """

    def broken(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("database on fire")

    def boom(*args: object, **kwargs: object) -> Never:
        raise RuntimeError("the error screen is broken too")

    monkeypatch.setattr(views, "dashboard_summary", broken)
    monkeypatch.setattr(views, "_error_response", boom)
    client = Client(raise_request_exception=False)
    client.force_login(user)

    with caplog.at_level(logging.WARNING):
        response = client.get("/hv/dashboard/")

    assert response.status_code == 500
    assert response.headers["Content-Type"].startswith("text/html")
    # Django still logs the request that failed...
    original = [r for r in caplog.records if r.name == "django.request" and r.exc_info]
    assert [str(r.exc_info[1]) for r in original] == ["database on fire"]
    # ...and now also why that was not answered in HXML.
    [fallback] = [r for r in caplog.records if r.name == "todo.views"]
    assert str(fallback.exc_info[1]) == "the error screen is broken too"
