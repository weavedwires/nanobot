import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";

import { SiteEmbed, siteEmbedUrl } from "@/components/SiteEmbed";
import { setSitePreviewOrigin } from "@/lib/site-preview";

const EMBED = "https://s.d.agent.wwire.su/?t=token-1";

beforeEach(() => {
  setSitePreviewOrigin("https://s.d.agent.wwire.su");
});

describe("site embed urls", () => {
  it("accepts the origin the bot announced", () => {
    expect(siteEmbedUrl(`site:${EMBED}`)).toBe(EMBED);
  });

  it("follows the configured origin instead of a fixed host", () => {
    setSitePreviewOrigin("http://127.0.0.1:4318");
    expect(siteEmbedUrl("site:http://127.0.0.1:4318/?t=token-1")).toBe("http://127.0.0.1:4318/?t=token-1");
    expect(siteEmbedUrl(`site:${EMBED}`)).toBeNull();
  });

  it("decodes a percent-encoded destination", () => {
    expect(siteEmbedUrl("site:https%3A%2F%2Fs.d.agent.wwire.su%2F%3Ft%3Dtoken-1")).toBe(EMBED);
  });

  it("rejects anything that is not the configured origin", () => {
    expect(siteEmbedUrl("site:https://evil.example/?t=1")).toBeNull();
    expect(siteEmbedUrl("site:javascript:alert(1)")).toBeNull();
    expect(siteEmbedUrl(EMBED)).toBeNull();
    expect(siteEmbedUrl(undefined)).toBeNull();
  });
});

describe("site embed frame", () => {
  it("renders a same-origin-capable sandboxed frame with a title", () => {
    render(<SiteEmbed url={EMBED} label="Карта illuminate" />);
    const frame = screen.getByTitle("Карта illuminate");
    expect(frame.tagName).toBe("IFRAME");
    expect(frame).toHaveAttribute("src", EMBED);
    expect(frame).toHaveAttribute("referrerpolicy", "no-referrer");
    expect(frame.getAttribute("sandbox")).toContain("allow-same-origin");
    expect(frame.getAttribute("sandbox")).toContain("allow-scripts");
  });

  it("expands over the page and collapses when the backdrop is clicked", async () => {
    render(<SiteEmbed url={EMBED} label="Карта illuminate" />);
    expect(screen.queryByRole("dialog")).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Expand site" }));
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(screen.getByRole("button", { name: "Collapse site" })).toHaveAttribute("aria-pressed", "true");

    await userEvent.click(dialog);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("button", { name: "Expand site" })).toHaveAttribute("aria-pressed", "false");
  });

  it("keeps the same frame element when it expands, so the site does not reload", async () => {
    render(<SiteEmbed url={EMBED} label="Карта illuminate" />);
    const frame = screen.getByTitle("Карта illuminate");
    await userEvent.click(screen.getByRole("button", { name: "Expand site" }));
    expect(screen.getByTitle("Карта illuminate")).toBe(frame);
  });
});
