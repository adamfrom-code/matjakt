import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { ikvallMeta } from "../frontend/app/src/views/ikvall.js";

const recipe = { tid: 25, servings: 4 };
test("Ikväll visar planens tre portioner, inte receptets fyra", () => {
  assert.equal(ikvallMeta(recipe, 3), "25 min · 3 portioner");
});
test("Ikväll använder dagens faktiska närvaro och singular", () => {
  assert.equal(ikvallMeta(recipe, 1), "25 min · 1 portion");
  assert.equal(ikvallMeta(recipe, 6), "25 min · 6 portioner");
});
test("Okänd närvaro blir inte ett påhittat portionsantal", () => {
  assert.equal(ikvallMeta(recipe, null), "25 min");
});
test("Hem skickar närvaron för just den planerade hjälten", () => {
  const app = readFileSync(new URL("../frontend/app/app.js", import.meta.url), "utf8");
  assert.match(app, /meta: ikvallMeta\(heroRecipe, presenceForDay\(heroIndex\)\)/);
});
