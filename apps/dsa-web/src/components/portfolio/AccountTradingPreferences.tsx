import { useEffect, useRef, useState } from 'react';
import type { FormEvent, RefObject } from 'react';
import { portfolioApi } from '../../api/portfolio';
import { getParsedApiError } from '../../api/error';
import type { PortfolioAccountItem, PortfolioTradingPreferences } from '../../types/portfolio';

const labels = {
  zh: {
    title: '账户交易偏好', account: '偏好所属账户', choose: '选择账户',
    hint: '各项均可留空，保存后仅应用于所选账户。', focus: '关注重点', approach: '交易方法',
    riskNotes: '风险说明', holdingPeriod: '持仓周期', singlePositionLimitPct: '单只持仓上限（%）', stopLossPct: '止损比例（%）',
    save: '保存交易偏好', saving: '保存中…', saved: '交易偏好已保存', loading: '正在读取交易偏好…',
    retry: '重新读取', invalid: '请输入大于 0 且不超过 100 的百分比，或留空。', invalidAccount: '返回的偏好不属于所选账户，请重新读取。',
  },
  en: {
    title: 'Account trading preferences', account: 'Preferences account', choose: 'Choose an account',
    hint: 'All fields are optional. Saved preferences apply to the selected account.', focus: 'Trading focus', approach: 'Trading approach',
    riskNotes: 'Risk notes', holdingPeriod: 'Holding period', singlePositionLimitPct: 'Single-position limit (%)', stopLossPct: 'Stop loss (%)',
    save: 'Save trading preferences', saving: 'Saving…', saved: 'Trading preferences saved', loading: 'Loading trading preferences…',
    retry: 'Reload', invalid: 'Enter a percentage greater than 0 and up to 100, or leave the field blank.',
    invalidAccount: 'The returned preferences belong to another account. Reload the selected account.',
  },
};
type Language = keyof typeof labels;
type Text = typeof labels.zh;
type PendingWrites = RefObject<Map<number, Promise<PortfolioTradingPreferences>>>;
type Draft = ReturnType<typeof toDraft>;

function toDraft(profile: PortfolioTradingPreferences) {
  return {
    focus: profile.focus, approach: profile.approach, riskNotes: profile.riskNotes, holdingPeriod: profile.holdingPeriod ?? '',
    singlePositionLimitPct: profile.singlePositionLimitPct?.toString() ?? '', stopLossPct: profile.stopLossPct?.toString() ?? '',
  };
}

