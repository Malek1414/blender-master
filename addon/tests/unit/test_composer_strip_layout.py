# SPDX-FileCopyrightText: 2026 Scenario Inc.
# SPDX-License-Identifier: GPL-3.0-or-later
"""Placement, chip fitting and hit precedence of the composer's job strip tray."""

from types import SimpleNamespace

import pytest

from blender_master.core.ui import composer_layout as cl

SCALES = (1.0, 1.25, 1.5, 2.0)


def _width(label, scale):
    """About the 11 px label width plus padding that the composer measures with blf."""
    return (len(label) * 6.5 + 20) * scale


def _spec(scale=1.0, *chips):
    return cl.StripSpec(tuple((key, _width(label, scale)) for key, label in chips))


def _center(rect):
    return rect.x + rect.w / 2, rect.y + rect.h / 2


def _inside(inner, outer):
    eps = 1e-6
    return (
        inner.x >= outer.x - eps
        and inner.y >= outer.y - eps
        and inner.right <= outer.right + eps
        and inner.top <= outer.top + eps
    )


def _rects(strip):
    return (strip.dot_rect, strip.text_rect, strip.progress_rect, strip.dismiss_rect) + tuple(
        rect for _, rect in strip.chip_rects
    )


INSPECT = ("inspect", "Inspect")
DOWNLOAD = ("recover_download", "Check interrupted download")


def test_tray_sits_above_the_card_at_its_width_and_leaves_the_card_unchanged():
    layout = cl.pill_placement(1600, 900, expanded=True)
    strip = cl.strip_placement(
        layout, 1600, 900, _spec(1.0, ("import_model:a1", "Import model"), INSPECT)
    )
    card = layout.card_rect
    assert not strip.hidden and strip.indicator_rect is None
    assert strip.rect == cl.Rect(card.x, card.top + cl.STRIP_GAP, card.w, cl.STRIP_HEIGHT)
    assert layout == cl.pill_placement(1600, 900, expanded=True)
    assert [key for key, _ in strip.chip_rects] == ["import_model:a1", "inspect"]
    for rect in _rects(strip):
        assert _inside(rect, strip.rect)


@pytest.mark.parametrize("scale", SCALES)
def test_tray_flips_below_the_card_near_the_region_top(scale):
    s = scale
    room = cl.MARGIN * s + cl.CARD_HEIGHT * s + cl.STRIP_GAP * s + cl.STRIP_HEIGHT * s
    spec = _spec(s, INSPECT)
    fits = cl.pill_placement(2000, 900 * s, True, s, offset=(0.0, 900 * s - room))
    above = cl.strip_placement(fits, 2000, 900 * s, spec)
    assert not above.hidden and above.rect.y == fits.card_rect.top + cl.STRIP_GAP * s
    assert above.rect.top <= 900 * s
    near = cl.pill_placement(2000, 900 * s, True, s, offset=(0.0, 900 * s - room + 2))
    below = cl.strip_placement(near, 2000, 900 * s, spec)
    assert not below.hidden and below.rect.top == near.card_rect.y - cl.STRIP_GAP * s
    parked = cl.pill_placement(2000, 900 * s, True, s, offset=(0.0, 5000.0))
    top = cl.strip_placement(parked, 2000, 900 * s, spec)
    assert not top.hidden and top.rect.top == parked.card_rect.y - cl.STRIP_GAP * s
    assert top.rect.y >= 0


@pytest.mark.parametrize("scale", SCALES)
def test_tray_hides_in_regions_too_short_for_card_and_tray(scale):
    s = scale
    room = (cl.MARGIN + cl.CARD_HEIGHT + cl.STRIP_GAP + cl.STRIP_HEIGHT) * s
    spec = _spec(s, INSPECT)
    tall = cl.pill_placement(2000, room, True, s)
    assert not cl.strip_placement(tall, 2000, room, spec).hidden
    short = cl.pill_placement(2000, room - 1, True, s)
    strip = cl.strip_placement(short, 2000, room - 1, spec)
    assert strip.hidden and strip.rect is None and strip.chip_rects == ()
    point = _center(short.card_rect)
    assert strip.hit(*point) is None
    assert cl.composer_hit(short, strip, *point) == short.hit(*point)


