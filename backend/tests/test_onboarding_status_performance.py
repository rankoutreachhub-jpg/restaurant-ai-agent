"""
Receptionist Task 16 — batched superadmin onboarding-status listing.

Reliable regression protection, not timing:
  - the optimized implementation returns exactly what the previous
    one-restaurant-at-a-time implementation (tests/onboarding_status_legacy.py,
    frozen verbatim) returns, check for check, on data covering every rule
    branch — on SQLite and on PostgreSQL;
  - the number of SQL queries is fixed: it does not grow with the number of
    restaurants (asserted by counting statements).
A benchmark with 559 restaurants prints before/after query counts, endpoint
time and database execution time; it asserts only the query counts and that
both versions agree.
"""

import os
import statistics
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import onboarding_status_legacy as legacy
from app import models, onboarding_status
from app.database import Base, engine as app_engine
from onboarding_perf_support import QueryMeter, build_dataset, wall_clock

LIST_URL = "/admin/platform/restaurants/onboarding-status"
BENCHMARK_RESTAURANTS = 559
FIXED_QUERIES = 7            # load_onboarding_data, whatever the number of restaurants
PG_URL = os.environ.get("PHASE1_TEST_POSTGRES_URL")


@pytest.fixture()
def fresh_db():
    """An empty, private in-memory database (independent of the shared test DB)."""
    engine = sa.create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session, engine
    session.close()
    engine.dispose()


def _restaurants(db, ids=None):
    query = db.query(models.Restaurant).order_by(models.Restaurant.id)
    return query.filter(models.Restaurant.id.in_(ids)).all() if ids is not None else query.all()


def _legacy(db, restaurants):
    return [legacy.compute_restaurant_onboarding_status(db, r) for r in restaurants]


def _assert_branch_coverage(results):
    """The dataset must exercise every check outcome, or equality proves little."""
    seen = {(c["key"], c["status"]) for r in results for c in r["checks"]}
    expected = {("profile", "complete"), ("profile", "needs_setup"), ("menu", "complete"), ("menu", "needs_setup"),
                ("opening_hours", "complete"), ("opening_hours", "needs_setup"), ("faqs", "complete"),
                ("faqs", "optional_not_configured"), ("widget", "complete"), ("widget", "needs_setup"),
                ("whatsapp", "complete"), ("whatsapp", "needs_setup"), ("whatsapp", "optional_not_configured"),
                ("subscription", "complete"), ("subscription", "needs_setup")}
    assert expected <= seen, expected - seen
    assert {r["overall_status"] for r in results} == {"ready", "incomplete", "critical_setup_missing"}
    details = " ".join(c["detail"] for r in results for c in r["checks"])
    for fragment in ("Missing: map link.", "Missing: seating capacity.", "5 of 7 days", "0 of 7 days",
                     "Inactive, 0 allowed origin(s). Website origin not configured.", "Active, 1 allowed origin(s).",
                     "Inactive, 2 allowed origin(s).", "Not included in the current plan.", "Usage this period: 300 / 300.",
                     "unknown_plan plan, status:", "No subscription record exists yet.", "status: past_due"):
        assert fragment in details, fragment


# --- Identical results --------------------------------------------------------------

def test_batched_results_equal_the_previous_implementation(fresh_db):
    db, _ = fresh_db
    build_dataset(db, 120)
    restaurants = _restaurants(db)
    new = onboarding_status.compute_onboarding_statuses(db, restaurants, all_restaurants=True)
    old = _legacy(db, restaurants)
    assert new == old
    _assert_branch_coverage(new)
    assert [r["restaurant_id"] for r in new] == [r.id for r in restaurants]          # order preserved


def test_a_subset_and_a_single_restaurant_match_too(fresh_db):
    db, _ = fresh_db
    ids = build_dataset(db, 40)
    subset = _restaurants(db, ids[5:25:3])
    assert onboarding_status.compute_onboarding_statuses(db, subset) == _legacy(db, subset)
    for r in subset:
        assert onboarding_status.compute_restaurant_onboarding_status(db, r) == \
               legacy.compute_restaurant_onboarding_status(db, r)


