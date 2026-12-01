import { useEffect, useState } from 'react';
import { ChevronDown, ScanLine } from 'lucide-react';
import { portfolioApi } from '../../api/portfolio';
import type { BrokerHoldingSnapshot, PortfolioAccountItem } from '../../types/portfolio';
import { getPnlToneClass } from '../../utils/format';
import { formatMoney } from '../../utils/portfolioFormat';

const labels = {
  zh: {
    title: '券商快照', source: '券商截图记录，独立于成交账本。', dated: '截图日期', observed: '记录时间（北京时间）',
    stocks: '持仓明细', symbol: '证券', quantity: '数量', cost: '成本价', price: '截图现价', value: '市值',
    pnl: '浮动盈亏', cash: '现金', total: '总资产', empty: '这份快照未列持仓。', error: '券商快照暂不可用，可刷新数据重试。',
    allAccountsTotal: '全部账户快照合计',
  },
  en: {
    title: 'Broker snapshots', source: 'Figures from broker screenshots, recorded separately from the trade ledger.',
    dated: 'Screenshot date', observed: 'Recorded (Beijing time)', stocks: 'Holdings', symbol: 'Security',
    quantity: 'Quantity', cost: 'Unit cost', price: 'Snapshot price', value: 'Market value',
    pnl: 'Unrealized P&L', cash: 'Cash', total: 'Total assets', empty: 'No holdings listed in this snapshot.',
    error: 'Broker snapshots are unavailable. Refresh data to retry.',
    allAccountsTotal: 'All-account snapshot total',
  },
};

type Language = keyof typeof labels;
type Balances = Pick<BrokerHoldingSnapshot, 'cash' | 'marketValue' | 'totalEquity'>;

function number(value: number | null, digits: number, maximumDigits = digits): string {
  return value != null && Number.isFinite(value)
    ? value.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: maximumDigits })
    : '—';
}

function BalanceFigures({ balances, currency, language }: { balances: Balances; currency: string; language: Language }) {
  const t = labels[language];
  return <span className="pt-account-figures">
    {([['cash', t.cash], ['marketValue', t.value], ['totalEquity', t.total]] as const).map(([field, label]) =>
      <span key={field}>{label}<b>{balances[field] != null && Number.isFinite(balances[field])
        ? formatMoney(balances[field], currency, language) : '—'}</b></span>)}
  </span>;
}

function allAccountBalances(snapshots: BrokerHoldingSnapshot[], accountCount: number): Balances | null {
  if (accountCount < 2 || snapshots.length !== accountCount || new Set(snapshots.map(s => s.accountId)).size !== accountCount) {
    return null;
  }
  const { currency, asOf } = snapshots[0];
  if (!currency || !asOf || snapshots.some(item => item.currency !== currency || item.asOf !== asOf)) return null;
  function sum(field: keyof Balances) {
    const values = snapshots.map(item => item[field]);
    return values.every((v): v is number => v != null && Number.isFinite(v))
      ? values.reduce((total, value) => total + value, 0) : null;
  }
  return { cash: sum('cash'), marketValue: sum('marketValue'), totalEquity: sum('totalEquity') };
}

function SnapshotCard({ snapshot, language }: { snapshot: BrokerHoldingSnapshot; language: Language }) {
  const [expanded, setExpanded] = useState(true);
  const t = labels[language];
  const observed = new Date(snapshot.observedAt);
  const holdingsId = `broker-holdings-${snapshot.accountId}`;
  return <article className="pt-account-card">
    <h3 className="pt-account-heading">
      <button type="button" className="pt-account-toggle" onClick={() => setExpanded(!expanded)}
        aria-expanded={expanded} aria-controls={holdingsId}>
        <span className="pt-account-identity">
          <ChevronDown aria-hidden="true" className="pt-account-chevron" />
          <span className="pt-account-name">{snapshot.accountName}</span>
          <span className="pt-account-count">{t.dated} <time dateTime={snapshot.asOf}>{snapshot.asOf}</time></span>
        </span>
        <BalanceFigures balances={snapshot} currency={snapshot.currency} language={language} />
      </button>
    </h3>
    <div id={holdingsId} hidden={!expanded}>
      <div className="pt-broker-caption">
        <span>{t.stocks} · {snapshot.currency}</span>
        {Number.isFinite(observed.getTime()) && <span>{t.observed} <time dateTime={snapshot.observedAt}>{
          observed.toLocaleString(language === 'en' ? 'en-GB' : 'zh-CN', {
            timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
          })}</time></span>}
      </div>
      {snapshot.holdings.length === 0 ? <p className="pt-empty-account">{t.empty}</p> : (
        <div className="pt-table-scroll" tabIndex={0} role="group" aria-label={`${snapshot.accountName} · ${t.stocks}`}>
          <table className="pt-position-table" aria-label={`${snapshot.accountName} · ${t.stocks} (${snapshot.currency})`}>
            <thead><tr>{[t.symbol, t.quantity, t.cost, t.price, t.value, t.pnl].map((label, i) =>
              <th scope="col" className={i === 0 ? 'pt-security' : undefined} key={label}>{label}</th>)}</tr></thead>
            <tbody>{snapshot.holdings.map(row => <tr key={row.symbol}>
              <td className="pt-security"><span className="pt-security-line">
                <span className="pt-security-name">{row.name || row.symbol}</span>
                {row.name && <span className="pt-stock-meta">{row.symbol}</span>}
              </span></td>
              <td>{number(row.quantity, 0, 6)}</td>
              <td>{number(row.unitCost, 2, 8)}</td>
              <td>{number(row.price, 2, 8)}</td>
              <td>{number(row.marketValue, 2)}</td>
              <td className={getPnlToneClass(row.unrealizedPnl)}>{number(row.unrealizedPnl, 2)}</td>
            </tr>)}</tbody>
          </table>
        </div>)}
    </div>
  </article>;
}

export function BrokerHoldingSnapshots({ accountId, accounts, refreshKey, language }: {
  accountId?: number; accounts: PortfolioAccountItem[]; refreshKey: number; language: Language;
}) {
  const [items, setItems] = useState<BrokerHoldingSnapshot[]>([]);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const result = await portfolioApi.getBrokerHoldingSnapshots(accountId);
        if (active) { setItems(result.snapshots); setFailed(false); }
      } catch {
        if (active) { setItems([]); setFailed(true); }
      }
    };
    void load();
    return () => { active = false; };
  }, [accountId, refreshKey]);

  const t = labels[language];
  if (failed) return <p role="status" className="text-xs text-secondary-text">{t.error}</p>;
  const scoped = items.filter(item => (accountId === undefined || item.accountId === accountId)
    && accounts.some(account => account.id === item.accountId));
  if (!scoped.length) return null;
  const total = accountId === undefined ? allAccountBalances(scoped, accounts.length) : null;
  return <section aria-labelledby="portfolio-broker-snapshots-title">
    <div className="pt-table-heading pt-broker-heading">
      <div><ScanLine aria-hidden="true" /><h2 id="portfolio-broker-snapshots-title">{t.title}</h2></div>
      <p>{t.source}</p>
    </div>
    {total && <div className="pt-broker-total" role="group" aria-label={t.allAccountsTotal}>
      <span><strong>{t.allAccountsTotal}</strong> <time dateTime={scoped[0].asOf}>{scoped[0].asOf}</time></span>
      <BalanceFigures balances={total} currency={scoped[0].currency} language={language} />
    </div>}
    <div className="pt-account-groups">{scoped.map(item =>
      <SnapshotCard key={item.accountId} snapshot={item} language={language} />)}</div>
  </section>;
}