@pytest.mark.parametrize("scale", SCALES)
def test_both_chips_fit_at_the_minimum_card_width(scale):
    s = scale
    region_w = (cl.MIN_CARD_WIDTH + 2 * cl.MARGIN) * s
    layout = cl.pill_placement(region_w, 900 * s, True, s)
    assert layout.card_rect.w == pytest.approx(cl.MIN_CARD_WIDTH * s)
    strip = cl.strip_placement(layout, region_w, 900 * s, _spec(s, DOWNLOAD, INSPECT))
    (download_key, download), (inspect_key, inspect) = strip.chip_rects
    assert (download_key, inspect_key) == ("recover_download", "inspect")
    gap, pad = cl.STRIP_GAP * s, cl.STRIP_PAD * s
    assert strip.dismiss_rect.right == pytest.approx(strip.rect.right - pad)
    assert inspect.right == pytest.approx(strip.dismiss_rect.x - gap)
    assert download.right == pytest.approx(inspect.x - gap)
    assert strip.text_rect.right == pytest.approx(download.x - gap)
    assert strip.text_rect.w >= cl.STRIP_MIN_TEXT * s
    assert strip.dot_rect.x == pytest.approx(strip.rect.x + pad)
    assert strip.dot_rect.right + gap == pytest.approx(strip.text_rect.x)
    progress = strip.progress_rect
    assert (progress.x, progress.w) == (strip.text_rect.x, strip.text_rect.w)
    assert progress.h == pytest.approx(cl.PROGRESS_HEIGHT * s)
    assert progress.top <= strip.text_rect.y
    for rect in _rects(strip):
        assert _inside(rect, strip.rect)
    assert _inside(strip.rect, cl.Rect(0, 0, region_w, 900 * s))


@pytest.mark.parametrize("scale", SCALES)
def test_other_chips_drop_before_inspect_last_listed_first(scale):
    s = scale
    region_w = (cl.MIN_CARD_WIDTH + 2 * cl.MARGIN) * s
    layout = cl.pill_placement(region_w, 900 * s, True, s)
    wide = cl.StripSpec((("apply", 250 * s), ("inspect", _width("Inspect", s))))
    strip = cl.strip_placement(layout, region_w, 900 * s, wide)
    assert [key for key, _ in strip.chip_rects] == ["inspect"]
    assert strip.text_rect.w >= cl.STRIP_MIN_TEXT * s
    two = cl.StripSpec((("a", 100 * s), ("b", 100 * s), ("inspect", _width("Inspect", s))))
    kept = cl.strip_placement(layout, region_w, 900 * s, two)
    assert [key for key, _ in kept.chip_rects] == ["a", "inspect"]


def test_tray_hides_when_inspect_and_readable_text_cannot_fit():
    layout = cl.pill_placement(1600, 900, expanded=True)
    spec = _spec(1.0, ("apply", "Apply... (2)"), INSPECT)
    narrow = cl.strip_placement(layout, 1600, 900, spec, insets=(700.0, 700.0))
    assert narrow.hidden and narrow.chip_rects == ()
    huge = cl.strip_placement(layout, 1600, 900, cl.StripSpec((("inspect", 900.0),)))
    assert huge.hidden


def test_insets_that_leave_no_room_are_ignored():
    layout = cl.pill_placement(1600, 900, expanded=True)
    spec = _spec(1.0, ("apply", "Apply... (2)"), INSPECT)
    bare = cl.strip_placement(layout, 1600, 900, spec)
    covered = cl.strip_placement(layout, 1600, 900, spec, insets=(900.0, 900.0))
    assert covered == bare and not bare.hidden
    exact = cl.strip_placement(layout, 1600, 900, spec, insets=(800.0, 800.0))
    assert exact == bare
    shut = cl.strip_placement(layout, 1600, 900, spec, vertical_insets=(450.0, 450.0))
    assert shut == bare
    negative = cl.strip_placement(layout, 1600, 900, spec, (-50.0, None), (-5.0, None))
    assert negative == bare


