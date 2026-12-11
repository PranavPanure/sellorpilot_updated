"""The workspace's own assets: uncached while developing, cached once deployed.

A cached stylesheet makes an edit look like it never happened, which is why a
developer's machine serves the workspace with no-store. A deployed environment
is the opposite case: it is reached over the network, often on a plan that
sleeps, and re-fetching every asset on every page load would cost latency to
solve a problem nobody has on a remote host. The rule is a single membership
test, so both halves are pinned here - widening it by one word would silently
turn caching off for every deployment.
"""

import pytest
from starlette.datastructures import Headers

from api.main import CACHING_ENVIRONMENTS, DevNoCacheStaticFiles
from core.config import settings

MATCHING_ETAG = '"a1b2c3d4"'


def _asks_about_a_copy_the_browser_already_has():
    """Headers of a conditional request whose copy is current."""
    return Headers({"etag": MATCHING_ETAG}), Headers({"if-none-match": MATCHING_ETAG})


@pytest.fixture
def app_env(monkeypatch):
    def _set(value: str) -> None:
        monkeypatch.setattr(settings, "APP_ENV", value)
    return _set


@pytest.mark.parametrize("environment", ["production", "staging"])
def test_a_deployed_environment_lets_the_browser_keep_its_copy(app_env, environment):
    app_env(environment)
    response_headers, request_headers = _asks_about_a_copy_the_browser_already_has()

    assert DevNoCacheStaticFiles(directory="web").is_not_modified(
        response_headers, request_headers) is True


def test_development_makes_the_browser_fetch_again(app_env):
    app_env("development")
    response_headers, request_headers = _asks_about_a_copy_the_browser_already_has()

    # Same current copy, and still a re-fetch: that is what keeps an edit from
    # looking like it never happened.
    assert DevNoCacheStaticFiles(directory="web").is_not_modified(
        response_headers, request_headers) is False


def test_the_caching_environments_are_the_deployed_ones():
    assert set(CACHING_ENVIRONMENTS) == {"production", "staging"}
