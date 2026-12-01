import { describe, expect, it } from 'vitest';
import type { StockIndexItem } from '../../types/stockIndex';
import { confirmedChatQuestion, displayChatQuestion, resolveChatStockChoice } from '../chatStockChoice';

const sh: StockIndexItem = { canonicalCode: '601727.SH', displayCode: '601727', nameZh: '上海电气',
  aliases: ['电气集团'], market: 'CN', assetType: 'stock', active: true };
const hk: StockIndexItem = { ...sh, canonicalCode: '02727.HK', displayCode: '02727', market: 'HK' };
const power: StockIndexItem = { ...sh, canonicalCode: '600021.SH', displayCode: '600021', nameZh: '上海电力', aliases: [] };
const index = [sh, hk, power, { ...sh, canonicalCode: 'old', active: false }, sh];

describe('direct stock questions', () => {
  it.each(['上海电气', '重点分析下：上海电气', '请分析一下上海电气！', '切换到上海电气', '分析电气集团'])(
    'offers every active distinct identity for %s', (question) => {
      expect(resolveChatStockChoice(question, index)).toEqual({ kind: 'choose', candidates: [sh, hk] });
    },
  );
  it.each([
    ['重点分析下：A股上海电气', sh], ['分析港股上海电气', hk], ['上海电气（港股）', hk], ['上海电气 A股', sh],
  ] as const)('respects the explicit market in %s', (question, stock) => {
    const message = confirmedChatQuestion(question, stock);
    expect(resolveChatStockChoice(question, index)).toEqual({ kind: 'send', message });
    expect(displayChatQuestion(message)).toBe(question);
  });
  it('asks for a full code when the explicitly named market has no match', () => {
    expect(resolveChatStockChoice('美股上海电气', index)).toEqual({ kind: 'missingMarket' });
  });
  it('requires a choice even for a fuzzy prefix with only one candidate', () => {
    expect(resolveChatStockChoice('研究上海电', [sh])).toEqual({ kind: 'choose', candidates: [sh] });
    expect(resolveChatStockChoice('上海电', index)).toEqual({ kind: 'choose', candidates: [sh, hk, power] });
  });
  it.each(['风险呢', '普通追问', '分析上海电力', '看看 601727.SH', '上海电气和上海电力', '上海电气 02727.HK',
    '不要分析上海电气', '如果切换到上海电气呢', '比较上海电气和上海电力', '分析上海电气，然后看上海电力',
    '上海电气的风险如何？', '港股今天走势如何', '「切换到上海电气」', '分析上海电气\n风险呢'])('preserves %s verbatim', (message) => {
    expect(resolveChatStockChoice(message, index)).toEqual({ kind: 'send', message });
    expect(displayChatQuestion(message)).toBe(message);
  });
});
