import type { Hit } from "./api";

const ARMS: Record<string, string> = {
  keyword: "words",
  vector: "meaning",
  name: "name",
  priority: "put first",
};

/**
 * What a result is and why it is where it is, in one line.
 *
 * The arms are the part worth reading. Several agreeing is far stronger evidence
 * than one, and the fused score is a number that cannot say which happened.
 */
export function why(hit: Hit): string {
  const arms = Object.entries(hit.score.arms ?? {}).map(
    ([name, rank]) => `${ARMS[name] ?? name} #${rank}`,
  );
  return [
    hit.source === "gmail" ? "mail" : hit.source,
    hit.category,
    arms.length ? `matched on ${arms.join(", ")}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
}
