import type { ReactNode } from 'react';
import { getReportText } from '../../utils/reportLanguage';
import type { ArchivedHoldingReview, HoldingPlan, HoldingReview, HoldingReviewStatus } from './holdingPlanData';
import './report-holding-plan.css';

const copy = {
  zh: {
    title: '当前账本复核', original: '原报告日期', strategy: '原报告的持仓者策略', missing: '原报告未提供持仓者策略。',
    ledger: '当前持仓账本', date: '账本估值日期', quantity: '持仓数量', cost: '每股成本', close: '估值价', quoteDate: '行情日期',
    value: '持仓市值（账户本币）', pnl: '浮动盈亏（账户本币）', return: '浮动盈亏率', stale: '滞后行情', staleFx: '汇率滞后',
    unavailable: '缺少行情，暂无法估值。', levels: '原报告风险点位', private: '本复核读取当前账本。复制和下载保留报告生成时的内容。',
  },
  en: {
    title: 'Current ledger review', original: 'Report date', strategy: 'Holder strategy from this report', missing: 'The original report has no holder-specific strategy.',
    ledger: 'Current portfolio holdings', date: 'Ledger valuation date', quantity: 'Quantity', cost: 'Cost per share', close: 'Valuation price', quoteDate: 'Quote date',
    value: 'Market value (account currency)', pnl: 'Unrealized P/L (account currency)', return: 'Unrealized return', stale: 'Stale quote', staleFx: 'Stale FX',
    unavailable: 'Price unavailable. Valuation is unavailable.', levels: 'Risk levels from this report',
    private: 'This review uses the current ledger. Copies and downloads contain the report as generated.',
  },
  ko: {
    title: '현재 보유 내역 검토', original: '보고서 날짜', strategy: '원본 보고서의 보유자 전략', missing: '원본 보고서에 보유자 전략이 없습니다.',
    ledger: '현재 계좌 보유 내역', date: '장부 평가일', quantity: '보유 수량', cost: '주당 원가', close: '평가 가격', quoteDate: '시세 날짜',
    value: '평가 금액 (계좌 통화)', pnl: '미실현 손익 (계좌 통화)', return: '미실현 수익률', stale: '지연 시세', staleFx: '지연 환율',
    unavailable: '시세가 없어 평가할 수 없습니다.', levels: '원본 보고서의 위험 관리 가격',
    private: '현재 장부를 기준으로 한 검토입니다. 복사 및 다운로드에는 생성 당시의 보고서가 담깁니다.',
  },
};

function LedgerMetric({ label, children, pnl }: { label: string; children: ReactNode; pnl?: number | null }) {
  const direction = pnl == null ? undefined : pnl > 0 ? 'up' : pnl < 0 ? 'down' : 'flat';
  return <div><dt>{label}</dt><dd data-direction={direction}>{children}</dd></div>;
}