def test_the_layout_insets_apply_unless_the_caller_passes_its_own():
    layout = cl.pill_placement(1600, 900, True, offset=(-5000.0, 0.0))
    spec = _spec(1.0, INSPECT)
    recorded = SimpleNamespace(**{**vars(layout), "insets": (100.0, 300.0)})
    by_layout = cl.strip_placement(recorded, 1600, 900, spec)
    assert by_layout.rect.x == 100.0
    assert by_layout == cl.strip_placement(layout, 1600, 900, spec, insets=(100.0, 300.0))
    assert cl.strip_placement(recorded, 1600, 900, spec, insets=(0.0, 0.0)).rect.x == 0.0
    assert cl.strip_placement(layout, 1600, 900, spec).rect.x == 0.0


def test_tray_stays_in_the_span_side_regions_leave_uncovered():
    spec = _spec(1.0, INSPECT)
    insets = (100.0, 300.0)
    span = cl.Rect(100.0, 0.0, 1200.0, 900.0)
    for dx, expected_x in ((-200.0, None), (-350.0, 100.0), (200.0, 480.0)):
        layout = cl.pill_placement(1600, 900, True, offset=(dx, 0.0))
        strip = cl.strip_placement(layout, 1600, 900, spec, insets=insets)
        assert strip.rect.w == layout.card_rect.w
        assert strip.rect.x == (layout.card_rect.x if expected_x is None else expected_x)
        assert _inside(strip.rect, span)
    layout = cl.pill_placement(1600, 900, expanded=True)
    narrowed = cl.strip_placement(layout, 1600, 900, spec, insets=(600.0, 600.0))
    assert narrowed.rect == cl.Rect(600.0, layout.card_rect.top + cl.STRIP_GAP, 400.0, 30.0)
    # a card dragged past the bare left edge stops at it, and the tray with it
    off_left = cl.pill_placement(1600, 900, True, offset=(-5000.0, 0.0))
    bare = cl.strip_placement(off_left, 1600, 900, spec)
    assert off_left.card_rect.x == 0 and bare.rect.x == 0
    assert cl.strip_placement(off_left, 1600, 900, spec, insets=None).rect == bare.rect


@pytest.mark.parametrize("scale", SCALES)
def test_tray_keeps_clear_of_headers_drawn_over_the_region(scale):
    s = scale
    region_h = 900 * s
    header = 26 * s
    room = (cl.MARGIN + cl.CARD_HEIGHT + cl.STRIP_GAP + cl.STRIP_HEIGHT) * s
    spec = _spec(s, INSPECT)
    clear = cl.pill_placement(2000, region_h, True, s, offset=(0.0, region_h - room - header))
    above = cl.strip_placement(clear, 2000, region_h, spec, vertical_insets=(0.0, header))
    assert above.rect.y == clear.card_rect.top + cl.STRIP_GAP * s
    assert above.rect.top <= region_h - header
    # a card dragged up to the header: above would still fit the region, not the header
    near = cl.pill_placement(2000, region_h, True, s, offset=(0.0, region_h - room - header + 2))
    assert cl.strip_placement(near, 2000, region_h, spec).rect.y > near.card_rect.top
    below = cl.strip_placement(near, 2000, region_h, spec, vertical_insets=(0.0, header))
    assert below.rect.top == near.card_rect.y - cl.STRIP_GAP * s
    # the tray goes below only above a bottom header, and hides when neither side is clear
    tray = (cl.STRIP_GAP + cl.STRIP_HEIGHT) * s
    raised = cl.pill_placement(2000, region_h, True, s, offset=(0.0, tray + header - cl.MARGIN * s))
    top = region_h - raised.card_rect.top - tray + 1
    shown = cl.strip_placement(raised, 2000, region_h, spec, vertical_insets=(header, top))
    assert shown.rect.y == pytest.approx(header)
    blocked = (header + 1, top)
    hidden = cl.strip_placement(raised, 2000, region_h, spec, vertical_insets=blocked)
    assert hidden.hidden and hidden.hit(*_center(raised.card_rect)) is None


