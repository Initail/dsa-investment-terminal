import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { AnalysisReport } from '../../../types/analysis';
import type { ArchivedPortfolioPlan, PortfolioPositionItem, PortfolioSnapshotResponse } from '../../../types/portfolio';
import { portfolioApi } from '../../../api/portfolio';
import { historyApi } from '../../../api/history';
import { buildHoldingPlan, getReportIdentity, getReportHoldingScope, useReportHoldingPlan } from '../holdingPlanData';
import { ReportMarkdownPanel } from '../ReportMarkdownPanel';
import { ReportMarkdownBody } from '../ReportMarkdownBody';
import { ReportStrategy } from '../ReportStrategy';

const report: AnalysisReport = {
  meta: { id: 14, stockCode: '000001.SZ', stockName: '示例股', queryId: '14', reportType: 'full', createdAt: '2026-08-20T12:00:00' },
  summary: { analysisSummary: '', operationAdvice: '空仓先建仓', trendPrediction: '', sentimentScore: 55 },
  details: { rawResult: { dashboard: { coreConclusion: { positionAdvice: { noPosition: '空仓先建仓', hasPosition: '守住原报告支撑线' } } } } },
  strategy: { idealBuy: '12.50', stopLoss: '10.40' },
};
const position = { symbol: '000001', market: 'cn', quantity: 125.5, currency: 'CNY', avgCost: 12.45,
  priceAvailable: false, lastPrice: 0, unrealizedPnlPct: 0 } as PortfolioPositionItem;
const account = { accountId: 1, accountName: '个人账户甲', market: 'cn', asOf: '2026-11-27', positions: [position] };
const snapshot = { asOf: '2026-11-28', accounts: [
  account, { ...account, accountId: 2, accountName: '个人账户乙', asOf: '2026-11-28', positions: [{ ...position, quantity: 50, priceAvailable: true, lastPrice: 14, priceDate: '2026-11-26', priceStale: true, priceSource: 'history_close', unrealizedPnlPct: 12.3, unrealizedPnlBase: 260.5, valuationCurrency: 'HKD' }] },
  { ...account, accountId: 3, accountName: '其他市场', positions: [{ ...position, market: 'kr' }] },
  { ...account, accountId: 4, accountName: '已平仓', positions: [{ ...position, quantity: 0 }] },
] } as PortfolioSnapshotResponse;
const markdown = ['# 个股报告', '~~~', '### 作战计划', '保留代码块', '~~~', '### 🎯 作战计划', '空仓先建仓', '#### 次级指令', '建仓分三次',
  '| 操作点位 | 价格 |', '| --- | --- |', '| 买入参考 | 12.50 |', '风险控制说明', '### 指标', '| 条目 | 数字 |', '| --- | --- |', '| 本益比 | 22 |'].join('\n\n').replace(/\|\n\n\|/g, '|\n|');

const archived = { schemaVersion: 1, holderAdvice: '持有现有仓位，分批减仓。', riskControl: '跌破 10.40 时复核。',
  snapshot: { accountId: 9, accountName: '生成报告的账户', symbol: '000001', market: 'cn', currency: 'CNY',
    valuationCurrency: 'HKD', quantity: 321, avgCost: 11.23, totalCost: 3604.83, lastPrice: 11,
    marketValueBase: 3861, unrealizedPnlBase: -80.12, unrealizedPnlPct: -2.04, priceAvailable: true,
    priceStale: true, priceDate: '2026-08-19', priceSource: 'history_close', priceProvider: 'fixture',
    fxStale: true, asOf: '2026-08-20', capturedAt: '2026-08-20T10:09:00+08:00', costMethod: 'avg' } } satisfies ArchivedPortfolioPlan;
const archivedReport: AnalysisReport = { ...report, details: { rawResult: { portfolioPlan: archived } } };
const archiveSource = ['# 个股报告', '### 持仓者作战计划', '**生成报告的账户** · 321 股 · 每股成本 11.23 CNY',
  archived.holderAdvice, archived.riskControl].join('\n\n');

