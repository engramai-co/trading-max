import { useLocale } from "@/components/locale-provider";
import { EvidenceLink } from "./cards";
import type { AnswerBlock } from "./chat-reply";
import { blockCitation, readableDates } from "./evidence";
import { assistantAnswerClass, assistantTurnStatusClass } from "./sidebar-classes";

export function VerifiedBlockReply({ blocks, status }: { blocks: readonly AnswerBlock[]; status: string }) {
  const { locale, timeZone } = useLocale();
  if (!blocks.length && !status) return null;
  return <div className={assistantAnswerClass}>
    {blocks.map(block => <p className="mx-reading-line" key={block.block_id}>
      {readableDates(block.text.trim(), locale, timeZone)}
      {block.citations.map((evidence, index) => <EvidenceLink
        key={index} evidence={{ ...evidence, [blockCitation]: true }} observation={block.text.trim()} />)}
    </p>)}
    {status && <p className={assistantTurnStatusClass}>{status}</p>}
  </div>;
}
