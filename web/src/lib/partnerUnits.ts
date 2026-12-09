/** Show stored partner units (integer, 1e-8 precision) as a plain decimal without float math. */
export function formatUnitsE8(unitsE8: number): string {
  if (!Number.isFinite(unitsE8)) return "—";
  const negative = unitsE8 < 0;
  const digits = Math.trunc(Math.abs(unitsE8)).toString().padStart(9, "0");
  const whole = digits.slice(0, -8).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const frac = digits.slice(-8).replace(/0+$/, "");
  return `${negative ? "-" : ""}${whole}${frac ? `.${frac}` : ""}`;
}
