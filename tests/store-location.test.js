import test from "node:test";
import assert from "node:assert/strict";
import { createStoreLocation } from "../frontend/app/src/services/store-location.js";

test("platsen uppdateras utan knapp, och ett senare nej rensar platsen", () => {
  const calls = [];
  const positions = [];
  const location = createStoreLocation({
    getCurrentPosition: (...args) => calls.push(args),
  }, position => positions.push(position));
  location.refresh();
  location.refresh();
  assert.equal(calls.length, 1);
  calls[0][0]({ coords: { latitude: 60.67451, longitude: 17.14171 } });
  location.refresh();
  calls[1][1]({ code: 1 });
  assert.deepEqual(positions, [{ lat: 60.675, lon: 17.142 }, null]);
});

test("ett manuellt postnummer vinner över ett sent GPS-svar", () => {
  let success;
  const positions = [];
  const location = createStoreLocation({
    getCurrentPosition: callback => { success = callback; },
  }, position => positions.push(position));
  location.refresh();
  location.usePostcode();
  success({ coords: { latitude: 60.6745, longitude: 17.1417 } });
  assert.deepEqual(positions, []);
});
