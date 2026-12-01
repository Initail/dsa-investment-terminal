# -*- coding: utf-8 -*-
"""Portfolio CSV import service with extensible parser registry."""

from __future__ import annotations

import hashlib
import io
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from data_provider.base import canonical_stock_code
from src.repositories.portfolio_repo import PortfolioRepository
from src.services.portfolio_service import (
    PortfolioBusyError,
    PortfolioConflictError,
    PortfolioService,
)

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class CsvParserSpec:
    """CSV parser specification for one broker."""

    broker: str
    aliases: Tuple[str, ...]
    display_name: str
    column_hints: Dict[str, Tuple[str, ...]]


DEFAULT_PARSER_SPECS: Tuple[CsvParserSpec, ...] = (
    CsvParserSpec(
        broker="huatai",
        aliases=(),
        display_name="华泰",
        column_hints={
            "trade_date": ("成交日期", "成交时间", "发生日期", "日期"),
            "symbol": ("证券代码", "股票代码", "代码"),
            "side": ("买卖标志", "买卖方向", "操作"),
            "quantity": ("成交数量", "数量", "成交股数"),
            "price": ("成交均价", "成交价格", "价格", "成交价", "均价"),
            "trade_uid": ("成交编号", "成交序号", "流水号"),
        },
    ),
    CsvParserSpec(
        broker="citic",
        aliases=("zhongxin",),
        display_name="中信",
        column_hints={
            "trade_date": ("发生日期", "成交日期", "日期"),
            "symbol": ("证券代码", "股票代码", "代码"),
            "side": ("买卖方向", "买卖标志", "业务名称"),
            "quantity": ("成交数量", "数量", "成交股数"),
            "price": ("成交价格", "成交均价", "价格", "成交价"),
            "trade_uid": ("成交编号", "成交序号", "流水号"),
        },
    ),
    CsvParserSpec(
        broker="caixin", aliases=(), display_name="财信",
        column_hints={
            "trade_date": ("成交日期", "发生日期"), "side": ("操作", "买卖标志"),
            "quantity": ("成交数量",), "price": ("成交均价", "成交价格"),
            "trade_uid": ("成交编号", "成交序号", "流水号"),
        },
    ),
    CsvParserSpec(
        broker="cmb",
        aliases=("zhaoshang", "cmbchina"),
        display_name="招商",
        column_hints={
            "trade_date": ("日期", "成交日期", "发生日期"),
            "symbol": ("证券代码", "股票代码", "代码"),
            "side": ("交易方向", "买卖方向", "买卖标志"),
            "quantity": ("成交股数", "成交数量", "数量"),
            "price": ("成交价", "成交价格", "成交均价", "均价"),
            "trade_uid": ("流水号", "成交编号", "成交序号"),
        },
    ),
)


