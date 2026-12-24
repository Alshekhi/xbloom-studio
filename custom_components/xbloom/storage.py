"""Local recipe library backed by HA's `Store` helper.

One file per config entry, persisted under
``<config>/.storage/xbloom.recipes.<entry_id>``. The schema is just the list
of Recipe dicts that ``xbloom.client._parse_recipe`` produces; we
don't transform on the way in or out.

API:
    store = XBloomRecipeStore(hass, entry_id)
    await store.async_load()                 # -> list[dict]
    await store.async_add(recipe)            # insert, under a free name and id
    await store.async_remove(name)           # name-keyed delete
    await store.async_replace(recipe)        # id-keyed upsert (edit flow)
    await store.async_delete(table_id)       # id-keyed delete
    await store.async_replace_all(recipes)   # bulk overwrite
    await store.async_clear()                # wipe (entry uninstall)
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Collection
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .recipe_edit import repaired

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
_STORE_KEY_FMT = "xbloom.recipes.{entry_id}"


def _new_id() -> str:
    return f"local-{uuid.uuid4()}"


# On a recipe of the account's that was changed here while signed out.
CHANGED_SIGNED_OUT = "changed_signed_out"


def changed_here(recipe: dict) -> dict:
    """A recipe as saved by an edit made while signed out.

    The next sign-in must not put the account's copy over it without asking.
    """
    if recipe.get("id") and not str(recipe["id"]).startswith("local-"):
        return {**recipe, CHANGED_SIGNED_OUT: True}
    return recipe


def own_copy(recipe: dict) -> dict:
    """A copy that no longer stands for the account's recipe: the archive hides
    whatever has the id it holds."""
    return {**{k: v for k, v in recipe.items() if k != CHANGED_SIGNED_OUT}, "id": _new_id()}


def _with_ids(recipes: list[dict]) -> list[dict]:
    """The recipes, each with a text id no other has: earlier versions saved some without."""
    seen: set[str] = set()
    out = []
    for recipe in recipes:
        recipe_id = str(recipe.get("id") or "")
        if not recipe_id or recipe_id in seen:
            recipe_id = _new_id()
        if recipe.get("id") != recipe_id:
            recipe = {**recipe, "id": recipe_id}
        seen.add(recipe_id)
        out.append(recipe)
    return out


class XBloomRecipeStore:
    """Per-entry recipe library."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, _STORE_KEY_FMT.format(entry_id=entry_id)
        )
        self._cache: list[dict] | None = None

    async def async_load(self) -> list[dict]:
        """Load recipes from disk (cached after the first read)."""
        if self._cache is not None:
            return self._cache
        data = await self._store.async_load()
        if data is None:
            self._cache = []
        else:
            loaded = list(data.get("recipes", []))
            self._cache = _with_ids([repaired(r) for r in loaded])
            if self._cache != loaded:
                await self._store.async_save({"recipes": self._cache})
        _LOGGER.debug("xbloom store loaded %d recipes for entry %s",
                      len(self._cache), self._entry_id)
        return self._cache

    async def async_replace_all(self, recipes: list[dict]) -> None:
        """Overwrite the whole library with `recipes`. Used by the migration
        bootstrap (Commit 2 imports the old captured-body snapshot once)."""
        self._cache = list(recipes)
        await self._store.async_save({"recipes": self._cache})

    async def async_add(
        self, recipe: dict, *, replace: bool = False, taken_ids: Collection[str] = (),
    ) -> dict:
        """Add a recipe, and return it as saved. Raises ValueError without a name.

        One of the same name is never replaced unless `replace` asks for it:
        the new one gets a number instead. A recipe with no id, or one already
        in use here or in `taken_ids`, gets one of its own: everything that
        picks, edits, archives or deletes a recipe goes by it. `taken_ids` are
        the archived ones: one of those still held here is out of sight, so it
        is neither replaced nor counted as having the name.
        """
        name = (recipe.get("name") or "").strip()
        if not name:
            raise ValueError("Recipe is missing a non-empty 'name' field")

        recipes = list(await self.async_load())
        seen = {i: r for i, r in enumerate(recipes) if str(r["id"]) not in taken_ids}
        existing_idx = next(
            (i for i, r in seen.items() if str(r.get("name") or "").strip() == name), None
        )
        if existing_idx is not None and replace:
            saved = changed_here({**recipe, "name": name, "id": recipes[existing_idx]["id"]})
            recipes[existing_idx] = saved
            _LOGGER.info("xbloom store: replaced existing recipe %r", name)
        else:
            names = {str(r.get("name") or "").casefold() for r in seen.values()}
            free, number = name, 2
            while free.casefold() in names:
                free, number = f"{name} {number}", number + 1
            ids = {str(r["id"]) for r in recipes} | set(taken_ids)
            recipe_id = str(recipe.get("id") or "")
            saved = {**recipe, "name": free,
                     "id": recipe_id if recipe_id and recipe_id not in ids else _new_id()}
            recipes.append(saved)
            _LOGGER.info("xbloom store: added recipe %r (now %d total)", free, len(recipes))
        self._cache = recipes
        await self._store.async_save({"recipes": recipes})
        return saved

    async def async_remove(self, name: str) -> bool:
        """Remove the recipe with this name. Returns True if it existed."""
        recipes = await self.async_load()
        before = len(recipes)
        recipes = [r for r in recipes if r.get("name") != name]
        removed = len(recipes) < before
        if removed:
            self._cache = recipes
            await self._store.async_save({"recipes": recipes})
            _LOGGER.info("xbloom store: removed recipe %r", name)
        return removed

    async def async_replace(self, recipe: dict) -> None:
        """Insert or overwrite a recipe by its 'id' (tableId).

        Used by the edit flow where the user re-saves a recipe
        under the same tableId. Preserves all keys including the `meta`
        sub-object — this is a full-dict overwrite with no key
        filtering, matching `async_replace_all` semantics on a single slot.
        """
        table_id = (recipe.get("id") or "").strip()
        if not table_id:
            raise ValueError("Recipe is missing 'id'")
        recipes = await self.async_load()
        idx = next(
            (i for i, r in enumerate(recipes) if r.get("id") == table_id),
            None,
        )
        if idx is None:
            recipes.append(recipe)
            _LOGGER.info("xbloom store: added recipe id=%s", table_id)
        else:
            recipes[idx] = recipe
            _LOGGER.info("xbloom store: replaced recipe id=%s", table_id)
        self._cache = recipes
        await self._store.async_save({"recipes": recipes})

    async def async_delete(self, table_id: str) -> bool:
        """Delete a recipe by its 'id' (tableId). Returns True if removed."""
        recipes = await self.async_load()
        before = len(recipes)
        recipes = [r for r in recipes if r.get("id") != table_id]
        removed = len(recipes) < before
        if removed:
            self._cache = recipes
            await self._store.async_save({"recipes": recipes})
            _LOGGER.info("xbloom store: deleted recipe id=%s", table_id)
        return removed

    async def async_clear(self) -> None:
        """Wipe the library. (Used on entry uninstall.)"""
        await self._store.async_remove()
        self._cache = []


