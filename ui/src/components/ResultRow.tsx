import { useState } from "react";
import { api, type Hit } from "../api";
import { shortDate } from "../dates";
import { folderOf } from "../paths";
import { Icon } from "./Icon";
import { Snippet } from "./Snippet";

/**
 * The document itself where there is something to show, the generic glyph
 * otherwise. A page of the actual PDF says more about whether this is the right
 * result than any icon can.
 */
function Thumb({ hit }: { hit: Hit }) {
  const [failed, setFailed] = useState(false);
  return (
    <span className="lead">
      {!hit.preview || failed ? (
        <Icon kind={hit.kind} mime={hit.mime} />
      ) : (
        <img
          className="thumb"
          src={api.thumbUrl(hit.doc_id, 96)}
          alt=""
          loading="lazy"
          // A preview that 404s must fall back to the icon, not leave a broken
          // image in the row.
          onError={() => setFailed(true)}
        />
      )}
    </span>
  );
}

/**
 * What it is called, when, and where it is from. Two lines.
 *
 * Why it ranked here, its category and its source used to be on every row, and
 * were read on almost none of them. They are in ⌘K, beside the things to do
 * about them.
 */
export function ResultRow({
  hit,
  selected,
  onSelect,
  onOpen,
}: {
  hit: Hit;
  selected: boolean;
  /** Absent where pointing at a row should not select it. */
  onSelect?: () => void;
  /** Read it here — the same thing Enter does. */
  onOpen: () => void;
}) {
  const copies = hit.sources.length;
  // For a file, the folder: ten files called Passport differ only in that.
  const from = hit.path
    ? folderOf(hit.path)
    : hit.sender?.name || hit.sender?.address || hit.counterparty;

  return (
    <li
      className={`row${selected ? " selected" : ""}`}
      onMouseMove={onSelect}
      // A single click, not a double: this is a launcher list, and the row is
      // the button.
      onClick={onOpen}
      // Selection is driven by the keyboard; the list itself is the widget.
      aria-selected={selected}
      role="option"
    >
      <Thumb hit={hit} />
      <div className="row-body">
        <div className="row-title">
          <span className="title">{hit.title || "(no subject)"}</span>
          {copies > 1 && (
            <span className="aside" title={`${copies} identical copies in these results`}>
              ×{copies}
            </span>
          )}
          {hit.attachment_count > 0 && (
            <span
              className="aside clip"
              title={`${hit.attachment_count} attachment${hit.attachment_count > 1 ? "s" : ""}`}
            >
              <Icon kind="attachment" mime={null} />
            </span>
          )}
          <span className="when">{shortDate(hit.date, { year: false })}</span>
        </div>
        <div className="row-sub">
          {from && <span className="from">{from}</span>}
          <Snippet text={hit.snippet} />
        </div>
      </div>
    </li>
  );
}
