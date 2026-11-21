"""The provider-call detail endpoint's service layer.

The billing-style call log is backed by ``provider_stats``, which already kept
every row -- the dashboard simply had no way to read them back. These tests pin
the query semantics: newest-first pagination, exact-match filters, a summary
that aggregates over the same filters, and local-timezone serialization.
"""

import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlmodel import select

from astrbot.core.db.po import ProviderStat
from astrbot.dashboard.api import stats as stats_api
from astrbot.dashboard.services import stat_service
from astrbot.dashboard.services.stat_service import StatService


def _make_service(db) -> StatService:
    """Build a StatService with a real DB and a mocked core lifecycle."""
    core_lifecycle = MagicMock()
    core_lifecycle.start_time = int(time.time()) - 100
    return StatService(db_helper=db, core_lifecycle=core_lifecycle, config={})


async def _seed(
    db,
    *,
    agent_type="internal",
    model="model-a",
    umo="umo-1",
    status="completed",
    tokens=(10, 5, 20),
    ttft=0.5,
    duration=2.0,
):
    """Insert one provider-stat row and return nothing."""
    start = time.time()
    await db.insert_provider_stat(
        umo=umo,
        provider_id=f"prov/{model}",
        provider_model=model,
        status=status,
        stats={
            "token_usage": {
                "input_other": tokens[0],
                "input_cached": tokens[1],
                "output": tokens[2],
            },
            "start_time": start,
            "end_time": start + duration,
            "time_to_first_token": ttft,
        },
        agent_type=agent_type,
    )


@pytest.mark.asyncio
async def test_lists_calls_newest_first(temp_db):
    for i in range(3):
        await _seed(temp_db, model=f"model-{i}")
        time.sleep(0.01)

    result = await _make_service(temp_db).list_provider_calls()

    assert result["total"] == 3
    assert [item["provider_model"] for item in result["items"]] == [
        "model-2",
        "model-1",
        "model-0",
    ]
    assert result["page"] == 1 and result["page_size"] == 50


@pytest.mark.asyncio
async def test_filters_by_model_and_agent_type(temp_db):
    await _seed(temp_db, model="model-a", agent_type="internal")
    await _seed(temp_db, model="model-b", agent_type="llm_generate")
    await _seed(temp_db, model="model-a", agent_type="llm_generate")

    service = _make_service(temp_db)

    by_model = await service.list_provider_calls(provider_model="model-a")
    assert by_model["total"] == 2
    assert all(i["provider_model"] == "model-a" for i in by_model["items"])

    by_type = await service.list_provider_calls(agent_type="llm_generate")
    assert by_type["total"] == 2

    both = await service.list_provider_calls(
        provider_model="model-a", agent_type="internal"
    )
    assert both["total"] == 1


