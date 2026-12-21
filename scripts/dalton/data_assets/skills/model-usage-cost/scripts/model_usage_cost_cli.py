#!/usr/bin/env python3
"""Auditable local + Dalton model usage; reconciled observations, not a provider invoice."""
import argparse
import collections
import datetime as dt
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import unittest

import usage_sources as sources
from codex_devloop_usage import scan_codex_devloop
from grok_usage import scan_grok
import price_catalog_schema as price_schema
from usage_state import resolve_usage_state_dir
from usage_v3 import scan_compactions, scan_muse
from zcode_usage import scan_zcode

VERSION = '3.1.0'
DEFAULT_WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_PRICES_FILE = DEFAULT_WORKSPACE_ROOT / price_schema.PRICES_REL_ASSET_PATH
DEFAULT_SPLIT = (0.005, 0.065, 0.93)
THINKING_SUFFIXES = ('-low', '-medium', '-high', '-xhigh', '-max', '-minimal')
NOTES = [
    '统计保留在本机可核实用量及 Dalton 生产只读聚合；coverage 显示缺失、失败及无法对账的记录，不等同于云端账单。',
    'output 已包含 reasoning/thinking；cache_read/cache_write 与 fresh 分列。',
    'records 是计量记录数；model-response、gateway-request、agent-run、model-invocation 不是同一调用单位。',
    'cost_usd 对 Dalton 生产记录按覆盖层 → 应用已记成本 → 自有价格表 references/prices.json 顺序估算，对本机来源按覆盖层 → 自有价格表 → 服务端回报顺序估算；无公开价模型记为「无公开价」且不计入总成本。',
    'Dalton 生产用量通过内部只读接口按模型聚合获取，直连模型供应商且不经过本机命令行网关，因此不与本机来源去重；模型名先去 -oauth 再尝试去思考档位后缀匹配价格。',
    'ZCode 内建与账号登录（如智谱 Coding Plan）调用包括本地留存的主对话、子代理、标题、压缩和工具内部模型请求；数据库优先、rollout 补漏。智谱 GLM 按同一 Coding Plan 端点的 zai catalog 参考价估算，其他缺价用量保留未定价。',
    'Grok CLI：headless 结果 JSON 按整次运行入账，费用用 xAI 服务端回报值（provider_reported_cost_records）；没有结果 JSON 的调用用 unified.jsonl 逐次补足。',
    '按 [from,to) 统计；已关联网关使用完成时间，历史仅保留请求开始时间的记录单列。',
    '跨层关联优先 request ID；历史用量/时间一对一匹配在 coverage.stats 单列，歧义汇总不叠加。',
    'Muse 手动与网关使用当前 Muse catalog 参考价；聚合记录缺单响应上下文时保留基础价并披露。',
    'dev-loop 的 Codex 审查（--ephemeral，无 rollout）按 --json 日志的 turn.completed 整次运行入账；2026-10-24 前旧日志不进总量。',
    'Antigravity 同一模型枚举下带 -b 后缀的名称归并到基础模型名和价格，次数见 agy_variant_label_merged；已知枚举也可由 references/agy_enum_names.json 补充。',
]


def default_state_dir():
    return resolve_usage_state_dir()


def default_ledger_path():
    return str(default_state_dir() / 'evidence.sqlite')


def default_prices_path():
    raw = (os.environ.get('DALTON_PRICES_FILE') or '').strip()
    return Path(raw).expanduser() if raw else DEFAULT_PRICES_FILE


DEFAULT_LEDGER = default_ledger_path()


def load_price_catalog(path=None, *, allow_empty=True):
    target = default_prices_path() if path is None else Path(os.path.expanduser(str(path)))
    prices, meta = price_schema.parse_price_catalog_bytes(
        target.read_bytes(),
        allow_empty=allow_empty,
    )
    meta['path'] = str(target)
    return prices, meta


