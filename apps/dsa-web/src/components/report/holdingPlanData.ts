import { useEffect, useState } from 'react';
import { portfolioApi } from '../../api/portfolio';
import type { AnalysisReport, ReportLanguage, ReportStrategy } from '../../types/analysis';
import type { ArchivedPortfolioPlan, PortfolioCostMethod, PortfolioPositionItem, PortfolioSnapshotResponse } from '../../types/portfolio';
import { formatDateInTimeZone } from '../../utils/format';
import { normalizeStockCode } from '../../utils/stockCode';
import { parseStrategyPriceLevel } from '../../utils/priceChart';

type Market = 'cn' | 'hk' | 'us' | 'jp' | 'kr' | 'tw';
const suffixMarkets: Record<string, Market> = { T: 'jp', KS: 'kr', KQ: 'kr', TW: 'tw', TWO: 'tw' };
interface HoldingScope { accountId: number; costMethod: PortfolioCostMethod }
const marketTimeZones: Record<Market, string> = {
  cn: 'Asia/Shanghai', hk: 'Asia/Hong_Kong', us: 'America/New_York', jp: 'Asia/Tokyo', kr: 'Asia/Seoul', tw: 'Asia/Taipei',
};
export function getReportHoldingScope(report: AnalysisReport | null | undefined, search: string): HoldingScope | undefined {
  const params = new URLSearchParams(search);
  if (!report?.meta.queryId || report.meta.queryId !== params.get('reportTask')) return;
  const raw = params.get('accountId') ?? '';
  const method = params.get('costMethod');
  if (!/^[1-9]\d*$/.test(raw) || !Number.isSafeInteger(Number(raw)) || (method !== 'fifo' && method !== 'avg')) return;
  return { accountId: Number(raw), costMethod: method };
}

function reportDateForMarket(createdAt: string, market: Market): string {
  if (/(?:Z|[+-]\d{2}:?\d{2})$/i.test(createdAt)) {
    const date = new Date(createdAt);
    return Number.isFinite(date.getTime()) ? formatDateInTimeZone(date, marketTimeZones[market]) : '';
  }
  // Historical records store a local wall time without a time zone. Keep the recorded date.
  return createdAt?.match(/^\d{4}-\d{2}-\d{2}(?=$|[T ])/)?.[0] ?? '';
}
interface StockIdentity { market: Market; code: string; exchange?: string }
interface HoldingRow {
  accountId: number;
  accountName: string;
  asOf: string;
  baseCurrency: string;
  fxStale: boolean;
  position: PortfolioPositionItem;
  stopScenario?: { level: number; pnl: number };
}
export interface HoldingPlan {
  rows: HoldingRow[];
  costMethod: PortfolioCostMethod;
  reportDate: string;
  language: ReportLanguage;
  advice?: string;
  levels: Pick<ReportStrategy, 'stopLoss' | 'takeProfit'>;
}
export interface HoldingReviewStatus { status: 'loading' | 'unavailable' | 'closed'; language: ReportLanguage }
export interface ArchivedHoldingReview { archived: ArchivedPortfolioPlan; language: ReportLanguage }
interface OptionalHoldingReview { requestReview: () => void; language: ReportLanguage }
export type HoldingReview = HoldingPlan | HoldingReviewStatus | ArchivedHoldingReview | OptionalHoldingReview | null;

