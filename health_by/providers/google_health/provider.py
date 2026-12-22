"""Google Health provider：OAuth + 30 类数据抓取 + 翻译。"""

from __future__ import annotations

from health_by.i18n import t


from dataclasses import dataclass, field
import threading
from typing import Callable

from ...config import env_value
from ...util import parse_iso, shift_iso, utc_now_iso
from ..base import Provider, ProviderAuthError, ProviderError, RawDay
from . import client as gh_client
from .registry import ALL_JOBS, ECG_DAYS, TREND_DAYS, Job
from .translate import translate_payload


@dataclass
class _FetchSlot:
    lock: threading.Lock = field(default_factory=threading.Lock)
    done: bool = False
    value: dict | None = None
    error: tuple[str, int | None] | None = None


class BatchFetchContext:
    """多日批次共享抓取上下文：单飞去重元数据、14 天趋势分块与 90 天 ECG 窗口。"""

    provider_name = "google-health"

    def __init__(self, dates: list[str], *, trend_days: int = TREND_DAYS, ecg_days: int = ECG_DAYS):
        unique_dates = sorted(dict.fromkeys(d for d in dates if d))
        self.dates = unique_dates
        self.min_date = unique_dates[0] if unique_dates else ""
        self.max_date = unique_dates[-1] if unique_dates else ""
        self.ecg_start = shift_iso(self.min_date, -(ecg_days - 1) - 1) if self.min_date else ""
        self.ecg_end = shift_iso(self.max_date, 1) if self.max_date else ""
        self._trend_windows: dict[str, tuple[str, str]] = {}
        self.trend_chunks: list[tuple[str, str]] = []
        self._build_trend_chunks(unique_dates, trend_days)
        self._guard = threading.Lock()
        self._slots: dict[tuple, _FetchSlot] = {}

    def _build_trend_chunks(self, sorted_dates: list[str], trend_days: int) -> None:
        if not sorted_dates:
            return
        chunk_dates: list[str] = [sorted_dates[0]]
        chunk_start_dt = parse_iso(sorted_dates[0])
        for date in sorted_dates[1:]:
            if (parse_iso(date) - chunk_start_dt).days < trend_days:
                chunk_dates.append(date)
            else:
                self._register_chunk(chunk_dates)
                chunk_dates = [date]
                chunk_start_dt = parse_iso(date)
        self._register_chunk(chunk_dates)

    def _register_chunk(self, chunk_dates: list[str]) -> None:
        window = (chunk_dates[0], shift_iso(chunk_dates[-1], 1))
        self.trend_chunks.append(window)
        for date in chunk_dates:
            self._trend_windows[date] = window

    def trend_window_for(self, date: str) -> tuple[str, str] | None:
        return self._trend_windows.get(date)

    def get_or_fetch(self, cache_key: tuple, fetcher: Callable[[], dict]) -> dict:
        with self._guard:
            slot = self._slots.get(cache_key)
            if slot is None:
                slot = _FetchSlot()
                self._slots[cache_key] = slot
        with slot.lock:
            if not slot.done:
                try:
                    slot.value = fetcher()
                except ProviderAuthError:
                    # 授权失效绝不缓存，让批次立即中止。
                    raise
                except ProviderError as exc:
                    slot.error = (str(exc), exc.status)
                    slot.done = True
                else:
                    slot.done = True
            if slot.error is not None:
                message, status = slot.error
                raise ProviderError(message, status=status)
            assert slot.value is not None
            return slot.value


