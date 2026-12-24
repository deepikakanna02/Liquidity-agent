"""Clicks through the dashboard without a browser."""

import subprocess
import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest
from streamlit.util import calc_hash

APP = str(Path(__file__).parent.parent / "app.py")


def text(app: AppTest) -> str:
    assert not app.exception
    parts = [*app.title, *app.markdown, *app.caption]
    return "\n".join(str(part.value) for part in parts)


def open_page(app: AppTest, path: str) -> AppTest:
    # AppTest can only switch between page files, and these pages are functions.
    app._page_hash = calc_hash(path)
    return app.run()


def click(app: AppTest, label: str, which: int = 0) -> AppTest:
    buttons = [button for button in app.button if button.label == label]
    return buttons[which].click().run()


@pytest.fixture
def app() -> AppTest:
    return AppTest.from_file(APP, default_timeout=30).run()


def test_the_dashboard_does_not_load_the_model_sdk() -> None:
    """It never uses it, and on the free server loading it made the first visit very slow."""
    code = "import sys, app; sys.exit('anthropic' in sys.modules)"
    root = Path(APP).parent
    subprocess.run([sys.executable, "-c", code], cwd=root, check=True, capture_output=True)


def test_overview_states_the_problem(app: AppTest) -> None:
    assert "₹8,000" in text(app)
    assert "₹17,000 below your reserve" in text(app)
    assert [metric.value for metric in app.metric] == ["₹88,000", "₹8,000", "₹1,36,000"]


def test_the_demo_story_by_clicking(app: AppTest) -> None:
    click(app, "Check my cash")
    open_page(app, "plans")
    assert "Pay Balaji Traders ₹26,000 on 13 Nov instead" in text(app)
    assert "Nothing happens until you approve" in text(app)

    click(app, "Approve")
    assert "Cash now stays at or above **₹34,000**" in text(app)

    click(app, "Two customers pay late")
    split = next(
        n
        for n, m in enumerate(m for m in app.markdown if m.value.startswith("#####"))
        if "Split the Venkat" in m.value
    )
    click(app, "Approve", split)
    assert "Venkat Wholesale said no. Nothing changed." in text(app)

    click(app, "Approve")
    assert "A promise is not cash" in text(app)
    click(app, "Green Meadows pays up")
    assert "Cash now stays at or above **₹35,000**" in text(app)

    open_page(app, "audit")
    assert [m.value for m in app.metric][1:] == ["0", "2 of 3"]


def test_declining_and_starting_over(app: AppTest) -> None:
    click(app, "Check my cash")
    open_page(app, "plans")
    click(app, "Decline all, I'll handle it")
    assert "The next step is yours" in text(app)
    click(app, "Start over")
    assert "has not checked the books yet" in text(app)


def test_every_button_works_in_any_order(app: AppTest) -> None:
    for label in (
        "Skip to the next day",
        "Green Meadows pays up",
        "Green Meadows pays up",
        "Check my cash",
        "Two customers pay late",
        "Two customers pay late",
        "Check my cash",
    ):
        click(app, label)
        assert "Lakshmi" in text(app)
    for _ in range(16):
        click(app, "Skip to the next day")
        text(app)
    for path in ("plans", "audit", "results"):
        text(open_page(app, path))


def test_visitors_do_not_share_a_shop(app: AppTest) -> None:
    other = AppTest.from_file(APP, default_timeout=30).run()
    click(app, "Skip to the next day")
    assert app.metric[0].label == "Cash on 3 Nov"
    assert other.run().metric[0].label == "Cash on 2 Nov"


def test_results_page_shows_the_stored_score(app: AppTest) -> None:
    assert "29 of 30 test scenarios pass (96.7%)" in text(open_page(app, "results"))