function identify(symbol: string, hint?: string | null): StockIdentity | null {
  const raw = symbol.trim().toUpperCase();
  const marketHint = hint?.trim().toLowerCase();
  const normalized = normalizeStockCode(raw).toUpperCase();
  const cnExchange = raw.match(/^(SH|SZ|BJ)\.?\d{6}$/)?.[1] ?? raw.match(/^\d{6}\.(SS|SH|SZ|BJ)$/)?.[1];
  const foreign = /^(?:\d{4,5}\.T|\d{6}\.K[QS]|\d{4,6}\.TWO?)$/.test(raw) ? raw.split('.') : null;
  let market: Market | undefined;
  let code = raw;
  let exchange: string | undefined;
  if (cnExchange) {
    market = 'cn';
    code = normalized;
    exchange = cnExchange === 'SS' ? 'SH' : cnExchange;
  } else if (foreign) {
    [code, exchange] = foreign;
    market = suffixMarkets[exchange];
  } else if (/^HK\d{1,5}$|^\d{1,5}\.HK$/.test(raw) || (!marketHint && /^\d{5}$/.test(raw))) {
    market = 'hk';
    code = normalized.slice(2);
  } else if (/^\d+$/.test(raw)) {
    if (marketHint === 'hk' && raw.length <= 5) { market = 'hk'; code = raw.padStart(5, '0'); }
    else if (marketHint === 'jp' && /^\d{4,5}$/.test(raw)) market = 'jp';
    else if (marketHint === 'tw' && /^\d{4,6}$/.test(raw)) market = 'tw';
    else if (marketHint === 'kr' && raw.length === 6) market = 'kr';
    else if (raw.length === 6) market = 'cn';
  } else if (/^[A-Z]{1,5}(?:\.[A-Z]|-[A-Z]{1,2})?$/.test(raw)) {
    market = 'us';
    code = raw.replace(/-([A-Z])$/, '.$1');
  }
  if (!market || (marketHint && marketHint !== market)) return null;
  return { market, code, exchange };
}

