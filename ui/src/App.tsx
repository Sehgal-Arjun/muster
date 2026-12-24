import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  api,
  type Answer,
  type FolderHit,
  type Hit,
  type Mode,
  type ProcessSummary,
  type SearchResponse,
  type SyncProblem,
} from "./api";
import { mockSearchFor, mockStatus } from "./mock";
import { Actions, type Action } from "./components/Actions";
import { AnswerCard } from "./components/AnswerCard";
import { FactsView } from "./components/FactsView";
import { DocView, type View } from "./components/DocView";
import { EmptyState } from "./components/EmptyState";
import { FolderJump } from "./components/FolderJump";
import { GatherView } from "./components/GatherView";
import { HomeView } from "./components/HomeView";
import { Keys } from "./components/Keys";
import { Placed, PlaceView } from "./components/PlaceView";
import {
  applyLayout, applyPinned, storeLayout, storedLayout, storedPinned, type Layout,
} from "./layout";
import { ProcessPicker } from "./components/ProcessPicker";
import { Footer } from "./components/Footer";
import { ResultRow } from "./components/ResultRow";

/**
 * Set VITE_USE_MOCK=1 to run the whole screen against the fixtures in mock.ts
 * with no server. Every state the UI has to draw — including the ones that are
 * awkward to provoke on demand, like the floor rejecting everything — is
 * reachable that way.
 */
const USE_MOCK = import.meta.env.VITE_USE_MOCK === "1";

const MODES: Mode[] = ["hybrid", "keyword", "vector"];
/**
 * How many matches to ask for.
 *
 * Ten is the server's default and the number the eval harness scores at. The
 * list is a different thing from a benchmark: newest-first over ten rows is
 * "the most recent of the ten best matches", which is a thinner promise than it
 * looks. Twenty-five gives the order something to work with, and the ranker is
 * untouched either way — this is how many of its answers to show, not how it
 * decided them.
 */
const LIST_LIMIT = 25;
/** Stillness that means a question is finished. The model takes seconds to answer. */
const QUESTION_MS = 900;
const DEBOUNCE_MS = 120;
/**
 * How long the full search may take before word matches are shown in its place.
 * Long enough that a warm search, about 200 ms, never draws the list twice.
 */
const PATIENCE_MS = 350;
/**
 * The panel opens far more often than mail arrives, so asking on every summon
 * would spend a network round trip to learn nothing. Fifteen minutes is the
 * scheduled interval; two is short enough that a summon after a quiet spell
 * still gets fresh mail, and long enough that reopening the panel four times in
 * a minute costs one request.
 */
const REFRESH_EVERY_MS = 2 * 60 * 1000;
/** How long to give launchd to bring the server up before trying again. */
const SERVER_START_MS = 1200;

/**
 * The last search, kept across restarts of the app itself.
 *
 * In-memory state already survives the panel being hidden, because the webview
 * is not remounted. This is for the other case — a reboot, a rebuild, a crash —
 * where the alternative is an empty box and no idea what you last asked.
 *
 * Only the question is stored — never the answers, which go stale and cost
 * about half a second to ask for again, and never the mode, which resets.
 */
const LAST_SEARCH = "muster.lastSearch";

/**
 * How the list is ordered. Presentation, not retrieval.
 *
 * "rank" is what the ranker decided — the order the eval harness measures, and
 * the only order in which the first result is a claim about relevance. "newest"
 * re-orders those same matches by date, which is what reading a queue of mail
 * wants: what arrived most recently, first.
 *
 * "rank" is the default. Newest-first used to be, and it undid the ranking on
 * every search: the passport came back below anything recent that mentioned one.
 * The key is new because the old one was written on every launch, so a stored
 * "newest" there says nothing about whether anybody chose it.
 *
 * Worth being exact about, because the two are easy to confuse: this reorders
 * what matched. It does not change what matched. The tenth-best match by
 * relevance can be top of the list if it is the most recent, but an eleventh
 * that never came back is still not there.
 */
const SORT_KEY = "muster.order";

type Sort = "rank" | "newest";

function storedSort(): Sort {
  try {
    return localStorage.getItem(SORT_KEY) === "newest" ? "newest" : "rank";
  } catch {
    return "rank";
  }
}

/** Whether a keystroke already has somewhere to go as text. */
function isTextField(target: EventTarget | null): boolean {
  return target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement;
}

function restoreQuery(): string {
  try {
    const saved = JSON.parse(localStorage.getItem(LAST_SEARCH) ?? "");
    return typeof saved?.query === "string" ? saved.query : "";
  } catch {
    // Nothing saved, or saved by an older version. Not worth reporting.
    return "";
  }
}

/** Results in the order asked for. */
function ordered(results: Hit[], sort: Sort): Hit[] {
  if (sort === "rank") return results;
  // Stable: equal dates keep the ranker's order, so the better match of two
  // things sent the same day is still the higher one. Undated last — a
  // document with no date is not new, it is unknown.
  return [...results].sort((a, b) => {
    if (!a.date && !b.date) return a.rank - b.rank;
    if (!a.date) return 1;
    if (!b.date) return -1;
    return a.date === b.date ? a.rank - b.rank : a.date < b.date ? 1 : -1;
  });
}

