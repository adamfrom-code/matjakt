import { readFile } from "node:fs/promises";
import assert from "node:assert/strict";
import test from "node:test";

const fixtureUrl = new URL("../frontend/app/data/recipes.json", import.meta.url);

test("offline: varje recept behåller tillagningsstegen från reservbanken", async () => {
  const originals = JSON.parse(await readFile(fixtureUrl, "utf8"));
  assert.ok(originals.length > 0);
  const oldDoc = globalThis.document;
  const oldFetch = globalThis.fetch;
  try {
    globalThis.document = { querySelector: () => null, baseURI: new URL("../frontend/app/", import.meta.url).href };
    globalThis.fetch = async url => {
      if (String(url).startsWith("/api/")) throw new Error("offline");
      assert.equal(String(url), fixtureUrl.href);
      return { ok: true, json: async () => originals };
    };
    const { loadRecipes } = await import("../frontend/app/src/data/recipes.js");
    const actual = await loadRecipes();
    assert.equal(actual.length, originals.length);
    for (const [index, recipe] of actual.entries()) {
      assert.ok(originals[index].instructions.length, recipe.id);
      assert.deepEqual(recipe.steg, originals[index].instructions, recipe.id);
    }
  } finally {
    globalThis.fetch = oldFetch;
    if (oldDoc === undefined) delete globalThis.document; else globalThis.document = oldDoc;
  }
});
