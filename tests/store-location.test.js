import test from "node:test";
import assert from "node:assert/strict";
import { createStoreLocation, storeGeolocation } from "../frontend/app/src/services/store-location.js";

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

const nativeLocation = Geolocation => storeGeolocation({
  geolocation: { getCurrentPosition() { assert.fail("Webbkomponenten får inte fråga i mobilappen"); } },
}, { isNativePlatform: () => true, Plugins: { Geolocation } });

const readPosition = geolocation => new Promise((resolve, reject) => {
  geolocation.getCurrentPosition(resolve, reject, { timeout: 10000 });
});

test("inbyggd plattform frågar om grov plats och återanvänder ett tillstånd", async () => {
  let coarseLocation = "prompt";
  let asks = 0;
  let reads = 0;
  const coordinates = { latitude: 59.332, longitude: 18.066 };
  const locator = nativeLocation({
    checkPermissions: async () => ({ coarseLocation }),
    requestPermissions: async options => {
      assert.deepEqual(options, { permissions: ["coarseLocation"] });
      asks++;
      coarseLocation = "granted";
      return { coarseLocation };
    },
    getCurrentPosition: async options => {
      assert.deepEqual(options, { timeout: 10000, enableHighAccuracy: false, maximumAge: 0 });
      reads++;
      return { coords: coordinates };
    },
  });
  assert.deepEqual((await readPosition(locator)).coords, coordinates);
  assert.deepEqual((await readPosition(locator)).coords, coordinates);
  assert.equal(asks, 1);
  assert.equal(reads, 2);
});

test("ett nekat inbyggt tillstånd öppnar ingen ny dialog", async () => {
  const locator = nativeLocation({
    checkPermissions: async () => ({ coarseLocation: "denied" }),
    requestPermissions: () => assert.fail("ett nekat tillstånd får inte begäras igen"),
  });
  await assert.rejects(readPosition(locator), { code: 1 });
});

test("webben använder webbläsarens egen platsfunktion", () => {
  const geolocation = { getCurrentPosition() {} };
  assert.equal(storeGeolocation({ geolocation }), geolocation);
});
