import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { ArrowUpRight, CheckCircle2, Clock3, FileText, LoaderCircle, RefreshCw, TriangleAlert, Workflow, X } from 'lucide-react';
import { analysisApi, DuplicateTaskError } from '../../api/analysis';
import { portfolioApi } from '../../api/portfolio';
import { getParsedApiError } from '../../api/error';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import type { TaskStatus } from '../../types/analysis';
import type { PortfolioCostMethod } from '../../types/portfolio';
import { getRequestedPhaseLabel } from '../../utils/marketPhase';
import { RunFlowPanel } from '../run-flow';

const labels = {
  zh: { analyze: '分析', retry: '重新分析', submitting: '提交中', active: '分析中', pending: '已排队',
    processing: '正在分析', completed: '报告已就绪', failed: '分析失败', cancelled: '已取消',
    cancel_requested: '正在取消', reading: '读取任务状态', submitError: '提交失败', readError: '暂时无法读取任务状态',
    retryStatus: '重试查询', expired: '任务已过期', reused: '跟踪该证券的已有任务', report: '查看报告', flow: '运行详情', progress: '任务进度' },
  en: { analyze: 'Analyze', retry: 'Analyze again', submitting: 'Submitting', active: 'In progress', pending: 'Queued',
    processing: 'Analyzing', completed: 'Report ready', failed: 'Analysis failed', cancelled: 'Cancelled',
    cancel_requested: 'Cancelling', reading: 'Checking task status', submitError: 'Submission failed', readError: 'Task status unavailable',
    retryStatus: 'Retry status', expired: 'Task expired', reused: 'Following an existing task for this security', report: 'View report', flow: 'Run details', progress: 'Task progress' },
};

function terminal(status?: TaskStatus['status']) {
  return status === 'completed' || status === 'failed' || status === 'cancelled';
}

interface PositionAnalysisRowsProps {
  symbol: string;
  accountId: number;
  market: string;
  costMethod: PortfolioCostMethod;
  children: ReactNode;
}

interface TrackedPositionTask {
  id: string;
  reused: boolean;
  scope?: { accountId: number; costMethod: PortfolioCostMethod };
}