export function getReportIdentity(report: AnalysisReport): StockIdentity | null {
  const { meta } = report;
  if (meta.reportType === 'market_review' || meta.assetType === 'index' || !meta.stockCode) return null;
  const subject = report.details?.analysisContextPackOverview?.subject;
  const phaseMarket = meta.marketPhaseSummary?.market;
  if (subject?.market && phaseMarket && subject.market.toLowerCase() !== phaseMarket.toLowerCase()) return null;
  const target = identify(meta.stockCode, phaseMarket || subject?.market);
  if (target && subject?.code) {
    const observed = identify(subject.code, phaseMarket || subject.market);
    if (!observed || observed.market !== target.market || observed.code !== target.code) return null;
    if (observed.exchange && target.exchange && observed.exchange !== target.exchange) return null;
  }
  return target;
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function holderAdvice(report: AnalysisReport): string | undefined {
  const raw = record(report.details?.rawResult);
  const dashboard = record(raw.dashboard ?? raw);
  const conclusion = record(dashboard.coreConclusion ?? dashboard.core_conclusion);
  const branches = record(conclusion.positionAdvice ?? conclusion.position_advice);
  const value = branches.hasPosition ?? branches.has_position;
  if (typeof value !== 'string') return undefined;
  const advice = value.trim();
  if (!advice || /^(?:[-—]|n\/?a|none|null|暂无|无|미제공|持仓者建议(?:[：:]\s*具体操作指引)?|advice for holders:\s*concrete action)$/i.test(advice)) return undefined;
  // Do not present a mislabeled flat-investor instruction as holder advice.
  if (/^(?:空仓(?:者|时|先|可|建议|等待)|无持仓|未持仓|(?:if (?:you (?:are |have )?)?)?(?:no position|not holding)|미보유|무포지션)/i.test(advice)) return undefined;
  const entry = /建仓|开仓|初始仓位|(?:open|initiate|start|establish) (?:an? |the )?(?:new |initial )?position|신규\s*(?:매수|진입)/i.test(advice);
  const holdingAction = /持有|维持|续持|减仓|控仓|加仓|清仓|卖出|\b(?:hold|trim|reduce|sell|exit|maintain)\b|비중\s*(?:유지|축소)|매도/i.test(advice);
  if (entry && !holdingAction) return undefined;
  return advice;
}

export function buildHoldingPlan(report: AnalysisReport, snapshot: PortfolioSnapshotResponse, scope?: HoldingScope): HoldingPlan | null {
  const target = getReportIdentity(report);
  if (!target) return null;
  const reportDate = reportDateForMarket(report.meta.createdAt, target.market);
  const levelText = report.strategy?.stopLoss?.trim() || '';
  // The chart parser can choose an endpoint of a range. A P/L projection requires a single quoted price.
  const level = /^\d+(?:\.\d+)?$/.test(levelText) ? parseStrategyPriceLevel(levelText) : null;
  const marketCurrency = { cn: 'CNY', hk: 'HKD', us: 'USD', kr: 'KRW', jp: 'JPY', tw: 'TWD' }[target.market];
  const rows: HoldingRow[] = [];
  for (const account of snapshot.accounts) {
    if (scope && account.accountId !== scope.accountId) continue;
    for (const position of account.positions) {
      if (!(Number.isFinite(position.quantity) && position.quantity > 0 && position.market && position.symbol)) continue;
      const item = identify(position.symbol, position.market);
      if (item?.market !== target.market || item.code !== target.code) continue;
      if (item.exchange && target.exchange && item.exchange !== target.exchange) continue;
      const sameObservation = account.asOf === reportDate && position.priceDate === reportDate
        && position.priceAvailable === true && position.priceStale === false
        && position.priceSource !== 'missing' && position.lastPrice > 0 && position.lastPrice === report.meta.currentPrice;
      const stopScenario = level !== null && level > 0 && sameObservation && position.currency === marketCurrency && position.avgCost > 0
        ? { level, pnl: (level - position.avgCost) * position.quantity } : undefined;
      rows.push({
        accountId: account.accountId, accountName: account.accountName, asOf: account.asOf,
        baseCurrency: account.baseCurrency, fxStale: account.fxStale, position, stopScenario,
      });
    }
  }
  if (rows.length === 0) return null;
  return {
    rows, costMethod: snapshot.costMethod || scope?.costMethod || 'fifo',
    reportDate, language: report.meta.reportLanguage ?? 'zh',
    advice: holderAdvice(report), levels: { stopLoss: report.strategy?.stopLoss, takeProfit: report.strategy?.takeProfit },
  };
}

export function useReportHoldingPlan(report?: AnalysisReport | null, scope?: HoldingScope): HoldingReview {
  const accountId = scope?.accountId;
  const costMethod = scope?.costMethod ?? 'fifo';
  const archived = report?.details?.rawResult?.portfolioPlan;
  const hasArchive = archived?.schemaVersion === 1;
  const [request, setRequest] = useState<{ report: AnalysisReport; accountId?: number; costMethod: PortfolioCostMethod } | null>(null);
  const requested = request?.report === report && request?.accountId === accountId && request?.costMethod === costMethod;
  const [result, setResult] = useState<{ report: AnalysisReport; accountId?: number; costMethod: PortfolioCostMethod; plan: HoldingReview } | null>(null);
  useEffect(() => {
    if (!report || hasArchive || !requested || !getReportIdentity(report)) return;
    let active = true;
    const language = report.meta.reportLanguage ?? 'zh';
    void portfolioApi.getSnapshot({ accountId, costMethod, includeRealtime: false }).then(snapshot => {
      const plan = buildHoldingPlan(report, snapshot, accountId ? { accountId, costMethod } : undefined);
      if (active) setResult({ report, accountId, costMethod, plan: plan || { status: 'closed', language } });
    }).catch(() => {
      if (active) setResult({ report, accountId, costMethod, plan: { status: 'unavailable', language } });
    });
    return () => { active = false; };
  }, [report, accountId, costMethod, hasArchive, requested]);
  if (!report) return null;
  const language = report.meta.reportLanguage ?? 'zh';
  if (hasArchive) return { archived, language };
  if (!getReportIdentity(report)) return null;
  if (!requested) return { requestReview: () => setRequest({ report, accountId, costMethod }), language };
  if (result && result.report === report && result.accountId === accountId && result.costMethod === costMethod) return result.plan;
  return { status: 'loading', language };
}