@pytest.mark.parametrize("scale", SCALES)
def test_tray_below_a_card_parked_at_the_top_never_reaches_regions_over_it(scale):
    s = scale
    region_h = 900 * s
    spec = _spec(s, INSPECT)
    # dragged up to its top clamp: the whole card stays in the region, its top at the region's
    parked = cl.pill_placement(2000, region_h, True, s, offset=(0.0, 1e6))
    assert parked.card_rect.top == pytest.approx(region_h)
    # no room above it: the tray goes below the card
    bare = cl.strip_placement(parked, 2000, region_h, spec)
    assert bare.rect.top == pytest.approx(parked.card_rect.y - cl.STRIP_GAP * s)
    # the header and tool header over the card's top row leave the tray below it clear of them
    headers = 52 * s
    below = cl.strip_placement(parked, 2000, region_h, spec, vertical_insets=(0.0, headers))
    assert below.rect == bare.rect and below.rect.top <= region_h - headers
    # a region reaching 6 px (at 1x) into that tray hides it
    deep = region_h - bare.rect.top + 6 * s
    hidden = cl.strip_placement(parked, 2000, region_h, spec, vertical_insets=(0.0, deep))
    assert hidden.hidden and hidden.rect is None and hidden.chip_rects == ()
    point = _center(parked.card_rect)
    assert cl.composer_hit(parked, hidden, *point) == parked.hit(*point)


@pytest.mark.parametrize("scale", SCALES)
def test_tray_above_the_card_never_sits_inside_a_bottom_shelf(scale):
    s = scale
    region_w, region_h = 1600 * s, 900 * s
    spec = _spec(s, INSPECT)
    layout = cl.pill_placement(region_w, region_h, True, s)
    card = layout.card_rect
    assert card.y == pytest.approx(cl.MARGIN * s)
    # a shelf taller than the card: above it the tray would lie wholly inside the shelf
    shelf = cl.strip_placement(layout, region_w, region_h, spec, vertical_insets=(200 * s, 0.0))
    assert shelf.hidden and shelf.rect is None
    edge = card.top + cl.STRIP_GAP * s  # a shelf ending exactly where the tray starts
    flush = cl.strip_placement(layout, region_w, region_h, spec, vertical_insets=(edge, 0.0))
    assert not flush.hidden and flush.rect.y == edge
    over = cl.strip_placement(layout, region_w, region_h, spec, vertical_insets=(edge + 1, 0.0))
    assert over.hidden


@pytest.mark.parametrize("scale", SCALES)
def test_a_shown_tray_always_lies_between_both_vertical_insets(scale):
    s = scale
    region_w, region_h = 2000, 900 * s
    spec = _spec(s, ("apply", "Apply... (2)"), INSPECT)
    pairs = [(0.0, 0.0), (0.0, 26 * s), (0.0, 52 * s), (26 * s, 52 * s), (120 * s, 26 * s)]
    pairs += [(200 * s, 0.0), (200 * s, 52 * s), (300 * s, 300 * s)]
    shown = hidden = 0
    for dy in range(-1000, 1001, 7):
        layout = cl.pill_placement(region_w, region_h, True, s, offset=(0.0, dy * s))
        card = layout.card_rect
        for bottom, top in pairs:
            strip = cl.strip_placement(
                layout, region_w, region_h, spec, vertical_insets=(bottom, top)
            )
            if strip.hidden:
                hidden += 1
                continue
            shown += 1
            assert strip.rect.y >= bottom and strip.rect.top <= region_h - top
            assert strip.rect.y >= card.top or strip.rect.top <= card.y  # never over the card
            for rect in _rects(strip):
                assert _inside(rect, strip.rect)
    assert shown and hidden  # the grid reaches both outcomes


