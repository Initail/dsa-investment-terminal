import type { StockIndexItem } from '../types/stockIndex';

type StockMarket = 'A股' | '港股' | '美股';
export type ChatStockChoice =
  | { kind: 'send'; message: string }
  | { kind: 'choose'; candidates: StockIndexItem[] }
  | { kind: 'missingMarket' };

// Only a standalone name or a single, affirmative name request is eligible.
// Comparisons, embedded mentions, codes and free-form questions go to the server.
const REQUEST_PREFIX = /^(?:请|麻烦)?\s*(?:重点)?\s*(?:分析|研究|诊断|看看|改看|换成|切换到)(?:一下|下)?\s*:?\s*/u;
const MARKET_PREFIX = /^(A\s*股|港股|美股)\s*/iu;
const MARKET_SUFFIX = /\s*(?:\((A\s*股|港股|美股)\)|(A\s*股|港股|美股))$/iu;
const CHOICE_SUFFIX = '」\n问股已选标的：切换到 ';

function marketMatches(row: StockIndexItem, market: StockMarket): boolean {
  if (market === 'A股') return (row.market === 'CN' || row.market === 'BSE') && row.assetType === 'stock';
  return row.market === (market === '港股' ? 'HK' : 'US');
}

export function confirmedChatQuestion(original: string, stock: StockIndexItem): string {
  // Quote the original even when it contains a switch verb. Only the selected
  // code is an affirmative switch under the shared chat/stream protocol.
  return `「${original}${CHOICE_SUFFIX}${stock.canonicalCode}`;
}

export function displayChatQuestion(message: string): string {
  if (!message.startsWith('「')) return message;
  const marker = message.lastIndexOf(CHOICE_SUFFIX);
  if (marker < 0 || !/^[A-Za-z0-9.^-]+$/.test(message.slice(marker + CHOICE_SUFFIX.length))) return message;
  return message.slice(1, marker);
}

export function resolveChatStockChoice(message: string, rows: ReadonlyArray<StockIndexItem>): ChatStockChoice {
  const plain = { kind: 'send' as const, message };
  if (!rows.length || /[\r\n]/.test(message)) return plain;
  const subject = message.normalize('NFKC').replace(REQUEST_PREFIX, '').replace(/[。!?]$/, '').trim();
  const prefix = subject.match(MARKET_PREFIX);
  const rest = subject.slice(prefix?.[0].length ?? 0);
  const suffix = rest.match(MARKET_SUFFIX);
  const name = rest.slice(0, suffix?.index ?? rest.length);
  if (!/^[\p{Script=Han}A-Za-z0-9·-]{2,32}$/u.test(name) || !/\p{Script=Han}/u.test(name)) return plain;
  const market = (prefix?.[1] || suffix?.[1] || suffix?.[2])?.toUpperCase().replace(/\s/g, '') as StockMarket | undefined;
  if (prefix && suffix) return { kind: 'missingMarket' };
  const key = name.toLowerCase();
  const exact = new Map<string, StockIndexItem>();
  const partial = new Map<string, StockIndexItem>();
  for (const row of rows) {
    if (!row.active) continue;
    const labels = [row.nameZh, ...(row.aliases ?? [])].map((label) => label.normalize('NFKC').toLowerCase());
    if (labels.includes(key)) exact.set(row.canonicalCode, row);
    else if (key.length >= 3 && labels.some((label) => label.startsWith(key))) partial.set(row.canonicalCode, row);
  }
  const matches = exact.size ? exact : partial;
  const candidates = [...matches.values()].filter((row) => !market || marketMatches(row, market));
  if (market && matches.size && candidates.length === 0) return { kind: 'missingMarket' };
  if (exact.size && candidates.length === 1) {
    return market ? { kind: 'send', message: confirmedChatQuestion(message, candidates[0]) } : plain;
  }
  return candidates.length ? { kind: 'choose', candidates } : plain;
}
