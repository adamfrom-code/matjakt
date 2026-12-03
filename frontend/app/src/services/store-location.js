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