def _as_non_neg_float(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return num


def _pick_rate(sources_seq, keys):
    """Return ``(value, found, invalid_key)`` from the first matching non-None key."""
    for key in keys:
        for obj in sources_seq:
            if isinstance(obj, dict) and key in obj and obj[key] is not None:
                val = _as_non_neg_float(obj[key])
                if val is None:
                    return None, True, key
                return val, True, None
    return 0.0, False, None


def _has_non_none_key(sources_seq, key):
    return any(isinstance(obj, dict) and obj.get(key) is not None for obj in sources_seq)


def _backend_unsupported_entry(reason, *, model_key=None, billing='cash'):
    entry = {
        'input': None,
        'cacheWrite': None,
        'cacheRead': None,
        'output': None,
        'effective_from': None,
        'public_price': False,
        'note': reason,
        'reference_only': None,
        'source': 'backend_catalog',
        'billing': billing,
        'unsupported_reason': reason,
    }
    if billing == 'subscription':
        entry['estimated'] = True
    if model_key:
        entry['model_key'] = model_key
    return entry


def convert_backend_pricing_card(card):
    """Convert one exported backend pricing card into the existing prices.json entry format.

    Only flat cards and whole-request input-threshold cards (``input_pricing_mode`` and
    matching ``output_pricing_mode`` both ``input_dependent`` with identical ``max_tokens``
    boundaries) are converted. Progressive tiers, output-independent tiers, ``2d_matrix``,
    and unknown modes emit an unpriced blocking entry (``input: None`` + reason) so
    supplement entries cannot silently take over.
    """
    if not isinstance(card, dict):
        return _backend_unsupported_entry('invalid backend pricing card')

    model_key = str(card.get('model_key') or '').strip() or None
    billing = 'subscription' if str(card.get('billing') or '').strip().lower() == 'subscription' else 'cash'

    pricing_mode = card.get('pricing_mode')
    if pricing_mode is not None and pricing_mode != 'standard':
        return _backend_unsupported_entry(
            f'unsupported pricing_mode: {pricing_mode}',
            model_key=model_key,
            billing=billing,
        )

    input_tiers = card.get('input_tiers')
    output_tiers = card.get('output_tiers')
    has_in_tiers = input_tiers is not None
    has_out_tiers = output_tiers is not None

    dual_cw = False
    converted_tiers = []
    if has_in_tiers:
        if not isinstance(input_tiers, list) or not input_tiers or not all(isinstance(t, dict) for t in input_tiers):
            return _backend_unsupported_entry('invalid input_tiers', model_key=model_key, billing=billing)
        in_mode = card.get('input_pricing_mode')
        if in_mode != 'input_dependent':
            return _backend_unsupported_entry(
                f"unsupported input_pricing_mode: {in_mode or 'progressive'}",
                model_key=model_key,
                billing=billing,
            )
        if has_out_tiers:
            if not isinstance(output_tiers, list) or not output_tiers or not all(isinstance(t, dict) for t in output_tiers):
                return _backend_unsupported_entry('invalid output_tiers', model_key=model_key, billing=billing)
            out_mode = card.get('output_pricing_mode')
            if out_mode != 'input_dependent':
                return _backend_unsupported_entry(
                    f"unsupported output_pricing_mode: {out_mode or 'progressive'}",
                    model_key=model_key,
                    billing=billing,
                )
            if len(output_tiers) != len(input_tiers):
                return _backend_unsupported_entry(
                    'mismatched input/output tier lengths',
                    model_key=model_key,
                    billing=billing,
                )
            if any(t_in.get('max_tokens') != t_out.get('max_tokens') for t_in, t_out in zip(input_tiers, output_tiers)):
                return _backend_unsupported_entry(
                    'mismatched input/output tier boundaries',
                    model_key=model_key,
                    billing=billing,
                )
        else:
            flat_out = _as_non_neg_float(card.get('output'))
            if flat_out is None:
                return _backend_unsupported_entry(
                    'missing output rate for tiered card',
                    model_key=model_key,
                    billing=billing,
                )

        prev_max = None
        for idx, t_in in enumerate(input_tiers):
            max_tok = t_in.get('max_tokens')
            if idx > 0:
                if isinstance(prev_max, bool) or not isinstance(prev_max, int) or prev_max < 0:
                    return _backend_unsupported_entry(
                        'invalid non-terminal tier max_tokens',
                        model_key=model_key,
                        billing=billing,
                    )
            if max_tok is not None:
                if isinstance(max_tok, bool) or not isinstance(max_tok, int) or max_tok < 0:
                    return _backend_unsupported_entry(
                        'invalid tier max_tokens',
                        model_key=model_key,
                        billing=billing,
                    )
                if prev_max is not None and max_tok <= prev_max:
                    return _backend_unsupported_entry(
                        'non-increasing tier max_tokens',
                        model_key=model_key,
                        billing=billing,
                    )

            in_rate = _as_non_neg_float(t_in.get('rate'))
            if in_rate is None:
                return _backend_unsupported_entry('invalid input tier rate', model_key=model_key, billing=billing)
            out_rate = (
                _as_non_neg_float(output_tiers[idx].get('rate'))
                if has_out_tiers
                else _as_non_neg_float(card.get('output'))
            )
            if out_rate is None:
                return _backend_unsupported_entry('invalid output tier rate', model_key=model_key, billing=billing)

            cr_rate, _, cr_bad = _pick_rate((card, t_in), ('cache_hit', 'cached_input', 'cache_read'))
            if cr_bad:
                return _backend_unsupported_entry(f'invalid {cr_bad} rate', model_key=model_key, billing=billing)
            has_1h = _has_non_none_key((t_in, card), 'cache_1h')
            has_5m = _has_non_none_key((t_in, card), 'cache_5m')
            if has_1h and has_5m:
                dual_cw = True
            cw_rate, _, cw_bad = _pick_rate((t_in, card), ('cache_1h', 'cache_5m'))
            if cw_bad:
                return _backend_unsupported_entry(f'invalid {cw_bad} rate', model_key=model_key, billing=billing)

            tier_item = {
                'input': in_rate,
                'cacheWrite': cw_rate,
                'cacheRead': cr_rate,
                'output': out_rate,
            }
            if idx == 0:
                base_rates = tier_item
            else:
                tier_item['from'] = prev_max + 1
                converted_tiers.append(tier_item)
            prev_max = max_tok
    else:
        if has_out_tiers and output_tiers:
            return _backend_unsupported_entry(
                'output_tiers without matching input_tiers',
                model_key=model_key,
                billing=billing,
            )
        in_rate = _as_non_neg_float(card.get('input'))
        out_rate = _as_non_neg_float(card.get('output'))
        if in_rate is None or out_rate is None:
            return _backend_unsupported_entry(
                'missing flat input/output rates',
                model_key=model_key,
                billing=billing,
            )
        cr_rate, _, cr_bad = _pick_rate((card,), ('cache_hit', 'cached_input', 'cache_read'))
        if cr_bad:
            return _backend_unsupported_entry(f'invalid {cr_bad} rate', model_key=model_key, billing=billing)
        has_1h = _has_non_none_key((card,), 'cache_1h')
        has_5m = _has_non_none_key((card,), 'cache_5m')
        if has_1h and has_5m:
            dual_cw = True
        cw_rate, _, cw_bad = _pick_rate((card,), ('cache_1h', 'cache_5m'))
        if cw_bad:
            return _backend_unsupported_entry(f'invalid {cw_bad} rate', model_key=model_key, billing=billing)
        base_rates = {
            'input': in_rate,
            'cacheWrite': cw_rate,
            'cacheRead': cr_rate,
            'output': out_rate,
        }

    is_peak = bool(card.get('peak_utc') or card.get('off_peak'))
    source_kind = card.get('source_kind') if isinstance(card.get('source_kind'), str) else None
    notional_ref = card.get('notional_ref') if isinstance(card.get('notional_ref'), str) else None
    is_estimated = bool(
        billing == 'subscription'
        or card.get('estimated') is True
        or notional_ref
        or source_kind == 'estimated'
    )

    notes = []
    if is_estimated:
        notes.append('估算')
    if is_peak:
        notes.append('峰谷分时卡，按峰价估算')

    entry = {
        **base_rates,
        'effective_from': None,
        'public_price': True,
        'note': '；'.join(notes) if notes else None,
        'source': 'backend_catalog',
        'billing': billing,
    }
    if converted_tiers:
        entry['tiers'] = converted_tiers
    if model_key:
        entry['model_key'] = model_key
    if is_peak:
        entry['peak_estimate'] = True
    if is_estimated:
        entry['estimated'] = True
    if source_kind:
        entry['source_kind'] = source_kind
    if notional_ref:
        entry['notional_ref'] = notional_ref
    if dual_cw:
        entry['cache_write_basis'] = '1h'
    return entry


def _entry_rate_signature(entry):
    tiers = tuple(
        (t.get('from'), t.get('input'), t.get('cacheWrite'), t.get('cacheRead'), t.get('output'))
        for t in (entry.get('tiers') or ())
    )
    return (
        entry.get('public_price'),
        entry.get('input'),
        entry.get('cacheWrite'),
        entry.get('cacheRead'),
        entry.get('output'),
        tiers,
    )


def convert_backend_pricing_snapshot(payload):
    """Convert a validated backend ``/api/v1/dalton/internal/model-pricing`` payload to catalog dict."""
    prices = {}
    exact_key_owners = set()
    unsupported_models = []
    seen_unsupported = set()

    for card in payload['models']:
        if not isinstance(card, dict):
            continue
        provider = str(card.get('provider') or '').strip()
        if not provider:
            continue
        entry = convert_backend_pricing_card(card)
        model_key = str(card.get('model_key') or '').strip()
        name_keys = []
        for raw_name in (model_key, card.get('model_id'), *(card.get('aliases') or [])):
            if isinstance(raw_name, str):
                cleaned = raw_name.strip()
                if cleaned and cleaned not in name_keys:
                    name_keys.append(cleaned)
        if entry.get('unsupported_reason'):
            label = model_key or (name_keys[0] if name_keys else provider)
            if label not in seen_unsupported:
                seen_unsupported.add(label)
                unsupported_models.append(label)

        for name in name_keys:
            key = (provider, name)
            is_exact = bool(model_key and name == model_key)
            if key not in prices:
                prices[key] = [entry]
                if is_exact:
                    exact_key_owners.add(key)
            elif is_exact and key not in exact_key_owners:
                prices[key] = [entry]
                exact_key_owners.add(key)
            elif key in exact_key_owners and not is_exact:
                continue
            elif _entry_rate_signature(prices[key][0]) != _entry_rate_signature(entry):
                reason = f'ambiguous backend pricing for {provider}/{name}'
                prices[key] = [_backend_unsupported_entry(reason, model_key=name)]
                if name not in seen_unsupported:
                    seen_unsupported.add(name)
                    unsupported_models.append(name)

    meta = {
        'schema_version': payload.get('schema_version'),
        'catalog_revision': payload.get('catalog_revision'),
        'generated_at': payload.get('generated_at'),
        'currency': str(payload.get('currency') or 'USD'),
        'unit': str(payload.get('unit') or 'per_1m_tokens'),
        'backend_entry_count': len(payload['models']),
        'unsupported_count': len(unsupported_models),
        'unsupported_models': unsupported_models,
    }
    return prices, meta


def merge_price_catalogs(backend_prices, supplement_prices):
    """Merge backend and supplement catalogs with backend entries strictly taking priority.

    Any supplement entry whose ``(provider, model)`` already resolves to a backend entry
    (including across provider aliases), or whose ``model_price_candidates`` hit an
    unsupported backend card's base name, is omitted so stale supplement rates can never
    override or bypass the backend catalog.
    """
    merged = {k: list(v) for k, v in (backend_prices or {}).items()}
    unsupported_backend_names = {
        mod
        for (_prov, mod), entries in (backend_prices or {}).items()
        if entries and entries[0].get('unsupported_reason')
    }
    for key, entries in (supplement_prices or {}).items():
        if key in merged:
            continue
        prov, mod = key
        if backend_prices and match_price_entry(backend_prices, prov, mod, strip_oauth=True) is not None:
            continue
        if unsupported_backend_names and any(
            cand in unsupported_backend_names
            for cand in model_price_candidates(mod, strip_oauth=True)
        ):
            continue
        merged[key] = list(entries)
    return merged


def load_effective_price_catalog(path=None, *, issue_fn=None):
    """Shared default price loader for ``prices`` and ``summary`` commands.

    - Explicit ``path`` (``--prices``): reads that file directly and skips the backend.
    - Default (``path is None``): fetches backend pricing when ``DALTON_BACKEND_URL`` and
      ``INTERNAL_SERVICE_TOKEN`` are set, placing converted backend entries ahead of the
      supplement catalog. On missing credentials or fetch failure, uses the supplement
      catalog only and records the issue visibly.
    """
    if path is not None:
        supplement_prices, supplement_meta = load_price_catalog(path, allow_empty=True)
        meta = dict(supplement_meta)
        meta.update({
            'source': 'explicit_file',
            'backend_ok': None,
            'backend_error': None,
            'catalog_revision': None,
            'generated_at': None,
            'supplement_entry_count': supplement_meta['entry_count'],
            'supplement_path': supplement_meta['path'],
        })
        return supplement_prices, meta

    supplement_prices, supplement_meta = load_price_catalog(None, allow_empty=True)
    base_url, token = sources.read_dalton_backend_config()

    if not base_url or not token:
        reason = '缺少 DALTON_BACKEND_URL 或 INTERNAL_SERVICE_TOKEN'
        if issue_fn is not None:
            issue_fn('dalton_pricing_unavailable', reason)
        meta = dict(supplement_meta)
        meta.update({
            'source': 'supplement_only',
            'backend_ok': False,
            'backend_error': reason,
            'schema_version': None,
            'catalog_revision': None,
            'generated_at': None,
            'supplement_entry_count': supplement_meta['entry_count'],
            'supplement_path': supplement_meta['path'],
            'pricing_issue': 'dalton_pricing_unavailable',
        })
        return supplement_prices, meta

    try:
        payload = sources.fetch_dalton_model_pricing(base_url, token)
        backend_prices, backend_meta = convert_backend_pricing_snapshot(payload)
    except sources.DALTON_REQUEST_ERRORS as exc:
        reason = sources.format_dalton_request_error(exc, token)
        if issue_fn is not None:
            issue_fn('dalton_pricing_fetch_failed', reason)
        meta = dict(supplement_meta)
        meta.update({
            'source': 'supplement_only',
            'backend_ok': False,
            'backend_error': reason,
            'schema_version': None,
            'catalog_revision': None,
            'generated_at': None,
            'supplement_entry_count': supplement_meta['entry_count'],
            'supplement_path': supplement_meta['path'],
            'pricing_issue': 'dalton_pricing_fetch_failed',
        })
        return supplement_prices, meta

    merged = merge_price_catalogs(backend_prices, supplement_prices)
    meta = dict(supplement_meta)
    meta.update({
        'source': 'backend',
        'backend_ok': True,
        'backend_error': None,
        'schema_version': backend_meta['schema_version'],
        'catalog_revision': backend_meta['catalog_revision'],
        'generated_at': backend_meta['generated_at'],
        'currency': backend_meta['currency'],
        'unit': backend_meta['unit'],
        'backend_entry_count': backend_meta['backend_entry_count'],
        'backend_unsupported_count': backend_meta['unsupported_count'],
        'backend_unsupported_models': backend_meta['unsupported_models'],
        'supplement_entry_count': supplement_meta['entry_count'],
        'supplement_path': supplement_meta['path'],
        'entry_count': len(merged),
    })
    return merged, meta


def load_prices(path=None):
    prices, _ = load_price_catalog(path)
    return prices


def load_price_override(workspace=None):
    """Load optional parameter override catalog under ``workspace`` (never raises on bad override)."""
    ws = DEFAULT_WORKSPACE_ROOT if workspace is None else Path(workspace)
    return price_schema.load_prices_override(ws)


def model_price_candidates(model, *, strip_oauth=True):
    """Return ordered model IDs to try when matching a catalog entry."""
    if not isinstance(model, str):
        return []
    text = model.strip()
    if not text:
        return []
    candidates = []

    def add(value):
        if value and value not in candidates:
            candidates.append(value)

    add(text)
    current = text
    if strip_oauth and current.endswith('-oauth'):
        current = current[:-len('-oauth')]
        add(current)
    for suffix in THINKING_SUFFIXES:
        if current.endswith(suffix):
            add(current[:-len(suffix)])
            break
    return candidates


def _date_for_timestamp(ts=None, as_date=None):
    if as_date:
        return str(as_date)[:10]
    if ts is not None:
        return dt.datetime.fromtimestamp(ts, sources.UTC).strftime('%Y-%m-%d')
    return dt.datetime.now(sources.UTC).strftime('%Y-%m-%d')


def _select_effective_entry(entry_or_list, target_date):
    if entry_or_list is None:
        return None
    if isinstance(entry_or_list, dict):
        eff = entry_or_list.get('effective_from')
        if eff and eff > target_date:
            return None
        return entry_or_list
    selected = None
    for item in entry_or_list:
        eff = item.get('effective_from') or ''
        if eff <= target_date:
            selected = item
    return selected


def match_price_entry(prices, provider, model, *, ts=None, as_date=None, strip_oauth=True):
    """Match the effective price entry for (provider, model) at target date."""
    target_date = _date_for_timestamp(ts=ts, as_date=as_date)
    provider_candidates = sources.provider_price_candidates(provider, model)

    model_candidates = model_price_candidates(model, strip_oauth=strip_oauth)
    if sources.is_bigmodel_coding_plan(provider) and isinstance(model, str):
        for cand in list(model_candidates):
            low = cand.lower()
            if low not in model_candidates:
                model_candidates.append(low)

    for mod in model_candidates:
        for prov in provider_candidates:
            raw = prices.get((prov, mod))
            picked = _select_effective_entry(raw, target_date)
            if picked is not None:
                return picked
    return None


def reported_cost(meta):
    c = (meta or {}).get('reported_cost_usd')
    return float(c) if isinstance(c, (int, float)) and not isinstance(c, bool) and math.isfinite(c) and c >= 0 else None


def _compute_usd_from_rate(rate, v):
    return sum(v[i] * rate[k] for i, k in enumerate(('input', 'cacheWrite', 'cacheRead', 'output'))) / 1e6


# A gateway-request without billing_parts may aggregate several model calls, so it is not one request.
SINGLE_REQUEST_UNITS = frozenset({'model-response', 'model-request'})


def _is_single_request_record(meta):
    if meta is None:
        return True
    unit = meta.get('unit')
    if unit in SINGLE_REQUEST_UNITS:
        return True
    if unit == 'model-invocation' and not meta.get('dalton_prod') and int(meta.get('calls', 1) or 1) <= 1:
        return True
    return False


def _compute_entry_usd(pr, v, meta=None):
    parts = (meta or {}).get('billing_parts')
    if parts and tuple(sum(p[i] for p in parts) for i in range(4)) == tuple(v):
        return sum(_compute_entry_usd(pr, p, {'unit': 'model-response'}) for p in parts)
    rate = pr
    if _is_single_request_record(meta):
        for tier in pr.get('tiers', []):
            if sum(v[:3]) >= tier['from']:
                rate = tier
    return _compute_usd_from_rate(rate, v)


def resolve_record_cost(override_prices, catalog_prices, provider, model, v, meta=None, ts=None):
    """Layered pricing lookup (single entry point for production and local records).

    - Production (``dalton_prod``): override -> app_cost -> bundled catalog -> unpriced.
    - Local sources: override -> bundled catalog -> provider_reported -> unpriced.

    Each catalog layer matches independently via ``match_price_entry`` (no cross-layer
    merge). Returns ``(cost_usd, unpriced_tokens, price_source, matched_entry)`` with
    raw unrounded USD values (rounding happens only at final rendering).
    """
    strip_oauth = bool((meta or {}).get('strip_oauth'))
    is_dalton = bool((meta or {}).get('dalton_prod'))
    total_tokens = sum(v)

    def _from_layer(prices, source):
        if not prices:
            return None
        entry = match_price_entry(prices, provider, model, ts=ts, strip_oauth=strip_oauth)
        if entry is None:
            return None
        if entry.get('public_price') is False:
            return None, total_tokens, source, entry
        return _compute_entry_usd(entry, v, meta=meta), 0, source, entry

    hit = _from_layer(override_prices, 'override')
    if hit:
        return hit

    if is_dalton and meta and meta.get('app_cost_usd') is not None:
        app_unpriced = int(meta.get('app_unpriced_tokens') or 0)
        return float(meta['app_cost_usd']), min(app_unpriced, total_tokens), 'app_cost', None

    hit = _from_layer(catalog_prices, 'catalog')
    if hit:
        return hit

    rep = reported_cost(meta)
    if rep is not None:
        return rep, 0, 'provider_reported', None

    return None, total_tokens, 'unpriced', None


def reference_cost_of(
    prices,
    provider,
    model,
    v,
    meta=None,
    ts=None,
    *,
    override_prices=None,
    matched_entry=None,
):
    entry = matched_entry
    if entry is None:
        _, _, _, entry = resolve_record_cost(
            override_prices,
            prices,
            provider,
            model,
            v,
            meta=meta,
            ts=ts,
        )
    if not entry or entry.get('public_price') is not False:
        return None, None, None
    ref = entry.get('reference_only')
    if not isinstance(ref, dict):
        return None, None, entry.get('note')
    usd = _compute_usd_from_rate(ref, v)
    return usd, ref.get('model'), entry.get('note')


def _is_estimated_price_entry(entry):
    if not entry:
        return False
    return bool(
        entry.get('estimated')
        or entry.get('peak_estimate')
        or ('估算' in str(entry.get('note') or ''))
    )


def window_result(records, now, days, prices, top=0, by_model=False, *, override_prices=None):
    cut = now - days * 86400
    groups = {}
    total = [0] * 4
    total_calls = 0
    known_cost = 0.0
    unpriced_tokens = 0
    units = collections.Counter()
    estimates = 0
    time_estimates = 0
    tier_unknown = 0
    reported = 0
    override_hit_models = set()
    app_cost_hit_models = set()
    unsupported_backend_models = set()
    peak_pricing_models = set()

    for r in records:
        if r['kind'] == 'dalton-prod' and r['meta'].get('window_days') is not None:
            if r['meta']['window_days'] != days:
                continue
        if not cut <= r['ts'] < now:
            continue
        provider, model = r['provider'], r['model']
        v = r['v']
        meta = r['meta']
        is_dalton = bool(
            r['kind'] == 'dalton-prod'
            or r['source'] == sources.DALTON_PROD_CHANNEL
            or meta.get('dalton_prod')
        )
        c, rec_unpriced, price_source, matched_entry = resolve_record_cost(
            override_prices, prices, provider, model, v, meta, ts=r['ts']
        )
        if meta.get('time_basis') == 'request-start':
            time_estimates += 1
        is_no_public = matched_entry is not None and c is None
        is_reported = price_source == 'provider_reported'
        reported += int(is_reported)
        if price_source == 'override':
            override_hit_models.add(model)
        elif price_source == 'app_cost':
            app_cost_hit_models.add(model)
        if matched_entry and matched_entry.get('unsupported_reason'):
            unsupported_backend_models.add(model)
        if matched_entry and matched_entry.get('peak_estimate'):
            peak_pricing_models.add(model)
        if (
            matched_entry
            and not is_no_public
            and matched_entry.get('tiers')
            and not _is_single_request_record(meta)
            and not meta.get('billing_parts')
        ):
            tier_unknown += 1

        key = (is_dalton if by_model else r['source'], provider, model)
        b = groups.setdefault(
            key,
            dict(
                source=set(),
                provider=provider,
                model=model,
                dalton_prod=is_dalton,
                records=0,
                calls=0,
                runs=0,
                v=[0] * 4,
                cost_usd=0.0,
                unpriced_tokens=0,
                app_unpriced_tokens=0,
                estimated_split_records=0,
                provider_reported_cost_records=0,
                units=collections.Counter(),
                price_sources=set(),
                no_public_price=False,
                unsupported_reason=None,
                reference_cost_usd=0.0,
                has_reference_cost=False,
                reference_model=None,
                price_note=None,
                price_estimated=False,
                _efforts={},
            ),
        )
        b['source'].add(r['source'])
        b['records'] += 1
        rec_calls = int(meta.get('calls', 1))
        rec_runs = int(meta.get('runs', 0))
        b['calls'] += rec_calls
        total_calls += rec_calls
        b['runs'] += rec_runs
        b['provider_reported_cost_records'] += int(is_reported)
        b['units'][meta.get('unit', 'unknown')] += 1
        b['price_sources'].add(price_source)
        if _is_estimated_price_entry(matched_entry):
            b['price_estimated'] = True
        if matched_entry and matched_entry.get('unsupported_reason') and not b['unsupported_reason']:
            b['unsupported_reason'] = matched_entry['unsupported_reason']
        if price_source == 'app_cost' and rec_unpriced:
            b['app_unpriced_tokens'] += rec_unpriced
        for i in range(4):
            b['v'][i] += v[i]
            total[i] += v[i]
        ref_usd = None
        ref_model = None
        ref_note = None
        if c is None:
            b['unpriced_tokens'] += rec_unpriced
            unpriced_tokens += rec_unpriced
            if is_no_public:
                b['no_public_price'] = True
                ref_usd, ref_model, ref_note = reference_cost_of(
                    prices,
                    provider,
                    model,
                    v,
                    meta,
                    ts=r['ts'],
                    override_prices=override_prices,
                    matched_entry=matched_entry,
                )
                if ref_usd is not None:
                    b['reference_cost_usd'] += ref_usd
                    b['has_reference_cost'] = True
                    b['reference_model'] = ref_model
                if ref_note:
                    b['price_note'] = ref_note
        else:
            b['cost_usd'] += c
            known_cost += c
            if rec_unpriced:
                b['unpriced_tokens'] += rec_unpriced
                unpriced_tokens += rec_unpriced
        if meta.get('estimated'):
            b['estimated_split_records'] += 1
            estimates += 1
        units[meta.get('unit', 'unknown')] += 1

        # Preserve per-effort display breakdown inside local Antigravity rows
        # without splitting the row or changing legacy row/total rounding.
        rec_effort = meta.get('effort') or None
        if not is_dalton and (
            rec_effort is not None
            or provider == 'antigravity-cli-gateway'
            or 'agy' in str(r['source']).lower()
        ):
            eb_key = rec_effort if rec_effort else 'unknown'
            eb = b['_efforts'].setdefault(
                eb_key,
                dict(
                    effort=eb_key,
                    records=0,
                    calls=0,
                    runs=0,
                    v=[0] * 4,
                    cost_usd=0.0,
                    has_cost=False,
                    unpriced_tokens=0,
                    no_public_price=False,
                    reference_cost_usd=0.0,
                    has_reference_cost=False,
                    reference_model=None,
                    price_note=None,
                ),
            )
            eb['records'] += 1
            eb['calls'] += rec_calls
            eb['runs'] += rec_runs
            for i in range(4):
                eb['v'][i] += v[i]
            if c is None:
                eb['unpriced_tokens'] += sum(v)
                if is_no_public:
                    eb['no_public_price'] = True
                    if ref_usd is not None:
                        eb['reference_cost_usd'] += ref_usd
                        eb['has_reference_cost'] = True
                        eb['reference_model'] = ref_model
                    if ref_note:
                        eb['price_note'] = ref_note
            else:
                eb['cost_usd'] += c
                eb['has_cost'] = True

    rows = []
    for b in groups.values():
        v = b.pop('v')
        has_ref = b.pop('has_reference_cost')
        raw_efforts = b.pop('_efforts')
        b['source'] = '|'.join(sorted(b['source']))
        b['price_sources'] = sorted(b['price_sources'])
        b.update(dict(zip(('fresh', 'cache_write', 'cache_read', 'output'), v)))
        b['tokens'] = sum(v)
        b['priced_cost_usd'] = b['cost_usd']
        b['cost_usd'] = None if b['unpriced_tokens'] == b['tokens'] else b['priced_cost_usd']
        b['reference_cost_usd'] = b['reference_cost_usd'] if has_ref else None
        if b['cost_usd'] is None:
            b['cost_basis'] = 'unpriced'
        elif b['provider_reported_cost_records'] == b['records']:
            b['cost_basis'] = 'provider-reported'
        elif b['price_sources'] == ['app_cost']:
            b['cost_basis'] = 'app-recorded-cost'
        else:
            b['cost_basis'] = 'current-catalog-estimate'
        b['estimated_split'] = b['estimated_split_records'] > 0
        if raw_efforts:
            effort_breakdown = {}
            for eb_key, eb in raw_efforts.items():
                ev = eb['v']
                eb_tokens = sum(ev)
                eb_cost = eb['cost_usd'] if (eb['has_cost'] and eb['unpriced_tokens'] != eb_tokens) else None
                eb_ref = eb['reference_cost_usd'] if eb['has_reference_cost'] else None
                effort_breakdown[eb_key] = dict(
                    effort=eb_key,
                    records=eb['records'],
                    calls=eb['calls'],
                    runs=eb['runs'],
                    fresh=ev[0],
                    cache_write=ev[1],
                    cache_read=ev[2],
                    output=ev[3],
                    total_tokens=eb_tokens,
                    prompt_tokens=ev[0] + ev[1] + ev[2],
                    cost_usd=eb_cost,
                    unpriced_tokens=eb['unpriced_tokens'],
                    no_public_price=eb['no_public_price'],
                    reference_cost_usd=eb_ref,
                    reference_model=eb['reference_model'],
                    price_note=eb['price_note'],
                )
            b['effort_breakdown'] = effort_breakdown
        rows.append(b)

    rows.sort(key=lambda r: (-(r['cost_usd'] if r['cost_usd'] is not None else -1), -r['tokens']))
    return dict(
        days=days,
        **{
            'from': dt.datetime.fromtimestamp(cut, sources.UTC).isoformat(),
            'to': dt.datetime.fromtimestamp(now, sources.UTC).isoformat(),
        },
        rows=rows[:top] if top else rows,
        row_count=len(rows),
        totals=dict(
            zip(('fresh', 'cache_write', 'cache_read', 'output'), total),
            tokens=sum(total),
            records=sum(units.values()),
            calls=total_calls,
            units=units,
            priced_cost_usd=known_cost,
            unpriced_tokens=unpriced_tokens,
            estimated_split_records=estimates,
            cost_complete=unpriced_tokens == 0,
            cost_basis='current-catalog-estimate',
            request_start_time_records=time_estimates,
            tier_context_unknown_records=tier_unknown,
            provider_reported_cost_records=reported,
            override_models=sorted(override_hit_models),
            app_cost_models=sorted(app_cost_hit_models),
            unsupported_backend_models=sorted(unsupported_backend_models),
            peak_pricing_models=sorted(peak_pricing_models),
        ),
    )


def gather(args):
    now = sources.timestamp(args.as_of) if args.as_of else dt.datetime.now(sources.UTC).timestamp()
    if now is None:
        raise ValueError('--as-of must be an ISO timestamp')
    windows = [float(w) for w in (args.days or args.windows).split(',')]
    if not windows or any(not math.isfinite(w) or w <= 0 for w in windows):
        raise ValueError('windows must be positive finite days')
    split = tuple(float(x) for x in args.split.split(','))
    if len(split) != 3 or any(not math.isfinite(x) or x < 0 for x in split) or abs(sum(split) - 1) > 1e-6:
        raise ValueError('--split needs 3 non-negative ratios summing to 1')
    cut = now - max(windows) * 86400
    # Adjacent evidence resolves requests crossing a reporting boundary; final
    # output uses [cut, now), independently of scan time or ledger retention.
    e = sources.Evidence(cut - 86400, now + 86400 if args.as_of else now)
    sorted_windows = sorted(set(windows))

    if args.cmd == 'collect-broker':
        sources.scan_agy(e)
        scan_muse(e)
        sources.scan_gateway(e, 'claude-gateway', split)
        sources.scan_gateway(e, 'agy-gateway', split)
        scan_grok(e)
        if not args.no_ledger:
            sources.persist(e, args.ledger, hydrate=False)
        e.since, e.until = cut, now
        return e, sorted_windows

    cache = None if args.no_ledger or args.no_cache else args.ledger + '.scan-cache.sqlite'
    for kind, src in [('rollout-openclaw', 'openclaw'), ('rollout-manual', 'codex-cli(手动)')]:
        sources.cached_scan(e, lambda x, k=kind, s=src: sources.scan_rollouts(x, [(k, s)]), [kind], cache)
    sources.cached_scan(e, scan_compactions, ['rollout-openclaw', 'rollout-manual'], cache)
    sources.cached_scan(e, sources.scan_claude, ['claude'], cache)
    sources.scan_gateway(e, 'claude-gateway', split)
    sources.scan_gateway(e, 'agy-gateway', split)
    sources.cached_scan(e, lambda x: sources.scan_trajectories(x, include_files=False), ['trajectory-db'], cache)
    sources.cached_scan(e, lambda x: sources.scan_trajectories(x, include_db=False), ['trajectory-file'], cache)
    sources.scan_agy(e)
    scan_muse(e)
    sources.cached_scan(e, scan_zcode, ['zcode-db', 'zcode-rollout'], cache)
    scan_grok(e)
    scan_codex_devloop(e)
    if not args.no_ledger:
        sources.persist(e, args.ledger, hydrate=True)
    e.since, e.until = cut, now

    for w in sorted_windows:
        sources.scan_dalton_prod(
            e,
            window_days=w,
            window_since=now - w * 86400,
            window_until=now,
        )
    return e, sorted_windows


def render(out):
    lines = []
    for w in out['windows']:
        lines.append('%gD  %s → %s' % (w['days'], w['from'], w['to']))
        lines.append('source | provider/model | records | fresh | cacheW | cacheR | output | estimated USD')
        for r in w['rows']:
            cost_disp = 'n/a' if r['cost_usd'] is None else '%.4f' % r['cost_usd']
            lines.append(
                '%s | %s/%s | %s | %s | %s | %s | %s | %s'
                % (r['source'], r['provider'], r['model'], r['records'], r['fresh'], r['cache_write'], r['cache_read'], r['output'], cost_disp)
            )
        t = w['totals']
        lines.append('TOTAL (all %d rows): %s tokens, priced estimate $%.4f, unpriced %s tokens' % (w['row_count'], t['tokens'], t['priced_cost_usd'], t['unpriced_tokens']))
        lines.append('')
    dp = out.get('dalton_prod') or {}
    if not dp.get('ok'):
        lines.append('Dalton 生产用量读取失败：%s' % (dp.get('error') or '未知错误'))
    pc = out.get('price_catalog') or {}
    if pc.get('backend_ok') is False:
        lines.append('未能读取后端价格（%s），当前仅使用补充表/覆盖层。' % (pc.get('backend_error') or '未知错误'))
    lines.append('Coverage: %s; %d unresolved aggregate observations excluded (may overlap counted records).' % (out['coverage']['status'], out['coverage']['unresolved_aggregate_records']))
    for k, v in out['coverage'].get('missing_sources', {}).items():
        lines.append('~ %s: %s' % (k, v))
    for k, v in out['coverage']['issues'].items():
        lines.append('! %s: %s' % (k, v))
    lines.extend(NOTES)
    return '\n'.join(lines)


def command(args):
    if args.cmd == 'prices':
        pricing_issues = []
        prices, catalog_meta = load_effective_price_catalog(
            args.prices,
            issue_fn=lambda code, detail: pricing_issues.append((code, detail)),
        )
        out = {
            'ok': True,
            'version': VERSION,
            'basis': 'current-catalog-estimate',
            'price_catalog': catalog_meta,
            'prices': {p + '/' + m: c for (p, m), c in sorted(prices.items())},
        }
        if pricing_issues:
            out['issues'] = dict(collections.Counter(code for code, _ in pricing_issues))
    elif args.cmd == 'self-test':
        suite = unittest.defaultTestLoader.discover(str(Path(__file__).parent), pattern='test*.py')
        import io
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
        out = {
            'ok': result.wasSuccessful() and result.testsRun > 0,
            'version': VERSION,
            'tests_run': result.testsRun,
            'detail': stream.getvalue(),
            'hint': 'self-test validates accounting fixtures; run summary to inspect actual source coverage',
        }
    else:
        e, windows = gather(args)
        if args.cmd == 'collect-broker':
            out = {
                'ok': True,
                'version': VERSION,
                'observations': len(e.records),
                'issues': dict(e.issues),
                'inventory': e.inventory,
                'missing_sources': dict(sorted(e.missing_sources.items())),
            }
        else:
            prices, catalog_meta = load_effective_price_catalog(args.prices, issue_fn=e.issue)
            override_prices, override_meta = load_price_override()
            catalog_meta = dict(catalog_meta)
            catalog_meta['override_applied'] = override_meta['override_applied']
            catalog_meta['override_warning'] = override_meta['override_warning']
            catalog_meta['override_rel_path'] = override_meta['override_rel_path']
            catalog_meta['override_entry_count'] = override_meta['entry_count']
            if override_meta.get('effective_notes'):
                merged_notes = list(catalog_meta.get('effective_notes') or [])
                for note in override_meta['effective_notes']:
                    if note not in merged_notes:
                        merged_notes.append(note)
                catalog_meta['effective_notes'] = merged_notes
            records, held = sources.reconcile(e)
            records = [r for r in records if e.since <= r['ts'] < e.until]
            held = [r for r in held if e.since <= r['ts'] < e.until]
            antigravity_series = (
                e.antigravity_series
                if isinstance(e.antigravity_series, list) and e.antigravity_series
                else sources.load_antigravity_series_catalog()
            )
            windows_out = [
                window_result(
                    records,
                    e.until,
                    w,
                    prices,
                    args.top,
                    args.by_model,
                    override_prices=override_prices,
                )
                for w in windows
            ]
            seen_unsupported = set()
            for w in windows_out:
                for model_name in w['totals'].get('unsupported_backend_models') or ():
                    if model_name not in seen_unsupported:
                        seen_unsupported.add(model_name)
                        e.issue('backend_pricing_unsupported_card', model_name)
            out = {
                'ok': True,
                'version': VERSION,
                'generated_at': dt.datetime.fromtimestamp(e.until, sources.UTC).isoformat(),
                'price_catalog': catalog_meta,
                'antigravity_series': antigravity_series,
                'dalton_prod': e.dalton_prod or {'ok': False, 'error': 'not queried', 'models': 0, 'runs': 0, 'calls': 0},
                'windows': windows_out,
                'coverage': {
                    'status': 'partial' if e.issues or held or any(v == 0 for v in e.inventory.values()) else 'local-observations-only',
                    'complete': False,
                    'inventory': e.inventory,
                    'issues': dict(sorted(e.issues.items())),
                    'examples': e.examples,
                    'stats': dict(e.stats),
                    'missing_sources': dict(sorted(e.missing_sources.items())),
                    'unresolved_aggregate_records': len(held),
                    'unresolved_aggregate_tokens_not_additive': sum(sum(r['v']) for r in held),
                },
                'notes': NOTES,
            }
            if args.audit_records:
                target = Path(args.audit_records).expanduser()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps({'included': records, 'unresolved': held}, ensure_ascii=False, separators=(',', ':')))
                os.chmod(target, 0o600)
    print(json.dumps(out, ensure_ascii=False, indent=1) if args.json or args.cmd != 'summary' else render(out))
    return 0 if out['ok'] else 1