function PreferencesForm({ accountId, pending, text }: { accountId: number; pending: PendingWrites; text: Text }) {
  const [attempt, setAttempt] = useState(0);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const mounted = useRef(true);
  const [mismatch, setMismatch] = useState(false);
  useEffect(() => {
    mounted.current = true;
    let active = true;
    // Returning to an account while its PUT is running must read the committed result.
    const load = async () => {
      try {
        const write = pending.current.get(accountId);
        if (write) await write.catch(() => {});
        if (!active) return;
        const result = await portfolioApi.getTradingPreferences(accountId);
        if (!active) return;
        if (result.accountId !== accountId) { setMismatch(true); return; }
        setDraft(toDraft(result));
      } catch (cause) {
        if (active) setError(getParsedApiError(cause).message);
      }
    };
    void load();
    return () => { active = false; mounted.current = false; };
  }, [accountId, attempt, pending]);

  const update = (key: keyof Draft, value: string) => {
    setDraft(current => current ? { ...current, [key]: value } : null);
    setError(''); setSaved(false);
  };
  const save = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!draft || pending.current.has(accountId)) return;
    const pct = (raw: string) => raw.trim() ? Number(raw) : null;
    const singlePositionLimitPct = pct(draft.singlePositionLimitPct);
    const stopLossPct = pct(draft.stopLossPct);
    if (event.currentTarget.querySelector('input:invalid')
      || [singlePositionLimitPct, stopLossPct].some(n => n !== null && (!Number.isFinite(n) || n <= 0 || n > 100))) {
      setError(text.invalid);
      return;
    }
    setSaving(true); setError(''); setSaved(false);
    const write = portfolioApi.saveTradingPreferences(accountId, {
      focus: draft.focus.trim(), approach: draft.approach.trim(), riskNotes: draft.riskNotes.trim(),
      holdingPeriod: draft.holdingPeriod.trim() || null, singlePositionLimitPct, stopLossPct,
    });
    pending.current.set(accountId, write);
    try {
      const result = await write;
      if (!mounted.current) return;
      if (result.accountId !== accountId) throw new Error(text.invalidAccount);
      setDraft(toDraft(result)); setSaved(true);
    } catch (cause) {
      if (mounted.current) setError(getParsedApiError(cause).message);
    } finally {
      if (pending.current.get(accountId) === write) pending.current.delete(accountId);
      if (mounted.current) setSaving(false);
    }
  };

  if (!draft) return error || mismatch ? (
    <div className="flex flex-wrap items-center gap-2">
      <span role="alert" className="text-sm text-danger">{mismatch ? text.invalidAccount : error}</span>
      <button type="button" className="btn-secondary" onClick={() => { setError(''); setMismatch(false); setAttempt(n => n + 1); }}>{text.retry}</button>
    </div>
  ) : <p role="status" className="text-sm text-muted-text">{text.loading}</p>;

  return <form onSubmit={save} noValidate>
    <fieldset disabled={saving} className="grid grid-cols-1 gap-3 sm:grid-cols-2">
      {(['focus', 'holdingPeriod', 'approach', 'riskNotes'] as const).map(key =>
        <label key={key} className="grid gap-1 text-sm">{text[key]}
          {key === 'focus' || key === 'holdingPeriod'
            ? <input className="input-surface" value={draft[key]} maxLength={key === 'focus' ? 160 : 120} onChange={e => update(key, e.target.value)} />
            : <textarea className="input-surface" value={draft[key]} maxLength={1200} rows={3} onChange={e => update(key, e.target.value)} />}
        </label>)}
      {(['singlePositionLimitPct', 'stopLossPct'] as const).map(key =>
        <label key={key} className="grid gap-1 text-sm">{text[key]}
          <input className="input-surface" type="number" inputMode="decimal" step="any" max={100}
            value={draft[key]} onChange={e => update(key, e.target.value)} />
        </label>)}
      <div className="flex flex-wrap items-center gap-2 sm:col-span-2">
        <button className="btn-primary" type="submit">{saving ? text.saving : text.save}</button>
        {saved && <span role="status" className="text-sm">{text.saved}</span>}
        {error && <span role="alert" className="text-sm text-danger">{error}</span>}
      </div>
    </fieldset>
  </form>;
}

interface PickerProps {
  accounts: PortfolioAccountItem[];
  defaultAccount?: number;
  text: Text;
  pending: PendingWrites;
}

function AccountPicker({ accounts, defaultAccount, pending, text }: PickerProps) {
  const [selection, setSelection] = useState(defaultAccount ?? (accounts.length === 1 ? accounts[0].id : undefined));
  const account = accounts.find(item => item.id === selection);
  return <section id="portfolio-trading-preferences" aria-label={text.title} className="pt-preferences rounded-lg border border-subtle p-4">
    <h3 className="font-semibold">{text.title}</h3>
    <p className="text-sm text-muted-text">{text.hint}</p>
    <label className="grid gap-1 text-sm sm:max-w-80">{text.account}
      <select className="input-surface" value={account?.id ?? ''} onChange={e => setSelection(e.target.value ? Number(e.target.value) : undefined)}>
        <option value="">{text.choose}</option>
        {accounts.map(item => <option key={item.id} value={item.id}>{item.name} (#{item.id})</option>)}
      </select>
    </label>
    {account && <PreferencesForm key={account.id} accountId={account.id} pending={pending} text={text} />}
  </section>;
}

export function AccountTradingPreferences({ accounts, defaultAccount, open, language }: {
  accounts: PortfolioAccountItem[]; defaultAccount?: number; open: boolean; language: Language;
}) {
  const pending = useRef(new Map<number, Promise<PortfolioTradingPreferences>>());
  return open ? <AccountPicker key={defaultAccount ?? 'all'} accounts={accounts} defaultAccount={defaultAccount}
    pending={pending} text={labels[language]} /> : null;
}