export default function App() {
  const [query, setQuery] = useState(restoreQuery);
  const [mode, setMode] = useState<Mode>("hybrid");
  const [response, setResponse] = useState<SearchResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState(0);
  const [showActions, setShowActions] = useState(false);
  /** The full key list, which the footer is deliberately too small to be. */
  const [showKeys, setShowKeys] = useState(false);
  /**
   * Files dropped on the panel, waiting to be placed. A queue, because dropping
   * four things at once is one gesture and four decisions.
   */
  const [dropped, setDropped] = useState<string[]>([]);
  /** One line about something that just happened, or did not. */
  const [flash, setFlash] = useState<string | null>(null);
  /** Something is being dragged over the panel right now. */
  const [dragging, setDragging] = useState(false);
  /** The move just made, shown as a result rather than a disappearing toast. */
  const [placed, setPlaced] = useState<
    { name: string; to: string; move: number | null } | null
  >(null);
  const [override, setOverride] = useState<Record<string, string | number> | null>(null);
  // Needed to turn a content hash into a path Finder can reveal. Fetched once;
  // a search should never wait on it.
  const [blobDir, setBlobDir] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);
  const [problem, setProblem] = useState<SyncProblem | null>(null);
  /** Bumped to ask the same question again, when its answer has changed. */
  const [searchAgain, setSearchAgain] = useState(0);
  /**
   * False for the few seconds after the server restarts, while bge-m3 loads.
   * The first search then takes ~25s, and without saying so the panel draws an
   * empty list — which reads as "nothing found" rather than "not ready yet".
   */
  const [modelReady, setModelReady] = useState(true);
  // Counts successful arrivals, so the home screen knows to look again.
  const [summons, setSummons] = useState(0);
  // Guards against asking launchd to start the server on every keystroke while
  // it is already starting.
  const startingServer = useRef(false);
  /**
   * What is showing instead of the results, innermost last.
   *
   * A stack rather than a single view, so following a message to its PDF
   * attachment and pressing escape goes back to the message rather than all the
   * way out to the list.
   */
  const [stack, setStack] = useState<View[]>([]);
  /** A directory the query might have meant. Never mixed into the results. */
  const [folder, setFolder] = useState<FolderHit | null>(null);
  /**
   * Gather mode. Null means the results list; a slug or the empty string means
   * the state of a process rather than a list of matches.
   */
  const [gatherSlug, setGatherSlug] = useState<string | null>(null);
  const [processes, setProcesses] = useState<ProcessSummary[]>([]);
  /**
   * The open item whose document is being read, so ⌘D still settles it.
   *
   * In the one-column layout the process view is unmounted behind the reader and
   * its key bindings go with it — so opening an item to check what it was, then
   * pressing done, did nothing at all.
   */
  const [readingItem, setReadingItem] = useState<{ slug: string; what: string } | null>(null);
  const [picking, setPicking] = useState(false);
  /** The facts, in place of the results. */
  const [facts, setFacts] = useState(false);
  const factPlace = useRef(0);
  const [answer, setAnswer] = useState<Answer | null>(null);
  const [thinking, setThinking] = useState(false);
  const [syncing, setSyncing] = useState(false);
  /**
   * "stack" is the launcher: one column, a document replaces the list. "split"
   * keeps the list on the left and renders the document beside it, which is what
   * reading mail rather than finding it actually wants.
   */
  const [layout, setLayout] = useState<Layout>(storedLayout);
  const [sort, setSort] = useState<Sort>(storedSort);
  /** Stay up when focus goes elsewhere — needed to drag a file in from Finder. */
  const [pinned, setPinned] = useState(storedPinned);
  // When the last refresh was asked for, so summoning the panel repeatedly does
  // not mean a request each time.
  const lastRefresh = useRef(0);

  /**
   * Ask the server to pull new mail. Never awaited by anything the user is
   * waiting on — a search box that blocks on the network to become usable is
   * worse than an index that is a few minutes stale.
   */
  const refresh = useCallback(async () => {
    if (USE_MOCK) return;
    const now = Date.now();
    if (now - lastRefresh.current < REFRESH_EVERY_MS) return;
    lastRefresh.current = now;
    try {
      const job = await api.refresh();
      if (job.state !== "running") return;
      setSyncing(true);
      // Polled rather than pushed: the indicator is decoration, and a websocket
      // for it would be more machinery than the thing it reports on.
      const poll = setInterval(async () => {
        try {
          const status = await api.syncJob(job.job);
          if (status.state !== "running") {
            clearInterval(poll);
            setSyncing(false);
          }
        } catch {
          clearInterval(poll);
          setSyncing(false);
        }
      }, 1500);
    } catch {
      // The server being down is already visible on the next search; a failed
      // background refresh should not put an error over the results.
      setSyncing(false);
    }
  }, []);

  /**
   * Bring the server back rather than telling the reader to.
   *
   * "No server at 127.0.0.1:8765. Run `muster serve`." is a poor answer to
   * someone who has just pressed a hotkey. launchd owns the process, so this
   * only asks it to get on with it — the server stays a separate thing the
   * panel talks to, never something bundled into the app.
   *
   * Returns true if it is worth retrying the request.
   */
  const reviveServer = useCallback(async (): Promise<boolean> => {
    if (USE_MOCK || startingServer.current) return false;
    startingServer.current = true;
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      await invoke("start_server");
      await new Promise((done) => setTimeout(done, SERVER_START_MS));
      return true;
    } catch {
      // launchd has no such job: the installer has never run. The ordinary
      // error message is the right one, so let it stand.
      return false;
    } finally {
      startingServer.current = false;
    }
  }, []);

  /**
   * Pick the panel up and move it.
   *
   * There is no titlebar — that is the point of a panel — so the query bar and
   * the footer are the handles. Only their own background: a mousedown that
   * landed on the text field or a button belongs to that control, and a window
   * that moves when you try to place the cursor is worse than one that cannot
   * move at all.
   */
  const beginDrag = useCallback(async (event: React.MouseEvent) => {
    if (event.target !== event.currentTarget) return;
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      await invoke("start_drag");
    } catch {
      // A browser, running against the fixtures. Nothing to drag.
    }
  }, []);

  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const resultsRef = useRef<HTMLDivElement>(null);
  // Where the list was when the reader left it. Restored on the way back, so
  // returning from a document does not silently scroll them to the top.
  const listScroll = useRef(0);
  // Guards against a slow response for an old query overwriting a fast one for
  // the query the user is actually looking at.
  const latest = useRef(0);

  const hits = useMemo(() => ordered(response?.results ?? [], sort), [response, sort]);
  /** What is on screen, for an answer that arrives later to fit itself around. */
  const shown = useRef({ hits, selected, sort });
  shown.current = { hits, selected, sort };
  const reading = stack.length > 0;
  /**
   * The document the list is pointing at, for the row highlight in split mode:
   * the outermost one, so following a message to its attachment still marks the
   * message you came from rather than nothing at all.
   */
  const activeDocId = (() => {
    for (const view of stack) if (view.kind === "doc") return view.id;
    return null;
  })();
  const gathering = gatherSlug !== null || picking || facts;
  const split = layout === "split";
  const current: Hit | null = hits[selected] ?? null;

  // Dropped files arrive from the window rather than the DOM: Tauri's own
  // drag-drop handling swallows the HTML events.
  useEffect(() => {
    if (USE_MOCK) return;
    let stop: (() => void) | undefined;
    void (async () => {
      const { listen } = await import("@tauri-apps/api/event");
      stop = await listen<string[]>("muster://dropped", (event) => {
        setDragging(false);
        setDropped(event.payload.filter(Boolean));
      });
    })();
    return () => stop?.();
  }, []);

  // Drag over and away, so the panel can show it is a target instead of leaving
  // you to find out by letting go.
  useEffect(() => {
    if (USE_MOCK) return;
    let stop: (() => void) | undefined;
    void (async () => {
      const { listen } = await import("@tauri-apps/api/event");
      stop = await listen<string>("muster://dragging", (event) => {
        setDragging(event.payload === "over");
      });
    })();
    return () => stop?.();
  }, []);

  useEffect(() => {
    if (!flash) return;
    const timer = setTimeout(() => setFlash(null), 4000);
    return () => clearTimeout(timer);
  }, [flash]);

  // The window has to change shape, not just the stylesheet: a message at 720
  // points is a column of six words.
  useEffect(() => {
    storeLayout(layout);
    void applyLayout(layout);
  }, [layout]);

  // Also pinned while a dropped file is waiting to be placed: the queue exists
  // because you went to another window to fetch something, and the next thing you
  // do may be fetching another.
  useEffect(() => {
    void applyPinned(pinned || dropped.length > 0);
  }, [pinned, dropped.length]);

  useEffect(() => {
    try {
      localStorage.setItem(SORT_KEY, sort);
    } catch {
      // Applies for this session regardless.
    }
    setSelected(0);
  }, [sort]);

  /**
   * Take focus on every summon, not just the first.
   *
   * The panel is hidden and re-shown rather than rebuilt, so the webview is
   * mounted exactly once and the effect above fires exactly once. Without this
   * the second summon draws a panel whose text field is not the first responder
   * — it appears, and then silently eats everything typed into it.
   *
   * A window `focus` listener is the belt to the event's braces: it also covers
   * focus arriving without a summon, such as clicking the panel back to front.
   */
  const refreshProcesses = useCallback(async () => {
    if (USE_MOCK) return;
    try {
      setProcesses((await api.processes()).processes);
    } catch {
      // The list is a convenience for matching Tab; failing to load it should
      // not break searching.
    }
  }, []);

  /**
   * On the way in: have the server read itself back into memory, learn what is
   * not syncing, and find out now rather than at the first keystroke if there is
   * no server at all.
   */
  const wake = useCallback(() => {
    if (USE_MOCK) return;
    const arrived = async () => {
      const body = await api.wake();
      setProblem(body.problems[0] ?? null);
      // Asked again on every summon. Asked once, at login, they were asked of a
      // server that had not started yet, and stayed unanswered until a restart.
      setSummons((n) => n + 1);
      void refreshProcesses();
      const now = await api.status();
      setBlobDir(now.blob_dir);
      setModelReady(now.embedding.ready !== false);
    };
    void arrived().catch(async (cause) => {
      // A server that answers with an error is running. Only silence means start.
      if (!(cause instanceof ApiError && cause.code === "unreachable")) return;
      if (await reviveServer()) await arrived().catch(() => undefined);
    });
  }, [reviveServer, refreshProcesses]);

  useEffect(() => {
    if (USE_MOCK) return;
    const focus = () => {
      // A frame late, because the field cannot be made first responder until
      // the panel it lives in has actually become key.
      // Not out of another field, though: the panel also regains focus when a
      // file is dropped on it, and that screen has a box of its own.
      requestAnimationFrame(() => {
        if (!isTextField(document.activeElement)) inputRef.current?.focus();
      });
    };
    const summoned = () => {
      // The last search is still there. Closing the panel to go and read
      // something is not the same as being finished with what you looked up,
      // and retyping it is a small tax on the most common thing anyone does.
      //
      // Selected rather than cleared, so typing still replaces it in one
      // keystroke — you get the result back if you want it, and pay nothing if
      // you don't.
      requestAnimationFrame(() => {
        // A dropped file still waiting for a folder has the box that matters.
        const waiting = document.querySelector<HTMLInputElement>(".place-filter");
        const field = waiting ?? inputRef.current;
        field?.focus();
        field?.select();
      });
      // The question is kept; the mode is not. Keyword and vector are
      // experiments you run on one query, and one left switched on made every
      // later search quietly worse with a word in the footer as the only clue.
      // Carrying that across summons is the bug, not the feature.
      setMode("hybrid");
      // Whatever was open is closed; the query is not. A summon starts at the
      // results, whichever screen the last one ended on.
      setStack([]);
      setGatherSlug(null);
      setPicking(false);
      setFacts(false);
      // The ⌘K sheet owns the keyboard while it is up. Left open behind a hidden
      // panel, it came back still owning it, with focus in the box behind.
      setShowActions(false);
      setShowKeys(false);
      void refresh();
      wake();
    };
    // Only focus, not clear: regaining focus by clicking the panel back to the
    // front should not throw away what is already typed in it.
    window.addEventListener("focus", focus);
    const unlisten = import("@tauri-apps/api/event").then(({ listen }) =>
      listen("muster://shown", summoned),
    );
    // The first summon is the mount, which fires no event.
    void refresh();
    wake();
    return () => {
      window.removeEventListener("focus", focus);
      void unlisten.then((stop) => stop());
    };
  }, [refresh, wake]);

  /** Google's own page does the asking; this only opens it. */
  const signIn = async () => {
    try {
      await api.signIn();
      setFlash("Finish signing in in your browser");
      setProblem(null);
    } catch (cause) {
      setFlash(`Could not start the sign-in: ${cause}`);
    }
  };

  /**
   * The process a query is asking about, if any.
   *
   * Matched on the name rather than searched for: a process is a thing the user
   * named, and guessing which one they meant by similarity would make the same
   * keystrokes open different processes on different days.
   */
  const matchProcess = useCallback(
    (text: string): string | null => {
      const wanted = text.trim().toLowerCase();
      if (!wanted) return null;
      const exact = processes.find((p) => p.name.toLowerCase() === wanted);
      if (exact) return exact.slug;
      const partial = processes.find(
        (p) => p.name.toLowerCase().includes(wanted) || wanted.includes(p.name.toLowerCase()),
      );
      return partial?.slug ?? null;
    },
    [processes],
  );

  useEffect(() => {
    if (USE_MOCK) setBlobDir(mockStatus.blob_dir);
  }, []);

  useEffect(() => {
    const q = query.trim();
    if (!q) {
      // Emptying the box is a cancellation, not a pause. Without bumping the
      // ticket, a search already in flight came back and repopulated results for
      // a query that no longer existed — and `searching` stayed true meanwhile,
      // so the panel said "Searching…" over an empty box instead of going home.
      latest.current += 1;
      setResponse(null);
      setError(null);
      setSearching(false);
      setSelected(0);
      return;
    }
    const ticket = ++latest.current;
    const timer = setTimeout(async () => {
      setSearching(true);
      // Words are found in milliseconds whatever state the server is in; meaning
      // needs a model that may have to come back from disk. So if the whole
      // answer is slow, the words stand in until it lands. An empty word search
      // is not shown: nothing is known to be missing yet.
      let settled = false;
      let wordsShown = false;
      let early: ReturnType<typeof setTimeout> | undefined;
      if (!USE_MOCK && mode === "hybrid" && !override) {
        early = setTimeout(async () => {
          try {
            const words = await api.search({ q, mode: "keyword", limit: LIST_LIMIT });
            if (settled || ticket !== latest.current || !words.results.length) return;
            wordsShown = true;
            setResponse(words);
            setError(null);
            setSelected(0);
          } catch {
            // The full search is still running, and reports its own failures.
          }
        }, PATIENCE_MS);
      }
      try {
        const body = USE_MOCK
          ? mockSearchFor(q)
          : await api.search({ q, mode, limit: LIST_LIMIT, ...(override ?? {}) });
        settled = true;
        if (ticket !== latest.current) return;
        // Someone already part-way down the word matches stays on their row.
        const { hits: before, selected: at, sort: by } = shown.current;
        const held = wordsShown && at > 0 ? before[at]?.doc_id : undefined;
        setResponse(body);
        setError(null);
        setSelected(
          Math.max(0, ordered(body.results, by).findIndex((h) => h.doc_id === held)),
        );
      } catch (cause) {
        settled = true;
        if (ticket !== latest.current) return;
        // The server being down is recoverable: start it and ask once more
        // before reporting anything.
        if (cause instanceof ApiError && cause.code === "unreachable") {
          if (await reviveServer()) {
            if (ticket !== latest.current) return;
            try {
              const body = await api.search({
                q, mode, limit: LIST_LIMIT, ...(override ?? {}),
              });
              if (ticket !== latest.current) return;
              setResponse(body);
              setError(null);
              setSelected(0);
              return;
            } catch (second) {
              if (ticket !== latest.current) return;
              setResponse(null);
              setError(second instanceof ApiError ? second.message : String(second));
              return;
            }
          }
        }
        if (ticket !== latest.current) return;
        setResponse(null);
        setError(cause instanceof ApiError ? cause.message : String(cause));
      } finally {
        clearTimeout(early);
        if (ticket === latest.current) setSearching(false);
      }
    }, DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [query, mode, override, searchAgain, reviveServer]);

  useEffect(() => {
    const q = query.trim();
    if (!q || USE_MOCK) {
      setFolder(null);
      return;
    }
    let live = true;
    const timer = setTimeout(() => {
      api
        .folders(q)
        .then((body) => live && setFolder(body.folders[0] ?? null))
        // A missing suggestion is not worth an error: the results are the point.
        .catch(() => live && setFolder(null));
    }, DEBOUNCE_MS);
    return () => {
      // An answer about the last query is not an answer about this one.
      live = false;
      clearTimeout(timer);
    };
  }, [query]);

  // The answer, if what was typed is a question. From the facts at once; from
  // the documents only when the facts have nothing and the typing has stopped.
  useEffect(() => {
    const q = query.trim();
    setAnswer(null);
    setThinking(false);
    if (!q || USE_MOCK) return;
    let live = true;
    let later: number | undefined;
    const timer = window.setTimeout(async () => {
      try {
        const body = await api.answer(q);
        if (!live) return;
        setAnswer(body.answer);
        if (!body.ask_documents) return;
        later = window.setTimeout(async () => {
          setThinking(true);
          try {
            const read = await api.answerFromDocuments(q);
            if (live) setAnswer(read.answer);
          } catch {
            // The results are still there, and are what was searched for.
          } finally {
            if (live) setThinking(false);
          }
        }, QUESTION_MS);
      } catch {
        // As above.
      }
    }, DEBOUNCE_MS);
    return () => {
      live = false;
      clearTimeout(timer);
      clearTimeout(later);
    };
  }, [query]);

  // A new query invalidates a "show weak matches" override.
  useEffect(() => setOverride(null), [query, mode]);

  useEffect(() => {
    try {
      localStorage.setItem(LAST_SEARCH, JSON.stringify({ query }));
    } catch {
      // A full or disabled store is not a reason to break searching.
    }
  }, [query]);

  useEffect(() => {
    listRef.current
      ?.querySelector<HTMLElement>(".row.selected")
      ?.scrollIntoView({ block: "nearest" });
  }, [selected]);

  const hide = useCallback(async () => {
    // Deliberately keeps the query, the results and any open document. What was
    // on screen is what should be there on the way back in.
    if (USE_MOCK) return;
    try {
      const { invoke } = await import("@tauri-apps/api/core");
      await invoke("hide_panel");
    } catch (cause) {
      // Swallowing this leaves a panel on screen that will not close and no
      // clue why. It is the one error the user cannot work around.
      setFlash(`Could not close the panel: ${cause}`);
    }
  }, []);

  const openFolder = useCallback(async () => {
    if (!folder) return;
    if (USE_MOCK) {
      console.info("open folder", folder.path);
      return;
    }
    try {
      const { openPath } = await import("@tauri-apps/plugin-opener");
      await openPath(folder.path);
      await hide();
    } catch (cause) {
      setFlash(`Could not open ${folder.display}: ${cause}`);
    }
  }, [folder, hide]);

  /**
   * In split mode the selection *is* the preview.
   *
   * The list is a reading queue there, and needing to press enter on each one
   * turns walking a queue into a series of decisions. Debounced, so holding the
   * down arrow does not fetch every row it passes through.
   *
   * Only while the list is what is on the left. Beside a process it used to
   * replace the item just opened with whichever result was selected behind it.
   */
  useEffect(() => {
    if (!split || gathering) return;
    const hit = hits[selected];
    if (!hit) {
      // The document on the right belonged to results that are gone.
      setStack((open) => (open.length ? [] : open));
      return;
    }
    if (stack.length > 1 || activeDocId === hit.doc_id) return;
    const timer = setTimeout(() => setStack([{ kind: "doc", id: hit.doc_id }]), 140);
    return () => clearTimeout(timer);
  }, [split, gathering, hits, selected, stack.length, activeDocId]);

  /** Read a document inside the panel. */
  const read = useCallback((hit: Hit | null) => {
    if (!hit) return;
    listScroll.current = resultsRef.current?.scrollTop ?? 0;
    // Nothing left selected in the query, so ⌘C means the document.
    const end = inputRef.current?.value.length ?? 0;
    inputRef.current?.setSelectionRange(end, end);
    setReadingItem(null);
    setStack([{ kind: "doc", id: hit.doc_id }]);
  }, []);

  /**
   * Enter, pressed before the answer to what was typed has arrived.
   *
   * The list still shows the previous query's results for that moment, and
   * opening the top one of those is opening the wrong document. Remembered, and
   * honoured when the right ones land.
   */
  const openFirst = useRef(false);
  const stale = !!query.trim() && response?.query.raw !== query.trim();
  useEffect(() => {
    if (!openFirst.current || stale) return;
    openFirst.current = false;
    read(hits[0] ?? null);
  }, [hits, stale, read]);

  /**
   * Typing in the search box is always a search.
   *
   * The field used to turn read-only whenever anything was open, so that a
   * document could have j and k for itself. In the two-pane layout something is
   * open after every search, which meant you could type one query and never
   * change it. The box now takes whatever is typed, whatever is on screen, and
   * what was covering the results gets out of their way.
   */
  const type = useCallback(
    (text: string) => {
      openFirst.current = false;
      setQuery(text);
      setGatherSlug(null);
      setFacts(false);
      setReadingItem(null);
      // Nothing has been moved; the file is where it was. Left waiting, its
      // folder box took focus when it appeared, halfway through the word being
      // typed, and Enter then moved the file.
      setDropped([]);
      setStack((open) => (split ? open.slice(0, 1) : []));
    },
    [split],
  );

  /*
   * ⌘\ and ⌘H are bound at the document only, never here as well.
   *
   * Both handlers see the same keystroke — React's runs as it bubbles to the app
   * container, the listener runs when it reaches the document — so a key bound in
   * both places fired twice. ⌘H survived that, being idempotent. ⌘\ toggled the
   * layout and toggled it straight back, which looks exactly like a key that does
   * nothing.
   */

  /**
   * Back to the resting state: no query, no process, nothing open.
   *
   * Reachable from every screen, because the alternative is pressing Escape an
   * uncertain number of times and hoping.
   */
  const goHome = useCallback(() => {
    setQuery("");
    setResponse(null);
    setStack([]);
    setGatherSlug(null);
    setPicking(false);
    setFacts(false);
    setMode("hybrid");
    requestAnimationFrame(() => inputRef.current?.focus());
  }, []);

  const back = useCallback(() => {
    setStack((current) => current.slice(0, -1));
  }, []);

  /**
   * The query field has focus unless another field needs it.
   *
   * Every change of screen hands it back, including the ones that close
   * something: the ⌘K sheet took focus for its filter and returned it to
   * nobody, so the next thing typed went nowhere.
   */
  useEffect(() => {
    if (showActions || dropped.length) return;
    inputRef.current?.focus();
  }, [stack.length, layout, gatherSlug, picking, facts, dropped.length, showActions, showKeys]);

  /**
   * A PDF or an email is a separate page inside this one, and once clicked it
   * keeps every keystroke, Escape included.
   *
   * An email gives the keyboard back at once. Text selected in it stays
   * selected, and ⌘C in DocView reads it from out here. A PDF forgets its
   * selection as soon as it loses the keyboard, so it gives it back after a
   * plain click, and after selecting keeps it for ⌘C until the pointer leaves.
   */
  useEffect(() => {
    let lastClick = 0;
    const afterPdfClick = async (frame: HTMLIFrameElement) => {
      // A second click so soon is a double click, which selects a word.
      const again = Date.now() - lastClick < 500;
      lastClick = Date.now();
      if (again || USE_MOCK) return;
      try {
        // The frame reports no mouse events, so the app is asked instead.
        const { invoke } = await import("@tauri-apps/api/core");
        const { cursorPosition } = await import("@tauri-apps/api/window");
        const from = await cursorPosition();
        while (await invoke<boolean>("pointer_down")) {
          await new Promise((done) => setTimeout(done, 30));
        }
        const to = await cursorPosition();
        const dragged = Math.hypot(to.x - from.x, to.y - from.y) > 6;
        if (!dragged && document.activeElement === frame) inputRef.current?.focus();
      } catch {
        // Not in the app. The pointer leaving still gives it back.
      }
    };
    const clicked = () => {
      // Focus has not landed in the frame yet when the window loses it.
      setTimeout(() => {
        const frame = document.activeElement;
        if (!(frame instanceof HTMLIFrameElement)) return;
        if (frame.classList.contains("mail-frame")) inputRef.current?.focus();
        else void afterPdfClick(frame);
      }, 0);
    };
    const left = () => {
      if (document.activeElement instanceof HTMLIFrameElement) inputRef.current?.focus();
    };
    window.addEventListener("blur", clicked);
    document.addEventListener("mousemove", left);
    return () => {
      window.removeEventListener("blur", clicked);
      document.removeEventListener("mousemove", left);
    };
  }, []);

  // Restore the list exactly where it was, once it is on screen again.
  useEffect(() => {
    if (stack.length === 0 && resultsRef.current) {
      resultsRef.current.scrollTop = listScroll.current;
    }
  }, [stack.length]);

  /**
   * Where a hit's bytes actually are.
   *
   * A result carries a content hash, which is enough for mail — but a document
   * from the filesystem keeps no blob, so the hash addresses nothing. One
   * request to /doc answers it for either kind rather than guessing from the
   * hash and 404ing on half the index.
   */
  const locate = useCallback(async (hit: Hit) => {
    const doc = await api.doc(hit.doc_id);
    return { path: doc.provenance?.path ?? null, url: doc.blob?.url ?? null };
  }, []);

  /** Open the original in whatever handles its type. */
  const open = useCallback(
    async (hit: Hit | null) => {
      if (!hit) return;
      if (USE_MOCK) {
        console.info("open", hit.doc_id);
        return;
      }
      try {
        const opener = await import("@tauri-apps/plugin-opener");
        if (hit.kind === "message" && hit.source === "gmail") {
          const id = hit.sources[0]?.source_uid.split("#")[0];
          if (id) {
            await opener.openUrl(`https://mail.google.com/mail/u/0/#all/${id}`);
            await hide();
            return;
          }
        }
        const { path, url } = await locate(hit);
        if (path) await opener.openPath(path);
        else if (url) await opener.openUrl(api.bytesUrl(url));
        else return;
        await hide();
      } catch (cause) {
        setFlash(`Could not open: ${cause}`);
      }
    },
    [hide, locate],
  );

  /**
   * Reveal the stored original in Finder.
   *
   * Finder takes a path, not a URL, which is why /status exposes blob_dir: the
   * store is content-addressed, so the hash plus that root is the whole path.
   */
  const reveal = useCallback(
    async (hit: Hit | null) => {
      if (!hit) return;
      if (USE_MOCK) {
        console.info("reveal", hit.doc_id);
        return;
      }
      try {
        // Mail has no file to reveal. Its blob is a content-addressed .eml in a
        // directory that means nothing to a reader, so it opens where it
        // actually lives instead.
        if (hit.kind === "message" && hit.source === "gmail") {
          await open(hit);
          return;
        }
        const { path } = await locate(hit);
        const target =
          path ?? (hit.content_hash && blobDir ? api.blobPath(blobDir, hit.content_hash) : null);
        if (!target) return;
        const { revealItemInDir } = await import("@tauri-apps/plugin-opener");
        await revealItemInDir(target);
        await hide();
      } catch (cause) {
        setFlash(`Could not reveal: ${cause}`);
      }
    },
    [blobDir, hide, locate, open],
  );

  /** Put a folder or a file first in every later search, or stop. */
  const prioritise = useCallback(async (path: string, on: boolean) => {
    const name = path.split("/").pop();
    try {
      if (!USE_MOCK) await api.prioritise(path, on);
      setFlash(on ? `${name} now comes first` : `${name} is ordinary again`);
      setSearchAgain((n) => n + 1);
    } catch (cause) {
      setFlash(`Could not change that: ${cause}`);
    }
  }, []);

  const actions: Action[] = useMemo(() => {
    if (!current) return [];
    const list: Action[] = [
      { id: "read", label: "Read here", hint: "↵", run: () => read(current) },
      { id: "reveal", label: "Reveal in Finder", hint: "⌘↵", run: () => reveal(current) },
      // Still offered: reading it here is the default, not a replacement for
      // whatever the reader actually wants to do with the file.
      { id: "open", label: "Open in default app", hint: "⌘O", run: () => open(current) },
      {
        id: "copy-title",
        label: "Copy subject",
        run: () => navigator.clipboard.writeText(current.title ?? ""),
      },
      {
        id: "copy-uid",
        label: "Copy source id",
        run: () =>
          navigator.clipboard.writeText(
            `${current.sources[0]!.source}:${current.sources[0]!.source_uid}`,
          ),
      },
    ];
    if (current.priority) {
      const covered = current.priority;
      list.push({
        id: "ordinary",
        label: `Stop putting “${covered.split("/").pop()}” first`,
        run: () => prioritise(covered, false),
      });
    } else if (current.path) {
      const path = current.path;
      const folder = path.slice(0, path.lastIndexOf("/"));
      list.push(
        {
          id: "first-folder",
          label: `Always put “${folder.split("/").pop()}” first`,
          run: () => prioritise(folder, true),
        },
        { id: "first-file", label: "Always put this file first", run: () => prioritise(path, true) },
      );
    }
    // Only offered when there is more than one copy — otherwise it is a lie.
    if (current.sources.length > 1) {
      list.push({
        id: "copies",
        label: `Copy all ${current.sources.length} source ids`,
        run: () =>
          navigator.clipboard.writeText(
            current.sources.map((s) => `${s.source}:${s.source_uid}`).join("\n"),
          ),
      });
    }
    return list;
  }, [current, open, prioritise, reveal, read]);

  const settleReading = (item: { slug: string; what: string }) => {
    void api
      .dismissItem(item.slug, item.what, { verdict: "done" })
      .then(() => {
        setReadingItem(null);
        setStack([]); // back to the process, where the change shows
      })
      .catch(() => setFlash("Could not settle it"));
  };

  const undoMove = (move: number) => {
    setPlaced(null);
    void api
      .placeUndo(move)
      .then(() => setFlash("Put back where it was"))
      .catch(() => setFlash("Could not put it back"));
  };

  /** Escape backs out of one thing at a time, innermost first. */
  const escape = () => {
    if (showKeys) setShowKeys(false);
    else if (placed) setPlaced(null);
    // Leaves the file exactly where it was: nothing has been moved yet.
    else if (dropped.length) setDropped((queue) => queue.slice(1));
    else if (picking) setPicking(false);
    // Split mode: the preview follows the selection, so backing out of it would
    // only re-open it a moment later and Escape would look broken.
    else if (stack.length > (split && gatherSlug === null && !facts ? 1 : 0)) back();
    else if (facts) setFacts(false);
    else if (gatherSlug !== null) setGatherSlug(null);
    else void hide();
  };

  const openFacts = () => {
    setStack([]);
    setGatherSlug(null);
    setPicking(false);
    if (!facts) factPlace.current = 0;
    setFacts(true);
  };

  const move = (by: number) => {
    setSelected((i) => Math.max(0, Math.min(i + by, hits.length - 1)));
    // In split, moving on from a message also moves on from its attachment.
    if (split) setStack((open) => open.slice(0, 1));
  };

  /**
   * Every key this screen owns. The views own theirs: a document scrolls, a
   * process settles, the filing screen files.
   *
   * No key here, or in any view, is a bare letter. Letters are typing.
   */
  const onKey = (event: KeyboardEvent) => {
    // Enter while choosing a character is the input method's, not ours.
    if (event.isComposing) return;
    const key = event.key.toLowerCase();
    // The sheet has its own field and list. Escape is answered here as well,
    // because the sheet hears it only while that field has focus.
    if (showActions) {
      if (key === "escape") {
        event.preventDefault();
        setShowActions(false);
      }
      return;
    }

    // ⌘ only. Ctrl has its own meanings in every text field on a Mac: Ctrl-H
    // deletes a letter, and here it wiped the whole search.
    const meta = event.metaKey;
    const does = (act: () => void) => {
      event.preventDefault();
      act();
    };

    if (key === "escape") return does(escape);

    if (meta) {
      // Anywhere.
      if (event.shiftKey && key === "p") return does(() => setPinned((on) => !on));
      if (event.shiftKey && key === "f") return does(() => void openFolder());
      if (key === "/") return does(() => setShowKeys((open) => !open));
      if (key === "\\") return does(() => setLayout(split ? "stack" : "split"));
      if (key === "h") return does(goHome);
      if (key === "p") {
        return does(() => {
          setStack([]);
          setFacts(false);
          setPicking(true);
        });
      }
      if (key === "j") return does(openFacts);
      if (key === "z" && placed?.move != null) return does(() => undoMove(placed.move!));
      // The process view settles its own items while it is on screen. In one
      // column the document has replaced it, so the key is answered here.
      if (key === "d" && readingItem && reading && !split) {
        return does(() => settleReading(readingItem));
      }
    }

    // Typing with the focus lost somewhere, after a click on a document say,
    // is still typing. Moving focus now is enough for this very keystroke to
    // land in the field.
    const input = inputRef.current;
    if (meta && key === "a" && (event.target === input || !isTextField(event.target))) {
      return does(() => {
        input?.focus();
        input?.select();
      });
    }
    if (!isTextField(event.target)) {
      // Option and dead keys type characters too: @ on a German keyboard is one.
      // Space is typing unless it would press the button it was pressed on.
      const pressing = event.key === " " && !!(event.target as Element | null)?.closest?.("button");
      const types =
        !meta && !event.ctrlKey && !pressing && (event.key.length === 1 || event.key === "Dead");
      if (types || key === "backspace" || (meta && key === "v")) input?.focus();
    }

    // The rest is about the list, so only while the list is there to act on.
    if (dropped.length || picking || facts) return;
    if (key === "tab") {
      // Promote the query from "find me the thing" to "what is the state of the
      // thing". Tab because it reads as going deeper into what is already there.
      return does(() => {
        if (query.trim() && (split || !reading)) setGatherSlug(matchProcess(query) ?? "");
      });
    }
    if (gatherSlug !== null || (reading && !split)) return;

    if (key === "arrowdown") return does(() => move(1));
    if (key === "arrowup") return does(() => move(-1));
    if (key === "enter" && !meta) {
      // Enter reads it here. Leaving the panel to open Gmail or Preview is the
      // failure this view exists to remove; ⌘↵ still reveals the original.
      return does(() => {
        if (stale) openFirst.current = true;
        else read(current);
      });
    }
    if (!meta) return;
    if (key === "s") return does(() => setSort(sort === "newest" ? "rank" : "newest"));
    if (key === "k") return does(() => current && setShowActions(true));
    if (["1", "2", "3"].includes(key)) return does(() => setMode(MODES[Number(key) - 1]!));
    // With a document open beside the list, these two are the document's.
    if (reading) return;
    if (key === "enter") return does(() => void reveal(current));
    if (key === "o") return does(() => void open(current));
  };

  /*
   * One listener, on the document, for the life of the panel.
   *
   * A React handler on the container sees only keys pressed while focus is
   * inside it, so clicking any plain text left the arrows dead. And two
   * listeners meant two opinions about the same key.
   */
  const handler = useRef(onKey);
  useEffect(() => {
    handler.current = onKey;
  });
  useEffect(() => {
    const listen = (event: KeyboardEvent) => handler.current(event);
    document.addEventListener("keydown", listen);
    return () => document.removeEventListener("keydown", listen);
  }, []);

  const openDoc = (docId: number) => {
    listScroll.current = resultsRef.current?.scrollTop ?? 0;
    setReadingItem(null);
    setStack([{ kind: "doc", id: docId }]);
  };

  const listContent = (
    <>
      {!!query.trim() && <AnswerCard answer={answer} thinking={thinking} onOpen={openDoc} />}
      {hits.length > 0 && (
        <ul className="rows" ref={listRef} role="listbox">
          {hits.map((hit, i) => (
            <ResultRow
              key={`${hit.doc_id}-${hit.rank}`}
              hit={hit}
              selected={i === selected}
              // Not in split, where selecting is opening: the pointer crosses the
              // list on its way to the document and would change it en route.
              onSelect={split ? undefined : () => setSelected(i)}
              // Clicking a result reads it, exactly as Enter does. Sending the
              // reader straight out to Preview or Gmail skips the view built for
              // the purpose, and is not what a click means anywhere else in a
              // list.
              onOpen={() => {
                setSelected(i);
                read(hit);
              }}
            />
          ))}
        </ul>
      )}

      {hits.length === 0 && response?.empty_reason && (
        <EmptyState reason={response.empty_reason} onRetry={setOverride} />
      )}

      {/* A search in flight is not an empty result list. Drawing one is how a
          slow first query — the model loading after a restart — became
          indistinguishable from a document that was not there. */}
      {hits.length === 0 && !response && !error && !!query.trim() && (
        <div className="empty">
          <div className="empty-headline">Searching…</div>
          {!modelReady && (
            <div className="empty-detail dim">
              First search since the server started — loading the embedding
              model. This one is slow; the rest are not.
            </div>
          )}
        </div>
      )}

      {hits.length === 0 && !query.trim() && (
        <HomeView
          active={dropped.length === 0 && !showKeys}
          summons={summons}
          onOpenProcess={(slug) => setGatherSlug(slug)}
          onOpenFacts={openFacts}
        />
      )}

      {error && (
        <div className="empty">
          <div className="empty-headline">Search did not work</div>
          <div className="empty-detail">{error}</div>
        </div>
      )}
    </>
  );

  const picker = (
    <ProcessPicker
      processes={processes}
      query={query}
      onOpen={(slug) => {
        setPicking(false);
        setGatherSlug(slug);
      }}
      onCreated={() => void refreshProcesses()}
      onClose={() => setPicking(false)}
    />
  );

  const gatherPane = (
    <GatherView
      slug={gatherSlug || null}
      query={query}
      // So the row you are reading stays marked in the list beside it.
      activeDocId={split ? activeDocId : null}
      onOpenDoc={(docId, item) => {
        listScroll.current = resultsRef.current?.scrollTop ?? 0;
        setReadingItem(
          item && gatherSlug ? { slug: gatherSlug, what: item.what } : null,
        );
        setStack([{ kind: "doc", id: docId }]);
      }}
    />
  );

  const docPane = reading ? (
    <DocView
      view={stack[stack.length - 1]!}
      query={query}
      blobDir={blobDir}
      // In split mode the list keeps the arrows.
      keys={!split}
      onOpen={(next) => setStack((current) => [...current, next])}
      onExit={back}
    />
  ) : null;

  const searchBox = (
    <div className="search drag-handle" onMouseDown={beginDrag}>
        <input
          ref={inputRef}
          className="query"
          placeholder="Search"
          value={query}
          onChange={(event) => type(event.target.value)}
          spellCheck={false}
          autoComplete="off"
        />
      {searching && <span className="syncing" title="searching" />}
      {response?.query.searched !== response?.query.raw && response && (
        <span className="rewritten" title="the date became a filter">
          {response.query.searched}
        </span>
      )}
    </div>
  );

  const folderHint =
    folder && !gathering && (split || !reading) ? (
      <FolderJump folder={folder} onOpen={() => void openFolder()} />
    ) : null;

  const placePane = dropped.length ? (
    <PlaceView
      // One screen per file. Reused, it still thought it was moving the last one
      // and would not move this one at all.
      key={dropped[0]}
      path={dropped[0]!}
      onDone={(result) => {
        setPlaced(result);
        setDropped((queue) => queue.slice(1));
      }}
      onCancel={() => setDropped((queue) => queue.slice(1))}
    />
  ) : null;

  const sidePane = picking ? picker : facts ? <FactsView place={factPlace} onOpenDoc={openDoc} /> : gatherSlug !== null ? gatherPane : listContent;

  const footer = (
    <Footer
      response={gathering ? null : response}
      mode={mode}
      error={error}
      problem={problem}
      back={(reading && !split) || gathering || dropped.length > 0}
      settles={gatherSlug !== null}
      sort={sort}
      pinned={pinned || dropped.length > 0}
      syncing={syncing}
      onSignIn={() => void signIn()}
      onActions={current && !gathering ? () => setShowActions(true) : undefined}
      onKeys={() => setShowKeys(true)}
      onDrag={beginDrag}
    />
  );

  return (
    <div className={split ? "app app-split" : "app"}>
      {split ? (
        <div className="split-body">
          <aside className="pane-side">
            {searchBox}
            {folderHint}
            <div className="results" ref={resultsRef}>{sidePane}</div>
          </aside>
          <main className="pane-main">
            {placePane ?? docPane ?? (
              <div className="empty pane-empty">
                <div className="empty-detail dim">What you select opens here.</div>
              </div>
            )}
          </main>
        </div>
      ) : (
        <>
          {searchBox}
          {folderHint}
          <div
            className={`results${reading || gathering || dropped.length ? " reading" : ""}`}
            ref={resultsRef}
          >
            {placePane ?? (picking ? picker : docPane ?? sidePane)}
          </div>
        </>
      )}

      {footer}

      {showActions && (
        <Actions hit={current} actions={actions} onClose={() => setShowActions(false)} />
      )}

      {showKeys && <Keys onClose={() => setShowKeys(false)} />}

      {/* A drop target you can see. Dashed rather than solid, because the panel
          is not a well and the file is not falling in yet. */}
      {dragging && dropped.length === 0 && (
        <div className="drop-veil">
          <div className="drop-veil-inner">
            <div className="drop-title">Drop it here</div>
            <div className="dim">Muster will say where it thinks it belongs</div>
          </div>
        </div>
      )}

      {placed && (
        <Placed
          name={placed.name}
          to={placed.to}
          onUndo={placed.move == null ? null : () => undoMove(placed.move!)}
          onClose={() => setPlaced(null)}
        />
      )}

      {flash && <div className="doc-flash place-flash">{flash}</div>}
    </div>
  );
}