class GoogleHealthProvider(Provider):
    name = "google-health"
    display_name = "Google Health"
    auth_kind = "oauth"

    def __init__(self, pace_ms: int | None = None):
        if pace_ms is None:
            pace_ms = int(env_value("PACE_MS", gh_client.DEFAULT_PACE_MS))
        self._pace_ms = max(0, pace_ms)
        # 多天并发时所有线程共享同一节奏，整体仍保持在 <5 req/s
        self._pacer = gh_client.Pacer(self._pace_ms)

    # ---------- OAuth ----------

    def new_pkce(self) -> tuple[str, str]:
        return gh_client.create_pkce()

    def auth_status(self, credentials: dict | None) -> dict:
        credentials = credentials or {}
        tokens = credentials.get("tokens") or {}
        return {
            "configured": bool(credentials.get("client_id") and credentials.get("client_secret")),
            "connected": bool(tokens.get("refresh_token") or tokens.get("access_token")),
            "needs_reconnect": bool(credentials.get("needs_reconnect")),
            "client_id": credentials.get("client_id") or "",
            "redirect_uri": credentials.get("redirect_uri") or "",
        }

    def build_auth_url(self, *, credentials: dict, redirect_uri: str, state: str, code_challenge: str) -> str:
        return gh_client.build_auth_url(credentials["client_id"], redirect_uri, state, code_challenge)

    def exchange_code(
        self, *, credentials: dict, redirect_uri: str, code: str, code_verifier: str, http
    ) -> dict:
        return gh_client.exchange_code(
            http,
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
            redirect_uri=redirect_uri,
            code=code,
            code_verifier=code_verifier,
        )

    def refresh(self, *, credentials: dict, http) -> dict:
        tokens = credentials.get("tokens") or {}
        refresh_token = tokens.get("refresh_token")
        if not refresh_token:
            raise ProviderAuthError(t('server.providers.google_health.provider.refresh.e749febd6'))
        return gh_client.refresh_tokens(
            http,
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
            refresh_token=refresh_token,
        )

    def revoke(self, *, credentials: dict, http) -> None:
        tokens = credentials.get("tokens") or {}
        token = tokens.get("refresh_token") or tokens.get("access_token")
        if not token:
            return
        try:
            gh_client.revoke_token(http, token)
        except Exception:  # noqa: BLE001 — 吊销尽力而为，失败不影响本地断开
            pass

    # ---------- 数据 ----------

    def create_batch_context(self, dates: list[str]) -> BatchFetchContext | None:
        unique_dates = list(dict.fromkeys(d for d in dates if d))
        if len(unique_dates) <= 1:
            return None
        return BatchFetchContext(unique_dates)

    def fetch_raw(
        self,
        date: str,
        *,
        credentials: dict | None = None,
        http=None,
        on_progress=None,
        batch_context: BatchFetchContext | None = None,
    ) -> RawDay:
        access_token = ((credentials or {}).get("tokens") or {}).get("access_token")
        if not access_token:
            raise ProviderAuthError(t('server.providers.google_health.provider.fetch_raw.6629cd2d4'))
        client = gh_client.GoogleHealthClient(http, pace_ms=self._pace_ms, pacer=self._pacer)

        trend_start = shift_iso(date, -(TREND_DAYS - 1))
        day_after = shift_iso(date, 1)
        ecg_start = shift_iso(date, -(ECG_DAYS - 1))

        payload: dict = {}
        errors: list[dict] = []
        total = len(ALL_JOBS)
        for completed, job in enumerate(ALL_JOBS, start=1):
            try:
                payload[job.key] = self._fetch_job(
                    client,
                    access_token,
                    job,
                    date,
                    trend_start,
                    day_after,
                    ecg_start,
                    batch_context=batch_context,
                )
            except ProviderAuthError:
                raise
            except ProviderError as exc:
                errors.append({"key": job.key, "message": str(exc), "status": exc.status})
            if on_progress is not None:
                on_progress(completed, total, job.key)
        return RawDay(
            date=date,
            source=self.name,
            generated_at=utc_now_iso(),
            payload=payload,
            errors=errors,
            stats={"total": total, "succeeded": total - len(errors)},
        )

    def _fetch_job(
        self,
        client: gh_client.GoogleHealthClient,
        token: str,
        job: Job,
        date: str,
        trend_start: str,
        day_after: str,
        ecg_start: str,
        *,
        batch_context: BatchFetchContext | None = None,
    ) -> dict:
        if job.kind == "meta":
            if batch_context is not None:
                return batch_context.get_or_fetch(
                    ("meta", job.key),
                    lambda: client.get(job.path, token, params=job.params or None),
                )
            return client.get(job.path, token, params=job.params or None)
        if job.kind == "rollup":
            if batch_context is not None:
                chunk_window = batch_context.trend_window_for(date)
                if chunk_window is not None:
                    window_start, window_end = chunk_window
                    return batch_context.get_or_fetch(
                        ("rollup", job.key, window_start, window_end),
                        lambda: client.daily_rollup(token, job.dtype, window_start, window_end),
                    )
            return client.daily_rollup(token, job.dtype, trend_start, day_after)
        if job.kind == "intraday":
            return client.list_data(token, job.dtype, job.record, date, day_after, family=job.family, op="list")
        if job.window == "ecg":
            # ECG 的 Google Health 过滤条件仅支持 `>=` UTC 下界；下界提前 1 天覆盖 UTC+01..UTC+14 偏移，
            # 当地日历上下界 [ecg_start, date] 由翻译层按每条记录的 startUtcOffset 精确裁切。
            if batch_context is not None and batch_context.ecg_start:
                window_start = batch_context.ecg_start
                window_end = batch_context.ecg_end
                return batch_context.get_or_fetch(
                    ("ecg", job.key),
                    lambda: client.list_data(
                        token,
                        job.dtype,
                        job.record,
                        window_start,
                        window_end,
                        family=job.family,
                        op=job.op,
                        page_size=job.page_size,
                    ),
                )
            window_start = shift_iso(ecg_start, -1)
            window_end = day_after
        else:
            if batch_context is not None:
                chunk_window = batch_context.trend_window_for(date)
                if chunk_window is not None:
                    window_start, window_end = chunk_window
                    return batch_context.get_or_fetch(
                        ("records", job.key, window_start, window_end),
                        lambda: client.list_data(
                            token,
                            job.dtype,
                            job.record,
                            window_start,
                            window_end,
                            family=job.family,
                            op=job.op,
                            page_size=job.page_size,
                        ),
                    )
            window_start = trend_start
            window_end = day_after
        return client.list_data(
            token,
            job.dtype,
            job.record,
            window_start,
            window_end,
            family=job.family,
            op=job.op,
            page_size=job.page_size,
        )

    def translate(self, raw: RawDay):
        return translate_payload(raw)