def test_the_endpoints_match_the_previous_implementation(client, admin_headers, db):
    ids = build_dataset(db, 30, name_prefix="EndpointCheck")
    restaurants = _restaurants(db, ids)
    expected = {r["restaurant_id"]: r for r in _legacy(db, restaurants)}
    listing = client.get(LIST_URL, headers=admin_headers)
    assert listing.status_code == 200
    body = {r["restaurant_id"]: r for r in listing.json()}
    for rid in ids:
        assert body[rid] == expected[rid]
    for rid in ids[::6]:                      # a sample: the admin API allows 30 requests a minute
        single = client.get(f"/admin/platform/restaurants/{rid}/onboarding-status", headers=admin_headers)
        assert single.json() == expected[rid]
    every = _restaurants(db)
    assert [r["restaurant_id"] for r in listing.json()] == [r.id for r in every]     # every restaurant, by id
    assert listing.json() == _legacy(db, every)                                      # the whole listing


# --- Edge cases ----------------------------------------------------------------------------

def test_empty_dataset(fresh_db):
    db, engine = fresh_db
    assert onboarding_status.compute_onboarding_statuses(db, [], all_restaurants=True) == []
    with QueryMeter(engine) as meter:
        assert onboarding_status.compute_onboarding_statuses(db, []) == []
    assert meter.count == 0                                   # nothing to look up, no queries


def test_completed_and_incomplete_restaurants(fresh_db):
    db, _ = fresh_db
    build_dataset(db, 20)
    results = onboarding_status.compute_onboarding_statuses(db, _restaurants(db), all_restaurants=True)
    by_status = {}
    for r in results:
        by_status.setdefault(r["overall_status"], []).append(r)
    for r in by_status["ready"]:
        assert all(c["status"] == "complete" for c in r["checks"] if c["blocking"])
    for r in by_status["incomplete"]:
        blocking = {c["key"]: c["status"] for c in r["checks"] if c["blocking"]}
        assert blocking["profile"] == "complete" and "needs_setup" in blocking.values()
    for r in by_status["critical_setup_missing"]:
        assert r["checks"][0]["key"] == "profile" and r["checks"][0]["status"] == "needs_setup"


def test_only_the_requested_restaurants_data_is_loaded(fresh_db):
    db, engine = fresh_db
    ids = build_dataset(db, 30)
    wanted = ids[3]
    with QueryMeter(engine) as meter:
        data = onboarding_status.load_onboarding_data(db, [wanted])
    for mapping in (data.subscriptions, data.menu_counts, data.hours, data.faq_counts, data.widgets,
                    data.whatsapp, data.usage):
        assert set(mapping) <= {wanted}
    assert meter.count == FIXED_QUERIES
    [status] = onboarding_status.compute_onboarding_statuses(db, _restaurants(db, [wanted]))
    assert status["restaurant_id"] == wanted
    other_names = {f"Perf {i}" for i in range(30)} - {status["restaurant_name"]}
    assert not any(name in str(status) for name in other_names)


# --- Query count stays fixed ---------------------------------------------------------------

@pytest.mark.parametrize("count", [1, 25, 600])
def test_query_count_does_not_grow_with_restaurants(fresh_db, count):
    db, engine = fresh_db
    build_dataset(db, count)
    restaurants = _restaurants(db)
    with QueryMeter(engine) as meter:
        results = onboarding_status.compute_onboarding_statuses(db, restaurants, all_restaurants=True)
    assert len(results) == count and meter.count == FIXED_QUERIES
    with QueryMeter(engine) as meter:
        onboarding_status.compute_restaurant_onboarding_status(db, restaurants[-1])
    assert meter.count == FIXED_QUERIES


def test_endpoint_query_count_is_fixed(client, admin_headers, db):
    build_dataset(db, 15, name_prefix="CountA")
    with QueryMeter(app_engine) as small:
        assert client.get(LIST_URL, headers=admin_headers).status_code == 200
    build_dataset(db, 60, name_prefix="CountB")
    with QueryMeter(app_engine) as large:
        assert client.get(LIST_URL, headers=admin_headers).status_code == 200
    assert small.count == large.count == FIXED_QUERIES + 1          # + the restaurant list


