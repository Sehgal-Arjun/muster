import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, type MessageBody as Body } from "../api";

/**
 * An email rendered as it was sent.
 *
 * The indexed text is deliberately mangled for retrieval — links reduced to
 * bare domains, navigation flattened into prose — so reading a message that way
 * gives a wall of repeated hostnames. The original is in the blob store, so it
 * can be shown properly.
 *
 * The body is arbitrary HTML from a stranger. The server strips everything
 * executable before it gets here; the frame's sandbox, which allows no scripts,
 * forms, popups or navigation, is the second lock, and a policy that loads
 * nothing from anywhere is the third.
 *
 * Links in it do nothing: WebKit delivers no events from a frame that may not run
 * scripts. ⌘O opens the message in Gmail, where they work.
 */
export function MessageBody({ docId, onFallback }: { docId: number; onFallback: () => void }) {
  const [body, setBody] = useState<Body | null>(null);
  const frame = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState(320);

  useEffect(() => {
    let live = true;
    setBody(null);
    api
      .body(docId)
      .then((got) => {
        if (!live) return;
        setBody(got);
        // No HTML part: the caller shows the extracted text instead.
        if (!got.is_html) onFallback();
      })
      .catch(() => live && onFallback());
    return () => {
      live = false;
    };
  }, [docId, onFallback]);

  /**
   * The message, on a light page.
   *
   * Mail is written for a white background — dark-mode-aware email is rare, and
   * forcing one turns half of it into black text on black. A white sheet is
   * what every mail client shows and what the sender designed against.
   */
  const document = useMemo(() => {
    if (!body?.is_html) return "";
    return `<!doctype html><html><head><meta charset="utf-8">
      <meta http-equiv="Content-Security-Policy"
            content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
      <style>
        html { margin: 0; background: #fff; color: #1c1c1e; }
        body { margin: 0; padding: 14px 16px; height: auto !important; font: 14px/1.6 -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif; }
        img, table { max-width: 100% !important; height: auto; }
        table { width: auto !important; }
        a { color: #0645ad; }
        * { max-width: 100% !important; }
      </style></head><body>${body.html}</body></html>`;
  }, [body]);

  // As tall as the message: a fixed box that scrolls inside another scrolling
  // view is the worst of both. Nothing in it loads late, so once on load is
  // enough, and again when the panel changes width and the text reflows.
  const fit = useCallback(() => {
    const inner = frame.current?.contentDocument?.body;
    if (inner) setHeight(Math.ceil(inner.getBoundingClientRect().height));
  }, []);
  useEffect(() => {
    window.addEventListener("resize", fit);
    return () => window.removeEventListener("resize", fit);
  }, [fit]);

  if (!body) return <div className="doc-note dim">Loading the message…</div>;
  if (!body.is_html) return null;

  return (
    <>
      <iframe
        ref={frame}
        className="mail-frame"
        style={{ height }}
        srcDoc={document}
        title="message"
        onLoad={fit}
        // Same-origin so that its height can be read from out here, which it
        // could not be before: every message was cut off at 320 pixels. Safe
        // only because scripts are not allowed. Never add allow-scripts.
        sandbox="allow-same-origin"
      />
      {body.images_removed > 0 && (
        <div className="doc-note dim">
          {body.images_removed} remote image{body.images_removed > 1 ? "s" : ""} not
          loaded — they would have told the sender you opened this.
        </div>
      )}
    </>
  );
}
