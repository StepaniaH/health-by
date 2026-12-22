"""HTTP API 测试（TestClient，合成测试数据源，完全离线）。"""

from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from health_by import storage
from health_by.api.app import create_app
from health_by.util import shift_iso

DAY = "2026-06-15"


@pytest.fixture
def app(synthetic_cfg):
    application = create_app(synthetic_cfg)
    yield application
    application.state.engine.shutdown()
    application.state.engine.close()
    application.state.conn.close()


@pytest.fixture
def client(app):
    # 数据由测试显式同步；启动行为另用 lifespan 测试覆盖。
    return TestClient(app)


def seed(app, dates=None) -> None:
    app.state.engine.sync_days(dates or [DAY])


# ---------- 状态 ----------


def test_health(client):
    payload = client.get("/api/v1/health").json()
    assert payload["status"] == "ok"
    assert payload["version"]


def test_fresh_product_startup_has_only_google_source_and_no_generated_data(
    tmp_cfg, product_provider_defaults, monkeypatch,
):
    from health_by.providers import available_providers, get_provider

    assert product_provider_defaults == "google-health"
    assert available_providers() == ["google-health"]

    def unexpected_fetch(*args, **kwargs):
        pytest.fail("Opening an empty dashboard must not fetch or generate data")

    monkeypatch.setattr(get_provider("google-health"), "fetch_raw", unexpected_fetch)
    application = create_app(tmp_cfg)
    assert storage.get_setting(application.state.conn, "provider") is None
    with TestClient(application) as api:
        status = api.get("/api/v1/status").json()
        assert status["provider"]["provider"] == "google-health"
        assert status["days_stored"] == 0
        assert status["latest_date"] is None
        assert api.get("/api/v1/settings").json()["provider"] == "google-health"
        assert api.get("/api/v1/summary").status_code == 404
        assert api.post("/api/v1/demo/seed", json={"days": 30}).status_code == 404
        assert api.post("/api/v1/settings", json={"provider": "demo"}).status_code == 400
        assert storage.count_days(application.state.conn) == 0
        for lang in ("zh", "en"):
            settings = api.get(f"/settings?lang={lang}").text
            assert 'id="gh-client-id"' in settings
            for retired in ('id="provider-row"', 'id="save-provider"', 'id="seed-demo"', 'id="demo-note"'):
                assert retired not in settings


def test_status_reports_the_configured_source(client):
    payload = client.get("/api/v1/status").json()
    assert payload["provider"]["provider"] == "synthetic"
    assert payload["goals"]["steps"] == 8000


def test_coverage_api_is_read_only_and_uses_embedded_dates(app, client):
    import json
    from devtools.sample_payload import civil_date

    app.state.conn.execute("INSERT INTO raw_days VALUES (?, 'synthetic', '', ?)", (DAY, json.dumps({
        "hrvRaw": {"dataPoints": [{"dailyHeartRateVariability": {"date": civil_date(shift_iso(DAY, -1))}}]},
    })))
    result = client.get("/api/v1/coverage").json()
    assert result == {"raw_days": 1, "normalized_days": 0, "missing": [shift_iso(DAY, -1)], "missing_count": 1}
    assert storage.count_days(app.state.conn) == 0


def test_coverage_cache_refreshes_after_local_and_other_connection_writes(app, client, monkeypatch):
    import importlib
    import json
    from health_by.db import connect
    from devtools.sample_payload import civil_date

    api = importlib.import_module("health_by.api.app")
    original = api.raw_coverage
    scans = []
    def counted(conn):
        scans.append(1)
        return original(conn)
    monkeypatch.setattr(api, "raw_coverage", counted)
    assert client.get("/api/v1/coverage").json()["raw_days"] == 0
    assert client.get("/api/v1/coverage").json()["raw_days"] == 0
    assert len(scans) == 1
    seed(app)
    summary = client.get("/api/v1/summary", params={"date": DAY}).json()
    assert client.get("/api/v1/coverage").json()["normalized_days"] == 1
    assert summary["day"]["coverage"]["normalized_days"] == 1
    assert len(scans) == 2
    other = connect(app.state.cfg.db_path)
    try:
        other.execute("INSERT INTO raw_days VALUES (?, 'synthetic', '', ?)", ("2024-01-01", json.dumps({
            "hrvRaw": {"dataPoints": [{"dailyHeartRateVariability": {"date": civil_date("2024-01-01")}}]},
        })))
        other.commit()
    finally:
        other.close()
    assert "2024-01-01" in client.get("/api/v1/coverage").json()["missing"]
    assert len(scans) == 3
    app.state.conn.execute("DELETE FROM raw_days")
    assert client.get("/api/v1/coverage").json()["raw_days"] == 0
    app.state.conn.rollback()
    assert "2024-01-01" in client.get("/api/v1/coverage").json()["missing"]
    assert len(scans) == 5