def test_hit_precedence_strip_first_and_card_hits_unchanged():
    layout = cl.pill_placement(1600, 900, expanded=True)
    strip = cl.strip_placement(
        layout, 1600, 900, _spec(1.0, ("cancel", "Cancel generation"), INSPECT)
    )
    assert cl.composer_hit(layout, strip, *_center(strip.dismiss_rect)) == ("job_dismiss",)
    for key, rect in strip.chip_rects:
        assert cl.composer_hit(layout, strip, *_center(rect)) == ("job", key)
        assert cl.composer_hit(layout, strip, rect.x, rect.y) == ("job", key)
    assert cl.composer_hit(layout, strip, *_center(strip.text_rect)) == ("drag",)
    assert cl.composer_hit(layout, strip, *_center(strip.dot_rect)) == ("drag",)
    assert cl.composer_hit(layout, strip, strip.rect.x + 1, strip.rect.y + 1) == ("drag",)
    between = (strip.rect.x + 10, layout.card_rect.top + cl.STRIP_GAP / 2)
    assert cl.composer_hit(layout, strip, *between) is None
    card_rects = [
        layout.prompt_rect,
        layout.generate_rect,
        layout.model_rect,
        layout.collapse_rect,
        layout.settings_rect,
        *layout.tab_rects.values(),
    ]
    for rect in card_rects:
        point = _center(rect)
        assert cl.composer_hit(layout, strip, *point) == layout.hit(*point) != ("drag",)
    corner = (layout.card_rect.right - 2, layout.card_rect.y + 2)
    assert cl.composer_hit(layout, strip, *corner) == ("resize",)
    assert cl.composer_hit(layout, None, *corner) == ("resize",)
    assert cl.composer_hit(layout, None, *_center(strip.dismiss_rect)) is None


@pytest.mark.parametrize("scale", SCALES)
def test_collapsed_pill_gets_only_a_draw_only_indicator(scale):
    s = scale
    pill = cl.pill_placement(1600 * s, 900 * s, False, s)
    strip = cl.strip_placement(pill, 1600 * s, 900 * s, _spec(s, INSPECT))
    assert strip.hidden and strip.rect is None and strip.chip_rects == ()
    indicator, rect = strip.indicator_rect, pill.pill_rect
    assert indicator.h == pytest.approx(cl.INDICATOR_HEIGHT * s)
    assert indicator.x == pytest.approx(rect.x + cl.CARD_RADIUS * s)
    assert indicator.right == pytest.approx(rect.right - cl.CARD_RADIUS * s)
    assert rect.y < indicator.y and indicator.top <= rect.y + 6 * s  # under the prompt field
    assert cl.composer_hit(pill, strip, *_center(indicator)) == ("expand",)
    assert strip.hit(*_center(indicator)) is None


# the composer placement's side regions: a toolbar and a sidebar drawn over a 1600 px viewport
SIDE_INSETS = (56.0, 300.0)
PLACEMENT_SCALES = (1.0, 2.0, 4.0)