def main():
    p = argparse.ArgumentParser(description='Reconciled local + Dalton model usage and explicitly estimated cost')
    p.add_argument('--version', action='version', version=VERSION)
    p.add_argument('--prices', default=None)
    sub = p.add_subparsers(dest='cmd')
    for name in ('summary', 'collect-broker'):
        s = sub.add_parser(name)
        s.add_argument('--windows', default='1,7,30')
        s.add_argument('--days')
        s.add_argument('--as-of')
        s.add_argument('--split', default=','.join(map(str, DEFAULT_SPLIT)))
        s.add_argument('--ledger', default=default_ledger_path())
        s.add_argument('--no-ledger', action='store_true')
        s.add_argument('--no-cache', action='store_true')
        s.add_argument('--top', type=int, default=0)
        s.add_argument('--by-model', action='store_true')
        s.add_argument('--audit-records')
    sub.add_parser('prices')
    sub.add_parser('self-test')
    argv = [a for a in sys.argv[1:] if a != '--json']
    use_json = '--json' in sys.argv
    if not argv or (not any(a in argv for a in ('summary', 'prices', 'self-test', 'collect-broker', '--help', '-h', '--version'))):
        argv += ['summary']
    args = p.parse_args(argv)
    args.json = use_json
    if getattr(args, 'top', 0) < 0:
        raise ValueError('--top must be non-negative')
    return command(args)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(0)
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as error:
        print(json.dumps({'ok': False, 'error': str(error), 'hint': 'Check source readability/schema and CLI arguments. A failed source is not a successful zero-usage report.'}, ensure_ascii=False))
        sys.exit(1)