describe('generated portfolio report', () => {
  it('keeps the cost basis and leaves missing valuation and advice unavailable', () => {
    const plan = { ...archived, holderAdvice: null, riskControl: null, snapshot: {
      ...archived.snapshot, priceSource: 'missing', priceAvailable: false, lastPrice: null,
      marketValueBase: null, unrealizedPnlBase: null, unrealizedPnlPct: null,
    } };
    const { container } = render(<ReportStrategy holdingPlan={{ archived: plan, language: 'zh' }} />);
    expect(container.textContent).toContain('11.23 CNY');
    expect(container.textContent).toContain('报告未提供估值');
    expect(container.textContent).toContain('原报告未提供持仓者策略');
    expect(container.textContent).not.toContain('浮动盈亏');
    expect(container.textContent).not.toContain('持有现有仓位');
  });

  it('keeps the archived account, units and strategy when opened from history or another account link', async () => {
    const get = vi.spyOn(portfolioApi, 'getSnapshot').mockResolvedValue(snapshot);
    function View({ scoped }: { scoped: boolean }) {
      const review = useReportHoldingPlan(archivedReport, scoped ? { accountId: 2, costMethod: 'fifo' } : undefined);
      return <ReportStrategy holdingPlan={review} strategy={report.strategy} />;
    }
    try {
      const { container, rerender } = render(<View scoped={false} />);
      for (const value of ['生成报告的账户', '321', '11.23 CNY', '-80.12 HKD', '-2.04%', '2026-08-19', '汇率滞后', archived.holderAdvice, archived.riskControl]) {
        expect(container.textContent).toContain(value);
      }
      rerender(<View scoped />);
      expect(container.textContent).not.toContain('12.50');
      expect(container.textContent).not.toContain('仅在此视图');
      expect(get).not.toHaveBeenCalled();
    } finally { vi.restoreAllMocks(); }
  });

  it('renders the archived Markdown verbatim and sends its source, plain text and exact file to export actions', async () => {
    const get = vi.spyOn(portfolioApi, 'getSnapshot').mockResolvedValue(snapshot);
    vi.spyOn(historyApi, 'getMarkdown').mockResolvedValue(archiveSource);
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', Object.assign(Object.create(navigator), { clipboard: { writeText } }));
    const blobs: Blob[] = [];
    const fakeUrl = Object.assign(class extends URL {}, {
      createObjectURL: (blob: Blob) => { blobs.push(blob); return 'blob:report'; }, revokeObjectURL: vi.fn(),
    });
    vi.stubGlobal('URL', fakeUrl);
    const download = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    function View() {
      return <ReportMarkdownPanel recordId={14} stockName="示例股" stockCode="000001.SZ" onRequestClose={vi.fn()}
        holdingPlan={useReportHoldingPlan(archivedReport)} />;
    }
    try {
      const { container } = render(<View />);
      expect(await screen.findByText(archived.holderAdvice)).toBeVisible();
      expect(container.querySelector('.report-original-plan')).toBeNull();
      expect(container.textContent).not.toContain('当前持仓账本');
      fireEvent.click(screen.getByRole('button', { name: '复制 Markdown 源码' }));
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(archiveSource));
      fireEvent.click(screen.getByRole('button', { name: '复制纯文本' }));
      await waitFor(() => expect(writeText).toHaveBeenCalledTimes(2));
      expect(writeText.mock.calls[1][0]).toContain('生成报告的账户 · 321 股');
      expect(writeText.mock.calls[1][0]).toContain(archived.holderAdvice);
      expect(writeText.mock.calls[1][0]).toContain(archived.riskControl);
      fireEvent.click(screen.getByRole('button', { name: '下载原始 Markdown' }));
      expect(download).toHaveBeenCalledOnce();
      const file = await new Promise((resolve) => {
        const reader = new FileReader(); reader.onload = () => resolve(reader.result); reader.readAsText(blobs[0]);
      });
      expect(file).toBe(archiveSource);
      expect(get).not.toHaveBeenCalled();
    } finally { vi.unstubAllGlobals(); vi.restoreAllMocks(); }
  });
});

