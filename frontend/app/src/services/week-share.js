// Dela endast själva veckomenyn, aldrig kontouppgifter, priser eller budget.
export function weekShareText(selected, days) {
  const rows = (Array.isArray(selected) ? selected : []).flatMap((recipe, index) => {
    const name = typeof recipe?.namn === "string" ? recipe.namn.replace(/\s+/g, " ").trim() : "";
    if (!name) return [];
    const day = days?.[index] || `Dag ${index + 1}`;
    return [`${day.charAt(0).toUpperCase()}${day.slice(1)}: ${name}`];
  });
  return rows.length ? ["Veckans middagar – Matjakt", ...rows].join("\n") : "";
}

// Inga automatiska delningar. Avbryter användaren systemdialogen är det
// inte ett fel och vi försöker inte kopiera utan ett nytt val.
export async function shareWeek(text, nav = globalThis.navigator) {
  if (!text) return "empty";
  if (typeof nav?.share === "function") {
    try {
      await nav.share({ title: "Veckans middagar", text });
      return "shared";
    } catch (error) {
      if (error?.name === "AbortError") return "cancelled";
    }
  }
  if (typeof nav?.clipboard?.writeText === "function") {
    try {
      await nav.clipboard.writeText(text);
      return "copied";
    } catch {
      // Manuell kopiering ska alltid vara möjlig.
    }
  }
  return "manual";
}
