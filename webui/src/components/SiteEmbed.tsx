import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent } from "react";
import { createPortal } from "react-dom";
import { ExternalLink as SquareArrowOutUpRight, Maximize2, Minimize2 } from "@/icons";
import { useTranslation } from "react-i18next";

import { cn } from "@/lib/utils";
import { sitePreviewOrigin } from "@/lib/site-preview";

const SITE_SCHEME = "site:";
const GUTTER = "calc(2*1.5rem)";

/** A `site:` markdown link becomes an embed; anything else stays a plain link. */
export function siteEmbedUrl(href: string | undefined): string | null {
  if (!href || !href.startsWith(SITE_SCHEME)) return null;
  let raw = href.slice(SITE_SCHEME.length);
  if (/%3a|%2f|%3A|%2F/.test(raw)) {
    try {
      raw = decodeURIComponent(raw);
    } catch {
      return null;
    }
  }
  if (!/^https?:\/\//i.test(raw)) return null;
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  const expected = sitePreviewOrigin();
  if (expected && url.origin !== expected) return null;
  return url.toString();
}

interface SiteEmbedProps {
  url: string;
  label?: string;
  className?: string;
}

/**
 * A square preview of a relayed site, exactly the width of the message text, with
 * an expand button that lifts the frame over the whole interface.
 *
 * The expanded frame is a portal to the document body, because the chat column
 * sits inside stacking contexts that outrank anything painted from within it. The
 * frame element itself is moved into the portal by hand instead of being rendered
 * there: a portal re-parents by remounting, which would reload the site and lose
 * its state, while moving the node keeps one live iframe. Only the controls live
 * in the portal, so their React handlers keep working.
 */
export function SiteEmbed({ url, label, className }: SiteEmbedProps) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const hostRef = useRef<HTMLDivElement | null>(null);
  const anchorRef = useRef<HTMLSpanElement | null>(null);
  const slotRef = useRef<HTMLDivElement | null>(null);
  const title = label || t("message.siteEmbed", { defaultValue: "Embedded site" });

  useLayoutEffect(() => {
    const host = hostRef.current;
    const anchor = anchorRef.current;
    if (!host || !anchor) return;
    const home = anchor.parentNode;
    if (expanded) {
      const slot = slotRef.current;
      if (slot) slot.appendChild(host);
    } else if (home && host.parentNode !== home) {
      home.insertBefore(host, anchor.nextSibling);
    }
    return () => {
      if (home && host.parentNode !== home) home.insertBefore(host, anchor.nextSibling);
    };
  }, [expanded]);

  useEffect(() => {
    if (!expanded) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setExpanded(false);
    };
    document.addEventListener("keydown", onKeyDown);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = previousOverflow;
    };
  }, [expanded]);

  const onBackdropClick = (event: MouseEvent<HTMLDivElement>) => {
    if (event.target === event.currentTarget) setExpanded(false);
  };

  return (
    <>
      <span
        ref={anchorRef}
        aria-hidden="true"
        className={cn("block w-full", expanded ? "aspect-square" : "hidden")}
      />
      <div
        ref={hostRef}
        className={cn(
          "relative overflow-hidden border border-border/60 bg-background",
          expanded ? "h-full w-full rounded-2xl shadow-2xl" : "my-3 aspect-square w-full rounded-xl shadow-sm",
          className,
        )}
      >
        <iframe
          src={url}
          title={title}
          className="absolute inset-0 h-full w-full border-0"
          sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads allow-modals"
          referrerPolicy="no-referrer"
          loading="lazy"
        />
        {!expanded && (
          <>
            <button
              type="button"
              onClick={() => setExpanded(true)}
              aria-label={t("message.siteEmbedExpand", { defaultValue: "Expand site" })}
              aria-pressed={false}
              className={controlClassName}
            >
              <Maximize2 className="h-4 w-4" />
            </button>
            <OpenInWindow url={url} label={t("message.siteEmbedOpenWindow", { defaultValue: "Open in a window" })} />
          </>
        )}
      </div>
      {expanded && createPortal(
        <div
          className="fixed inset-0 z-[200] flex bg-black/70 backdrop-blur-sm"
          style={{ padding: GUTTER }}
          role="dialog"
          aria-modal="true"
          aria-label={title}
          onClick={onBackdropClick}
        >
          <div ref={slotRef} className="relative h-full w-full" />
          <OpenInWindow
            url={url}
            label={t("message.siteEmbedOpenWindow", { defaultValue: "Open in a window" })}
            className="right-[calc(2*1.5rem+3rem)] top-[calc(2*1.5rem+0.5rem)]"
          />
          <button
            type="button"
            onClick={() => setExpanded(false)}
            aria-label={t("message.siteEmbedCollapse", { defaultValue: "Collapse site" })}
            aria-pressed={true}
            className={cn(controlClassName, "absolute right-[calc(2*1.5rem+0.5rem)] top-[calc(2*1.5rem+0.5rem)]")}
          >
            <Minimize2 className="h-4 w-4" />
          </button>
        </div>,
        document.body,
      )}
    </>
  );
}

const controlClassName = cn(
  "absolute right-2 top-2 z-10 grid h-8 w-8 place-items-center rounded-lg",
  "border border-border/60 bg-background/85 text-foreground/80 backdrop-blur",
  "opacity-70 transition hover:opacity-100 focus-visible:opacity-100",
  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/60",
);

/**
 * Some sites refuse to live in a frame — they read `top.location` and abort — and
 * no header can fix that. A real window is the honest escape hatch.
 */
function OpenInWindow({ url, label, className }: { url: string; label: string; className?: string }) {
  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer noopener"
      aria-label={label}
      title={label}
      className={cn(controlClassName, "left-[calc(100%-4.75rem)] right-auto", className)}
    >
      <SquareArrowOutUpRight className="h-4 w-4" />
    </a>
  );
}
