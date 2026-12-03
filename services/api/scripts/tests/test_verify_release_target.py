import pytest

from scripts.verify_release import DIGEST_CHECK, QUOTA_CHECKS, _billing_constraint_matches, same_release_target

PRIMARY = "ep-primary.c-2.eu-west-2.aws.neon.tech"
POOLER = "ep-primary-pooler.c-2.eu-west-2.aws.neon.tech"
CLONE = "ep-clone.c-2.eu-west-2.aws.neon.tech"


def url(host, db="neondb", tail="?sslmode=require", role="fixture"):
    return f"postgresql+psycopg://{role}:fictional@{host}/{db}{tail}"


def runtime_url(host=POOLER, db="neondb", tail="?sslmode=require"):
    return url(host, db, tail, role="voxera_app")


@pytest.mark.parametrize(
    ("owner", "runtime", "pin", "database", "allowed"),
    [
        (url(PRIMARY), runtime_url(), PRIMARY, "neondb", True),
        (url(PRIMARY), runtime_url(PRIMARY), PRIMARY, "neondb", True),
        (url(PRIMARY), runtime_url(CLONE), PRIMARY, "neondb", False),
        (url(CLONE), runtime_url(CLONE), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(db="wrong"), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(tail="?sslmode=require&host=elsewhere"), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(tail="?sslmode=require&service=override"), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(tail="?sslmode=require&conninfo=hostaddr%3D192.0.2.1"), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(tail="?sslmode=disable"), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(tail="?sslmode=require&sslmode=disable"), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(tail="?sslmode=verify-full&sslrootcert=system"), PRIMARY, "neondb", True),
        (url(PRIMARY), url(POOLER), PRIMARY, "neondb", False),
        (url(PRIMARY), runtime_url(), None, "neondb", False),
        (url(PRIMARY), runtime_url(), PRIMARY, None, False),
        (url(POOLER), runtime_url(), POOLER, "neondb", False),
        (url(PRIMARY + ":6432"), runtime_url(POOLER + ":6432"), PRIMARY, "neondb", False),
    ],
)
def test_production_release_target(owner, runtime, pin, database, allowed):
    assert (
        same_release_target(owner, runtime, env="production", expected_host=pin, expected_database=database) is allowed
    )


def test_unpinned_local_test_target():
    fixture = url("127.0.0.1:15432", "voxera_test")
    assert same_release_target(fixture, fixture, env="test", expected_host=None, expected_database=None)


def test_checked_expression_preserves_operators_grouping_and_literal():
    consumed = QUOTA_CHECKS["billing_quota_reservations"][1]
    assert _billing_constraint_matches(
        "consumed_units IS NULL OR (consumed_units >= 0 AND consumed_units <= units)", consumed
    )
    assert not _billing_constraint_matches(
        "(consumed_units IS NULL OR consumed_units >= 0) AND consumed_units <= units", consumed
    )
    assert _billing_constraint_matches(DIGEST_CHECK, DIGEST_CHECK)
    assert not _billing_constraint_matches(DIGEST_CHECK.replace("0-9a-f", "0-9 a-f"), DIGEST_CHECK)
    assert not _billing_constraint_matches("true", DIGEST_CHECK)
    cap = QUOTA_CHECKS["billing_quota_periods"][1]
    assert _billing_constraint_matches("(consumed_units + reserved_units) <= limit_units", cap)
    assert not _billing_constraint_matches("consumed_units + reserved_units < limit_units", cap)