class PortfolioImportService:
    """Parse broker CSV and commit normalized trade records with dedup."""
    _shared_parser_registry: Dict[str, CsvParserSpec] = {}
    _shared_broker_alias_map: Dict[str, str] = {}
    _shared_registry_initialized: bool = False

    def __init__(
        self,
        *,
        portfolio_service: Optional[PortfolioService] = None,
        repo: Optional[PortfolioRepository] = None,
    ):
        self.portfolio_service = portfolio_service or PortfolioService(repo=repo)
        self.repo = repo or self.portfolio_service.repo
        self._parser_registry = self.__class__._shared_parser_registry
        self._broker_alias_map = self.__class__._shared_broker_alias_map
        if not self.__class__._shared_registry_initialized:
            self._init_default_parsers()
            self.__class__._shared_registry_initialized = True

    def _init_default_parsers(self) -> None:
        for spec in DEFAULT_PARSER_SPECS:
            self.register_parser(spec)

    def register_parser(self, spec: CsvParserSpec) -> None:
        """Register or replace one broker parser spec."""
        broker = (spec.broker or "").strip().lower()
        if not broker:
            raise ValueError("broker is required")
        new_aliases = tuple(sorted({alias.strip().lower() for alias in spec.aliases if alias}))
        for alias in new_aliases:
            if alias == broker:
                raise ValueError(f"alias '{alias}' cannot be the same as broker id")
            existing_target = self._broker_alias_map.get(alias)
            if existing_target and existing_target != broker:
                raise ValueError(
                    f"alias '{alias}' already registered by broker '{existing_target}'"
                )
        for alias, target in list(self._broker_alias_map.items()):
            if target == broker and alias not in new_aliases:
                self._broker_alias_map.pop(alias, None)
        self._parser_registry[broker] = CsvParserSpec(
            broker=broker,
            aliases=new_aliases,
            display_name=spec.display_name or broker,
            column_hints=dict(spec.column_hints or {}),
        )
        for alias in self._parser_registry[broker].aliases:
            self._broker_alias_map[alias] = broker

    def list_supported_brokers(self) -> List[Dict[str, Any]]:
        """List canonical broker ids and aliases for frontend selector."""
        items: List[Dict[str, Any]] = []
        for broker in sorted(self._parser_registry.keys()):
            aliases = sorted(alias for alias, target in self._broker_alias_map.items() if target == broker)
            items.append(
                {
                    "broker": broker,
                    "aliases": aliases,
                    "display_name": self._parser_registry[broker].display_name,
                }
            )
        return items

    def parse_trade_csv(
        self,
        *,
        broker: str,
        content: bytes,
    ) -> Dict[str, Any]:
        broker_norm = self._normalize_broker(broker)
        parser_spec = self._parser_registry[broker_norm]
        df = self._read_csv(content)

        records: List[Dict[str, Any]] = []
        occurrences: Dict[str, int] = {}
        skipped = 0
        errors: List[str] = []

        for idx, row in df.iterrows():
            try:
                normalized = self._normalize_trade_row(row=row, parser_spec=parser_spec)
            except ValueError as exc:
                # Reject the upload before commit can persist any earlier rows.
                raise ValueError(f"CSV row {int(idx) + 2}: {exc}") from exc
            if normalized is None:
                skipped += 1
                continue
            try:
                # Keep a stable line-level marker so repeated imports of the same
                # file remain idempotent, while identical split fills on separate
                # CSV lines do not collapse into one dedup key.
                normalized["_source_line_number"] = int(idx) + 2
                if broker_norm in {"citic", "caixin"}:
                    identity = (broker_norm, normalized["trade_date"].isoformat(), normalized["symbol"],
                                normalized.get("execution_time"), normalized["side"], normalized["trade_uid"])
                    if not normalized["trade_uid"]:
                        identity += (normalized.get("order_ref"), normalized["quantity"], normalized["price"])
                    key = repr(identity)
                    occurrence = 0 if normalized["trade_uid"] else occurrences.get(key, 0)
                    occurrences[key] = occurrence + 1
                    normalized["dedup_hash"] = hashlib.sha256(f"{key}/{occurrence}".encode()).hexdigest()
                else:
                    normalized["dedup_hash"] = self._build_dedup_hash(normalized)
                records.append(normalized)
            except Exception as exc:  # pragma: no cover - defensive path
                skipped += 1
                errors.append(f"row={idx + 1}: {exc}")

        records.sort(key=lambda record: (record["trade_date"], record.get("execution_time") or ""))
        return {
            "broker": broker_norm,
            "record_count": len(records),
            "skipped_count": skipped,
            "error_count": len(errors),
            "records": records,
            "errors": errors[:20],
        }

    def commit_trade_records(
        self,
        *,
        account_id: int,
        broker: str,
        records: List[Dict[str, Any]],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        broker_norm = self._normalize_broker(broker)

        inserted = duplicates = 0
        row_number = 0
        errors = []
        try:
            ordered = sorted(records, key=lambda item: (str(item.get("trade_date") or ""), item.get("execution_time") or ""))
            with self.repo.portfolio_write_session() as session:
                known = self.repo.list_trades_in_session(session=session, account_id=account_id, as_of=date.max)
                by_uid = {row.trade_uid: row for row in known if row.trade_uid}
                by_hash = {row.dedup_hash: row for row in known if row.dedup_hash}
                legacy_rows = [row for row in known if (row.note or "").startswith(("中信交割单；", "券商历史成交截图；", "飞书成交回报；", "csv_import:citic"))]
                matched_legacy = set()
                for index, record in enumerate(ordered):
                    row_number = record.get("_source_line_number") or index + 1
                    for field in ("quantity", "price", "fee", "tax"):
                        if not math.isfinite(float(record.get(field) or 0)):
                            raise ValueError(f"{field} must be finite")
                    trade_date = date.fromisoformat(str(record["trade_date"]))
                    uid = (record.get("trade_uid") or "").strip() or None
                    fingerprint = record.get("dedup_hash") or self._build_dedup_hash(record)
                    stored_uid = uid
                    statement = broker_norm in {"citic", "caixin"}
                    if statement and uid:
                        # Broker fill numbers may restart each trading day or exchange.
                        stored_uid = f"{broker_norm}/{trade_date}/{record['symbol']}/{uid}"
                    existing = by_uid.get(stored_uid) or by_hash.get(fingerprint)
                    if existing:
                        if statement and not self._same_execution_values(existing, record):
                            raise ValueError("已有成交编号的成交数量、价格或费用不同，请核对原记录")
                        duplicates += 1
                        continue
                    if statement:
                        historical = self._match_statement_history(legacy_rows, matched_legacy, record, trade_date)
                        if historical is not None:
                            if stored_uid:
                                by_uid[stored_uid] = historical
                            by_hash[fingerprint] = historical
                            duplicates += 1
                            continue
                    note = str(record.get("note") or f"csv_import:{broker_norm}")
                    if record.get("execution_time"):
                        note += f"；成交时刻 {record['execution_time']}"
                    if record.get("order_ref"):
                        note += f"；委托编号 {record['order_ref']}"
                    if statement and record.get("net_amount") is not None:
                        note += f"；清算金额 {record['net_amount']:.2f} 元"
                    self.portfolio_service.record_trade(
                        account_id=account_id, symbol=str(record["symbol"]), trade_date=trade_date,
                        side=str(record["side"]), quantity=float(record["quantity"]), price=float(record["price"]),
                        fee=float(record.get("fee") or 0), tax=float(record.get("tax") or 0),
                        market=record.get("market"), currency=record.get("currency"),
                        trade_uid=stored_uid, dedup_hash=fingerprint, note=note, session=session,
                    )
                    # New rows are already flushed and visible to subsequent sell checks in this transaction.
                    current = SimpleNamespace(**record)
                    if stored_uid:
                        by_uid[stored_uid] = current
                    by_hash[fingerprint] = current
                    inserted += 1
                if dry_run:
                    session.rollback()
        except (ValueError, KeyError, TypeError, PortfolioBusyError, PortfolioConflictError) as exc:
            inserted = 0
            prefix = "portfolio_busy: " if isinstance(exc, PortfolioBusyError) else ""
            errors.append(f"row={row_number}: {prefix}{exc}（本批未写入）")
        return {
            "account_id": account_id, "record_count": len(records), "inserted_count": inserted,
            "duplicate_count": duplicates, "failed_count": len(errors), "dry_run": bool(dry_run), "errors": errors,
        }

    @staticmethod
    def _same_execution_values(old, record, *, check_costs=True):
        fields = ("quantity", "price", "fee", "tax") if check_costs else ("quantity", "price")
        return (old.side == record["side"] and all(
            math.isclose(float(getattr(old, field, 0)), float(record.get(field) or 0), rel_tol=1e-10, abs_tol=1e-8)
            for field in fields
        ))

    def _match_statement_history(self, rows, matched, record, trade_date):
        """Only attribute unkeyed statement fills when the account, time, economics and identifiers agree."""
        for old in rows:
            if old.trade_date != trade_date or old.symbol != record["symbol"] or old.side != record["side"]:
                continue
            if not self._same_execution_values(old, record, check_costs=False):
                continue
            note = old.note or ""
            if note.startswith("csv_import:citic"):
                # Older CSV versions stored the contract/order reference in the UID column.
                if not old.trade_uid or old.trade_uid not in (record.get("trade_uid"), record.get("order_ref")):
                    continue
            else:
                clock = re.search(r"成交时刻\s+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)", note)
                order = re.search(r"委托编号\s+([^；;\s]+)", note)
                if order and record.get("order_ref") and order.group(1) != record["order_ref"]:
                    continue
                if record.get("execution_time") and clock:
                    if self._execution_time(clock.group(1)) != record["execution_time"]:
                        continue
                elif not (order and record.get("order_ref") == order.group(1)):
                    raise ValueError("疑似已有同日同笔成交，缺少成交时刻或委托编号以确认，请人工核对")
            if "逐笔费用待交割单" in note:
                if record.get("net_amount") is not None or record.get("fee") or record.get("tax"):
                    origin = "飞书" if note.startswith("飞书成交回报；") else "截图"
                    raise ValueError(f"已存在{origin}成交，逐笔费用待核对；请对账原成交和账户汇总补差，勿重复导入")
            elif not self._same_execution_values(old, record):
                raise ValueError("疑似已有成交，但费用与交割单不同，请先对账原记录")
            if old.id in matched:
                raise ValueError("多笔成交对应同一条历史记录，无法确认拆单，请人工核对")
            matched.add(old.id)
            return old
        return None

    def _normalize_broker(self, value: str) -> str:
        broker = (value or "").strip().lower()
        broker = self._broker_alias_map.get(broker, broker)
        if broker not in self._parser_registry:
            supported = ", ".join(sorted(self._parser_registry.keys()))
            raise ValueError(f"broker must be one of: {supported}")
        return broker

    @staticmethod
    def _read_csv(content: bytes) -> pd.DataFrame:
        for encoding in ("utf-8-sig", "gbk", "gb18030"):
            try:
                return pd.read_csv(
                    io.BytesIO(content),
                    encoding=encoding,
                    dtype=str,
                    keep_default_na=False,
                )
            except UnicodeDecodeError:
                continue
        return pd.read_csv(io.BytesIO(content), dtype=str, keep_default_na=False)

    def _normalize_trade_row(
        self,
        *,
        row: Any,
        parser_spec: CsvParserSpec,
    ) -> Optional[Dict[str, Any]]:
        broker_hints = parser_spec.column_hints
        statement = parser_spec.broker in {"caixin", "citic"}

        trade_date_raw = self._pick(
            row,
            *(broker_hints.get("trade_date") or ()),
            "成交日期",
            "发生日期",
            "日期",
            "成交时间",
        )
        side_raw = self._pick(row, *(broker_hints.get("side") or ()), "买卖标志", "买卖方向", "交易方向", "业务名称", "操作")
        side = self._normalize_side(side_raw)
        if side is None:
            return None
        trade_date_obj = self._parse_date(trade_date_raw)
        if statement and (trade_date_obj is None or not re.search(r"\d{4}", str(trade_date_raw or ""))):
            raise ValueError("无法确认成交日期")
        if trade_date_obj is None:
            return None

        symbol_raw = self._pick(
            row,
            *(broker_hints.get("symbol") or ()),
            "证券代码",
            "股票代码",
            "代码",
        )
        symbol = canonical_stock_code(str(symbol_raw or "").strip())
        if not symbol:
            if statement:
                raise ValueError("缺少证券代码")
            return None

        quantity = self._parse_float(
            self._pick(row, *(broker_hints.get("quantity") or ()), "成交数量", "数量", "成交股数", skip_nan=False),
            field="quantity",
        )
        price = self._parse_float(
            self._pick(row, *(broker_hints.get("price") or ()), "成交均价", "成交价格", "价格", "成交价", "均价", skip_nan=False),
            field="price",
        )
        if statement and side == "sell" and quantity is not None:
            quantity = abs(quantity)
        if quantity is None or quantity <= 0 or price is None or price <= 0:
            if statement:
                raise ValueError("成交数量和成交价格须为有效的正数（卖出数量可为负）")
            return None

        fee = 0.0
        fee_cols = ("手续费", "佣金", "交易费", "规费", "过户费")
        if statement:
            fee_cols += ("净佣金", "经手费", "证管费", "附加费", "其他杂费")
        for col in fee_cols:
            value = self._parse_float(self._pick(row, col, skip_nan=False), field=col)
            if value is not None:
                fee += value

        tax = 0.0
        for col in ("印花税", "税费", "其他税费"):
            value = self._parse_float(self._pick(row, col, skip_nan=False), field=col)
            if value is not None:
                tax += value

        for field, value in (("fee", fee), ("tax", tax)):
            if not math.isfinite(value):
                raise ValueError(f"{field} must be finite")

        execution_fields = ("成交编号", "成交序号", "流水号") if statement else ("成交编号", "成交序号", "合同编号", "委托编号", "流水号")
        trade_uid = self._pick(
            row,
            *(broker_hints.get("trade_uid") or ()),
            *execution_fields,
        )
        currency = self._pick(row, "币种", "货币")

        record = {
            "trade_date": trade_date_obj,
            "symbol": symbol,
            "side": side,
            "quantity": float(quantity),
            "price": float(price),
            "fee": float(fee),
            "tax": float(tax),
            "trade_uid": (str(trade_uid).strip() if trade_uid is not None else None) or None,
            "currency": (str(currency).strip().upper() if currency is not None else None) or None,
        }
        if statement:
            self._apply_statement_amounts(row, record, broker_hints["price"])
            record["order_ref"] = self._pick(row, "委托编号", "合同编号")
            record["execution_time"] = self._execution_time(self._pick(row, "成交时间", "成交时刻"))
            if record["currency"] in {"人民币", "人民币元", "RMB"}:
                record["currency"] = "CNY"
            venue = self._pick(row, "交易市场")
            if venue:
                if any(k in str(venue) for k in ("香港", "港股", "B股")):
                    raise ValueError("此交割单的交易市场需要核实成交货币和结算货币")
                if any(k in str(venue) for k in ("上海", "深圳", "北京", "沪", "深", "北交", "上交", "上证", "A股")):
                    record["market"] = "cn"
        return record

    @staticmethod
    def _execution_time(value):
        if value is None:
            return None
        text = str(value).strip().split(" ")[-1]
        if re.fullmatch(r"\d{5}(?:\.\d+)?|\d:\d{2}:\d{2}(?:\.\d+)?", text):
            text = "0" + text
        if re.fullmatch(r"\d{6}(?:\.\d+)?", text):
            text = f"{text[:2]}:{text[2:4]}:{text[4:]}"
        try:
            return time.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise ValueError("成交时间无法识别") from exc

    @classmethod
    def _apply_statement_amounts(cls, row, record, price_columns):
        def decimal_value(raw, field):
            try:
                value = Decimal(str(raw).strip().replace(",", ""))
            except InvalidOperation as exc:
                raise ValueError(f"{field}不是有效金额") from exc
            if not value.is_finite():
                raise ValueError(f"{field} must be finite")
            return value

        gross_raw = cls._pick(row, "成交金额", skip_nan=False)
        net_raw = cls._pick(row, "发生金额", "清算金额", skip_nan=False)
        if gross_raw is None:
            if net_raw is not None:
                raise ValueError("有清算金额却缺少成交金额，无法核对")
            return
        gross = decimal_value(gross_raw, "成交金额")
        qty = Decimal(str(record["quantity"]))
        quoted_price = decimal_value(cls._pick(row, *price_columns, "价格", "均价"), "成交价格")
        # A displayed average price can be rounded; the ledger replays quantity × price.
        price_half_unit = Decimal(1).scaleb(min(quoted_price.as_tuple().exponent, -2)) / 2
        if gross <= 0 or abs(qty * quoted_price - gross) > qty * price_half_unit + Decimal(".005"):
            raise ValueError("成交金额与数量、成交均价不符")
        record["gross_amount"] = float(gross)
        record["price"] = float(gross / qty)
        if net_raw is None:
            return
        net = decimal_value(net_raw, "清算金额")
        buying = record["side"] == "buy"
        if (buying and net >= 0) or (not buying and net <= 0):
            raise ValueError("清算金额方向与买卖标志不符")
        total_cost = -net - gross if buying else gross - net
        stamp = decimal_value(cls._pick(row, "印花税", skip_nan=False) or 0, "印花税")
        if stamp < 0 or total_cost < stamp:
            raise ValueError("清算金额、成交金额和印花税无法核对")
        record.update(net_amount=float(net), fee=float(total_cost - stamp), tax=float(stamp))

    @staticmethod
    def _pick(row: Any, *candidates: str, skip_nan: bool = True) -> Any:
        for name in candidates:
            if name in row.index:
                value = row.get(name)
                if value is not None and str(value).strip() != "" and (not skip_nan or str(value).strip().lower() != "nan"):
                    return value
        return None

    @staticmethod
    def _parse_float(value: Any, *, field: str) -> Optional[float]:
        if value is None:
            return None
        text = str(value).strip().replace(",", "")
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
        if not math.isfinite(number):
            raise ValueError(f"{field} must be finite")
        return number

    @staticmethod
    def _parse_date(value: Any) -> Optional[date]:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() == "nan":
            return None
        parsed = pd.to_datetime(text, errors="coerce")
        if pd.isna(parsed):
            return None
        return parsed.date()

    @staticmethod
    def _normalize_side(value: Any) -> Optional[str]:
        text = str(value or "").strip().lower()
        if not text:
            return None
        compact = text.replace(" ", "")
        buy_exact = {"buy", "b", "买", "买入", "证券买入", "普通买入"}
        sell_exact = {"sell", "s", "卖", "卖出", "证券卖出", "普通卖出"}
        if compact in buy_exact:
            return "buy"
        if compact in sell_exact:
            return "sell"
        if "买入" in compact or compact.startswith("买"):
            return "buy"
        if "卖出" in compact or compact.startswith("卖"):
            return "sell"
        return None

    @staticmethod
    def _build_dedup_hash(record: Dict[str, Any]) -> str:
        payload = "|".join(
            [
                str(record.get("trade_date") or ""),
                str(record.get("symbol") or ""),
                str(record.get("side") or ""),
                f"{float(record.get('quantity', 0.0)):.8f}",
                f"{float(record.get('price', 0.0)):.8f}",
                f"{float(record.get('fee', 0.0)):.8f}",
                f"{float(record.get('tax', 0.0)):.8f}",
                str(record.get("currency") or ""),
                str(record.get("_source_line_number") or record.get("source_line_number") or ""),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
