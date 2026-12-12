import pytest

from app.cli.moments import Moment, covering, parse_moments, parse_time, recall


def test_times_in_every_form() -> None:
    assert parse_time("1:18:00") == 4680
    assert parse_time("78:00") == 4680
    assert parse_time("4680") == 4680
    assert parse_time("0:52:30.5") == 3150.5


def test_a_line_without_a_time_is_an_error() -> None:
    with pytest.raises(ValueError):
        parse_moments("tiger moment")


def test_moments_skip_comments_and_keep_labels() -> None:
    moments = parse_moments("# GTA\n1:17:46 bengal tiger shot\n\n52:30\n")
    assert moments == [Moment(4666, 4666, "bengal tiger shot"), Moment(3150, 3150, "")]


def test_recall_counts_moments_inside_a_window() -> None:
    windows = [(100.0, 160.0), (300.0, 360.0)]
    moments = [Moment(120, 120), Moment(200, 200), Moment(360, 360)]
    assert covering(moments[0], windows) == 0
    assert covering(moments[1], windows) is None
    assert recall(moments, windows) == pytest.approx(2 / 3)
    assert recall([], windows) == 1.0
