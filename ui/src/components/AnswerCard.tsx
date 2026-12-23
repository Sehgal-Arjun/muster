import type { Answer, AnswerLine } from "../api";
import { shortDate } from "../dates";

const ASIDE: Record<string, string> = {
  expires: "expires", ends: "ends", starts: "starts", issued: "issued",
};

function said(line: AnswerLine): string {
  const value = line.is_date ? shortDate(line.value) : line.value;
  if (!line.field) return value;
  const verb = line.past && line.field === "expires" ? "expired"
    : line.past && line.field === "ends" ? "ended"
    : ASIDE[line.field];
  return verb ? `${verb} ${value}` : value;
}

/**
 * The answer, above the results it came from.
 *
 * Always with its source. One read by the model says so, and shows the sentence
 * it rests on, because the reader is the last check on it.
 */
export function AnswerCard({
  answer,
  thinking,
  onOpen,
}: {
  answer: Answer | null;
  thinking: boolean;
  onOpen: (docId: number) => void;
}) {
  if (!answer) {
    return thinking ? (
      <div className="answer dim"><span className="pulse" /> Reading the best results…</div>
    ) : null;
  }
  return (
    <div className="answer">
      {answer.lines.map((line, i) => (
        <div key={i} className="answer-line">
          <div className="answer-value">
            {line.name && <span className="dim">{line.name} </span>}
            {said(line)}
          </div>
          {answer.from === "document" && line.quote && (
            <div className="answer-quote dim">“{line.quote}”</div>
          )}
          <div className="answer-source">
            {line.doc_id !== null ? (
              <button className="link" title={line.quote ?? undefined} onClick={() => onOpen(line.doc_id!)}>
                {line.title ?? "the document"}
              </button>
            ) : (
              <span className="dim">{line.title ?? "you told Muster"}</span>
            )}
            {answer.from === "document" && <span className="dim"> · read by the local model</span>}
          </div>
        </div>
      ))}
    </div>
  );
}
