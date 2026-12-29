const sentenceEnd = /[.!?] (?=["“(]?[A-Z0-9])/g;
const abbreviation = /(?:(?:^|[ (])(?:[A-Z]\.)+|(?:^|[^\p{L}\p{N}_])(?:Inc|Co|Corp|Ltd|Plc|Bros|No|Nos|St|Mt|Mr|Mrs|Ms|Dr|Jr|Sr|vs|approx|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.)$/u;

export function profileSentences(description: string): string[] {
  const text = description.split(/[\p{White_Space}\u001c-\u001f]+/u).filter(Boolean).join(" ");
  const sentences: string[] = [];
  let start = 0;
  for (const boundary of text.matchAll(sentenceEnd)) {
    const end = (boundary.index ?? 0) + 1;
    if (abbreviation.test(text.slice(start, end))) continue;
    sentences.push(text.slice(start, end));
    start = end + 1;
  }
  sentences.push(text.slice(start));
  return sentences.filter(Boolean);
}

export function sentenceId(sentence: string): string {
  let value = 0x811c9dc5;
  for (const byte of new TextEncoder().encode(sentence)) value = Math.imul(value ^ byte, 0x01000193) >>> 0;
  return value.toString(16).padStart(8, "0");
}