# Where an archived recipe's cloud copy stands, recorded when it is archived.
CLOUD_KEPT = "kept"        # still in the xBloom cloud; only hidden here
CLOUD_REMOVED = "removed"  # deleted from the cloud when archived
CLOUD_NONE = "none"        # archived while signed out; the cloud was not touched

_ARCHIVE_KEY_FMT = "xbloom.recipe_archive.{entry_id}"


class XBloomRecipeArchive:
    """Recipes put aside, per entry, each held whole so it can come back.

    Persisted under ``<config>/.storage/xbloom.recipe_archive.<entry_id>`` as a
    list of ``{"recipe": <Recipe dict>, "archived_at": <iso>, "cloud": <CLOUD_*>}``.
    A recipe is archived by its id; the library hides every archived id,
    whichever source it comes from.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, _ARCHIVE_KEY_FMT.format(entry_id=entry_id)
        )
        self._cache: list[dict] | None = None

    async def async_load(self) -> list[dict]:
        if self._cache is None:
            loaded = list((await self._store.async_load() or {}).get("recipes", []))
            recipes = _with_ids([repaired(e["recipe"]) for e in loaded])
            self._cache = [{**e, "recipe": r} for e, r in zip(loaded, recipes)]
            if self._cache != loaded:
                await self._store.async_save({"recipes": self._cache})
        return self._cache

    @property
    def entries(self) -> list[dict]:
        """What is archived, oldest first; empty until loaded."""
        return list(self._cache or [])

    def ids(self) -> set[str]:
        return {str(e["recipe"].get("id")) for e in self._cache or []}

    def get(self, recipe_id: str) -> dict | None:
        return next(
            (e for e in self._cache or [] if str(e["recipe"].get("id")) == recipe_id),
            None,
        )

    async def async_add(self, recipe: dict, archived_at: str, cloud: str) -> dict:
        entries = [
            e for e in await self.async_load()
            if str(e["recipe"].get("id")) != str(recipe.get("id"))
        ]
        entry = {"recipe": dict(recipe), "archived_at": archived_at, "cloud": cloud}
        entries.append(entry)
        self._cache = entries
        await self._store.async_save({"recipes": entries})
        return entry

    async def async_remove(self, recipe_id: str) -> None:
        entries = [
            e for e in await self.async_load()
            if str(e["recipe"].get("id")) != recipe_id
        ]
        self._cache = entries
        await self._store.async_save({"recipes": entries})
