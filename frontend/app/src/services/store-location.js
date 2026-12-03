/** Använd webbläsarens platsbehörighet. Koordinaterna stannar i sessionen. */
export function createStoreLocation(geolocation, onLocation) {
  let pending = false;
  let manual = false;

  function refresh() {
    if (!geolocation || pending || manual) return;
    pending = true;
    const finish = position => {
      pending = false;
      if (!manual) onLocation(position);
    };
    geolocation.getCurrentPosition(({ coords }) => {
      finish({ lat: Number(coords.latitude.toFixed(3)), lon: Number(coords.longitude.toFixed(3)) });
    }, error => {
      // Ett tillfälligt nät- eller GPS-fel ersätter aldrig en hittad plats.
      if (error.code === 1) finish(null);
      else pending = false;
    }, { timeout: 10000 });
  }

  return { refresh, usePostcode: () => { manual = true; } };
}

/** Inbyggd platsbehörighet i appen, webbläsarens behörighet på webben. */
export function storeGeolocation(navigator, capacitor) {
  if (!capacitor?.isNativePlatform?.()) return navigator?.geolocation;
  const geolocation = capacitor.Plugins?.Geolocation;
  if (!geolocation) return null;

  async function getPosition(options) {
    let { coarseLocation } = await geolocation.checkPermissions();
    if (coarseLocation === "prompt") {
      ({ coarseLocation } = await geolocation.requestPermissions({ permissions: ["coarseLocation"] }));
    }
    if (coarseLocation !== "granted") return null;
    return geolocation.getCurrentPosition({ ...options, enableHighAccuracy: false, maximumAge: 0 });
  }

  return {
    getCurrentPosition(success, failure, options) {
      getPosition(options).then(position => {
        if (position) success(position);
        else failure({ code: 1 });
      }, () => failure({ code: 2 }));
    },
  };
}