# --- Access control unchanged ----------------------------------------------------------------

def test_superadmin_only(client, admin_headers, scoped_admin_key, second_restaurant):
    _, scoped_headers = scoped_admin_key([second_restaurant])
    assert client.get(LIST_URL).status_code == 401
    assert client.get(LIST_URL, headers=scoped_headers).status_code == 403
    assert client.get(f"/admin/platform/restaurants/{second_restaurant}/onboarding-status",
                      headers=scoped_headers).status_code == 403
    assert client.get(LIST_URL, headers=admin_headers).status_code == 200


# --- Benchmark (prints measurements; asserts only counts and equality) --------------------------

def _benchmark(db, engine, label, capsys):
    """Both versions do exactly what the listing endpoint does: load every
    restaurant, then compute every status (the old endpoint looped)."""
    restaurants = _restaurants(db)
    results = {}
    for name, fn in (("before (per restaurant)", lambda: _legacy(db, _restaurants(db))),
                     ("after (batched)", lambda: onboarding_status.compute_onboarding_statuses(
                         db, _restaurants(db), all_restaurants=True))):
        fn()                                                                # warm-up
        runs = []
        for _ in range(3):
            db.expire_all()
            with QueryMeter(engine) as meter, wall_clock() as clock:
                out = fn()
            runs.append((clock["seconds"], meter.count, meter.db_seconds))
        results[name] = (out, runs)
    with capsys.disabled():
        print(f"\n[onboarding benchmark] {label}, {len(restaurants)} restaurants")
        for name, (_, runs) in results.items():
            ts, qs, ds = zip(*runs)
            print(f"  {name}: {qs[0]} queries, {statistics.median(ts) * 1000:.0f} ms total, "
                  f"{statistics.median(ds) * 1000:.0f} ms in the database")
    (old, old_runs), (new, new_runs) = results.values()
    assert new == old
    assert new_runs[0][1] == FIXED_QUERIES + 1 and old_runs[0][1] >= 6 * len(restaurants)


def test_benchmark_559_restaurants_sqlite(fresh_db, capsys):
    db, engine = fresh_db
    build_dataset(db, BENCHMARK_RESTAURANTS)
    _benchmark(db, engine, "SQLite", capsys)


# --- PostgreSQL ----------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pg_db(tmp_path_factory):
    if not PG_URL:
        pytest.skip("PHASE1_TEST_POSTGRES_URL not set (disposable local PostgreSQL)")
    engine = sa.create_engine(PG_URL)
    with engine.begin() as conn:
        conn.execute(sa.text("DROP SCHEMA public CASCADE"))
        conn.execute(sa.text("CREATE SCHEMA public"))
    env = dict(os.environ, DATABASE_URL=PG_URL, GEMINI_API_KEY="AIzaPGTEST", ADMIN_API_KEY="pg-test-admin-key",
               LOG_DIR=str(tmp_path_factory.mktemp("pglogs")))
    result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                            cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-3000:]
    session = sessionmaker(bind=engine)()
    build_dataset(session, BENCHMARK_RESTAURANTS)
    yield session, engine
    session.close()
    engine.dispose()


def test_postgres_results_equal_and_queries_fixed(pg_db):
    db, engine = pg_db
    restaurants = _restaurants(db)
    with QueryMeter(engine) as meter:
        new = onboarding_status.compute_onboarding_statuses(db, restaurants, all_restaurants=True)
    assert meter.count == FIXED_QUERIES
    assert new == _legacy(db, restaurants)
    _assert_branch_coverage(new)
    subset = restaurants[100:130:7]
    assert onboarding_status.compute_onboarding_statuses(db, subset) == _legacy(db, subset)


def test_benchmark_559_restaurants_postgres(pg_db, capsys):
    db, engine = pg_db
    _benchmark(db, engine, "PostgreSQL", capsys)