# ---------- 数据 ----------


def test_summary_404_before_data(client):
    response = client.get("/api/v1/summary", params={"date": DAY})
    assert response.status_code == 404


def test_summary_after_seed(app, client):
    seed(app)
    payload = client.get("/api/v1/summary", params={"date": DAY}).json()
    assert payload["date"] == DAY
    assert payload["day"]["date"] == DAY
    assert isinstance(payload["trends"], list) and payload["trends"]
    assert "headline" in payload["analysis"]
    coverage = client.get("/api/v1/coverage").json()
    assert {key: payload["day"]["coverage"][key] for key in coverage} == coverage
    assert "endpoint_count" in payload["day"]["coverage"]


def test_summary_defaults_to_latest(app, client):
    seed(app, ["2026-06-14", DAY])
    payload = client.get("/api/v1/summary").json()
    assert payload["date"] == DAY


def test_summary_invalid_date(client):
    assert client.get("/api/v1/summary", params={"date": "not-a-date"}).status_code == 400


def test_summary_and_insights_use_the_same_full_baseline_but_keep_short_chart_trends(app, client):
    """通过真实取数路径核对基线，不能给两个纯函数喂同一数组代替接口测试。"""
    from health_by import metrics
    from health_by.insights import SUMMARY_TREND_DAYS
    from health_by.models import DaySnapshot, HeartDay
    from health_by.providers.base import RawDay

    for index in range(30):
        day = DaySnapshot(
            shift_iso(DAY, index - 29),
            "synthetic",
            "2026-06-15T00:00:00Z",
            heart=HeartDay(
                resting_hr=60 if index < 16 else (40 if index % 2 == 0 else 80),
                hrv_ms=40 if index < 16 else (10 if index % 2 == 0 else 70),
            ),
        )
        storage.store_day(app.state.conn, day, RawDay(day.date, day.source, day.generated_at, {}))

    summary_response = client.get("/api/v1/summary", params={"date": DAY})
    insights_response = client.get("/api/v1/insights", params={"date": DAY})
    assert summary_response.status_code == insights_response.status_code == 200
    summary = summary_response.json()
    recovery = insights_response.json()["recovery"]
    for key, recovery_key, expected in (
        ("resting_hr", "rhr_baseline", 60),
        ("hrv_ms", "hrv_baseline", 40),
    ):
        comparison = summary["analysis"]["comparisons"][key]
        assert comparison["baseline"] == recovery[recovery_key] == expected
        assert comparison["sample_count"] == metrics.BASELINE_WINDOW_DAYS
        assert comparison["break"] is None

    assert len(summary["trends"]) == SUMMARY_TREND_DAYS
    assert summary["trends"][0]["date"] == shift_iso(DAY, -(SUMMARY_TREND_DAYS - 1))
    assert summary["trends"][-1]["date"] == DAY


def test_summary_statistical_break_does_not_shorten_baseline(app, client):
    from health_by.models import DaySnapshot, HeartDay
    from health_by.providers.base import RawDay

    for index in range(29):
        selected = shift_iso(DAY, index - 28)
        snapshot = DaySnapshot(selected, "synthetic", "2024-01-01T00:00:00Z",
                               heart=HeartDay(resting_hr=60 if index < 14 else 80))
        storage.store_day(app.state.conn, snapshot, RawDay(selected, "synthetic", snapshot.generated_at, {}))
    result = client.get("/api/v1/summary", params={"date": DAY}).json()
    comparison = result["analysis"]["comparisons"]["resting_hr"]
    assert comparison["valid_from"] == shift_iso(DAY, -28)
    assert comparison["break"] is None
    assert comparison["field_appearance"] is None
    assert comparison["baseline"] == 70 and comparison["sample_count"] == 28
    missing = result["analysis"]["comparisons"]["hrv_ms"]
    assert missing["baseline"] is None and missing["insufficient_reason"]