export function PositionAnalysisRows({ symbol, accountId, market, costMethod, children }: PositionAnalysisRowsProps) {
  const { language, t } = useUiLanguage();
  const text = labels[language];
  const storageKey = `dsa.portfolio.task.${accountId}.${market}.${symbol}`;
  const [tracking, setTracking] = useState<TrackedPositionTask | null>(() => {
    try {
      const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
      if (typeof saved?.id !== 'string') return null;
      const scope = saved.scope;
      return { id: saved.id, reused: saved.reused === true,
        scope: !saved.reused && scope?.accountId === accountId && ['fifo', 'avg'].includes(scope.costMethod) ? scope : undefined };
    } catch { return null; }
  });
  const taskId = tracking?.id || '';
  const [task, setTask] = useState<TaskStatus | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const submitLock = useRef(false);
  const [submitError, setSubmitError] = useState('');
  const [statusError, setStatusError] = useState<'' | 'unavailable' | 'expired'>('');
  const [revision, setRevision] = useState(0);
  const [showFlow, setShowFlow] = useState(false);
  const flowTriggerRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const dialogTitleId = useId();

  useEffect(() => {
    if (showFlow && dialogRef.current && !dialogRef.current.open) dialogRef.current.showModal();
  }, [showFlow]);

  useEffect(() => {
    if (!taskId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      try {
        const next = await analysisApi.getStatus(taskId);
        if (cancelled) return;
        if (next.taskId !== taskId) { setStatusError('unavailable'); return; }
        setTask(previous => ({ ...next, analysisPhase: next.analysisPhase ?? previous?.analysisPhase }));
        setStatusError('');
        if (!terminal(next.status)) timer = setTimeout(() => void read(), 3500);
      } catch (error) {
        if (!cancelled) setStatusError(getParsedApiError(error).status === 404 ? 'expired' : 'unavailable');
      }
    };
    void read();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [taskId, revision]);

  const busy = Boolean(taskId && !terminal(task?.status) && statusError !== 'expired');
  const submit = async () => {
    if (submitLock.current || busy) return;
    submitLock.current = true;
    setSubmitting(true);
    setSubmitError('');
    try {
      let accepted: Pick<TaskStatus, 'taskId' | 'analysisPhase'> & { status?: TaskStatus['status'] };
      let reused = false;
      try {
        accepted = await portfolioApi.analyzePosition(symbol, { accountId, costMethod, market, analysisPhase: 'auto', force: false });
      } catch (error) {
        if (!(error instanceof DuplicateTaskError) || !error.existingTaskId) throw error;
        accepted = { taskId: error.existingTaskId };
        reused = true;
      }
      setTask(accepted.status ? { taskId: accepted.taskId, status: accepted.status, analysisPhase: accepted.analysisPhase } : null);
      setStatusError('');
      const next = { id: accepted.taskId, reused, scope: reused ? undefined : { accountId, costMethod } };
      try { sessionStorage.setItem(storageKey, JSON.stringify(next)); } catch { /* Tracking still works in memory. */ }
      setTracking(next);
      setRevision(value => value + 1);
    } catch (error) {
      setSubmitError(getParsedApiError(error, language).message);
    } finally {
      submitLock.current = false;
      setSubmitting(false);
    }
  };

  const status = task?.status;
  const reportParams = new URLSearchParams({ reportTask: taskId });
  if (tracking?.scope) {
    reportParams.set('accountId', String(tracking.scope.accountId));
    reportParams.set('costMethod', tracking.scope.costMethod);
  }
  const statusLabel = statusError === 'expired' ? text.expired : statusError ? text.readError : status ? text[status] : text.reading;
  const phase = task?.analysisPhase ? getRequestedPhaseLabel(task.analysisPhase, language) : null;
  const progress = !statusError && status === 'processing' && typeof task?.progress === 'number'
    && Number.isFinite(task.progress) && task.progress >= 0 && task.progress <= 100 ? task.progress : null;
  const Icon = statusError || status === 'failed' ? TriangleAlert : status === 'completed' ? CheckCircle2 : status === 'processing' ? LoaderCircle : Clock3;

  return <>
    <tr>
      {children}
      <td><button className="btn-secondary pt-analyze" type="button" disabled={submitting || busy} onClick={() => void submit()}>
        {submitting ? text.submitting : busy ? text.active : taskId || submitError ? text.retry : text.analyze}
      </button></td>
    </tr>
    {(taskId || submitError) && <tr className="pt-task-row"><td colSpan={8}>
      <div className="pt-task-card" role="group" aria-label={language === 'en' ? `${symbol} analysis task` : `${symbol} 分析任务`}>
        {taskId && <>
          <div className="pt-task-state" role="status"><Icon aria-hidden="true" /><strong>{statusLabel}</strong><span>{symbol}</span></div>
          {tracking?.reused && <span className="pt-task-phase">{text.reused}</span>}
          {phase && !statusError && <span className="pt-task-phase">{phase}</span>}
          {progress !== null && <div className="pt-task-progress"><progress aria-label={text.progress} value={progress} max={100} /><span>{progress}%</span></div>}
          {status === 'failed' && task?.error && <span className="pt-task-error">{task.error}</span>}
          <div className="pt-task-actions">
            {statusError === 'unavailable' && <button type="button" onClick={() => { setStatusError(''); setRevision(value => value + 1); }}><RefreshCw aria-hidden="true" />{text.retryStatus}</button>}
            {statusError !== 'expired' && <button ref={flowTriggerRef} type="button" aria-haspopup="dialog" onClick={() => setShowFlow(true)}><Workflow aria-hidden="true" />{text.flow}</button>}
            {status === 'completed' && <a href={`/?${reportParams}`}><FileText aria-hidden="true" />{text.report}<ArrowUpRight aria-hidden="true" /></a>}
          </div>
        </>}
        {submitError && <span role="alert" className="pt-task-error">{text.submitError} · {submitError}</span>}
      </div>
      {showFlow && <dialog className="pt-flow-dialog" ref={dialogRef} aria-labelledby={dialogTitleId}
        onClose={() => { setShowFlow(false); flowTriggerRef.current?.focus(); }}>
        <header><h2 id={dialogTitleId}><Workflow aria-hidden="true" />{symbol} · {text.flow}</h2>
          <button type="button" aria-label={t('common.close')} onClick={() => dialogRef.current?.close()}><X aria-hidden="true" /></button>
        </header>
        <div className="pt-flow-content"><RunFlowPanel source={{ type: 'task', taskId }} /></div>
        <footer><span role="status">{statusLabel}</span>
          {status === 'completed' && <a href={`/?${reportParams}`}>{text.report}<ArrowUpRight aria-hidden="true" /></a>}
          <button type="button" onClick={() => dialogRef.current?.close()}>{language === 'en' ? 'Back to positions' : '返回持仓'}</button>
        </footer>
      </dialog>}
    </td></tr>}
  </>;
}