@pytest.mark.parametrize("scale", PLACEMENT_SCALES)
def test_tray_follows_the_insets_the_composer_placement_recorded(scale):
    s = scale
    region_w, region_h = 1600 * s, 900 * s
    insets = (SIDE_INSETS[0] * s, SIDE_INSETS[1] * s)
    span = cl.Rect(insets[0], 0.0, region_w - sum(insets), region_h)
    spec = _spec(s, ("apply", "Apply... (2)"), INSPECT)
    offsets = ((0.0, 0.0), (5000.0, 0.0), (-5000.0, 0.0), (120 * s, 200 * s), (5000.0, 5000.0))
    for width in (None, 5000.0):
        for offset in offsets:
            layout = cl.pill_placement(region_w, region_h, True, s, offset, width, insets)
            assert layout.expanded and layout.insets == insets
            strip = cl.strip_placement(layout, region_w, region_h, spec)
            # the recorded insets apply without the caller passing them again
            explicit = cl.strip_placement(layout, region_w, region_h, spec, insets=insets)
            assert strip == explicit and not strip.hidden
            # the card already stays clear of both side regions, so the tray keeps its x and width
            assert (strip.rect.x, strip.rect.w) == (layout.card_rect.x, layout.card_rect.w)
            assert _inside(strip.rect, span)
            for rect in _rects(strip):
                assert _inside(rect, strip.rect)


@pytest.mark.parametrize("scale", PLACEMENT_SCALES)
def test_a_pill_standing_in_for_the_card_gets_only_the_indicator(scale):
    s = scale
    insets = (SIDE_INSETS[0] * s, SIDE_INSETS[1] * s)
    # one pixel short of the minimum card with its margins: beside the sidebar, then in height
    narrow_w = sum(insets) + (cl.MIN_CARD_WIDTH + 2 * cl.MARGIN) * s - 1
    short_h = (cl.CARD_HEIGHT + 2 * cl.MARGIN) * s - 1
    spec = _spec(s, ("apply", "Apply... (2)"), INSPECT)
    for region_w, region_h, side in ((narrow_w, 900 * s, insets), (1800 * s, short_h, (0.0, 0.0))):
        shown = cl.pill_placement(region_w, region_h, True, s, width=cl.CARD_WIDTH * s, insets=side)
        assert not shown.expanded and not shown.card_fits
        strip = cl.strip_placement(shown, region_w, region_h, spec)
        assert strip.hidden and strip.rect is None and strip.chip_rects == ()
        collapsed = cl.pill_placement(region_w, region_h, False, s, insets=side)
        assert strip == cl.strip_placement(collapsed, region_w, region_h, spec)
        indicator = strip.indicator_rect
        assert _inside(indicator, shown.pill_rect)
        # the indicator takes no click: the pill keeps its own, which opens the lane's form
        assert strip.hit(*_center(indicator)) is None
        assert cl.composer_hit(shown, strip, *_center(indicator)) == ("form",)
        assert cl.composer_hit(shown, strip, *_center(shown.pill_rect)) == ("form",)
    # closing the sidebar brings the card back, and the tray with it
    region_w, toolbar = narrow_w, (insets[0], 0.0)
    card = cl.pill_placement(region_w, 900 * s, True, s, width=cl.CARD_WIDTH * s, insets=toolbar)
    assert card.expanded and card.card_fits
    tray = cl.strip_placement(card, region_w, 900 * s, spec)
    assert not tray.hidden and tray.rect.x == card.card_rect.x and tray.rect.x >= insets[0]


def test_the_placement_and_the_tray_ignore_the_same_insets():
    spec = _spec(1.0, INSPECT)
    plain = cl.pill_placement(1600, 900, expanded=True)
    bare = cl.strip_placement(plain, 1600, 900, spec)
    for unusable in ((800.0, 800.0), (900.0, 900.0), (-50.0, None)):
        layout = cl.pill_placement(1600, 900, True, insets=unusable)
        assert layout.insets == (0.0, 0.0) and layout.card_rect == plain.card_rect
        assert cl.strip_placement(layout, 1600, 900, spec) == bare
        assert cl.strip_placement(layout, 1600, 900, spec, insets=unusable) == bare
    # one pixel of span left: both keep the insets, so the pill stands in and the tray stays out
    kept = cl.pill_placement(1600, 900, True, insets=(799.0, 800.0))
    assert kept.insets == (799.0, 800.0) and not kept.expanded and not kept.card_fits
    assert cl.strip_placement(kept, 1600, 900, spec).hidden