def test_summary_field_appearance_uses_archived_missing_days_and_excludes_selected_day(app, client):
    from health_by.models import ActivityDay, DaySnapshot, HeartDay
    from health_by.providers.base import RawDay

    for index in range(29):
        selected = shift_iso(DAY, index - 28)
        snapshot = DaySnapshot(selected, "synthetic", "2024-01-01T00:00:00Z",
                               activity=ActivityDay(steps=1000),
                               heart=HeartDay(hrv_ms=None if index < 14 else (999 if index == 28 else 20)))
        storage.store_day(app.state.conn, snapshot, RawDay(selected, "synthetic", snapshot.generated_at, {}))
    comparison = client.get("/api/v1/summary", params={"date": DAY}).json()["analysis"]["comparisons"]["hrv_ms"]
    assert comparison["valid_from"] == comparison["field_appearance"] == shift_iso(DAY, -14)
    assert comparison["break"] is None
    assert comparison["baseline"] == 20 and comparison["sample_count"] == 14


def test_summary_reliability_uses_normalized_days_and_keeps_behavior_daily(app, client):
    from health_by.models import ActivityDay, DaySnapshot, HeartDay
    from health_by.providers.base import RawDay

    for index in range(56):
        selected = shift_iso(DAY, index - 55)
        snapshot = DaySnapshot(selected, "synthetic", "2024-01-01T00:00:00Z",
                               activity=ActivityDay(steps=1000 + (index % 7) * 500),
                               heart=HeartDay(hrv_ms=31 + (index % 7) * 4, resting_hr=60 + index // 7))
        storage.store_day(app.state.conn, snapshot, RawDay(selected, "synthetic", snapshot.generated_at, {}))
    result = client.get("/api/v1/summary", params={"date": DAY}).json()
    data = result["analysis"]
    expected = {"steps", "sleep_minutes", "resting_hr", "hrv_ms", "breathing_rate", "spo2", "skin_temp_delta"}
    assert set(data["comparisons"]) == set(data["reliability"]) == set(data["display_mode"]) == expected
    assert data["reliability"]["hrv_ms"] < 0.4 and data["display_mode"]["hrv_ms"] == "rolling7"
    assert data["display_values"]["hrv_ms"] == 43
    assert result["day"]["heart"]["hrv_ms"] == 55  # 存档与日值不被平滑覆盖。
    assert data["reliability"]["steps"] < 0.4 and data["display_mode"]["steps"] == "daily"
    assert data["display_values"]["steps"] == result["day"]["activity"]["steps"] == 4000
    assert data["display_mode"]["resting_hr"] == "daily"
    for key in expected:
        item = data["comparisons"][key]
        assert item["current"] == data["display_values"][key]
        assert item["break"] is None
        if data["display_mode"][key] == "daily":
            assert item["current"] == item["current_daily"]
        if item["baseline"] is not None and item["current"] is not None:
            assert item["difference"] == round(item["current"] - item["baseline"], 2)
            if item["baseline"] != 0:
                assert item["percent_change"] == round((item["current"] - item["baseline"]) / item["baseline"] * 100, 1)
    assert data["comparisons"]["hrv_ms"]["current_daily"] == 55
    hrv_insight = next(item for item in data["insights"] if item["id"] == "hrv")
    assert "近 7 日均值 43" in hrv_insight["body"] and "55" not in hrv_insight["body"]
    assert "HRV近 7 日均值 43" in data["headline"]["body"]
    assert data["reliability"]["spo2"] is None and data["insufficient"]["spo2"] is True
    assert data["display_mode"]["spo2"] == "daily"
    basis = data["reliability_basis"]
    assert basis["window_days"] == 56 and basis["min_weeks"] == 3 and basis["threshold"] == 0.4
    assert basis["method"] == "variance_ratio"
    assert set(basis["weeks"]) == set(basis["mean_days_per_week"]) == expected
    assert basis["weeks"]["hrv_ms"] >= 3 and 3 <= basis["mean_days_per_week"]["hrv_ms"] <= 7
    assert basis["weeks"]["spo2"] == 0 and basis["mean_days_per_week"]["spo2"] is None


# ---------- 同步 ----------


def test_sync_background_flow(app, client):
    response = client.post("/api/v1/sync", json={"date": DAY})
    assert response.status_code == 200
    body = response.json()
    assert body["started"] is True
    assert body["dates"] == [DAY]
    deadline = time.time() + 10
    while True:
        status = client.get("/api/v1/sync/status").json()
        if not status["running"]:
            break
        assert time.time() < deadline, "同步超时"
        time.sleep(0.05)
    assert storage.get_day(app.state.conn, DAY) is not None


def test_sync_queue_accepts_second_request(client):
    first = client.post("/api/v1/sync", json={"date": DAY})
    second = client.post("/api/v1/sync", json={"date": DAY})
    assert first.status_code == 200
    assert second.status_code == 200  # 已有任务时排队，不再 409
    deadline = time.time() + 10
    while client.get("/api/v1/sync/status").json()["running"]:
        assert time.time() < deadline, "同步超时"
        time.sleep(0.05)


def test_sync_accepts_date_range(client):
    end = DAY
    start = shift_iso(DAY, -2)
    response = client.post("/api/v1/sync", json={"start": start, "end": end})
    assert response.status_code == 200
    assert response.json()["dates"] == [shift_iso(DAY, -2), shift_iso(DAY, -1), DAY]
    deadline = time.time() + 15
    while client.get("/api/v1/sync/status").json()["running"]:
        assert time.time() < deadline, "同步超时"
        time.sleep(0.05)


def test_sync_accepts_date_list(client):
    response = client.post("/api/v1/sync", json={"dates": [DAY, shift_iso(DAY, -1)]})
    assert response.status_code == 200
    assert response.json()["dates"] == [DAY, shift_iso(DAY, -1)]


def test_sync_range_over_limit_rejected(client):
    start = shift_iso(DAY, -90)
    response = client.post("/api/v1/sync", json={"start": start, "end": DAY})
    assert response.status_code == 400


def test_sync_days_limit(client):
    assert client.post("/api/v1/sync", json={"days": 999}).status_code == 400


# ---------- 设置 ----------


def test_settings_update_and_validation(client):
    response = client.post(
        "/api/v1/settings",
        json={"goals": {"steps": 9000, "sleep_minutes": 450}, "sync_interval_minutes": 120},
    )
    payload = response.json()
    assert payload["goals"] == {"steps": 9000, "sleep_minutes": 450}
    assert payload["sync_interval_minutes"] == 120
    assert client.post("/api/v1/settings", json={"goals": {"steps": -1}}).status_code == 400
    assert client.post("/api/v1/settings", json={"provider": "nope"}).status_code == 400


def test_provider_switch_rejects_unknown_and_accepts_known(client):
    assert client.post("/api/v1/settings", json={"provider": "google-health"}).json()["provider"] == "google-health"
    assert client.post("/api/v1/settings", json={"provider": "unsupported-source"}).status_code == 400


def test_credentials_masked_in_settings(client):
    response = client.post(
        "/api/v1/settings/credentials", json={"client_id": "cid-1", "client_secret": "sec-1"}
    )
    block = response.json()["google_health"]
    assert block["configured"] is True
    assert block["client_id"] == "cid-1"
    assert block["has_client_secret"] is True
    assert "sec-1" not in response.text


def test_credentials_keep_existing_secret(client):
    client.post("/api/v1/settings/credentials", json={"client_id": "cid", "client_secret": "sec"})
    response = client.post("/api/v1/settings/credentials", json={"client_id": "cid2"})
    block = response.json()["google_health"]
    assert block["client_id"] == "cid2"
    assert block["has_client_secret"] is True


# ---------- OAuth ----------


def test_oauth_start_requires_credentials(client):
    assert client.get("/oauth/start", follow_redirects=False).status_code == 400


def test_oauth_start_redirects_to_google(client):
    client.post("/api/v1/settings/credentials", json={"client_id": "cid", "client_secret": "sec"})
    response = client.get("/oauth/start", follow_redirects=False)
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "client_id=cid" in location
    assert "code_challenge_method=S256" in location


def test_oauth_callback_rejects_bad_state(client):
    response = client.get("/oauth/callback", params={"code": "x", "state": "bogus"}, follow_redirects=False)
    assert response.status_code == 400


def test_oauth_callback_exchanges_code(app, client, monkeypatch):
    client.post("/api/v1/settings/credentials", json={"client_id": "cid", "client_secret": "sec"})
    storage.save_oauth_state(app.state.conn, "state-ok", "verifier-ok")

    def handler(request):
        assert "oauth2.googleapis.com/token" in str(request.url)
        assert "code_verifier=verifier-ok" in request.content.decode()
        return httpx.Response(200, json={"access_token": "AT", "refresh_token": "RT", "expires_in": 3600})

    app.state.engine._http = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(app.state.engine, "start_background", lambda dates: True)

    response = client.get(
        "/oauth/callback", params={"code": "c0de", "state": "state-ok"}, follow_redirects=False
    )
    assert response.status_code == 302
    assert response.headers["location"].startswith("/settings?oauth=ok")
    credentials = app.state.engine.credentials_for("google-health")
    assert credentials["tokens"]["access_token"] == "AT"
    assert credentials["needs_reconnect"] is False


# ---------- 数据管理 ----------


def test_export_download(app, client):
    seed(app)
    response = client.get("/api/v1/export")
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    payload = response.json()
    assert DAY in payload["days"]
    assert DAY in payload["raw_days"]


def test_clear_requires_confirmation(app, client):
    seed(app)
    assert client.post("/api/v1/data/clear", json={}).status_code == 400
    response = client.post("/api/v1/data/clear", json={"confirm": "DELETE ALL DATA"})
    assert response.json()["ok"] is True
    assert storage.count_days(app.state.conn) == 0


# ---------- 关联与节律 ----------


def test_insights_endpoint(app, client):
    seed(app, ["2026-06-14", DAY])
    payload = client.get("/api/v1/insights", params={"date": DAY, "days": 30}).json()
    assert payload["to"] == DAY
    assert payload["n_days"] >= 2
    assert isinstance(payload["series"], list)
    # `notice` 已从前端与 insights 载荷中移除（零引用），断言随之去掉；
    # health_by/insights.py 里那个占位的 "notice": "" 也请随之删除。
    for key in ("correlations", "weekday", "heatmap", "bands", "timing", "achievements"):
        assert key in payload
    assert client.get("/api/v1/insights", params={"date": "bad"}).status_code == 400


def test_insights_hides_uncorrected_correlations_by_default(app, client):
    """默认只下发通过校正的相关；未通过的只以计数表达，供调试的开关默认关闭。"""
    from health_by.util import shift_iso

    # 必须喂够天数：MIN_CORRELATION_SAMPLES=10，只给 2 天时根本没有相关性可检验，
    # 那样这条测试会"通过"却什么都没验证（第一版就是这么写的，被自检抓出来）。
    seed(app, [shift_iso(DAY, -offset) for offset in range(14)])
    default = client.get("/api/v1/insights", params={"date": DAY, "days": 30}).json()
    debug = client.get(
        "/api/v1/insights", params={"date": DAY, "days": 30, "include_hidden": 1}
    ).json()

    # 两种模式都必须给出"检验了几组 / 隐藏了几组"这两个事实
    assert "correlations_tested" in default and "correlations_hidden" in default
    assert default["correlations_tested"] == debug["correlations_tested"]
    # 前提：这个样本量下确实存在被隐藏的结论，否则下面的断言没有意义
    assert default["correlations_hidden"] > 0, "样本不足以产生被隐藏的相关，测试无效"

    # 默认模式：只留下通过校正的
    assert all(row["survives_correction"] for row in default["correlations"])
    assert len(default["correlations"]) + default["correlations_hidden"] == default["correlations_tested"]

    # 调试模式：全部返回，且能对上 tested
    assert len(debug["correlations"]) == debug["correlations_tested"]
    # `correlations_hidden` 是"有多少条没过标准"，属数据的属性，与请求参数无关：
    # 调试模式与默认模式必须是同一个数，否则最需要它的时候（排查隐藏了哪些）反而读到 0。
    assert debug["correlations_hidden"] == default["correlations_hidden"]
    # 反过来，"剩几条"只对默认视图有意义
    assert len(default["correlations"]) == default["correlations_tested"] - default["correlations_hidden"]


# ---------- 安全基线 ----------


def test_security_headers_and_openapi_disabled(client):
    assert client.get("/openapi.json").status_code == 404
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"] == "no-referrer"

    settings_page = client.get("/settings")
    assert settings_page.status_code == 200
    assert settings_page.headers["cache-control"] == "no-store"

    css_resp = client.get("/static/css/app.css")
    assert css_resp.status_code == 200
    assert css_resp.headers["cache-control"] == "no-cache"

    api_resp = client.get("/api/v1/health")
    assert api_resp.status_code == 200
    assert api_resp.headers["cache-control"] == "no-store"


def test_host_header_blocks_dns_rebinding_and_allows_opt_in(client, monkeypatch):
    blocked = client.get("/api/v1/health", headers={"Host": "rebind.evil.example:39441"})
    assert blocked.status_code == 403
    assert blocked.headers["x-frame-options"] == "DENY"

    assert client.get("/api/v1/health", headers={"Host": "127.0.0.1:39441"}).status_code == 200
    assert client.get("/api/v1/health", headers={"Host": "localhost:39441"}).status_code == 200

    monkeypatch.setenv("HEALTH_BY_ALLOWED_HOSTS", "health.tailnet.ts.net")
    assert client.get("/api/v1/health", headers={"Host": "health.tailnet.ts.net"}).status_code == 200


def test_csrf_blocks_cross_origin_requests_and_allows_same_origin(client):
    for method, path in (
        ("POST", "/api/v1/disconnect"),
        ("POST", "/api/v1/sync"),
        ("POST", "/api/v1/ai/test"),
        ("GET", "/oauth/start"),
    ):
        resp_origin = client.request(method, path, headers={"Origin": "https://evil.example"})
        assert resp_origin.status_code == 403
        resp_fetch = client.request(method, path, headers={"Sec-Fetch-Site": "cross-site"})
        assert resp_fetch.status_code == 403

    same_origin = client.post(
        "/api/v1/sync",
        json={"date": DAY},
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert same_origin.status_code == 200


def test_partial_goals_merge_validation_sync_days_validation_and_clear_vs_inflight(app, client, monkeypatch):
    import threading
    import time
    from devtools.gen_demo_data import SyntheticProvider
    from health_by.providers import PROVIDERS, ensure_builtin_providers

    # 1. 部分更新 goals 时保留已有自定义项
    assert client.post("/api/v1/settings", json={"goals": {"steps": 9000, "sleep_minutes": 450}}).status_code == 200
    resp = client.post("/api/v1/settings", json={"goals": {"steps": 12000}})
    assert resp.status_code == 200
    assert resp.json()["goals"] == {"steps": 12000, "sleep_minutes": 450}

    # 2. 小数、布尔、非法数均返回 400
    for bad_payload in (
        {"goals": {"steps": 0.5}},
        {"goals": {"steps": True}},
        {"goals": {"sleep_minutes": 420.5}},
        {"sync_interval_minutes": 1.5},
        {"sync_interval_minutes": True},
    ):
        assert client.post("/api/v1/settings", json=bad_payload).status_code == 400

    # 3. /api/v1/sync 对非整型 days 返回 400（不 500）
    for bad_sync in ({"days": "abc"}, {"days": 1.5}, {"days": -3}, {"days": True}):
        assert client.post("/api/v1/sync", json=bad_sync).status_code == 400

    # 4. /api/v1/data/clear 能拦住 3 天排队批次中的在途与未开始日期，并清空 /api/v1/status.last_result
    base = SyntheticProvider()
    d1, d2, d3 = shift_iso(DAY, -2), shift_iso(DAY, -1), DAY
    started_lock = threading.Lock()
    started = []
    two_entered = threading.Event()
    release = threading.Event()

    class BlockingThree(SyntheticProvider):
        def fetch_raw(self, date, *, credentials=None, http=None, on_progress=None):
            with started_lock:
                started.append(date)
                if len(started) >= 2:
                    two_entered.set()
            if date in (d1, d2):
                release.wait(timeout=10)
            return base.fetch_raw(date, credentials=credentials, http=http, on_progress=on_progress)

    ensure_builtin_providers()
    monkeypatch.setitem(PROVIDERS, "synthetic", BlockingThree())
    app.state.engine.workers = 2

    assert client.post("/api/v1/sync", json={"start": d1, "end": d3}).status_code == 200
    assert two_entered.wait(timeout=5)
    clear_resp = client.post("/api/v1/data/clear", json={"confirm": "DELETE ALL DATA"})
    assert clear_resp.status_code == 200
    release.set()

    deadline = time.monotonic() + 10
    while app.state.engine.is_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert storage.count_days(app.state.conn) == 0
    assert d3 not in started
    status_after = client.get("/api/v1/status").json()
    assert status_after["days_stored"] == 0
    assert status_after["sync"]["last_result"] is None


def test_status_does_not_block_on_sync_waiting_for_clear_lock(synthetic_cfg, monkeypatch):
    import threading

    application = create_app(synthetic_cfg)
    entered_sync = threading.Event()
    original_start_background = application.state.engine.start_background

    def wrapped_start_background(dates):
        entered_sync.set()
        return original_start_background(dates)

    monkeypatch.setattr(application.state.engine, "start_background", wrapped_start_background)

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_clear_lock():
        with application.state.engine._clear_lock:
            lock_acquired.set()
            release_lock.wait(timeout=5.0)

    with TestClient(application) as api:
        holder = threading.Thread(target=hold_clear_lock, daemon=True)
        holder.start()
        assert lock_acquired.wait(timeout=3.0)

        sync_result: dict = {}

        def fire_sync():
            sync_result["response"] = api.post("/api/v1/sync", json={"date": DAY})

        sync_thread = threading.Thread(target=fire_sync, daemon=True)
        sync_thread.start()
        assert entered_sync.wait(timeout=3.0)
        # Allow sync_thread to reach the _clear_lock acquisition inside start_background.
        time.sleep(0.05)
        assert sync_thread.is_alive()

        status_result: dict = {}

        def poll_status():
            status_result["response"] = api.get("/api/v1/status")

        status_thread = threading.Thread(target=poll_status, daemon=True)
        status_thread.start()
        status_thread.join(timeout=3.0)

        try:
            assert not status_thread.is_alive(), "GET /api/v1/status blocked behind POST /api/v1/sync"
            assert status_result["response"].status_code == 200
            assert sync_thread.is_alive(), "POST /api/v1/sync should still be waiting on _clear_lock"
        finally:
            release_lock.set()
            holder.join(timeout=3.0)
            sync_thread.join(timeout=3.0)

        assert sync_result["response"].status_code == 200
        deadline = time.monotonic() + 10.0
        while application.state.engine.is_running() and time.monotonic() < deadline:
            time.sleep(0.02)


def test_status_does_not_block_on_slow_coverage_cache_miss(synthetic_cfg, monkeypatch):
    import importlib
    import threading

    api_mod = importlib.import_module("health_by.api.app")
    original_raw_coverage = api_mod.raw_coverage
    entered_coverage = threading.Event()
    release_coverage = threading.Event()

    def delayed_raw_coverage(conn):
        entered_coverage.set()
        release_coverage.wait(timeout=5.0)
        return original_raw_coverage(conn)

    monkeypatch.setattr(api_mod, "raw_coverage", delayed_raw_coverage)
    application = create_app(synthetic_cfg)

    with TestClient(application) as api:
        cov_result: dict = {}

        def fetch_coverage():
            cov_result["response"] = api.get("/api/v1/coverage")

        cov_thread = threading.Thread(target=fetch_coverage, daemon=True)
        cov_thread.start()
        assert entered_coverage.wait(timeout=3.0)

        status_result: dict = {}

        def poll_status():
            status_result["response"] = api.get("/api/v1/status")

        status_thread = threading.Thread(target=poll_status, daemon=True)
        status_thread.start()
        status_thread.join(timeout=3.0)

        try:
            assert not status_thread.is_alive(), "GET /api/v1/status blocked behind raw_coverage cache miss"
            assert status_result["response"].status_code == 200
            assert cov_thread.is_alive(), "GET /api/v1/coverage should still be waiting on delayed raw_coverage"
        finally:
            release_coverage.set()
            cov_thread.join(timeout=3.0)

        assert cov_result["response"].status_code == 200


def test_lifespan_closes_pooled_read_connections(synthetic_cfg, monkeypatch):
    import importlib
    import sqlite3

    api_mod = importlib.import_module("health_by.api.app")
    original_connect_readonly = api_mod.connect_readonly
    opened: list[sqlite3.Connection] = []

    def tracking_connect_readonly(db_path):
        c = original_connect_readonly(db_path)
        opened.append(c)
        return c

    monkeypatch.setattr(api_mod, "connect_readonly", tracking_connect_readonly)
    application = create_app(synthetic_cfg)
    with TestClient(application) as api:
        assert api.get("/api/v1/status").status_code == 200
        assert api.get("/api/v1/dates").status_code == 200
        assert api.get("/api/v1/coverage").status_code == 200
    assert opened, "Expected at least one pooled read-only connection to be opened"
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

