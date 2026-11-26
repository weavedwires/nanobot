let origin = "";

/** The origin the bot serves embedded sites on, as announced by bootstrap. */
export function setSitePreviewOrigin(value: string | undefined | null): void {
  origin = (value || "").trim().replace(/\/+$/, "");
}

export function sitePreviewOrigin(): string {
  return origin;
}