describe('private holding plan in stock reports', () => {
  it('shows a separate current-ledger review below the original battle section and tables', () => {
    const holdingPlan = buildHoldingPlan(report, snapshot);
    const { container } = render(<ReportMarkdownBody content={markdown} holdingPlan={holdingPlan} />);
    expect(screen.getByText('守住原报告支撑线')).toBeInTheDocument();
    for (const value of ['个人账户甲', '个人账户乙', '125.5', '12.45 CNY', '2026-11-27', '2026-11-28', '2026-08-20', '2026-11-26', '12.30%', '260.50 HKD', '10.40']) {
      expect(container.textContent).toContain(value);
    }
    expect(container.textContent).toContain('缺少行情');
    const privateSection = screen.getByRole('region', { name: '当前账本复核' });
    expect(screen.getByText('260.50 HKD')).toHaveAttribute('data-direction', 'up');
    for (const value of ['其他市场', '已平仓', '12.50', '空仓先建仓', '建仓分三次']) expect(privateSection).not.toHaveTextContent(value);
    expect(container.querySelector('pre')?.textContent).toContain('保留代码块');
    const supplement = privateSection.closest('details')!;
    expect(supplement.open).toBe(true);
    fireEvent.click(supplement.querySelector('summary')!);
    expect(supplement.open).toBe(false);
    expect(screen.getByText('买入参考')).toBeVisible();
    expect(screen.getByText('风险控制说明')).toBeVisible();
    expect(screen.getByText('本益比').closest('.report-table-scroll')).not.toBeNull();
  });

  it('honors only validated context for the selected task and uses the actual market date of offset timestamps', () => {
    const search = '?reportTask=14&accountId=2&costMethod=avg';
    expect(getReportHoldingScope(report, search)).toEqual({ accountId: 2, costMethod: 'avg' });
    for (const bad of [search.replace('14', '15'), search.replace('=2', '=-2'), search.replace('avg', 'bad')]) {
      expect(getReportHoldingScope(report, bad)).toBeUndefined();
    }
    const asset = { ...report, meta: { ...report.meta, createdAt: '2026-08-20T23:30:00Z' } };
    const plan = buildHoldingPlan(asset, { ...snapshot, costMethod: 'avg' }, { accountId: 2, costMethod: 'avg' })!;
    expect(plan.reportDate).toBe('2026-08-21');
    expect(plan.rows.map(row => row.accountId)).toEqual([2]);
    const { container } = render(<ReportMarkdownBody content={markdown} holdingPlan={plan} />);
    expect(container.textContent).toContain('平均成本');
    expect(container.textContent).not.toContain('个人账户甲');
  });

  it('calculates a stop-price scenario only for a single unambiguous price and matching dated observations', () => {
    const timed = { ...report, meta: { ...report.meta, currentPrice: 11, createdAt: '2026-11-27T10:00:00+08:00' } };
    const valued = { ...position, quantity: 100, avgCost: 12, lastPrice: 11, priceSource: 'history_close', priceDate: '2026-11-27', priceAvailable: true, priceStale: false, marketValueBase: 1100, valuationCurrency: 'CNY' };
    const data = { ...snapshot, accounts: [{ ...snapshot.accounts[0], positions: [valued] }] };
    const plan = buildHoldingPlan(timed, data)!;
    expect(plan.rows[0].stopScenario?.pnl).toBeCloseTo(-160);
    const { container, rerender } = render(<ReportMarkdownBody content={markdown} holdingPlan={plan} />);
    expect(container.textContent).toContain('账面盈亏约 -160.00 CNY');
    expect(container.textContent).toContain('1,100.00 CNY');
    for (const asset of [
      { ...timed, strategy: { stopLoss: '10.40–10.60' } },
      { ...timed, meta: { ...timed.meta, currentPrice: 14 } },
      { ...timed, meta: { ...timed.meta, createdAt: '2026-11-26' } },
    ]) {
      const review = buildHoldingPlan(asset, data)!;
      expect(review.rows[0].stopScenario).toBeUndefined();
      rerender(<ReportMarkdownBody content={markdown} holdingPlan={review} />);
      expect(container.textContent).toContain('估值价与每股成本的差额为 -1 CNY');
      expect(container.textContent).not.toContain('账面盈亏约');
    }
  });

  it('shows no invented holder instructions in the structured report when the model only supplied an entry plan', () => {
    const noAdvice = { ...report, details: {} };
    const holdingPlan = buildHoldingPlan(noAdvice, snapshot);
    const { container } = render(<ReportStrategy strategy={report.strategy} holdingPlan={holdingPlan} />);
    expect(container.textContent).toContain('原报告未提供持仓者策略');
    expect(screen.getByRole('region', { name: '当前账本复核' })).not.toHaveTextContent('12.50');
    expect(screen.getByText('12.50')).toBeVisible();
    expect(container.textContent).toContain('10.40');
  });

  it.each(['空仓者可等待回调再买入', '建议分三次建仓', 'Open a new position after a pullback', '持仓者建议：具体操作指引'])('does not relabel an entry instruction or placeholder as holder advice (%s)', advice => {
    const asset = { ...report, details: { rawResult: { dashboard: { core_conclusion: { position_advice: { has_position: advice, no_position: advice } } } } } };
    expect(buildHoldingPlan(asset, snapshot)?.advice).toBeUndefined();
  });

  it.each([
    ['HK00700', '700', 'hk'], ['BRK.B', 'BRK-B', 'us'], ['BAC-PL', 'BAC-PL', 'us'], ['7203.T', '7203', 'jp'],
    ['005930.KS', '005930', 'kr'], ['2330.TW', '2330', 'tw'],
  ])('matches %s within its own market', (stockCode, symbol, market) => {
    const asset = { ...report, meta: { ...report.meta, stockCode } };
    const data = { ...snapshot, accounts: [{ ...snapshot.accounts[0], positions: [{ ...position, symbol, market }] }] };
    expect(buildHoldingPlan(asset, data)?.rows).toHaveLength(1);
  });

  it('excludes indices, absent holdings, conflicting market metadata and distinct exchange-qualified symbols', () => {
    expect(getReportIdentity({ ...report, meta: { ...report.meta, assetType: 'index' } })).toBeNull();
    expect(buildHoldingPlan(report, { ...snapshot, accounts: [] })).toBeNull();
    const wrongMarket = { ...report, meta: { ...report.meta, marketPhaseSummary: { market: 'kr', phase: 'unknown' as const, warnings: [] } } };
    expect(getReportIdentity(wrongMarket)).toBeNull();
    for (const [stockCode, symbol, market] of [['005930.KS', '005930.KQ', 'kr'], ['2330.TW', '2330.TWO', 'tw'], ['000001.SZ', '000001.SH', 'cn']]) {
      expect(buildHoldingPlan({ ...report, meta: { ...report.meta, stockCode } }, { ...snapshot, accounts: [{ ...snapshot.accounts[0], positions: [{ ...position, symbol, market }] }] })).toBeNull();
    }
  });

  it('leaves the source unchanged for copying and sharing', async () => {
    vi.spyOn(historyApi, 'getMarkdown').mockResolvedValue(markdown);
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', Object.assign(Object.create(navigator), { clipboard: { writeText } }));
    try {
      render(<ReportMarkdownPanel recordId={14} stockName="示例股" stockCode="000001.SZ" onRequestClose={vi.fn()} holdingPlan={buildHoldingPlan(report, snapshot)} />);
      expect(await screen.findByText('守住原报告支撑线')).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: '复制 Markdown 源码' }));
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(markdown));
    } finally { vi.unstubAllGlobals(); vi.restoreAllMocks(); }
  });

  it('falls back to original report on snapshot failure and ignores previous report responses after switching', async () => {
    let resolve!: (data: PortfolioSnapshotResponse) => void;
    const get = vi.spyOn(portfolioApi, 'getSnapshot').mockReturnValueOnce(new Promise(r => { resolve = r; })).mockRejectedValueOnce(new Error('unavailable'));
    function View({ item }: { item: AnalysisReport }) {
      return <ReportMarkdownBody content={markdown} holdingPlan={useReportHoldingPlan(item)} />;
    }
    try {
      const { rerender } = render(<View item={report} />);
      expect(get).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: '查看当前账本复核' }));
      rerender(<View item={{ ...report, meta: { ...report.meta, id: 15, stockCode: 'AAPL' } }} />);
      fireEvent.click(screen.getByRole('button', { name: '查看当前账本复核' }));
      await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
      resolve(snapshot);
      expect(await screen.findByText('持仓账本加载失败，当前展示原报告。')).toBeInTheDocument();
      expect(screen.getByText('空仓先建仓')).toBeInTheDocument();
      expect(screen.queryByText('个人账户甲')).not.toBeInTheDocument();
    } finally { vi.restoreAllMocks(); }
  });

  it('keeps the source report readable while loading and after a scoped account closes its position', async () => {
    let resolve!: (data: PortfolioSnapshotResponse) => void;
    const get = vi.spyOn(portfolioApi, 'getSnapshot').mockReturnValueOnce(new Promise(r => { resolve = r; }));
    function View() {
      const review = useReportHoldingPlan(report, { accountId: 1, costMethod: 'avg' });
      return <ReportMarkdownBody content={markdown} holdingPlan={review} />;
    }
    try {
      render(<View />);
      expect(get).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: '查看当前账本复核' }));
      expect(screen.getByText('正在读取所选账户的当前持仓。')).toBeInTheDocument();
      expect(get).toHaveBeenCalledWith({ accountId: 1, costMethod: 'avg', includeRealtime: false });
      resolve({ ...snapshot, accounts: [] });
      expect(await screen.findByText('所选账户的当前账本没有该标的持仓，当前展示原报告。')).toBeInTheDocument();
      expect(screen.queryByText('守住原报告支撑线')).not.toBeInTheDocument();
      expect(screen.getByText('空仓先建仓')).toBeInTheDocument();
    } finally { vi.restoreAllMocks(); }
  });
});
