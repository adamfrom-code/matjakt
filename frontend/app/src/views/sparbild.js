const STORLEK = 1080;
const DOMÄN = "matjakt.store";
const CACHE = "sparbilder";

function somDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const läsare = new FileReader();
    läsare.onerror = () => reject(läsare.error);
    läsare.onload = () => resolve(läsare.result);
    läsare.readAsDataURL(blob);
  });
}

export async function skapaSparbild({ kronor, lång, år, nyckel }, beskrivning) {
  // Ladda samma lokala typsnitt även när hjältesiffran ännu inte har ritats.
  await Promise.allSettled([
    document.fonts?.load("400 220px Newsreader"),
    document.fonts?.load("600 32px Archivo"),
  ]);

  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = STORLEK;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("Canvas saknas");

  // Sparat-vyns mörka hjälteyta och fasta ljusa designfärger för en bild
  // som ser likadan ut hos mottagaren oavsett systemtema.
  const bläck = "#16191B";
  const papper = "#ECEEEF";
  ctx.fillStyle = bläck;
  ctx.fillRect(0, 0, STORLEK, STORLEK);

  function text(sträng, x, y, font, färg, bredd) {
    ctx.font = font;
    ctx.fillStyle = färg;
    ctx.fillText(sträng, x, y, bredd);
  }

  ctx.fillStyle = "#8A1F42";
  ctx.fillRect(88, 88, 248, 58);
  text("MIN MATMÅNAD", 108, 126, "600 26px Archivo, sans-serif", "#FFFFFF", 208);
  ctx.strokeStyle = "#626B6F";
  ctx.lineWidth = 2;
  for (const y of [190, 831]) {
    ctx.beginPath();
    ctx.moveTo(88, y);
    ctx.lineTo(992, y);
    ctx.stroke();
  }

  text("Jag sparade", 88, 333, "400 82px Newsreader, Georgia, serif", papper, 904);
  text(`${kronor.toLocaleString("sv-SE")} kr`, 80, 558,
    "400 232px Newsreader, Georgia, serif", papper, 912);
  text(`på maten hittills i ${lång} ${år}`, 88, 632, "600 37px Archivo, sans-serif", papper, 904);
  text("Jämfört med den dyraste jämförbara butiken", 88, 744,
    "400 30px Archivo, sans-serif", "#C5CCD0", 904);

  text("Matjakt", 88, 970, "400 76px Newsreader, Georgia, serif", papper, 460);
  ctx.textAlign = "right";
  text(DOMÄN, 992, 966, "600 35px Archivo, sans-serif", papper, 380);

  const blob = await new Promise(resolve => canvas.toBlob(resolve, "image/png"));
  if (!blob) throw new Error("Sparbilden kunde inte kodas");
  return {
    blob,
    dataUrl: await somDataUrl(blob),
    filnamn: `matjakt-sparat-${nyckel}.png`,
    beskrivning,
  };
}

function webbdelning(bild, navigator) {
  if (!navigator?.share || !navigator.canShare || typeof File !== "function") return null;
  const data = { files: [new File([bild.blob], bild.filnamn, { type: "image/png" })] };
  return navigator.canShare(data) ? data : null;
}

function nativeDelning(capacitor) {
  if (!capacitor?.isNativePlatform?.()) return null;
  const { Share, Filesystem } = capacitor.Plugins ?? {};
  return capacitor.isPluginAvailable?.("Share") && capacitor.isPluginAvailable?.("Filesystem")
    ? { Share, Filesystem } : null;
}

export function kanDelaSparbild(bild, navigator = globalThis.navigator, capacitor = globalThis.Capacitor) {
  try {
    return Boolean(nativeDelning(capacitor) || webbdelning(bild, navigator));
  } catch {
    return false;
  }
}

async function delaFrånCache(bild, { Share, Filesystem }) {
  // Behåll nyss delade filer så att mottagaren hinner läsa dem även när
  // Androids väljare redan stängts. Städa gamla filer i vår egen cachemapp.
  const directory = "CACHE";
  const gamla = await Filesystem.readdir({ directory, path: CACHE }).catch(() => null);
  const gräns = Date.now() - 24 * 60 * 60 * 1000;
  await Promise.allSettled((gamla?.files ?? [])
    .filter(fil => fil.type === "file" && fil.mtime > 0 && fil.mtime < gräns)
    .map(fil => Filesystem.deleteFile({ directory, path: `${CACHE}/${fil.name}` })));

  const { uri } = await Filesystem.writeFile({
    directory,
    path: `${CACHE}/${Date.now()}-${bild.filnamn}`,
    data: bild.dataUrl.split(",")[1],
    recursive: true,
  });
  await Share.share({ files: [uri], dialogTitle: "Dela sparbilden" });
}

export async function delaSparbild(bild, navigator = globalThis.navigator, capacitor = globalThis.Capacitor) {
  try {
    const native = nativeDelning(capacitor);
    if (native) {
      await delaFrånCache(bild, native);
    } else {
      const data = webbdelning(bild, navigator);
      if (!data) return "kan-inte";
      // Kör direkt efter klicket. PNG:n har redan skapats i förhandsvisningen.
      await navigator.share(data);
    }
    return "delad";
  } catch (fel) {
    return fel?.name === "AbortError" || fel?.message === "Share canceled" ? "avbruten" : "kan-inte";
  }
}
