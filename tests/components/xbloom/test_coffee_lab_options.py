"""Adding and editing bags in Configure."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.xbloom.config_flow import XBloomOptionsFlow

from .test_coffee_lab_lab import _bag, _lab


def _flow(lab):
    entry = MagicMock()
    entry.runtime_data = SimpleNamespace(
        coffee_lab=lab, coordinator=SimpleNamespace(cloud_logged_in=False)
    )
    flow = XBloomOptionsFlow(entry)
    flow.config_entry = entry
    flow.hass = MagicMock()
    return flow


async def test_bags_are_offered_only_while_coffee_lab_is_on():
    off = await _flow(None).async_step_init()
    assert "add_bag" not in off["menu_options"]
    on = await _flow(await _lab()).async_step_init()
    assert {"add_bag", "edit_bag"} <= set(on["menu_options"])


async def test_adding_a_bag_with_an_amount_counts_it_down():
    lab = await _lab()
    result = await _flow(lab).async_step_add_bag(
        {"name": "Kenya", "remaining_g": 250.0, "status": "unopened", "roaster": ""}
    )
    assert result["type"] == "create_entry"
    [bean] = await lab.store.async_list_beans()
    assert (bean.name, bean.tracked, bean.remaining_g, bean.roaster) == ("Kenya", True, 250.0, "")


async def test_a_bag_needs_a_name():
    lab = await _lab()
    result = await _flow(lab).async_step_add_bag({"name": "  ", "status": "unopened"})
    assert result["errors"] == {"name": "required"}
    assert await lab.store.async_list_beans() == []


async def test_editing_with_no_bags_says_so():
    result = await _flow(await _lab()).async_step_edit_bag()
    assert result == {"type": "abort", "reason": "no_bags"}


async def test_editing_a_bag_keeps_its_id_and_a_new_amount_starts_counting():
    lab = await _lab()
    bag = await _bag(lab, tracked=False, remaining_g=None, status="open")
    flow = _flow(lab)
    form = await flow.async_step_edit_bag({"bag": bag.id})
    assert form["step_id"] == "edit_bag_details"
    result = await flow.async_step_edit_bag_details(
        {"name": "Kenya AA", "status": "open", "remaining_g": 120.0, "country": "Kenya"}
    )
    assert result["type"] == "create_entry"
    after = await lab.store.async_get_bean(bag.id)
    assert (after.name, after.country, after.tracked, after.remaining_g) == (
        "Kenya AA", "Kenya", True, 120.0
    )


async def test_a_field_emptied_in_the_form_is_cleared():
    lab = await _lab()
    bag = await _bag(lab, status="open", roaster="Somewhere", bag_size_g=250.0)
    flow = _flow(lab)
    await flow.async_step_edit_bag({"bag": bag.id})
    # The form sends no key at all for a field someone emptied.
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "open"})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.roaster, after.bag_size_g) == ("", None)


async def test_editing_a_bag_sets_and_clears_where_and_when_it_was_made():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    flow = _flow(lab)
    await flow.async_step_edit_bag({"bag": bag.id})
    await flow.async_step_edit_bag_details({
        "name": "Kenya", "status": "open", "roast_date": "2026-09-12",
        "producer": "Gatomboya Cooperative", "altitude_m": 1800.0})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.roast_date, after.producer, after.altitude_m) == ("2026-09-12", "Gatomboya Cooperative", 1800.0)
    await flow.async_step_edit_bag({"bag": bag.id})
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "open"})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.roast_date, after.producer, after.altitude_m) == ("", "", None)


async def test_the_bag_form_keeps_an_altitude_range_and_refuses_one_upside_down():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    flow = _flow(lab)
    await flow.async_step_edit_bag({"bag": bag.id})
    result = await flow.async_step_edit_bag_details(
        {"name": "Kenya", "status": "open", "altitude_m": 1650.0, "altitude_max_m": 1300.0})
    assert result["errors"] == {"altitude_max_m": "altitude_range"}
    await flow.async_step_edit_bag_details(
        {"name": "Kenya", "status": "open", "altitude_m": 1300.0, "altitude_max_m": 1650.0})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.altitude_m, after.altitude_max_m) == (1300.0, 1650.0)


async def test_editing_a_bag_sets_clears_and_checks_its_shop_page():
    lab = await _lab()
    bag = await _bag(lab, status="open")
    flow = _flow(lab)
    await flow.async_step_edit_bag({"bag": bag.id})
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "open",
                                            "product_url": "https://shop.example/p/1"})
    assert (await lab.store.async_get_bean(bag.id)).product_url == "https://shop.example/p/1"
    await flow.async_step_edit_bag({"bag": bag.id})
    result = await flow.async_step_edit_bag_details({"name": "Kenya", "status": "open",
                                                     "product_url": "not a link"})
    assert result["errors"] == {"product_url": "product_url"}
    assert (await lab.store.async_get_bean(bag.id)).product_url == "https://shop.example/p/1"
    await flow.async_step_edit_bag({"bag": bag.id})
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "open"})
    assert (await lab.store.async_get_bean(bag.id)).product_url == ""


async def test_an_edit_leaves_an_unchanged_shop_page_unwritten():
    # A database's own "Product URL" column of another type is refused on
    # write; an edit that does not touch the link must not trip over it.
    from unittest.mock import AsyncMock
    lab = await _lab()
    bag = await _bag(lab, status="open")
    flow = _flow(lab)
    real = lab.store.async_update_bean
    lab.store.async_update_bean = AsyncMock(side_effect=real)
    await flow.async_step_edit_bag({"bag": bag.id})
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "open"})
    assert "product_url" not in lab.store.async_update_bean.call_args.kwargs


async def test_the_form_does_not_undo_a_brew_made_while_it_was_open():
    lab = await _lab()
    bag = await _bag(lab, status="unopened", tracked=True, remaining_g=100.0)
    flow = _flow(lab)
    await flow.async_step_edit_bag({"bag": bag.id})
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1")
    # Handed back as it was shown; only the roaster is an edit. The first try
    # is refused, and the bag is still compared with what was first shown.
    given = {"status": "unopened", "remaining_g": 100.0, "roaster": "Somewhere"}
    assert (await flow.async_step_edit_bag_details({"name": "", **given}))["errors"]
    await flow.async_step_edit_bag_details({"name": "Kenya", **given})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.roaster, after.status, after.remaining_g) == ("Somewhere", "open", 82.0)


async def test_a_status_and_amount_changed_in_the_form_are_kept():
    lab = await _lab()
    bag = await _bag(lab, status="open", tracked=True, remaining_g=100.0)
    flow = _flow(lab)
    await flow.async_step_edit_bag({"bag": bag.id})
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "archived", "remaining_g": 60.0})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.status, after.remaining_g) == ("archived", 60.0)


async def test_an_amount_given_for_a_bag_finished_meanwhile_opens_it_and_a_finished_one_stays():
    lab = await _lab()
    bag = await _bag(lab, status="open", tracked=True, remaining_g=18.0)
    flow = _flow(lab)
    await flow.async_step_edit_bag({"bag": bag.id})
    await lab.async_consume(bean_id=bag.id, grams=18, run_id="r1")
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "open", "remaining_g": 50.0})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.status, after.remaining_g) == ("open", 50.0)
    await flow.async_step_edit_bag({"bag": bag.id})
    await flow.async_step_edit_bag_details({"name": "Kenya", "status": "finished", "remaining_g": 10.0})
    after = await lab.store.async_get_bean(bag.id)
    assert (after.status, after.remaining_g) == ("finished", 10.0)
