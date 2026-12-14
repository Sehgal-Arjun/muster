import type { MouseEvent } from "react";

import type { Mode, SearchResponse, SyncProblem } from "../api";

/**
 * What is unusual, and the door to everything else.
 *
 * This used to name five keys and four settings at all times, most of which were
 * at their defaults. Now a setting appears only while it is not at its default,
 * because that is when it changes what the list means; the keys are behind ⌘/.
 */
export function Footer({
  response,
  mode,
  error,
  problem,
  back,
  settles,
  sort,
  pinned,
  syncing,
  onSignIn,
  onActions,
  onKeys,
  onDrag,
}: {
  response: SearchResponse | null;
  mode: Mode;
  error: string | null;
  /** A source that has stopped syncing. Silence about it cost a month of mail. */
  problem: SyncProblem | null;
  /** Something is open over the list, and escape closes it. */
  back: boolean;
  /** A process is open, where ⌘D is the key that matters. */
  settles: boolean;
  sort: "rank" | "newest";
  /** Staying up when focus leaves. Shown, because it changes what a click does. */
  pinned: boolean;
  syncing: boolean;
  onSignIn: () => void;
  /** Absent when there is nothing selected to act on. */
  onActions?: () => void;
  onKeys: () => void;
  /** The other handle for moving the panel. See beginDrag in App. */
  onDrag?: (event: MouseEvent) => void;
}) {
  const temporal = response?.query.temporal;
  return (
    <footer className="footer drag-handle" onMouseDown={onDrag}>
      <div className="footer-left">
        {error ? (
          <span className="err">{error}</span>
        ) : problem ? (
          <span className="warn" title={problem.message}>
            {problem.source === "gmail" ? "Email" : "Files"} stopped syncing
            {problem.source === "gmail" && problem.kind === "auth" && (
              <button className="link" onClick={onSignIn}>Sign in</button>
            )}
          </span>
        ) : response && !back ? (
          <span title={`${response.took_ms} ms`}>
            {response.results.length} result{response.results.length === 1 ? "" : "s"}
            {/* A query whose date was lifted out behaves in a way the user
                cannot otherwise explain. */}
            {temporal && ` from ${temporal.matched}`}
          </span>
        ) : null}
        {syncing && <span className="syncing" title="checking for new mail" />}
      </div>
      <div className="footer-right">
        {pinned && <span className="warn" title="⌘⇧P to let it close">staying open</span>}
        {sort === "newest" && (
          <span className="warn" title="⌘S for best match first">newest first</span>
        )}
        {mode !== "hybrid" && (
          <span className="warn" title="⌘1 for both">
            {mode === "keyword" ? "words only" : "meaning only"}
          </span>
        )}
        {settles && <span><kbd>⌘D</kbd> done</span>}
        {back && <span><kbd>esc</kbd> back</span>}
        {onActions && !back && (
          <button onClick={onActions}><kbd>⌘K</kbd> actions</button>
        )}
        <button onClick={onKeys}><kbd>⌘/</kbd> keys</button>
      </div>
    </footer>
  );
}
