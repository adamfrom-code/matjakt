import assert from "node:assert/strict";
import { Blob } from "node:buffer";
import test from "node:test";

import { delaSparbild, kanDelaSparbild } from "../frontend/app/src/views/sparbild.js";

const bild = {
  blob: new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: "image/png" }),
  dataUrl: "data:image/png;base64,iVBORw==",
  filnamn: "matjakt-sparat-2026-09.png",
};

test("H4: textstöd eller saknat Web Share-stöd öppnar ingen delning", async () => {
  const webbläsare = {
    canShare: data => !data.files,
    share: () => assert.fail("dela bara när själva PNG-filen stöds"),
  };
  assert.equal(kanDelaSparbild(bild, webbläsare, {}), false);
  assert.equal(await delaSparbild(bild, webbläsare, {}), "kan-inte");
  assert.equal(await delaSparbild(bild, {}, {}), "kan-inte");
});

test("H4: ett fel i delningsarket lämnar nedladdningsvägen tillgänglig", async () => {
  const webbläsare = {
    canShare: () => true,
    share: () => Promise.reject(Object.assign(new Error("Blockerad"), { name: "NotAllowedError" })),
  };
  assert.equal(kanDelaSparbild(bild, webbläsare, {}), true);
  assert.equal(await delaSparbild(bild, webbläsare, {}), "kan-inte");
});

test("H4: de paketerade apparna delar filen från cache via Capacitors brygga", async () => {
  for (const plattform of ["ios", "android"]) {
    const anrop = [];
    const uri = "file:///cache/matjakt-sparat-2026-09.png";
    const capacitor = {
      isNativePlatform: () => true,
      isPluginAvailable: namn => Boolean(capacitor.Plugins[namn]),
      getPlatform: () => plattform,
      Plugins: {
        Filesystem: {
          readdir: async () => ({ files: [
            { name: "gammal.png", type: "file", mtime: Date.now() - 172800000 },
            { name: "ny.png", type: "file", mtime: Date.now() },
          ] }),
          deleteFile: async data => anrop.push(data.path),
          writeFile: async data => { anrop.push(data); return { uri }; },
        },
        Share: {
          share: async data => {
            anrop.push(data);
            if (plattform === "ios") throw new Error("Share canceled");
          },
        },
      },
    };
    assert.equal(kanDelaSparbild(bild, {}, capacitor), true);
    assert.equal(await delaSparbild(bild, {}, capacitor), plattform === "ios" ? "avbruten" : "delad");
    const [gammalFil, cachefil, delning] = anrop;
    assert.equal(gammalFil, "sparbilder/gammal.png");
    assert.equal(cachefil.directory, "CACHE");
    assert.match(cachefil.path, /^sparbilder\/\d+-matjakt-sparat-2026-09\.png$/);
    assert.equal(cachefil.data, "iVBORw==");
    assert.deepEqual(delning.files, [uri]);
  }
});
