import { useCallback, useEffect, useMemo, useRef, useState, type MutableRefObject } from "react";
import { ApiError, api, type Fact, type FactSubject, type FactsView as Facts } from "../api";
import { shortDate } from "../dates";

type Row = { subject: FactSubject; fact: Fact };

const shown = (fact: Fact) => (fact.is_date ? shortDate(fact.value) : fact.value);

/**
 * What is true, and what is waiting to be agreed.
 *
 * Waiting comes first: it is the only part that needs anybody. Nothing on this
 * screen is destroyed by a wrong key, since a decision is undone by making the
 * other one.
 */
export function FactsView({
  place,
  onOpenDoc,
}: {
  /**
   * The row in hand, kept by the panel: this view is gone while a source is
   * being read, and coming back to the first row makes ⌘D settle the wrong fact.
   */
  place: MutableRefObject<number>;
  onOpenDoc: (docId: number) => void;
}) {
  const [view, setView] = useState<Facts | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState(place.current);
  const [editing, setEditing] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const list = useRef<HTMLDivElement>(null);

  const run = useCallback(async (ask: () => Promise<Facts>) => {
    try {
      setView(await ask());
      setError(null);
      return true;
    } catch (cause) {
      setError(cause instanceof ApiError ? cause.message : String(cause));
      return false;
    }
  }, []);

  useEffect(() => void run(api.facts), [run]);

  const waiting = useMemo(
    () => (view?.subjects ?? [])
      .map((subject) => ({ subject, facts: subject.facts.filter((f) => f.state === "waiting") }))
      .filter((s) => s.facts.length),
    [view],
  );
  const known = useMemo(
    () => (view?.subjects ?? [])
      .map((subject) => ({ subject, facts: subject.facts.filter((f) => f.state === "accepted") }))
      .filter((s) => s.facts.length),
    [view],
  );
  const rows: Row[] = useMemo(
    () => [...waiting, ...known].flatMap(({ subject, facts }) =>
      facts.map((fact) => ({ subject, fact }))),
    [waiting, known],
  );

  // Deciding the last row leaves the selection past the end.
  const at = Math.min(selected, Math.max(0, rows.length - 1));
  const current = rows[at];

  useEffect(() => {
    if (view) place.current = at;
    list.current?.querySelector(".gather-row.selected")?.scrollIntoView({ block: "nearest" });
  }, [at, view, place]);

  const decide = (facts: Fact[], verdict: "accepted" | "rejected") =>
    void run(() => api.decideFacts(facts.map((f) => f.id), verdict));

  const edit = (fact: Fact) => {
    setDraft(fact.value);
    setEditing(fact.id);
  };

  const save = async (fact: Fact) => {
    if (await run(() => api.correctFact(fact.id, draft))) setEditing(null);
  };

  const open = (fact: Fact) => {
    const id = fact.sources.find((s) => s.doc_id !== null)?.doc_id;
    if (id != null) onOpenDoc(id);
  };

  const onKey = (event: KeyboardEvent) => {
    if (event.isComposing || editing !== null || !current) return;
    const key = event.key.toLowerCase();
    const does = (act: () => void) => {
      event.preventDefault();
      event.stopPropagation();
      act();
    };
    if (key === "arrowdown") return does(() => setSelected(Math.min(at + 1, rows.length - 1)));
    if (key === "arrowup") return does(() => setSelected(Math.max(at - 1, 0)));
    if (key === "enter") return does(() => open(current.fact));
    if (!event.metaKey) return;
    if (key === "d" && event.shiftKey) return does(() => decide([current.fact], "rejected"));
    if (key === "d") return does(() => decide([current.fact], "accepted"));
    if (key === "e") return does(() => edit(current.fact));
  };
  const handler = useRef(onKey);
  useEffect(() => {
    handler.current = onKey;
  });
  useEffect(() => {
    const listen = (event: KeyboardEvent) => handler.current(event);
    // Before the panel's own handler, which has other uses for the arrows.
    document.addEventListener("keydown", listen, true);
    return () => document.removeEventListener("keydown", listen, true);
  }, []);

  if (!view) {
    return (
      <div className="empty">
        <div className="empty-detail dim">{error ?? "Loading…"}</div>
      </div>
    );
  }

  const row = (subject: FactSubject, fact: Fact) => {
    const before = subject.facts.find((f) => f.field === fact.field && f.state === "accepted");
    return (
      <li
        key={fact.id}
        className={`gather-row${fact.id === current?.fact.id ? " selected" : ""}`}
        title={fact.sources[0]?.quote}
        onClick={() => {
          setSelected(rows.findIndex((r) => r.fact.id === fact.id));
          open(fact);
        }}
      >
        <span className="gather-when">{fact.field}</span>
        {editing === fact.id ? (
          <input
            className="fact-edit"
            autoFocus
            value={draft}
            onClick={(event) => event.stopPropagation()}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key !== "Enter" && event.key !== "Escape") return;
              event.preventDefault();
              event.nativeEvent.stopImmediatePropagation();
              if (event.key === "Enter") void save(fact);
              else setEditing(null);
            }}
          />
        ) : (
          <span className="gather-what">
            {shown(fact)}
            {fact.state === "waiting" && before && (
              <span className="dim"> · now {shown(before)}</span>
            )}
          </span>
        )}
        <span className="gather-who dim">
          {fact.sources[0]?.title ?? "you told Muster"}
          {fact.sources.length > 1 && ` +${fact.sources.length - 1}`}
        </span>
        <span className="fact-actions" onClick={(event) => event.stopPropagation()}>
          {fact.state === "waiting" && (
            <button className="link" onClick={() => decide([fact], "accepted")}>right</button>
          )}
          <button className="link" onClick={() => edit(fact)}>edit</button>
          <button className="link" onClick={() => decide([fact], "rejected")}>wrong</button>
        </span>
      </li>
    );
  };

  return (
    <div className="doc facts" ref={list}>
      {error && <div className="caveat warn">{error}</div>}
      {!rows.length && (
        <div className="doc-note dim">
          Nothing yet. Muster reads documents for facts while the Mac is plugged in.
        </div>
      )}
      {waiting.length > 0 && <div className="keys-title">To check</div>}
      {waiting.map(({ subject, facts }) => (
        <section key={`${subject.kind}/${subject.subject}`} className="gather-group">
          <div className="fact-head">
            <span>{subject.name}</span>
            <button className="link" onClick={() => decide(facts, "accepted")}>all right</button>
            <button className="link" onClick={() => decide(facts, "rejected")}>not mine</button>
          </div>
          <ul className="gather-items">{facts.map((fact) => row(subject, fact))}</ul>
        </section>
      ))}
      {known.length > 0 && <div className="keys-title fact-known">Known</div>}
      {known.map(({ subject, facts }) => (
        <section key={`${subject.kind}/${subject.subject}`} className="gather-group">
          <div className="fact-head"><span>{subject.name}</span></div>
          <ul className="gather-items">{facts.map((fact) => row(subject, fact))}</ul>
        </section>
      ))}
      <div className="home-index">↵ source · ⌘D right · ⌘⇧D wrong · ⌘E edit</div>
    </div>
  );
}
