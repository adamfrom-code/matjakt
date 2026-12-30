import test from "node:test";
import assert from "node:assert/strict";
import { weekShareText, shareWeek } from "../frontend/app/src/services/week-share.js";

const days = ["måndag", "tisdag", "onsdag", "torsdag", "fredag", "lördag", "söndag"];
const plan = [{ namn: "Köttbullar med mos", portionspris: 12 }, null, { namn: "Fiskpinnar", budget: 200 }];

test("delning bevarar dagordning och visar bara maträtterna", () => {
  const text = weekShareText(plan, days);
  assert.equal(text, "Veckans middagar – Matjakt\nMåndag: Köttbullar med mos\nOnsdag: Fiskpinnar");
  assert.doesNotMatch(text, /12|200|kr|Tisdag/);
});
test("ingen delning för tom vecka eller namnlösa poster", () => {
  assert.equal(weekShareText([null, {}, { namn: " " }], days), "");
});
test("extra dag i äldre sparad vecka tappas inte", () => {
  assert.match(weekShareText([...Array(7).fill(null), { namn: "Soppa" }], days), /Dag 8: Soppa/);
});
test("systemdelning skickar bara den valda menyn", async () => {
  let payload;
  assert.equal(await shareWeek("Måndag: Soppa", { share: async p => { payload = p; } }), "shared");
  assert.deepEqual(payload, { title: "Veckans middagar", text: "Måndag: Soppa" });
});
test("avbruten delning kopierar inget", async () => {
  const navigator = { share: async () => { throw Object.assign(new Error(), { name: "AbortError" }); }, clipboard: { writeText: async () => assert.fail() } };
  assert.equal(await shareWeek("Meny", navigator), "cancelled");
});
test("urklippet används när systemdelning saknas", async () => {
  let copied;
  assert.equal(await shareWeek("Meny", { clipboard: { writeText: async t => { copied = t; } } }), "copied");
  assert.equal(copied, "Meny");
});
test("fel i delning och urklipp lämnar manuell kopiering", async () => {
  const reject = async () => { throw new Error("unavailable"); };
  assert.equal(await shareWeek("Meny", { share: reject, clipboard: { writeText: reject } }), "manual");
  assert.equal(await shareWeek("Meny", {}), "manual");
});
test("tom text startar ingen delning", async () => {
  assert.equal(await shareWeek("", { share: async () => assert.fail() }), "empty");
});
