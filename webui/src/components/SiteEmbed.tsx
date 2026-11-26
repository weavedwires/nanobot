import { useEffect, useState, type MouseEvent } from "react";
import { Maximize2, Minimize2 } from "lucide-react";
import { useTranslation } from "react-i18next";

import { cn } from "@/lib/utils";
import { sitePreviewOrigin } from "@/lib/site-preview";

const SITE_SCHEME = "site:";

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
 * an expand button that lifts the same frame over a dimmed page instead of
 * remounting it, so the site keeps its state.
 */
export function SiteEmbed({ url, label, className }: SiteEmbedProps) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const title = label || t("message.siteEmbed", { defaultValue: "Embedded site" });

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
    if (expanded && event.target === event.currentTarget) setExpanded(false);
  };

  return (
    <div
      className={cn(
        "my-3",
        expanded && "fixed inset-0 z-[80] flex bg-black/60 p-[calc(2*1.5rem)] backdrop-blur-sm",
        className,
      )}
      onClick={onBackdropClick}
      role={expanded ? "dialog" : undefined}
      aria-modal={expanded ? true : undefined}
      aria-label={expanded ? title : undefined}
    >
      <div
        className={cn(
          "relative overflow-hidden border border-border/60 bg-background",
          expanded ? "h-full w-full rounded-2xl shadow-2xl" : "aspect-square w-full rounded-xl shadow-sm",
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
        <button
          type="button"
          onClick={() => setExpanded((value) => !value)}
          aria-label={
            expanded
              ? t("message.siteEmbedCollapse", { defaultValue: "Collapse site" })
              : t("message.siteEmbedExpand", { defaultValue: "Expand site" })
          }
          aria-pressed={expanded}
          className={cn(
            "absolute right-2 top-2 grid h-8 w-8 place-items-center rounded-lg",
            "border border-border/60 bg-background/85 text-foreground/80 backdrop-blur",
            "opacity-70 transition hover:opacity-100 focus-visible:opacity-100",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/60",
          )}
        >
          {expanded ? <Minimize2 className="h-4 w-4" /> : <Maximize2 className="h-4 w-4" />}
        </button>
      </div>
    </div>
  );
}