export function ReportHoldingPlan({ plan }: { plan: HoldingPlan }) {
  const labels = copy[plan.language];
  const reportText = getReportText(plan.language);
  const number = new Intl.NumberFormat(plan.language, { maximumFractionDigits: 8 });
  const amount = new Intl.NumberFormat(plan.language, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const method = plan.costMethod === 'avg'
    ? { zh: '平均成本', en: 'Average cost', ko: '평균 원가' }[plan.language]
    : { zh: '先进先出', en: 'First in, first out', ko: '선입선출' }[plan.language];
  return (
    <section className="report-holding-plan" aria-label={labels.title}>
      <div className="report-holding-advice">
        <strong>{labels.strategy}</strong>
        {plan.reportDate && <small>{labels.original} <time dateTime={plan.reportDate}>{plan.reportDate}</time></small>}
        <p>{plan.advice || labels.missing}</p>
      </div>
      <div className="report-holding-ledger">
        <strong>{labels.ledger}</strong> <small>{method} ({plan.costMethod.toUpperCase()})</small>
        <ul>
          {plan.rows.map(({ accountId, accountName, asOf, baseCurrency, fxStale, position, stopScenario }, index) => {
            const priced = position.priceAvailable === true && position.priceSource !== 'missing' && Number.isFinite(position.lastPrice) && position.lastPrice > 0;
            const pnlCurrency = position.valuationCurrency || baseCurrency;
            const costGap = number.format(position.lastPrice - position.avgCost);
            return (
              <li key={`${accountId}-${position.market}-${position.symbol}-${position.currency}-${index}`}>
                <strong>{accountName} #{accountId}</strong>
                <small>{labels.date} <time dateTime={asOf}>{asOf || '—'}</time></small>
                <dl>
                  <LedgerMetric label={labels.quantity}>{number.format(position.quantity)}</LedgerMetric>
                  {Number.isFinite(position.avgCost) && position.currency && <LedgerMetric label={labels.cost}>{number.format(position.avgCost)} {position.currency}</LedgerMetric>}
                  {priced && <>
                    <LedgerMetric label={labels.close}>{number.format(position.lastPrice)} {position.currency}</LedgerMetric>
                    {Number.isFinite(position.marketValueBase) && pnlCurrency && <LedgerMetric label={labels.value}>
                      {amount.format(position.marketValueBase)} {pnlCurrency}
                    </LedgerMetric>}
                    {position.priceDate && <LedgerMetric label={labels.quoteDate}><time dateTime={position.priceDate}>{position.priceDate}</time>{position.priceStale && ` · ${labels.stale}`}</LedgerMetric>}
                    {!position.priceDate && position.priceStale && <LedgerMetric label={labels.quoteDate}>{labels.stale}</LedgerMetric>}
                    {Number.isFinite(position.unrealizedPnlBase) && pnlCurrency && (
                      <LedgerMetric label={labels.pnl} pnl={position.unrealizedPnlBase}>
                        {amount.format(position.unrealizedPnlBase)} {pnlCurrency}
                        {fxStale && pnlCurrency !== position.currency && ` · ${labels.staleFx}`}
                      </LedgerMetric>
                    )}
                    {position.unrealizedPnlPct != null && Number.isFinite(position.unrealizedPnlPct) && (
                      <LedgerMetric label={labels.return} pnl={position.unrealizedPnlPct}>{amount.format(position.unrealizedPnlPct)}%</LedgerMetric>
                    )}
                  </>}
                </dl>
                {!priced && <p>{labels.unavailable}</p>}
                {priced && Number.isFinite(position.avgCost) && position.avgCost > 0 && position.currency && <p className="report-holding-scenario">
                  {stopScenario ? {
                    zh: `若按原报告止损参考价 ${number.format(stopScenario.level)} ${position.currency}、以当前 ${number.format(position.quantity)} 股测算，较持仓成本的账面盈亏约 ${amount.format(stopScenario.pnl)} ${position.currency}（未计卖出费用）。`,
                    en: `At the report's stop level of ${number.format(stopScenario.level)} ${position.currency}, the current ${number.format(position.quantity)} shares would show an estimated P/L of ${amount.format(stopScenario.pnl)} ${position.currency} before exit fees.`,
                    ko: `원본 손절 기준 ${number.format(stopScenario.level)} ${position.currency} 및 현재 보유 ${number.format(position.quantity)}주 기준 예상 손익은 ${amount.format(stopScenario.pnl)} ${position.currency}입니다 (매도 비용 제외).`,
                  }[plan.language] : {
                    zh: `按当前 ${number.format(position.quantity)} 股的账本估值，估值价与每股成本的差额为 ${costGap} ${position.currency}（估值价减成本）。`,
                    en: `For the current ${number.format(position.quantity)} shares, the valuation price minus cost per share is ${costGap} ${position.currency}.`,
                    ko: `현재 ${number.format(position.quantity)}주의 평가 가격에서 주당 원가를 뺀 차이는 ${costGap} ${position.currency}입니다.`,
                  }[plan.language]}
                </p>}
              </li>
            );
          })}
        </ul>
      </div>
      {(plan.levels.stopLoss || plan.levels.takeProfit) && <div className="report-holding-levels">
        <strong>{labels.levels}</strong>
        <dl>
          {plan.levels.stopLoss && <><dt>{reportText.stopLoss}</dt><dd>{plan.levels.stopLoss}</dd></>}
          {plan.levels.takeProfit && <><dt>{reportText.takeProfit}</dt><dd>{plan.levels.takeProfit}</dd></>}
        </dl>
      </div>}
      <small className="report-holding-privacy">{labels.private}</small>
    </section>
  );
}

export function HoldingReviewNotice({ language, status }: HoldingReviewStatus) {
  const message = {
    closed: { zh: '所选账户的当前账本没有该标的持仓，当前展示原报告。', en: 'The selected account currently has no holdings in this security. Showing the original report.', ko: '선택한 계좌에 현재 보유 수량이 없어 원본 보고서를 표시합니다.' },
    unavailable: { zh: '持仓账本加载失败，当前展示原报告。', en: 'Portfolio holdings could not be loaded. Showing the original report.', ko: '보유 내역을 불러오지 못해 원본 보고서를 표시합니다.' },
    loading: { zh: '正在读取所选账户的当前持仓。', en: 'Loading current holdings for the selected account.', ko: '선택한 계좌의 현재 보유 내역을 불러오는 중입니다.' },
  }[status][language];
  return <p role="status" className="text-sm text-muted-text">{message}</p>;
}

export function CurrentHoldingReview({ review }: { review?: HoldingReview }) {
  if (!review || 'archived' in review) return null;
  if ('requestReview' in review) {
    const label = { zh: '查看当前账本复核', en: 'Review current holdings', ko: '현재 보유 내역 검토' }[review.language];
    return <button type="button" className="home-surface-button mt-3 rounded-lg px-3 py-1.5 text-sm" onClick={review.requestReview}>{label}</button>;
  }
  if ('status' in review) return <HoldingReviewNotice {...review} />;
  return <details open className="report-original-plan mt-3">
    <summary>{copy[review.language].title}</summary>
    <ReportHoldingPlan plan={review} />
  </details>;
}

const archiveLabels = {
  zh: { title: '生成时的持仓快照', risk: '风险控制', advice: '持仓者策略', total: '持仓总成本', captured: '快照时间', source: '行情来源', missing: '报告未提供估值。' },
  en: { title: 'Holdings at report generation', risk: 'Risk control', advice: 'Holder strategy', total: 'Total cost', captured: 'Snapshot time', source: 'Quote source', missing: 'Valuation unavailable at generation.' },
  ko: { title: '보고서 생성 시점의 보유 내역', risk: '위험 관리', advice: '보유자 전략', total: '총 취득 원가', captured: '스냅샷 시간', source: '시세 출처', missing: '생성 시점의 평가 정보가 없습니다.' },
};

export function ArchivedHoldingPlan({ archived, language }: ArchivedHoldingReview) {
  const labels = archiveLabels[language];
  const metrics = copy[language];
  const position = archived.snapshot;
  if (!position) return <p role="status">{labels.title} · {{ zh: '未提供', en: 'Unavailable', ko: '미제공' }[language]}</p>;
  const number = new Intl.NumberFormat(language, { maximumFractionDigits: 8 });
  const amount = new Intl.NumberFormat(language, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const monetary = (value?: number | null, currency?: string | null, precision = number) =>
    typeof value === 'number' && Number.isFinite(value) && currency ? `${precision.format(value)} ${currency}` : undefined;
  const priced = position.priceAvailable === true && position.priceSource !== 'missing';
  const values: Array<[label: string, value: string | null | undefined, pnl?: number | null]> = [
    [metrics.quantity, typeof position.quantity === 'number' ? number.format(position.quantity) : undefined],
    [metrics.cost, monetary(position.avgCost, position.currency)], [labels.total, monetary(position.totalCost, position.currency, amount)],
    [metrics.close, priced ? monetary(position.lastPrice, position.currency) : undefined],
    [metrics.value, priced ? monetary(position.marketValueBase, position.valuationCurrency, amount) : undefined],
    [metrics.pnl, priced ? monetary(position.unrealizedPnlBase, position.valuationCurrency, amount) : undefined, position.unrealizedPnlBase],
    [metrics.return, priced && typeof position.unrealizedPnlPct === 'number' ? `${amount.format(position.unrealizedPnlPct)}%` : undefined, position.unrealizedPnlPct],
    [metrics.quoteDate, position.priceDate ?? undefined], [labels.source, [position.priceSource, position.priceProvider].filter(Boolean).join(' · ')],
    [labels.captured, position.capturedAt], [metrics.date, position.asOf],
  ];
  return <section className="report-holding-plan" aria-label={labels.title}>
    <div className="report-holding-ledger">
      <strong>{labels.title}</strong>
      <ul><li>
        <strong>{[position.accountName, position.accountId == null ? null : `#${position.accountId}`, position.market?.toUpperCase(), position.symbol, position.costMethod?.toUpperCase()].filter(Boolean).join(' · ')}</strong>
        <dl>{values.map(([label, value, pnl]) => value && <LedgerMetric key={label} label={label} pnl={pnl}>{value}</LedgerMetric>)}</dl>
        {!priced && <small>{labels.missing}</small>}
        {position.priceStale && <small>{metrics.stale}</small>}
        {position.fxStale && <small>{metrics.staleFx}</small>}
      </li></ul>
    </div>
    <div className="report-holding-advice"><strong>{labels.advice}</strong><p>{archived.holderAdvice || metrics.missing}</p></div>
    {archived.riskControl && <div className="report-holding-advice"><strong>{labels.risk}</strong><p>{archived.riskControl}</p></div>}
  </section>;
}