@pytest.mark.asyncio
async def test_summary_aggregates_over_the_same_filters(temp_db):
    await _seed(temp_db, model="model-a", tokens=(10, 5, 20), status="completed")
    await _seed(temp_db, model="model-a", tokens=(1, 2, 3), status="error")
    await _seed(temp_db, model="model-b", tokens=(100, 0, 100), status="completed")

    result = await _make_service(temp_db).list_provider_calls(provider_model="model-a")

    assert result["summary"]["total_calls"] == 2
    assert result["summary"]["token_input_other"] == 11
    assert result["summary"]["token_input_cached"] == 7
    assert result["summary"]["token_output"] == 23
    assert result["summary"]["total_tokens"] == 41
    assert result["summary"]["success_rate"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_pagination_slices_without_losing_total(temp_db):
    for i in range(5):
        await _seed(temp_db, model=f"model-{i}")
        time.sleep(0.01)

    service = _make_service(temp_db)
    page1 = await service.list_provider_calls(page=1, page_size=2)
    page2 = await service.list_provider_calls(page=2, page_size=2)

    assert page1["total"] == 5 and page2["total"] == 5
    assert len(page1["items"]) == 2 and len(page2["items"]) == 2
    models = [i["provider_model"] for i in page1["items"]] + [
        i["provider_model"] for i in page2["items"]
    ]
    assert len(set(models)) == 4


@pytest.mark.asyncio
async def test_rows_expose_token_split_timing_and_status(temp_db):
    await _seed(
        temp_db,
        tokens=(10, 5, 20),
        ttft=0.5,
        duration=2.0,
        status="completed",
    )

    item = (await _make_service(temp_db).list_provider_calls())["items"][0]

    assert item["token_input_other"] == 10
    assert item["token_input_cached"] == 5
    assert item["token_output"] == 20
    assert item["total_tokens"] == 35
    assert item["duration_ms"] == 2000
    assert item["ttft_ms"] == 500
    assert item["status"] == "completed"
    # created_at is stored as UTC and must come back localised and ISO-shaped.
    assert (
        item["created_at"].endswith(("+08:00", "+00:00")) or "T" in item["created_at"]
    )


@pytest.mark.asyncio
async def test_empty_result_keeps_zeroed_summary(temp_db):
    result = await _make_service(temp_db).list_provider_calls(
        provider_model="no-such-model"
    )

    assert result["total"] == 0
    assert result["items"] == []
    assert result["summary"]["total_tokens"] == 0
    assert result["summary"]["success_rate"] == 0


@pytest.mark.asyncio
async def test_agent_type_filter_also_matches_attributed_rows(temp_db):
    """The coarse source filter keeps matching once rows carry a plugin suffix."""
    await _seed(temp_db, agent_type="llm_generate")
    await _seed(temp_db, agent_type="llm_generate:astrbot_plugin_foo")
    await _seed(temp_db, agent_type="internal")

    result = await _make_service(temp_db).list_provider_calls(agent_type="llm_generate")

    assert result["total"] == 2
    assert all(i["agent_type"].startswith("llm_generate") for i in result["items"])


@pytest.mark.asyncio
async def test_caller_filter_narrows_within_an_agent_type(temp_db):
    await _seed(temp_db, agent_type="llm_generate:astrbot_plugin_foo")
    await _seed(temp_db, agent_type="llm_generate:astrbot_plugin_bar")

    result = await _make_service(temp_db).list_provider_calls(
        caller="astrbot_plugin_foo"
    )

    assert result["total"] == 1
    assert result["items"][0]["caller"] == "astrbot_plugin_foo"


@pytest.mark.asyncio
async def test_unattributed_rows_expose_no_caller(temp_db):
    await _seed(temp_db, agent_type="internal")

    item = (await _make_service(temp_db).list_provider_calls())["items"][0]

    assert item["caller"] is None


@pytest.fixture
def overview_clock(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = cls(2026, 1, 15, 12, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz is not None else fixed

    monkeypatch.setattr(stat_service, "datetime", FixedDatetime)
    return FixedDatetime.now(timezone.utc)


async def _seed_overview(
    db, now, agent_type, *, status="completed", tokens=(10, 5, 20), days_ago=0
):
    await _seed(
        db, agent_type=agent_type, model=agent_type, status=status, tokens=tokens
    )
    async with db.get_db() as session:
        record = (
            (
                await session.execute(
                    select(ProviderStat).order_by(ProviderStat.id.desc())
                )
            )
            .scalars()
            .first()
        )
        record.created_at = now - timedelta(days=days_ago)
        session.add(record)
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent_type",
    [
        "internal",
        "llm_generate",
        "llm_generate:plugin_a",
        "proactive_persona",
        "proactive_persona:plugin_a",
        "future_source",
    ],
)
@pytest.mark.parametrize("days", [1, 3, 7])
async def test_overview_counts_every_persisted_call_source(
    temp_db, overview_clock, agent_type, days
):
    await _seed_overview(temp_db, overview_clock, agent_type)
    service = _make_service(temp_db)
    result = await service.get_provider_token_stats(days)
    detail = await service.list_provider_calls()
    assert (
        result["range_total_calls"]
        == result["today_total_calls"]
        == detail["total"]
        == 1
    )
    assert (
        result["range_total_tokens"]
        == result["today_total_tokens"]
        == detail["summary"]["total_tokens"]
        == 35
    )
    assert result["range_success_rate"] == 1
    assert result["range_by_provider"] == [
        {"provider_id": f"prov/{agent_type}", "tokens": 35}
    ]
    assert result["today_by_model"] == [{"provider_model": agent_type, "tokens": 35}]
    assert result["range_by_umo"][0]["tokens"] == 35
    assert sum(tokens for _, tokens in result["trend"]["total_series"]) == 35
    assert result["trend"]["series"][0]["total_tokens"] == 35


@pytest.mark.asyncio
async def test_overview_mixed_sources_keep_success_and_window_rules(
    temp_db, overview_clock
):
    await _seed_overview(temp_db, overview_clock, "internal")
    await _seed_overview(
        temp_db,
        overview_clock,
        "llm_generate:plugin_a",
        status="error",
        tokens=(0, 0, 0),
    )
    await _seed_overview(
        temp_db, overview_clock, "proactive_persona", status="aborted", tokens=(1, 2, 3)
    )
    await _seed_overview(
        temp_db, overview_clock, "proactive_persona", tokens=(100, 100, 100), days_ago=8
    )
    result = await _make_service(temp_db).get_provider_token_stats(1)
    assert result["range_total_calls"] == result["today_total_calls"] == 3
    assert result["range_total_tokens"] == result["today_total_tokens"] == 41
    # Existing overview semantics treat all non-error statuses as successful.
    assert result["range_success_rate"] == pytest.approx(2 / 3)
    assert result["range_avg_ttft_ms"] == 500
    assert result["range_avg_duration_ms"] == 2000
    assert result["range_avg_tpm"] == pytest.approx(23 / (6 / 60))


@pytest.mark.asyncio
async def test_overview_empty_database_keeps_zero_response(temp_db, overview_clock):
    result = await _make_service(temp_db).get_provider_token_stats(1)
    assert result["range_total_calls"] == result["range_total_tokens"] == 0
    assert result["today_total_calls"] == result["today_total_tokens"] == 0
    assert result["range_success_rate"] == 0
    assert result["trend"]["series"] == []
    assert result["range_by_provider"] == result["today_by_model"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/api/v1/stats/provider-tokens", "/api/stat/provider-tokens"]
)
async def test_overview_routes_serve_all_sources(temp_db, overview_clock, path):
    await _seed_overview(temp_db, overview_clock, "llm_generate:plugin_a")
    await _seed_overview(temp_db, overview_clock, "proactive_persona")
    app = FastAPI()
    app.include_router(stats_api.router, prefix="/api/v1")
    app.include_router(stats_api.legacy_router)
    app.dependency_overrides[stats_api.get_service] = lambda: _make_service(temp_db)
    # Authentication is outside this aggregation regression; use local overrides.
    app.dependency_overrides[stats_api.require_system_scope] = lambda: None
    app.dependency_overrides[stats_api.require_dashboard_user] = lambda: "test"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(path, params={"days": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["data"]["range_total_calls"] == 2
    assert body["data"]["range_total_tokens"] == 70


@pytest.fixture
def page_time_request():
    """Execute the actual Vue script with only UI, network and clock replaced."""
    root = Path(__file__).resolve().parents[2]
    node = shutil.which("node")
    typescript = root / "dashboard/node_modules/typescript/lib/typescript.js"
    if node is None or not typescript.is_file():
        pytest.skip("page-script regression requires Node and dashboard dependencies")
    runner = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const ts = require(process.argv[1]);
const source = fs.readFileSync(process.argv[2], 'utf8')
  .split('<script setup lang="ts">')[1].split('</script>')[0]
  .replace(/^import .*;\r?$/gm, '');
const config = JSON.parse(process.argv[3]);
const RealDate = Date;
class Clock extends RealDate {
  constructor(...args) { super(...(args.length ? args : [config.now])); }
  static now() { return new RealDate(config.now).getTime(); }
}
let captured;
const context = {
  Date: Clock,
  ref: value => ({ value }),
  computed: getter => ({ get value() { return getter(); } }),
  watch: () => {}, onMounted: () => {},
  useModuleI18n: () => ({ tm: key => key }),
  statsApi: { providerCalls: async params => {
    captured = params;
    return { data: { data: { items: [], total: 0 } } };
  } },
};
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None },
}).outputText;
(async () => {
  vm.runInNewContext(compiled + `
    globalThis.runPage = async config => {
      applyQuickRange(config.range);
      if (config.start !== undefined) startDate.value = config.start;
      if (config.end !== undefined) endDate.value = config.end;
      await load();
      return { start: startDate.value, end: endDate.value, error: loadError.value };
    };
  `, context);
  const fields = await context.runPage(config);
  process.stdout.write(JSON.stringify({ ...fields, params: captured }));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""

    def run(
        range_name="today",
        *,
        tz="Asia/Shanghai",
        now="2026-01-15T12:00:00Z",
        allow_error=False,
        **fields,
    ):
        result = subprocess.run(
            [
                node,
                "-e",
                runner,
                str(typescript),
                str(root / "dashboard/src/views/stats/ProviderCallsPage.vue"),
                json.dumps({"range": range_name, "now": now, **fields}),
            ],
            env={**os.environ, "TZ": tz},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        payload = json.loads(result.stdout)
        if not allow_error:
            assert not payload["error"], payload["error"]
        return payload

    return run


@pytest.mark.parametrize(
    ("range_name", "start_day", "end_day"),
    [
        ("today", "2026-01-15", "2026-01-16"),
        ("yesterday", "2026-01-14", "2026-01-15"),
        ("3d", "2026-01-13", "2026-01-16"),
        ("7d", "2026-01-09", "2026-01-16"),
        ("30d", "2025-12-17", "2026-01-16"),
        ("month", "2026-01-01", "2026-01-16"),
    ],
)
def test_page_quick_ranges_use_exclusive_next_midnight(
    page_time_request, range_name, start_day, end_day
):
    result = page_time_request(range_name)
    assert result["start"] == f"{start_day}T00:00"
    assert result["end"] == f"{end_day}T00:00"
    for key in ("start", "end"):
        value = datetime.fromisoformat(result["params"][key])
        assert value.tzinfo is not None
        assert value == datetime.fromisoformat(result[key]).replace(
            tzinfo=timezone(timedelta(hours=8))
        )


@pytest.mark.parametrize("tz", ["Asia/Shanghai", "UTC", "America/New_York"])
def test_page_manual_bounds_carry_browser_timezone(page_time_request, tz):
    result = page_time_request(tz=tz, start="2026-01-15T10:00", end="2026-01-15T10:01")
    expected = {"Asia/Shanghai": 2, "UTC": 10, "America/New_York": 15}[tz]
    assert result["params"]["start"] == f"2026-01-15T{expected:02}:00:00.000Z"
    assert result["params"]["end"] == f"2026-01-15T{expected:02}:01:00.000Z"


@pytest.mark.parametrize(
    ("now", "range_name", "start", "end", "hours"),
    [
        ("2026-03-09T04:30:00Z", "yesterday", "2026-03-08", "2026-03-09", 23),
        ("2026-11-02T04:30:00Z", "yesterday", "2026-10-31", "2026-11-01", 24),
        ("2026-11-02T05:30:00Z", "yesterday", "2026-11-01", "2026-11-02", 25),
        ("2026-03-09T04:30:00Z", "3d", "2026-03-07", "2026-03-10", 71),
        ("2026-11-02T04:30:00Z", "3d", "2026-10-30", "2026-11-02", 73),
    ],
)
def test_page_quick_ranges_follow_calendar_across_dst(
    page_time_request, now, range_name, start, end, hours
):
    result = page_time_request(range_name, tz="America/New_York", now=now)
    assert result["start"] == f"{start}T00:00"
    assert result["end"] == f"{end}T00:00"
    params = result["params"]
    assert (
        datetime.fromisoformat(params["end"]) - datetime.fromisoformat(params["start"])
    ).total_seconds() == hours * 3600


def test_page_all_range_omits_both_bounds(page_time_request):
    result = page_time_request("all")
    assert result["start"] == result["end"] == ""
    assert "start" not in result["params"] and "end" not in result["params"]


@pytest.mark.parametrize("missing", ["start", "end"])
def test_page_one_sided_range_keeps_missing_bound_absent(page_time_request, missing):
    fields = {"start": "2026-01-15T10:00", "end": "2026-01-15T11:00"}
    fields[missing] = ""
    result = page_time_request("all", **fields)
    assert missing not in result["params"]
    present = "end" if missing == "start" else "start"
    assert result["params"][present].endswith("Z")


@pytest.mark.parametrize("invalid", ["start", "end"])
def test_page_invalid_time_uses_existing_error_path_without_request(
    page_time_request, invalid
):
    result = page_time_request("all", allow_error=True, **{invalid: "not-a-date"})
    assert result["error"]
    assert "params" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("range_name", ["today", "yesterday", "7d", "month"])
async def test_page_parameters_filter_real_http_sqlite_boundaries(
    temp_db, page_time_request, range_name, monkeypatch
):
    params = page_time_request(range_name)["params"]

    # Browser UTC+8, simulated server UTC: explicit parameters must not shift.
    class ServerDatetime(datetime):
        def astimezone(self, tz=None):
            if self.tzinfo is None:
                return self.replace(tzinfo=timezone.utc).astimezone(tz or timezone.utc)
            return super().astimezone(tz or timezone.utc)

    monkeypatch.setattr(stats_api, "datetime", ServerDatetime)
    selected_end = datetime(2026, 1, 15 if range_name == "yesterday" else 16, 0)
    selected_end = selected_end.replace(tzinfo=timezone(timedelta(hours=8)))
    selected_start = selected_end - timedelta(
        days={"today": 1, "yesterday": 1, "7d": 7, "month": 15}[range_name]
    )
    utc_start = selected_start.astimezone(timezone.utc)
    utc_end = selected_end.astimezone(timezone.utc)
    cases = [
        ("before", utc_start - timedelta(microseconds=1)),
        ("first", utc_start),
        ("last-minute", utc_end - timedelta(seconds=30)),
        ("last-microsecond", utc_end - timedelta(microseconds=1)),
        ("next-midnight", utc_end),
    ]
    for model, at in cases:
        await _seed(temp_db, model=model)
        async with temp_db.get_db() as session:
            record = (
                await session.execute(
                    select(ProviderStat).where(ProviderStat.provider_model == model)
                )
            ).scalar_one()
            record.created_at = at.replace(tzinfo=None)
            session.add(record)
            await session.commit()
    app = FastAPI()
    app.include_router(stats_api.router, prefix="/api/v1")
    app.dependency_overrides[stats_api.get_service] = lambda: _make_service(temp_db)
    app.dependency_overrides[stats_api.require_system_scope] = lambda: None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/stats/provider-calls", params=params)
    assert response.status_code == 200
    result = response.json()["data"]
    assert result["total"] == result["summary"]["total_calls"] == 3
    assert result["summary"]["total_tokens"] == 105
    assert {item["provider_model"] for item in result["items"]} == {
        "first",
        "last-minute",
        "last-microsecond",
    }


@pytest.fixture
def page_load_sequence():
    """Drive real page entry points with explicitly ordered network completions."""
    root = Path(__file__).resolve().parents[2]
    node = shutil.which("node")
    typescript = root / "dashboard/node_modules/typescript/lib/typescript.js"
    if node is None or not typescript.is_file():
        pytest.skip("page-script regression requires Node and dashboard dependencies")
    runner = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const ts = require(process.argv[1]);
const source = fs.readFileSync(process.argv[2], 'utf8')
  .split('<script setup lang="ts">')[1].split('</script>')[0]
  .replace(/^import .*;\r?$/gm, '');
const requests = [], snapshots = [];
const context = {
  Error,
  ref: value => ({ value }),
  computed: getter => ({ get value() { return getter(); } }),
  watch: () => {}, onMounted: () => {},
  useModuleI18n: () => ({ tm: key => key }),
  statsApi: { providerCalls: params => new Promise((resolve, reject) => {
    requests.push({ params, resolve, reject });
  }) },
};
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.None },
}).outputText;
vm.runInNewContext(compiled + `
  globalThis.invoke = step => {
    if (step.invalid) startDate.value = 'not-a-date';
    if (Object.hasOwn(step, 'session')) sessionFilter.value = step.session;
    if (step.pickUmo) {
      const candidate = sessionItems.value.find(item => item.value === step.pickUmo);
      if (!candidate) throw new Error('session candidate not found');
      sessionFilter.value = candidate.value;
    }
    if (step.entry === 'search') { modelFilter.value = step.model || ''; search(); }
    else if (step.entry === 'reset') reset();
    else if (step.entry === 'size') changeSize(25);
    else if (step.entry === 'jump') { jumpPage.value = 2; jumpTo(); }
    else if (step.entry === 'next') gotoPage(1);
    else load();
  };
  globalThis.snapshot = () => ({
    items: items.value, total: total.value, summary: summary.value,
    error: loadError.value, loading: loading.value, page: page.value,
    pageSize: pageSize.value, models: modelItems.value, callers: callerItems.value,
    sessions: sessionItems.value,
  });
`, context);
(async () => {
  for (const step of JSON.parse(process.argv[3])) {
    if (step.entry) context.invoke(step);
    else {
      const request = requests[step.request];
      if (step.error) request.reject(new Error(step.error));
      else request.resolve({ data: { data: step.payload } });
    }
    // Drain Promise continuations without timers or request-order assumptions.
    for (let i = 0; i < 6; i++) await Promise.resolve();
    snapshots.push(JSON.parse(JSON.stringify(context.snapshot())));
  }
  process.stdout.write(JSON.stringify({ snapshots, params: requests.map(r => r.params) }));
})().catch(error => { console.error(error); process.exitCode = 1; });
"""

    def run(steps):
        result = subprocess.run(
            [
                node,
                "-e",
                runner,
                str(typescript),
                str(root / "dashboard/src/views/stats/ProviderCallsPage.vue"),
                json.dumps(steps),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(result.stdout)

    return run


def _page_payload(name, total=100):
    return {
        "items": [
            {
                "id": total,
                "provider_model": name,
                "caller": name,
                "umo": f"umo:{name}",
                "umo_display": f"session:{name}",
            }
        ],
        "total": total,
        "summary": {
            "total_calls": total,
            "token_input_other": 1,
            "token_input_cached": 2,
            "token_output": 3,
            "total_tokens": 6,
            "success_rate": 0.5,
        },
    }


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
@pytest.mark.parametrize("old_error", [False, True])
@pytest.mark.parametrize("new_error", [False, True])
def test_page_latest_request_owns_all_result_state(
    page_load_sequence, order, old_error, new_error
):
    completions = [
        {
            "request": 0,
            **(
                {"error": "old failed"}
                if old_error
                else {"payload": _page_payload("old")}
            ),
        },
        {
            "request": 1,
            **(
                {"error": "new failed"}
                if new_error
                else {"payload": _page_payload("new", 200)}
            ),
        },
    ]
    result = page_load_sequence(
        [{"entry": "search", "model": "old"}, {"entry": "search", "model": "new"}]
        + [completions[index] for index in order]
    )
    snapshots = result["snapshots"]
    if order[0] == 0:
        assert snapshots[2] == snapshots[1], "stale completion changed pending state"
    else:
        assert snapshots[3] == snapshots[2], "stale completion changed latest result"
    final = snapshots[-1]
    assert not final["loading"]
    assert final["error"] == ("new failed" if new_error else "")
    assert final["total"] == (0 if new_error else 200)
    assert final["items"] == ([] if new_error else _page_payload("new", 200)["items"])
    assert final["summary"]["total_calls"] == (0 if new_error else 200)
    assert final["models"] == ([] if new_error else ["new"])
    assert final["callers"] == ([] if new_error else ["new"])
    assert final["sessions"] == (
        [] if new_error else [{"title": "session:new (umo:new)", "value": "umo:new"}]
    )
    assert [p["provider_model"] for p in result["params"]] == ["old", "new"]


@pytest.mark.parametrize("kind", ["error", "missing", "null", "empty", "invalid"])
def test_page_new_query_never_reuses_old_summary(page_load_sequence, kind):
    steps = [
        {"entry": "load"},
        {"request": 0, "payload": _page_payload("seed")},
        {"entry": "load", "invalid": kind == "invalid"},
    ]
    if kind != "invalid":
        completion = {"request": 1, "payload": {"items": [], "total": 0}}
        if kind == "error":
            completion = {"request": 1, "error": "latest failed"}
        elif kind == "null":
            completion["payload"]["summary"] = None
        elif kind == "empty":
            completion["payload"]["summary"] = dict.fromkeys(
                _page_payload("seed")["summary"], 0
            )
        steps.append(completion)
    states = page_load_sequence(steps)["snapshots"]
    if kind != "invalid":
        assert states[2]["summary"] == states[1]["summary"]
        assert states[2]["loading"]
    final = states[-1]
    assert final["items"] == [] and final["total"] == 0
    assert final["summary"] == dict.fromkeys(_page_payload("seed")["summary"], 0)
    assert bool(final["error"]) == (kind in ("error", "invalid"))
    assert not final["loading"]


@pytest.mark.parametrize("entry", ["load", "search", "reset", "size", "jump", "next"])
def test_page_all_query_entries_share_latest_request_guard(page_load_sequence, entry):
    states = page_load_sequence(
        [
            {"entry": "load"},
            {"request": 0, "payload": _page_payload("seed", 500)},
            {"entry": "load"},
            {"entry": entry, "model": "new"},
            {"request": 2, "payload": _page_payload("latest", 200)},
            {"request": 1, "payload": _page_payload("stale", 300)},
        ]
    )["snapshots"]
    assert states[-1] == states[-2]
    assert states[-1]["items"] == _page_payload("latest", 200)["items"]
    assert states[-1]["total"] == 200
    assert states[-1]["page"] == (2 if entry in ("jump", "next") else 1)
    assert states[-1]["pageSize"] == (25 if entry == "size" else 50)


def test_page_failed_query_can_recover_with_fresh_summary(page_load_sequence):
    states = page_load_sequence(
        [
            {"entry": "load"},
            {"request": 0, "error": "failed"},
            {"entry": "search", "model": "recovered"},
            {"request": 1, "payload": _page_payload("recovered", 200)},
        ]
    )["snapshots"]
    assert states[1]["error"] == "failed"
    assert states[2]["error"] == "" and states[2]["loading"]
    assert states[3]["error"] == "" and not states[3]["loading"]
    assert states[3]["summary"] == _page_payload("recovered", 200)["summary"]
    assert states[3]["items"] == _page_payload("recovered", 200)["items"]


def test_page_invalid_new_query_also_invalidates_pending_request(page_load_sequence):
    states = page_load_sequence(
        [
            {"entry": "load"},
            {"entry": "load", "invalid": True},
            {"request": 0, "payload": _page_payload("stale", 300)},
        ]
    )["snapshots"]
    assert states[1]["error"] and not states[1]["loading"]
    assert states[1]["items"] == [] and states[1]["total"] == 0
    assert states[1]["summary"] == dict.fromkeys(_page_payload("seed")["summary"], 0)
    assert states[2] == states[1]


def _session_payload(*sessions):
    return {"items": [{"umo": umo, "umo_display": name} for umo, name in sessions]}


@pytest.mark.parametrize("selected", ["bot:Group:1", "bot:Group:2"])
def test_page_same_named_sessions_keep_separate_identities(
    page_load_sequence, selected
):
    result = page_load_sequence(
        [
            {"entry": "load"},
            {
                "request": 0,
                "payload": _session_payload(
                    ("bot:Group:1", "同名群"), ("bot:Group:2", "同名群")
                ),
            },
            {"entry": "search", "pickUmo": selected},
        ]
    )
    candidates = result["snapshots"][1]["sessions"]
    assert {item["value"] for item in candidates} == {"bot:Group:1", "bot:Group:2"}
    assert len({item["title"] for item in candidates}) == 2
    assert all(
        item["value"] in item["title"] and "同名群" in item["title"]
        for item in candidates
    )
    assert result["params"][1]["umo"] == selected


@pytest.mark.parametrize("typed", ["bot:Group:1", " 同名群 ", " bot:Group:9 "])
def test_page_typed_session_never_resolves_through_alias(page_load_sequence, typed):
    result = page_load_sequence(
        [
            {"entry": "load"},
            {
                "request": 0,
                "payload": _session_payload(
                    ("bot:Group:2", "bot:Group:1"), ("bot:Group:3", "同名群")
                ),
            },
            {"entry": "search", "session": typed},
        ]
    )
    assert result["params"][1]["umo"] == typed.strip()


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_page_cleared_session_omits_identity(page_load_sequence, empty):
    result = page_load_sequence([{"entry": "search", "session": empty}])
    assert "umo" not in result["params"][0]


def test_page_session_candidates_update_by_umo_across_pages(page_load_sequence):
    result = page_load_sequence(
        [
            {"entry": "load"},
            {"request": 0, "payload": _session_payload(("bot:Group:1", "旧名"))},
            {"entry": "load"},
            {
                "request": 1,
                "payload": _session_payload(
                    ("bot:Group:1", "新名"), ("bot:Group:2", None), (None, "无编号")
                ),
            },
            {"entry": "search", "pickUmo": "bot:Group:1"},
        ]
    )
    candidates = result["snapshots"][3]["sessions"]
    assert len(candidates) == 2
    by_umo = {item["value"]: item["title"] for item in candidates}
    assert "新名" in by_umo["bot:Group:1"] and "旧名" not in str(candidates)
    assert by_umo["bot:Group:2"] == "bot:Group:2"
    assert result["params"][-1]["umo"] == "bot:Group:1"


def test_page_stale_alias_cannot_replace_selected_identity(page_load_sequence):
    result = page_load_sequence(
        [
            {"entry": "load"},
            {"request": 0, "payload": _session_payload(("bot:Group:1", "同名"))},
            {"entry": "search", "pickUmo": "bot:Group:1"},
            {"entry": "load"},
            {"request": 2, "payload": _session_payload(("bot:Group:2", "同名"))},
            {"request": 1, "payload": _session_payload(("bot:Group:1", "过时名"))},
            {"entry": "load"},
        ]
    )
    assert result["snapshots"][5] == result["snapshots"][4]
    assert result["params"][-1]["umo"] == "bot:Group:1"
    assert "过时名" not in str(result["snapshots"][-1]["sessions"])


def test_page_reset_clears_selected_session_identity(page_load_sequence):
    result = page_load_sequence(
        [
            {"entry": "load"},
            {"request": 0, "payload": _session_payload(("bot:Group:1", "群名"))},
            {"entry": "reset", "pickUmo": "bot:Group:1"},
        ]
    )
    assert "umo" not in result["params"][-1]
