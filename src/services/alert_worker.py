# -*- coding: utf-8 -*-
"""Background worker for persisted and legacy alert rules."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from src.agent.events import (
    EventMonitor,
    PriceAlert,
    PriceChangeAlert,
    VolumeAlert,
    parse_event_alert_rules,
    validate_event_alert_rule,
)
from data_provider.base import normalize_stock_code
from data_provider.us_index_mapping import is_us_index_code
from src.analysis_context_pack_overview import (
    ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY,
    extract_analysis_context_pack_overview,
)
from src.core.trading_calendar import build_market_phase_context, get_market_for_stock, get_market_now
from src.market_phase_summary import (
    format_public_phase_pack_excerpt,
    render_market_phase_summary,
)
from src.services.alert_service import AlertService
from src.services.decision_signal_service import DecisionSignalService
from src.services.decision_signal_summary import (
    format_decision_signal_excerpt,
    summarize_decision_signal,
)
from src.services.history_service import HistoryService
from src.services.market_light_service import normalize_market_alert_region

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from src.notification import ChannelAttemptResult, NotificationDispatchResult

ALERT_WORKER_FINGERPRINT_TTL_SECONDS = 24 * 60 * 60
DEFAULT_DB_ALERT_COOLDOWN_SECONDS = 24 * 60 * 60
ALERT_WORKER_RULE_LIMIT = 1000
WRITABLE_TRIGGER_STATUSES = frozenset({"triggered", "skipped", "degraded", "failed"})
PRICE_ACTION_WORDS = re.compile(r"持有|减仓|清仓|加仓|离场|止盈|止损|再减|(?<!净)(?:卖出|买入)")
PRICE_ACTION_CLAUSE = re.compile(
    r"若[^。；;\n]{1,100}[，,]\s*则\s*(?P<action>继续持有|减仓(?:\s*[1-9]\d*\s*股)?)[。]?$"
)
PRICE_ACTION_PREDICATE = re.compile(
    r"若价格\s*(达到或高于|达到或低于|高于|低于|≥|≤|>|<)\s*(\d+(?:\.\d+)?)\s*(?:元)?[，,]\s*则\s*"
    r"(继续持有|减仓)(?:\s*([1-9]\d*)\s*股)?[。]?"
)
PRICE_COMPARATORS = {"达到或高于": "≥", "达到或低于": "≤", "高于": ">", "低于": "<"}


@dataclass
class RuntimeAlertRule:
    key: str
    rule: Any
    source: str
    severity: Optional[str] = None
    cooldown_policy: Optional[Dict[str, Any]] = None
    effective_target: Optional[str] = None
    display_target: Optional[str] = None


@dataclass
class DBCooldownDecision:
    suppressed: bool = False
    fallback_key: Optional[str] = None
    fallback_ttl_seconds: Optional[int] = None


@dataclass
class TriggerWriteResult:
    trigger_id: Optional[int] = None
    created: bool = False


class AlertWorker:
    """Evaluate alert-center rules for schedule-mode background polling."""

    def __init__(
        self,
        *,
        config_provider: Optional[Callable[[], Any]] = None,
        service: Optional[AlertService] = None,
        decision_signal_service: Optional[DecisionSignalService] = None,
        notifier: Optional[Any] = None,
        now_provider: Optional[Callable[[], float]] = None,
        fingerprint_ttl_seconds: int = ALERT_WORKER_FINGERPRINT_TTL_SECONDS,
    ) -> None:
        self.config_provider = config_provider or self._default_config_provider
        self.service = service or AlertService()
        self.decision_signal_service = decision_signal_service or DecisionSignalService()
        self.notifier = notifier
        self.now_provider = now_provider or time.time
        self.fingerprint_ttl_seconds = max(1, int(fingerprint_ttl_seconds))
        self._trigger_fingerprints: Dict[str, float] = {}
        self._trigger_fingerprint_ttls: Dict[str, int] = {}
        self._analysis_visibility_cache: Dict[str, Optional[Dict[str, Any]]] = {}

    @staticmethod
    def _default_config_provider():
        from src.config import get_config

        return get_config()

    def run_once(self) -> Dict[str, int]:
        """Run one alert worker cycle.

        This method is intentionally exception-contained so scheduler background
        threads keep running even when one config or rule is bad.
        """
        stats = {
            "loaded": 0,
            "evaluated": 0,
            "recorded": 0,
            "triggered": 0,
            "notified": 0,
            "skipped": 0,
            "degraded": 0,
            "failed": 0,
            "notification_attempts": 0,
            "cooldown_suppressed": 0,
        }

        try:
            config = self.config_provider()
        except Exception as exc:
            logger.warning("[AlertWorker] Failed to load runtime config: %s", exc)
            return stats

        if not getattr(config, "agent_event_monitor_enabled", False):
            logger.debug("[AlertWorker] Event monitor disabled; skipping")
            return stats

        self._prune_fingerprints()
        runtime_rules = self._load_runtime_rules(config)
        stats["loaded"] = len(runtime_rules)
        if not runtime_rules:
            logger.info("[AlertWorker] No active alert rules loaded")
            return stats

        monitor = EventMonitor()
        daily_cache: Dict[Any, Any] = {}
        self._analysis_visibility_cache = {}
        for runtime_rule in runtime_rules:
            stats["evaluated"] += 1
            try:
                result = asyncio.run(self.service._evaluate_rule(runtime_rule.rule, monitor, daily_cache=daily_cache))
            except Exception as exc:
                result = {
                    "rule_id": self.service._runtime_rule_id(runtime_rule.rule),
                    "record_status": "failed",
                    "triggered": False,
                    "observed_value": None,
                    "threshold": self.service._threshold_for_rule(runtime_rule.rule),
                    "data_source": self.service._data_source_for_rule(runtime_rule.rule),
                    "data_timestamp": None,
                    "reason": self.service._sanitize_text(str(exc) or "Alert evaluation failed"),
                    "message": self.service._sanitize_text(str(exc) or "Alert evaluation failed"),
                }

            record_status = result.get("record_status")
            if record_status == "triggered":
                self._attach_decision_signal_summary_safely(runtime_rule, result)
            if record_status in WRITABLE_TRIGGER_STATUSES:
                trigger_write = self._record_trigger_safely(runtime_rule, result, record_status)
                trigger_id = trigger_write.trigger_id
                if trigger_write.created:
                    stats["recorded"] += 1
                if record_status in stats and record_status != "triggered":
                    stats[record_status] += 1
            else:
                trigger_id = None

            if record_status == "triggered":
                stats["triggered"] += 1
                if runtime_rule.source == "db":
                    cooldown_decision = self._check_db_cooldown(runtime_rule, trigger_id)
                    if cooldown_decision.suppressed:
                        stats["cooldown_suppressed"] += 1
                        stats["notification_attempts"] += 1
                        continue
                    dispatch = self._send_notification_safely(runtime_rule, result)
                    stats["notification_attempts"] += self._record_notification_attempts_safely(trigger_id, dispatch)
                    if self._dispatch_has_real_channel_success(dispatch):
                        self._upsert_db_cooldown_safely(runtime_rule, result)
                        if cooldown_decision.fallback_key:
                            self._mark_notified(
                                cooldown_decision.fallback_key,
                                ttl_seconds=cooldown_decision.fallback_ttl_seconds,
                            )
                        stats["notified"] += 1
                elif self._should_notify(runtime_rule.key):
                    dispatch = self._send_notification_safely(runtime_rule, result)
                    stats["notification_attempts"] += self._record_notification_attempts_safely(trigger_id, dispatch)
                    if bool(dispatch.success):
                        self._mark_notified(runtime_rule.key)
                        stats["notified"] += 1

        return stats

    def get_rule_sources(self, config: Any) -> Dict[str, int]:
        """Reuse polling dedup with request-local expansion caching and read-only holdings."""
        configured = len(self._load_legacy_rules(config))
        effective = sum(
            rule.source == "legacy_env" for rule in self._load_runtime_rules(config, read_only=True)
        ) if configured else 0
        return {"legacy_configured": configured, "legacy_effective": effective}

    def _load_runtime_rules(self, config: Any, *, read_only: bool = False) -> List[RuntimeAlertRule]:
        runtime_rules: List[RuntimeAlertRule] = []
        seen_keys = set()
        # Source summaries share expansions only during this load. Polling and
        # dry runs retain their existing quote and portfolio snapshot behavior.
        target_expansion_cache = {} if read_only else None

        for row in self.service.repo.list_enabled_rules(limit=ALERT_WORKER_RULE_LIMIT):
            try:
                cooldown_policy = self.service._load_json(row.cooldown_policy, default=None)
                for payload in self.service.build_runtime_payloads(
                    row, config=config, include_overflow_payload=False, read_only=read_only,
                    target_expansion_cache=target_expansion_cache,
                ):
                    if len(runtime_rules) >= ALERT_WORKER_RULE_LIMIT:
                        logger.warning(
                            "[AlertWorker] Runtime rule limit reached at %s; skipping remaining expanded rules",
                            ALERT_WORKER_RULE_LIMIT,
                        )
                        break
                    runtime_rules.append(
                        RuntimeAlertRule(
                            key=payload.key,
                            rule=payload.rule,
                            source="db",
                            severity=row.severity,
                            cooldown_policy=cooldown_policy,
                            effective_target=payload.effective_target,
                            display_target=payload.display_target,
                        )
                    )
                    seen_keys.add(payload.key)
                if len(runtime_rules) >= ALERT_WORKER_RULE_LIMIT:
                    break
            except Exception as exc:
                logger.warning("[AlertWorker] Skip invalid persisted alert rule %s: %s", getattr(row, "id", "?"), exc)

        for key, rule in self._load_legacy_rules(config):
            if key in seen_keys:
                logger.info("[AlertWorker] Skip duplicate legacy alert rule: %s", key)
                continue
            runtime_rules.append(RuntimeAlertRule(key=key, rule=rule, source="legacy_env"))
            seen_keys.add(key)

        return runtime_rules

    def _load_legacy_rules(self, config: Any) -> List[Tuple[str, Any]]:
        raw_rules = getattr(config, "agent_event_alert_rules_json", "")
        try:
            parsed_rules = parse_event_alert_rules(raw_rules)
        except Exception as exc:
            logger.warning("[AlertWorker] Failed to parse legacy alert rules: %s", exc)
            return []

        legacy_rules: List[Tuple[str, Any]] = []
        for index, entry in enumerate(parsed_rules, start=1):
            try:
                validate_event_alert_rule(entry)
                stock_code = str(entry.get("stock_code") or "").strip()
                alert_type = str(entry.get("alert_type") or "").strip().lower()
                parameters = self.service._normalize_parameters(alert_type, entry)
                key = self._semantic_key("single_symbol", stock_code, alert_type, parameters)
                metadata = {"source": "legacy_env", "legacy_rule_index": index}
                if alert_type == "price_cross":
                    rule = PriceAlert(
                        stock_code=stock_code,
                        direction=str(parameters["direction"]),
                        price=float(parameters["price"]),
                        metadata=metadata,
                    )
                elif alert_type == "price_change_percent":
                    rule = PriceChangeAlert(
                        stock_code=stock_code,
                        direction=str(parameters["direction"]),
                        change_pct=float(parameters["change_pct"]),
                        metadata=metadata,
                    )
                elif alert_type == "volume_spike":
                    rule = VolumeAlert(
                        stock_code=stock_code,
                        multiplier=float(parameters["multiplier"]),
                        metadata=metadata,
                    )
                else:
                    raise ValueError(f"unsupported alert_type: {alert_type}")
                legacy_rules.append((key, rule))
            except Exception as exc:
                logger.warning("[AlertWorker] Skip invalid legacy alert rule #%d: %s", index, exc)
        return legacy_rules

    @staticmethod
    def _semantic_key(target_scope: str, target: str, alert_type: str, parameters: Dict[str, Any]) -> str:
        canonical_params = json.dumps(parameters or {}, ensure_ascii=False, sort_keys=True)
        return f"{target_scope}:{target}:{alert_type}:{canonical_params}"

    def _record_trigger(self, runtime_rule: RuntimeAlertRule, result: Dict[str, Any], status: str) -> TriggerWriteResult:
        try:
            rule_id = int(result.get("rule_id") or 0) or None
        except (TypeError, ValueError):
            rule_id = None

        fields = {
            "rule_id": rule_id,
            "target": self._effective_target(runtime_rule),
            "observed_value": self._optional_float(result.get("observed_value")),
            "threshold": self._optional_float(result.get("threshold")),
            "reason": result.get("reason") or result.get("message"),
            "data_source": result.get("data_source"),
            "data_timestamp": result.get("data_timestamp"),
            "status": status,
            "diagnostics": self._diagnostics_for_status(status, result, runtime_rule),
        }
        if self._should_deduplicate_trigger(runtime_rule, fields):
            row, created = self.service.repo.create_trigger_if_absent(fields)
        else:
            row = self.service.repo.create_trigger(fields)
            created = True
        trigger_id = int(row.id) if row and row.id is not None else None
        return TriggerWriteResult(trigger_id=trigger_id, created=created)

    def _record_trigger_safely(
        self,
        runtime_rule: RuntimeAlertRule,
        result: Dict[str, Any],
        status: str,
    ) -> TriggerWriteResult:
        try:
            return self._record_trigger(runtime_rule, result, status)
        except Exception as exc:
            logger.warning(
                "[AlertWorker] Failed to record alert trigger for %s: %s",
                self._display_target(runtime_rule),
                self.service._sanitize_text(str(exc) or "trigger write failed"),
            )
            return TriggerWriteResult()

    @staticmethod
    def _should_deduplicate_trigger(runtime_rule: RuntimeAlertRule, fields: Dict[str, Any]) -> bool:
        return (
            runtime_rule.source == "db"
            and fields.get("status") == "triggered"
            and fields.get("rule_id") is not None
            and fields.get("data_timestamp") is not None
        )

    @staticmethod
    def _optional_float(value: Any) -> Optional[float]:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    def _diagnostics_for_status(
        self,
        status: str,
        result: Dict[str, Any],
        runtime_rule: RuntimeAlertRule,
    ) -> Optional[str]:
        if status == "triggered":
            payload = self._diagnostics_payload(result.get("diagnostics"))
            payload["analysis_visibility"] = self._build_analysis_visibility(runtime_rule, result)
            return json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return result.get("message") or result.get("reason")

    @staticmethod
    def _diagnostics_payload(value: Any) -> Dict[str, Any]:
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, str) and value.strip():
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError, json.JSONDecodeError):
                return {"legacy_diagnostics": value}
            return dict(parsed) if isinstance(parsed, dict) else {"legacy_diagnostics": value}
        return {}

    def _attach_decision_signal_summary_safely(
        self,
        runtime_rule: RuntimeAlertRule,
        result: Dict[str, Any],
    ) -> None:
        try:
            summary = self._resolve_decision_signal_summary(runtime_rule, result)
            if not summary:
                return
            payload = self._diagnostics_payload(result.get("diagnostics"))
            payload["decision_signal_summary"] = summary
            result["diagnostics"] = payload
        except Exception as exc:
            logger.debug(
                "[AlertWorker] decision signal summary unavailable for %s: %s",
                self._display_target(runtime_rule),
                self.service._sanitize_text(str(exc) or "decision signal summary failed"),
            )

    def _resolve_decision_signal_summary(
        self,
        runtime_rule: RuntimeAlertRule,
        result: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        identity = self._symbol_identity_for_decision_signal(runtime_rule)
        if identity is None:
            return None
        stock_code, market = identity
        latest = self.decision_signal_service.get_latest_active(
            stock_code=stock_code,
            market=market,
            limit=1,
        )
        items = latest.get("items") if isinstance(latest, dict) else None
        if items:
            return summarize_decision_signal(items[0])

        created = self.decision_signal_service.create_signal(
            self._alert_decision_signal_payload(
                runtime_rule,
                result,
                stock_code=stock_code,
                market=market,
            )
        )
        item = created.get("item") if isinstance(created, dict) else None
        return summarize_decision_signal(item)

    def _symbol_identity_for_decision_signal(self, runtime_rule: RuntimeAlertRule) -> Optional[Tuple[str, str]]:
        rule = getattr(runtime_rule, "rule", runtime_rule)
        metadata = getattr(rule, "metadata", None)
        if not isinstance(metadata, dict):
            metadata = {}
        target_scope = str(
            getattr(rule, "target_scope", None)
            or metadata.get("target_scope")
            or ""
        ).strip()
        if target_scope in {"market", "portfolio_account"}:
            return None
        target = str(
            metadata.get("effective_target")
            or runtime_rule.effective_target
            or getattr(rule, "stock_code", "")
            or ""
        ).strip()
        if not target or ":" in target:
            return None
        stock_code = normalize_stock_code(target)
        if is_us_index_code(stock_code):
            return None
        market = get_market_for_stock(stock_code)
        if market not in {"cn", "hk", "us"}:
            return None
        return stock_code, market

    def _alert_decision_signal_payload(
        self,
        runtime_rule: RuntimeAlertRule,
        result: Dict[str, Any],
        *,
        stock_code: str,
        market: str,
    ) -> Dict[str, Any]:
        rule = getattr(runtime_rule, "rule", runtime_rule)
        metadata = getattr(rule, "metadata", None)
        if not isinstance(metadata, dict):
            metadata = {}
        alert_type = self._public_alert_type(getattr(rule, "alert_type", None) or result.get("alert_type"))
        key_hash = hashlib.sha1(str(runtime_rule.key or "").encode("utf-8")).hexdigest()
        return {
            "stock_code": stock_code,
            "stock_name": getattr(rule, "stock_name", None),
            "market": market,
            "source_type": "alert",
            "source_agent": "alert_worker",
            "trace_id": f"alert-rule-{key_hash[:32]}",
            "trigger_source": "alert",
            "action": "alert",
            "reason": result.get("reason") or result.get("message") or getattr(rule, "description", None),
            "watch_conditions": self._alert_watch_conditions(runtime_rule, result, alert_type),
            "risk_summary": self._alert_risk_summary(runtime_rule, result),
            "metadata": {
                "rule_id": self.service._runtime_rule_id(rule),
                "alert_type": alert_type,
                "severity": runtime_rule.severity,
                "observed_value": result.get("observed_value"),
                "threshold": result.get("threshold"),
                "data_source": result.get("data_source"),
                "data_timestamp": self._iso_or_text(result.get("data_timestamp")),
                "rule_key_hash": key_hash,
            },
        }

    @staticmethod
    def _public_alert_type(value: Any) -> str:
        raw = getattr(value, "value", value)
        return str(raw or "").strip()[:64]

    def _alert_watch_conditions(
        self,
        runtime_rule: RuntimeAlertRule,
        result: Dict[str, Any],
        alert_type: str,
    ) -> str:
        threshold = result.get("threshold")
        observed = result.get("observed_value")
        target = self._display_target(runtime_rule)
        parts = [part for part in (target, alert_type) if part]
        if threshold not in (None, ""):
            parts.append(f"threshold={threshold}")
        if observed not in (None, ""):
            parts.append(f"observed={observed}")
        return " | ".join(str(part) for part in parts)

    def _alert_risk_summary(self, runtime_rule: RuntimeAlertRule, result: Dict[str, Any]) -> str:
        severity = str(runtime_rule.severity or "warning")
        reason = result.get("reason") or result.get("message") or "Alert triggered"
        return f"{severity}: {reason}"

    @staticmethod
    def _iso_or_text(value: Any) -> Optional[str]:
        if value in (None, ""):
            return None
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)

    def _build_analysis_visibility(
        self,
        runtime_rule: RuntimeAlertRule,
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        phase_summary = self._alert_market_phase_summary(runtime_rule)
        overview = self._evaluator_pack_overview(result)
        source = "evaluator_snapshot" if overview is not None else None
        if overview is None:
            overview = self._recent_history_pack_overview(runtime_rule)
            if overview is not None:
                source = "analysis_history_snapshot"
        return {
            "market_phase_summary": phase_summary,
            "analysis_context_pack_overview": overview,
            "source": source or "alert_trigger_market_context",
        }

    def _alert_market_phase_summary(self, runtime_rule: RuntimeAlertRule) -> Optional[Dict[str, Any]]:
        try:
            rule = getattr(runtime_rule, "rule", runtime_rule)
            target_scope = str(getattr(rule, "target_scope", "") or "")
            if target_scope == "market":
                market = normalize_market_alert_region(getattr(rule, "target", self._effective_target(runtime_rule)))
            elif target_scope in {"portfolio_account"}:
                market = None
            else:
                market = get_market_for_stock(normalize_stock_code(self._effective_target(runtime_rule)))
            context = build_market_phase_context(
                market=market,
                trigger_source="alert",
                analysis_phase="auto",
            )
            payload = context.to_dict() if hasattr(context, "to_dict") else context
            return render_market_phase_summary(payload)
        except Exception as exc:
            logger.debug("[AlertWorker] phase summary unavailable: %s", exc)
            return None

    @staticmethod
    def _evaluator_pack_overview(result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        overview = result.get("analysis_context_pack_overview")
        if overview is None:
            diagnostics = result.get("diagnostics")
            if isinstance(diagnostics, str):
                try:
                    diagnostics = json.loads(diagnostics)
                except (TypeError, ValueError, json.JSONDecodeError):
                    diagnostics = None
            if isinstance(diagnostics, dict):
                overview = diagnostics.get("analysis_context_pack_overview")
        return extract_analysis_context_pack_overview({ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY: overview})

    def _recent_history_pack_overview(self, runtime_rule: RuntimeAlertRule) -> Optional[Dict[str, Any]]:
        rule = getattr(runtime_rule, "rule", runtime_rule)
        target_scope = str(getattr(rule, "target_scope", "") or "")
        if target_scope in {"market", "portfolio_account"}:
            return None
        target = self._effective_target(runtime_rule)
        if not target or target == "?":
            return None
        cache_key = str(target).upper()
        if cache_key in self._analysis_visibility_cache:
            return self._analysis_visibility_cache[cache_key]
        overview: Optional[Dict[str, Any]] = None
        try:
            candidates = HistoryService._history_code_filter_candidates(target)
            records: List[Any] = []
            for candidate in candidates:
                records.extend(self.service.db.get_analysis_history(code=candidate, days=30, limit=1))
            records = sorted(records, key=lambda item: getattr(item, "created_at", None) or datetime.min, reverse=True)
            if records:
                overview = extract_analysis_context_pack_overview(getattr(records[0], "context_snapshot", None))
        except Exception as exc:
            logger.debug("[AlertWorker] recent history overview unavailable for %s: %s", target, exc)
            overview = None
        self._analysis_visibility_cache[cache_key] = overview
        return overview

    def _should_notify(self, rule_key: str, *, ttl_seconds: Optional[int] = None) -> bool:
        now = self.now_provider()
        last_seen = self._trigger_fingerprints.get(rule_key)
        ttl = self._fingerprint_ttl(rule_key, ttl_seconds=ttl_seconds)
        if last_seen is not None and now - last_seen < ttl:
            return False
        return True

    def _mark_notified(self, rule_key: str, *, ttl_seconds: Optional[int] = None) -> None:
        self._trigger_fingerprints[rule_key] = self.now_provider()
        if ttl_seconds is None:
            self._trigger_fingerprint_ttls.pop(rule_key, None)
        else:
            self._trigger_fingerprint_ttls[rule_key] = max(1, int(ttl_seconds))

    def _prune_fingerprints(self) -> None:
        now = self.now_provider()
        expired_keys = [
            key
            for key, last_seen in self._trigger_fingerprints.items()
            if now - last_seen >= self._fingerprint_ttl(key)
        ]
        for key in expired_keys:
            self._trigger_fingerprints.pop(key, None)
            self._trigger_fingerprint_ttls.pop(key, None)

    def _fingerprint_ttl(self, rule_key: str, *, ttl_seconds: Optional[int] = None) -> int:
        if ttl_seconds is not None:
            return max(1, int(ttl_seconds))
        return self._trigger_fingerprint_ttls.get(rule_key, self.fingerprint_ttl_seconds)

    @staticmethod
    def _db_cooldown_fallback_key(rule_key: str) -> str:
        return f"db_cooldown:{rule_key}"

    def _send_notification(self, runtime_rule: RuntimeAlertRule, result: Dict[str, Any]) -> "NotificationDispatchResult":
        from src.notification import (
            ChannelAttemptResult, NotificationBuilder, NotificationDispatchResult, NotificationService,
        )

        notification_service = self.notifier or NotificationService()
        title = f"Event Alert | {self._display_target(runtime_rule)}"
        content = result.get("reason") or result.get("message") or runtime_rule.rule.description or "Alert triggered"
        diagnostics = self._diagnostics_payload(result.get("diagnostics"))
        advice = self._alert_advice_block(runtime_rule, result, diagnostics)
        if advice:
            # The position-aware block already carries the facts the user needs;
            # do not append phase/data-quality noise on top of it.
            alert_text = f"⚠️ {advice}"
        else:
            content = content
            visibility = diagnostics.get("analysis_visibility") if isinstance(diagnostics.get("analysis_visibility"), dict) else None
            if visibility is None:
                visibility = self._build_analysis_visibility(runtime_rule, result)
            excerpt = format_public_phase_pack_excerpt(
                visibility.get("market_phase_summary"),
                visibility.get("analysis_context_pack_overview"),
                source=visibility.get("source"),
            )
            if excerpt:
                content = f"{content}\n\n{excerpt}"
            signal_excerpt = format_decision_signal_excerpt(diagnostics.get("decision_signal_summary"))
            if signal_excerpt:
                content = f"{content}\n\n{signal_excerpt}"
            alert_text = NotificationBuilder.build_simple_alert(title=title, content=content, alert_type="warning")

        expires_at = result.get("_quote_expires_at")
        if expires_at is not None and int(time.time()) > expires_at:
            return NotificationDispatchResult(
                dispatched=False, success=False, status="suppressed",
                channel_results=[
                    ChannelAttemptResult(channel="__stale_quote__", success=False, error_code="stale_quote")
                ],
                message="Quote expired before alert delivery",
            )
        return notification_service.send_with_results(alert_text, route_type="alert")

    def _send_notification_safely(self, runtime_rule: RuntimeAlertRule, result: Dict[str, Any]) -> "NotificationDispatchResult":
        try:
            return self._send_notification(runtime_rule, result)
        except Exception as exc:
            from src.notification import ChannelAttemptResult, NotificationDispatchResult

            sanitized = self.service._sanitize_text(str(exc) or "notification failed")
            logger.warning(
                "[AlertWorker] Failed to send alert notification for %s: %s",
                self._display_target(runtime_rule),
                sanitized,
            )
            return NotificationDispatchResult(
                dispatched=False,
                success=False,
                status="exception",
                channel_results=[
                    ChannelAttemptResult(
                        channel="__dispatch__",
                        success=False,
                        error_code="exception",
                        retryable=True,
                        diagnostics=sanitized,
                    )
                ],
                message=sanitized,
            )

    def _record_notification_attempts_safely(
        self,
        trigger_id: Optional[int],
        dispatch: "NotificationDispatchResult",
    ) -> int:
        try:
            return self._record_notification_attempts(trigger_id, dispatch)
        except Exception as exc:
            logger.warning(
                "[AlertWorker] Failed to record alert notification attempt: %s",
                self.service._sanitize_text(str(exc) or "notification attempt write failed"),
            )
            return 0

    def _record_notification_attempts(self, trigger_id: Optional[int], dispatch: "NotificationDispatchResult") -> int:
        channel_results = list(dispatch.channel_results or [])
        if not channel_results:
            channel_results = [self._synthetic_attempt_for_dispatch(dispatch)]

        recorded = 0
        for attempt_index, item in enumerate(channel_results, start=1):
            fields = {
                "trigger_id": trigger_id,
                "channel": str(item.channel or "__dispatch__")[:32],
                "attempt": attempt_index,
                "success": bool(item.success),
                "error_code": item.error_code,
                "retryable": bool(item.retryable),
                "latency_ms": self._optional_int(item.latency_ms),
                "diagnostics": self.service._sanitize_text(item.diagnostics or dispatch.message),
            }
            self.service.repo.record_notification_attempt(fields)
            recorded += 1
        return recorded

    @staticmethod
    def _synthetic_attempt_for_dispatch(dispatch: "NotificationDispatchResult") -> "ChannelAttemptResult":
        from src.notification import ChannelAttemptResult

        status = str(dispatch.status or "unknown")
        channel_by_status = {
            "noise_suppressed": "__noise_suppressed__",
            "no_channel": "__no_channel__",
            "exception": "__dispatch__",
        }
        success = bool(dispatch.success)
        return ChannelAttemptResult(
            channel=channel_by_status.get(status, "__dispatch__"),
            success=success,
            error_code=None if success else status,
            retryable=status not in {"noise_suppressed", "no_channel"},
            diagnostics=dispatch.message,
        )

    @staticmethod
    def _optional_int(value: Any) -> Optional[int]:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _dispatch_has_real_channel_success(dispatch: "NotificationDispatchResult") -> bool:
        if not dispatch.dispatched:
            return False
        for item in dispatch.channel_results or []:
            channel = str(item.channel or "")
            if item.success and not channel.startswith("__"):
                return True
        return False

    def _check_db_cooldown(self, runtime_rule: RuntimeAlertRule, trigger_id: Optional[int]) -> DBCooldownDecision:
        """Return the DB cooldown decision for this trigger.

        Active persisted cooldowns record a ``__cooldown__`` synthetic
        notification attempt. If reading the cooldown state fails, the worker
        uses the process-local fingerprint as a temporary guard so DB outages
        do not turn persisted rules into one-notification-per-cycle spam.
        """
        cooldown_seconds = self._cooldown_seconds(runtime_rule)
        if cooldown_seconds <= 0:
            return DBCooldownDecision()
        rule_id = self.service._runtime_rule_id(runtime_rule.rule)
        if rule_id <= 0:
            return DBCooldownDecision()

        now_dt = self._now_datetime()
        try:
            cooldown = self.service.repo.get_active_cooldown(
                rule_id=rule_id,
                target=self._effective_target(runtime_rule),
                severity=runtime_rule.severity,
                now=now_dt,
            )
        except Exception as exc:
            logger.warning(
                "[AlertWorker] Failed to read alert cooldown for %s: %s",
                self._display_target(runtime_rule),
                self.service._sanitize_text(str(exc) or "cooldown read failed"),
            )
            fallback_key = self._db_cooldown_fallback_key(runtime_rule.key)
            if self._should_notify(fallback_key, ttl_seconds=cooldown_seconds):
                return DBCooldownDecision(
                    suppressed=False,
                    fallback_key=fallback_key,
                    fallback_ttl_seconds=cooldown_seconds,
                )
            self._record_cooldown_read_failure_suppression(trigger_id, exc)
            return DBCooldownDecision(suppressed=True)

        if cooldown is None:
            return DBCooldownDecision()

        from src.notification import ChannelAttemptResult, NotificationDispatchResult

        self._record_notification_attempts_safely(
            trigger_id,
            NotificationDispatchResult(
                dispatched=False,
                success=False,
                status="cooldown_active",
                channel_results=[
                    ChannelAttemptResult(
                        channel="__cooldown__",
                        success=False,
                        error_code="cooldown_active",
                        retryable=False,
                        diagnostics=(
                            f"cooldown_until={cooldown.cooldown_until.isoformat()}"
                            if cooldown.cooldown_until else "cooldown active"
                        ),
                    )
                ],
                message="alert cooldown active",
            ),
        )
        return DBCooldownDecision(suppressed=True)

    def _record_cooldown_read_failure_suppression(self, trigger_id: Optional[int], exc: Exception) -> None:
        from src.notification import ChannelAttemptResult, NotificationDispatchResult

        sanitized = self.service._sanitize_text(str(exc) or "cooldown read failed")
        self._record_notification_attempts_safely(
            trigger_id,
            NotificationDispatchResult(
                dispatched=False,
                success=False,
                status="cooldown_read_failed",
                channel_results=[
                    ChannelAttemptResult(
                        channel="__cooldown_read_failed__",
                        success=False,
                        error_code="cooldown_read_failed",
                        retryable=False,
                        diagnostics=sanitized,
                    )
                ],
                message=sanitized,
            ),
        )

    def _upsert_db_cooldown_safely(self, runtime_rule: RuntimeAlertRule, result: Dict[str, Any]) -> None:
        cooldown_seconds = self._cooldown_seconds(runtime_rule)
        if cooldown_seconds <= 0:
            return
        rule_id = self.service._runtime_rule_id(runtime_rule.rule)
        if rule_id <= 0:
            return
        now_dt = self._now_datetime()
        try:
            self.service.repo.upsert_cooldown(
                rule_id=rule_id,
                rule_key=runtime_rule.key,
                target=self._effective_target(runtime_rule),
                severity=runtime_rule.severity,
                last_triggered_at=now_dt,
                cooldown_until=now_dt + timedelta(seconds=cooldown_seconds),
                reason=self.service._sanitize_text(result.get("reason") or result.get("message")),
            )
        except Exception as exc:
            logger.warning(
                "[AlertWorker] Failed to update alert cooldown for %s: %s",
                self._display_target(runtime_rule),
                self.service._sanitize_text(str(exc) or "cooldown write failed"),
            )

    @staticmethod
    def _effective_target(runtime_rule: RuntimeAlertRule) -> str:
        return str(runtime_rule.effective_target or getattr(runtime_rule.rule, "stock_code", "") or "?")

    # ------------------------------------------------------------------
    # Position-aware alert advice
    # ------------------------------------------------------------------
    _pos_cache: Dict[str, Dict[str, Any]] = {}
    _pos_cache_ts: float = 0.0

    def _portfolio_positions(self) -> Dict[str, Dict[str, Any]]:
        """Merged holdings by symbol: {code: {qty, cost}} (60s cache)."""
        now = time.time()
        if self.__class__._pos_cache and now - self.__class__._pos_cache_ts < 60:
            return self.__class__._pos_cache
        merged: Dict[str, Dict[str, Any]] = {}
        try:
            from src.services.portfolio_service import PortfolioService

            snapshot = PortfolioService().get_portfolio_snapshot(include_realtime=True)
            for account in snapshot.get("accounts") or []:
                for pos in account.get("positions") or []:
                    code = str(pos.get("symbol") or "")
                    qty = int(pos.get("quantity") or 0)
                    if not code or qty <= 0:
                        continue
                    entry = merged.setdefault(code, {"qty": 0, "cost_value": 0.0})
                    entry["qty"] += qty
                    entry["cost_value"] += float(pos.get("avg_cost") or 0) * qty
        except Exception as exc:  # pragma: no cover - best effort
            logger.debug("[AlertWorker] portfolio lookup failed: %s", exc)
        for entry in merged.values():
            if entry["qty"]:
                entry["cost"] = entry["cost_value"] / entry["qty"]
        self.__class__._pos_cache = merged
        self.__class__._pos_cache_ts = now
        return merged

    @staticmethod
    def _parse_items(value: Any) -> List[str]:
        """Normalize a list field that may arrive as list, JSON string or text."""
        if isinstance(value, (list, tuple)):
            return [str(v).strip() for v in value if str(v or "").strip()]
        if not isinstance(value, str):
            return []
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                return [str(v).strip() for v in parsed if str(v or "").strip()]
            inner = text.strip("[]")
            return [p.strip().strip('"') for p in re.split(r'",\s*"|"，\s*"', inner) if p.strip()]
        return [text]

    def _decision_signal_sections(self, diagnostics: Dict[str, Any]) -> List[str]:
        """Render 理由 / 观察条件 / 风险 from the AI decision signal summary."""
        summary = diagnostics.get("decision_signal_summary")
        if not isinstance(summary, dict) or not summary:
            return []
        out: List[str] = []
        reason = str(summary.get("reason") or "").strip()
        if reason:
            reason = re.sub(r"\s+", " ", reason)
            first_end = reason.find("。")
            if 0 < first_end < 90:
                reason = reason[: first_end + 1]
            elif len(reason) > 90:
                cut = reason[:90]
                pos = max(cut.rfind("，"), cut.rfind("；"))
                reason = (cut[: pos + 1] if pos >= 40 else cut) + "…"
            out.append(f"**理由**：{reason}")
        watch = self._parse_items(summary.get("watch_conditions"))[:3]
        if watch:
            out.append("**观察条件**")
            out.extend(f"- {item[:64]}" for item in watch)
        risks = self._parse_items(summary.get("risk_summary"))[:3]
        if risks:
            out.append("**风险**")
            out.extend(f"- {item[:70]}" for item in risks)
        return out

    @staticmethod
    def _quote_brief(code: str) -> Dict[str, Any]:
        try:
            from data_provider.base import DataFetcherManager

            quote = DataFetcherManager().get_realtime_quote(code)
            if not quote:
                return {}
            return {
                "name": getattr(quote, "name", "") or "",
                "price": float(getattr(quote, "price", 0) or 0),
                "pct": float(getattr(quote, "change_pct", 0) or 0),
            }
        except Exception:
            return {}

    @staticmethod
    def _lot(shares: float) -> int:
        """Round down to a whole 100-share lot (A-share minimum)."""
        return max(100, int(shares // 100) * 100)

    @staticmethod
    def _beijing_alert_time(value: Any) -> Optional[datetime]:
        if isinstance(value, str) and len(value) > 10:
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime):
            return None
        # The alert and signal repositories serialize UTC timestamps without an offset.
        return get_market_now("cn", value if value.tzinfo else value.replace(tzinfo=timezone.utc))

    @staticmethod
    def _report_observation(text: str, report_time: Optional[datetime]) -> str:
        """Keep an explicit report-relative date anchored to the report."""
        def absolute_date(match: re.Match) -> str:
            days = {"昨日": -1, "今日": 0, "今天": 0, "明日": 1, "明天": 1, "次日": 1}
            explicit = match[2]
            if report_time is not None:
                day = report_time.date() + timedelta(days=days[match[1]])
                if explicit == day.strftime("%m/%d"):
                    return day.isoformat()
            return f"{explicit}（原报告日期写法）"

        return re.sub(r"(昨日|今日|今天|明日|明天|次日)[（(](\d{2}/\d{2})[）)]", absolute_date, text)

    def _price_report_sections(
        self, rule: PriceAlert, summary: Dict[str, Any], target: str, as_of: Optional[datetime],
        trusted_tick: bool, comparison: str, state: str,
    ) -> Tuple[str, List[str]]:
        pending = "仅提醒，动作待复核"
        if (summary.get("source_type") != "analysis" or summary.get("stock_code") != target
                or summary.get("market") != "cn" or not summary.get("source_report_id")):
            return pending, []

        report_time = self._beijing_alert_time(summary.get("created_at"))
        expiry = self._beijing_alert_time(summary.get("expires_at"))
        same_day_report = bool(
            as_of and report_time and report_time <= as_of and report_time.date() == as_of.date()
            and (not summary.get("expires_at") or (expiry and as_of < expiry))
            and summary.get("status") == "active"
        )
        report_day = report_time.date().isoformat() if report_time else "日期未确认"
        label = " · 观望" if summary.get("action") == "watch" else ""
        sections = [f"**AI 决策信号 · 原报告 #{summary['source_report_id']} · {report_day}{label}**"]

        reason = str(summary.get("reason") or "").strip()
        sentences = [sentence.strip() for sentence in re.split(r"(?<=[。！？])|\n", reason)]
        public_reason = "".join(sentence for sentence in sentences[:2]
                                if len(sentence) <= 160 and not PRICE_ACTION_WORDS.search(sentence))
        if public_reason:
            sections.append(f"**原报告依据**：{self._report_observation(public_reason, report_time)}")

        watches = self._parse_items(summary.get("watch_conditions"))
        observations = [self._report_observation(item, report_time) for item in watches
                        if len(item) <= 120 and not PRICE_ACTION_WORDS.search(item)]
        if observations:
            sections.extend(["**原报告观察**", *(f"- {item}" for item in observations[:3])])
        risks = self._parse_items(summary.get("risk_summary"))
        public_risks = [self._report_observation(item, report_time) for item in risks
                        if len(item) <= 120 and not PRICE_ACTION_WORDS.search(item)]
        if public_risks:
            sections.extend(["**风险**", *(f"- {item}" for item in public_risks[:3])])

        # An action must explicitly match the recorded predicate. Keep qualitative
        # conditions in their original report, without treating them as tick evidence.
        directives = [item for item in watches if PRICE_ACTION_WORDS.search(item)]
        matched = [PRICE_ACTION_PREDICATE.fullmatch(item) for item in directives]
        explicit = {"hold": "继续持有", "reduce": "减仓"}.get(summary.get("action"))
        title = str(rule.metadata.get("rule_name") or "").split("·")[-1]
        title_action = re.match(r"^(继续持有|持有|减仓|止盈|止损|清仓|买入|加仓)(?=\s|[（(]|$)", title)
        compatible_titles = {"继续持有": {"继续持有", "持有"}, "减仓": {"减仓", "止盈", "止损"}}
        compatible = not title_action or title_action[1] in compatible_titles.get(explicit, set())
        primary = None
        alternate = None
        opposite = {"继续持有": "减仓", "减仓": "继续持有"}.get(explicit)
        complement = {"≥": "<", "≤": ">"}.get(comparison)
        for clause in matched:
            if clause is None or float(clause[2]) != rule.price:
                break
            operator = PRICE_COMPARATORS.get(clause[1], clause[1])
            if operator == comparison and clause[3] == explicit and primary is None:
                primary = clause
            elif operator == complement and clause[3] == opposite and alternate is None:
                alternate = clause
            else:
                break
        else:
            if (trusted_tick and same_day_report and compatible and state == "已满足" and primary
                    and not any(PRICE_ACTION_WORDS.search(text) for text in [reason, *risks])):
                action = primary[3]
                if action == "减仓":
                    action += f" {primary[4]} 股" if primary[4] else "（原报告未明确数量）"
                if alternate:
                    note = "（原报告未明确数量）" if alternate[3] == "减仓" and not alternate[4] else ""
                    sections.append(f"**后续条件（未满足）**：{alternate[0]}{note}")
                return action, sections

        future = PRICE_ACTION_CLAUSE.search(directives[0]) if len(directives) == 1 and len(directives[0]) <= 120 else None
        if future and not PRICE_ACTION_WORDS.search(directives[0][:future.start("action")]):
            condition = self._report_observation(directives[0], report_time)
            clause = matched[0]
            unmet = (trusted_tick and same_day_report and state == "未满足" and clause
                     and PRICE_COMPARATORS.get(clause[1], clause[1]) == comparison
                     and float(clause[2]) == rule.price)
            condition_state = "未满足" if unmet else "未确认"
            note = "（原报告未明确数量）" if future["action"] == "减仓" else ""
            sections.append(f"**原报告后续条件（{condition_state}）**：{condition}{note}")
        return pending, sections

    def _price_alert_advice_block(
        self, rule: PriceAlert, target: str, result: Dict[str, Any], diagnostics: Dict[str, Any]
    ) -> str:
        quote = diagnostics.get("trigger_quote")
        quote = quote if isinstance(quote, dict) else {}
        name = quote.get("name") or ""
        title = f"**{name} {target}**" if name else f"**{target}**"
        as_of = self._beijing_alert_time(result.get("data_timestamp"))
        price = result.get("observed_value")
        price_valid = isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price) and price > 0
        pct = quote.get("change_pct")
        snapshot = "价格未记录"
        if price_valid:
            snapshot = f"{price:.2f}" if round(price, 2) == price else str(price)
        if price_valid and isinstance(pct, (int, float)) and math.isfinite(pct):
            snapshot += f"（{pct:+.1f}%）"
        tick_time = f"北京时间 {as_of:%Y-%m-%d %H:%M:%S}" if as_of else "时间未确认"
        source = quote.get("source") or "行情来源未记录"

        comparison = {"above": "≥", "below": "≤"}.get(rule.direction, "")
        threshold_valid = (bool(comparison) and isinstance(rule.price, (int, float))
                           and math.isfinite(rule.price) and rule.price > 0)
        state = "未确认"
        if price_valid and as_of and threshold_valid and result.get("threshold") == rule.price:
            meets = price >= rule.price if comparison == "≥" else price <= rule.price
            if meets and result.get("triggered") is True and result.get("record_status") == "triggered":
                state = "已满足"
            elif not meets and result.get("triggered") is False and result.get("record_status") is None:
                state = "未满足"
        predicate = f"价格 {comparison} {str(rule.price).removesuffix('.0')}" if threshold_valid else "价格条件缺失"
        rule_id = rule.metadata.get("persisted_rule_id")
        if rule_id:
            predicate = f"规则 #{rule_id} · {predicate}"

        summary = diagnostics.get("decision_signal_summary")
        action, sections = self._price_report_sections(
            rule, summary if isinstance(summary, dict) else {}, target, as_of,
            bool(quote.get("source") and quote.get("provider_time_verified") is True), comparison, state,
        )
        lines = [title, f"行情快照 {snapshot}｜{tick_time}｜{source}", "",
                 f"**触发**：{predicate}（{state}）", f"**动作**：{action}", "本卡为规则提醒，未确认成交。"]
        return "\n".join(lines + ([""] + sections if sections else []))

    def _alert_advice_block(
        self, runtime_rule: RuntimeAlertRule, result: Dict[str, Any], diagnostics: Dict[str, Any]
    ) -> str:
        """Build a compact, position-aware alert body: who, current vs cost, and
        an action with concrete share counts and no raw metadata."""
        rule = runtime_rule.rule
        target = str(runtime_rule.effective_target or getattr(rule, "target", "") or "")
        if isinstance(rule, PriceAlert):
            target = target or rule.stock_code
        if not (len(target) == 6 and target.isdigit()):
            return ""
        if isinstance(rule, PriceAlert):
            return self._price_alert_advice_block(rule, target, result, diagnostics)

        params = getattr(rule, "parameters", None) or {}
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except Exception:
                params = {}
        direction = str(params.get("direction") or "below").lower()
        threshold = params.get("price")
        try:
            threshold = float(threshold) if threshold is not None else None
        except (TypeError, ValueError):
            threshold = None

        quote = self._quote_brief(target)
        position = self._portfolio_positions().get(target)
        price = quote.get("price") or result.get("observed_value")
        try:
            price = float(price) if price is not None else None
        except (TypeError, ValueError):
            price = None
        if not price:
            return ""

        name = quote.get("name") or ""
        pct = quote.get("pct")
        head = f"**{name} {target}**" if name else f"**{target}**"
        if pct is None:
            price_line = f"现价 {price:.2f}"
        else:
            price_line = f"现价 {price:.2f}（{pct:+.1f}%）"

        rule_name = str(getattr(rule, "name", "") or "")
        severity = str(runtime_rule.severity or getattr(rule, "severity", "") or "").lower()

        if position and position.get("qty"):
            qty = int(position["qty"])
            cost = float(position.get("cost") or 0)
            pnl = (price - cost) / cost * 100 if cost > 0 else None
            parts = [price_line, f"成本 {cost:.2f}" if cost > 0 else "", f"持仓 {qty} 股"]
            if pnl is not None:
                parts.append(f"浮盈 {pnl:+.1f}%")
            price_line = "｜".join(p for p in parts if p)

            if "止损" in rule_name or severity == "critical":
                action = f"清仓 {qty} 股（全部卖出）"
            elif "止盈" in rule_name:
                cut = self._lot(qty / 3)
                action = f"减仓 {cut} 股（约 1/3），保留 {qty - cut} 股"
            elif "减仓" in rule_name:
                cut = self._lot(qty / 2)
                action = f"减仓 {cut} 股（约 1/2），保留 {qty - cut} 股"
            elif direction == "above":
                add = self._lot(max(100, qty / 3))
                action = f"可加仓 {add} 股（约 {add * price / 10000:.1f} 万元）"
            else:
                ref = f"跌破 {threshold:.2f} " if threshold else ""
                action = f"继续持有 {qty} 股；{ref}再减"
        else:
            price_line = f"{price_line}｜未持有（自选）"
            if direction == "below":
                action = "暂不参与；等重新站上关键均线再评估"
            else:
                action = f"若想参与：小仓试错 100 股（约 {price * 100 / 10000:.2f} 万元）"

        trigger_line = result.get("reason") or ""
        trigger_line = re.sub(r"\[[^\]]*\]?", "", str(trigger_line))
        # The evaluator emits English "<code> price below X: current = Y"; replace
        # it with a short Chinese line instead of showing raw internals.
        if re.search(r"price\s+(below|above)\s+[\d.]+", trigger_line):
            trigger_line = ""
        trigger_line = re.split(r"[。\n]", trigger_line.strip())[0][:70]
        if threshold is not None and f"{threshold:.2f}" not in trigger_line and f"{threshold:.3f}" not in trigger_line:
            word = "跌破" if direction == "below" else "站上"
            trigger_line = f"{word} {threshold:.2f}" + (f" · {trigger_line}" if trigger_line else "")

        lines = [head, price_line, "", f"**触发**：{trigger_line or '价格条件触发'}", f"**动作**：{action}"]
        sections = self._decision_signal_sections(diagnostics)
        if sections:
            lines.append("")
            lines.extend(sections)
        else:
            evidence = str(result.get("reason") or "")
            if re.search(r"price\s+(below|above)", evidence):
                evidence = ""
            evidence = re.sub(r"[\"\[\]•*-]", "", evidence).strip()
            evidence = re.split(r"[。\n]", evidence)[0][:60]
            if evidence and evidence not in trigger_line:
                lines.append(f"**依据**：{evidence}")
        return "\n".join(lines)

    @staticmethod
    def _display_target(runtime_rule: RuntimeAlertRule) -> str:
        return str(runtime_rule.display_target or runtime_rule.effective_target or getattr(runtime_rule.rule, "stock_code", "") or "?")

    @staticmethod
    def _cooldown_seconds(runtime_rule: RuntimeAlertRule) -> int:
        policy = runtime_rule.cooldown_policy if isinstance(runtime_rule.cooldown_policy, dict) else None
        if not policy or "cooldown_seconds" not in policy:
            return DEFAULT_DB_ALERT_COOLDOWN_SECONDS
        try:
            return max(0, int(policy.get("cooldown_seconds") or 0))
        except (TypeError, ValueError):
            return 0

    def _now_datetime(self) -> datetime:
        return datetime.fromtimestamp(self.now_provider())
